"""The worker: takes one job after the other, for whichever customer waited longest, and is the only part that talks to services.

It holds no rules of its own about what is safe to write: those are in `dexraflow/recovery/`. What it adds is what a server needs:
the lease of the job, its own check of the approval, the note outside of the database before a request goes out, and an end between
two leads when somebody asked for it or whoever started the job was turned off.
"""
from __future__ import annotations

import logging
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import psycopg2

from ..errors import CATALOG, DexraflowError, mask
from ..recovery import ledger as L
from ..recovery.engine import RecoveryEngine
from ..recovery.model import COMPLETE
from ..recovery.service import APPLY as WRITE
from ..recovery.service import STORED, RecoveryService, as_json, batch_id, plan_id, within
from ..util import utcnow
from .approvals import Approvals, Journal
from .capabilities import HOSTED, LOCAL, permitted
from .db import Connection, clock_ahead
from .jobs import APPLY, CLOSE, DETECT, FAILED, FINISHED, INSPECT, PLAN, STOPPED, Jobs, Lease, me, next_jobs
from .ledger import LEASE_LOST, LeaseLost, PostgresLedger
from .store import Store
from .vault import Opener
from .views import planned_view

log = logging.getLogger("dexraflow.server")
LOOK_EVERY = 15 * 60                     # seconds between two looks for failed executions
LOOKBACK_HOURS = 24
MOST_LEASES = 25                         # a job whose workers die again and again ends as failed
ENDING = "the worker is being restarted"
MOST_AHEAD = 30                          # seconds between the clocks of this computer and the database
MOST_LOOKS = 5                           # at what an interrupted write did, before a person has to
Services = Callable[[int, dict[str, dict[str, str]], bool, Store], dict[str, Any]]


@dataclass
class Setup:
    """The worker's own settings. None of it is in the database."""
    dsn: str
    approvers: Path
    journal: Journal
    opener: Opener
    schema: str = "public"
    services: Services | None = None    # for tests: the same as `real_services`
    local: bool = False                 # one customer on their own computer: n8n may be at a private address
    only: frozenset[str] | None = None  # a test server talks to these accounts and to no others, whatever the database says
    look_every: float = LOOK_EVERY
    clock: Callable[[], datetime] = utcnow
    engine: dict[str, Any] = field(default_factory=dict)       # more settings of the engine
    ending: threading.Event = field(default_factory=threading.Event)       # this worker is to stop: after the lead it is at


def real_services(tenant: int, keys: dict[str, dict[str, str]], writes: bool, store: Store) -> dict[str, Any]:
    """The connectors with this customer's keys. Nothing is read from the environment, so no customer gets the keys of another or of this computer."""
    from ..crm.hubspot import HubSpotCRM
    from ..recovery.hubspot import HubSpotDestination
    from ..recovery.lemlist import LemlistCampaigns
    from ..recovery.n8n import N8nEvidence
    from ..recovery.slack import SlackChannels

    def allowed(service: str) -> set[str]:
        return store.allowed(service) if writes else set()
    for service, name in (("n8n", "n8n"), ("hubspot", "HubSpot")):
        if service not in keys:
            raise DexraflowError("DX102", f"{name} is not connected", fix="An admin of the project connects it.", reason="not_connected")
    hub, lem, sla = keys["hubspot"], keys.get("lemlist"), keys.get("slack")
    return {"source": N8nEvidence(keys["n8n"]["address"], keys["n8n"]["key"]),
            "destination": HubSpotDestination(HubSpotCRM((hub.get("write_key") if writes else "") or hub["key"], hub["address"], allowed_writes=allowed("hubspot")), read_only=not writes),
            "outreach": LemlistCampaigns(lem["key"], allowed("lemlist"), read_only=not writes) if lem else None,
            "channel": SlackChannels(sla["key"], allowed("slack"), read_only=not writes) if sla else None}


class NotifyingLedger(PostgresLedger):
    """Notes outside of the database that an approval is used, before the attempt is noted and the request goes out."""
    before_sending: Callable[[int], None] = staticmethod(lambda plan: None)      # type: ignore[assignment]

    def start_attempt(self, op_key: str, plan_id: int, action: str, token: str) -> int | None:
        self.before_sending(plan_id)
        return super().start_attempt(op_key, plan_id, action, token)


