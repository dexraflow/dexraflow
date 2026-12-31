"""What only the operator of the server does, as the owner of the tables: customers, people, API keys, and where may be written.

None of this can be reached through the API. The two lists of approvers are kept apart on purpose: `person` changes the one in the
database, `approver` the one in the worker's own file. An approval counts only when both have the key.

Every act is in the audit log of its customer, in the same transaction. What takes something away is noted in the journal before it is done: the database can be
put back to a moment when it was still there (`restore.py`).
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

import psycopg2

from .. import approval
from ..errors import DexraflowError, mask
from . import audit_copy, db, health, qualification
from .approvals import CUSTOMER_REMOVED, FORBIDDEN, FOUR_EYES, KEY_OFF, LISTED, PAUSED, PERSON_OFF, RELEASED, REMOVED, RESTORED, SERVER, STAFF
from .approvals import ROLES as TAKEN
from .auth import ADMIN, APPROVER, FOR_KEYS, OPERATOR, VIEWER, new_key
from .journal_s3 import S3File, open_file, open_journal, slowly
from .restore import Guard, checked, fingerprint, introduce, remove, restored
from .upkeep import INTERRUPTED_DAYS, KEEP_DAYS, Upkeep, customers, daily
from .vault import make_key, public_half

ROLES = (VIEWER, OPERATOR, APPROVER, ADMIN)


class Admin:
    def __init__(self, dsn: str, schema: str = "public", journal: Any = None, staff: str = ""):
        """`staff` is who does it. Without a journal nothing is noted there: that is for tests and for a server that is being made."""
        self._dsn, self._schema, self._journal, self.who = dsn, schema, journal, f"staff {staff}".strip()

    @contextmanager
    def _begin(self) -> Iterator[Any]:
        """One transaction, as the owner of the tables."""
        with closing(db.open_to(self._dsn)) as c, c, c.cursor() as q:
            q.execute(f"set local search_path to {db._name(self._schema)}")
            yield q

    def _audit(self, q: Any, tenant: int, what: str, about: str = "") -> None:
        q.execute("insert into audit_log (tenant, who, what, about) values (%s,%s,%s,%s)", (tenant, self.who, what, about))

    def _do(self, sql: str, args: tuple) -> list:
        with self._begin() as q:
            q.execute(sql, args)
            return q.fetchall() if q.description else [(q.rowcount,)]

    def _act(self, tenant: int, sql: str, args: tuple, missing: str, what: str, about: str = "") -> Any:
        """The first value of the row that it was done to, or an error when there was none. With its line in the audit log or not at all."""
        with self._begin() as q:
            q.execute(sql, args)
            row = q.fetchone()
            if not row:
                raise DexraflowError("DX602", f"There is no such {missing}", reason="not_found")
            self._audit(q, tenant, what, about)
            return row[0]

    def _note(self, tenant: int, what: str, **more: Any) -> None:
        if self._journal:
            self._journal.add(what, tenant, **more, by=self.who)

    def _read(self, tenant: int) -> None:
        """Before a transaction in which something is noted. To read a long journal takes minutes, and the customer would be locked for so long."""
        if self._journal:
            self._journal.entries(tenant)

    def _there(self, sql: str, args: tuple, missing: str) -> Any:
        """Before anything is noted: a wrong number must not leave a note about somebody else's."""
        rows = self._do(sql, args)
        if not rows:
            raise DexraflowError("DX602", f"There is no such {missing}", reason="not_found")
        return rows[0][0]

    def add_customer(self, name: str) -> int:
        with self._begin() as q:
            q.execute("insert into tenants (name) values (%s) returning id", (" ".join(name.split())[:80],))
            tenant = int(q.fetchone()[0])
            self._audit(q, tenant, "customer_new")
            return tenant

    def add_person(self, tenant: int, issuer: str, subject: str, name: str, roles: list[str], key: str = "") -> int:
        if wrong := set(roles) - set(ROLES):
            raise DexraflowError("DX602", f"Not a role: {', '.join(sorted(wrong))}", fix=f"Use {', '.join(ROLES)}.")
        try:
            with self._begin() as q:
                q.execute("insert into people (tenant, issuer, subject, name, roles, signing_key) values (%s,%s,%s,%s,%s,%s) returning id",
                          (tenant, issuer, subject, " ".join(name.split())[:80], roles, approval.usable_key(key) if key else ""))
                person = int(q.fetchone()[0])
                self._audit(q, tenant, "person_new", f"p{person}: {', '.join(sorted(roles))}")
                return person
        except psycopg2.errors.UniqueViolation as e:
            raise DexraflowError("DX602", "This login already belongs to a person", "One login belongs to one customer.") from e
        except psycopg2.errors.ForeignKeyViolation as e:
            raise DexraflowError("DX602", "There is no such customer", reason="not_found") from e

    def set_roles(self, tenant: int, person: int, roles: list[str], journal: Any = None) -> None:
        """Whoever stops being an approver: what they approved ends too, and for that the journal is needed."""
        journal = journal or self._journal
        if wrong := set(roles) - set(ROLES):
            raise DexraflowError("DX602", f"Not a role: {', '.join(sorted(wrong))}")
        was = self._there("select roles from people where tenant=%s and id=%s", (tenant, person), "person")
        ends = APPROVER in was and APPROVER not in roles
        if ends and not journal:
            raise DexraflowError("DX602", "Taking the role of an approver away needs the journal of approvals")
        if set(was) - set(roles) and journal:
            journal.add_all(tenant, [*([{"what": REMOVED, "person": f"p{person}", "by": self.who}] if ends else []), {"what": TAKEN, "person": f"p{person}", "roles": roles, "by": self.who}])
        self._act(tenant, "update people set roles=%s where tenant=%s and id=%s returning id", (roles, tenant, person), "person", "roles", f"p{person}: {', '.join(sorted(roles)) or 'none'}")

    def turn_off(self, tenant: int, person: int, journal: Any = None) -> None:
        """At once: the login, every API key of theirs, their jobs, and with the journal also what they approved."""
        self._there("select id from people where tenant=%s and id=%s", (tenant, person), "person")
        if journal := journal or self._journal:                 # first, so that a problem here leaves nothing half done that looks done
            journal.add_all(tenant, [{"what": what, "person": f"p{person}", "by": self.who} for what in (REMOVED, PERSON_OFF)])
        self._act(tenant, "with s as (delete from browser_sessions s using people p where p.tenant=%s and p.id=%s and s.issuer=p.issuer and s.subject=p.subject) "
                          "update people set off_at=coalesce(off_at, clock_timestamp()) where tenant=%s and id=%s returning id", (tenant, person, tenant, person), "person", "person_off", f"p{person}")

    def add_key(self, tenant: int, person: int, name: str, roles: list[str], days: int = 90) -> str:
        """The key. It is shown this once: only its fingerprint is stored."""
        if wrong := set(roles) - set(FOR_KEYS):
            raise DexraflowError("DX602", f"A key cannot have the role {', '.join(sorted(wrong))}", "Approving is for people.", f"Use {', '.join(FOR_KEYS)}.")
        if not 1 <= days <= 366:
            raise DexraflowError("DX602", "A key lasts 1 to 366 days")
        with self._begin() as q:
            q.execute("insert into api_keys (tenant, person, name, hash, roles, expires_at) select %s, id, %s, '', %s, clock_timestamp() + make_interval(days => %s) "
                      "from people where tenant=%s and id=%s and off_at is null returning id", (tenant, " ".join(name.split())[:80], roles, days, tenant, person))
            row = q.fetchone()
            if not row:
                raise DexraflowError("DX602", "There is no such person", reason="not_found")
            key, stored = new_key(tenant, row[0])
            q.execute("update api_keys set hash=%s where tenant=%s and id=%s", (stored, tenant, row[0]))
            self._audit(q, tenant, "key_new", f"key {row[0]} of p{person}: {', '.join(sorted(roles))}")
        return key

    def key_off(self, tenant: int, key: int) -> None:
        self._there("select id from api_keys where tenant=%s and id=%s", (tenant, key), "key")
        self._note(tenant, KEY_OFF, key=key)
        self._act(tenant, "update api_keys set off_at=coalesce(off_at, clock_timestamp()) where tenant=%s and id=%s returning id", (tenant, key), "key", "key_off", f"key {key}")

    def allow(self, tenant: int, service: str, target: str) -> None:
        with self._begin() as q:
            q.execute("insert into allowed_targets (tenant, service, target) values (%s,%s,%s) on conflict do nothing", (tenant, service, target))
            self._audit(q, tenant, "allowed", f"{service} {target}")

    def forbid(self, tenant: int, service: str, target: str) -> None:
        self._there("select tenant from allowed_targets where tenant=%s and service=%s and target=%s", (tenant, service, target), "permission")
        self._note(tenant, FORBIDDEN, service=service, target=target)
        self._act(tenant, "delete from allowed_targets where tenant=%s and service=%s and target=%s returning tenant", (tenant, service, target), "permission", "forbidden", f"{service} {target}")

    def release(self, service: str, account: str) -> int:
        """Take an account from the customer who has it, for one who can prove that it is theirs. The number of that customer."""
        having = "from connections where service=%s and account=%s and confirmed_at is not null"
        tenant = int(self._there(f"select tenant {having} order by tenant limit 1", (service, account), "connected account"))
        self._note(tenant, RELEASED, service=service, account=account)
        self._act(tenant, f"delete {having} and tenant=%s returning tenant", (service, account, tenant), "connected account", "released", f"{service} {account}")
        return tenant

    def has_login(self, service: str, account: str) -> bool:
        """Was this account connected with a login there, and not with a key? For `release`, which cannot withdraw it: only the worker can open it."""
        return bool(self._do("select 1 from connections where service=%s and account=%s and confirmed_at is not null and kind='oauth'", (service, account)))

    def other_kms_key(self, key: str) -> None:
        """Before the journal notes another key: what the key service locked opens only with the key that did it, and the worker knows only one of those."""
        was = next((e["key"] for e in reversed(self._journal.entries(0)) if e["what"] == SERVER), key)
        if was != key and self._do("select 1 from connections where starts_with(sealed, 'k:') union all select 1 from pending_connections where starts_with(sealed, 'k:') and ends_at > clock_timestamp()", ()):
            raise DexraflowError("DX102", "A key of the key service cannot be exchanged for another key yet: customers' keys are locked with it, and no other opens them", "Nothing was noted, so the old one still counts.",
                                 "Set DEXRAFLOW_KMS_KEY to what it was, letter by letter: another name of the same key counts as another key too. And do not delete the old key at AWS.")

    def pause(self, tenant: int, paused: bool) -> None:
        self._there("select id from tenants where id=%s", (tenant,), "customer")
        if paused:
            self._note(tenant, PAUSED, on=True)
        self._act(tenant, "update tenants set paused=%s where id=%s returning id", (paused, tenant), "customer", "paused" if paused else "resumed")

    def four_eyes(self, tenant: int, on: bool) -> None:
        self._there("select id from tenants where id=%s", (tenant,), "customer")
        self._note(tenant, FOUR_EYES, on=on)
        self._act(tenant, "update tenants set four_eyes=%s where id=%s returning id", (on, tenant), "customer", f"four_eyes_{'on' if on else 'off'}")

    def same_company(self, tenant: int, other: int) -> int:
        """From now on both may use one n8n server. The number that they share."""
        if tenant == other:
            raise DexraflowError("DX602", "These are not two customers")
        with self._begin() as q:
            q.execute("select id, company from tenants where id in (%s,%s) order by id for update", (tenant, other))
            found = dict(q.fetchall())
            if len(found) < 2:
                raise DexraflowError("DX602", "There is no such customer", reason="not_found")
            numbers = {x for x in found.values() if x is not None}
            if len(numbers) > 1:                # then all others of both would share too, and nobody named them
                raise DexraflowError("DX602", "Both belong to a company already, and to two different ones")
            company = numbers.pop() if numbers else min(found)
            q.execute("update tenants set company=%s where id in (%s,%s)", (company, tenant, other))
            for one, two in ((tenant, other), (other, tenant)):
                self._audit(q, one, "company", f"the same as customer {two}")
            return int(company)

    def signup(self, how: str, a_day: int | None = None) -> None:
        """Who can make a project of their own: nobody, whoever has an invite, or everybody with a login. For the whole server, so it is noted in the journal."""
        if a_day is not None and not 1 <= a_day <= 10_000:
            raise DexraflowError("DX602", "New projects on one day: 1 to 10000")
        self._note(0, STAFF, did="signup", about=how)
        with self._begin() as q:
            q.execute("update dexraflow_meta set value=%s where key='signup'", (how,))
            if a_day is not None:
                q.execute("update dexraflow_meta set value=%s where key='signup_a_day'", (str(a_day),))

    def invite(self, note: str, days: int = 14) -> str:
        """The code, for one project. It is shown this once: only its fingerprint is stored."""
        if not 1 <= days <= 90:
            raise DexraflowError("DX602", "An invite lasts 1 to 90 days")
        code = secrets.token_urlsafe(24)
        self._note(0, STAFF, did="invite", about=" ".join(note.split())[:80])
        self._do("insert into invites (hash, note, ends_at) values (%s,%s, clock_timestamp() + make_interval(days => %s))", (hashlib.sha256(code.encode()).hexdigest(), " ".join(note.split())[:80], days))
        return code

    def remove_customer(self, tenant: int, name: str) -> bool:
        """Every row of theirs, for ever. `name` has to be theirs, letter by letter: a number is mistyped quickly. Did they have a login at HubSpot? It is not
        withdrawn there: only the worker can open it."""
        if not self._do("select 1 from tenants where id=%s", (tenant,)) and self._journal:         # the answer to the last try can have been lost
            if gone := next((e for e in reversed(self._journal.entries(tenant)) if e["what"] == CUSTOMER_REMOVED), None):
                return bool(gone.get("login"))
        if self._there("select name from tenants where id=%s", (tenant,), "customer") != name:
            raise DexraflowError("DX602", f"Customer {tenant} has another name", "Nothing was deleted.")
        self._read(tenant)
        noting = False
        try:
            with self._begin() as q:
                def do(sql: str, args: tuple) -> None:
                    q.execute(sql, args)
                do("select 1 from tenants where id=%s for update", (tenant,))
                do("select 1 from jobs where tenant=%s and status='running' and lease_until > clock_timestamp()", (tenant,))
                if q.fetchone():
                    raise DexraflowError("DX503", f"A worker does something for customer {tenant} in this moment", "Nothing was deleted.", f"Run `dexraflow-server pause {tenant}`, and this again after a minute.")
                do("select 1 from connections where tenant=%s and kind='oauth' limit 1", (tenant,))       # also one that was removed and still waits for the worker
                login = q.fetchone() is not None
                remove(do, tenant)
                noting = True                   # last: a deletion that failed would leave the note, and `restored` would do it
                self._note(tenant, CUSTOMER_REMOVED, **({"login": True} if login else {}))
            return login
        except (DexraflowError, psycopg2.Error) as e:
            if not noting or getattr(e, "nothing_noted", False):
                raise
            raise DexraflowError("DX502", f"The removal of customer {tenant} did not come to its end: {type(e).__name__ if isinstance(e, psycopg2.Error) else mask(e)}",
                                 fix="Run this again, until it ends without an error. The removal can be in the journal already, and then the next `restored` deletes a customer who is still there.") from e

    def listed(self, file: Path | S3File, tenant: int, person: int, key: str | None) -> None:
        """The worker's own list, with a line in the audit log. When the list cannot be changed there is no such line."""
        self._read(tenant)
        if key is None and not self._do("select 1 from tenants where id=%s", (tenant,)):         # deleted, and their audit log too. Their approvers have to come off the list all the same
            return set_approver(file, tenant, person, None, self._journal, self.who)
        with self._begin() as q:
            try:
                self._audit(q, tenant, "approver_listed" if key else "approver_unlisted", f"p{person}{' ' + shown(key) if key else ''}")
            except psycopg2.errors.ForeignKeyViolation as e:
                raise DexraflowError("DX602", "There is no such customer", reason="not_found") from e
            set_approver(file, tenant, person, key, self._journal, self.who)


