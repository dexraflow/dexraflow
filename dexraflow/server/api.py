"""The API. It asks and decides, and never talks to a customer's services: that is the worker's, through jobs.

The customer always comes from the login or key. Every answer is about one customer, and what belongs to another one is
"not there". Errors have the standard form of RFC 9457 with Dexraflow's codes.
"""
# Without postponed annotations: FastAPI has to read those that name something inside of `create`.
import logging
import re
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterator, Literal
from urllib.parse import urlsplit

import psycopg2
from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.exceptions import HTTPException
from typing_extensions import Annotated

from .. import approval
from ..errors import DexraflowError, mask
from ..recovery import ledger as L
from ..recovery import policy as policies
from ..recovery.engine import REASONS, RecoveryEngine
from ..recovery.model import digest
from ..recovery.service import RecoveryService, text
from ..util import parse_ts, utcnow
from .approvals import AHEAD, CANCELLED, Journal
from .capabilities import HOSTED, LOCAL, RECOVERY, permitted
from .auth import ADMIN, APPROVER, EVENTS, OPERATOR, VIEWER, Auth, Caller, Logins, NotAllowed, NotSignedIn, person_in
from .db import Connection
from .jobs import APPLY, CLOSE, DETECT, INSPECT, OVER, PLAN, Jobs
from .ledger import PostgresLedger
from .store import Store
from .vault import Sealer
from .views import batch_view, leads_view, plan_view

log = logging.getLogger("dexraflow.server")
BODY, POLICY = 256 * 1024, 64 * 1024     # bytes
A_MINUTE = 300                           # requests of one customer
ABOUT = "https://dexraflow.example/errors/"


