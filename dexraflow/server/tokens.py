"""A login at HubSpot in place of a key: it lasts half an hour, and is renewed with a second secret that lasts until somebody ends it.

`App` is Dexraflow's own app at HubSpot, and the only one that speaks to the address where tokens come from. `Tokens` gives the
connector a token that is valid, for one connection of one customer. Renewing has four rules:

* one worker at a time for each connection. HubSpot may give a new second secret each time, and the old one could then be worth nothing;
* it is stored before it is used, so that no worker holds the only copy;
* it has to be for the same account as before;
* when HubSpot says that the login is over, it is marked, and nobody asks again until an admin connects it anew.

The API uses `App` once for each login, and never gets a token back out of the database.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, NoReturn

import psycopg2

from .. import http
from ..errors import DexraflowError, hide
from ..recovery.engine import ACCOUNT_SILENT
from .db import Connection

log = logging.getLogger("dexraflow.server")
TOKEN = "https://api.hubapi.com/oauth/2026-09/token"            # and below it: /introspect, /revoke
DETAILS = "https://api.hubapi.com/account-info/v3/details"
AUTHORIZE = "https://app.hubspot.com/oauth/authorize"
READ, WRITE, OWNERS = "crm.objects.contacts.read", "crm.objects.contacts.write", "crm.objects.owners.read"
SCOPES = (READ, WRITE, OWNERS)           # and never one more. HubSpot adds `oauth` by itself
EARLY, LAST = 300, 60                    # seconds before its end: a token is renewed before a read, and before a write. One that needs a renewal is not sent after the last look: see `held`
WAIT = 60                                # seconds for another worker that renews the same one
AGAIN = "Connect HubSpot again"
REMOVED = "removed"                      # in `connections.broken`: nobody sees or uses it any more. A job withdraws the login at HubSpot, and then the row goes


class Over(DexraflowError):
    """HubSpot does not take this code or this login any more."""


class Away(DexraflowError):
    """HubSpot is busy, or gives no answer. It did not say no."""


@dataclass(frozen=True)
class Grant:
    """What HubSpot answered. `account` is "" when it did not say whose it is."""
    access: str = field(repr=False)
    refresh: str = field(repr=False)
    seconds: float
    account: str
    scopes: tuple[str, ...]


def _account(said: Any) -> str:
    return str(said) if isinstance(said, (int, str)) and not isinstance(said, bool) and re.fullmatch(r"[1-9]\d{0,18}", str(said)) else ""


def _scopes(said: Any) -> tuple[str, ...]:
    return tuple(dict.fromkeys(x for x in said if isinstance(x, str) and re.fullmatch(r"[a-z0-9._-]{1,100}", x))) if isinstance(said, list) else ()


def missing(scopes: str) -> list[str]:
    return [x for x in SCOPES if x not in scopes.split()]


@dataclass(frozen=True)
class App:
    """Dexraflow's app at HubSpot."""
    client_id: str
    secret: str = field(repr=False)
    session: Callable[[], Any] = http.Session       # for tests: a made-up HubSpot
    wait: float = http.MAX_WAIT                     # seconds before it is asked again, at most, whatever HubSpot says. In the API somebody waits for the answer

    def _post(self, where: str, form: dict[str, str]) -> dict:
        hide(self.secret)
        s = self.session()
        return self._answer(lambda: s.post(TOKEN + where, data={**form, "client_id": self.client_id, "client_secret": self.secret}, timeout=(http.CONNECT, 10), allow_redirects=False))

    def _answer(self, ask: Callable[[], Any]) -> dict:
        """Asked again only when HubSpot clearly did nothing. What it said is not told: the text of an error can repeat what was sent."""
        try:
            r = http.send(ask, repeatable=False, attempts=3, most=self.wait)
        except http.Unreachable as e:
            raise Away("DX501", f"HubSpot's login service did not answer: {e.reason}", fix="Try again.", reason="service_silent") from None
        except OSError as e:                    # what `requests` raises, when an answer breaks off
            raise Away("DX501", f"HubSpot's login service did not answer whole ({type(e).__name__})", fix="Try again.", reason="service_silent") from None
        try:
            said = http.answer(r) if r.text else {}
        except ValueError:
            said = None
        if r.status_code == 429:
            raise Away("DX401", "HubSpot's login service is limiting requests", fix="Try again in a minute.", reason="service_silent")
        if r.status_code >= 500 or 300 <= r.status_code < 400 or r.status_code < 300 and not isinstance(said, dict):
            raise (Away if r.status_code >= 500 else DexraflowError)("DX501", f"HubSpot's login service had a problem (HTTP {r.status_code})", fix="Try again.", reason="service_silent")
        if r.status_code >= 400:
            word = str((said if isinstance(said, dict) else {}).get("error") or "")
            word = word if re.fullmatch(r"[a-z_]{1,40}", word) else "no reason"
            if word == "invalid_grant":
                raise Over("DX102", "HubSpot does not accept this login any more", "It was withdrawn, or Dexraflow was removed from the account.", f"{AGAIN}.", reason="login_failed")
            log.error("HubSpot's login service refused a request of this server: HTTP %s, %s", r.status_code, word)      # its own settings are probably wrong
            raise DexraflowError("DX501", f"HubSpot's login service refused the request (HTTP {r.status_code}, {word})", "The settings of this server for HubSpot may be wrong.", "Write to whoever runs this server.", reason="service_silent")
        return said

    def _grant(self, form: dict[str, str]) -> Grant:
        said = self._post("", form)
        access, refresh, seconds = said.get("access_token"), said.get("refresh_token") or "", said.get("expires_in")
        for x in (access, refresh):
            if isinstance(x, str):
                hide(x)
        if not isinstance(access, str) or not isinstance(refresh, str) or not re.fullmatch(r"[!-~]{16,}", access) or not re.fullmatch(r"[!-~]*", refresh) or isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds:
            raise DexraflowError("DX601", "HubSpot's login service sent an answer that is not the documented one", reason="service_silent")
        return Grant(access, refresh, min(seconds, 86400), _account(said.get("hub_id")), _scopes(said.get("scopes")))

    def exchange(self, code: str, back: str) -> Grant:
        """The code that a browser brought back, for the login. `back` is the address it was sent to."""
        hide(code)
        got = self._grant({"grant_type": "authorization_code", "code": code, "redirect_uri": back})
        if not got.refresh:
            raise DexraflowError("DX601", "HubSpot's login service sent an answer that is not the documented one", reason="service_silent")
        return got

    def renew(self, refresh: str) -> Grant:
        return self._grant({"grant_type": "refresh_token", "refresh_token": hide(refresh)})

    def about(self, access: str) -> tuple[str, str, tuple[str, ...]]:
        """(the account that this token is for, its name, what it may do), as HubSpot says it. The answer repeats the token, so it goes nowhere else."""
        said = self._post("/introspect", {"token": access, "token_type_hint": "access_token"})
        name = said.get("hub_domain")
        return _account(said.get("hub_id")) if said.get("active") is not False else "", name if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9.-]{1,253}", name) else "", _scopes(said.get("scopes"))

    def account(self, access: str) -> str:
        """Whose token this is, when the answer that brought it did not say so. It is asked, never assumed."""
        try:
            if found := self.about(access)[0]:
                return found
        except DexraflowError:
            pass
        s = self.session()
        found = _account(self._answer(lambda: s.get(DETAILS, headers={"Authorization": f"Bearer {access}"}, timeout=(http.CONNECT, 10), allow_redirects=False)).get("portalId"))
        if not found:
            raise DexraflowError("DX601", "HubSpot did not say which account the login is for", fix="Try again.", reason="service_silent")
        return found

    def revoke(self, refresh: str) -> None:
        try:
            self._post("/revoke", {"token": hide(refresh), "token_type_hint": "refresh_token"})
        except Over:                            # it is over already
            pass


