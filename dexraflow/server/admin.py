"""What only the operator of the server does, as the owner of the tables: customers, people, API keys, and where may be written.

None of this can be reached through the API. The two lists of approvers are kept apart on purpose: `person` changes the one in the
database, `approver` the one in the worker's own file. An approval counts only when both have the key.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

import psycopg2

from .. import approval
from ..errors import DexraflowError, mask
from . import db
from .approvals import REMOVED, Journal
from .auth import ADMIN, APPROVER, FOR_KEYS, OPERATOR, VIEWER, new_key
from .vault import make_key

ROLES = (VIEWER, OPERATOR, APPROVER, ADMIN)


class Admin:
    def __init__(self, dsn: str, schema: str = "public"):
        self._dsn, self._schema = dsn, schema

    def _do(self, sql: str, args: tuple) -> list:
        with closing(psycopg2.connect(self._dsn)) as c, c, c.cursor() as q:
            q.execute(f"set local search_path to {db._name(self._schema)}")
            q.execute(sql, args)
            return q.fetchall() if q.description else [(q.rowcount,)]

    def _one(self, sql: str, args: tuple, what: str) -> Any:
        rows = self._do(sql, args)
        if not rows:
            raise DexraflowError("DX602", f"There is no such {what}", reason="not_found")
        return rows[0][0]

    def add_person(self, tenant: int, issuer: str, subject: str, name: str, roles: list[str], key: str = "") -> int:
        if wrong := set(roles) - set(ROLES):
            raise DexraflowError("DX602", f"Not a role: {', '.join(sorted(wrong))}", fix=f"Use {', '.join(ROLES)}.")
        try:
            return int(self._one("insert into people (tenant, issuer, subject, name, roles, signing_key) values (%s,%s,%s,%s,%s,%s) returning id",
                                 (tenant, issuer, subject, " ".join(name.split())[:80], roles, approval.usable_key(key) if key else ""), "customer"))
        except psycopg2.errors.UniqueViolation as e:
            raise DexraflowError("DX602", "This login already belongs to a person", "One login belongs to one customer.") from e
        except psycopg2.errors.ForeignKeyViolation as e:
            raise DexraflowError("DX602", "There is no such customer", reason="not_found") from e

    def set_roles(self, tenant: int, person: int, roles: list[str]) -> None:
        if wrong := set(roles) - set(ROLES):
            raise DexraflowError("DX602", f"Not a role: {', '.join(sorted(wrong))}")
        self._one("update people set roles=%s where tenant=%s and id=%s returning id", (roles, tenant, person), "person")

    def turn_off(self, tenant: int, person: int, journal: Journal | None = None) -> None:
        """At once: the login, every API key of theirs, their jobs, and with the journal also what they approved."""
        if journal:                             # first, so that a problem here leaves nothing half done that looks done
            journal.add(REMOVED, tenant, person=f"p{person}")
        self._one("update people set off_at=clock_timestamp() where tenant=%s and id=%s returning id", (tenant, person), "person")

    def add_key(self, tenant: int, person: int, name: str, roles: list[str], days: int = 90) -> str:
        """The key. It is shown this once: only its fingerprint is stored."""
        if wrong := set(roles) - set(FOR_KEYS):
            raise DexraflowError("DX602", f"A key cannot have the role {', '.join(sorted(wrong))}", "Approving is for people.", f"Use {', '.join(FOR_KEYS)}.")
        if not 1 <= days <= 366:
            raise DexraflowError("DX602", "A key lasts 1 to 366 days")
        with closing(psycopg2.connect(self._dsn)) as c, c, c.cursor() as q:
            q.execute(f"set local search_path to {db._name(self._schema)}")
            q.execute("insert into api_keys (tenant, person, name, hash, roles, expires_at) select %s, id, %s, '', %s, clock_timestamp() + make_interval(days => %s) "
                      "from people where tenant=%s and id=%s and off_at is null returning id", (tenant, " ".join(name.split())[:80], roles, days, tenant, person))
            row = q.fetchone()
            if not row:
                raise DexraflowError("DX602", "There is no such person", reason="not_found")
            key, stored = new_key(tenant, row[0])
            q.execute("update api_keys set hash=%s where tenant=%s and id=%s", (stored, tenant, row[0]))
        return key

    def key_off(self, tenant: int, key: int) -> None:
        self._one("update api_keys set off_at=clock_timestamp() where tenant=%s and id=%s returning id", (tenant, key), "key")

    def allow(self, tenant: int, service: str, target: str) -> None:
        self._do("insert into allowed_targets (tenant, service, target) values (%s,%s,%s) on conflict do nothing", (tenant, service, target))

    def forbid(self, tenant: int, service: str, target: str) -> None:
        self._do("delete from allowed_targets where tenant=%s and service=%s and target=%s", (tenant, service, target))

    def pause(self, tenant: int, paused: bool) -> None:
        self._one("update tenants set paused=%s where id=%s returning id", (paused, tenant), "customer")

    def four_eyes(self, tenant: int, on: bool) -> None:
        self._one("update tenants set four_eyes=%s where id=%s returning id", (on, tenant), "customer")


def set_approver(file: Path, tenant: int, person: int, key: str | None) -> None:
    """In the worker's own list: this person's key, or nobody. The file is replaced in one step, so a worker never reads half of it."""
    try:
        everyone = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
    except ValueError as e:
        raise DexraflowError("DX102", f"{file.name} is not readable as a list of approvers") from e
    mine = everyone.setdefault(str(tenant), {})
    if key:
        mine[f"p{person}"] = [approval.usable_key(key)]
    else:
        mine.pop(f"p{person}", None)
    fd, new = tempfile.mkstemp(dir=file.parent)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(everyone, f, indent=2, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(new, file)


def _need(name: str) -> str:
    if not os.environ.get(name):
        raise DexraflowError("DX102", f"{name} is not set", fix="See docs/recovery/server.md.")
    return os.environ[name]


def main(argv: list[str] | None = None, out: Callable[[str], None] = print) -> int:
    p = argparse.ArgumentParser(prog="dexraflow-server", description="Run and look after a Dexraflow server. In development.")
    sub = p.add_subparsers(dest="what", required=True)

    def command(name: str, text: str, *numbers: str, **more: Any) -> argparse.ArgumentParser:
        c = sub.add_parser(name, help=text)
        for n in numbers:
            c.add_argument(n, type=int)
        return c
    c = command("init", "make the tables, the worker's key, an empty journal and an empty list of approvers")
    c.add_argument("folder", type=Path)
    command("customer", "add a customer").add_argument("name")
    c = command("person", "add a person of a customer", "customer")
    c.add_argument("name")
    c.add_argument("--issuer", required=True)
    c.add_argument("--subject", required=True)
    c.add_argument("--role", action="append", default=[], choices=ROLES)
    c.add_argument("--signing-key", type=Path, help="the .pub file of an approver")
    command("person-off", "turn a person off: their login, keys, jobs and approvals", "customer", "person")
    c = command("approver", "the worker's own list: whose signature counts", "customer", "person")
    c.add_argument("--signing-key", type=Path)
    c.add_argument("--remove", action="store_true")
    c = command("key", "make an API key for a program", "customer", "person")
    c.add_argument("name")
    c.add_argument("--role", action="append", default=[], choices=FOR_KEYS)
    c.add_argument("--days", type=int, default=90)
    command("key-off", "turn an API key off", "customer", "key")
    for name, text in (("allow", "let Dexraflow write to an account, campaign or channel"), ("forbid", "take that back")):
        c = command(name, text, "customer")
        c.add_argument("service", choices=("hubspot", "lemlist", "slack"))
        c.add_argument("target")
    for name, text in (("pause", "stop all work for a customer"), ("resume", "go on")):
        command(name, text, "customer")
    command("purge", "take the values of leads out of what ended long ago", "customer").add_argument("--days", type=int, default=90)
    c = command("api", "run the API")
    c.add_argument("--port", type=int, default=8710)
    c.add_argument("--local", action="store_true", help="for one customer on this computer")
    command("worker", "run a worker").add_argument("--local", action="store_true")
    command("egress", "run the worker's way out: only public addresses, only https").add_argument("--port", type=int, default=8711)
    a = p.parse_args(argv)
    try:
        return _run(a, out)
    except (DexraflowError, psycopg2.Error, OSError) as e:
        print(f"{mask(e)}" + (f"\n{mask(e.fix)}" if isinstance(e, DexraflowError) and e.fix else ""), file=sys.stderr)
        return 2


def _run(a: argparse.Namespace, out: Callable[[str], None]) -> int:
    if a.what in ("api", "worker", "egress"):
        from . import run
        if a.what == "egress":
            return run.egress(a.port)
        return run.api(a.port, a.local) if a.what == "api" else run.worker(a.local)
    schema = os.environ.get("DEXRAFLOW_SERVER_SCHEMA", "public")
    if a.what == "approver":
        if bool(a.signing_key) == a.remove:
            raise DexraflowError("DX602", "Give --signing-key, or --remove")
        set_approver(Path(_need("DEXRAFLOW_APPROVERS")), a.customer, a.person, None if a.remove else a.signing_key.read_text(encoding="utf-8"))
        out(f"p{a.person} of customer {a.customer} is {'no longer' if a.remove else 'now'} on the worker's list.")
        return 0
    if a.what == "purge":                       # as the worker, so that the database keeps the customers apart here too
        from .worker import purge
        out(f"Removed the values of {purge(_need('DEXRAFLOW_WORKER_DSN'), schema, a.customer, a.days)} records that ended more than {a.days} days ago.")
        return 0
    admin = Admin(_need("DEXRAFLOW_OWNER_DSN"), schema)
    if a.what == "init":
        a.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        db.install(_need("DEXRAFLOW_OWNER_DSN"), schema)
        make_key(a.folder)
        for name, content in (("journal", ""), ("approvers.json", "{}")):
            with open(os.open(a.folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                f.write(content)
        out(f"Made the tables, and in {a.folder}: worker.key, worker.pub, journal, approvers.json")
    elif a.what == "customer":
        out(f"Customer {db.add_tenant(_need('DEXRAFLOW_OWNER_DSN'), a.name, schema)}")
    elif a.what == "person":
        n = admin.add_person(a.customer, a.issuer, a.subject, a.name, a.role, a.signing_key.read_text(encoding="utf-8") if a.signing_key else "")
        out(f"Person {n}" + (". Their approvals count once `dexraflow-server approver` puts the key on the worker's list too." if APPROVER in a.role else ""))
    elif a.what == "person-off":
        admin.turn_off(a.customer, a.person, Journal(_need("DEXRAFLOW_JOURNAL")))
        out(f"Person {a.person} is off. Now remove them from the worker's list too: dexraflow-server approver {a.customer} {a.person} --remove")
    elif a.what == "key":
        out(admin.add_key(a.customer, a.person, a.name, a.role, a.days))
        print("This is the only time it is shown.", file=sys.stderr)
    elif a.what == "key-off":
        admin.key_off(a.customer, a.key)
        out(f"Key {a.key} is off.")
    elif a.what in ("allow", "forbid"):
        getattr(admin, a.what)(a.customer, a.service, a.target)
        out(f"{a.service} {a.target}: {'may be written to' if a.what == 'allow' else 'is not written to any more'}.")
    else:
        admin.pause(a.customer, a.what == "pause")
        out(f"Customer {a.customer} is {'paused' if a.what == 'pause' else 'running'}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
