"""The worker: takes one job after the other, for whichever customer waited longest, and is the only part that talks to services.

It holds no rules of its own about what is safe to write: those are in `dexraflow/recovery/`. What it adds is what a server needs:
the lease of the job, its own check of the approval, the note outside of the database before a request goes out, and an end between
two leads, or before the first change of one, when somebody asked for it or whoever started the job was turned off.
"""
from __future__ import annotations

import logging
import threading
import time
import traceback
import uuid
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

import psycopg2

from .. import http
from ..errors import CATALOG, DexraflowError, mask, own_secrets
from ..recovery import ledger as L
from ..recovery.destinations import DestinationError
from ..recovery.engine import ACCOUNT_SILENT, NotSent, RecoveryEngine, not_said
from ..recovery.model import SETTLED
from ..recovery.reconcile import MISSING
from ..recovery.service import APPLY as WRITE
from ..recovery.service import LOOK, STORED, RecoveryService, as_json, batch_id, name, plan_id, within
from ..util import utcnow
from . import qualification
from .approvals import Approvals
from .auth import ADMIN, APPROVER, OPERATOR
from .capabilities import HOSTED, LOCAL, account_of, for_others, permitted
from .db import Connection, clock_ahead
from .health import Ending
from .jobs import APPLY, CHECK, CLOSE, DETECT, FAILED, FINISHED, INSPECT, PLAN, REVOKE, STOPPED, Jobs, Lease, me, next_jobs
from .ledger import LEASE_LOST, LeaseLost, PostgresLedger
from .store import Store, Stored
from .tokens import READ, App, Tokens, alone, missing
from .tokens import WRITE as MAY_WRITE
from .views import planned_view

log = logging.getLogger("dexraflow.server")
LOOK_EVERY = 15 * 60                     # seconds between two looks for failed executions
LOOKBACK_HOURS = 24
MOST_DEATHS = {APPLY: 25, CLOSE: 25}     # one after the other. A job whose workers die again and again ends as failed
MOST_DEATHS_LOOKING = 5                  # for what only reads: what kills the worker is then probably in what it reads
AT_MOST = 5 * 60                         # seconds for a look, so that one slow n8n does not hold the worker for the others
SLOWER = 4                               # after a look that took too long the next one waits so many times longer
MOST_SLOW = 30 * 60                     # seconds after the last step of a job that writes, for which questions and waits count as a sign of life. A service that gives one more page for ever is no work
ASK_EVERY = 10                           # seconds, while it looks: does anybody still want it?
ENDING, PAUSE, CHANGED = "the worker is being restarted", "work for this customer is paused", "where Dexraflow may write was changed"
SILENT = "the database did not say whether somebody stopped it"
GONE = str(LeaseLost())
HELD = "nothing is done on this server until its operator looked at it"
LATER = (ENDING, PAUSE, CHANGED, SILENT, GONE, HELD)         # the job is given back, and goes on with what counts then
LOCKED = f"{qualification.NOT_YET[0].lower()}{qualification.NOT_YET[1:]}"          # what is approved stays so until its approval ends. The job is over: nobody knows when this changes
MOST_AHEAD = 30                          # seconds between the clocks of this computer and the database
MOST_SILENT = 30                         # so often in a row a job is given back because the database did not answer, or HubSpot not whose a token is. Then it ends, except the look for failures
STAND_BACK = 60                          # seconds for which a customer whose job could not be done lets the others go first
MOST_BAD = 3                             # leads in a row that failed, were interrupted, or whose end the database did not take, over all runs of a job. Then no further one is begun
MOST_LOOKS = 5                           # at what an interrupted write did, before a person has to
MOST_REVOKES = 5                         # tries to withdraw a login at HubSpot, a minute after the first and then longer
BY_HAND = "Dexraflow forgot the login. To end it at HubSpot too, remove Dexraflow there under Settings, Integrations, Connected apps."
NEEDS = {INSPECT: OPERATOR, PLAN: OPERATOR, APPLY: OPERATOR, CLOSE: APPROVER, CHECK: ADMIN}      # whoever asked for the job has to have this role until its end
Services = Callable[[int, dict[str, dict[str, Any]], bool, Store], dict[str, Any]]


