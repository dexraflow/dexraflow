"""How plans, batches and results look from outside. Always read from the ledger, never from what a worker returned: after an
interruption that would leave out the leads before it."""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, Callable

from ..recovery import classify, cli
from ..recovery import ledger as L
from ..recovery.batch import Batches
from ..recovery.engine import RecoveryEngine
from ..recovery.model import COMPLETE, CONFLICTED, CREATES, RECOVERED, UPDATE
from ..recovery.policy import PolicyError
from ..recovery.service import Planned, text
from ..util import parse_ts

SWITCHED_OFF, EARLIER_STATE, NOBODY = "its policy was switched off", "the database was put back to an earlier state", "nobody looked at it for "
WITHOUT_A_WORD = (SWITCHED_OFF, EARLIER_STATE, NOBODY)       # how the reason of a cancelled plan begins that nobody decided about
PUT_AWAY = "put away after it was closed"   # how the reason of a rejected plan begins that was closed before anybody decided


def ends_at(engine: RecoveryEngine, status: str, created_at: str, approval: dict | None = None) -> dict[str, Any]:
    """Until when a plan that waits can be approved, or an approved one be applied. The ledger only closes it when somebody tries, so its status alone
    would say that it still can."""
    if status == L.WAITING:
        end = parse_ts(created_at) + timedelta(hours=L.PLAN_HOURS)
    elif status == L.APPROVED and approval:
        end = parse_ts(approval["expires_at"])
    else:
        return {"expires_at": None, "expired": status == L.EXPIRED}
    return {"expires_at": end.isoformat(), "expired": engine.clock() >= end}


def stand(engine: RecoveryEngine, p: dict) -> dict:
    """The plan as it stands now. The ledger notes that the time is over only when somebody tries, and until then would say "approved"."""
    return {**p, "status": L.EXPIRED} if ends_at(engine, p["status"], p["created_at"], p["approval"])["expired"] else p


def lapsed(engine: RecoveryEngine, p: dict) -> bool:
    """A proposal that is over without a word of anybody: nobody approved it within its hours, or before a newer one took its place. Whatever was noted later, nothing brings it back."""
    end = lambda: parse_ts(p["created_at"]) + timedelta(hours=L.PLAN_HOURS)      # noqa: E731
    return not p["approval"] and (stand(engine, p)["status"] == L.EXPIRED or p["status"] == L.INVALIDATED and (p["result"] == L.REPLACED or parse_ts(p["updated_at"]) >= end()))


