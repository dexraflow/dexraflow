"""What a customer set up: policies, connections, and where Dexraflow may write. For one customer, like everything that a connection reads."""
from __future__ import annotations

from typing import Any, Callable

import psycopg2

from ..errors import DexraflowError
from ..recovery import policy as policies
from .db import Connection

SERVICES = ("n8n", "hubspot", "lemlist", "slack")


class Store:
    def __init__(self, connect: Callable[[], Connection]):
        self._c = connect()

    def close(self) -> None:
        self._c.close()

    def _write(self, sql: str, args: tuple) -> Any:
        try:
            self._c.begin()
            q = self._c.execute(sql, args)
            out = q.fetchall() if q.description else q.rowcount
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

    # -- policies: each version is kept, and the newest one of a name counts ----------
    def policies(self) -> list[dict]:
        rows = self._rows("select distinct on (name) id, name, digest, enabled, by_whom, created_at from policy_versions order by name, id desc")
        return [dict(zip(("version", "name", "digest", "enabled", "by", "at"), r)) for r in rows]

    def policy(self, name: str) -> dict | None:
        rows = self._rows("select id, name, digest, enabled, body from policy_versions where name=? order by id desc limit 1", (name,))
        return dict(zip(("version", "name", "digest", "enabled", "body"), rows[0])) if rows else None

    def usable_policy(self, name: str) -> policies.Policy:
        found = self.policy(name)
        if not found:
            raise DexraflowError("DX602", f"There is no policy {name}", reason="not_found")
        if not found["enabled"]:
            raise DexraflowError("DX602", f"The policy {name} is switched off", fix="Send it again to switch it on.", reason="policy_off")
        return policies.parse(found["body"], "")

    def add_policy(self, body: str, by: str) -> dict:
        p = policies.parse(body, "")
        self._write("insert into policy_versions (name, digest, body, enabled, by_whom) values (?,?,?,true,?)", (p.name, p.digest, body, by))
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
        rows = self._rows("select service, address, by_whom, created_at from connections order by service")
        return [dict(zip(("service", "address", "by", "at"), r)) for r in rows]

    def connect_service(self, service: str, address: str, account: str, sealed: str, by: str) -> None:
        """`account` is what can belong to one customer only: for n8n its server, whatever the rest of the address says."""
        # Not "on conflict do update": that would need the right to read the sealed key, which the API's user does not have.
        try:
            if not self._write("update connections set address=?, account=?, sealed=?, by_whom=?, created_at=clock_timestamp() where service=?", (address, account, sealed, by, service)):
                self._write("insert into connections (service, address, account, sealed, by_whom) values (?,?,?,?,?)", (service, address, account, sealed, by))
        except psycopg2.errors.UniqueViolation as e:
            raise DexraflowError("DX602", f"This {service} account cannot be connected here", "An account belongs to one customer of this server.", "Write to Dexraflow if it is yours.",
                                 reason="account_taken") from e

    def disconnect(self, service: str) -> bool:
        return bool(self._write("delete from connections where service=?", (service,)))

    def sealed(self) -> dict[str, tuple[str, str]]:
        """For the worker: service -> (address, sealed key). The API's user is refused by the database."""
        return {s: (a, k) for s, a, k in self._rows("select service, address, sealed from connections")}

    def allowed(self, service: str) -> set[str]:
        return {r[0] for r in self._rows("select target from allowed_targets where service=?", (service,))}

    # -- who asked --------------------------------------------------------------------
    def still_allowed(self, person: int | None, key: int | None) -> bool:
        """Is whoever asked for a job still turned on? A job of the server itself names nobody."""
        if person is not None and not self._rows("select 1 from people where id=? and off_at is null", (person,)):
            return False
        return key is None or bool(self._rows("select 1 from api_keys where id=? and off_at is null and expires_at > clock_timestamp()", (key,)))