@dataclass
class Settings:
    dsn: str
    sealer: Sealer
    journal: Journal
    logins: Logins | None = None
    client_id: str = ""                 # of the command line, at the login service
    schema: str = "public"
    local: bool = False                 # one customer on their own computer: n8n may be at a private address
    only: frozenset[str] | None = None  # a test server takes these accounts and no others
    a_minute: int = A_MINUTE
    clock: Callable[[], datetime] = utcnow
    _seen: dict[int, list[float]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def too_many(self, tenant: int) -> float:
        """Seconds to wait, or 0. Each customer has a limit of their own, so one cannot take the turn of another."""
        now = time.monotonic()
        with self._lock:
            level, at = self._seen.get(tenant, [0.0, now])
            level = max(0.0, level - (now - at) * self.a_minute / 60)
            if level >= self.a_minute:
                return 60 / self.a_minute
            self._seen[tenant] = [level + 1, now]
        return 0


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


class NewConnection(Body):
    service: Literal["n8n", "hubspot", "lemlist", "slack"]
    address: str = Field(max_length=300)
    key: str = Field(min_length=8, max_length=4000)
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
        job, new = self.jobs.add(kind, request, self.caller.label, key, self.caller.person, self.caller.key, after)
        if new:
            self.store.note(self.caller.label, f"job_{kind}", f"job {job['id']}")
        return job


def not_there() -> DexraflowError:
    return DexraflowError("DX602", "There is no such thing in this project", fix="Check the number.", reason="not_found")


def status_of(e: Any) -> int:
    by_reason = {"not_found": 404, "key_reused": 422, "role_missing": 403, "too_many_jobs": 429, "too_many_requests": 429, "account_taken": 409, "belongs_to_policy": 409, "service_not_offered": 409, "not_on_the_list": 409, "policy_off": 409, "too_large": 413,
                 "not_a_statement": 422, "key_missing": 400, "not_readable": 400, "not_connected": 409}
    if isinstance(e, NotSignedIn):
        return 401
    if isinstance(e, policies.PolicyError):
        return 422
    return by_reason.get(e.reason) or (409 if e.code in ("DX303", "DX503") or e.reason in REASONS else 503 if e.code in ("DX502", "DX401") else 422 if e.code == "DX602" else 500)


def problem(e: Any, request: Request) -> JSONResponse:
    from ..errors import CATALOG
    status = status_of(e)
    out: dict[str, Any] = {"type": ABOUT + e.code, "title": CATALOG[e.code][1] if e.code in CATALOG else "Error", "status": status, "code": e.code, "reason": getattr(e, "reason", ""), "detail": mask(e)[:600],
                           "fix": mask(getattr(e, "fix", "") or "")[:600], "retryable": status in (429, 503), "request_id": request.state.id}
    if isinstance(e, policies.PolicyError):
        out["problems"] = [{"line": p.line, "field": p.field, "message": mask(p.message)[:300]} for p in getattr(e, "problems", [])[:50]]
    return JSONResponse(out, status, media_type="application/problem+json", headers={"Retry-After": "2"} if status in (429, 503) else {"WWW-Authenticate": "Bearer"} if status == 401 else None)


def target_of(word: str) -> str:
    if not re.fullmatch(r"R[PB]-[1-9]\d{0,17}", word):
        raise not_there()
    return word


def create(settings: Settings) -> FastAPI:
    app = FastAPI(title="Dexraflow", version="1", description="Finds what a workflow left undone, proposes the exact correction, and carries it out after a person approved it.",
                  docs_url=None, redoc_url=None, openapi_url="/v1/openapi.json")
    auth = Auth(settings.dsn, settings.schema, settings.logins)

    @app.middleware("http")
    async def around(request: Request, call: Any) -> Any:
        request.state.id = f"req_{uuid.uuid4().hex[:16]}"
        try:                                    # counted while it is read: the length that is announced can be a lie
            size, parts = 0, []
            async for part in request.stream():
                size += len(part)
                if size > BODY:
                    return problem(DexraflowError("DX602", f"The request is larger than {BODY // 1024} KB", reason="too_large"), request)
                parts.append(part)
            request._body = b"".join(parts)
            answer = await call(request)
        except DexraflowError as e:
            answer = problem(e, request)
        except psycopg2.Error as e:
            answer = problem(DexraflowError("DX502", f"The server's database is not available ({type(e).__name__})", fix="Try again."), request)
        except Exception as e:                  # noqa: BLE001  its text can hold a value or a key, so only its kind and place are kept
            at = traceback.extract_tb(e.__traceback__)[-1]
            log.error("%s: %s at %s:%s", request.state.id, type(e).__name__, at.filename.rsplit("/", 1)[-1], at.lineno)
            answer = problem(DexraflowError("DX901", "Dexraflow hit a problem of its own", fix="Try again. If it stays, write to Dexraflow with the request_id."), request)
        answer.headers["X-Request-Id"] = request.state.id
        answer.headers["Cache-Control"] = "no-store"
        return answer

    @app.exception_handler(DexraflowError)
    @app.exception_handler(policies.PolicyError)
    async def known(request: Request, e: Any) -> JSONResponse:
        return problem(e, request)

    @app.exception_handler(RequestValidationError)
    async def unreadable(request: Request, e: RequestValidationError) -> JSONResponse:      # without the value that was sent
        where = "; ".join(f"{'.'.join(str(x) for x in p['loc'][1:]) or 'the request'}: {p['msg']}" for p in e.errors()[:5])
        return problem(DexraflowError("DX602", f"The request cannot be read: {text(where, 400)}", reason="not_readable"), request)

    @app.exception_handler(HTTPException)
    async def other(request: Request, e: HTTPException) -> JSONResponse:
        return problem(not_there(), request)

    # ------------------------------------------------------------ who asks, and what they can reach
    @contextmanager
    def desk_for(caller: Caller) -> Iterator[Desk]:
        connect = lambda: Connection(settings.dsn, caller.tenant, settings.schema)      # noqa: E731
        opened: list[Any] = []
        try:
            store = Store(connect)
            opened.append(store)
            jobs = Jobs(connect)
            opened.append(jobs)
            ledger = PostgresLedger(connect, settings.clock)
            opened.append(ledger)
            nothing: Any = None
            yield Desk(caller, settings, store, jobs, RecoveryEngine(nothing, nothing, ledger, clock=settings.clock, policy_store=store.versions()))
        finally:
            for x in opened:
                x.close()

    def allowed(role: str) -> Callable[..., Iterator[Desk]]:
        def who(authorization: Annotated[str | None, Header(include_in_schema=False)] = None) -> Iterator[Desk]:
            caller = auth.caller(authorization)
            if settings.too_many(caller.tenant):
                raise DexraflowError("DX401", "Too many requests to Dexraflow", fix="Wait a moment.", reason="too_many_requests")
            caller.need(role)
            with desk_for(caller) as desk:
                yield desk
        return who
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

    def there(desk: Desk, target: str) -> dict:
        try:
            return desk.engine.ledger.plan(int(target[3:])) if target.startswith("RP-") else desk.engine.ledger.batch(int(target[3:]))
        except DexraflowError as e:
            raise not_there() if e.code == "DX602" else e from e

    def job_view(desk: Desk, job: dict) -> dict:
        out = {"id": job["id"], "kind": job["kind"], "status": job["status"], "request": job["request"], "started_by": job["by_whom"], "created_at": job["created_at"].isoformat(),
               "finished_at": job["finished_at"].isoformat() if job["finished_at"] else None, "stop_asked_by": job["stop_asked"], "result": job["result"]}
        if job["kind"] == APPLY:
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
        desk.store.usable_policy(what.policy)
        return job_view(desk, desk.job(INSPECT, what.model_dump(), needed(key)))

    @app.post("/v1/recovery/plans", status_code=202, tags=["recovery"])
    def plan(desk: Operator, what: Look, key: Key = None) -> dict:
        """Look, and store a plan for each lead that can be recovered."""
        desk.store.usable_policy(what.policy)
        return job_view(desk, desk.job(PLAN, what.model_dump(), needed(key)))

    @app.get("/v1/recovery/plans", tags=["recovery"])
    def plans(desk: Viewer, status: str | None = None) -> dict:
        """The newest 200 plans, or those with this status, such as `awaiting_approval`."""
        rows = [p for p in desk.engine.ledger.plans() if status in (None, p["status"])][:200]
        in_batch = {n: f"RB-{b['id']}" for b in desk.engine.ledger.batches() for n in b["plans"]}
        return {"plans": [{"id": f"RP-{p['id']}", "status": p["status"], "created_at": p["created_at"], "execution": p["body"]["workflow"]["execution_id"], "batch": in_batch.get(p["id"])} for p in rows]}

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
        said = approval.read(what.statement)
        until = parse_ts(said["until"])
        if said["customer"] != str(who.tenant) or said["target"] != target or said["approver"] != f"p{who.person}":
            raise DexraflowError("DX303", "This was signed for something else, or by somebody else", fix="Approve with your own login and key.", reason="other_statement")
        if now >= until or parse_ts(said["from"]) > now + AHEAD:
            raise DexraflowError("DX303", "The signed approval is over, or begins later", fix="Check the clock of your computer, and approve again.", reason="approval_expired")
        keys = desk.store._rows("select signing_key from people where id=?", (who.person,))
        if not keys or not approval.signed_by(what.statement, what.signature, said["approver"], [k for k in keys[0] if k]):
            raise DexraflowError("DX303", "The signature is not one of the key that is registered for you", fix="Ask an admin which key is registered.", reason="wrong_signature")
        ledger = desk.engine.ledger
        waiting = [found] if target.startswith("RP-") else [p for n in found["plans"] if (p := ledger.plan(n))["status"] == L.WAITING]
        if desk.store._rows("select 1 from tenants where four_eyes") and any(person_in(ledger.people(p["id"]).get("planned", "")) == who.person for p in waiting):
            raise DexraflowError("DX303", "Whoever asked for a plan cannot approve it in this project", fix="Ask another approver.", reason="own_plan")
        proof: dict[str, Any] = {"statement": what.statement, "signature": what.signature}
        if target.startswith("RB-"):
            proof["plans"] = [[p["id"], p["digest"]] for p in waiting]
        # The same person sending the same code again gets the same answer.
        if not waiting or target.startswith("RP-") and found["status"] == L.APPROVED:
            before = [p for p in ([found] if target.startswith("RP-") else [ledger.plan(n) for n in found["plans"]]) if p["approval"]]
            if before and not any(p["status"] in (L.REJECTED, L.CANCELLED, L.EXPIRED, L.INVALIDATED) for p in before) and all((p["approval"].get("proof") or {}).get("statement") == what.statement for p in before):
                return show(desk, target)
        out = desk.service.approve(target, who.label, said["code"], proof, until)
        desk.store.note(who.label, "approved", target)
        return {**show(desk, target), **({"refused": out["refused"]} if out.get("refused") else {})}

    @app.post("/v1/recovery/plans/{target}/reject", tags=["recovery"])
    @app.post("/v1/recovery/batches/{target}/reject", tags=["recovery"], name="reject_batch")
    def reject(desk: Approver, target: str, what: Close | None = None, key: Key = None) -> Any:
        """Reject a proposal, or cancel an approval. One that was interrupted is closed by a job: the worker makes sure that nobody works on it."""
        found, who, why = there(desk, target_of(target)), desk.caller, text(what.why if what else "")
        ledger = desk.engine.ledger
        mine = [found] if target.startswith("RP-") else [ledger.plan(n) for n in found["plans"]]
        for p in mine:                          # first where nobody can take it back, then in the database
            if p["status"] in (L.APPROVED, L.APPLYING):
                settings.journal.add(CANCELLED, who.tenant, plan=digest(p["body"]), by=who.label)
        started = [p for p in mine if p["status"] == L.APPLYING]
        for p in mine:
            if p["status"] in (L.WAITING, L.APPROVED):
                try:
                    desk.engine.reject(p["id"], who.label, why, cancel=p["status"] == L.APPROVED, started=False)
                except DexraflowError as e:     # it was applied, or decided, in this moment
                    if e.code != "DX602" or target.startswith("RP-"):
                        raise
        if not started and not any(p["status"] in (L.WAITING, L.APPROVED) for p in mine):
            raise DexraflowError("DX303", f"{target} is over, so it cannot be rejected", reason="closed")
        desk.store.note(who.label, "rejected", target)
        if started:
            return JSONResponse(job_view(desk, desk.job(CLOSE, {"target": target, "why": why}, key)), 202)
        return show(desk, target)

    # ------------------------------------------------------------ applying
    @app.post("/v1/recovery/plans/{target}/apply", status_code=202, tags=["recovery"])
    @app.post("/v1/recovery/batches/{target}/apply", status_code=202, tags=["recovery"], name="apply_batch")
    def apply(desk: Operator, target: str, key: Key = None) -> dict:
        """Carry out what was approved, or look after an interrupted one. A finished job does not mean that every lead is recovered: see `leads`."""
        found = there(desk, target_of(target))
        mine = [found] if target.startswith("RP-") else [desk.engine.ledger.plan(n) for n in found["plans"]]
        needed(key)
        old = desk.jobs._c.execute("select 1 from jobs where idempotency_key=?", (key,)).fetchone()
        if not old and not any(p["status"] in (L.APPROVED, L.APPLYING) for p in mine):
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
            desk.store.note(desk.caller.label, "job_cancelled", f"job {number}")
        return job_view(desk, found)

    @app.post("/v1/executions/events", status_code=202, tags=["jobs"])
    def event(desk: Events, what: Event) -> dict:
        """An execution ended. It is a hint, never evidence, and it decides nothing: the next look at this workflow comes earlier.
        All that arrive within a minute lead to one look."""
        ours = [p for p in desk.store.policies() if p["enabled"] and policies.parse((desk.store.policy(p["name"]) or {})["body"], "").workflow_id == what.workflow]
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
        """A new version. It closes the open plans of the version before, and switches the look for failed executions on."""
        if len(what.text.encode()) > POLICY:
            raise DexraflowError("DX602", f"A policy has at most {POLICY // 1024} KB", reason="too_large")
        before = desk.store.policy(policies.parse(what.text, "").name)
        found = desk.store.add_policy(what.text, desk.caller.label)
        if before and before["digest"] != found["digest"]:
            close_open(desk, found["name"], "its policy was changed")
        desk.jobs.add(DETECT, {"policy": found["name"], "version": found["version"]}, "Dexraflow", f"look {found['version']}")
        desk.store.note(desk.caller.label, "policy_stored", f"{found['name']} version {found['version']}")
        return {k: found[k] for k in ("name", "version", "digest", "enabled")}

    @app.post("/v1/policies/{name}/disable", tags=["setup"])
    def policy_off(desk: Admin, name: str) -> dict:
        found = desk.store.disable_policy(name, desk.caller.label)
        close_open(desk, name, "its policy was switched off")
        desk.store.note(desk.caller.label, "policy_off", name)
        return {k: found[k] for k in ("name", "version", "digest", "enabled")}

    def close_open(desk: Desk, name: str, why: str) -> None:
        for p in desk.engine.ledger.plans():
            if p["body"]["policy"]["name"] == name and p["status"] in (L.WAITING, L.APPROVED):
                if p["status"] == L.APPROVED:
                    settings.journal.add(CANCELLED, desk.caller.tenant, plan=digest(p["body"]), by=desk.caller.label)
                desk.engine.reject(p["id"], desk.caller.label, why, cancel=True, started=False)

    @app.get("/v1/connections", tags=["setup"])
    def connection_list(desk: Viewer) -> dict:
        """Which services are connected. A key is never shown again."""
        return {"connections": [{**c, "at": c["at"].isoformat()} for c in desk.store.connections()]}

    @app.post("/v1/connections", status_code=201, tags=["setup"])
    def connection_new(desk: Admin, what: NewConnection) -> dict:
        from ..recovery.n8n import N8nEvidence
        if what.service not in (LOCAL if settings.local else HOSTED):
            raise DexraflowError("DX602", f"{what.service} cannot be connected to this server", "Only a server on your own computer can use it for now.", reason="service_not_offered")
        address = what.address.strip().rstrip("/")
        account = address
        if what.service == "n8n":
            N8nEvidence(address, what.key)      # only its check of the address. Nothing is called
            parts = urlsplit(address)
            if not settings.local and (parts.scheme != "https" or parts.port not in (None, 443)):
                raise DexraflowError("DX102", "n8n has to be at an https:// address, at the usual port", reason="not_readable")
            host = (parts.hostname or "").rstrip(".")
            if not re.fullmatch(r"[a-z0-9.-]{1,253}|[0-9a-f:]{2,45}", host) or re.search(r"[^!-~]|[%\\#]|/\.", address):
                raise DexraflowError("DX102", "The address of n8n has characters that do not belong there", "A name with other letters has to be written in its xn-- form.", reason="not_readable")
            account = host if parts.port in (None, 443) else f"{host}:{parts.port}"
        elif not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", address):
            raise DexraflowError("DX602", "The address is the number of the account: the portal, team or workspace", reason="not_readable")
        secrets = {"key": what.key.strip(), **({"write_key": what.write_key.strip()} if what.write_key else {})}
        if not permitted(settings.only, what.service, address):
            raise DexraflowError("DX602", f"This server takes test accounts only, and {account} is not on its list", reason="not_on_the_list")
        desk.store.connect_service(what.service, address, account, settings.sealer.seal(desk.caller.tenant, what.service, address, secrets), desk.caller.label)
        desk.store.note(desk.caller.label, "connected", what.service)
        return {"service": what.service, "address": address}

    @app.delete("/v1/connections/{service}", tags=["setup"])
    def connection_off(desk: Admin, service: str) -> dict:
        if not desk.store.disconnect(service):
            raise not_there()
        desk.store.note(desk.caller.label, "disconnected", service)
        return {"service": service, "connected": False}

    @app.get("/v1/me", tags=["setup"])
    def me(desk: Viewer) -> dict:
        """Who this login or key is. An approver's computer needs both numbers for what it signs."""
        c = desk.caller
        return {"customer": c.tenant, "person": f"p{c.person}", "name": c.name, "roles": sorted(c.roles), "program": not c.is_person}

    @app.get("/v1/connectors/capabilities", tags=["setup"])
    def connectors(desk: Viewer) -> dict:
        return {"connectors": [c for c in RECOVERY if settings.local or c["hosted"]]}
    return app