@dataclass
class Setup:
    """The worker's own settings. None of it is in the database."""
    dsn: str
    approvers: Any                      # a file, or one in S3 (`journal_s3.open_file`)
    journal: Any                        # a `Journal`, or one in S3
    opener: Any                         # `vault.Opener`, or `kms.KmsOpener`
    schema: str = "public"
    services: Services | None = None    # for tests: the same as `real_services`
    local: bool = False                 # one customer on their own computer: n8n may be at a private address
    only: frozenset[str] | None = None  # a test server talks to these accounts and to no others, whatever the database says
    hubspot: App | None = None          # Dexraflow's app at HubSpot, for connections that were made with a login there
    look_every: float = LOOK_EVERY
    clock: Callable[[], datetime] = utcnow
    engine: dict[str, Any] = field(default_factory=dict)       # more settings of the engine
    server: tuple[str, str] = ("", "")  # its number and environment. Only approvals that were signed for it count
    record: Any = None                  # that the security requirements were shown on this server: a file, or one in S3. Without it a server for customers writes nothing (`qualification.py`)
    guard: Any = None                   # `restore.Guard`: is the database the right one, and not one that was put back?
    ending: Ending = field(default_factory=Ending)       # this worker is to stop: after the lead it is at
    beat: Callable[[], None] = lambda: None        # called between two steps of the work, so that somebody can see when it hangs (`health.py`)


class Interrupted(DexraflowError):
    """In the middle of a look: somebody asked for an end."""

    def __init__(self, why: str):
        super().__init__("DX401", why, reason="interrupted")
        self.why = why


def real_services(tenant: int, keys: dict[str, dict[str, Any]], writes: bool, store: Store) -> dict[str, Any]:
    """The connectors with this customer's keys. Nothing is read from the environment, so no customer gets the keys of another or of this computer."""
    from ..crm.hubspot import HubSpotCRM
    from ..recovery.hubspot import HubSpotDestination
    from ..recovery.lemlist import LemlistCampaigns
    from ..recovery.n8n import N8nEvidence
    from ..recovery.slack import SlackChannels

    def allowed(service: str) -> set[str]:
        return store.allowed(service) if writes else set()
    n8n, hub, lem, sla = (keys.get(x) for x in ("n8n", "hubspot", "lemlist", "slack"))
    token = (hub.get("tokens") or (hub.get("write_key") if writes else "") or hub["key"]) if hub else ""
    return {"source": N8nEvidence(n8n["address"], n8n["key"], session=http.Session()) if n8n else None,
            "destination": HubSpotDestination(HubSpotCRM(token, hub["address"], allowed_writes=allowed("hubspot"), session=http.Session()), read_only=not writes) if hub else None,
            "outreach": LemlistCampaigns(lem["key"], allowed("lemlist"), read_only=not writes, session=http.Session(), team=lem["address"]) if lem else None,
            "channel": SlackChannels(sla["key"], allowed("slack"), read_only=not writes, session=http.Session(), team=sla["address"]) if sla else None}


