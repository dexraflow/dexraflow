"""What a customer set up: policies, connections, and where Dexraflow may write. For one customer, like everything that a connection reads."""
from __future__ import annotations

import json
from typing import Any, Callable, NamedTuple

import psycopg2

from ..errors import DexraflowError
from ..recovery import policy as policies
from ..recovery.model import digest
from .db import Connection
from .jobs import REVOKE
from .tokens import REMOVED, missing

SERVICES = ("n8n", "hubspot", "lemlist", "slack")


def look_key(version: int) -> str:
    """The word by which the look of this version is found. It has a space, so no customer can send the same as an Idempotency-Key."""
    return f"look {version}"


class Stored(NamedTuple):
    """A connection as the worker gets it."""
    address: str
    account: str
    sealed: str
    at: Any                             # when it was connected. A renewed login does not change that
    confirmed: bool                     # otherwise the worker has to open the account with it before it uses it
    kind: str                           # "key", or "oauth" for a login at HubSpot
    scopes: str
    broken: str


class Store:
    def __init__(self, connect: Callable[[], Connection]):
        self._c = connect()

    def close(self) -> None:
        self._c.close()

    def _write(self, sql: str, args: tuple) -> Any:
        def one(run: Callable[..., Any]) -> Any:
            q = run(sql, args)
            return q.fetchall() if q.description else q.rowcount
        return self._together(one)

    def _together(self, what: Callable[[Callable[..., Any]], Any]) -> Any:
        """All of it or nothing, after whoever writes for this customer now."""
        try:
            self._c.begin()
            out = what(self._c.execute)
            self._c.execute("commit")
            return out
        except BaseException as e:
            self._c.execute("rollback")
            if isinstance(e, psycopg2.Error) and not isinstance(e, (psycopg2.errors.UniqueViolation, psycopg2.errors.RaiseException)):
                raise DexraflowError("DX502", f"The server's database is not available ({type(e).__name__})", fix="Try again.") from e
            raise

    def _rows(self, sql: str, args: tuple = ()) -> list:
        try:
            return self._c.execute(sql, args).fetchall()
        except psycopg2.Error as e:
            raise DexraflowError("DX502", f"The server's database is not available ({type(e).__name__})", fix="Try again.") from e

    def note(self, who: str, what: str, about: str = "", *more: tuple[str, str]) -> None:
        """In the audit log, and `more` lines together with it. It never holds a lead's values."""
        lines = [(what, about), *more]
        self._write("insert into audit_log (who, what, about) values " + ",".join(["(?,?,?)"] * len(lines)), tuple(x for line in lines for x in (who, *line)))

    def was_noted(self, who: str, what: str, about: str) -> bool:
        return bool(self._rows("select 1 from audit_log where who=? and what=? and about=? limit 1", (who, what, about)))

    # -- policies: each version is kept, and the newest one of a name counts ----------
    def policies(self) -> list[dict]:
        rows = self._rows("select distinct on (name) id, name, digest, enabled, by_whom, created_at from policy_versions order by name, id desc")
        return [dict(zip(("version", "name", "digest", "enabled", "by", "at"), r)) for r in rows]

    def policy(self, name: str) -> dict | None:
        rows = self._rows("select id, name, digest, enabled, body from policy_versions where name=? order by id desc limit 1", (name,))
        return dict(zip(("version", "name", "digest", "enabled", "body"), rows[0])) if rows else None

    def policy_versions(self, name: str) -> list[dict]:
        """The newest first."""
        rows = self._rows("select id, digest, enabled, by_whom, created_at from policy_versions where name=? order by id desc limit 200", (name,))
        return [dict(zip(("version", "digest", "enabled", "by", "at"), r)) for r in rows]

    def policy_in_use(self, name: str) -> dict:
        """As it is stored. To read it takes longer, and is the worker's work."""
        found = self.policy(name)
        if not found:
            raise DexraflowError("DX602", f"There is no policy {name}", reason="not_found")
        if not found["enabled"]:
            raise DexraflowError("DX602", f"The policy {name} is switched off", fix="Send it again to switch it on.", reason="policy_off")
        return found

    def usable_policy(self, name: str) -> policies.Policy:
        return policies.parse(self.policy_in_use(name)["body"], "")

    def stored_already(self, name: str, body: str, by: str, instead_of: int | None, run: Callable[..., Any] | None = None) -> bool:
        """Refuses what somebody began to write from another version than the newest one: it would undo what a colleague did since, also
        switch a policy on that they switched off. True when it is the newest one: whoever stored it did not get the answer, and sends it again."""
        if instead_of is None:
            return False
        r = (run or self._c.execute)("select id, enabled, body, by_whom from policy_versions where name=? order by id desc limit 1", (name,)).fetchone()
        if (r[0] if r else 0) == instead_of:
            return False
        if not r:
            raise DexraflowError("DX602", f"There is no policy {name} yet", fix="Store it as a new one.", reason="other_version")
        if r[1] and (r[2], r[3]) == (body, by):
            return True
        raise DexraflowError("DX602", f"{r[3]} {'stored' if r[1] else 'switched off'} the policy {name}, as version {r[0]}" + (" after you began to write" if instead_of else ". So it is not a new one"),
                             fix="Look at that version first. Then store your text in its place, or leave it." if instead_of else "Open that policy and change it there, or give yours another name.", reason="other_version")

    def add_policy(self, body: str, by: str, instead_of: int | None = None) -> dict:
        """A new version, and with it its line in the audit log and the job that looks for failed executions. One is never there without the other: a policy that is
        switched on while nobody looks would seem to say that all is well. `instead_of`: the version that the text began from, 0 for a new policy."""
        p = policies.parse(body, "")

        def add(run: Callable[..., Any]) -> None:
            if self.stored_already(p.name, body, by, instead_of, run):          # here, where nobody else can store one in between
                return
            version = run("insert into policy_versions (name, digest, body, enabled, by_whom) values (?,?,?,true,?) returning id", (p.name, p.digest, body, by)).fetchone()[0]
            run("insert into audit_log (who, what, about) values (?,'policy_stored',?)", (by, f"{p.name} version {version}"))
            look = {"policy": p.name, "version": version}
            run("insert into jobs (kind, request, by_whom, idempotency_key, request_digest) values ('detect',?,'Dexraflow',?,?)", (json.dumps(look), look_key(version), digest(["detect", look])))
        self._together(add)
        return self.policy(p.name) or {}

    def disable_policy(self, name: str, by: str) -> dict:
        found = self.policy(name)
        if not found:
            raise DexraflowError("DX602", f"There is no policy {name}", reason="not_found")
        if found["enabled"]:
            self._write("insert into policy_versions (name, digest, body, enabled, by_whom) values (?,?,?,false,?)", (name, found["digest"], found["body"], by))
        return self.policy(name) or {}

    def versions(self) -> policies.PolicyVersions:
        """Where the engine finds the policy of a plan again."""
        def newest(name: str) -> str | None:
            found = self.policy(name)
            return found["body"] if found and found["enabled"] else None

        def text_of(digest: str) -> str | None:
            rows = self._rows("select body from policy_versions where digest=? order by id desc limit 1", (digest,))
            return rows[0][0] if rows else None
        return policies.PolicyVersions(newest, text_of)

    # -- connections: a key goes in, and never comes out again here -------------------
    def connections(self) -> list[dict]:
        """`confirmed` says whether the key has opened that account. For a login at HubSpot also what it was not given, and whether it is over (`broken`)."""
        rows = self._rows("select service, address, by_whom, created_at, confirmed_at is not null, kind, scopes, broken from connections where broken <> ? order by service", (REMOVED,))
        return [{**dict(zip(("service", "address", "by", "at", "confirmed", "kind"), r)), "missing": missing(r[6]) if r[5] == "oauth" else [], "broken": r[7]} for r in rows]

    def connect_service(self, service: str, address: str, account: str, sealed: str, by: str) -> None:
        """`account` is what can belong to one customer only: for n8n its server, whatever the rest of the address says.
        It belongs to nobody until the worker has opened it with the key: a name alone can be written by anybody."""
        # Not "on conflict do update": that would need the right to read the sealed key, which the API's user does not have.
        def put(run: Callable[..., Any]) -> None:
            if not run("update connections set address=?, account=?, sealed=?, by_whom=?, created_at=clock_timestamp(), kind='key', scopes='', token_ends=null, renewed_at=null, broken='' where service=?", (address, account, sealed, by, service)).rowcount:
                run("insert into connections (service, address, account, sealed, by_whom) values (?,?,?,?,?)", (service, address, account, sealed, by))
            run("insert into audit_log (who, what, about) values (?,'connected',?)", (by, service))
        self._together(put)

    def pending(self, service: str, person: int, session: str) -> dict | None:
        """The account that this person opened in this session of the browser, and did not say yes to yet."""
        rows = self._rows("select service, account, shown, scopes, ends_at from pending_connections where service=? and person=? and session=? and ends_at > clock_timestamp()", (service, person, session))
        return {**dict(zip(("service", "account", "shown"), rows[0])), "scopes": rows[0][3].split(), "missing": missing(rows[0][3]), "ends_at": rows[0][4]} if rows else None

    def put_pending(self, service: str, account: str, shown: str, scopes: str, sealed: str, person: int, session: str, minutes: int) -> None:
        def put(run: Callable[..., Any]) -> None:
            run("delete from pending_connections where service=?", (service,))
            run("insert into pending_connections (service, account, shown, scopes, sealed, person, session, ends_at) values (?,?,?,?,?,?,?, clock_timestamp() + make_interval(mins => ?))",
                (service, account, shown, scopes, sealed, person, session, minutes))
        self._together(put)

    def take_pending(self, service: str, account: str, person: int, session: str, by: str) -> bool:
        """It becomes the connection, when it is the account that this person was shown. False when there is nothing to say yes to."""
        def take(run: Callable[..., Any]) -> bool:
            got = run("select connection_take(?, ?, ?, ?)", (service, person, session, by)).fetchone()[0]
            if got is not None and got != account:          # and with this error nothing of it happened
                raise DexraflowError("DX602", "This is not the account that was opened at HubSpot", fix="Look at the account that is shown, and connect it again if it is not yours.", reason="other_account")
            if got is not None:                 # together: there is nothing to say yes to a second time
                run("insert into audit_log (who, what, about) values (?,'connected',?)", (by, service))
            return got is not None
        return self._together(take)

    def confirm(self, service: str, at: Any) -> bool:
        """For the worker: the key opened the account. From now on it is this customer's. False when that connection is not there any more:
        it was exchanged or removed in the meantime, so nobody knows whose the account is."""
        try:
            return bool(self._write("update connections set confirmed_at=clock_timestamp() where service=? and created_at=?", (service, at)))
        except psycopg2.errors.UniqueViolation as e:
            raise DexraflowError("DX602", f"This {service} account cannot be used here", "An account belongs to one customer of this server.", "Write to Dexraflow if it is yours.",
                                 reason="account_taken") from e

    def disconnect(self, service: str, by: str = "Dexraflow") -> bool:
        return bool(self.leave(service, by))

    def leave(self, service: str, by: str = "Dexraflow") -> str:
        """Remove a connection: "" when there is none, else which kind it was. A key is gone at once. A login at HubSpot has to be withdrawn there first, which
        only the worker can: from now on nobody sees or uses it, and the job that takes it away is made in the same step."""
        def end(run: Callable[..., Any]) -> str:
            if run("update connections set broken=?, created_at=clock_timestamp() where service=? and kind='oauth' and broken <> ?", (REMOVED, service, REMOVED)).rowcount:
                run("insert into jobs (kind, request, by_whom, request_digest) values (?,?,?,'')", (REVOKE, json.dumps({"service": service}), by))
                kind = "oauth"
            elif run("delete from connections where service=? and broken <> ?", (service, REMOVED)).rowcount:
                kind = "key"
            else:
                return ""
            run("insert into audit_log (who, what, about) values (?,'disconnected',?)", (by, service))
            return kind
        return self._together(end)

    def forget(self, service: str, at: Any) -> None:
        """For the worker: the login of a removed connection was withdrawn. Its row goes, unless something new was connected in its place."""
        self._write("delete from connections where service=? and created_at=? and broken=?", (service, at, REMOVED))

    def taken(self, service: str, account: str) -> bool:
        """For the worker, before it sends anything there: does it belong to somebody else? The database says yes or no, and not to whom."""
        return bool(self._rows("select taken(?, ?)", (service, account))[0][0])

    def sealed(self, removed: bool = False) -> dict[str, Stored]:
        """For the worker, in one question: a connection can be exchanged between two. The API's user is refused by the database."""
        rows = self._rows("select service, address, account, sealed, created_at, confirmed_at is not null, kind, scopes, broken from connections where (broken = ?) = ?", (REMOVED, removed))
        return {r[0]: Stored(*r[1:]) for r in rows}

    def allowed(self, service: str) -> set[str]:
        return {r[0] for r in self._rows("select target from allowed_targets where service=?", (service,))}

    def reach(self) -> tuple:
        """Everything that decides where a job may write. When it changes, a job that runs has to begin anew with what counts now."""
        return (self._rows("select service, target from allowed_targets order by 1, 2"), self._rows("select service, address, created_at from connections where broken <> ? order by 1", (REMOVED,)))

    def start(self, policy: policies.Policy) -> tuple[Any, Any]:
        """For the engine: since when this customer has had the newest account that the policy uses, and when the database was last put back. An account can
        have belonged to somebody else, or been looked after in another way, until it was connected. A new key for the same account does not count as a new one."""
        used = ("n8n", "hubspot", *(["lemlist"] if policy.enrollment else []), *(["slack"] if policy.message else []))
        (restored,), = self._rows("select repairs_from from tenants")
        connected = [at for s, at in self._rows("select service, since from connections where broken <> ?", (REMOVED,)) if s in used]
        return max(connected, default=None), restored

    def paused(self) -> bool:
        return bool(self._rows("select 1 from tenants where paused"))

    # -- who asked --------------------------------------------------------------------
    def still_allowed(self, person: int | None, key: int | None, role: str = "") -> bool:
        """Is whoever asked for a job still turned on, and may they still ask for it? A job of the server itself names nobody."""
        if person is not None and not self._rows("select 1 from people where id=? and off_at is null and (?='' or ?=any(roles))", (person, role, role)):
            return False
        return key is None or bool(self._rows("select 1 from api_keys where id=? and off_at is null and expires_at > clock_timestamp()", (key,)))
