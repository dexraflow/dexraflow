"""The console's login and sessions, and what is answered before anybody is known.

A browser gets a cookie and never a token: the login service answers this server, which looks at who it is, forgets the rest, and opens a
session of its own. Only the fingerprint of the cookie is stored, so nobody who reads the database can use one.
"""
# Without postponed annotations: FastAPI has to read those that name something inside of `add`.
import asyncio
import base64
import hashlib
import html
import ipaddress
import logging
import re
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator
from urllib.parse import quote, urlencode, urlsplit

import psycopg2
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ..errors import DexraflowError, hide, own_secrets
from ..util import spelled
from .auth import Login, Logins, NotSignedIn, fingerprint, label_of
from .db import Connection, _name, open_to

log = logging.getLogger("dexraflow.server")
HOURS, MINUTES = 12, 10                  # how long a session lasts at most, and how long somebody may take to log in
SENDER, SENDERS = 240, 6000              # requests a minute of one sender whom nobody knows, and of all of them together
WRONG, BEGUN = 10, 5                     # as so many counts a login that was refused, and one that is begun: it leaves a row in the database
HERE, ALL_HERE = 20, 100                 # requests of one such sender, or of one customer, and of all such senders, that are here at the same time: until the answer is out. Each can hold 256 KB
READS, ALL_READS = 50, 120               # requests whose body is still on its way, of all strangers, and of all customers. ALL_READS and ALL_HERE together are far below `run.MOST_REQUESTS`
UNTIL_SENT = "dexraflow.until_sent"      # in the scope of a request: what is left when its answer is out
AT_ONCE, TURN = 8, 5.0                   # so many of them are worked on at once, each with a thread and a connection to the database. The others wait, for some seconds
EXCHANGES = 4                            # and so many of those may wait for the login service
FOR_PEOPLE = ("/auth/login", "/auth/callback", "/connect/hubspot/callback")     # where a browser is sent to: a person reads the answer


@dataclass(frozen=True)
class Console:
    """The console at the login service: a client of its own, which can keep a secret."""
    client_id: str
    secret: str = field(repr=False)


def origin_of(address: str, local: bool) -> str:
    """The origin of the public address, as a browser writes it. The cookies of a login need https, except on one's own computer."""
    at = urlsplit(address)
    name, usual = (at.hostname or "").lower(), {"https": 443, "http": 80}.get(at.scheme)
    if not name or at.username or at.query or at.path.strip("/") or at.scheme != "https" and not (local and at.scheme == "http" and name in ("localhost", "127.0.0.1", "::1")):
        raise DexraflowError("DX102", "The console needs the public address of this server, such as https://dexraflow.example.com", fix="Set DEXRAFLOW_PUBLIC_URL.")
    return f"{at.scheme}://{f'[{name}]' if ':' in name else name}{f':{at.port}' if at.port not in (None, usual) else ''}"


# ------------------------------------------------------------ before anybody is known
def sender(request: Request, proxies: tuple) -> str:
    """Who sent this, as far as it can be known: the address of the connection. When that is one of our own proxies, the last address that it
    wrote down: everything before that one was written by whoever sent the request. One house with IPv6 has a whole network, and counts once."""
    here = request.client.host if request.client else ""
    try:
        at = _address(here)
    except ValueError:
        return here or "nobody"
    if any(at in net for net in proxies):
        try:
            at = _address(",".join(request.headers.getlist("x-forwarded-for")).rsplit(",", 1)[-1].strip())
        except ValueError:
            pass
    return str(at) if at.version == 4 else str(ipaddress.ip_network((int(at), 64), strict=False))


def _address(text: str) -> Any:
    at = ipaddress.ip_address(text)
    return getattr(at, "ipv4_mapped", None) or at


def _full() -> DexraflowError:
    return DexraflowError("DX401", "Too many requests to Dexraflow without a login that is known", fix="Wait a minute, and try again.", reason="too_many_requests")


def _too_many_at_once() -> DexraflowError:
    return DexraflowError("DX401", "Too many requests are being sent to Dexraflow at the same time", fix="Send fewer at once.", reason="too_many_requests")