@contextmanager
def alone(c: Connection, service: str) -> Iterator[None]:
    """For whoever changes the stored secrets of this customer's connection: one at a time, over all workers. Without a transaction, which would be
    ended while HubSpot is slow. When the connection to the database breaks, PostgreSQL lets the next one in."""
    name, end = f"{c._schema} secrets {c.tenant} {service}", time.monotonic() + WAIT
    while not c.execute("select pg_try_advisory_lock(hashtextextended(?, 0))", (name,)).fetchone()[0]:
        if time.monotonic() > end:
            raise DexraflowError("DX501", f"Another worker has been renewing the login for {service} for a minute", fix="Try again.", reason="service_silent")
        time.sleep(0.1)
    try:
        yield
    finally:
        try:
            c.execute("select pg_advisory_unlock(hashtextextended(?, 0))", (name,))
        except psycopg2.Error:
            c.close()                           # and with it the turn


class Tokens:
    """The login of one HubSpot connection, for one job. `now` is asked before each request, by several threads."""

    def __init__(self, connect: Callable[[], Connection], opener: Any, app: App | None, at: Any, clock: Callable[[], float] = time.monotonic):
        self._connect, self._opener, self._app, self.at, self._clock = connect, opener, app, at, clock
        self._c: Connection | None = None
        self._lock = threading.RLock()
        self._token, self._ends, self._bad = "", float("-inf"), ""

    def close(self) -> None:
        if self._c is not None:
            self._c.close()

    def now(self, write: bool = False) -> str:
        with self._lock:
            if not self._lasts(LAST if write else EARLY):
                try:
                    self._c = self._c or self._connect()
                    with alone(self._c, "hubspot"):
                        self._find(self._c)
                except psycopg2.Error as e:
                    raise DexraflowError("DX502", f"The server's database is not available ({type(e).__name__})", fix="Try again.") from None
            return self._token

    def _lasts(self, seconds: float) -> bool:
        return bool(self._token) and self._token != self._bad and self._ends - self._clock() >= seconds

    def held(self) -> str:
        """The one for a write that leaves now, or "" when it would have to be renewed. Renewing can take minutes, and what was looked at before would be old by then."""
        with self._lock:
            return self._token if self._lasts(LAST) else ""

    def refused(self, token: str) -> None:
        """HubSpot did not take this one, although it should have lasted. The next question renews it."""
        with self._lock:
            self._bad = token

    def _find(self, c: Connection) -> None:
        """The one that is stored, when another worker renewed it in the meantime. Otherwise a new one."""
        row = c.execute("select address, sealed, broken, coalesce(extract(epoch from token_ends - clock_timestamp()), 0)::double precision from connections "
                        "where service='hubspot' and kind='oauth' and created_at=?", (self.at,)).fetchone()
        if not row or row[2] == REMOVED:
            raise self._exchanged()
        address, sealed, broken, left = row
        if broken:
            raise DexraflowError("DX102", f"{broken}. {AGAIN}", "", f"{AGAIN}.", reason="not_connected")
        if self._app is None:
            raise DexraflowError("DX102", "This worker does not know Dexraflow's app at HubSpot", fix="Set DEXRAFLOW_HUBSPOT_CLIENT_ID and DEXRAFLOW_HUBSPOT_CLIENT_SECRET for the worker too.", reason="service_not_offered")
        secrets, asked = self._opener.open(c.tenant, "hubspot", address, sealed), self._clock()
        if secrets.get("access") and secrets["access"] != self._bad and left >= EARLY:
            self._token, self._ends = secrets["access"], asked + left
            return
        try:
            new = self._app.renew(secrets["refresh"])
        except Over:
            self._broken(c, sealed, "HubSpot ended Dexraflow's access to this account")
        after = {"refresh": new.refresh or secrets["refresh"]}
        try:
            account = new.account or self._app.account(new.access)
        except DexraflowError as e:
            self._store(c, address, sealed, after, None)      # the second secret can be a new one, and the old one worth nothing
            if isinstance(e, Away):
                raise DexraflowError(e.code, str(e), e.cause, e.fix, ACCOUNT_SILENT) from e
            raise
        if account != address:
            self._broken(c, sealed, "HubSpot's new login is for another account")
        self._store(c, address, sealed, {**after, "access": new.access}, new.seconds)
        self._token, self._ends, self._bad = new.access, asked + new.seconds, ""

    @staticmethod
    def _exchanged() -> DexraflowError:
        return DexraflowError("DX102", "The connection to HubSpot was exchanged or removed", fix="Ask again, with the one that counts now.", reason="not_connected")

    def _broken(self, c: Connection, sealed: str, why: str) -> NoReturn:
        self._change(c, "update connections set broken=? where service='hubspot' and created_at=? and sealed=? and broken=''", (why, self.at, sealed))
        raise DexraflowError("DX102", f"{why}. {AGAIN}", "", f"{AGAIN}.", reason="not_connected")

    def _store(self, c: Connection, address: str, sealed: str, secrets: dict[str, str], seconds: float | None) -> None:
        """Before it is used. When it cannot be stored, it is not used either: the next worker would not know it. Tried twice, because it may be the only copy."""
        text = self._opener.seal(c.tenant, "hubspot", address, secrets)
        put = "update connections set sealed=?, token_ends=clock_timestamp() + make_interval(secs => ?::double precision), renewed_at=clock_timestamp() where service='hubspot' and sealed=?"
        if not self._change(c, put + " and created_at=?", (text, seconds, sealed, self.at)):
            self._change(c, put, (text, seconds, sealed))         # it was removed meanwhile: what has to be withdrawn at HubSpot is the new one
            raise self._exchanged()

    @staticmethod
    def _change(c: Connection, sql: str, args: tuple) -> int:
        for last in (False, True):
            try:
                c.begin(wait=False)             # one row, that nobody else changes at this moment. A long write of this customer must not hold it up
                n = c.execute(sql, args).rowcount
                c.execute("commit")
                return int(n)
            except psycopg2.Error:
                c.execute("rollback")
                if last:
                    raise
        return 0


