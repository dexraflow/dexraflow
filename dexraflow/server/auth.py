"""Who is asking. A person comes with a login of the login service, a program with an API key. Both are looked up at every
request, so turning one off counts at once. The customer comes from the login or the key, never from the request.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

import jwt
import psycopg2

from ..errors import DexraflowError
from ..http import Session
from .db import API, Connection, _name, open_to

VIEWER, OPERATOR, APPROVER, ADMIN, EVENTS = "viewer", "operator", "approver", "admin", "events"
FOR_KEYS = (VIEWER, OPERATOR, EVENTS)
KEYS_FRESH, KEYS_LAST, KEYS_AGAIN = 300, 3600, 30      # seconds: read the keys of the login service again, use them when it does not answer, and ask at most so often
log = logging.getLogger("dexraflow.server")
ALGORITHMS = ["RS256", "ES256", "EdDSA"]        # never one with a shared secret, whatever a token says about itself


class NotSignedIn(DexraflowError):
    def __init__(self, reason: str = "not_signed_in"):
        super().__init__("DX602", "No valid login or API key", "It is missing, over, turned off, or not for this server.", "Log in again, or ask an admin for a new key.", reason)


class NotAllowed(DexraflowError):
    def __init__(self, need: str):
        super().__init__("DX602", f"This needs the role {need}" + (", which only a person can have" if need in (APPROVER, ADMIN) else ""), "", "Ask an admin of your project.", "role_missing")


@dataclass(frozen=True)
class Caller:
    tenant: int
    person: int                         # for a program, whoever it belongs to
    name: str
    roles: frozenset[str]
    key: int | None = None

    @property
    def is_person(self) -> bool:
        return self.key is None

    @property
    def label(self) -> str:
        return f"{self.name} [p{self.person}]" if self.is_person else f"{self.name} [p{self.person}, key {self.key}]"

    def need(self, role: str) -> None:
        if role not in self.roles or role in (APPROVER, ADMIN) and not self.is_person:
            raise NotAllowed(role)


def person_in(label: str) -> int | None:
    """Whose name a plan or job carries: the person, also when a program of theirs asked."""
    m = re.search(r"\[p(\d+)(?:, key \d+)?\]$", label or "")
    return int(m[1]) if m else None


def new_key(tenant: int, number: int) -> tuple[str, str]:
    """(the key, which is shown once, and what is stored of it)."""
    key = f"dxk_{tenant}_{number}_{secrets.token_urlsafe(32)}"
    return key, hashlib.sha256(key.encode()).hexdigest()


class Logins:
    """Checks the tokens of one login service (OpenID Connect)."""

    def __init__(self, issuer: str, audience: str, key_for: Callable[[str], Any] | None = None):
        self.issuer, self.audience = issuer, audience
        self._key_for = key_for or self._find
        self._keys: dict[str, Any] = {}
        self._read, self._tried, self._lock = float("-inf"), float("-inf"), threading.Lock()

    def _find(self, token: str) -> Any:
        """The key that this token names. The login service is asked every few minutes, and for a name that is not known at most
        every half minute: anybody can write a name into a token, and must not make this server ask as often as they like."""
        kid = str(jwt.get_unverified_header(token).get("kid") or "")
        if (key := self._keys.get(kid)) and time.monotonic() - self._read < KEYS_FRESH:       # most of the time, and without waiting for anybody
            return key
        with self._lock:
            now = time.monotonic()
            if (kid not in self._keys or now - self._read > KEYS_FRESH) and now - self._tried >= KEYS_AGAIN:
                self._tried = now
                try:
                    self._keys, self._read = self._fetch(), now
                except Exception as e:          # noqa: BLE001  the text can hold anything
                    log.warning("the login service did not send its keys: %s", type(e).__name__)
            if kid in self._keys and now - self._read <= KEYS_LAST:
                return self._keys[kid]
            if self._read < self._tried:        # not "no": it could not be checked
                raise DexraflowError("DX502", "The login service does not answer, so logins cannot be checked", fix="Try again in a minute.")
        raise NotSignedIn()

    def _fetch(self) -> dict[str, Any]:
        s = Session(most=1024 * 1024)
        where = s.get(f"{self.issuer.rstrip('/')}/.well-known/openid-configuration", timeout=10, allow_redirects=False).json()
        if where.get("issuer") != self.issuer or not str(where.get("jwks_uri", "")).startswith("https://"):
            raise ValueError("another issuer")
        found = s.get(where["jwks_uri"], timeout=10, allow_redirects=False).json()
        return {str(k.key_id): k.key for k in jwt.PyJWKSet.from_dict(found).keys if k.key_id and k.public_key_use in (None, "sig")}

    def subject(self, token: str) -> str:
        try:
            said = jwt.decode(token, self._key_for(token), algorithms=ALGORITHMS, issuer=self.issuer, audience=self.audience, options={"require": ["exp", "iat", "iss", "aud", "sub"]})
        except (NotSignedIn, DexraflowError):
            raise
        except Exception as e:                  # whatever is wrong with it, it is no login
            raise NotSignedIn() from e
        return str(said["sub"])


class Auth:
    def __init__(self, dsn: str, schema: str, logins: Logins | None):
        self._dsn, self._schema, self._logins = dsn, schema, logins

    def asks(self, request: Any) -> Caller:
        """Whoever sent this request."""
        return self.caller(request.headers.get("authorization"))

    def caller(self, header: str | None) -> Caller:
        m = re.fullmatch(r"Bearer ([A-Za-z0-9._~+/=-]{20,4000})", header or "")
        if not m:
            raise NotSignedIn()
        try:
            return self._program(m[1]) if m[1].startswith("dxk_") else self._somebody(m[1])
        except psycopg2.Error as e:
            raise DexraflowError("DX502", f"The server's database is not available ({type(e).__name__})", fix="Try again.") from e

    def _program(self, key: str) -> Caller:
        m = re.fullmatch(r"dxk_([1-9]\d{0,17})_([1-9]\d{0,17})_[A-Za-z0-9_-]{43}", key)
        if not m:
            raise NotSignedIn()
        tenant, number = int(m[1]), int(m[2])
        c = Connection(self._dsn, tenant, self._schema)
        try:
            row = c.execute("select k.hash, k.name, k.roles, k.person, p.roles from api_keys k join people p on p.tenant = k.tenant and p.id = k.person "
                            "where k.id=? and k.off_at is null and k.expires_at > clock_timestamp() and p.off_at is null", (number,)).fetchone()
        finally:
            c.close()
        if not hmac.compare_digest(hashlib.sha256(key.encode()).hexdigest(), row[0] if row else "0" * 64):
            raise NotSignedIn()
        return Caller(tenant, int(row[3]), row[1], frozenset(row[2]) & frozenset(FOR_KEYS) & (frozenset(row[4]) | {EVENTS}), number)      # what the person lost, their programs lost too

    def _somebody(self, token: str) -> Caller:
        if not self._logins:
            raise NotSignedIn()
        subject = self._logins.subject(token)
        c = open_to(self._dsn)
        try:
            with c, c.cursor() as q:
                q.execute(f"select tenant, person from {_name(self._schema)}.login(%s, %s)", (self._logins.issuer, subject))
                found = q.fetchone()
        finally:
            c.close()
        if not found:
            raise NotSignedIn()
        own = Connection(self._dsn, int(found[0]), self._schema)
        try:
            row = own.execute("select name, roles from people where id=? and off_at is null", (int(found[1]),)).fetchone()
        finally:
            own.close()
        if not row:
            raise NotSignedIn()
        return Caller(int(found[0]), int(found[1]), row[0], frozenset(row[1]))


__all__ = ["API", "Auth", "Caller", "Logins", "NotAllowed", "NotSignedIn", "new_key", "person_in"]