OPENS = {"n8n": ("source", "check"), "hubspot": ("destination", "check_account"), "lemlist": ("outreach", "check_account"), "slack": ("channel", "check_account")}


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
        self.approvals = Approvals(setup.approvers, setup.journal, tenant, f"{job['id']}:{lease.number}:{uuid.uuid4().hex}", setup.clock, setup.server)
        self.ledger.before_sending = self.before_sending      # type: ignore[method-assign]
        self.service = RecoveryService(self.engine)
        self.reach: tuple | None = None         # where it may write, as it was when the connections were made
        self.over: DexraflowError | None = None
        self.tokens: Tokens | None = None       # the login at HubSpot, when the connection has one
        self.progress = False                   # did this run bring a lead to its end?
        self._until, self._asked, self._asking = time.monotonic() + AT_MOST, time.monotonic(), threading.Lock()
        self._step = time.monotonic()

    def connect(self) -> Connection:
        return Connection(self.setup.dsn, self.tenant, self.setup.schema)

    def close(self) -> None:
        self.ledger.close()
        if self.tokens:
            self.tokens.close()

    def locked(self) -> str:
        """Why this server writes nothing, in words for the customer, or "". Read each time, and neither the API nor the database is asked: the worker's own settings
        say which server it is, and where the record of its security requirements lies."""
        found = qualification.look(self.setup.record, self.setup.server, self.setup.clock)
        if found.why:
            log.warning("job %s of customer %s writes nothing: %s", self.job["id"], self.tenant, found.why)
        return qualification.UNREADABLE if found.unread else LOCKED if found.why else ""

    def may_write(self) -> None:
        if why := self.locked():
            raise NotSent(why[0].upper() + why[1:], again=True, reason=qualification.OFF) if why == qualification.UNREADABLE else qualification.refused()

    def step(self) -> None:
        """The job came to its next lead, or to the next change of one."""
        self._step = time.monotonic()
        self.setup.beat()

    def goes_on(self) -> None:
        """A question or a wait: a sign of life too, but not for ever."""
        if time.monotonic() - self._step < MOST_SLOW:
            self.setup.beat()

    def before_sending(self, plan: int) -> None:
        self.step()
        if why := self.locked():                # before the approval is noted as used: it stays good
            raise NotSent(why, again=why == qualification.UNREADABLE)
        # A lead can wait for minutes until its first change. Once something of it was written, it is done to its end.
        if not self.ledger.sent(self.ledger.plan(plan)) and (why := self.stop(begun=True)):
            raise NotSent(why, again=why == SILENT or not self.approvals.spent(plan))       # what is put back gets its end from `stop`, like any other
        self.approvals.used(plan)

    def still(self, plan: int) -> str:
        self.may_write()                        # and in the last moment, together with the approval
        return self.approvals.still(plan)

    def opened(self, service: str, c: Stored, writes: bool = False) -> dict[str, Any]:
        """The secrets of a connection, after everything that can be known about it without asking anybody. The API looked at the address too, but the worker
        does not rely on that: it is the one that would send a customer's leads there."""
        if writes:
            self.may_write()
        if not permitted(self.setup.only, service, c.address):
            raise DexraflowError("DX102", f"This server may not use the {service} account {c.address}", "It is a test server, and the account is not on its list.", reason="not_on_the_list")
        secrets: dict[str, Any] = self.setup.opener.open(self.tenant, service, c.address, c.sealed)
        if account_of(service, c.address) != c.account or not self.setup.local and not for_others(service, c.address):
            raise DexraflowError("DX102", f"This server does not talk to that {service} address", "n8n has to be at an https:// address on the internet, at the usual port, with a name and not an IPv6 number." if service == "n8n" else "",
                                 "Connect the service again, with the right address.", reason="address_refused")
        if not c.confirmed and self.store.taken(service, c.account):         # nothing is sent to somebody else's server, not even the wrong key
            raise DexraflowError("DX602", f"This {service} account cannot be used here", "An account belongs to one customer of this server.", "Write to Dexraflow if it is yours.", reason="account_taken")
        if c.kind != "oauth":
            return {**secrets, "address": c.address}
        if lacks := [x for x in (READ, *([MAY_WRITE] if writes else [])) if x in missing(c.scopes)]:
            raise DexraflowError("DX301", f"HubSpot was connected without {' and '.join(lacks)}, which this needs", "Whoever connected it did not allow it.", "Connect HubSpot again, and allow everything that is asked for.", reason="scope_missing")
        if self.tokens is None or self.tokens.at != c.at:
            if self.tokens:
                self.tokens.close()
            self.tokens = Tokens(self.connect, self.setup.opener, self.setup.hubspot, c.at)
        self.tokens.now()                       # before anything is begun: a login that is over ends the job, and not one lead after the other
        return {"tokens": self.tokens, "address": c.address}

    def check(self, service: str) -> tuple[str, dict, float | None]:
        """Open one connection, whatever else is connected. Afterwards the account is this customer's. Nothing is written there."""
        c = self.store.sealed().get(service)
        if c is None or service not in (LOCAL if self.setup.local else HOSTED):
            raise DexraflowError("DX102", f"{service} is not connected", fix="An admin of the project connects it.", reason="not_connected")
        part, check = OPENS[service]
        getattr((self.setup.services or real_services)(self.tenant, {service: self.opened(service, c)}, False, self.store)[part], check)()
        if not self.store.confirm(service, c.at):
            raise Interrupted(CHANGED)
        return FINISHED, {"service": service, "address": c.address, "works": True, "missing": missing(c.scopes) if c.kind == "oauth" else []}, None

    def revoke(self, service: str) -> tuple[str, dict, float | None]:
        """A customer removed HubSpot: end the login there too. Whatever goes wrong here, `failed` tries it again, and in the end the login is gone here in any case."""
        with closing(self.connect()) as own, alone(own, service):         # a login that is renewed at this moment would live on
            c = self.store.sealed(removed=True).get(service)
            if c is None:
                return _not_here(self.store, service)
            if self.store.taken(service, c.account):           # it was never this customer's, and HubSpot could end the other one's with it
                raise DexraflowError("DX602", "This account belongs to another customer of this server", reason="account_taken")
            if self.setup.hubspot is None:
                raise DexraflowError("DX102", "This worker does not know Dexraflow's app at HubSpot")
            self.setup.hubspot.revoke(self.setup.opener.open(self.tenant, service, c.address, c.sealed)["refresh"])
            self.store.forget(service, c.at)
        return FINISHED, {"service": service, "withdrawn": True}, None

    def engine(self, use: str) -> RecoveryEngine:
        sleep = self.setup.engine.get("sleep", time.sleep)

        def wait(seconds: float) -> None:       # between two tries of a question that got no answer, for example
            self.goes_on()
            sleep(seconds)
        common: dict[str, Any] = {"clock": self.setup.clock, "policy_store": self.store.versions(), "genuine": self.approvals.genuine, "spent": self.approvals.spent, "still": self.still, "start": self.store.start, **self.setup.engine, "sleep": wait}
        if use == STORED:
            nothing: Any = None
            return RecoveryEngine(nothing, nothing, self.ledger, **common)
        if use == WRITE:
            self.may_write()
            self.reach = self.store.reach()
        rows = {service: c for service, c in self.store.sealed().items() if service in (LOCAL if self.setup.local else HOSTED)}
        for service, name in (("n8n", "n8n"), ("hubspot", "HubSpot")):
            if service not in rows:
                raise DexraflowError("DX102", f"{name} is not connected", fix="An admin of the project connects it.", reason="not_connected")
        keys = {service: self.opened(service, c, use == WRITE) for service, c in rows.items()}
        found = (self.setup.services or real_services)(self.tenant, keys, use == WRITE, self.store)
        for service, c in rows.items():
            if not c.confirmed:                 # before anything else is done with it
                part, check = OPENS[service]
                try:
                    getattr(found[part], check)()
                except DestinationError as e:
                    if service != "hubspot":
                        raise
                    raise not_said(e) from e
                if not self.store.confirm(service, c.at):
                    raise Interrupted(CHANGED)
        if use == WRITE and self.reach != self.store.reach():       # so that nothing is read with what was opened for another account
            raise Interrupted(CHANGED)
        return RecoveryEngine(found["source"], found["destination"], self.ledger, channel=found.get("channel"), outreach=found.get("outreach"), **common)

    def stop(self, begun: bool = False) -> str:
        """Asked before each lead, and once more before its first change (`begun`). It asks the database, so that a stop counts at once."""
        self.step()
        answered = self.lease.renew() or self.lease.renew()        # the second time over a new connection
        if why := self.lease.stop():
            return why
        if not answered:
            return SILENT
        try:
            return self.unwanted() if begun else self.why_not()
        except (psycopg2.Error, DexraflowError) as e:
            if isinstance(e, DexraflowError) and e.code != "DX502":
                raise
            return SILENT

    def why_not(self) -> str:
        """Why no further lead is begun. That the worker is restarted, or that the record of the lock cannot be read, is nobody's wish, so it ends no lead that was begun."""
        if self.setup.ending.is_set():
            return ENDING
        return self.unwanted() or (self.locked() if self.job["kind"] == APPLY else "")          # no other job writes

    def unwanted(self) -> str:
        """Did somebody want an end?"""
        if self.setup.guard and self.setup.guard():
            return HELD
        if self.store.paused():
            return PAUSE
        if self.reach is not None and self.reach != self.store.reach():
            return CHANGED
        if self.job["kind"] == DETECT and not self.current():
            return "the policy was changed or switched off"
        return "" if self.store.still_allowed(self.job["by_person"], self.job["by_key"], NEEDS.get(self.job["kind"], "")) else "whoever started it was turned off, or lost the role for it"

    def current(self) -> bool:
        """Is the policy of this look still the one that counts?"""
        r = self.job["request"]
        known = self.store.policy(r["policy"])
        return bool(known and known["enabled"] and known["version"] == r["version"])

    def may_ask(self) -> None:
        """For what only looks, before each request. A service that answers slowly must not hold a worker for ever, and what nobody
        wants any more ends here. Not for a job that writes: what was sent has to be read back, however long that takes."""
        with self._asking:                      # several questions can be asked at the same time
            now = time.monotonic()
            if self.over is None and now > self._until:
                self.over = DexraflowError("DX501", f"A service took so long to answer that Dexraflow stopped after {AT_MOST // 60} minutes", fix="Try again.", reason="too_slow")
            elif self.over is None and now - self._asked > ASK_EVERY:
                self._asked = now
                if why := self.stop():
                    self.over = LeaseLost() if self.lease.lost else Interrupted(why)
            if self.over is not None:
                raise self.over

    # ------------------------------------------------------------ what a job does: (status, result, seconds until it goes on or None)
    def go(self) -> tuple[str, dict, float | None]:
        # Each question and each round of a wait gives the sign of life: a busy service can hold one lead for longer than `health.SILENT`. Nothing gives it while an answer does not come, so who hangs is silent.
        writes = self.job["kind"] in (APPLY, CLOSE)
        before = http.limits.set(http.Limits(self.goes_on if writes else self.may_ask, self.goes_on))
        try:
            out = self._go()
            if self.over is not None:           # it was swallowed on the way, so what was found is not the whole
                raise self.over
            return out
        finally:
            http.limits.reset(before)

    def given_back(self, why: str) -> tuple[str, dict, float | None]:
        return self.later(why, self.job["result"] or {}) if why in LATER else (STOPPED, {"why": mask(why, emails=True)[:300]}, None)

    def later(self, why: str, result: dict) -> tuple[str, dict, float | None]:
        """Another worker goes on, or this one: at once, but not when the database fails again and again without any lead being done."""
        if "silent" in result:                  # what was said before the silence counts again
            result = {**{k: v for k, v in result.items() if k not in ("silent", "problem", "code", "before")}, **result.get("before", {})}
        if why in (ENDING, PAUSE, CHANGED, HELD):
            return FINISHED, result, 0
        why = mask(why, emails=True)[:300]
        n = 1 if self.progress else int((self.job["result"] or {}).get("silent", 0)) + 1
        log.warning("job %s of customer %s is given back, %s in a row: %s", self.job["id"], self.tenant, n, why)
        if n > MOST_SILENT and self.job["kind"] != DETECT:
            return FAILED, {"why": why, "code": "DX502", "fix": "Look into the log of the worker, then ask again."}, None
        return FINISHED, {**result, "silent": n, "problem": why, "code": "DX502", "before": {k: result[k] for k in ("problem", "code") if k in result}}, STAND_BACK if n > 1 else 0

    def plans(self) -> list[int]:
        target = self.job["request"]["target"]
        return self.ledger.batch(rb)["plans"] if (rb := batch_id(target)) is not None else [plan_id(target)]

    def passes(self, said: dict) -> bool:
        """Is what ended this run only a silence, so that the job goes on later? That of the database is. That of HubSpot, when it was asked whose the token is, while a
        plan of the job has an approval that still lasts: the question comes before the first change, so nothing of that plan was written. Waiting does not make the approval last longer."""
        if said.get("code") == "DX502":
            return True
        return said.get("reason") == ACCOUNT_SILENT and any(p["status"] == L.APPROVED and (ends := RecoveryEngine._ends(p)) and self.setup.clock() < ends for p in map(self.ledger.plan, self.plans()))

    def told(self, row: dict) -> None:
        self.progress = self.progress or row["status"] not in (L.APPROVED, L.APPLYING)       # each lead ends once, so this cannot go on for ever

    def _go(self) -> tuple[str, dict, float | None]:
        r, by = self.job["request"], self.job["by_whom"]
        kind = self.job["kind"]
        if kind == APPLY:
            return self.apply(r["target"], by)
        if kind == REVOKE:                      # also when whoever removed it was turned off since
            return self.revoke(r["service"])
        if why := self.stop():
            return self.given_back(why)
        if kind == CLOSE:
            return self.close_started(r["target"], by, r.get("why", ""))
        if kind == DETECT:
            return self.detect(r)
        if kind == CHECK:
            return self.check(r["service"])
        policy = self.store.usable_policy(r["policy"])
        if kind == INSPECT:
            return FINISHED, {"execution": r["execution"], "leads": [as_json(x) for x in self.service.inspect(policy, r["execution"])]}, None
        if kind == PLAN:
            planned = self.service.plan(policy, r["execution"], by)
            self.note_batch(planned)
            return FINISHED, planned_view(planned), None
        raise DexraflowError("DX602", f"A job of the kind {kind} is not known")

    def note_batch(self, planned: Any) -> None:
        if planned.batch:
            self.approvals.batch(planned.id, [self.ledger.plan(n) for n in planned.batch["plans"]])

    def close_started(self, target: str, by: str, why: str) -> tuple[str, dict, float | None]:
        """What was interrupted, after a person looked at the services. The API closed everything else already."""
        rb, closed, problems = batch_id(target), [], []
        for n in self.ledger.batch(rb)["plans"] if rb is not None else [plan_id(target)]:
            if self.ledger.plan(n)["status"] == L.APPLYING:
                self.step()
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
        if isinstance(e, Interrupted):
            return self.given_back(e.why)
        said = _said(e)
        if self.job["kind"] == REVOKE:
            service, tries = self.job["request"]["service"], int((self.job["result"] or {}).get("tries", 0)) + 1
            if tries < MOST_REVOKES and said["reason"] != "account_taken":
                return FINISHED, {"service": service, "withdrawn": False, "tries": tries, "why": said["why"]}, 60 * 4 ** (tries - 1)
            return _forgotten(self.store, service, said)
        if self.job["kind"] == DETECT:
            return FINISHED, {"problem": said["why"], "code": said["code"], **_noted(self.job["result"])}, self.every()
        if self.job["kind"] == APPLY and self.passes(said):       # the approved leads are still to be done, and an interrupted one is only read then
            return self.later(said["why"], self.job["result"] or {"target": self.job["request"]["target"]})
        if self.job["kind"] == APPLY and (looks := int((self.job["result"] or {}).get("looks", 0))) < MOST_LOOKS:
            if any(self.ledger.plan(n)["status"] == L.APPLYING for n in self.plans()):
                return FINISHED, {"target": self.job["request"]["target"], "stopped": said["why"], "problems": [], "looks": looks + 1}, 300
        return FAILED, said, None

    def detect(self, r: dict) -> tuple[str, dict, float | None]:
        """Look for executions that need a recovery, and propose. It never approves. Then it waits until the next look."""
        every = self.every()
        noted = _noted(self.job["result"])
        before = noted["confirmed"]             # this job is for one version of the policy, so it stays true
        try:
            policy = self.store.usable_policy(r["policy"])
            found = self.service.detect(policy, r.get("lookback_hours", LOOKBACK_HOURS), 200, confirmed=before)
            planned = [] if policy.mode != "approval_required" else self.service.propose_found(policy, found, "Dexraflow", made=self.note_batch)
        except Exception as e:                  # noqa: BLE001  silence must not look like "all is well", and the next look must come
            if getattr(e, "reason", "") == LEASE_LOST or isinstance(e, Interrupted):
                raise
            said = _said(e)
            slow, self.over = self.over is not None, None                             # it is told here
            every = every * SLOWER if every and slow else every
            return FINISHED, {"problem": said["why"], "code": said["code"], "looked_at": self.setup.clock().isoformat(), **noted}, every
        absent = [x for x in noted.get("missing_fields", []) if x["execution"] in found.confirmed] + self.missing_fields(found)          # a confirmed one is not read again
        return FINISHED, {"looked_at": found.at.isoformat(), "problem": "" if found.complete else "There were more executions than one look can take", "unfinished": found.unfinished,
                          "waiting": [p.id for p in self.service.waiting(policy)], "planned": [p.id for p in planned if p.new], "left": [{"execution": x, "why": why} for x, why in found.left],
                          "refused_before_the_list": [{"execution": x, "step": step, "items": n} for x, steps in found.refused.items() for step, n in steps.items()][:100],
                          "failed_elsewhere": self.failed_elsewhere(found),
                          "for_a_person": self.undone(found, False), "only_seen": self.undone(found, True) if policy.mode != "approval_required" else [],
                          **({"missing_fields": absent[-100:]} if absent else {}), "confirmed": sorted(found.confirmed)}, every

    @staticmethod
    def undone(found: Any, recoverable: bool) -> list[dict]:
        """What is not confirmed: the execution, the step and why. No value and no address of a lead. Either what a plan cannot correct, or
        what one could: for a policy that only looks nobody makes that plan, and without a word about it all would seem to be well."""
        rows: dict[tuple, int] = {}
        for r in found.results:
            for f in r.findings:
                if f.verification not in SETTLED and f.recoverable == recoverable:
                    at = (r.execution.id, f.step, f.kind, f.verification)
                    rows[at] = rows.get(at, 0) + 1
        return [{"execution": x, "step": step, "action": kind, "state": state, "leads": n} for (x, step, kind, state), n in list(rows.items())[:100]]

    @staticmethod
    def failed_elsewhere(found: Any) -> list[dict]:
        """The steps that failed and that the policy does not cover, with n8n's error. Keys and addresses are taken out of it."""
        rows = Counter((r.execution.id, x["step"], x["error"]) for r in found.results for x in r.failed_elsewhere)
        return [{"execution": x, "step": step, "error": error, "leads": n} for (x, step, error), n in list(rows.items())[:100]]

    @staticmethod
    def missing_fields(found: Any) -> list[dict]:
        """What the policy left out because the source did not have the field at all: it can have another name now, and then it is left out for every lead."""
        rows = Counter((r.execution.id, x["field"], x["why"]) for r in found.results for f in r.findings for x in f.left_out if x["because"] == MISSING)
        return [{"execution": x, "field": name, "why": why, "leads": n} for (x, name, why), n in rows.items()]

    def apply(self, target: str, by: str) -> tuple[str, dict, float | None]:
        rb, looks, ids = batch_id(target), int((self.job["result"] or {}).get("looks", 0)), self.plans()
        stopped, problems, silent = self.stop(), [], False
        if self.lease.lost:
            raise LeaseLost()
        if stopped in LATER:
            return self.later(stopped, self.job["result"] or {"target": target})
        if self.setup.guard and self.setup.guard.mark():        # now, not a minute ago. And a backup from before this job is known as one
            return self.later(HELD, self.job["result"] or {"target": target})
        enough = rb is not None and self.ledger.in_a_row() >= MOST_BAD
        if stopped or looks or enough:           # only what was interrupted, and that only reads: also when this server may not write (any more)
            for n in ids:
                if self.ledger.plan(n)["status"] == L.APPLYING:
                    problems += self._one(n, by, LOOK)
            if stopped == qualification.UNREADABLE:
                return self.later(stopped, self.job["result"] or {"target": target})
            stopped = stopped or (self.job["result"] or {}).get("stopped", "")
            if enough and not stopped and any(self.ledger.plan(n)["status"] == L.APPROVED for n in ids):
                stopped = f"{MOST_BAD} leads in a row failed or were interrupted, or their end could not be noted, so no further one was begun"
        elif rb is not None:
            out = self.service.apply_batch(rb, by=by, stop=self.stop, tell=self.told)
            stopped, problems = out["stopped"], [{"plan": f"RP-{x['plan']}", "why": x["why"], "reason": x["reason"]} for x in out["rows"] if x.get("reason")]
            silent = any(map(self.passes, out["rows"]))
        else:
            problems = self._one(ids[0], by)
            silent = any(map(self.passes, problems))
            stopped = problems[0]["why"] if silent else ""
        if self.lease.lost:
            raise LeaseLost()
        if stopped in (*LATER, qualification.UNREADABLE) or stopped and silent:       # another worker, or this one later, goes on with the leads that are left
            return self.later(stopped, {"target": target})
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

    def _one(self, n: int, by: str, use: str = WRITE) -> list[dict]:
        """With LOOK its connections cannot write."""
        try:
            self.service.engine(use).apply(n, name(by))
            return []
        except Exception as e:                  # noqa: BLE001  one lead must not end the others
            if getattr(e, "reason", "") == LEASE_LOST or isinstance(e, (psycopg2.Error, Interrupted)):
                raise
            said = _said(e)
            return [{"plan": f"RP-{n}", "why": said["why"], "reason": said["reason"], "code": said["code"]}]


