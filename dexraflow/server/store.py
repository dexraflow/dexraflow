"""What a customer set up: policies, connections, and where Dexraflow may write. For one customer, like everything that a connection reads."""
from __future__ import annotations

import json
from typing import Any, Callable

import psycopg2

from ..errors import DexraflowError
from ..recovery import policy as policies
from ..recovery.model import digest
from .db import Connection

SERVICES = ("n8n", "hubspot", "lemlist", "slack")


def look_key(version: int) -> str:
    """The word by which the look of this version is found. It has a space, so no customer can send the same as an Idempotency-Key."""
    return f"look {version}"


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
            if isinstance(e, psycopg2.Error) and not isinstance(e, psycopg2.errors.UniqueViolation):
                raise DexraflowError("DX502", f"The server's database is not available ({type(e).__name__})", fix="Try again.") from e
            raise

    def _rows(self, sql: str, args: tuple = ()) -> list:
        try:
            return self._c.execute(sql, args).fetchall()
        except psycopg2.Error as e:
            raise DexraflowError("DX502", f"The server's database is not available ({type(e).__name__})", fix="Try again.") from e

    def note(self, who: str, what: str, about: str = "") -> None:
        """In the audit log. It never holds a lead's values."""
        self._write("insert into audit_log (who, what, about) values (?,?,?)", (who, what, about))

    def was_noted(self, who: str, what: str, about: str) -> bool:
        return bool(self._rows("select 1 from audit_log where who=? and what=? and about=? limit 1", (who, what, about)))

    # -- policies: each version is kept, and the newest one of a name counts ----------
    def policies(self) -> list[dict]:
        rows = self._rows("select distinct on (name) id, name, digest, enabled, by_whom, created_at from policy_versions order by name, id desc")
        return [dict(zip(("version", "name", "digest", "enabled", "by", "at"), r)) for r in rows]

    def policy(self, name: str) -> dict | None:
        rows = self._rows("select id, name, digest, enabled, body from policy_versions where name=? order by id desc limit 1", (name,))
        return dict(zip(("version", "name", "digest", "enabled", "body"), rows[0])) if rows else None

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

    def add_policy(self, body: str, by: str) -> dict:
        """A new version, and with it the job that looks for failed executions. One is never there without the other: a policy that is
        switched on while nobody looks would seem to say that all is well."""
        p = policies.parse(body, "")

        def add(run: Callable[..., Any]) -> None:
            version = run("insert into policy_versions (name, digest, body, enabled, by_whom) values (?,?,?,true,?) returning id", (p.name, p.digest, body, by)).fetchone()[0]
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
        """`confirmed` says whether the key has opened that account."""
        rows = self._rows("select service, address, by_whom, created_at, confirmed_at is not null from connections order by service")
        return [dict(zip(("service", "address", "by", "at", "confirmed"), r)) for r in rows]

    def connect_service(self, service: str, address: str, account: str, sealed: str, by: str) -> None:
        """`account` is what can belong to one customer only: for n8n its server, whatever the rest of the address says.
        It belongs to nobody until the worker has opened it with the key: a name alone can be written by anybody."""
        # Not "on conflict do update": that would need the right to read the sealed key, which the API's user does not have.
        def put(run: Callable[..., Any]) -> None:
            if not run("update connections set address=?, account=?, sealed=?, by_whom=?, created_at=clock_timestamp(), kind='key', scopes='', token_ends=null, renewed_at=null, broken='' where service=?", (address, account, sealed, by, service)).rowcount:
                run("insert into connections (service, address, account, sealed, by_whom) values (?,?,?,?,?)", (service, address, account, sealed, by))
        self._together(put)

    def confirm(self, service: str, at: Any) -> bool:
        """For the worker: the key opened the account. From now on it is this customer's. False when that connection is not there any more:
        it was exchanged or removed in the meantime, so nobody knows whose the account is."""
        try:
            return bool(self._write("update connections set confirmed_at=clock_timestamp() where service=? and created_at=?", (service, at)))
        except psycopg2.errors.UniqueViolation as e:
            raise DexraflowError("DX602", f"This {service} account cannot be used here", "An account belongs to one customer of this server.", "Write to Dexraflow if it is yours.",
                                 reason="account_taken") from e

    def disconnect(self, service: str, by: str = "") -> bool:
        def off(run: Callable[..., Any]) -> bool:
            done = bool(run("delete from connections where service=?", (service,)).rowcount)
            if done:
                run("insert into audit_log (who, what, about) values (?,'disconnected',?)", (by, service))
            return done
        return self._together(off)

    def sealed(self) -> dict[str, tuple[str, str, Any]]:
        """For the worker: service -> (address, sealed key, when it was connected if the worker has to open it before it uses it). In one
        question: a connection can be exchanged between two. The API's user is refused by the database."""
        return {s: (a, k, new) for s, a, k, new in self._rows("select service, address, sealed, case when confirmed_at is null then created_at end from connections")}

    def allowed(self, service: str) -> set[str]:
        return {r[0] for r in self._rows("select target from allowed_targets where service=?", (service,))}

    def reach(self) -> tuple:
        """Everything that decides where a job may write. When it changes, a job that runs has to begin anew with what counts now."""
        return (self._rows("select service, target from allowed_targets order by 1, 2"), self._rows("select service, address, created_at from connections order by 1"))

    def start(self, policy: policies.Policy) -> tuple[Any, Any]:
        """For the engine: when the newest account that the policy uses was connected, and when the database was last put back. An account can have
        belonged to somebody else, or been looked after in another way, until it was connected."""
        used = ("n8n", "hubspot", *(["lemlist"] if policy.enrollment else []), *(["slack"] if policy.message else []))
        (restored,), = self._rows("select repairs_from from tenants")
        connected = [at for s, at in self._rows("select service, created_at from connections") if s in used]
        return max(connected, default=None), restored

    def paused(self) -> bool:
        return bool(self._rows("select 1 from tenants where paused"))

    # -- who asked --------------------------------------------------------------------
    def still_allowed(self, person: int | None, key: int | None, role: str = "") -> bool:
        """Is whoever asked for a job still turned on, and may they still ask for it? A job of the server itself names nobody."""
        if person is not None and not self._rows("select 1 from people where id=? and off_at is null and (?='' or ?=any(roles))", (person, role, role)):
            return False
        return key is None or bool(self._rows("select 1 from api_keys where id=? and off_at is null and expires_at > clock_timestamp()", (key,)))