def settled(engine: RecoveryEngine, rows: Callable[[str, tuple], list], plans: list[dict]) -> set[int]:
    """Which of these plans that ended without success need nobody any more. A lead that a person has to look at must never be missing on the overview, while one that is there twice does
    little harm. So a plan is settled only when each of its own changes is right by now, or a newer plan speaks for that very change:

    - It holds the change too. Then it says how that stands now: it waits, was done or refused, or needs a person itself and is listed in place of the older one.
    - It came to its own end, or still can, and names the change under "Not fixed by this plan" as in conflict, which is how the last look found it.

    A proposal that lapsed or can never be approved, and a plan that was closed without a word about its lead, say nothing.
    One that was closed before anybody approved it needs a person only for what the policy may still write, and says nothing about the rest.
    Whether something uncertain was written, only a person can say: for that a newer plan counts once somebody approved or refused it, and only for what it holds itself."""
    ended = {p["id"]: p for p in plans if stand(engine, p)["status"] in (L.FAILED, L.UNRESOLVED, L.EXPIRED, L.INVALIDATED)}
    asked = {n: p for n, p in ended.items() if not p["body"].get("purged") and not lapsed(engine, p)}         # of those without their values nobody can see any more what they were about
    if not asked:
        return set(ended)
    found = {key: (recovery == RECOVERED or seen == COMPLETE, seen == CONFLICTED, execution) for key, recovery, seen, execution in rows(
        "select key, recovery_state, verification_state, (data::json->'execution_id')::text from recovery_operations where key = any(?)", (sorted({a["key"] for p in asked.values() for a in p["body"]["actions"]}),))}
    # A retry by n8n is another execution with the same operations. Compared as the JSON spells them: to spell them out, PostgreSQL would have to accept every character.
    executions = {json.dumps(p["body"]["workflow"]["execution_id"]) for p in asked.values()} | {x[2] for x in found.values() if x[2]}
    speaks: dict[Any, int] = {}                 # for what -> the newest plan that does. The rows come in the order of their numbers
    decided: dict[Any, int] = {}                # the same, of those that a person approved or refused
    newest: dict[str, Any] = {}                 # the version of each policy that counts now

    def needs(p: dict) -> list[dict]:
        """Which of its changes a person has to look at, when nothing newer speaks for them. Those of a plan that somebody approved all, whatever the policy says by now."""
        b = p["body"]
        if p["status"] != L.INVALIDATED or p["approval"]:
            return b["actions"]
        if b.get("purged"):
            return []
        if (name := b["policy"]["name"]) not in newest:
            newest[name] = _counts(engine, b["policy"])
        return [a for a in b["actions"] if _covers(newest[name], b, a)]

    for n, status, made, ended_at, data, given, why in rows("select id, status, created_at, updated_at, data, approval, result from recovery_plans where id > ? and (data::json->'workflow'->'execution_id')::text = any(?) order by id", (min(asked), sorted(executions))):
        b, given = json.loads(data), json.loads(given) if given else None
        p = {"status": status, "created_at": made, "updated_at": ended_at, "approval": given, "result": why, "body": b}
        now = stand(engine, p)["status"]
        if lapsed(engine, p) or now == L.WAITING and b["policy"].get("mode") == "read_only" or now == L.CANCELLED and (why or "").startswith(WITHOUT_A_WORD):
            continue
        about = [x for a in needs(p) for x in _names(b, a)]
        if given or now in (L.REJECTED, L.CANCELLED) and not (why or "").startswith(PUT_AWAY):
            decided.update(dict.fromkeys(about, n))
        if now not in (L.REJECTED, L.CANCELLED, L.EXPIRED, L.INVALIDATED):
            about += [(_lead(b), r["label"]) for r in b.get("remaining", []) if r.get("state") == CONFLICTED]
        speaks.update(dict.fromkeys(about, n))

    def over(p: dict, a: dict) -> bool:
        b, (right, conflict, _) = p["body"], found.get(a["key"], (False, False, None))
        said = decided if p["status"] == L.UNRESOLVED else speaks
        return right or any(said.get(x, 0) > p["id"] for x in _names(b, a) + [(_lead(b), a["label"])] * conflict)
    return ended.keys() - {n for n, p in asked.items() if not all(over(p, a) for a in needs(p))}


def _counts(engine: RecoveryEngine, meant: dict) -> Any:
    """The policy as it counts now: None when it is switched off, and False when nobody can read it, so that it is not known what it covers."""
    try:
        return engine.policy_store.newest(meant)
    except PolicyError as e:
        return False if e.problems else None


def _covers(policy: Any, b: dict, a: dict) -> bool:
    """May this version still write the change? The value can be another one by now: then the next plan has that."""
    if not policy:
        return policy is False
    fields = {f.name for f in policy.fields}
    return policy.mode != "read_only" and policy.workflow_id == b["workflow"]["id"] and a["kind"] in policy.kinds() and (a["kind"] != UPDATE or any(x["field"] in fields for x in a["changes"]))


def _lead(b: dict) -> tuple[str, ...]:
    """As far as one policy goes: another one for the same workflow can call its own change the same."""
    return b["workflow"]["id"], b["workflow"]["execution_id"], b["workflow"].get("item", ""), b["policy"]["name"]


