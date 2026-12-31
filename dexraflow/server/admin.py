"""What only the operator of the server does, as the owner of the tables: customers, people, API keys, and where may be written.

None of this can be reached through the API. The two lists of approvers are kept apart on purpose: `person` changes the one in the
database, `approver` the one in the worker's own file. An approval counts only when both have the key.
"""
from __future__ import annotations

import argparse
import fcntl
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
from . import db, health
from .approvals import REMOVED, Journal
from .auth import ADMIN, APPROVER, FOR_KEYS, OPERATOR, VIEWER, new_key
from .vault import make_key

ROLES = (VIEWER, OPERATOR, APPROVER, ADMIN)


class Admin:
    def __init__(self, dsn: str, schema: str = "public"):
        self._dsn, self._schema = dsn, schema

    def _do(self, sql: str, args: tuple) -> list:
        with closing(db.open_to(self._dsn)) as c, c, c.cursor() as q:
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

    def set_roles(self, tenant: int, person: int, roles: list[str], journal: Journal | None = None) -> None:
        """Whoever stops being an approver: what they approved ends too, and for that the journal is needed."""
        if wrong := set(roles) - set(ROLES):
            raise DexraflowError("DX602", f"Not a role: {', '.join(sorted(wrong))}")
        was = self._one("select roles from people where tenant=%s and id=%s", (tenant, person), "person")
        if APPROVER in was and APPROVER not in roles:
            if not journal:
                raise DexraflowError("DX602", "Taking the role of an approver away needs the journal of approvals")
            journal.add(REMOVED, tenant, person=f"p{person}")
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
        with closing(db.open_to(self._dsn)) as c, c, c.cursor() as q:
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
        self._one("delete from allowed_targets where tenant=%s and service=%s and target=%s returning tenant", (tenant, service, target), "permission")

    def release(self, service: str, account: str) -> int:
        """Take an account from the customer who has it, for one who can prove that it is theirs. The number of that customer."""
        return int(self._one("delete from connections where service=%s and account=%s and confirmed_at is not null returning tenant", (service, account), "connected account"))

    def pause(self, tenant: int, paused: bool) -> None:
        self._one("update tenants set paused=%s where id=%s returning id", (paused, tenant), "customer")

    def four_eyes(self, tenant: int, on: bool) -> None:
        self._one("update tenants set four_eyes=%s where id=%s returning id", (on, tenant), "customer")