class Run:
    """One job, for as long as its lease lasts."""

    def __init__(self, setup: Setup, tenant: int, job: dict, lease: Lease, store: Store):
        self.setup, self.tenant, self.job, self.lease, self.store = setup, tenant, job, lease, store
        self.ledger = NotifyingLedger(self.connect, setup.clock, (job["id"], lease.number))
        self.approvals = Approvals(setup.approvers, setup.journal, tenant, f"{job['id']}:{lease.number}", setup.clock)
        self.ledger.before_sending = lambda plan: self.approvals.used(self.ledger.plan(plan))      # type: ignore[method-assign]
        self.service = RecoveryService(self.engine)

    def connect(self) -> Connection:
        return Connection(self.setup.dsn, self.tenant, self.setup.schema)

    def close(self) -> None:
        self.ledger.close()

    def engine(self, use: str) -> RecoveryEngine:
        common: dict[str, Any] = {"clock": self.setup.clock, "policy_store": self.store.versions(), "genuine": self.approvals.genuine, **self.setup.engine}
        if use == STORED:
            nothing: Any = None
            return RecoveryEngine(nothing, nothing, self.ledger, **common)
        keys = {}
        for service, (address, sealed) in self.store.sealed().items():
            if service not in (LOCAL if self.setup.local else HOSTED):
                continue
            if not permitted(self.setup.only, service, address):
                raise DexraflowError("DX102", f"This server may not use the {service} account {address}", "It is a test server, and the account is not on its list.", reason="not_on_the_list")
            keys[service] = {**self.setup.opener.open(self.tenant, service, address, sealed), "address": address}
        found = (self.setup.services or real_services)(self.tenant, keys, use == WRITE, self.store)
        return RecoveryEngine(found["source"], found["destination"], self.ledger, channel=found.get("channel"), outreach=found.get("outreach"), **common)

    def stop(self) -> str:
        """Asked before each lead. It asks the database, so that a stop counts at once."""
        self.lease.renew()
        if why := self.lease.stop():
            return why
        if self.setup.ending.is_set():
            return ENDING
        return "" if self.store.still_allowed(self.job["by_person"], self.job["by_key"]) else "whoever started it was turned off"

    # ------------------------------------------------------------ what a job does: (status, result, seconds until it goes on or None)
    def go(self) -> tuple[str, dict, float | None]:
        r, by = self.job["request"], self.job["by_whom"]
        kind = self.job["kind"]
        if kind == APPLY:
            return self.apply(r["target"], by)
        if why := self.stop():
            return STOPPED, {"why": why}, None
        if kind == CLOSE:
            return self.close_started(r["target"], by, r.get("why", ""))
        if kind == DETECT:
            return self.detect(r)
        policy = self.store.usable_policy(r["policy"])
        if kind == INSPECT:
            return FINISHED, {"execution": r["execution"], "leads": [as_json(x) for x in self.service.inspect(policy, r["execution"])]}, None
        if kind == PLAN:
            return FINISHED, planned_view(self.service.plan(policy, r["execution"], by)), None
        raise DexraflowError("DX602", f"A job of the kind {kind} is not known")

    def close_started(self, target: str, by: str, why: str) -> tuple[str, dict, float | None]:
        """What was interrupted, after a person looked at the services. The API closed everything else already."""
        rb, closed, problems = batch_id(target), [], []
        for n in self.ledger.batch(rb)["plans"] if rb is not None else [plan_id(target)]:
            if self.ledger.plan(n)["status"] == L.APPLYING:
                try:
                    self.service.close(f"RP-{n}", by, why, cancel=True)
                    closed.append(f"RP-{n}")
                except DexraflowError as e:
                    if e.reason == LEASE_LOST:
                        raise
                    problems.append({"plan": f"RP-{n}", **_said(e)})
        return FINISHED, {"target": target, "closed": closed, "problems": problems}, None

    def every(self) -> float | None:
        return None if self.job["request"].get("once") else self.setup.look_every

    def failed(self, e: Exception) -> tuple[str, dict, float | None]:
        """After an error that ends the job. What was on its way to a service is still looked at later, and a look for failures comes again."""
        said = _said(e)
        if self.job["kind"] == DETECT:
            return FINISHED, {"problem": said["why"], "code": said["code"], "confirmed": (self.job["result"] or {}).get("confirmed", [])}, self.every()
        if self.job["kind"] == APPLY and (looks := int((self.job["result"] or {}).get("looks", 0))) < MOST_LOOKS:
            target = self.job["request"]["target"]
            ids = self.ledger.batch(rb)["plans"] if (rb := batch_id(target)) is not None else [plan_id(target)]
            if any(self.ledger.plan(n)["status"] == L.APPLYING for n in ids):
                return FINISHED, {"target": target, "stopped": said["why"], "problems": [], "looks": looks + 1}, 300
        return FAILED, said, None

    def detect(self, r: dict) -> tuple[str, dict, float | None]:
        """Look for executions that need a recovery, and propose. It never approves. Then it waits until the next look."""
        known = self.store.policy(r["policy"])
        if not known or not known["enabled"] or known["version"] != r["version"]:
            return STOPPED, {"why": "the policy was changed or switched off"}, None
        every = self.every()
        before = (self.job["result"] or {}).get("confirmed", [])      # this job is for one version of the policy, so it stays true
        try:
            policy = self.store.usable_policy(r["policy"])
            found = self.service.detect(policy, r.get("lookback_hours", LOOKBACK_HOURS), 200, confirmed=before)
            planned = [] if policy.mode != "approval_required" else self.service.propose_found(policy, found, "Dexraflow")
        except Exception as e:                  # noqa: BLE001  silence must not look like "all is well", and the next look must come
            if getattr(e, "reason", "") == LEASE_LOST:
                raise
            said = _said(e)
            return FINISHED, {"problem": said["why"], "code": said["code"], "looked_at": self.setup.clock().isoformat(), "confirmed": before}, every
        return FINISHED, {"looked_at": found.at.isoformat(), "problem": "" if found.complete else "There were more executions than one look can take", "unfinished": found.unfinished,
                          "waiting": [p.id for p in self.service.waiting(policy)], "planned": [p.id for p in planned if p.new], "left": [{"execution": x, "why": why} for x, why in found.left],
                          "for_a_person": self.unclear(found),
                          "confirmed": sorted(found.confirmed)}, every

    @staticmethod
    def unclear(found: Any) -> list[dict]:
        """What is not confirmed, and cannot be corrected by a plan: the execution, the step and why. No value and no address of a lead."""
        rows: dict[tuple, int] = {}
        for r in found.results:
            for f in r.findings:
                if f.verification != COMPLETE and not f.recoverable:
                    at = (r.execution.id, f.step, f.kind, f.verification)
                    rows[at] = rows.get(at, 0) + 1
        return [{"execution": x, "step": step, "action": kind, "state": state, "leads": n} for (x, step, kind, state), n in list(rows.items())[:100]]

    def apply(self, target: str, by: str) -> tuple[str, dict, float | None]:
        rb, looks = batch_id(target), int((self.job["result"] or {}).get("looks", 0))
        ids = self.ledger.batch(rb)["plans"] if rb is not None else [plan_id(target)]
        stopped, problems = self.stop(), []
        if self.lease.lost:
            raise LeaseLost()
        if stopped == ENDING:
            return FINISHED, self.job["result"] or {"target": target}, 0
        if stopped or looks:                    # only what was interrupted, and that only reads
            for n in ids:
                if self.ledger.plan(n)["status"] == L.APPLYING:
                    problems += self._one(n, by)
            stopped = stopped or (self.job["result"] or {}).get("stopped", "")
        elif rb is not None:
            out = self.service.apply_batch(rb, by=by, stop=self.stop)
            stopped, problems = out["stopped"], [{"plan": f"RP-{x['plan']}", "why": x["why"], "reason": x["reason"]} for x in out["rows"] if x.get("reason")]
        else:
            problems = self._one(ids[0], by)
        if self.lease.lost:
            raise LeaseLost()
        if stopped == ENDING:                   # another worker goes on with the leads that are left
            return FINISHED, {"target": target}, 0
        result = {"target": target, "stopped": mask(stopped, emails=True)[:300], "problems": problems, "looks": looks + 1}
        plans = [self.ledger.plan(n) for n in ids]
        if any(p["status"] == L.APPLYING for p in plans) and looks < MOST_LOOKS:
            return FINISHED, result, 60 * max(self.store_settle(p) for p in plans if p["status"] == L.APPLYING)
        return STOPPED if self.lease.asked else FINISHED, result, None

    def store_settle(self, plan: dict) -> int:
        try:
            return self.store.versions().used(plan["body"]["policy"]).settle_minutes
        except DexraflowError:
            return 5

    def _one(self, n: int, by: str) -> list[dict]:
        try:
            self.service.apply(n, by)
            return []
        except Exception as e:                  # noqa: BLE001  one lead must not end the others
            if getattr(e, "reason", "") == LEASE_LOST or isinstance(e, psycopg2.Error):
                raise
            said = _said(e)
            return [{"plan": f"RP-{n}", "why": said["why"], "reason": said["reason"], "code": said["code"]}]