def _names(b: dict, a: dict) -> list[Any]:
    """What a change is known by: its key, and, for a policy that got another name, which gives another key, exactly what it does for whom."""
    return [a["key"], (*_lead(b)[:3], json.dumps([a["kind"], a.get("step"), a.get("expected")], sort_keys=True))]


def _joined(lines: list[str]) -> str:
    """The command line breaks its sentences for a terminal."""
    return " ".join(x.strip() for x in lines)


def _asked(plans: list[dict]) -> list[str]:
    return sorted({f"{k} = {text(v)}" for p in plans for k, v in p["body"]["preconditions"]})


def _defects(plans: list[dict]) -> list[str]:
    return list(dict.fromkeys(classify.defect(a["failure_class"], a["kind"]) for p in plans for a in p["body"]["actions"]))


def _fields(a: dict) -> list[dict[str, str]]:
    """The old and the new value of each field, apart from each other: in one line, letters that run from right to left could turn the two around."""
    return [{"field": x["field"], "before": cli.shown(str(x["before"])) if x["before"] else "", "after": cli.shown(x["after"])} for x in ([] if a["kind"] in CREATES else a["changes"])]


def review(p: dict, alone: bool = True) -> dict[str, Any]:
    """What an approver has to know, made by the functions that `dexraflow recovery approve --remote` shows it with, so that whoever looks here and
    whoever signs there read the same. Without `alone` only what is the lead's own: the rest is said once for its batch."""
    b, w = p["body"], p["body"]["workflow"]
    if b.get("purged"):
        return {"purged": True, "changes": [], "not_fixed": []}
    out = {"purged": False, "changes": [{"label": a["label"], "writes": [line[2:] for line in cli._change(a)], "fields": _fields(a), "why": text(a["explanation"], 600), "cause": classify.CLASSES[a["failure_class"]].title,
                                         "evidence": [text(x, 400) for x in a["evidence"]], "side_effects": a["side_effects"], "reversible": a["reversible"]} for a in b["actions"]],
           "not_fixed": [{"label": r["label"], "why": text(r["why"], 260)} for r in b["remaining"]]}
    if not alone:
        return out
    return {**out, "workflow": f"{text(w['name'] or w['id'])} ({text(w['id'])}), n8n execution {text(w['execution_id'])}" + (f", which was {cli.ENDED[w['status']]}" if w.get("status") in cli.ENDED else "")
            + (f", lead {w['lead']} of {w['of']}" if w.get("of") else ""), "record": f"HubSpot contact {b['record']['id']} in account {b['record']['account']}",
            "policy": f"{b['policy']['name']}, version {b['policy']['version']}", "refused_before_the_list": cli._not_listed(b.get("refused_before_the_list", {})),
            "worked": [text(s) for s in b["succeeded"]], "not_covered": [f"n8n step {text(n)}: did not finish, and the policy does not cover it." for n in b["not_covered"]], "safe": _joined(cli._safe(b)), "requires": [f"{k} = {text(v)}" for k, v in b["preconditions"]],
            "fix_in_n8n": _defects([p]), "writes_to": cli._written(b), "scope": cli._scope(cli._written(b))}