def _noted(result: dict | None) -> dict[str, Any]:
    """What a look knows of executions that it does not read again. The next look goes on from it, also after one that failed."""
    return {"confirmed": [], **{k: v for k, v in (result or {}).items() if k in ("confirmed", "missing_fields")}}


def _said(e: Exception) -> dict[str, str]:
    """For a job's result. The text of an error that is not Dexraflow's own can hold a value, so only its kind is told."""
    code = getattr(e, "code", "")
    if code not in CATALOG:
        at = traceback.extract_tb(e.__traceback__)[-1]
        log.error("%s at %s:%s", type(e).__name__, at.filename.rsplit("/", 1)[-1], at.lineno)
        return {"why": f"Dexraflow hit a problem of its own ({type(e).__name__})", "code": "DX901", "reason": "", "fix": "Try again. If it stays, write to Dexraflow."}
    return {"why": mask(e, emails=True)[:300], "code": code, "reason": getattr(e, "reason", ""), "fix": mask(getattr(e, "fix", "") or "", emails=True)[:300]}


def _not_here(store: Store, service: str) -> tuple[str, dict, float | None]:
    """There is no login that was removed. Somebody connected the service again, or a worker forgot it and could not say any more how that ended."""
    if service in store.sealed():
        return FINISHED, {"service": service, "withdrawn": False, "why": "it was connected again in the meantime"}, None
    return FAILED, {"service": service, "withdrawn": False, "why": "the login is not stored here any more, and it is not known whether it was withdrawn", "code": "DX502", "fix": BY_HAND}, None


