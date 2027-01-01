"""Several leads of one execution: one plan for each, made, decided and applied one after the other.

A batch is only a list of plans. Each lead has its own evidence, plan, attempts and result, so what goes
wrong with one stops none of the others, and a batch that was interrupted goes on with the plans that
are still approved. It is applied by one worker, one lead at a time: no more is sent at once than for a
single lead. A second worker leaves alone what the first one has claimed.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from ..errors import DexraflowError
from ..util import parse_ts
from . import classify as c
from . import ledger as L
from .destinations import AUTH, PERMISSION, RATE_LIMITED, UNAVAILABLE
from .engine import APPROVAL_EXPIRED, NOT_WAITING, WRONG_CODE, RecoveryEngine, Refused, to_look_at
from .model import CONFLICTED, NONE, NOT_DUE, RECOVERED, SETTLED, digest
from .policy import Policy
from .reconcile import Reconciliation

# What a lead is, after looking
FINE, TO_RECOVER, BAD_DATA, CONFLICT, UNSURE = "complete", "recoverable", "invalid_data", "conflict", "unknown"
LEFT_ALONE = "not_due"           # nothing of what the policy describes is for this lead
DONE_WITH = (FINE, LEFT_ALONE)
STATES = (FINE, TO_RECOVER, BAD_DATA, CONFLICT, UNSURE)
FOR_ALL = (AUTH, PERMISSION, RATE_LIMITED, UNAVAILABLE)      # the next lead would meet the same
IN_A_ROW = 3                    # this many leads that could not be done, one after the other, have one cause
OK = (L.DONE, L.NOT_NEEDED)
PUT_OFF = "lead_put_off"


def state_of(result: Reconciliation) -> str:
    if result.confirmed:
        return LEFT_ALONE if all(f.verification == NOT_DUE for f in result.findings) else FINE
    if any(f.recoverable for f in result.findings):
        return TO_RECOVER
    left = [f for f in result.findings if f.verification not in SETTLED]
    if any(f.verification == CONFLICTED for f in left):
        return CONFLICT
    return BAD_DATA if any(f.failure_class == c.INVALID_INPUT for f in left) else UNSURE


def counts(results: list[Reconciliation]) -> dict[str, int]:
    found = [state_of(r) for r in results]
    return {**{s: found.count(s) for s in STATES}, **({LEFT_ALONE: n} if (n := found.count(LEFT_ALONE)) else {})}


class Batches:
    def __init__(self, engine: RecoveryEngine):
        self.engine, self.ledger = engine, engine.ledger
        self.held: list[DexraflowError] = []        # why a lead got no new plan: an open one is in the way

    def propose(self, policy: Policy, results: list[Reconciliation], by: str = "", looked_at: datetime | None = None) -> tuple[dict | None, bool]:
        """A plan for every lead that can be recovered: (the batch or None, whether it is new)."""
        plans, others, self.held = [], [], []
        who: dict[str, Any] = {**({"by": by} if by else {}), **({"looked_at": looked_at} if looked_at else {})}
        for r in results:
            try:
                plan = self.engine.propose(policy, r, **who)[0]
                why = r.why_open
            except DexraflowError as e:             # being applied right now, or recovered a moment ago
                if e.code != "DX503":
                    raise
                plan, why = None, str(e)
                self.held.append(e)
            if plan:
                plans.append(plan["id"])
            elif state_of(r) not in DONE_WITH:
                others.append({"lead": r.execution.position, "contact": r.object_id, "state": state_of(r), "why": why})
        if not plans:
            return None, False
        ex = results[0].execution
        return self.ledger.add_batch({"execution": ex.id, "workflow": ex.workflow_id, "name": ex.workflow_name, "policy": policy.name, "leads": len(results),
                                      "counts": counts(results), "plans": plans, "others": others,
                                      "complete": [{"lead": r.execution.position, "contact": r.object_id} for r in results if state_of(r) == FINE],
                                      **({"not_due": left} if (left := [{"lead": r.execution.position, "contact": r.object_id} for r in results if state_of(r) == LEFT_ALONE]) else {}),
                                      "refused_before_the_list": (ex.whole or ex).refused})

    def plans(self, batch: dict) -> list[dict]:
        return [self.ledger.plan(n) for n in batch["plans"]]

    def written(self, plans: list[dict]) -> dict[int, list[str]]:
        """What was written and read back for a plan that did not end well."""
        def by(key: str) -> int | None:         # the last one that was not refused. A lost answer stays `uncertain`, also when it was found later
            return next((x["plan"] for x in reversed(self.ledger.attempts(key)) if x["result"] != L.NOT_APPLIED), None)
        return {p["id"]: [a["label"] for a in p["body"].get("actions", []) if (self.ledger.operation(a["key"]) or {}).get("recovery") == RECOVERED and by(a["key"]) == p["id"]]
                for p in plans if p["status"] in (L.FAILED, L.UNRESOLVED, L.APPLYING) and not p["body"].get("purged")}

    def _turn(self, plan: dict) -> int:
        """A lead that could not be started comes after the others."""
        return sum(e["event"] == PUT_OFF for e in self.ledger.events(plan["id"]))

    def code(self, batch: dict) -> tuple[str, list[dict]]:
        """The code of exactly the plans that wait for a decision, and those plans. It changes when one of them is rejected or replaced."""
        waiting = [p for p in self.plans(batch) if p["status"] == L.WAITING]
        return digest([batch["id"], [[p["id"], p["digest"]] for p in waiting]]), waiting

    def approve(self, batch_id: int, by: str, seen: str, proof: dict | None = None, until: datetime | None = None) -> dict:
        """Approve every plan of the batch that waits. Each keeps its own approval, for its own content."""
        code, waiting = self.code(self.ledger.batch(batch_id))
        if not waiting:
            raise Refused(f"No plan of RB-{batch_id} waits for a decision", "See how it stands with `dexraflow recovery show`.", reason=NOT_WAITING)
        if len(seen) < 12 or not code.startswith(seen):
            raise Refused(f"The code given does not belong to RB-{batch_id} as it is now", "Look at it with `dexraflow recovery show` and use the code printed there.", reason=WRONG_CODE)
        approved, refused = [], []
        for p in waiting:
            try:
                self.engine.approve(p["id"], by, p["digest"], proof, until)
                approved.append(p["id"])
            except Refused as e:
                refused.append({"plan": p["id"], "why": str(e), "reason": e.reason})
        self.ledger.event("batch_approved", batch=batch_id, by=by, approved=len(approved), refused=len(refused))
        return {"approved": approved, "refused": refused}

    def close(self, batch_id: int, by: str, why: str = "", cancel: bool = False) -> list[int]:
        """Reject what waits, or cancel also what is approved. A plan that was started stays: look at that one by itself."""
        start = (L.WAITING, L.APPROVED) if cancel else (L.WAITING,)
        done = []
        for p in self.plans(self.ledger.batch(batch_id)):
            if p["status"] in start:
                try:
                    self.engine.reject(p["id"], by, why, cancel=cancel, started=False)
                    done.append(p["id"])
                except DexraflowError as e:         # another command was faster
                    if e.code != "DX602":
                        raise
        return done

    def check(self, batch_id: int, limit: int | None = None) -> list[dict]:
        """What `apply` would do now, for each lead that is not finished. Writes nothing."""
        engine, out, started = self.engine, [], 0
        engine._kept = {}
        try:
            for p in sorted(self.plans(self.ledger.batch(batch_id)), key=lambda p: (p["status"] == L.WAITING, self._turn(p))):       # the order of `apply`
                if p["status"] in (L.APPROVED, L.APPLYING, L.WAITING) and (limit is None or started < limit):
                    _, rows, problem = engine.check_apply(p["id"])
                    started += not problem or p["status"] == L.APPLYING         # `apply` does not count a lead it cannot start
                    out.append({**_lead(p), "status": p["status"], "problem": problem, "actions": rows})
        finally:
            engine._kept = engine._recent = None
        return out

    def apply(self, batch_id: int, limit: int | None = None, tell: Callable[[dict], None] = lambda row: None, by: str = "",
              stop: Callable[[], str] = lambda: "") -> dict:
        """Apply the approved plans, one lead after the other. Returns {rows, stopped, left}.

        `limit` is how many leads may be started. A lead that could not be started keeps its approval, and
        comes after the others in the next run. It stops early when the reason is not the lead: a
        refused key, a rate limit, an outage, or several leads in a row that could not be done. What
        it did not get to stays approved until the approval ends, and the next run goes on from there.

        `stop` is asked before each lead whether to end here, and gives the reason, or "". A lead is never left half-way for it."""
        engine, rows, stopped, bad = self.engine, [], "", 0
        who = {"by": by} if by else {}
        batch = self.ledger.batch(batch_id)
        todo = list(dict.fromkeys(p["id"] for p in sorted(self.plans(batch), key=self._turn) if p["status"] in (L.APPROVED, L.APPLYING)))      # each once, whatever the row says
        if not todo:
            return {"rows": [], "stopped": "", "left": 0}
        self.ledger.event("batch_started", batch=batch_id, leads=len(todo), **who)
        engine._kept = {}
        try:
            for n in todo:
                plan = self.ledger.plan(n)
                if plan["status"] not in (L.APPROVED, L.APPLYING):
                    continue                        # another worker, or a person, was faster
                if plan["status"] == L.APPROVED and (ends := engine._ends(plan)) and engine.clock() >= ends:       # one that cannot be read is refused by `apply`
                    engine._close(plan, L.EXPIRED, "the approval expired", NONE)
                    row = {**_lead(plan), "status": L.EXPIRED, "why": "the approval expired before its turn came", "results": [], "reason": APPROVAL_EXPIRED}
                    rows.append(row)
                    tell(row)
                    continue
                if limit is not None and sum(bool(r["results"]) for r in rows) >= limit:
                    stopped = f"the limit of {limit} for this run is reached"
                    break
                if stopped := stop():
                    break
                engine.refused, busy = "", False
                try:
                    r = engine.apply(n, **who)
                    row = {**_lead(plan), "status": r["status"], "why": next((x["why"] for x in r["results"] if x["outcome"] not in ("recovered", "not_needed")), "") or to_look_at(r["results"]),
                           "results": r["results"]}
                except DexraflowError as e:
                    busy = e.code == "DX503"
                    try:
                        status = self.ledger.plan(n)["status"]
                    except DexraflowError:          # the ledger is what does not answer. It may have been written
                        status = L.APPLYING
                    row = {**_lead(plan), "status": status, "why": str(e), "results": [], "code": e.code, **({"reason": e.reason} if e.reason else {})}
                    if not busy and not isinstance(e, Refused):
                        stopped = str(e)            # it was not about this lead
                rows.append(row)
                tell(row)
                if row["status"] in (L.APPROVED, L.APPLYING):
                    self.ledger.event(PUT_OFF, n)
                bad = bad if busy or row["status"] == L.NOT_NEEDED else 0 if row["status"] in OK else bad + 1
                if row["status"] not in OK and engine.refused in FOR_ALL:
                    stopped = stopped or row["why"]
                if bad >= IN_A_ROW:
                    stopped = stopped or f"{IN_A_ROW} leads in a row could not be done, so the cause is probably not the lead"
                if stopped:
                    break
        finally:
            engine._kept = engine._recent = None
        left = sum(self.ledger.plan(n)["status"] in (L.APPROVED, L.APPLYING) for n in todo)
        self.ledger.event("batch_stopped" if stopped else "batch_finished", batch=batch_id, left=left)       # why is in the plans: it can hold a value
        return {"rows": rows, "stopped": stopped if left else "", "left": left}


def _lead(plan: dict) -> dict[str, Any]:
    w = plan["body"]["workflow"]
    return {"plan": plan["id"], "lead": w.get("lead"), "contact": plan["body"]["record"]["id"]}


def progress(plans: list[dict]) -> dict[str, int]:
    """How many plans are in which state, in the order of their life."""
    every = [p["status"] for p in plans]
    order = (L.WAITING, L.APPROVED, L.APPLYING, L.DONE, L.NOT_NEEDED, L.FAILED, L.UNRESOLVED, L.REJECTED, L.CANCELLED, L.EXPIRED, L.INVALIDATED)
    return {s: every.count(s) for s in order if s in every}