def set_approver(file: Path, tenant: int, person: int, key: str | None) -> None:
    """In the worker's own list: this person's key, or nobody. The file is replaced in one step, so a worker never reads half of it,
    and one change waits for the other, so none is lost. Who may read the file stays as it was."""
    now = [approval.usable_key(key)] if key else None
    if now is None and not file.exists():
        raise DexraflowError("DX102", f"There is no list of approvers at {file}", "Nobody was removed.", "Check DEXRAFLOW_APPROVERS.")
    with open(os.open(file.with_name(f".{file.name}.lock"), os.O_RDWR | os.O_CREAT, 0o600), "w") as turn:
        fcntl.flock(turn, fcntl.LOCK_EX)
        everyone = _listed(file) if file.exists() else {}
        mine = everyone.setdefault(str(tenant), {})
        if now:
            mine[f"p{person}"] = now
        elif not mine.pop(f"p{person}", None):
            raise DexraflowError("DX602", f"p{person} of customer {tenant} is not on the worker's list", fix="Nothing was removed. That is right for somebody who never was an approver. Otherwise check both numbers and DEXRAFLOW_APPROVERS.", reason="not_found")
        fd, new = tempfile.mkstemp(dir=file.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(everyone, f, indent=2, sort_keys=True)
                f.flush()
                if file.exists():
                    was = file.stat()
                    if (was.st_uid, was.st_gid) != (os.fstat(f.fileno()).st_uid, os.fstat(f.fileno()).st_gid):
                        os.fchown(f.fileno(), was.st_uid, was.st_gid)
                    os.fchmod(f.fileno(), was.st_mode & 0o777)
                os.fsync(f.fileno())
            os.replace(new, file)
        except OSError:
            Path(new).unlink(missing_ok=True)
            raise
        if _listed(file).get(str(tenant), {}).get(f"p{person}") != now:
            raise DexraflowError("DX502", f"{file.name} does not show the change", fix="Look at the file, and run this again.")


def set_users(dsn: str, passwords: dict[str, str]) -> None:
    """The server's four users in PostgreSQL: made, or given a new password. The database gets what it stores anyway, and not the password: its log could hold the statement."""
    if short := [user for user, password in passwords.items() if len(password) < 16]:
        raise DexraflowError("DX102", f"The password for {short[0]} has fewer than 16 characters")
    with closing(db.open_to(dsn)) as c, c, c.cursor() as q:
        for user, password in passwords.items():
            q.execute("select 1 from pg_roles where rolname = %s", (user,))
            how = "alter" if q.fetchone() else "create"
            q.execute(f"{how} role {user} login password %s", (psycopg2.extensions.encrypt_password(password, user, c, "scram-sha-256"),))


def _listed(file: Path) -> dict:
    try:
        found = json.loads(file.read_text(encoding="utf-8"))
    except ValueError as e:
        raise DexraflowError("DX102", f"{file.name} is not readable as a list of approvers") from e
    if not isinstance(found, dict):
        raise DexraflowError("DX102", f"{file.name} is not a list of approvers")
    return found


class _Line(str):
    """A public key given as it is. A command that runs in a cloud cannot see the files of whoever gave it."""

    def read_text(self, encoding: str = "utf-8") -> str:
        return str(self)


def _key(said: str) -> Path | _Line:
    return _Line(said) if " " in said.strip() and said.startswith(("ssh-", "ecdsa-", "sk-")) else Path(said)


def _need(name: str) -> str:
    if not os.environ.get(name):
        raise DexraflowError("DX102", f"{name} is not set", fix="See docs/recovery/server.md.")
    if name.endswith("_DSN") and (password := os.environ.get(f"{name[:-4]}_PASSWORD")):       # a cloud keeps the password apart, and the address can then be read by everybody who looks after it
        return psycopg2.extensions.make_dsn(os.environ[name], password=password)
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
    c.add_argument("folder", type=Path, nargs="?", help="where the last three go. Without it only the tables are made: in a cloud the others are services")
    command("users", "make the server's four users in PostgreSQL, or change their passwords to DEXRAFLOW_API_PASSWORD, _WORKER_, _EGRESS_ and _AUDIT_PASSWORD")
    command("upgrade", "bring the tables of an earlier version to this one")
    command("customer", "add a customer").add_argument("name")
    c = command("person", "add a person of a customer", "customer")
    c.add_argument("name")
    c.add_argument("--issuer", required=True)
    c.add_argument("--subject", required=True)
    c.add_argument("--role", action="append", default=[], choices=ROLES)
    c.add_argument("--signing-key", type=_key, help="the .pub file of an approver, or the line that is in it")
    command("person-off", "turn a person off: their login, keys, jobs and approvals", "customer", "person")
    c = command("approver", "the worker's own list: whose signature counts", "customer", "person")
    c.add_argument("--signing-key", type=_key)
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
    c = command("release", "take an account from the customer who has it, for one who proved that it is theirs")
    c.add_argument("service", choices=("n8n", "hubspot", "lemlist", "slack"))
    c.add_argument("account", help="the number of the portal, team or workspace, or the name of the n8n server")
    for name, text in (("pause", "stop all work for a customer"), ("resume", "go on")):
        command(name, text, "customer")
    command("purge", "take the values of leads out of what ended long ago", "customer").add_argument("--days", type=int, default=90)
    command("reseal", "lock a customer's stored keys with the worker's newest key", "customer")
    c = command("api", "run the API")
    c.add_argument("--port", type=int, default=8710)
    c.add_argument("--local", action="store_true", help="for one customer on this computer")
    command("worker", "run a worker").add_argument("--local", action="store_true")
    c = command("egress", "run the way out: only public addresses, only https")
    c.add_argument("--port", type=int, default=8711, help="the worker's door: the services, and n8n servers that a customer connected")
    c.add_argument("--api-port", type=int, help="the API's door: only the login service (DEXRAFLOW_LOGIN_HOSTS) and HubSpot. Without it there is none")
    health.arguments(command("health", "does the API, the worker or the way out on this computer still work?"))
    a = p.parse_args(argv)
    try:
        return _run(a, out)
    except (DexraflowError, psycopg2.Error, OSError) as e:
        said = f"The database did not do it ({type(e).__name__})" if isinstance(e, psycopg2.Error) else mask(e)      # its own words can hold a part of the password
        print(said + (f"\n{mask(e.fix)}" if isinstance(e, DexraflowError) and e.fix else ""), file=sys.stderr)
        return 2


def _run(a: argparse.Namespace, out: Callable[[str], None]) -> int:
    if a.what == "health":
        return health.run(a)
    if a.what in ("api", "worker", "egress"):
        from . import run
        if a.what == "egress":
            return run.egress(a.port, a.api_port)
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
    if a.what == "reseal":                      # as the worker too: nobody else can open them
        from .run import opener
        from .tokens import reseal
        out(f"Locked {reseal(_need('DEXRAFLOW_WORKER_DSN'), schema, a.customer, opener())} connections with the key that counts now.")
        return 0
    if a.what == "users":
        set_users(_need("DEXRAFLOW_OWNER_DSN"), {user: _need(f"{user.upper()}_PASSWORD") for user in db.USERS})
        out("The four users have these passwords now. A program that runs keeps the old one until it is started again.")
        return 0
    if a.what == "upgrade":
        out("The database is now at this version." if db.upgrade(_need("DEXRAFLOW_OWNER_DSN"), schema, os.environ.get("DEXRAFLOW_ENVIRONMENT") or "local") else "The database was at this version already.")
        return 0
    admin = Admin(_need("DEXRAFLOW_OWNER_DSN"), schema)
    if a.what == "init" and not a.folder:
        db.install(_need("DEXRAFLOW_OWNER_DSN"), schema, os.environ.get("DEXRAFLOW_ENVIRONMENT") or "local")
        out("Made the tables.")
    elif a.what == "init":
        a.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if a.folder.stat().st_mode & 0o077:
            raise DexraflowError("DX102", f"Others on this computer can open {a.folder}", "The worker's key and the list of approvers belong there.", f"Run: chmod 700 {a.folder}")
        db.install(_need("DEXRAFLOW_OWNER_DSN"), schema, os.environ.get("DEXRAFLOW_ENVIRONMENT") or "local")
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
    elif a.what == "release":
        out(f"{a.service} {a.account} was taken from customer {admin.release(a.service, a.account)}, and can be connected by another one.")
    elif a.what in ("allow", "forbid"):
        getattr(admin, a.what)(a.customer, a.service, a.target)
        out(f"{a.service} {a.target}: {'may be written to' if a.what == 'allow' else 'is not written to any more'}.")
    else:
        admin.pause(a.customer, a.what == "pause")
        out(f"Customer {a.customer} is {'paused' if a.what == 'pause' else 'running'}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