def _forgotten(store: Store, service: str, said: dict) -> tuple[str, dict, float | None]:
    """The end of a job that could not withdraw a login: it must not stay here for ever. It goes before the job ends. When a worker dies in between, the next one finds nothing: see `_not_here`."""
    c = store.sealed(removed=True).get(service)
    if c is None:
        return _not_here(store, service)
    store.forget(service, c.at)
    return FAILED, {**said, "service": service, "withdrawn": False, "fix": BY_HAND}, None


def do(setup: Setup, tenant: int, job: int) -> bool:
    """Take this job and do it. False when it could not be taken, or was dropped."""
    connect = lambda: Connection(setup.dsn, tenant, setup.schema)      # noqa: E731
    jobs, store, mine = Jobs(connect), Store(connect), Jobs(connect)
    run = None
    try:
        number = jobs.take(job, me())
        if number is None:
            return False
        found = jobs.get(job)
        if found["died"] > MOST_DEATHS.get(found["kind"], MOST_DEATHS_LOOKING):
            why = "its worker stopped again and again"
            if found["kind"] == DETECT:         # the next look has to come all the same, and nobody must think that all is well
                return jobs.finish(job, number, FINISHED, {"problem": why, "code": "DX901", **_noted(found["result"])}, None if found["request"].get("once") else setup.look_every)
            if found["kind"] == REVOKE:
                return jobs.finish(job, number, *_forgotten(store, found["request"]["service"], {"why": why, "code": "DX901"}))
            return jobs.finish(job, number, FAILED, {"why": why, "code": "DX901"})
        with own_secrets(), Lease(mine, job, number) as lease:
            again: float | None = None
            try:
                run = Run(setup, tenant, found, lease, store)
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
        return False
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
    done, later = 0, dict[int, float]()
    while not setup.ending.is_set() and (found := next_jobs(setup.dsn, setup.schema)):
        if setup.guard and (why := setup.guard.hourly()):
            log.error("no job is taken: %s", why)
            return done
        if setup.clock is utcnow and abs(ahead := clock_ahead(setup.dsn)) > MOST_AHEAD:     # before every job. A slow clock would use an approval that is over
            log.error("this computer's clock is %.0f seconds away from the database's: no job is taken", ahead)
            return done
        now = time.monotonic()
        for tenant, job in sorted(found, key=lambda x: now - later.get(x[0], -STAND_BACK) < STAND_BACK):       # one whose job could not be done does not stand before the others
            if setup.ending.is_set():
                return done
            if do(setup, tenant, job):
                done += 1
                break                           # and ask again: who waits longest, and who is paused, can be different by now
            later[tenant] = time.monotonic()
        else:
            return done
    return done


def serve(setup: Setup, pause: float = 2.0) -> None:
    while not setup.ending.is_set():
        setup.beat()
        try:
            if once(setup):
                continue
        except psycopg2.Error as e:
            log.warning("the database is not available: %s", type(e).__name__)
        except Exception as e:                  # noqa: BLE001  one job must not end the worker for all customers. The text can hold a value
            log.error("a job failed in a way that is not known: %s", type(e).__name__)
            time.sleep(1)
        setup.ending.wait(pause)
