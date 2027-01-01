"""The API. It asks and decides, and never talks to a customer's services: that is the worker's, through jobs.

The customer always comes from the login or key. Every answer is about one customer, and what belongs to another one is
"not there". Errors have the standard form of RFC 9457 with Dexraflow's codes.
"""
# Without postponed annotations: FastAPI has to read those that name something inside of `create`.
import asyncio
import json
import logging
import re
import threading
import time
import traceback
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterator, Literal

import psycopg2
from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from typing_extensions import Annotated

from .. import approval
from ..errors import MIN_KEY, DexraflowError, mask, own_secrets
from ..recovery import ledger as L
from ..recovery import policy as policies
from ..recovery.engine import REASONS, RecoveryEngine
from ..recovery.model import NONE, digest
from ..recovery.service import RecoveryService, text
from ..util import parse_ts, utcnow
from . import qualification
from .approvals import AHEAD, CANCELLED, DISCONNECTED, POLICY_OFF, TAKEN_BACK, Journal, fits, noted, removed_lately
from .capabilities import HOSTED, LOCAL, RECOVERY, account_of, for_others, permitted
from .auth import ADMIN, APPROVER, EVENTS, OPERATOR, VIEWER, Auth, Caller, Logins, NotAllowed, NotSignedIn, person_in
from .db import Connection
from .jobs import APPLY, CHECK, CLOSE, DETECT, INSPECT, OVER, PLAN, Jobs
from .ledger import PostgresLedger
from .store import Store
from .views import PUT_AWAY, SWITCHED_OFF, asking, batch_view, can_be_put_away, ends_at, lapsed, leads_view, plan_view, settled
from .web import FOR_PEOPLE, SENDER, SENDERS, UNTIL_SENT, WRONG, Door, origin_of, page, sender

log = logging.getLogger("dexraflow.server")
BODY, POLICY = 256 * 1024, 64 * 1024     # bytes
SLOWEST = 20.0                           # seconds until the whole request has to be here
A_MINUTE, AT_ONCE = 300, 5               # requests of one customer
OPEN = (L.WAITING, L.APPROVED, L.APPLYING)
CLOSED = "its policy"                     # the reason of a cancellation in the journal that is no decision of a person about that plan
ABOUT = "https://dexraflow.example/errors/"


