"""Connecting HubSpot with its own login, in the browser of the admin who began it.

A link that comes back from HubSpot can be made by anybody, and sent to anybody. So an account becomes a connection only when all of
this is the same person: the browser that comes back has the cookie of the one that began, and whoever says yes to the account that
is shown is that admin, in that session. Until then it waits in `pending_connections`, sealed, and nothing uses it.
"""
# Without postponed annotations: FastAPI has to read those that name something inside of `add`.
import hashlib
import re
import secrets
import threading
from contextlib import closing, contextmanager
from typing import Annotated, Any, Iterator
from urllib.parse import urlencode

from fastapi import Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from ..errors import DexraflowError, own_secrets
from .auth import ADMIN, NotAllowed
from .capabilities import HOSTED, LOCAL, permitted
from .db import Connection, _name, open_to
from .store import Store
from .tokens import AUTHORIZE, SCOPES

BACK, AFTER = "/connect/hubspot/callback", "/console/#connections"
MINUTES, WAITS = 10, 30                 # for the login at HubSpot, and then for saying yes
AT_ONCE = 2                             # so many that come back may wait for HubSpot. With those that wait for the login service (`web.EXCHANGES`) there is still a place for others (`web.AT_ONCE`)


class Yes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str = Field(max_length=64)


def _hash(word: str) -> str:
    return hashlib.sha256(word.encode()).hexdigest()


def _over() -> DexraflowError:
    return DexraflowError("DX602", "This login at HubSpot is not valid any more", "It was begun in another browser, was used already, or took too long.", "Begin again in the console, and finish in the same browser.", "login_over")


