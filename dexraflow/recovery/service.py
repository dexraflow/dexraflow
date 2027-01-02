"""What every way into the recovery engine has to go through: the command line today, an API or a worker later.

The engine decides what is safe to write. This layer holds the rules around it that must not depend on who calls:

- looking, planning and deciding never get a connection that can write
- an execution is always split into its leads first, so a batch is never taken for one lead
- nothing is approved without the code of the plan as it is now, which only somebody who was shown it has
- numbers from outside have limits, and words from outside are cleaned before they are stored
- planning by itself, without a person asking, gives way to people: to what they decided, and to the plan they are looking at

It holds no recovery logic of its own, prints nothing, and knows nothing about files, terminals or HTTP.
One object is for one run in one thread: the engine keeps notes about what it is doing.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Collection, Iterable

from ..errors import DexraflowError, mask
from . import lastrun
from . import ledger as L
from ..util import visible
from .batch import Batches, state_of
from .engine import RecoveryEngine
from .model import Execution
from .policy import Policy
from .reconcile import Reconciliation
from .sources import EvidenceUnavailable
from .together import at_once

STORED, LOOK, APPLY = "stored", "look", "apply"          # what a connection is for: only the ledger, only reading, or writing
LIMITS = {"lookback_hours": (1, 336), "limit": (1, 200), "days": (1, 3650)}
Connect = Callable[[str], RecoveryEngine]


def text(value: Any, limit: int = 160) -> str:
    """Text from outside, safe to print: no control characters or invisible ones, no secrets, one line."""
    s = re.sub("\0+", " ", "".join(c if visible(c) else "\0" for c in mask(value))).strip()
    return s if len(s) <= limit else s[:limit - 3] + "..."


def name(who: str) -> str:
    return text(who, 100)


def plan_id(word: str | None) -> int:
    m = re.fullmatch(r"(?:RP-)?(\d+)", (word or "").strip(), re.I)
    if not m:
        raise DexraflowError("DX602", "Name the plan, such as RP-1001", fix="List the plans with `dexraflow recovery status`.")
    return int(m[1])


def batch_id(word: str | None) -> int | None:
    m = re.fullmatch(r"RB-(\d+)", (word or "").strip(), re.I)
    return int(m[1]) if m else None


def within(name: str, value: int) -> int:
    lo, hi = LIMITS[name]
    if not lo <= value <= hi:
        raise DexraflowError("DX602", f"--{name.replace('_', '-')} must be {lo} to {hi}")
    return value


@dataclass
class Planned:
    """What was found for each lead of one execution, and what is proposed: a plan for one lead, a batch for several."""
    results: list[Reconciliation]
    plan: dict | None = None
    batch: dict | None = None
    new: bool = False
    held: list[DexraflowError] = field(default_factory=list)       # why a lead of a batch got no plan: an open one is in the way

    @property
    def several(self) -> bool:
        return len(self.results) > 1

    @property
    def execution(self) -> str:
        return self.results[0].execution.id

    @property
    def id(self) -> str:
        """What a person approves: RP-1001, RB-1, or "" when nothing is proposed."""
        return f"RP-{self.plan['id']}" if self.plan else f"RB-{self.batch['id']}" if self.batch else ""


@dataclass
class Detected:
    results: list[Reconciliation]
    complete: bool                          # False: there were more executions than the limit
    unfinished: int                         # still running in n8n, so not looked at
    at: datetime                            # when the look began
    lookback_hours: int = 24
    planned: list[Planned] = field(default_factory=list)
    left: list[tuple[str, str]] = field(default_factory=list)       # (execution, one of LEFT): it could be corrected, and got no plan now
    confirmed: set[str] = field(default_factory=set)                # successful executions of which every outcome is there, also from earlier looks
    last_run: lastrun.LastRun | None = None                         # did it run as often as the policy expects? None: the policy does not say
    never_listed: str = ""                  # the policy's `workflow.id`, when n8n answered that it has no execution of it at all

    @property
    def problem(self) -> str:
        """Why `results` is not all that there was to find."""
        return "" if self.complete else "There were more executions than one look can take"

    @property
    def quiet(self) -> str:
        """That the workflow did not run as often as the policy expects, or that nobody can tell, or that n8n shows no execution of it at all. What `results` says holds all the same."""
        if self.last_run and self.last_run.state != lastrun.RAN:
            return lastrun.said(self.last_run)
        return lastrun.nothing_listed(self.never_listed) if self.never_listed else ""

    @property
    def refused(self) -> dict[str, dict[str, int]]:
        """For each execution, how many items were refused at which step in front of the one that lists the leads. Nobody knows more about them."""
        return {ex.id: (ex.whole or ex).refused for r in self.results if ((ex := r.execution).whole or ex).refused}


DECIDED, UNSETTLED, IN_USE = "decided", "unsettled", "in_use"
PATIENCE = timedelta(hours=1)            # how long after its start an execution waits for what cannot be read, before the rest is proposed
LEFT = {DECIDED: "a person decided about it before, so another plan is made only on request",
        UNSETTLED: "not everything could be read, or a write may still be on its way. A plan that waits stays as it is",
        IN_USE: "a plan for it is being applied, or was made a moment ago"}


class RecoveryService:
    def __init__(self, connect: Connect):
        """`connect` makes an engine for STORED, LOOK or APPLY. Only the one for APPLY may be able to write."""
        self._connect, self._engines = connect, {}      # type: ignore[var-annotated]

    def engine(self, use: str = STORED) -> RecoveryEngine:
        """The engine for this use, made once. What is only stored can be read with the one for looking, never with the one that writes."""
        if use == STORED and LOOK in self._engines:
            return self._engines[LOOK]
        if use not in self._engines:
            self._engines[use] = self._connect(use)
        return self._engines[use]

    @property
    def ledger(self) -> L.Ledger:
        return self.engine().ledger

    def batches(self, use: str = STORED) -> Batches:
        return Batches(self.engine(use))

    # ------------------------------------------------------------ looking. Writes to no service
    def inspect(self, policy: Policy, execution_id: str) -> list[Reconciliation]:
        """What is true for each lead of the execution."""
        return self.engine(LOOK).survey(policy, execution_id)

    def plan(self, policy: Policy, execution_id: str, by: str = "") -> Planned:
        """Look, and store a proposal for what can be recovered."""
        return self._propose(policy, self.inspect(policy, execution_id), by)

    def _propose(self, policy: Policy, results: list[Reconciliation], by: str, looked_at: datetime | None = None) -> Planned:
        out, by = Planned(results), name(by)
        if out.several:
            many = self.batches(LOOK)
            out.batch, out.new = many.propose(policy, results, by, looked_at)
            out.held = many.held
        else:
            out.plan, _, out.new = self.engine(LOOK).propose(policy, results[0], by, looked_at)
        return out

    def detect(self, policy: Policy, lookback_hours: int = 24, limit: int = 50, include_success: bool = False, confirmed: Collection[str] = ()) -> Detected:
        """Every outcome among recent executions that is not confirmed. Successful ones count when the policy says so, or `include_success`.
        `confirmed` is what `Detected.confirmed` said at an earlier look with the same policy."""
        engine = self.engine(LOOK)
        at = engine.clock()
        results, complete = engine.detect(policy, within("lookback_hours", lookback_hours), within("limit", limit), include_success or policy.check_successful, confirmed)
        fine = {rows[0].execution.id for rows in _by_execution(results) if rows[0].execution.status == "success"
                and not (rows[0].execution.whole or rows[0].execution).refused          # a lead that never got to the list is in no finding
                and all(r.confirmed for r in rows)}
        fine -= set(self.ledger.unclear()) if fine else set()
        return Detected(results, complete, engine.unfinished, at, lookback_hours, confirmed=fine | {x for x in confirmed if x in engine.listed},
                        last_run=lastrun.check(engine.source, policy, at) if policy.expect_run_every_hours else None,
                        never_listed=policy.workflow_id if not results and not engine.listed and self._never_listed(policy) else "")

    def _never_listed(self, policy: Policy) -> bool:
        """True only when n8n answered that it has no execution of this workflow. No answer proves nothing."""
        try:
            return not lastrun.listed_ever(self.engine(LOOK).source, policy.workflow_id)
        except EvidenceUnavailable:
            return False

    def propose_found(self, policy: Policy, found: Detected, by: str, next_look: timedelta = PATIENCE, made: Callable[[Planned], None] = lambda p: None) -> list[Planned]:
        """Plans for what `detect` found, without a person asking for each. It only proposes: every plan still needs an approval.

        - What a person decided stays decided: an execution of which any plan was approved, rejected, cancelled or applied is left alone.
        - A plan that waits is replaced only when something else would be written now, or when it does not name a failed step that is known now, never because of other words.
        - A plan that waits is not replaced while a part of it cannot be read: that part would be missing in the new one, and after its approval
          for good. Without such a plan, what can be read is proposed an hour after the execution began, or now when the next look, after
          `next_look`, would not list it any more.

        `found.left` says which executions got no plan, and why. `made` is told of each plan at once: the next execution may end this with an error."""
        found.planned, found.left, decided, waits = [], [], None, None
        for results in _by_execution(found.results):
            every, ex = [f for r in results for f in r.findings], results[0].execution
            if not any(f.recoverable for f in every):
                continue
            decided = decided or self.ledger.decisions(policy.workflow_id)
            chain = _chain(ex)
            waits = [p["body"] for p in self.ledger.waiting(policy.workflow_id, policy.name)] if waits is None else waits
            unread = {f.key for f in every if f.unread or f.wait_until}
            better = any(b["workflow"]["execution_id"] == ex.id and b["policy"]["digest"] == policy.digest and unread & {a["key"] for a in b["actions"]} for b in waits)
            if decided.about([(f.key, f.kind, f.step, r.execution.item) for r in results for f in r.findings], chain):
                found.left.append((ex.id, DECIDED))
            elif unread and (better or not ex.started_at or found.at - ex.started_at < PATIENCE and self._comes_again(ex, found, next_look)):
                found.left.append((ex.id, UNSETTLED))
            else:
                try:
                    p = self._propose(policy, results, by, found.at)
                except DexraflowError as e:             # recovered, decided, or being applied, since it was looked at
                    if e.code != "DX503":
                        raise
                    p = Planned(results)
                if p.id:
                    made(p)
                    found.planned.append(p)
                else:
                    found.left.append((ex.id, IN_USE))
        return found.planned

    @staticmethod
    def _comes_again(ex: Execution, found: Detected, next_look: timedelta) -> bool:
        return found.complete and found.at + next_look - ex.started_at < timedelta(hours=found.lookback_hours)

    def waiting(self, policy: Policy) -> list[Planned]:
        """What waits for a decision, whoever asked for it and also when no look lists its execution any more. A batch once, the newest first."""
        plans = {p["id"]: p for p in self.ledger.waiting(policy.workflow_id, policy.name)}
        batches = [b for b in self.ledger.batches() if any(n in plans for n in b["plans"])] if plans else []
        inside = {n for b in batches for n in b["plans"]}
        return [Planned([], batch=b) for b in batches] + [Planned([], plan=p) for n, p in plans.items() if n not in inside]

    def tell(self, p: Planned, send: Callable[[], bool]) -> bool | None:
        """Call `send` to tell a person that this waits, unless somebody was told already, also by another process. None: it was
        not needed. False: it could not be sent, and the next call tries again."""
        plans = [p.plan] if p.plan else self.batches().plans(p.batch) if p.batch else []
        note = self.ledger.start_telling([x["id"] for x in plans if x["status"] == L.WAITING])
        if note is None:
            return None
        sent = False
        try:
            sent = send()
        finally:
            self.ledger.end_telling(note, sent)
        return sent

    def replaced(self, p: Planned) -> list[int]:
        """The plans that were withdrawn for this one."""
        return next((e.get("replaces", []) for e in self.ledger.events(p.plan["id"]) if e["event"] == "plan_created"), []) if p.plan else []

    # ------------------------------------------------------------ deciding. Touches the ledger only
    def approve(self, target: str, by: str, code: str, proof: dict | None = None, until: datetime | None = None) -> dict:
        """Approve exactly the plans that `code` belongs to: the plan, or {approved, refused} for a batch."""
        rb, code, by = batch_id(target), code.strip().lower(), name(by)
        return self.engine().approve(plan_id(target), by, code, proof, until) if rb is None else self.batches().approve(rb, by, code, proof, until)

    def close(self, target: str, by: str, why: str = "", cancel: bool = False) -> dict | list[int]:
        """Reject a proposal, or cancel what was approved: the plan, or for a batch the numbers of the plans that were closed."""
        rb, why, by = batch_id(target), text(why), name(by)
        if not by:
            raise DexraflowError("DX602", "A decision needs a name")
        return self.engine().reject(plan_id(target), by, why, cancel=cancel) if rb is None else self.batches().close(rb, by, why, cancel=cancel)

    # ------------------------------------------------------------ writing
    def check(self, plan: int) -> tuple[dict, list[dict], str]:
        """What `apply` would do now. Writes nothing."""
        return self.engine(LOOK).check_apply(plan)

    def check_batch(self, batch: int, limit: int | None = None) -> list[dict]:
        return self.batches(LOOK).check(batch, limit)

    def apply(self, plan: int, by: str = "") -> dict:
        return self.engine(APPLY).apply(plan, name(by))

    def apply_batch(self, batch: int, limit: int | None = None, tell: Callable[[dict], None] = lambda row: None, by: str = "",
                    stop: Callable[[], str] = lambda: "") -> dict:
        return self.batches(APPLY).apply(batch, limit, tell, name(by), stop)

    # ------------------------------------------------------------ what is known
    def purge(self, days: int) -> int:
        return self.ledger.purge(within("days", days))

    def history(self, target: str | None = None) -> list[dict]:
        rb = batch_id(target)
        if rb is None:
            return self.ledger.events(plan_id(target) if target else None)
        theirs = set(self.ledger.batch(rb)["plans"])
        return [e for e in self.ledger.events() if e["plan"] in theirs or e.get("batch") == rb]


def as_json(result: Reconciliation) -> dict[str, Any]:
    """What was found for one lead, for a program."""
    keep = ("key", "kind", "label", "step", "execution_state", "verification", "recovery", "reason", "detail", "failure_class", "recoverable", "human_required", "expected", "evidence")
    ex = result.execution
    return {"execution": ex.id, "workflow": ex.workflow_id, **({"lead": ex.position, "of": ex.of, "state": state_of(result)} if ex.of else {}),
            **({"refused_before_the_list": ex.refused} if ex.refused else {}),
            "contact": result.object_id, "not_covered": result.not_covered, "failed_elsewhere": result.failed_elsewhere,
            "operations": [{**{k: getattr(f, k) for k in keep}, "changes": [vars(x) for x in f.changes], **{k: v for k in ("only_when", "could_stop", "left_out") if (v := getattr(f, k))}} for f in result.findings]}


def _chain(ex: Execution) -> set[str]:
    """An execution and those it retries."""
    return {x for x in (ex.id, ex.root_id, ex.retry_of, *(e.id for e in ex.earlier)) if x}


def _by_execution(results: Iterable[Reconciliation]) -> list[list[Reconciliation]]:
    """The leads of one execution belong together, as when a person asks for a plan of it."""
    out: dict[str, list[Reconciliation]] = {}
    for r in results:
        out.setdefault(r.execution.id, []).append(r)
    return list(out.values())


def from_env(use: str) -> RecoveryEngine:
    """An engine with the keys and the database of this computer's settings."""
    from ..config import db_path
    from .hubspot import HubSpotDestination
    from .lemlist import LemlistCampaigns
    from .n8n import N8nEvidence
    from .slack import SlackChannels
    nothing: Any = None
    if use == STORED:
        return RecoveryEngine(nothing, nothing, L.Ledger(db_path()))
    writes = use == APPLY
    together = at_once if os.environ.get("DEXRAFLOW_READ_TOGETHER", "").strip() == "1" else None        # off, because it was tried with made-up leads on test accounts only
    # The settings first: without them no database is made.
    return RecoveryEngine(N8nEvidence.from_env(), HubSpotDestination.from_env(for_apply=writes), L.Ledger(db_path()),
                          channel=SlackChannels.from_env(for_apply=writes), outreach=LemlistCampaigns.from_env(for_apply=writes), together=together)