def shown(key: str) -> str:
    """The fingerprint of a public key, as `ssh-keygen -l` writes it."""
    return "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(approval.usable_key(key).split(" ")[1])).digest()).decode().rstrip("=")


def set_approver(file: Path | S3File, tenant: int, person: int, key: str | None, journal: Any = None, by: str = "") -> None:
    """In the worker's own list: this person's key, or nobody. One change waits for the other, or is told that it was late, so none is lost.
    The journal says whose key it was and who put it there: whoever can change the list alone leaves a list that does not fit to it."""
    now = [approval.usable_key(key)] if key else None

    def change(everyone: dict) -> str:
        mine = everyone.setdefault(str(tenant), {})
        if now:
            mine[f"p{person}"] = now
        elif not mine.pop(f"p{person}", None):
            raise DexraflowError("DX602", f"p{person} of customer {tenant} is not on the worker's list", fix="Nothing was removed. That is right for somebody who never was an approver. Otherwise check both numbers and DEXRAFLOW_APPROVERS.", reason="not_found")
        if journal:
            journal.add(LISTED, tenant, person=f"p{person}", fingerprint=shown(key) if key else "", by=by)
        return json.dumps(everyone, indent=2, sort_keys=True)
    if isinstance(file, S3File):
        text, was = file.read()                 # a list that is missing is an error here too: `init` makes it
        file.replace(change(_parsed(file.name, text)), was)
    else:
        if now is None and not file.exists():
            raise DexraflowError("DX102", f"There is no list of approvers at {file}", "Nobody was removed.", "Check DEXRAFLOW_APPROVERS.")
        with open(os.open(file.with_name(f".{file.name}.lock"), os.O_RDWR | os.O_CREAT, 0o600), "w") as turn:
            fcntl.flock(turn, fcntl.LOCK_EX)
            _replace(file, change(_listed(file) if file.exists() else {}))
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


