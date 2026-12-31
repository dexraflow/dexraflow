"""How plans, batches and results look from outside. Always read from the ledger, never from what a worker returned: after an
interruption that would leave out the leads before it."""
from __future__ import annotations

from typing import Any

from ..recovery.batch import Batches
from ..recovery.engine import RecoveryEngine
from ..recovery.service import Planned, text


def plan_view(engine: RecoveryEngine, p: dict) -> dict[str, Any]:
    ap, ends = p["approval"], engine.ledger.outcomes(p["id"])
    w = p["body"]["workflow"]
    return {"id": f"RP-{p['id']}", "status": p["status"], "code": p["digest"], "created_at": p["created_at"], "updated_at": p["updated_at"],
            "planned_by": engine.ledger.people(p["id"]).get("planned", ""), "why": p["result"] or "", "lead": w.get("lead"), "execution": w["execution_id"],
            "approval": {k: ap.get(k) for k in ("by", "at", "expires_at")} if ap else None,
            "actions": [{"kind": a["kind"], "label": a["label"], "operation": a["key"], **({"outcome": ends[a["key"]]} if a["key"] in ends else {})} for a in p["body"].get("actions", [])],
            "body": p["body"]}


def batch_view(engine: RecoveryEngine, b: dict) -> dict[str, Any]:
    many = Batches(engine)
    code, waiting = many.code(b)
    plans = many.plans(b)
    return {"id": f"RB-{b['id']}", "code": code if waiting else "", "created_at": b["created_at"], "execution": b["execution"], "policy": b["policy"], "leads": b["leads"], "counts": b["counts"],
            "waiting": [f"RP-{p['id']}" for p in waiting], "plans": [plan_view(engine, p) for p in plans], "without_plan": b["others"], "complete": b.get("complete", []),
            "refused_before_the_list": b.get("refused_before_the_list") or {}, "batch": {k: v for k, v in b.items() if k not in ("id", "created_at")}}


def leads_view(engine: RecoveryEngine, target: str) -> list[dict[str, Any]]:
    """Each lead of what was applied, and how it stands now."""
    def one(p: dict) -> dict[str, Any]:
        v = plan_view(engine, p)
        return {"lead": v["lead"], "contact": p["body"]["record"]["id"], "plan": v["id"], "status": v["status"], "why": v["why"], "actions": v["actions"]}
    if target.startswith("RP-"):
        return [one(engine.ledger.plan(int(target[3:])))]
    b = engine.ledger.batch(int(target[3:]))
    rows = [one(p) for p in Batches(engine).plans(b)]
    rows += [{"lead": o["lead"], "contact": o["contact"], "plan": None, "status": WITHOUT.get(o["state"], "unknown"), "why": o["why"], "actions": []} for o in b["others"]]
    rows += [{"lead": o["lead"], "contact": o["contact"], "plan": None, "status": "complete", "why": "", "actions": []} for o in b.get("complete", [])]
    return sorted(rows, key=lambda r: r["lead"] or 0)


def planned_view(p: Planned) -> dict[str, Any]:
    """What a look led to: what a person can approve, and which leads got no plan."""
    from ..recovery.batch import FINE, state_of
    with_plan = {p.plan["body"]["workflow"].get("item", "")} if p.plan else set()
    held = [str(e) for e in p.held]
    out = {"execution": p.execution, "approve_with": p.id, "new": p.new, "plans": [f"RP-{n}" for n in p.batch["plans"]] if p.batch else [p.id] if p.plan else [], "held": held}
    if p.batch:
        rest = [{"position": o["lead"], "state": WITHOUT.get(o["state"], "unknown"), "why": o["why"]} for o in p.batch["others"]]
    else:
        rest = [{"position": r.execution.position or None, "state": "complete" if state_of(r) == FINE else WITHOUT.get(state_of(r), "unknown"),
                 "why": next((f.reason for f in r.findings if f.verification != "VERIFIED_COMPLETE"), "")} for r in p.results if not (p.plan and r.execution.item in with_plan)]
    return {**out, "without_plan": rest}


WITHOUT = {"complete": "complete", "invalid_data": "invalid_data", "conflict": "conflict"}      # everything else is not known, also when another plan is in the way
__all__ = ["batch_view", "leads_view", "plan_view", "planned_view", "text"]