class Door:
    """The limits for whom nobody knows yet: for each sender, for all of them together, and for how many are worked on at once. Somebody who was
    let in within the last minute does not wait here (`Auth.known`). So strangers can only take the place of other strangers. For a customer it
    only counts how many requests are here (`customer`). Whoever sends a request slowly, or does not read the answer, holds a connection for each.
    Those that are still arriving have a limit of their own (`reading`), so they cannot keep out a request that is there already."""

    def __init__(self, one: float = SENDER, everybody: float = SENDERS, at_once: int = AT_ONCE):
        self.one, self.everybody, self.at_once = one, everybody, at_once
        self._seen: dict[str, tuple[float, float]] = {}
        self._all, self._here, self._working, self._lock = (0.0, 0.0), dict[str, int](), 0, threading.Lock()
        self._customers: dict[int, int] = {}
        self._reads = {True: 0, False: 0}       # of customers, of strangers

    @staticmethod
    def _now(seen: tuple[float, float], a_minute: float, now: float) -> float:
        return max(0.0, seen[0] - (now - seen[1]) * a_minute / 60)

    def _charge(self, who: str, cost: float, now: float) -> None:
        self._seen[who] = (self._now(self._seen.get(who, (0.0, now)), self.one, now) + cost, now)
        self._all = (self._now(self._all, self.everybody, now) + cost, now)

    def charge(self, who: str, cost: float) -> None:
        with self._lock:
            self._charge(who, cost, time.monotonic())

    @contextmanager
    def guest(self, who: str) -> Iterator[None]:
        """Counted before the request is read. Whoever is refused costs the others nothing, so one sender cannot use up what all may send."""
        with self._lock:
            now = time.monotonic()
            if len(self._seen) > 5000:          # as many as came in the last minute, and no more
                self._seen = {k: v for k, v in self._seen.items() if self._now(v, self.one, now)}
            if (self._now(self._seen.get(who, (0.0, now)), self.one, now) + 1 > self.one or self._now(self._all, self.everybody, now) + 1 > self.everybody
                    or self._here.get(who, 0) >= HERE or sum(self._here.values()) >= ALL_HERE):
                raise _full()
            self._charge(who, 1, now)
            self._here[who] = self._here.get(who, 0) + 1
        try:
            yield
        finally:
            self._leave(self._here, who)

    def _leave(self, here: dict[Any, int], who: Any) -> None:
        with self._lock:
            here[who] -= 1
            if not here[who]:
                del here[who]

    @contextmanager
    def customer(self, tenant: int) -> Iterator[None]:
        with self._lock:
            if self._customers.get(tenant, 0) >= HERE:
                raise _too_many_at_once()
            self._customers[tenant] = self._customers.get(tenant, 0) + 1
        try:
            yield
        finally:
            self._leave(self._customers, tenant)

    @contextmanager
    def reading(self, known: bool) -> Iterator[None]:
        """While the body of a request arrives, and no longer."""
        with self._lock:
            if self._reads[known] >= (ALL_READS if known else READS):
                raise _too_many_at_once() if known else _full()
            self._reads[known] += 1
        try:
            yield
        finally:
            with self._lock:
                self._reads[known] -= 1

    async def turn(self) -> None:
        """Wait until less than `at_once` strangers are worked on. Without a thread: those are what all customers share."""
        end = time.monotonic() + TURN
        while True:
            with self._lock:
                if self._working < self.at_once:
                    self._working += 1
                    return
            if time.monotonic() > end:
                raise _full()
            await asyncio.sleep(0.02)

    def done(self) -> None:
        with self._lock:
            self._working -= 1


def page(said: dict[str, Any], status: int) -> HTMLResponse:
    """A problem, for somebody whose browser was sent here. No script is there that could read JSON to them."""
    e = lambda k: html.escape(spelled(str(said.get(k) or "")))       # noqa: E731
    return HTMLResponse(f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Dexraflow</title><h1>{e("detail")}</h1><p>{e("fix")}</p>'
                        f'<p><a href="/console/">Back to Dexraflow</a></p><p><small>{e("request_id")}</small></p></html>', status, headers={"Referrer-Policy": "no-referrer", "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"})


# ------------------------------------------------------------ the login
def _failed(why: str) -> DexraflowError:
    return DexraflowError("DX602", why, fix="Nobody was logged in. Begin again in the console.", reason="login_failed")


