"""Who is asking. A person comes with a login of the login service or with the session of a browser, a program with an API key. All are
looked up at every request, so turning one off counts at once. The customer comes from the login or the key, never from the request.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable

import jwt
import psycopg2

from ..errors import DexraflowError
from ..http import Session
from ..util import visible
from .db import API, Connection, _name, open_to

VIEWER, OPERATOR, APPROVER, ADMIN, EVENTS = "viewer", "operator", "approver", "admin", "events"
FOR_KEYS = (VIEWER, OPERATOR, EVENTS)
KEYS_FRESH, KEYS_LAST, KEYS_AGAIN = 300, 3600, 30      # seconds: read the keys of the login service again, use them when it does not answer, and ask at most so often
KEYS_WAIT = 1.0                         # and wait at most so long while another request asks it: each one that waits holds a thread, which all customers share
LONGEST = 24 * 3600                     # seconds between the beginning and the end of an access token. A stolen one must not be good for a month
IDLE = 60                               # minutes without a request until a browser has to log in again
KNOWN, LATELY = 10_000, 60              # logins and keys that are remembered as let in, and for how many seconds after each check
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
    session: str = ""                   # the fingerprint of the browser's session, when it came with one

    @property
    def is_person(self) -> bool:
        return self.key is None

    @property
    def label(self) -> str:
        return f"{self.name} [p{self.person}]" if self.is_person else f"{self.name} [p{self.person}, key {self.key}]"

    def need(self, role: str) -> None:
        if role not in self.roles or role in (APPROVER, ADMIN) and not self.is_person:
            raise NotAllowed(role)


@dataclass(frozen=True)
class Login:
    """Somebody whom the login service knows. They may not belong to a project yet."""
    issuer: str
    subject: str
    label: str
    tenant: int | None
    person: int | None
    session: str = ""


def fingerprint(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def label_of(name: Any) -> str:
    """The name from a login, fit to stand in front of "[p3]": one line, nothing invisible, no brackets that would name somebody else. Some login
    services send the email address as the name, and that is not kept."""
    said = "".join(c if visible(c) else " " for c in (name if isinstance(name, str) else "")[:1000]).translate({91: "(", 93: ")"})
    said = " ".join(said.split())[:80].strip()
    return "Somebody" if "@" in said or not said else said


def person_in(label: str) -> int | None:
    """Whose name a plan or job carries: the person, also when a program of theirs asked."""
    m = re.search(r"\[p(\d+)(?:, key \d+)?\]$", label or "")
    return int(m[1]) if m else None


def new_key(tenant: int, number: int) -> tuple[str, str]:
    """(the key, which is shown once, and what is stored of it)."""
    key = f"dxk_{tenant}_{number}_{secrets.token_urlsafe(32)}"
    return key, fingerprint(key)


class Logins:
    """Checks the tokens of one login service (OpenID Connect). `clients`: the programs at the login service whose access tokens count. It
    can be one service for many programs, and somebody who logged in to another one did not mean this server."""

    def __init__(self, issuer: str, audience: str, key_for: Callable[[str], Any] | None = None, clients: frozenset[str] = frozenset(), session: Callable[[], Any] = lambda: Session(most=1024 * 1024)):
        self.issuer, self.audience, self.clients, self.session = issuer, audience, clients, session
        self._key_for = key_for or self._find
        self._keys: dict[str, Any] = {}
        self._where: dict[str, Any] = {}        # what it says about itself, read together with its keys
        self._read, self._tried, self._lock = float("-inf"), float("-inf"), threading.Lock()

    def _find(self, token: str) -> Any:
        """The key that this token names."""
        kid = str(jwt.get_unverified_header(token).get("kid") or "")
        if (key := self._keys.get(kid)) and time.monotonic() - self._read < KEYS_FRESH:       # most of the time, and without waiting for anybody
            return key
        if (key := self._again(lambda: self._keys.get(kid))):
            return key
        raise NotSignedIn()

    def service(self) -> dict[str, Any]:
        """Its own description: where a browser goes to log in, and where a code is exchanged."""
        if self._where and time.monotonic() - self._read < KEYS_FRESH:
            return self._where
        return self._again(lambda: self._where) or {}

    def _again(self, known: Callable[[], Any]) -> Any:
        """What `known` finds, after the login service was asked once more. It is asked every few minutes, and for a name that is not known at most
        every half minute: anybody can write a name into a token, and must not make this server ask as often as they like. While one request
        asks, the others go on with what is known, or are told to come back: a slow login service must not hold every thread."""
        if not self._lock.acquire(timeout=0 if known() and time.monotonic() - self._read <= KEYS_LAST else KEYS_WAIT):
            if (found := known()) and time.monotonic() - self._read <= KEYS_LAST:
                return found
            raise DexraflowError("DX502", "The login service is slow, so logins cannot be checked at the moment", fix="Try again in a minute.")
        try:
            now = time.monotonic()
            if (not known() or now - self._read > KEYS_FRESH) and now - self._tried >= KEYS_AGAIN:
                self._tried = now
                try:
                    self._keys, self._read = self._fetch(), now
                except Exception as e:          # noqa: BLE001  the text can hold anything
                    log.warning("the login service did not send its keys: %s", type(e).__name__)
            if (found := known()) and now - self._read <= KEYS_LAST:
                return found
            if self._read < self._tried:        # not "no": it could not be checked
                raise DexraflowError("DX502", "The login service does not answer, so logins cannot be checked", fix="Try again in a minute.")
            return None
        finally:
            self._lock.release()

    def _fetch(self) -> dict[str, Any]:
        s = self.session()
        where = s.get(f"{self.issuer.rstrip('/')}/.well-known/openid-configuration", timeout=10, allow_redirects=False).json()
        if where.get("issuer") != self.issuer or not str(where.get("jwks_uri", "")).startswith("https://"):
            raise ValueError("another issuer")
        found = s.get(where["jwks_uri"], timeout=10, allow_redirects=False).json()
        keys = {str(k.key_id): k.key for k in jwt.PyJWKSet.from_dict(found).keys if k.key_id and k.public_key_use in (None, "sig")}
        self._where = where
        return keys

    def _said(self, token: str, audience: str, leeway: float = 0) -> dict[str, Any]:
        try:
            said = jwt.decode(token, self._key_for(token), algorithms=ALGORITHMS, issuer=self.issuer, audience=audience, leeway=leeway, options={"require": ["exp", "iat", "iss", "aud", "sub"]})
        except (NotSignedIn, DexraflowError):
            raise
        except Exception as e:                  # whatever is wrong with it, it is no login
            raise NotSignedIn() from e
        if not said["sub"] or "ai_agent" in str(said.get("sub_profile")):       # a login service can also give logins to programs that act for a person. Here they need a key
            raise NotSignedIn()
        return said

    def claims(self, token: str) -> dict[str, Any]:
        """What an access token for this server says."""
        said = self._said(token, self.audience)
        by = {said[k] for k in ("client_id", "azp") if isinstance(said.get(k), str)}
        if float(said["exp"]) - float(said["iat"]) > LONGEST or self.clients and not (by and by <= self.clients):
            raise NotSignedIn()
        return said

    def subject(self, token: str) -> str:
        return str(self.claims(token)["sub"])

    def identity(self, token: str, client: str, nonce: str) -> dict[str, Any]:
        """What an id_token says, which the login service gave to this very client for this very login. The clock of the service may be a minute ahead."""
        said = self._said(token, client, 60)
        if not hmac.compare_digest(str(said.get("nonce") or "").encode(), nonce.encode()) or not nonce or said.get("azp", client) != client or isinstance(said["aud"], list) and len(said["aud"]) > 1 and "azp" not in said:
            raise NotSignedIn()
        return said


class Auth:
    """`origin`: where the console is, such as https://dexraflow.example.com. Without it there are no sessions, and no cookie is ever read."""

    def __init__(self, dsn: str, schema: str, logins: Logins | None, origin: str = ""):
        self._dsn, self._schema, self._logins, self.origin = dsn, schema, logins, origin
        self.cookie = "__Host-dexraflow" if origin.startswith("https://") else "dexraflow"      # with the first name a browser takes it only from this server, over https
        self._lately: OrderedDict[str, tuple[int, float]] = OrderedDict()     # the fingerprint of a login or key that was let in -> its customer, and when
        self._lock = threading.Lock()

    def asks(self, request: Any) -> Caller:
        """Whoever sent this request. The one place where a request becomes a caller."""
        def who() -> Caller:
            header = request.headers.get("authorization")
            if header is not None:              # then the cookie is never looked at: what a program sends must not count for the person at the browser
                return self.caller(header)
            return self._member(self.same(request, self._session(request)))
        return self._checked(request, who)

    def somebody(self, request: Any) -> Login:
        """The person who sent this request, also when they belong to no project yet. A program is nobody here."""
        def who() -> Login:
            header = request.headers.get("authorization")
            return self._login(self._token(header)) if header is not None else self._session(request)
        return self._checked(request, who)

    def _mark(self, request: Any) -> str:
        said = request.headers.get("authorization")
        return fingerprint(said) if said else "" if said is not None else self.session_of(request)

    def known(self, request: Any) -> int:
        """The customer of a login or key that was let in within the last minute, or 0. It opens nothing: it only says who need not wait among strangers.
        Only a new check makes the minute longer. Otherwise one that was turned off could use up its customer's limit for ever, at addresses that check none."""
        with self._lock:
            tenant, at = self._lately.get(self._mark(request), (0, 0.0))
            return tenant if time.monotonic() - at < LATELY else 0

    def _checked(self, request: Any, who: Callable[[], Any]) -> Any:
        mark = self._mark(request)
        try:
            found = who()
        except NotSignedIn:
            with self._lock:
                self._lately.pop(mark, None)
            request.state.refused = bool(mark)
            raise
        except psycopg2.Error as e:
            raise DexraflowError("DX502", f"The server's database is not available ({type(e).__name__})", fix="Try again.") from e
        request.state.session = found.session   # what belongs to one session of a browser, such as an account waiting for a yes, is bound to it
        with self._lock:
            if found.tenant:                    # whoever has no project is still a stranger: only a customer has limits of their own
                self._lately[mark] = found.tenant, time.monotonic()
                self._lately.move_to_end(mark)
                while len(self._lately) > KNOWN:
                    self._lately.popitem(last=False)
        return found

    # -- the session of a browser ----------------------------------------------------------
    def session_of(self, request: Any) -> str:
        """The fingerprint of the session in the cookie, or ""."""
        said = request.cookies.get(self.cookie, "") if self.origin else ""
        return fingerprint(said) if re.fullmatch(r"[A-Za-z0-9_-]{43}", said) else ""

    def from_console(self, request: Any) -> None:
        """A browser sends the cookie along whoever asks, so the request has to show that it is the console's own. Another page cannot set this
        header without asking first, and nobody allows it."""
        h = request.headers
        ours = h.get("x-dexraflow-console") == "1"
        if request.method != "GET":
            kind = h.get("content-type", "application/json" if h.get("content-length", "0") == "0" and "transfer-encoding" not in h else "")
            ours = ours and h.get("origin") == self.origin and h.get("sec-fetch-site", "same-origin") == "same-origin" and kind.split(";")[0].strip().lower() == "application/json"
        if not ours:
            raise DexraflowError("DX602", "This request did not come from Dexraflow's own page", fix="Use the console, or an API key.", reason="not_from_here")

    def _session(self, request: Any) -> Login:
        if not (session := self.session_of(request)):
            raise NotSignedIn()
        self.from_console(request)
        rows = self._ask("select issuer, subject, label, tenant, person from {}.session_look(%s, %s)", (session, IDLE))
        if not rows:
            raise NotSignedIn()
        return Login(*rows[0], session)

    @staticmethod
    def shown(who: Login) -> tuple[str, str]:
        """How a page of the console says whom it shows: by the person in a project, and before there is one by the login."""
        login = f"0.{fingerprint(f'{who.issuer} {who.subject}')[:16]}"
        return (f"{who.tenant}.{who.person}" if who.tenant and who.person else login), login

    def same(self, request: Any, who: Login) -> Login:
        """A browser has one session for all of its tabs. One that still shows another project must not do anything there in the name of whoever signed in since."""
        said = request.headers.get("x-dexraflow-as")
        if said and said not in self.shown(who):
            raise DexraflowError("DX602", "This browser is signed in as somebody else by now, so nothing was done", fix="Load the page again.", reason="other_login")
        return who

    def _ask(self, sql: str, args: tuple) -> list:
        """One question before the customer is known. `sql` names the schema as {}."""
        c = open_to(self._dsn)
        try:
            with c, c.cursor() as q:
                q.execute(sql.format(_name(self._schema)), args)
                return q.fetchall()
        finally:
            c.close()

    @staticmethod
    def _token(header: str | None) -> str:
        if not (m := re.fullmatch(r"Bearer ([A-Za-z0-9._~+/=-]{20,4000})", header or "")):
            raise NotSignedIn()
        return m[1]

    def caller(self, header: str | None) -> Caller:
        said = self._token(header)
        try:
            return self._program(said) if said.startswith("dxk_") else self._member(self._login(said))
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
        if not hmac.compare_digest(fingerprint(key), row[0] if row else "0" * 64):
            raise NotSignedIn()
        return Caller(tenant, int(row[3]), row[1], frozenset(row[2]) & frozenset(FOR_KEYS) & (frozenset(row[4]) | {EVENTS}), number)      # what the person lost, their programs lost too

    def _login(self, token: str) -> Login:
        if token.startswith("dxk_"):
            raise DexraflowError("DX602", "This needs the login of a person, not an API key", reason="role_missing")
        if not self._logins:
            raise NotSignedIn()
        said = self._logins.claims(token)
        rows = self._ask("select tenant, person from {}.login(%s, %s)", (self._logins.issuer, str(said["sub"])))
        return Login(self._logins.issuer, str(said["sub"]), label_of(said.get("name")), *(rows[0] if rows else (None, None)))

    def _member(self, who: Login) -> Caller:
        """The person as they are now: their name and roles are read each time, and a session keeps neither."""
        if not who.tenant or not who.person:
            raise NotSignedIn("no_project" if who.session else "not_signed_in")
        own = Connection(self._dsn, int(who.tenant), self._schema)
        try:
            row = own.execute("select name, roles from people where id=? and off_at is null", (int(who.person),)).fetchone()
        finally:
            own.close()
        if not row:
            raise NotSignedIn()
        return Caller(int(who.tenant), int(who.person), row[0], frozenset(row[1]), session=who.session)


__all__ = ["API", "Auth", "Caller", "Login", "Logins", "NotAllowed", "NotSignedIn", "fingerprint", "label_of", "new_key", "person_in"]
