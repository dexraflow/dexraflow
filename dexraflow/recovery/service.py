"""What every way into the recovery engine has to go through: the command line today, an API or a worker later.

The engine decides what is safe to write. This layer holds the rules around it that must not depend on who calls:

- looking, planning and deciding never get a connection that can write
- an execution is always split into its leads first, so a batch is never taken for one lead
- nothing is approved without the code of the plan as it is now, which only somebody who was shown it has
- numbers from outside have limits, and words from outside are cleaned before they are stored

It holds no recovery logic of its own, prints nothing, and knows nothing about files, terminals or HTTP.
One object is for one run in one thread: the engine keeps notes about what it is doing.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from ..errors import DexraflowError, mask
from . import ledger as L
from .batch import Batches
from .engine import RecoveryEngine
from .policy import Policy
from .reconcile import Reconciliation

STORED, LOOK, APPLY = "stored", "look", "apply"          # what a connection is for: only the ledger, only reading, or writing
LIMITS = {"lookback_hours": (1, 336), "limit": (1, 200), "days": (1, 3650)}
Connect = Callable[[str], RecoveryEngine]


def text(value: Any, limit: int = 160) -> str:
    """Text from outside, safe to print: no control characters, no secrets, one line."""
    s = re.sub(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+", " ", mask(value)).strip()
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
        results = self.inspect(policy, execution_id)
        out, by = Planned(results), name(by)
        if out.several:
            many = self.batches(LOOK)
            out.batch, out.new = many.propose(policy, results, by)
            out.held = many.held
        else:
            out.plan, _, out.new = self.engine(LOOK).propose(policy, results[0], by)
        return out

    def detect(self, policy: Policy, lookback_hours: int = 24, limit: int = 50, include_success: bool = False) -> Detected:
        """Every outcome among recent executions that is not confirmed."""
        engine = self.engine(LOOK)
        results, complete = engine.detect(policy, within("lookback_hours", lookback_hours), within("limit", limit), include_success)
        return Detected(results, complete, engine.unfinished)

    # ------------------------------------------------------------ deciding. Touches the ledger only
    def approve(self, target: str, by: str, code: str) -> dict:
        """Approve exactly the plans that `code` belongs to: the plan, or {approved, refused} for a batch."""
        rb, code, by = batch_id(target), code.strip().lower(), name(by)
        return self.engine().approve(plan_id(target), by, code) if rb is None else self.batches().approve(rb, by, code)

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
    # The settings first: without them no database is made.
    return RecoveryEngine(N8nEvidence.from_env(), HubSpotDestination.from_env(for_apply=writes), L.Ledger(db_path()),
                          channel=SlackChannels.from_env(for_apply=writes), outreach=LemlistCampaigns.from_env(for_apply=writes))