def reseal(dsn: str, schema: str, tenant: int, opener: Any) -> tuple[int, dict[str, str]]:
    """Lock this customer's secrets with the key that counts now. How many had another lock, and what is left: each service, and why.
    What carries the mark of that key is opened too: every key of the key service has the same mark, and only opening shows whether it is this one."""
    c, n, left = Connection(dsn, tenant, schema), 0, dict[str, str]()
    try:
        for (service,) in c.execute("select service from connections order by 1").fetchall():
            broken = ""
            try:                                # one that does not open must not keep the others on the old key
                with alone(c, service):         # a login that is renewed at this moment would be lost
                    if (row := c.execute("select address, sealed, broken from connections where service=?", (service,)).fetchone()) is None:
                        continue
                    address, sealed, broken = row
                    secrets = opener.open(tenant, service, address, sealed)
                    if not sealed.startswith(opener.mark):
                        n += Tokens._change(c, "update connections set sealed=? where service=? and sealed=?", (opener.seal(tenant, service, address, secrets), service, sealed))
            except DexraflowError as e:
                if e.reason != "key_does_not_open":
                    left[service] = f"{e}. Run this again"
                elif broken == REMOVED:         # nobody can connect that one again
                    left[service] = "it was removed, and what is stored of it does not open. A worker forgets it by itself within two hours. Then run this again"
                else:
                    left[service] = "the stored key does not open. Give the worker the key that it was locked with, or have the service connected again. Then run this again"
        return n, left
    finally:
        c.close()