@dataclass
class Settings:
    dsn: str
    sealer: Any                         # `vault.Sealer`, or `kms.KmsSealer`
    journal: Journal
    logins: Logins | None = None
    client_id: str = ""                 # of the command line, at the login service
    schema: str = "public"
    public_url: str = ""                # where people reach this server, such as https://dexraflow.example.com
    api_url: str = ""                   # where programs and the command line reach it, when that is another name. `run.Named` keeps the two apart
    console: Any = None                 # the login of the console at the login service. Without it there is none (`web.py`)
    hubspot: Any = None                 # Dexraflow's own app at HubSpot. Without it HubSpot is connected with a key (`hubspot_login.py`)
    proxies: tuple = ()                 # the networks of what stands in front, whose word about the sender's address counts
    ready: Callable[[], str] = lambda: ""       # why nothing may be done at the moment, such as after a restore, or ""
    local: bool = False                 # one customer on their own computer: n8n may be at a private address
    only: frozenset[str] | None = None  # a test server takes these accounts and no others
    server: tuple[str, str] = ("", "")  # its number and environment, as `db.about` says them. An approval names both
    record: Any = None                  # that the security requirements were shown on this server. Without it a server for customers writes nothing (`qualification.py`)
    a_minute: int = A_MINUTE
    sender_a_minute: int = SENDER       # of one sender without a login that is known, and of all of them together
    senders_a_minute: int = SENDERS
    clock: Callable[[], datetime] = utcnow
    at_once: int = AT_ONCE
    slowest: float = SLOWEST
    _busy: dict[int, int] = field(default_factory=dict)
    _seen: dict[int, list[float]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def in_a_browser(self) -> dict | None:
        """For the API's description of itself, which names the address for programs: what only a browser can use is at the other one."""
        return {"servers": [{"url": self.public_url}]} if self.api_url else None

    def writes(self) -> bool:
        """For people: so that nobody signs or starts something for nothing. What counts is what the worker reads by itself."""
        return not qualification.look(self.record, self.server, self.clock).why

    def too_many(self, tenant: int, cost: float = 1) -> float:
        """Seconds to wait, or 0. Each customer has a limit of their own, so one cannot take the turn of another. What takes long to work out costs more."""
        now = time.monotonic()
        with self._lock:
            level, at = self._seen.get(tenant, [0.0, now])
            level = max(0.0, level - (now - at) * self.a_minute / 60)
            if level >= self.a_minute:
                return 60 / self.a_minute
            self._seen[tenant] = [level + cost, now]
        return 0

    @contextmanager
    def turn(self, tenant: int) -> Iterator[None]:
        """At most so many requests of one customer are worked on at the same time, so one cannot use up what all share: threads and connections."""
        with self._lock:
            if self._busy.get(tenant, 0) >= self.at_once:
                raise DexraflowError("DX401", "Too many requests to Dexraflow at the same time", fix="Wait for the answers of those before.", reason="too_many_requests")
            self._busy[tenant] = self._busy.get(tenant, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                self._busy[tenant] -= 1
                if not self._busy[tenant]:
                    del self._busy[tenant]


class Plain(JSONResponse):
    """JSON in ASCII: every other character is spelled out, so none can make an answer fail, whatever a service once sent."""

    def render(self, content: Any) -> bytes:
        return json.dumps(content, allow_nan=False, separators=(",", ":")).encode("ascii")


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")       # a field that is not known, such as a name for the approval, is an error


Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,99}$")]
Execution = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class Look(Body):
    policy: Name
    execution: Execution


class Approve(Body):
    statement: str = Field(max_length=1000)
    signature: str = Field(max_length=10_000)


class Close(Body):
    why: str = Field("", max_length=300)


class NewPolicy(Body):
    text: str = Field(max_length=POLICY)
    instead_of: int | None = Field(None, ge=0, lt=2**62)         # the version that the text began from, 0 for a new policy. When another one is the newest by now, nothing is stored


class NewConnection(Body):
    service: Literal["n8n", "hubspot", "lemlist", "slack"]
    address: str = Field(max_length=300)
    key: str = Field(min_length=MIN_KEY, max_length=4000)        # a shorter one could not be hidden in messages: it could be part of an ordinary text
    write_key: str = Field("", max_length=4000)


class Event(Body):
    execution: Execution
    workflow: Execution


@dataclass
class Desk:
    """Everything one request can reach: one customer, and no service."""
    caller: Caller
    settings: Settings
    store: Store
    jobs: Jobs
    engine: RecoveryEngine

    @property
    def service(self) -> RecoveryService:
        return RecoveryService(lambda use: self.engine)

    def job(self, kind: str, request: dict, key: str | None, after: float = 0) -> dict:
        return self.jobs.add(kind, request, self.caller.label, key, self.caller.person, self.caller.key, after, audit=True)[0]


def too_often() -> DexraflowError:
    return DexraflowError("DX401", "Too many requests to Dexraflow", fix="Wait a moment.", reason="too_many_requests")


def not_there() -> DexraflowError:
    return DexraflowError("DX602", "There is no such thing in this project", fix="Check the number.", reason="not_found")


def status_of(e: Any) -> int:
    by_reason = {"not_found": 404, "key_reused": 422, "role_missing": 403, "too_many_jobs": 429, "too_many_requests": 429, "account_taken": 409, "belongs_to_policy": 409, "service_not_offered": 409, "not_on_the_list": 409, "policy_off": 409, "too_large": 413, "not_received": 408,
                 "not_a_statement": 422, "key_missing": 400, "not_readable": 400, "not_connected": 409, "not_stopped": 409, "read_only": 409,
                 "held": 503, "not_from_here": 403, "signup_off": 403, "invite_needed": 403, "has_project": 409, "too_many_projects": 429, "too_many_keys": 409, "login_failed": 400, "service_silent": 503, "login_over": 409, "other_account": 409, "other_login": 409, "other_version": 409, qualification.OFF: 409}
    if isinstance(e, NotSignedIn):
        return 401
    if isinstance(e, policies.PolicyError):
        return 422
    return by_reason.get(e.reason) or (409 if e.code in ("DX303", "DX503") or e.reason in REASONS else 503 if e.code in ("DX502", "DX401") else 422 if e.code in ("DX602", "DX102") else 500)


def problem(e: Any, request: Request) -> Response:
    from ..errors import CATALOG
    status = status_of(e)
    out: dict[str, Any] = {"type": ABOUT + e.code, "title": CATALOG[e.code][1] if e.code in CATALOG else "Error", "status": status, "code": e.code, "reason": getattr(e, "reason", ""), "detail": mask(e)[:600],
                           "fix": mask(getattr(e, "fix", "") or "")[:600], "retryable": status in (408, 429, 503), "request_id": request.state.id}
    if isinstance(e, policies.PolicyError):
        out["problems"] = [{"line": p.line, "field": p.field, "message": mask(p.message)[:300]} for p in getattr(e, "problems", [])[:50]]
    if request.scope["path"] in FOR_PEOPLE and "text/html" in request.headers.get("accept", ""):
        return page(out, status)
    return Plain(out, status, media_type="application/problem+json", headers={"Retry-After": "2"} if status in (429, 503) else {"WWW-Authenticate": "Bearer"} if status == 401 else None)


@dataclass
class Parts:
    """What the modules with more endpoints get from `create`: who may ask, and the few helpers that all answers share."""
    app: FastAPI
    settings: Settings
    auth: Auth
    needs: Callable[..., Any]                   # needs(ADMIN): the desk of whoever has this role. needs(): of anybody who belongs to a project
    there: Callable[[Desk, str], dict]
    job_view: Callable[..., dict]               # job_view(desk, job), and with leads=False without how each lead stands
    needed: Callable[[str | None], str]
    open_plans: Callable[[Desk, str], list[dict]]       # of a policy
    door: Door                                  # the limits for whoever is not known yet


def target_of(word: str) -> str:
    if not re.fullmatch(r"R[PB]-[1-9]\d{0,17}", word):
        raise not_there()
    return word


async def whole(request: Request) -> bytes:
    size, parts = 0, []
    async for part in request.stream():
        size += len(part)
        if size > BODY:
            raise DexraflowError("DX602", f"The request is larger than {BODY // 1024} KB", reason="too_large")
        parts.append(part)
    return b"".join(parts)


def create(settings: Settings) -> FastAPI:
    app = FastAPI(title="Dexraflow", version="1", description="Finds what a workflow left undone, proposes the exact correction, and carries it out after a person approved it.",
                  default_response_class=Plain, docs_url=None, redoc_url=None, openapi_url="/v1/openapi.json",
                  servers=[{"url": settings.api_url}] if settings.api_url else None,
                  redirect_slashes=False)       # it would send a client to http://, together with the key in its request: this program does not see that TLS ended in front of it
    auth, door = Auth(settings.dsn, settings.schema, settings.logins, origin_of(settings.public_url, settings.local) if settings.console else ""), Door(settings.sender_a_minute, settings.senders_a_minute)
    flows: dict[str, str] = {}                  # a policy's digest -> its workflow, so that an event reads each policy once

    async def ready(request: Request, call: Any, wait: Door | None = None, reading: Any = None) -> Any:
        """Read the request, and answer it. A stranger waits for a turn in between, when nothing has to be read any more."""
        try:                                    # counted while it is read: the length that is announced can be a lie
            with reading or nullcontext():
                request._body = await asyncio.wait_for(whole(request), settings.slowest)
        except asyncio.TimeoutError:
            raise DexraflowError("DX602", "The request did not arrive in time", fix="Send it again.", reason="not_received") from None
        except ClientDisconnect:                # nobody is there to read an answer, and anybody can do it: no line in the log
            raise DexraflowError("DX602", "The request ended before it was whole", reason="not_received") from None
        if wait:
            await wait.turn()
        try:
            if why := await run_in_threadpool(settings.ready):
                raise DexraflowError("DX502", why, fix="Whoever runs this server has to look at it first.", reason="held")
            return await call(request)          # it comes back when the answer begins, and the endpoint is through then
        finally:
            try:
                if desk := request.state.desk:  # not when the answer is out: whoever reads it slowly must not hold a connection to the database, and a turn of the customer
                    await run_in_threadpool(desk.close)
            finally:
                if wait:
                    wait.done()

    @app.middleware("http")
    async def around(request: Request, call: Any) -> Any:
        request.state.id, request.state.refused, request.state.counted, who = f"req_{uuid.uuid4().hex[:16]}", False, False, sender(request, settings.proxies)
        request.state.sender, request.state.desk = who, None
        sends = request.headers.get("content-length", "0") != "0" or "transfer-encoding" in request.headers
        here = request.scope.get(UNTIL_SENT) or ExitStack()          # left when the answer is out, which `run.Named` sees. The answer of `call` only begins then
        try:
            if request.scope["path"] == "/healthz":         # the same value as in `run.Named`: the url is read again, and "/health%0Az" would be this one. It only says that the program runs, so it neither waits nor reads what was sent
                request._body = b""
                answer = await call(request)
            elif tenant := auth.known(request):             # let in lately: this counts for the customer, before the database is asked
                if settings.too_many(tenant):
                    raise too_often()
                request.state.counted = True
                here.enter_context(door.customer(tenant))
                answer = await ready(request, call, reading=door.reading(True) if sends else None)
            else:
                here.enter_context(door.guest(who))
                answer = await ready(request, call, door, door.reading(False) if sends else None)
            if request.state.refused:                       # a login that was not one had the database asked for nothing
                door.charge(who, WRONG - 1)
        except DexraflowError as e:
            answer = problem(e, request)
        except psycopg2.Error as e:
            answer = problem(DexraflowError("DX502", f"The server's database is not available ({type(e).__name__})", fix="Try again."), request)
        except Exception as e:                  # noqa: BLE001  its text can hold a value or a key, so only its kind and place are kept
            at = traceback.extract_tb(e.__traceback__)[-1]
            log.error("%s: %s at %s:%s", request.state.id, type(e).__name__, at.filename.rsplit("/", 1)[-1], at.lineno)
            answer = problem(DexraflowError("DX901", "Dexraflow hit a problem of its own", fix="Try again. If it stays, write to Dexraflow with the request_id."), request)
        if UNTIL_SENT not in request.scope:
            here.close()
        answer.headers["X-Request-Id"] = request.state.id
        answer.headers["Cache-Control"] = "no-store"
        return answer

    @app.exception_handler(DexraflowError)
    @app.exception_handler(policies.PolicyError)
    async def known(request: Request, e: Any) -> Response:
        return problem(e, request)

    @app.exception_handler(RequestValidationError)
    async def unreadable(request: Request, e: RequestValidationError) -> Response:      # without the value that was sent
        where = "; ".join(f"{'.'.join(str(x) for x in p['loc'][1:]) or 'the request'}: {p['msg']}" for p in e.errors()[:5])
        return problem(DexraflowError("DX602", f"The request cannot be read: {text(where, 400)}", reason="not_readable"), request)

    @app.exception_handler(HTTPException)
    async def other(request: Request, e: HTTPException) -> Response:
        return problem(not_there(), request)

    # ------------------------------------------------------------ who asks, and what they can reach
    @contextmanager
    def desk_for(caller: Caller) -> Iterator[Desk]:
        connect = lambda: Connection(settings.dsn, caller.tenant, settings.schema)      # noqa: E731
        opened: list[Any] = []
        try:
            one = connect()                     # for everything in this request: it does one thing after the other
            opened.append(one)
            store, jobs, ledger = Store(lambda: one), Jobs(lambda: one), PostgresLedger(lambda: one, settings.clock)
            nothing: Any = None
            yield Desk(caller, settings, store, jobs, RecoveryEngine(nothing, nothing, ledger, clock=settings.clock, policy_store=store.versions()))
        finally:
            for x in opened:
                x.close()

    def allowed(role: str = "") -> Callable[..., Desk]:
        """The desk is left in `ready`. As a dependency with `yield` it would stay open until the answer is out with some versions of FastAPI, and not with others."""
        def who(request: Request) -> Desk:
            caller = auth.asks(request)
            if not request.state.counted and settings.too_many(caller.tenant):
                raise too_often()
            if role:
                caller.need(role)
            request.state.desk = desk = ExitStack()
            desk.enter_context(settings.turn(caller.tenant))
            return desk.enter_context(desk_for(caller))
        return who
    Anyone = Annotated[Desk, Depends(allowed())]
    Viewer = Annotated[Desk, Depends(allowed(VIEWER))]
    Operator = Annotated[Desk, Depends(allowed(OPERATOR))]
    Approver = Annotated[Desk, Depends(allowed(APPROVER))]
    Admin = Annotated[Desk, Depends(allowed(ADMIN))]
    Events = Annotated[Desk, Depends(allowed(EVENTS))]
    Key = Annotated[str | None, Header(alias="Idempotency-Key", description="Your own word for this request. The same one again gives the same job.")]

    def needed(key: str | None) -> str:
        if not key or not re.fullmatch(r"[\x21-\x7e]{8,200}", key):
            raise DexraflowError("DX602", "The Idempotency-Key is missing, or is not 8 to 200 visible characters", fix="Send a new one for each new request, and the same one when you try again.", reason="key_missing")
        return key

    def same_login(desk: Desk, person: int) -> bool:
        """Is this the caller, also under an earlier number? Somebody who was turned off and added again is a new person here."""
        return bool(desk.store._rows("select 1 from people a join people b on a.issuer = b.issuer and a.subject = b.subject where a.id=? and b.id=?", (person, desk.caller.person)))

    def askers(ledger: Any, plans: list[dict]) -> set[int]:
        """Who asked for these plans. One that a look made in place of a closed one is still theirs who asked for that: otherwise a new version of the policy would let them approve the same change.
        Also when that one lapsed, or was put away since."""
        by = lambda p: person_in(ledger.people(p["id"]).get("planned", ""))      # noqa: E731
        out = {p["id"]: by(p) for p in plans}
        closed = sorted((q for s in (L.INVALIDATED, L.EXPIRED, L.REJECTED) for q in ledger.plans(s)), key=lambda q: -q["id"]) if None in out.values() else []            # the newest first
        for p in plans:
            keys = {a["key"] for a in p["body"]["actions"]}
            before = (n for q in closed if q["id"] < p["id"] and keys & {a["key"] for a in q["body"]["actions"]} and (n := by(q)) is not None)
            out[p["id"]] = next(before, None) if out[p["id"]] is None else out[p["id"]]
        return {n for n in out.values() if n is not None}

    def there(desk: Desk, target: str) -> dict:
        try:
            return desk.engine.ledger.plan(int(target[3:])) if target.startswith("RP-") else desk.engine.ledger.batch(int(target[3:]))
        except DexraflowError as e:
            raise not_there() if e.code == "DX602" else e from e

    def job_view(desk: Desk, job: dict, leads: bool = True) -> dict:
        out = {"id": job["id"], "kind": job["kind"], "status": job["status"], "request": job["request"], "started_by": job["by_whom"], "created_at": job["created_at"].isoformat(),
               "finished_at": job["finished_at"].isoformat() if job["finished_at"] else None, "stop_asked_by": job["stop_asked"], "result": job["result"]}
        if leads and job["kind"] == APPLY:
            out["leads"] = leads_view(desk.engine, job["request"]["target"])
        return out

    @app.get("/v1/login", tags=["setup"])
    def login() -> dict:
        """Where `dexraflow login` goes. The only answer that needs no login."""
        if not settings.logins:
            raise not_there()
        return {"issuer": settings.logins.issuer, "audience": settings.logins.audience, "client_id": settings.client_id}

    # ------------------------------------------------------------ looking and planning
    @app.post("/v1/recovery/inspect", status_code=202, tags=["recovery"])
    def inspect(desk: Operator, what: Look, key: Key = None) -> dict:
        """Look at one execution. Proposes nothing."""
        desk.store.policy_in_use(what.policy)
        return job_view(desk, desk.job(INSPECT, what.model_dump(), needed(key)))

    @app.post("/v1/recovery/plans", status_code=202, tags=["recovery"])
    def plan(desk: Operator, what: Look, key: Key = None) -> dict:
        """Look, and store a plan for each lead that can be recovered."""
        desk.store.policy_in_use(what.policy)
        return job_view(desk, desk.job(PLAN, what.model_dump(), needed(key)))

    @app.get("/v1/recovery/plans", tags=["recovery"])
    def plans(desk: Viewer, status: str | None = None, before: Annotated[int | None, Field(ge=1, lt=2**62)] = None, limit: Annotated[int, Field(ge=1, le=200)] = 200, alone: bool = False, approved: bool = False) -> dict:
        """The newest plans, or those with this status, such as `awaiting_approval`, and with `approved` only those that somebody approved at some time. `next` is the value of `before` for the page after this one.
        With `alone` those of a batch are left out, so a page can have fewer than `limit`, or none, and `next` all the same.
        `settled`: nobody has to do anything about this plan any more. Each change it was for is right by now, or a newer plan for the same lead speaks for it: it has the same change, or says under `remaining` that somebody changed the value in the meantime.
        So does a decision of a person about any plan with the same change, older or newer and also of another policy, but only one that was made after this plan had ended.
        A proposal that nobody approved in time is settled, and so is one that was closed before that and whose change the policy does not cover any more, or may not write.
        A proposal that lapsed and a plan that was cancelled because its policy was switched off do not count as newer, and for a plan that is `unresolved` only one with the same change that a person approved or refused after it had ended. A plan whose values were removed is settled. It is as new as the last look at the execution. `mode` is that of its policy: a plan of a policy that is `read_only` can never be approved."""
        rows = desk.engine.ledger.plans(status, before, limit + 1, approved)
        more, rows = len(rows) > limit, rows[:limit]
        in_batch, done = {n: f"RB-{b['id']}" for b in desk.engine.ledger.batches() for n in b["plans"]}, settled(desk.engine, desk.store._rows, rows)
        return {"plans": [{"id": f"RP-{p['id']}", "status": p["status"], "created_at": p["created_at"], "execution": p["body"]["workflow"]["execution_id"], "batch": in_batch.get(p["id"]),
                           "policy": p["body"]["policy"]["name"], "mode": p["body"]["policy"].get("mode"), "settled": p["id"] in done, **ends_at(desk.engine, p["status"], p["created_at"], p["approval"])} for p in rows if not (alone and p["id"] in in_batch)],
                "next": rows[-1]["id"] if more else None}

    @app.get("/v1/recovery/plans/{target}", tags=["recovery"])
    @app.get("/v1/recovery/batches/{target}", tags=["recovery"], name="batch")
    def show(desk: Viewer, target: str) -> dict:
        """The whole plan or batch, with everything an approver has to know, and its code."""
        found = there(desk, target_of(target))
        return plan_view(desk.engine, found) if target.startswith("RP-") else batch_view(desk.engine, found)

    # ------------------------------------------------------------ deciding
    @app.post("/v1/recovery/plans/{target}/approve", tags=["recovery"])
    @app.post("/v1/recovery/batches/{target}/approve", tags=["recovery"], name="approve_batch")
    def approve(desk: Approver, target: str, what: Approve) -> dict:
        """Approve exactly what was signed. The name comes from the login. The worker checks the signature again before each write."""
        found, who, now = there(desk, target_of(target)), desk.caller, settings.clock()
        if who.session:                         # what a browser shows could be somebody else's page. The approver's own computer works out what is signed
            raise DexraflowError("DX602", "A plan is approved on your own computer, not in the browser",
                                 fix=f"Run: {f'dexraflow login --server {settings.api_url} and then ' if settings.api_url else ''}dexraflow recovery approve {target} --remote", reason="not_from_here")
        if not settings.writes():
            raise qualification.refused()
        said = approval.read(what.statement)
        until = parse_ts(said["until"])
        if (said["server"], said["environment"]) != settings.server or said["customer"] != str(who.tenant) or said["target"] != target or said["approver"] != f"p{who.person}":
            raise DexraflowError("DX303", "This was signed for something else, or by somebody else", fix="Approve with your own login and key.", reason="other_statement")
        if now >= until or parse_ts(said["from"]) > now + AHEAD:
            raise DexraflowError("DX303", "The signed approval is over, or begins later", fix="Check the clock of your computer, and approve again.", reason="approval_expired")
        keys = desk.store._rows("select signing_key from people where id=?", (who.person,))
        if not keys or not approval.signed_by(what.statement, what.signature, said["approver"], [k for k in keys[0] if k]):
            raise DexraflowError("DX303", "The signature is not one of the key that is registered for you", fix="Ask an admin which key is registered.", reason="wrong_signature")
        ledger = desk.engine.ledger
        waiting = [found] if target.startswith("RP-") else [p for n in found["plans"] if (p := ledger.plan(n))["status"] == L.WAITING]
        if desk.store._rows("select 1 from tenants where four_eyes") and any(same_login(desk, n) for n in askers(ledger, waiting)):
            raise DexraflowError("DX303", "Whoever asked for a plan cannot approve it in this project, nor the one that Dexraflow made in its place", fix="Ask another approver.", reason="own_plan")
        if why := next((x for p in waiting if (x := fits(said, p, now))), ""):      # the worker would refuse it later
            raise DexraflowError("DX303", f"The signed approval does not count: {why}", fix="Check the clock of your computer, and approve again.", reason="approval_expired")
        if removed_lately(settings.journal.entries(who.tenant), said["approver"], parse_ts(said["from"])):       # the worker would not count it
            raise DexraflowError("DX303", "The role of an approver was taken from you a moment ago, and given back", fix="Wait three minutes, and approve again.", reason="approver_removed")
        proof: dict[str, Any] = {"statement": what.statement, "signature": what.signature}
        if target.startswith("RB-") and waiting and not noted(settings.journal.entries(who.tenant), target, [ledger.plan(n) for n in found["plans"]]):
            raise DexraflowError("DX503", f"The journal does not know {target} yet, or knows it with other plans", "A cancellation of it could then miss a plan.",
                                 fix="Ask for a plan of this execution again, or wait for the next look. If this comes again, have the customer paused: the database may have been changed.", reason="batch_not_confirmed")
        if target.startswith("RB-"):
            proof["plans"] = [[p["id"], p["digest"]] for p in waiting]
        # The same person sending the same code again gets the same answer.
        if not waiting or target.startswith("RP-") and found["status"] == L.APPROVED:
            before = [p for p in ([found] if target.startswith("RP-") else [ledger.plan(n) for n in found["plans"]]) if p["approval"]]
            if before and not any(p["status"] in (L.REJECTED, L.CANCELLED, L.EXPIRED, L.INVALIDATED) for p in before) and all((p["approval"].get("proof") or {}).get("statement") == what.statement for p in before):
                return show(desk, target)
        desk.engine.ledger.line = (who.label, "approved", target)
        out = desk.service.approve(target, who.label, said["code"], proof, until)
        return {**show(desk, target), **({"refused": out["refused"]} if out.get("refused") else {})}

    @app.post("/v1/recovery/plans/{target}/reject", tags=["recovery"])
    @app.post("/v1/recovery/batches/{target}/reject", tags=["recovery"], name="reject_batch")
    def reject(desk: Approver, target: str, what: Close | None = None, key: Key = None) -> Any:
        """Reject a proposal, or cancel an approval. One that was interrupted is closed by a job: the worker makes sure that nobody works on it.
        A plan that ended as `invalidated` and that nobody had approved can be rejected too: that puts it away, so that it needs nobody any more (`can_be_put_away`). One that had
        lapsed, or that a newer one replaced, cannot: it is over already. Of older plans this takes only those off the overview that nobody had approved either, and only for the same changes."""
        if key is not None:
            needed(key)
        found, who, why = there(desk, target_of(target)), desk.caller, text(what.why if what else "")
        ledger = desk.engine.ledger
        every = [found] if target.startswith("RP-") else [ledger.plan(n) for n in found["plans"]]
        if key is not None and desk.jobs.known(key):        # the answer to this very request was lost
            job = desk.job(CLOSE, {"target": target, "why": why}, key)
            confirmed(who, target, every)
            return Plain(job_view(desk, job), 202)
        if any(p["status"] == L.APPLYING for p in every):   # that takes a job. Checked before anything is done
            needed(key)
        cancelled(who, every, target)           # whatever the database says about them
        mine = [p for p in every if p["status"] in OPEN or can_be_put_away(desk.engine, p)]
        this = f"{target} {digest([key])}"
        if not mine:
            confirmed(who, target, every)
            if key is not None and desk.store.was_noted(who.label, "rejected_by_request", this):       # the answer to this very request was lost
                return show(desk, target)
            # The line failed the first time, and then the worker closed the plan because of the journal. Every try is in the journal, also one that came too late: only one from before the end counts.
            tries = [parse_ts(e["at"]) for e in settings.journal.entries(who.tenant) if (e["what"], e.get("target"), e.get("by")) == (CANCELLED, target, who.label)]
            taken = [p for p in every if p["status"] in (L.INVALIDATED, L.FAILED) and (p["result"] or "").endswith(TAKEN_BACK)]
            if any(parse_ts(p["created_at"]) <= at <= parse_ts(p["updated_at"]) for p in taken for at in tries):
                covers = [target, *(f"RB-{b['id']}" for b in ledger.batches() if target == f"RP-{found['id']}" and found["id"] in b["plans"])]       # the line of a batch is also that of its plans
                if not any(desk.store.was_noted(who.label, "rejected", x) for x in covers):
                    desk.store.note(who.label, "rejected", target)
            raise DexraflowError("DX303", f"{target} is over, so it cannot be rejected", reason="closed")
        if key is None or not desk.store.was_noted(who.label, "rejected_by_request", this):        # before the plans are closed: the same request again finds nothing open, and would leave it out
            desk.store.note(who.label, "rejected", target, *([("rejected_by_request", this)] if key is not None else []))
        away = [p for p in mine if can_be_put_away(desk.engine, p)]
        listed = {**{p["id"]: [] for p in away}, **asking(desk.engine, desk.store._rows, away)}         # once for all: each question reads every plan of the execution
        for p in mine:
            end(desk, p, why, cancel=False, listed=listed)
        job = desk.job(CLOSE, {"target": target, "why": why}, key) if any(ledger.plan(p["id"])["status"] == L.APPLYING for p in mine) else None
        confirmed(who, target, every)
        return Plain(job_view(desk, job), 202) if job else show(desk, target)

    def confirmed(who: Caller, target: str, plans: list[dict]) -> None:
        """On every way out of a cancellation, also when the same request comes again: a plan that the database hides may still be open."""
        if target.startswith("RB-") and not noted(settings.journal.entries(who.tenant), target, plans):
            raise DexraflowError("DX503", f"What is shown of {target} was cancelled, but the journal does not confirm that these are all of its plans",
                                 fix="Look at every open plan and reject it by its own number. If this comes again, have the customer paused: the database may have been changed.", reason="batch_not_confirmed")

    def cancelled(who: Caller, plans: list[dict], target: str = "", **more: str) -> None:
        """First where nobody can take it back, then in the database. For every plan, also one that only waits or seems to be over: the
        database may be wrong about it, and somebody else can approve it in this moment."""
        whole = [{"what": CANCELLED, "target": target, "by": who.label}] if target.startswith("RB-") else []
        settings.journal.add_all(who.tenant, [*whole, *({"what": CANCELLED, "target": f"RP-{p['id']}", "plan": digest(p["body"]), "by": who.label, **more} for p in plans)])

    def end(desk: Desk, plan: dict, why: str, cancel: bool, listed: dict[int, list[str]] | None = None) -> None:
        """Reject or cancel it, also when it was approved in this moment. One that a worker has begun is left to the worker, which looks into the journal.
        One that was closed before anybody approved it ends as rejected. Its changes stay as they are noted: a newer plan can hold them.
        `listed`: for which changes each of those is on the overview now. One that was closed only in this moment is asked about here."""
        for _ in range(3):
            p = desk.engine.ledger.plan(plan["id"])
            now = p["status"]
            if can_be_put_away(desk.engine, p) and not cancel:
                mine = (listed if listed and p["id"] in listed else asking(desk.engine, desk.store._rows, [p])).get(p["id"], [])        # it speaks only for what it was on the overview for
                desk.engine.ledger.move(p["id"], L.REJECTED, (L.INVALIDATED,), PUT_AWAY + (f": {why}" if why else ""), by=desk.caller.label, listed=mine)
                return
            if now not in (L.WAITING, L.APPROVED):
                return
            try:
                desk.engine.reject(plan["id"], desk.caller.label, why, cancel=cancel or now == L.APPROVED, started=False)
                return
            except DexraflowError as e:
                if e.code != "DX602":
                    raise

    # ------------------------------------------------------------ applying
    @app.post("/v1/recovery/plans/{target}/apply", status_code=202, tags=["recovery"])
    @app.post("/v1/recovery/batches/{target}/apply", status_code=202, tags=["recovery"], name="apply_batch")
    def apply(desk: Operator, target: str, key: Key = None) -> dict:
        """Carry out what was approved, or look after an interrupted one. A finished job does not mean that every lead is recovered: see `leads`.
        On a server that does not write yet only the second one is possible."""
        found = there(desk, target_of(target))
        mine = [found] if target.startswith("RP-") else [desk.engine.ledger.plan(n) for n in found["plans"]]
        needed(key)
        if not desk.jobs.known(key) and not any(p["status"] == L.APPLYING for p in mine) and not settings.writes():      # what was interrupted is only read, and the worker writes nothing else then
            raise qualification.refused()
        if not desk.jobs.known(key) and not any(p["status"] in (L.APPROVED, L.APPLYING) for p in mine):
            raise DexraflowError("DX303", f"Nothing of {target} is approved", fix="An approver decides first.", reason="not_approved")
        return job_view(desk, desk.job(APPLY, {"target": target}, key))

    # ------------------------------------------------------------ what is known
    @app.get("/v1/recovery/operations/{key}", tags=["recovery"])
    def operation(desk: Viewer, key: str) -> dict:
        """One change for one lead: its state, evidence and attempts."""
        found = desk.engine.ledger.operation(key) if re.fullmatch(r"[0-9a-f]{16,128}", key) else None
        if not found:
            raise not_there()
        return {"operation": found, "attempts": desk.engine.ledger.attempts(key)}

    @app.get("/v1/recovery/history", tags=["recovery"])
    def history(desk: Viewer, target: str | None = None, before: int | None = None, limit: Annotated[int, Field(ge=1, le=500)] = 100) -> dict:
        """What happened, the newest first. `next` is the value of `before` for the page after this one."""
        if target:
            there(desk, target_of(target))
        rows = [e for e in reversed(desk.service.history(target)) if before is None or e["id"] < before][:limit + 1]
        return {"events": rows[:limit], "next": rows[limit - 1]["id"] if len(rows) > limit else None}

    @app.get("/v1/jobs/{number}", tags=["jobs"])
    def job(desk: Viewer, number: Annotated[int, Field(ge=1, lt=2**62)]) -> dict:
        return job_view(desk, desk.jobs.get(number))

    @app.post("/v1/jobs/{number}/cancel", tags=["jobs"])
    def cancel(desk: Viewer, number: Annotated[int, Field(ge=1, lt=2**62)]) -> dict:
        """One that waits ends at once, one that runs after the lead it is at."""
        if not desk.caller.roles & {OPERATOR, APPROVER}:
            raise NotAllowed(OPERATOR)
        found = desk.jobs.get(number)
        if found["kind"] == DETECT:
            raise DexraflowError("DX602", "The look for failed executions belongs to its policy", fix="Switch the policy off to end it.", reason="belongs_to_policy")
        if found["status"] not in OVER:
            found = desk.jobs.stop(number, desk.caller.label)
        said = (desk.caller.label, "job_cancelled", f"job {number}")
        if found["stop_asked"] == desk.caller.label and not desk.store.was_noted(*said):        # also when it is over by now: the line can have failed the first time
            desk.store.note(*said)
        return job_view(desk, found)

    @app.post("/v1/executions/events", status_code=202, tags=["jobs"])
    def event(desk: Events, what: Event) -> dict:
        """An execution ended. It is a hint, never evidence, and it decides nothing: the next look at this workflow comes earlier.
        All that arrive within a minute lead to one look."""
        def flow(p: dict) -> str:
            if p["digest"] not in flows:
                now = desk.store.policy(p["name"]) or p             # can be a newer one by now, so its own digest counts
                flows[now["digest"]] = policies.parse(now["body"], "").workflow_id
                return flows[now["digest"]]
            return flows[p["digest"]]
        ours = [p for p in desk.store.policies() if p["enabled"] and flow(p) == what.workflow]
        if not ours:
            raise not_there()
        now = time.time()
        jobs = [desk.job(DETECT, {"policy": p["name"], "version": p["version"], "once": True}, f"event {p['version']} {int(now // 60)}", 60 - now % 60) for p in ours]
        return {"jobs": [j["id"] for j in jobs]}

    # ------------------------------------------------------------ what a customer sets up
    @app.get("/v1/policies", tags=["setup"])
    def policy_list(desk: Viewer) -> dict:
        """`last_look` says when Dexraflow last looked for executions that need a recovery, what went wrong then, and what needs a person."""
        return {"policies": [{**p, "at": p["at"].isoformat(), "last_look": desk.jobs.last_look(p["version"])} for p in desk.store.policies()]}

    @app.post("/v1/policies", status_code=201, tags=["setup"])
    def policy_new(desk: Admin, what: NewPolicy) -> dict:
        """A new version. It closes the open plans of every other version, and switches the look for failed executions on. With `instead_of`, the version
        that the text began from (0 for a new policy), it is refused when somebody stored another one or switched it off since."""
        if len(what.text.encode()) > POLICY:
            raise DexraflowError("DX602", f"A policy has at most {POLICY // 1024} KB", reason="too_large")
        if settings.too_many(desk.caller.tenant, len(what.text) / 1000):       # reading one holds up everybody on this server: about 30 ms for each KB
            raise DexraflowError("DX401", "Too many policies were sent to Dexraflow", fix="Wait a minute.", reason="too_many_requests")
        found = desk.store.add_policy(what.text, desk.caller.label, what.instead_of)
        close_open(desk, found["name"])         # each time: whoever sends the same again may do so because this failed
        return {k: found[k] for k in ("name", "version", "digest", "enabled")}

    @app.post("/v1/policies/{name}/disable", tags=["setup"])
    def policy_off(desk: Admin, name: str) -> dict:
        if not desk.store.policy(name):
            raise DexraflowError("DX602", f"There is no policy {name}", reason="not_found")
        settings.journal.add(POLICY_OFF, desk.caller.tenant, policy=name, by=desk.caller.label)
        found = desk.store.disable_policy(name, desk.caller.label)
        close_open(desk, name)
        desk.store.note(desk.caller.label, "policy_off", name)
        return {k: found[k] for k in ("name", "version", "digest", "enabled")}

    def still_open(desk: Desk, name: str) -> list[dict]:
        return [p for p in desk.engine.ledger.plans() if p["body"]["policy"]["name"] == name and p["status"] in OPEN]

    def open_plans(desk: Desk, name: str) -> list[dict]:
        """As a person counts them. That a proposal lapsed is noted only when somebody tries, so the ledger can still call it open."""
        return [p for p in still_open(desk, name) if not lapsed(desk.engine, p)]

    def close_open(desk: Desk, name: str) -> None:
        """Close the open plans that are not of the version that counts now. A new version decides nothing about their leads: the next look can propose them anew, and until somebody does the
        overview lists them. To switch a policy off is a decision. What nobody approved in time is over already, and ends as that.
        A plan that such a closing cancelled in the journal can never be applied, so it is closed whatever its version: somebody can have gone back to the old text after a try that failed half-way.
        One that a person cancelled there stays open for them: they try again, and until then it is no new proposal."""
        plans = still_open(desk, name)          # before the version is read: what somebody stores and proposes in between is not among them
        if not plans:
            return
        newest, since = desk.store.policy(name), settings.clock() - AHEAD
        now = newest["digest"] if newest and newest["enabled"] else ""
        notes: dict[Any, list[dict]] = {}
        for e in settings.journal.entries(desk.caller.tenant):
            if e["what"] == CANCELLED:
                notes.setdefault((e.get("target"), e.get("plan")), []).append(e)
        noted_at = {p["id"]: notes.get((f"RP-{p['id']}", digest(p["body"])), []) for p in plans}
        mine = [p for p in plans if p["body"]["policy"]["digest"] != now or noted_at[p["id"]] and all(e.get("because") == CLOSED for e in noted_at[p["id"]])]
        cancelled(desk.caller, [p for p in mine if not (known := noted_at[p["id"]]) or parse_ts(known[-1]["at"]) < since], because=CLOSED)       # a note of just now covers what this one would, for as long as an approval can begin ahead of its time
        for p in mine:
            if lapsed(desk.engine, p):
                desk.engine.ledger.move(p["id"], L.EXPIRED, (L.WAITING,), L.LAPSED, operations=NONE)
            elif now:
                why = "its policy was changed" if p["body"]["policy"]["digest"] != now else "it was cancelled before"
                desk.engine.ledger.move(p["id"], L.INVALIDATED, (L.WAITING, L.APPROVED), why, operations=NONE, by=desk.caller.label)
            else:
                end(desk, p, SWITCHED_OFF, cancel=True)

    @app.get("/v1/connections", tags=["setup"])
    def connection_list(desk: Viewer) -> dict:
        """Which services are connected, and whether the key has opened the account yet. A key is never shown again."""
        return {"connections": [{**c, "at": c["at"].isoformat()} for c in desk.store.connections()]}

    @app.post("/v1/connections", status_code=201, tags=["setup"])
    def connection_new(desk: Admin, what: NewConnection) -> dict:
        from ..recovery.n8n import N8nEvidence
        if what.service not in (LOCAL if settings.local else HOSTED):
            raise DexraflowError("DX602", f"{what.service} cannot be connected to this server", "Only a server on your own computer can use it for now.", reason="service_not_offered")
        key, write_key = what.key.strip(), what.write_key.strip()
        if any(len(k) < MIN_KEY or not re.fullmatch(r"[!-~]+", k) for k in (key, *([write_key] if what.write_key else []))):
            raise DexraflowError("DX602", f"The key is empty, shorter than {MIN_KEY} characters, or has characters that do not belong in a key", reason="not_readable")
        address = what.address.strip().rstrip("/")
        if what.service == "n8n":
            try:
                with own_secrets():             # only its check of the address. Nothing is called, and the key is not kept
                    N8nEvidence(address, key)
            except DexraflowError as e:
                raise DexraflowError("DX602", "This is not the address of an n8n API", "It looks like https://n8n.example.com/api/v1.", reason="not_readable") from e
        account = account_of(what.service, address)
        if not account:
            raise DexraflowError("DX102", "The address of n8n has characters that do not belong there", "A name with other letters has to be written in its xn-- form.", reason="not_readable") if what.service == "n8n" else \
                DexraflowError("DX602", "The address is the number of the account: the portal, team or workspace", reason="not_readable")
        if not settings.local and not for_others(what.service, address):
            raise DexraflowError("DX102", "n8n has to be at an https:// address on the internet, at the usual port, with a name and not an IPv6 number", reason="not_readable")
        secrets = {"key": key, **({"write_key": write_key} if write_key else {})}
        if not permitted(settings.only, what.service, address):
            raise DexraflowError("DX602", f"This server takes test accounts only, and {account} is not on its list", reason="not_on_the_list")
        desk.store.connect_service(what.service, address, account, settings.sealer.seal(desk.caller.tenant, what.service, address, secrets), desk.caller.label)
        return {"service": what.service, "address": address}

    @app.post("/v1/connections/{service}/check", status_code=202, tags=["setup"])
    def connection_check(desk: Admin, service: str, key: Key = None) -> dict:
        """A job that opens this one connection, whatever else is connected, and writes nothing. Afterwards the account belongs to this project."""
        if service not in {c["service"] for c in desk.store.connections()}:
            raise DexraflowError("DX602", "This service is not connected", reason="not_connected")
        return job_view(desk, desk.job(CHECK, {"service": service}, needed(key)))

    @app.delete("/v1/connections/{service}", tags=["setup"])
    def connection_off(desk: Admin, service: str) -> dict:
        """A key is gone at once. A login at HubSpot is not used any more from now on, and a job withdraws it there."""
        if not any(x["service"] == service for x in desk.store.connections()):
            raise not_there()
        settings.journal.add(DISCONNECTED, desk.caller.tenant, service=service, by=desk.caller.label)      # first where a restore of the database does not take it back
        kind = desk.store.leave(service, desk.caller.label)
        if not kind:
            raise not_there()
        return {"service": service, "connected": False, **({"login": "Dexraflow does not use it any more, and is withdrawing it at HubSpot. Should HubSpot not answer, remove Dexraflow there under Connected apps."} if kind == "oauth" else {})}

    @app.get("/v1/me", tags=["setup"])
    def me(desk: Anyone) -> dict:
        """Who this login or key is, and at which server. An approver's computer needs all of it for what it signs. `writes`: false while this server does not write to any service yet."""
        c = desk.caller
        return {"customer": c.tenant, "person": f"p{c.person}", "name": c.name, "roles": sorted(c.roles), "program": not c.is_person, "server": settings.server[0], "environment": settings.server[1], "writes": settings.writes()}

    @app.get("/v1/connectors/capabilities", tags=["setup"])
    def connectors(desk: Viewer) -> dict:
        return {"connectors": [c for c in RECOVERY if settings.local or c["hosted"]]}

    from . import hubspot_login, pages, projects, reads, web
    parts = Parts(app, settings, auth, allowed, there, job_view, needed, open_plans, door)
    for module in (web, projects, hubspot_login, reads, pages):
        module.add(parts)
    return app