def batch_review(engine: RecoveryEngine, b: dict, plans: list[dict]) -> dict[str, Any]:
    """What holds for all leads of a batch, as `batch_proposal` says it."""
    whole = [p for p in plans if not p["body"].get("purged")]
    ended, part = whole[0]["body"]["workflow"].get("status") if whole else "", len(cli._in_part(plans))
    kinds = {a["kind"]: a for p in whole for a in p["body"]["actions"]}
    every = {"actions": list(kinds.values()), **{k: True for k in ("channel", "outreach") if any(p["body"].get(k) for p in whole)}}
    writes_to = list(dict.fromkeys(x for p in plans for x in cli._written(p["body"])))
    return {"workflow": f"{text(b['name'] or b['workflow'])} ({text(b['workflow'])}), n8n execution {text(b['execution'])}" + (f", which was {cli.ENDED[ended]}" if ended in cli.ENDED else ""),
            "account": f"HubSpot {whole[0]['body']['record']['account']}" if whole else "", "when_planned": cli._counted(b["counts"]) + (f". {part} of the plans can do only a part" if part else ""),
            "now": cli._stand([stand(engine, p) for p in plans]), "refused_before_the_list": cli._not_listed(b.get("refused_before_the_list", {})),
            "not_recovered": [{"lead": x["lead"], "contact": x["contact"], "state": cli.COUNTED[x["state"]], "why": text(x.get("why") or "", 400)} for x in b["others"]],
            "not_covered": [x.strip() for x in cli._undone((p["body"]["workflow"].get("lead"), p["body"]["not_covered"]) for p in whole)],
            "kinds": [{"label": a["label"], "side_effects": a["side_effects"], "reversible": a["reversible"]} for a in kinds.values()],
            "safe": _joined(cli._safe(every) + cli.EACH_ALONE) if kinds else "", "requires": _asked(whole), "fix_in_n8n": _defects(whole), "writes_to": writes_to, "scope": cli._scope(writes_to),
            "written_all_the_same": {f"RP-{n}": labels for n, labels in Batches(engine).written(plans).items() if labels}}


def _actions(engine: RecoveryEngine, p: dict) -> list[dict[str, Any]]:
    ends = engine.ledger.outcomes(p["id"])
    return [{"kind": a["kind"], "label": a["label"], "operation": a["key"], **({"outcome": ends[a["key"]]} if a["key"] in ends else {})} for a in p["body"].get("actions", [])]


def plan_view(engine: RecoveryEngine, p: dict, alone: bool = True) -> dict[str, Any]:
    ap, w = p["approval"], p["body"]["workflow"]
    return {"id": f"RP-{p['id']}", "status": p["status"], "code": p["digest"], "created_at": p["created_at"], "updated_at": p["updated_at"],
            "planned_by": engine.ledger.people(p["id"]).get("planned", ""), "why": p["result"] or "", "lead": w.get("lead"), "execution": w["execution_id"],
            **ends_at(engine, p["status"], p["created_at"], ap),
            "approval": {k: ap.get(k) for k in ("by", "at", "expires_at")} if ap else None,
            "actions": _actions(engine, p),
            "review": review(p, alone), "body": p["body"]}


def batch_view(engine: RecoveryEngine, b: dict) -> dict[str, Any]:
    many = Batches(engine)
    code, waiting = many.code(b)
    plans = many.plans(b)
    ends = [ends_at(engine, p["status"], p["created_at"]) for p in waiting]
    return {"id": f"RB-{b['id']}", "code": code if waiting else "", "created_at": b["created_at"], "execution": b["execution"], "policy": b["policy"], "leads": b["leads"], "counts": b["counts"],
            "expires_at": min((e["expires_at"] for e in ends), default=None), "expired": any(e["expired"] for e in ends), "review": batch_review(engine, b, plans),
            "waiting": [f"RP-{p['id']}" for p in waiting], "plans": [plan_view(engine, p, alone=False) for p in plans], "without_plan": b["others"], "complete": b.get("complete", []),
            "refused_before_the_list": b.get("refused_before_the_list") or {}, "batch": {k: v for k, v in b.items() if k not in ("id", "created_at")}}


def leads_view(engine: RecoveryEngine, target: str) -> list[dict[str, Any]]:
    """Each lead of what was applied, and how it stands now."""
    def one(p: dict) -> dict[str, Any]:
        return {"lead": p["body"]["workflow"].get("lead"), "contact": p["body"]["record"]["id"], "plan": f"RP-{p['id']}", "status": p["status"], "why": p["result"] or "", "actions": _actions(engine, p)}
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
__all__ = ["batch_view", "ends_at", "leads_view", "plan_view", "planned_view", "settled", "text"]