def _said(e: Exception) -> dict[str, str]:
    """For a job's result. The text of an error that is not Dexraflow's own can hold a value, so only its kind is told."""
    code = getattr(e, "code", "")
    if code not in CATALOG:
        at = traceback.extract_tb(e.__traceback__)[-1]
        log.error("%s at %s:%s", type(e).__name__, at.filename.rsplit("/", 1)[-1], at.lineno)
        return {"why": f"Dexraflow hit a problem of its own ({type(e).__name__})", "code": "DX901", "reason": "", "fix": "Try again. If it stays, write to Dexraflow."}
    return {"why": mask(e, emails=True)[:300], "code": code, "reason": getattr(e, "reason", ""), "fix": mask(getattr(e, "fix", "") or "", emails=True)[:300]}


def do(setup: Setup, tenant: int, job: int) -> bool:
    """Take this job and do it. False when another worker was faster."""
    connect = lambda: Connection(setup.dsn, tenant, setup.schema)      # noqa: E731
    jobs, store, mine = Jobs(connect), Store(connect), Jobs(connect)
    run = None
    try:
        number = jobs.take(job, me())
        if number is None:
            return False
        if number > MOST_LEASES and jobs.get(job)["kind"] != DETECT:
            return jobs.finish(job, number, FAILED, {"why": "its worker stopped again and again", "code": "DX901"})
        with Lease(mine, job, number) as lease:
            again: float | None = None
            try:
                run = Run(setup, tenant, jobs.get(job), lease, store)
                status, result, again = run.go()
            except Exception as e:              # noqa: BLE001
                if getattr(e, "reason", "") == LEASE_LOST or isinstance(e, psycopg2.Error) or run is None:
                    raise
                status, result, again = run.failed(e)
        jobs.finish(job, number, status, result, again)
        return True
    except (LeaseLost, psycopg2.Error, DexraflowError) as e:
        # Whoever takes the job next looks at what was sent before anything else is.
        log.warning("job %s was dropped: %s", job, type(e).__name__)
        return True
    finally:
        for x in (run, jobs, store, mine):
            if x is not None:
                x.close()