def _replace(file: Path, text: str) -> None:
    """In one step, so a worker never reads half of it. Who may read the file stays as it was."""
    fd, new = tempfile.mkstemp(dir=file.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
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


def _listed(file: Path | S3File) -> dict:
    return _parsed(file.name, file.read_text(encoding="utf-8"))


def _parsed(name: str, text: str) -> dict:
    try:
        found = json.loads(text)
    except ValueError as e:
        raise DexraflowError("DX102", f"{name} is not readable as a list of approvers") from e
    if not isinstance(found, dict) or not all(isinstance(x, dict) for x in found.values()):
        raise DexraflowError("DX102", f"{name} is not a list of approvers")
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


def _staff() -> str:
    """Who runs this command. For the audit log, so it is nobody's proof: whoever can run it can name somebody else."""
    name = " ".join(_need("DEXRAFLOW_STAFF").split())
    if not re.fullmatch(r"[\w .@-]{1,60}", name):
        raise DexraflowError("DX102", "DEXRAFLOW_STAFF must be a plain name")
    return name


def key_setting() -> str:
    """The setting that says which key of the worker counts here: the first of these that is there."""
    return next((x for x in ("DEXRAFLOW_KMS_KEY", "DEXRAFLOW_WORKER_PUB", "DEXRAFLOW_WORKER_KEY") if os.environ.get(x)), "")


def worker_key() -> str:
    """Which key the customers' keys are locked with, as the journal names it. "" where this program was not told. Each part knows it another way:
    the API has the public half, the worker the private one (the newest first, when there are several), and with a key service both have its name."""
    if name := os.environ.get("DEXRAFLOW_KMS_KEY"):
        return fingerprint(name.encode())
    if where := os.environ.get("DEXRAFLOW_WORKER_PUB"):
        return fingerprint(Path(where).read_bytes())
    if where := os.environ.get("DEXRAFLOW_WORKER_KEY"):
        return fingerprint(public_half(Path(where.split(os.pathsep)[0]).read_bytes()))
    return ""


def _aloud(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


SERVICES = ("n8n", "hubspot", "lemlist", "slack")
LOGIN_LEFT = ("Dexraflow's login at HubSpot was not withdrawn. It works, like every earlier one that was replaced, until somebody removes Dexraflow in that HubSpot account, "
              "under Settings, Integrations, Connected apps.")
WITH = {"purge": "WORKER", "reseal": "WORKER", "forget": "WORKER", "daily": "WORKER", "qualification": "WORKER", "audit-check": "AUDIT"}      # everything else needs the owner of the tables. What runs each day must not
ALONE = ("init", "upgrade", "restored", "checked")         # these are for a server that is not, or not yet, as it should be


def main(argv: list[str] | None = None, out: Callable[[str], None] = print) -> int:
    p = argparse.ArgumentParser(prog="dexraflow-server", description="Run and look after a Dexraflow server. In development.")
    sub = p.add_subparsers(dest="what", required=True)

    def command(name: str, text: str, *numbers: str, **more: Any) -> argparse.ArgumentParser:
        c = sub.add_parser(name, help=text)
        for n in numbers:
            c.add_argument(n, type=int)
        return c
    c = command("init", "make the tables, the worker's key, an empty journal and an empty list of approvers")
    c.add_argument("folder", type=Path, nargs="?", help="where they go. Without it they are services of a cloud: the journal and the list in S3, and the key at the key service")
    command("users", "make the server's four users in PostgreSQL, or change their passwords to DEXRAFLOW_API_PASSWORD, _WORKER_, _EGRESS_ and _AUDIT_PASSWORD")
    c = command("upgrade", "bring the tables of an earlier version to this one, and note in the journal whose it is")
    c.add_argument("--new-worker-key", action="store_true", help="the worker's key was exchanged: note the new one")
    command("customer", "add a customer").add_argument("name")
    c = command("person", "add a person of a customer", "customer")
    c.add_argument("name")
    c.add_argument("--issuer", required=True)
    c.add_argument("--subject", required=True)
    c.add_argument("--role", action="append", default=[], choices=ROLES)
    c.add_argument("--signing-key", type=_key, help="the .pub file of an approver, or the line that is in it")
    command("person-off", "turn a person off: their login, keys, jobs and approvals", "customer", "person")
    command("roles", "what a person may do from now on: exactly these roles", "customer", "person").add_argument("--role", action="append", default=[], choices=ROLES)
    c = command("approver", "the worker's own list: whose signature counts", "customer", "person")
    c.add_argument("--signing-key", type=_key)
    c.add_argument("--remove", action="store_true")
    command("four-eyes", "whether whoever asked for a plan can approve it", "customer").add_argument("how", choices=("on", "off"))
    c = command("key", "make an API key for a program", "customer", "person")
    c.add_argument("name")
    c.add_argument("--role", action="append", default=[], choices=FOR_KEYS)
    c.add_argument("--days", type=int, default=90)
    command("key-off", "turn an API key off", "customer", "key")
    for name, text in (("allow", "let Dexraflow write to an account, campaign or channel"), ("forbid", "take that back")):
        c = command(name, text, "customer")
        c.add_argument("service", choices=SERVICES[1:])
        c.add_argument("target")
    c = command("release", "take an account from the customer who has it, for one who proved that it is theirs")
    c.add_argument("service", choices=SERVICES)
    c.add_argument("account", help="the number of the portal, team or workspace, or the name of the n8n server")
    command("company", "two customers are the same company, and may share an n8n server", "customer", "other")
    c = command("signup", "who can make a project of their own")
    c.add_argument("how", choices=("off", "invite", "open"))
    c.add_argument("--a-day", type=int, help="so many new projects at most, on one day")
    c = command("invite", "make an invite for one project")
    c.add_argument("note", help="for whom it is. Only the operator sees this")
    c.add_argument("--days", type=int, default=14)
    for name, text in (("pause", "stop all work for a customer. Only a login at HubSpot that they removed is still withdrawn there"), ("resume", "go on")):
        command(name, text, "customer")
    command("purge", "take the values of leads out of what ended long ago", "customer").add_argument("--days", type=int, default=KEEP_DAYS)
    command("reseal", "lock a customer's stored keys with the worker's newest key", "customer")
    c = command("daily", "what has to be done once a day: close what was interrupted long ago, purge, and copy the audit log")
    c.add_argument("--days", type=int, default=KEEP_DAYS, help="for so long the values of what ended stay")
    c.add_argument("--interrupted", type=int, default=INTERRUPTED_DAYS, help="for so long an interrupted plan waits for a person")
    command("audit-check", "compare the audit log with its copy")
    command("forget", "take everything about one contact out", "customer").add_argument("contact", help="the number of the contact at HubSpot")
    command("remove-customer", "delete a customer and everything of theirs", "customer").add_argument("--yes-delete", required=True, metavar="NAME", help="the customer's name, letter by letter")
    command("restored", "after the database was put back: repeat what the journal knows, and hold everything")
    command("checked", "end that. Every customer is still paused, and goes on with `resume`")
    command("qualification", "which of the fifteen security requirements are recorded as shown on this server. Until all are, a server for customers writes nothing. Ends with 0 only then").add_argument(
        "--template", action="store_true", help="print an empty record for this server, to be filled in")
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
    if a.what == "users":                        # before there are tables, and so before there is a customer or a journal to note it for
        set_users(_need("DEXRAFLOW_OWNER_DSN"), {user: _need(f"{user.upper()}_PASSWORD") for user in db.USERS})
        out("The four users have these passwords now. A program that runs keeps the old one until it is started again.")
        return 0
    schema, owner, staff, environment = os.environ.get("DEXRAFLOW_SERVER_SCHEMA", "public"), _need(f"DEXRAFLOW_{WITH.get(a.what, 'OWNER')}_DSN"), _staff(), os.environ.get("DEXRAFLOW_ENVIRONMENT") or "local"
    if a.what == "init":
        return _init(a.folder, owner, schema, environment, staff, out)
    journal = open_journal(_need("DEXRAFLOW_JOURNAL"), step=slowly(_aloud))
    admin, guard = Admin(owner, schema, journal, staff), Guard(owner, schema, journal, "" if a.what == "upgrade" else worker_key(), os.environ.get("DEXRAFLOW_ENVIRONMENT", ""))
    if a.what not in ALONE and (why := guard.look(held=False)):      # what is done to the wrong database, or to one that was put back, would be lost or worse
        raise DexraflowError("DX502", why, "Nothing was done.", f"After an exchange of the worker's key, {key_setting()} names the new one here too." if "worker's key" in why else "", reason="held")
    code = _alone(a, out, owner, schema, environment, journal, admin) if a.what in ALONE else _do(a, out, schema, journal, admin)
    if a.what not in (*ALONE, "audit-check", "qualification"):
        try:
            guard.mark()                        # a backup from before this act is known as one from now on. While everything is held it stays as it is
        except DexraflowError as e:
            print(f"It was done. But the journal has no new marker: {mask(e)}", file=sys.stderr)
    return code


def _init(folder: Path | None, owner: str, schema: str, environment: str, staff: str, out: Callable[[str], None]) -> int:
    """The worker's key, the journal and the list of approvers are made in the folder, or are where their settings say: at AWS. It can be run again when it did not come to its end there."""
    elsewhere = {k: v for k in ("DEXRAFLOW_JOURNAL", "DEXRAFLOW_APPROVERS") if (v := os.environ.get(k, "")).startswith("s3://")}
    service, made = os.environ.get("DEXRAFLOW_KMS_KEY", ""), []
    if folder is None and (len(elsewhere) < 2 or not service):
        raise DexraflowError("DX102", "Say in which folder the worker's key, the journal and the list of approvers are to be made",
                             fix="Or name all three at AWS: DEXRAFLOW_KMS_KEY, and s3://... in DEXRAFLOW_JOURNAL and DEXRAFLOW_APPROVERS.")
    if folder:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.stat().st_mode & 0o077:
            raise DexraflowError("DX102", f"Others on this computer can open {folder}", "The worker's key and the list of approvers belong there.", f"Run: chmod 700 {folder}")
    db.install(owner, schema, environment)
    if folder:
        if not service:
            make_key(folder)
            made = ["worker.key", "worker.pub"]
        for setting, name, content in (("DEXRAFLOW_JOURNAL", "journal", ""), ("DEXRAFLOW_APPROVERS", "approvers.json", "{}")):
            if setting not in elsewhere:
                with open(os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                    f.write(content)
                made.append(name)
    introduce(open_journal(elsewhere.get("DEXRAFLOW_JOURNAL") or f"{folder}/journal", step=slowly(_aloud)), db.about(owner, schema), worker_key() if service else fingerprint(Path(f"{folder}/worker.pub").read_bytes()), f"staff {staff}")
    if "DEXRAFLOW_APPROVERS" in elsewhere:       # last, and never over one that is there
        file = open_file(elsewhere["DEXRAFLOW_APPROVERS"])
        assert isinstance(file, S3File)
        try:
            file.replace("{}", None)
        except DexraflowError:
            _listed(file)                        # it came to its end before
            out(f"{file} was there already, and stays as it is.")
    out("Made the tables" + (f", and in {folder}: {', '.join(made)}" if made else "") + "".join(f", and {v}" for v in elsewhere.values()))
    return 0


def _alone(a: argparse.Namespace, out: Callable[[str], None], owner: str, schema: str, environment: str, journal: Any, admin: Admin) -> int:
    if a.what == "upgrade":
        key = worker_key()
        if not key:
            raise DexraflowError("DX102", "The worker's key is not known", "The journal notes which one it is.", "Set DEXRAFLOW_WORKER_PUB, or DEXRAFLOW_KMS_KEY.")
        new = db.upgrade(owner, schema, environment)
        if a.new_worker_key:
            admin.other_kms_key(key)
        before = any(e["what"] == SERVER and e.get("key") == key for e in journal.entries(0))
        try:
            new_note = introduce(journal, db.about(owner, schema), key, admin.who, a.new_worker_key)
        except DexraflowError as e:
            if a.new_worker_key and getattr(e, "maybe_noted", False):       # "until it ends without an error" would never come: a key that counts already is one
                e.fix = "It is not known whether the new key was noted. Run this again. When it then says that the journal names this key already, it was: go on."
            raise
        if a.new_worker_key and not new_note:
            since = next(e for e in reversed(journal.entries(0)) if e["what"] == SERVER)
            raise DexraflowError("DX102", f"The journal names this key of the worker already, since {since['at'][:16].replace('T', ' ')} UTC (by {since.get('by', '')})",
                                 fix=f"If that is the new one, this was done before: go on. If not, let {key_setting()} name the new one, and run this again.")
        if before and a.new_worker_key:
            out(f"The journal named this key before: the worker goes back to it. If that is not what you want, let {key_setting()} name the new one, and run this again.")
        out("The database is now at this version." if new else "The database was at this version already.")
    elif a.what == "restored":
        said = restored(owner, _need("DEXRAFLOW_WORKER_DSN"), schema, journal, _listed(open_file(_need("DEXRAFLOW_APPROVERS"))), admin.who, _copied())
        for x in said["repeated"]:
            out(f"Customer {x['customer']}: again {x['what']} " + ", ".join(f"{k} {v}" for k, v in x.items() if k not in ("customer", "what", "at")))
        if said["gone"]:
            out(f"These customers came after the backup, and are gone: {', '.join(map(str, said['gone']))}. Their numbers are not given out again.")
        out("Every API key, session, job and open plan is over, and every customer is paused. Nobody can log in.\nNow look: do the people, their roles, the accounts and the targets of each customer fit to what they should be? "
            "Then: dexraflow-server checked")
    else:
        checked(owner, schema, journal, admin.who)
        out("People can log in again. Every customer is still paused. For each: dexraflow-server resume CUSTOMER")
        if environment not in qualification.WITHOUT:
            out("It is still the same server, so the record of its security requirements counts again from now on. Before the first `resume`, look whether each one still holds for this database: dexraflow-server qualification")
    return 0


def _copied() -> Callable[[int], int] | None:
    if not (where := os.environ.get("DEXRAFLOW_AUDIT_COPY")):
        return None
    store = audit_copy.open_copy(where)
    return lambda tenant: audit_copy.last_number(store, tenant)


def _qualification(a: argparse.Namespace, out: Callable[[str], None], schema: str, journal: Any) -> int:
    about, record = db.about(_need("DEXRAFLOW_WORKER_DSN"), schema), qualification.named()
    server = (about["server"], about["environment"])
    if server[1] in qualification.WITHOUT:
        raise DexraflowError("DX102", f"This is a {server[1]} server, and only a server for customers has a record", "A test server writes only to the accounts in DEXRAFLOW_TEST_ACCOUNTS.", "Run this with the settings of the server for customers.")
    if a.template:
        out(qualification.template(server[0]))
        return 0
    found = qualification.look(record, server)
    out("\n".join(qualification.report(found, server, max((e["at"][:10] for e in journal.entries(0) if e["what"] == RESTORED), default=""), about["hold"])))
    return 1 if found.why else 0


def _do(a: argparse.Namespace, out: Callable[[str], None], schema: str, journal: Any, admin: Admin) -> int:
    if a.what == "qualification":
        return _qualification(a, out, schema, journal)
    if a.what == "approver":
        if bool(a.signing_key) == a.remove:
            raise DexraflowError("DX602", "Give --signing-key, or --remove")
        admin.listed(open_file(_need("DEXRAFLOW_APPROVERS")), a.customer, a.person, None if a.remove else a.signing_key.read_text(encoding="utf-8"))
        out(f"p{a.person} of customer {a.customer} is {'no longer' if a.remove else 'now'} on the worker's list.")
    elif a.what == "reseal":                    # as the worker too: nobody else can open them
        from .run import opener
        from .tokens import reseal
        keys = opener()
        if keys.name != next((e.get("key") for e in reversed(journal.entries(0)) if e["what"] == SERVER), None):       # the first look compared what the API locks with, and that can be set too
            raise DexraflowError("DX102", "The key that this would lock everything with is not the one that the journal names", fix="Nothing was changed. " + (
                "Look at DEXRAFLOW_KMS_KEY." if os.environ.get("DEXRAFLOW_KMS_KEY") else "DEXRAFLOW_WORKER_KEY has to name the new key's file first, and then the old one's, with a colon between them."))
        n, left = reseal(_need("DEXRAFLOW_WORKER_DSN"), schema, a.customer, keys)
        with Upkeep(_need("DEXRAFLOW_WORKER_DSN"), schema, a.customer, journal, admin.who) as one:
            one.store.note(admin.who, "resealed", f"{n} connections" + (f", not {', '.join(left)}" if left else ""))
        out(f"Locked {n} connections with the key that counts now.")
        if left:
            out("Not these, so keep the old key:" + "".join(f"\n  {service}: {why}." for service, why in left.items()))
            return 1
    elif a.what in ("purge", "forget"):          # as the worker, so that the database keeps the customers apart here too
        with Upkeep(_need("DEXRAFLOW_WORKER_DSN"), schema, a.customer, journal, admin.who) as one:
            if a.what == "purge":
                out(f"Removed the values of {one.purge(a.days)} records that ended more than {a.days} days ago.")
                return 0
            said = one.forget(a.contact)
        out(f"Removed everything about contact {a.contact} from {said['rows']} records. Remove them from HubSpot and from the executions of n8n too: what is there can be read again.")
        if said["left"]:
            out(f"Not from {', '.join(said['left'])}: " + ("that waits, because the customer is paused. Resume them, and run this again after some minutes." + (" Or have the job stopped." if any(x.startswith("job") for x in said["left"]) else "")
                                                            if said["paused"] else "a worker is at it, or soon will be. Run this again in some minutes."))
            return 1
    elif a.what == "daily":
        where, reader = os.environ.get("DEXRAFLOW_AUDIT_COPY"), ""
        if where:
            store, reader = audit_copy.open_copy(where), _need("DEXRAFLOW_AUDIT_DSN")
        bad = daily(_need("DEXRAFLOW_WORKER_DSN"), schema, journal, admin.who, (lambda t: audit_copy.copy(store, reader, schema, t)) if where else None, a.days, a.interrupted, out=out)
        if not where:
            out("The audit log was not copied: DEXRAFLOW_AUDIT_COPY is not set.")
        return 1 if bad else 0
    elif a.what == "audit-check":
        store, reader, bad = audit_copy.open_copy(_need("DEXRAFLOW_AUDIT_COPY")), _need("DEXRAFLOW_AUDIT_DSN"), 0
        there = customers(reader, schema)
        for t in there:
            n, wrong = audit_copy.check(store, reader, schema, t, journal)
            bad += len(wrong)
            out(f"Customer {t}: {n} lines compared" + "".join(f"\n  {x}" for x in wrong))
        for t in audit_copy.vanished(store, there, journal):
            bad += 1
            out(f"Customer {t}: is in the copy, but not in the database any more, and the journal does not say that they were removed")
        return 1 if bad else 0
    elif a.what == "customer":
        out(f"Customer {admin.add_customer(a.name)}")
    elif a.what == "person":
        n = admin.add_person(a.customer, a.issuer, a.subject, a.name, a.role, a.signing_key.read_text(encoding="utf-8") if a.signing_key else "")
        out(f"Person {n}" + (". Their approvals count once `dexraflow-server approver` puts the key on the worker's list too." if APPROVER in a.role else ""))
    elif a.what == "person-off":
        admin.turn_off(a.customer, a.person)
        out(f"Person {a.person} is off. Now remove them from the worker's list too: dexraflow-server approver {a.customer} {a.person} --remove")
    elif a.what == "roles":
        admin.set_roles(a.customer, a.person, sorted(set(a.role)))
        out(f"Person {a.person} has the roles {', '.join(sorted(set(a.role))) or 'none'}.")
    elif a.what == "four-eyes":
        admin.four_eyes(a.customer, a.how == "on")
        out(f"Whoever asked for a plan {'cannot' if a.how == 'on' else 'can'} approve it.")
    elif a.what == "key":
        out(admin.add_key(a.customer, a.person, a.name, a.role, a.days))
        print("This is the only time it is shown.", file=sys.stderr)
    elif a.what == "key-off":
        admin.key_off(a.customer, a.key)
        out(f"Key {a.key} is off.")
    elif a.what == "release":
        login = admin.has_login(a.service, a.account)
        out(f"{a.service} {a.account} was taken from customer {admin.release(a.service, a.account)}, and can be connected by another one.")
        if login:
            out(LOGIN_LEFT + " Do that before the account is connected again: it ends the new login too.")
    elif a.what in ("allow", "forbid"):
        getattr(admin, a.what)(a.customer, a.service, a.target)
        out(f"{a.service} {a.target}: {'may be written to' if a.what == 'allow' else 'is not written to any more'}.")
    elif a.what == "company":
        admin.same_company(a.customer, a.other)
        out(f"Customers {a.customer} and {a.other} are one company, and may use the same n8n server.")
    elif a.what == "signup":
        admin.signup(a.how, a.a_day)
        out({"off": "Nobody can make a project.", "invite": "Whoever has an invite can make a project.", "open": "Everybody with a login can make a project."}[a.how])
    elif a.what == "invite":
        out(admin.invite(a.note, a.days))
        print(f"For one project, within {a.days} days. This is the only time it is shown.", file=sys.stderr)
    elif a.what == "remove-customer":
        login = admin.remove_customer(a.customer, a.yes_delete)
        out(f"Customer {a.customer} and everything of theirs is deleted. Take their approvers off the worker's list too.")
        if login:
            out(LOGIN_LEFT + " Ask them to do that.")
    else:
        admin.pause(a.customer, a.what == "pause")
        out(f"Customer {a.customer} is {'paused' if a.what == 'pause' else 'running'}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