def add(p: Any) -> None:
    """The endpoints of this module. `p` is `api.Parts`."""
    from .api import not_there
    s, app = p.settings, p.app
    places = threading.BoundedSemaphore(AT_ONCE)
    cookie = "dexraflow-hubspot" if s.local else "__Host-dexraflow-hubspot"

    def session_of(request: Request) -> str:
        """The session of the browser. A login without one, such as that of the command line, cannot be the one who comes back. That it is no program, the role says already."""
        if not (session := getattr(request.state, "session", "")):
            raise DexraflowError("DX602", "HubSpot is connected in the browser", fix="Sign in to the console, and connect it there.", reason="not_from_here")
        return str(session)

    @app.post("/v1/connections/hubspot/login", tags=["setup"], openapi_extra=s.in_a_browser())
    def begin(desk: Annotated[Any, Depends(p.needs(ADMIN))], request: Request) -> JSONResponse:
        """Where the browser goes to log in at HubSpot. The account is only connected after somebody looked at it and said yes."""
        session = session_of(request)
        if s.hubspot is None or not s.public_url or "hubspot" not in (LOCAL if s.local else HOSTED):
            raise DexraflowError("DX602", "This server has no login for HubSpot", fix="Connect it with a key instead.", reason="service_not_offered")
        state, browser = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        desk.store._write("select flow_start(?, 'hubspot', ?, '', '', '', ?, ?, ?, ?)", (_hash(state), _hash(browser), desk.caller.tenant, desk.caller.person, session, MINUTES))
        desk.store.note(desk.caller.label, "hubspot_login_begun")
        answer = JSONResponse({"go": f"{AUTHORIZE}?" + urlencode({"client_id": s.hubspot.client_id, "redirect_uri": s.public_url.rstrip("/") + BACK, "scope": " ".join(SCOPES), "state": state})})
        answer.set_cookie(cookie, browser, max_age=MINUTES * 60, path="/", secure=not s.local, httponly=True, samesite="lax")      # "strict" would not come back from HubSpot
        return answer

    def taken_back(state: str, browser: str) -> tuple[int, int, str]:
        """(customer, person, session) of the login that this browser began. It is gone after the first look, whoever looks."""
        if re.fullmatch(r"[A-Za-z0-9_-]{43}", state):
            with closing(open_to(s.dsn)) as c, c, c.cursor() as q:
                q.execute(f"select tenant, person, session from {_name(s.schema)}.flow_take(%s, 'hubspot', %s)", (_hash(state), _hash(browser)))
                if found := q.fetchone():
                    return int(found[0]), int(found[1]), str(found[2])
        raise _over()

    @contextmanager
    def place() -> Iterator[None]:
        """Taken before the login is looked up, which uses it up: so whoever finds no place can load the same page again."""
        if not places.acquire(blocking=False):
            raise DexraflowError("DX401", "Too many people are connecting HubSpot at the moment", fix="Wait a few seconds, and load this page again.", reason="too_many_requests")
        try:
            yield
        finally:
            places.release()

    @app.get(BACK, include_in_schema=False)
    @place()
    def back(request: Request) -> RedirectResponse:
        """HubSpot sends the browser here. Whoever opens this address proves nothing by it, so what counts is what was stored when the login was begun."""
        asked = request.query_params
        tenant, person, session = taken_back(asked.get("state", ""), request.cookies.get(cookie, ""))
        if s.hubspot is None:
            raise _over()
        if "error" in asked or not re.fullmatch(r"[!-~]{1,2000}", code := asked.get("code", "")):       # its words are not repeated: anybody can write them into a link
            raise DexraflowError("DX602", "HubSpot was not connected", "HubSpot did not give access: it was refused there, or the account does not allow it.", "Begin again in the console.", "login_failed")
        with s.turn(tenant), closing(Connection(s.dsn, tenant, s.schema)) as c, own_secrets():
            store = Store(lambda: c)
            who = store._rows("select name, roles from people where id=? and off_at is null", (person,))
            if not who or ADMIN not in who[0][1]:       # turned off, while HubSpot was open
                raise NotAllowed(ADMIN)
            got = s.hubspot.exchange(code, s.public_url.rstrip("/") + BACK)
            try:
                account, shown, scopes = s.hubspot.about(got.access)
            except DexraflowError:              # it only has the name. Whose login it is, the first answer said, or it is asked in another way
                account, shown, scopes = "", "", ()
            if account and got.account and account != got.account:
                raise DexraflowError("DX602", "HubSpot named two different accounts for one login", fix="Begin again in the console.", reason="other_account")
            account = got.account or account or s.hubspot.account(got.access)
            if not permitted(s.only, "hubspot", account):
                raise DexraflowError("DX602", f"This server takes test accounts only, and {account} is not on its list", fix="Begin again, and choose the test account at HubSpot.", reason="not_on_the_list")
            # Only the lasting secret: the worker makes the first token itself, and so nothing here can be used for half an hour by whoever reads it.
            store.put_pending("hubspot", account, shown or account, " ".join(got.scopes or scopes), s.sealer.seal(tenant, "hubspot", account, {"refresh": got.refresh}), person, session, WAITS)
            store.note(f"{who[0][0]} [p{person}]", "hubspot_login_done", account)
        answer = RedirectResponse(AFTER, 303, {"Referrer-Policy": "no-referrer"})
        answer.delete_cookie(cookie, path="/", secure=not s.local, httponly=True, samesite="lax")
        return answer

    @app.get("/v1/connections/hubspot/pending", tags=["setup"], openapi_extra=s.in_a_browser())
    def pending(desk: Annotated[Any, Depends(p.needs(ADMIN))], request: Request) -> dict:
        """The account that this person opened at HubSpot, to be looked at before it is connected. `missing` is what HubSpot did not allow."""
        if not (found := desk.store.pending("hubspot", desk.caller.person, session_of(request))):
            raise not_there()
        return {**found, "ends_at": found["ends_at"].isoformat()}

    @app.post("/v1/connections/hubspot/confirm", status_code=201, tags=["setup"], openapi_extra=s.in_a_browser())
    def confirm(desk: Annotated[Any, Depends(p.needs(ADMIN))], what: Yes, request: Request) -> dict:
        """Yes, this account. It has to be the one that was shown."""
        if not desk.store.take_pending("hubspot", what.account, desk.caller.person, session_of(request), desk.caller.label):
            raise _over()
        desk.store.note(desk.caller.label, "connected", "hubspot")
        return {"service": "hubspot", "address": what.account}