def id_token(logins: Logins, console: Console, code: str, verifier: str, back: str) -> str:
    """Exchange the code. The answer also holds an access token, which nobody here needs: it is dropped at once."""
    at = str(logins.service().get("token_endpoint") or "")
    if not at.startswith("https://"):
        raise _failed("The login service does not say where a login is finished")
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": back, **({"code_verifier": verifier} if verifier else {})}
    basic = "client_secret_basic" in logins.service().get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
    if not basic:
        form |= {"client_id": console.client_id, "client_secret": console.secret}
    try:
        r = logins.session().post(at, data=form, auth=(quote(console.client_id, safe=""), quote(console.secret, safe="")) if basic else None, headers={"Accept": "application/json"}, timeout=10, allow_redirects=False)
        said = r.json() if r.status_code == 200 else {}
    except Exception as e:                      # noqa: BLE001  the text can hold the code
        log.warning("the login service did not finish a login: %s", type(e).__name__)
        raise DexraflowError("DX502", "The login service does not answer", fix="Try again in a minute.") from None
    found = said.get("id_token") if isinstance(said, dict) else None
    if not isinstance(found, str):
        raise _failed("The login service did not confirm this login")
    return found


def add(p: Any) -> None:
    """The endpoints of this module. `p` is `api.Parts`."""
    from .api import Plain, not_there
    app, settings, auth, console = p.app, p.settings, p.auth, p.settings.console
    secure = auth.origin.startswith("https://")
    mine = "__Host-dexraflow-login" if secure else "dexraflow-login"
    exchanging = threading.BoundedSemaphore(EXCHANGES)

    def ask(sql: str, args: tuple) -> list:
        """As nobody yet. The database says in one word why not."""
        c = open_to(settings.dsn)
        try:
            with c, c.cursor() as q:
                q.execute(sql.format(_name(settings.schema)), args)
                return q.fetchall()
        except psycopg2.errors.RaiseException as e:
            raise DexraflowError("DX502", "This server is held at the moment", fix="Whoever runs it has to look at it first.", reason="held") from e
        finally:
            c.close()

    def cookie(answer: Any, name: str, value: str, seconds: int, same: str) -> None:
        answer.set_cookie(name, value, max_age=seconds, path="/", secure=secure, httponly=True, samesite=same)

    @app.get("/healthz", tags=["setup"])
    async def health() -> dict:
        """That this program runs, and nothing else: whoever asks can be anybody. Without a thread, so that it answers also when all of them are taken."""
        return {"ok": True}

    @app.get("/auth/login", tags=["browser"], include_in_schema=bool(console), openapi_extra=settings.in_a_browser())
    def begin(request: Request, back: str = "/console/") -> Any:
        """Send the browser to the login service. What the answer has to fit is stored here, and bound to this browser."""
        if not console or not settings.logins:
            raise not_there()
        p.door.charge(request.state.sender, BEGUN - 1)
        at = settings.logins.service()
        where = str(at.get("authorization_endpoint") or "")
        if not where.startswith("https://"):
            raise _failed("The login service has no login for browsers")
        state, nonce, verifier, browser = (secrets.token_urlsafe(32) for _ in range(4))
        if "S256" not in (at.get("code_challenge_methods_supported") or []):       # then the nonce alone shows that a code belongs to this login
            verifier = ""
        if not re.fullmatch(r"/console/(#[A-Za-z0-9/_.=&?-]{0,200})?", back):       # never to another server, or to an address that does something
            back = "/console/"
        ask("select {}.flow_start(%s, 'login', %s, %s, %s, %s, null, null, %s, %s)", (fingerprint(state), fingerprint(browser), nonce, verifier, back, auth.session_of(request), MINUTES))
        said = {"response_type": "code", "client_id": console.client_id, "redirect_uri": f"{auth.origin}/auth/callback", "scope": "openid profile", "state": state, "nonce": nonce}
        if verifier:
            said |= {"code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode(), "code_challenge_method": "S256"}
        answer = RedirectResponse(f"{where}{'&' if '?' in where else '?'}{urlencode(said)}", 303)
        cookie(answer, mine, browser, MINUTES * 60, "lax")         # not strict: the way back begins at another server
        return answer

    @app.get("/auth/callback", tags=["browser"], include_in_schema=bool(console), openapi_extra=settings.in_a_browser())
    def finish(request: Request) -> Any:
        """The way back. The state is good once, and only in the browser that began."""
        if not console or not settings.logins:
            raise not_there()
        sent = request.query_params
        state, code, browser = (x if re.fullmatch(r"[!-~]{1,4000}", x) else "" for x in (sent.get("state", ""), sent.get("code", ""), request.cookies.get(mine, "")))
        if any(len(sent.getlist(k)) > 1 for k in ("state", "code", "iss", "error")):
            raise _failed("The answer of the login service cannot be read")
        found = ask("select nonce, verifier, back, session from {}.flow_take(%s, 'login', %s)", (fingerprint(state), fingerprint(browser))) if state and browser else []
        if not found:
            raise DexraflowError("DX602", "This login is over, was used, or began in another browser", fix="Begin again in the console.", reason="login_over")
        nonce, verifier, back, old = found[0]
        if sent.get("iss", settings.logins.issuer) != settings.logins.issuer:
            raise _failed("The answer came from another login service")
        if "error" in sent or not code:
            raise _failed("The login service did not log you in")
        if not exchanging.acquire(blocking=False):      # a slow login service must not use up the places of everybody who logs in
            raise _full()
        try:
            with own_secrets():
                hide(code)
                said = settings.logins.identity(id_token(settings.logins, console, code, verifier, f"{auth.origin}/auth/callback"), console.client_id, nonce)
        except NotSignedIn as e:
            raise _failed("What the login service said about you does not belong to this login") from e
        finally:
            exchanging.release()
        session = secrets.token_urlsafe(32)     # always a new one: whoever put another one into this browser before has nothing
        if old:                                 # as it was when this login began: on the way back from another server a browser does not send a strict cookie
            ask("select {}.session_close(%s)", (old,))
        ask("select {}.session_open(%s, %s, %s, %s, %s)", (fingerprint(session), settings.logins.issuer, str(said["sub"]), label_of(said.get("name")), HOURS))
        answer = RedirectResponse(back, 303)
        cookie(answer, auth.cookie, session, HOURS * 3600, "strict")
        answer.delete_cookie(mine, path="/", secure=secure, httponly=True, samesite="lax")
        return answer

    @app.post("/auth/logout", tags=["browser"], include_in_schema=bool(console), openapi_extra=settings.in_a_browser())
    def logout(request: Request) -> JSONResponse:
        """Ends this session here, at once. The login service may still know the browser: that is a session of its own."""
        answer = Plain({"signed_in": False})
        if "authorization" not in request.headers and (session := auth.session_of(request)):
            auth.from_console(request)
            ask("select {}.session_close(%s)", (session,))
            answer.delete_cookie(auth.cookie, path="/", secure=secure, httponly=True, samesite="strict")
        return answer

    @app.get("/v1/session", tags=["browser"])
    def session(request: Request) -> dict:
        """Who is logged in, also without a project. `as` is what a page sends along as X-Dexraflow-As, so that it does nothing for somebody else who signed in since. `may_create` says whether this person can make one now, and `login` whether there is a login for browsers.
        `api` is the address for programs and the command line, on a server where it is another one."""
        out: dict[str, Any] = {"signed_in": False, "name": "", "project": None, "roles": [], "may_create": "off", "login": bool(console), **({"api": settings.api_url} if settings.api_url else {})}
        try:
            who: Login = auth.somebody(request)
        except NotSignedIn:
            return out
        out |= {"signed_in": True, "name": who.label, "as": auth.shown(who)[0]}
        c = Connection(settings.dsn, who.tenant or 0, settings.schema)
        try:
            if not who.tenant:
                return {**out, "may_create": c.execute("select value from dexraflow_meta where key = 'signup'").fetchone()[0]}
            row = c.execute("select t.name, p.name, p.roles from tenants t join people p on p.tenant = t.id where p.id = ? and p.off_at is null", (who.person,)).fetchone()
        finally:
            c.close()
        return {**out, "name": row[1], "project": {"customer": who.tenant, "name": row[0]}, "roles": sorted(row[2])} if row else out