def purge(setup_dsn: str, schema: str, tenant: int, days: int, clock: Callable[[], datetime] = utcnow) -> int:
    """Take the values of leads out of what ended more than `days` ago, for one customer."""
    def connect() -> Connection:
        return Connection(setup_dsn, tenant, schema)
    ledger, jobs = PostgresLedger(connect, clock), Jobs(connect)
    try:
        return ledger.purge(within("days", days)) + jobs.purge(days)
    finally:
        jobs.close()
        ledger.close()


def once(setup: Setup) -> int:
    """Everything that can be done now. How many jobs that was."""
    done, checked = 0, setup.clock is not utcnow
    while not setup.ending.is_set() and (found := next_jobs(setup.dsn, setup.schema)):
        if not checked and abs(ahead := clock_ahead(setup.dsn)) > MOST_AHEAD:       # a slow clock would use an approval that is over
            log.error("this computer's clock is %.0f seconds away from the database's: no job is taken", ahead)
            return done
        checked = True
        done += sum(do(setup, tenant, job) for tenant, job in found[:1])
    return done


def serve(setup: Setup, pause: float = 2.0) -> None:
    while not setup.ending.is_set():
        try:
            if once(setup):
                continue
        except psycopg2.Error as e:
            log.warning("the database is not available: %s", type(e).__name__)
        except Exception as e:                  # noqa: BLE001  one job must not end the worker for all customers. The text can hold a value
            log.error("a job failed in a way that is not known: %s", type(e).__name__)
            time.sleep(1)
        setup.ending.wait(pause)
