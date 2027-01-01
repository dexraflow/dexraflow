"""How plans, batches and results look from outside. Always read from the ledger, never from what a worker returned: after an
interruption that would leave out the leads before it."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

from ..recovery import classify, cli
from ..recovery import ledger as L
from ..recovery.batch import LEFT_ALONE, Batches
from ..recovery.engine import RecoveryEngine
from ..recovery.model import CONFLICTED, CREATES, RECOVERED, SETTLED, UPDATE
from ..recovery.policy import PolicyError
from ..recovery.service import Planned, text
from ..util import parse_ts

SWITCHED_OFF, EARLIER_STATE, NOBODY = "its policy was switched off", "the database was put back to an earlier state", "nobody looked at it for "
WITHOUT_A_WORD = (SWITCHED_OFF, EARLIER_STATE, NOBODY)       # how the reason of a cancelled plan begins that nobody decided about
PUT_AWAY = "put away after it was closed"   # how the reason of a rejected plan begins that was closed before anybody decided
ENDED = (L.FAILED, L.UNRESOLVED, L.EXPIRED, L.INVALIDATED)           # without success
ALWAYS: Any = object()                      # what is on the overview now, or is right now, speaks whenever it was said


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


def can_be_put_away(engine: RecoveryEngine, p: dict) -> bool:
    """It was closed within its hours, before anybody approved it, and not because a newer one took its place."""
    return p["status"] == L.INVALIDATED and not p["approval"] and not lapsed(engine, p)


def settled(engine: RecoveryEngine, rows: Callable[[str, tuple], list], plans: list[dict]) -> set[int]:
    """Which of these plans that ended without success need nobody any more."""
    return {p["id"] for p in plans if stand(engine, p)["status"] in ENDED} - asking(engine, rows, plans).keys()


def asking(engine: RecoveryEngine, rows: Callable[[str, tuple], list], plans: list[dict]) -> dict[int, list[str]]:
    """Which of these plans a person still has to look at, and the keys of the changes for which. A lead that needs somebody must never be missing on the overview, while one that is there
    twice does little harm. So a change leaves it only when a look found that very change right, or when somebody or something spoke for it since:

    - A person decided about a plan that holds the change: approved it, rejected it or cancelled it, after this plan had come to its end. What they said before is no word about an end that
      they could not know. This goes by the time and not by the numbers of the plans: two policies, or two spellings of n8n's address, can have a plan each for the same change.
    - For what is not uncertain also a newer plan with the same change that waits, is approved or is applied, needs a person itself and is listed in place of this one, or did it since.
      And one that names the change under "Not fixed by this plan" as in conflict, which is how the last look found it, while it is on the overview itself or when it was approved since.

    Whether something uncertain was written, only a person can say, and only about a plan that holds it. A proposal that lapsed or can never be approved, and a plan that was closed without a word about
    its lead, say nothing. One that was closed before anybody approved it needs a person only for what the policy may still write, and says nothing about the rest.
    One that was put away speaks for older plans that nobody approved either, and for what it was itself listed for in that moment."""
    asked = {p["id"]: p for p in plans if stand(engine, p)["status"] in ENDED and not p["body"].get("purged") and not lapsed(engine, p)}         # of those without their values nobody can see any more what they were about
    if not asked:
        return {}
    found: dict[str, tuple[bool, bool]] = {}
    near, executions = dict(asked), {json.dumps(p["body"]["workflow"]["execution_id"]) for p in asked.values()}

    def look(of: Iterable[dict]) -> None:
        for key, recovery, seen, execution in rows("select key, recovery_state, verification_state, (data::json->'execution_id')::text from recovery_operations where key = any(?)", (sorted({a["key"] for p in of for a in p["body"]["actions"]} - found.keys()),)):
            found[key] = recovery == RECOVERED or seen in SETTLED, seen == CONFLICTED
            executions.update([execution] if execution else [])       # a retry by n8n is another execution with the same operations
    look(asked.values())
    done: set[str] = set()
    while new := executions - done:             # to the end: what settled one of them can be a plan for a retry that only its own operations name
        done |= new
        # Compared as the JSON spells them: to spell them out, PostgreSQL would have to accept every character.
        for n, status, made, ended_at, data, given, why in rows("select id, status, created_at, updated_at, data, approval, result from recovery_plans where (data::json->'workflow'->'execution_id')::text = any(?) order by id", (sorted(new),)):
            near.setdefault(n, {"id": n, "status": status, "created_at": made, "updated_at": ended_at, "approval": json.loads(given) if given else None, "result": why, "body": json.loads(data)})
        look(near.values())
    noted = {(n, event): (number, detail) for n, event, number, detail in rows("select distinct on (plan_id, event) plan_id, event, id, detail from recovery_events where plan_id = any(?) and (left(event, 5) = 'plan_' or event = 'apply_stopped') order by plan_id, event, id desc", (sorted(near),))}
    newest: dict[str, Any] = {}                 # the version of each policy that counts now
    holders: dict[Any, list[tuple[dict, str]]] = {}         # what a change is known by -> the plans that hold it, and under which key
    names: dict[Any, list[dict]] = {}           # a change that is not fixed because of a conflict -> the plans that say so
    known: dict[tuple[int, str], set] = {}

    def needs(p: dict) -> list[dict]:
        """Which of its changes a person has to look at, when nothing else speaks for them. Those of a plan that somebody approved all, whatever the policy says by now."""
        b = p["body"]
        if p["status"] != L.INVALIDATED or p["approval"]:
            return b["actions"]
        if b.get("purged"):
            return []
        if (name := b["policy"]["name"]) not in newest:
            newest[name] = _counts(engine, b["policy"])
        return [a for a in b["actions"] if _covers(newest[name], b, a)]

    def when(p: dict, status: str, at: str, away: bool = False) -> tuple[int | None, datetime, bool]:
        """The number of the event counts. The database gives them one after the other, while API and worker each have a clock of their own. `away`: the plan was put away."""
        return noted.get((p["id"], f"plan_{status}"), (None,))[0], parse_ts(at), away

    def since(said: tuple[int | None, datetime, bool], p: dict) -> bool:
        """Was it said after this plan came to the end for which it is listed? An approval is over when its time is, whenever that was noted, but not while a worker is at the plan: it can stop before
        the first request, and then the plan is an approved one again. In doubt it was not.
        That something was put away says nothing about a plan that somebody had approved, or whose end nobody knows, also not by way of a third plan."""
        if said[2] and (p["status"] != L.INVALIDATED or p["approval"]):
            return False
        if p["approval"] and p["status"] in (L.APPROVED, L.EXPIRED, L.INVALIDATED) and said[1] > parse_ts(p["approval"]["expires_at"]):
            return not (stopped := noted.get((p["id"], "apply_stopped"))) or bool(said[0] and said[0] > stopped[0])
        end = when(p, p["status"], p["updated_at"])
        return p["status"] != L.APPROVED and (said[0] > end[0] if said[0] and end[0] else said[1] > end[1])

    for p in near.values():
        status, why = stand(engine, p)["status"], p["result"] or ""
        if lapsed(engine, p) or status == L.WAITING and p["body"]["policy"].get("mode") == "read_only" or status == L.CANCELLED and why.startswith(WITHOUT_A_WORD):
            continue
        if status in (L.REJECTED, L.CANCELLED) and p["body"].get("purged"):        # the reason went with the values, so nobody can see any more whether a person said it
            continue
        for a in needs(p):
            for x in _names(p["body"], a):
                holders.setdefault(x, []).append((p, a["key"]))
        for r in p["body"].get("remaining", []):
            if r.get("state") == CONFLICTED and status not in (L.REJECTED, L.CANCELLED, L.EXPIRED, L.INVALIDATED):
                names.setdefault((_lead(p["body"]), r["label"]), []).append(p)

    def decided(q: dict) -> list:
        """When a person decided about this plan."""
        return ([when(q, L.APPROVED, q["approval"]["at"])] if q["approval"] else []) + \
            ([when(q, q["status"], q["updated_at"])] if q["status"] in (L.REJECTED, L.CANCELLED) and not (q["result"] or "").startswith(PUT_AWAY) else [])

    def spoken(p: dict, a: dict) -> set:
        """What speaks for this change of a plan that ended without success. Nothing: then it is listed. What was said holds for an older plan too, if it was said after the end of that one.
        An older plan hears the words of all newer ones, so only those that can make a difference are kept: the last by its number and the last by its time. Else each plan had twice as many as the one after it."""
        if (at := (p["id"], a["key"])) in known:
            return known[at]
        b, (right, conflict) = p["body"], found.get(a["key"], (False, False))
        out = {when(p, "created", p["created_at"])} if right else set()       # it was not right when the plan was made
        for q, key in {(q["id"], key): (q, key) for x in _names(b, a) for q, key in holders.get(x, ()) if q is not p}.values():
            status, newer = stand(engine, q)["status"], q["id"] > p["id"]
            said = set(decided(q))
            if p["status"] != L.UNRESOLVED:
                if status in (L.DONE, L.NOT_NEEDED):
                    said.add(when(q, status, q["updated_at"]))
                elif status == L.REJECTED and (q["result"] or "").startswith(PUT_AWAY):
                    if newer and key in json.loads(noted.get((q["id"], f"plan_{L.REJECTED}"), (0, "{}"))[1]).get("listed", ()):
                        said.add(when(q, status, q["updated_at"], away=True))
                elif newer and status in (L.WAITING, L.APPROVED, L.APPLYING):
                    out.add(ALWAYS)
                elif newer and status in ENDED and not q["body"].get("purged"):
                    said |= spoken(q, next(x for x in q["body"]["actions"] if x["key"] == key)) or {ALWAYS}
            out |= {ALWAYS} if ALWAYS in said else {x for x in said if since(x, p)}
        for q in names.get((_lead(b), a["label"]), ()) if conflict and p["status"] != L.UNRESOLVED else ():
            if q["id"] > p["id"]:
                status = stand(engine, q)["status"]
                there = status in (L.WAITING, L.APPROVED, L.APPLYING) or status in ENDED and not q["body"].get("purged") and not all(spoken(q, x) for x in needs(q))
                out |= {ALWAYS} if there else {x for x in decided(q) if since(x, p)}
        alike: dict[Any, list] = {}
        for x in out - {ALWAYS}:
            alike.setdefault((x[2], x[0] is None), []).append(x)
        known[at] = {ALWAYS} if ALWAYS in out else {max(xs, key=lambda x: x[i] or 0) for xs in alike.values() for i in (0, 1)}
        return known[at]
    for p in sorted(near.values(), key=lambda p: -p["id"]):         # the newest first, so that no chain of plans is followed down to its end at once
        if stand(engine, p)["status"] in ENDED and not p["body"].get("purged"):
            for a in needs(p):
                spoken(p, a)
    return {n: left for n, p in asked.items() if (left := [a["key"] for a in needs(p) if not spoken(p, a)])}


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
    """As far as one policy goes: another one for the same workflow can call its own change the same. With the contact: another n8n with the same workflow has the same numbers of executions, for other leads."""
    return b["workflow"]["id"], b["workflow"]["execution_id"], b["workflow"].get("item", ""), b["record"]["account"], b["record"]["id"], b["policy"]["name"]


def _names(b: dict, a: dict) -> list[Any]:
    """What a change is known by: its key, and, for a policy that got another name, which gives another key, exactly what it does for whom."""
    return [a["key"], (*_lead(b)[:-1], json.dumps([a["kind"], a.get("step"), a.get("expected")], sort_keys=True))]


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
                                         "evidence": [text(x, 400) for x in a["evidence"]], "side_effects": a["side_effects"], "reversible": a["reversible"],
                                         **({"only_when": cli._rule(a["only_when"])} if a.get("only_when") else {})} for a in b["actions"]],
           "not_fixed": [{"label": r["label"], "why": text(r["why"], 260)} for r in b["remaining"]] + [{"label": label, "why": why} for label, why in cli._not_written(b)],
           **({"not_due": [{"label": label, "why": why} for label, why in cli._not_due(b)]} if b.get("not_due") else {})}
    if not alone:
        return out
    return {**out, "workflow": f"{text(w['name'] or w['id'])} ({text(w['id'])}), n8n execution {text(w['execution_id'])}" + (f", which was {cli.ENDED[w['status']]}" if w.get("status") in cli.ENDED else "")
            + (f", lead {w['lead']} of {w['of']}" if w.get("of") else ""), "record": f"HubSpot contact {b['record']['id']} in account {b['record']['account']}",
            "policy": f"{b['policy']['name']}, version {b['policy']['version']}", "refused_before_the_list": cli._not_listed(b.get("refused_before_the_list", {})),
            "worked": [text(s) for s in b["succeeded"]], "not_covered": [x.strip() for x in cli._undone([(None, b["not_covered"], b.get("failed_elsewhere", []))])], "safe": _joined(cli._safe(b)), "requires": [f"{k} = {text(v)}" for k, v in b["preconditions"]],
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
            "not_covered": [x.strip() for x in cli._undone((p["body"]["workflow"].get("lead"), p["body"]["not_covered"], p["body"].get("failed_elsewhere", [])) for p in whole)],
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
            **ends_at(engine, p["status"], p["created_at"], ap), "can_be_put_away": can_be_put_away(engine, p),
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
            "waiting": [f"RP-{p['id']}" for p in waiting], "plans": [plan_view(engine, p, alone=False) for p in plans], "without_plan": b["others"], "complete": b.get("complete", []), **({"not_due": b["not_due"]} if b.get("not_due") else {}),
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
    rows += [{"lead": o["lead"], "contact": o["contact"], "plan": None, "status": status, "why": "", "actions": []} for status in ("complete", LEFT_ALONE) for o in b.get(status, [])]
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
                 "why": r.findings[0].reason if state_of(r) == LEFT_ALONE else r.why_open} for r in p.results if not (p.plan and r.execution.item in with_plan)]
    return {**out, "without_plan": rest}


WITHOUT = {"complete": "complete", LEFT_ALONE: LEFT_ALONE, "invalid_data": "invalid_data", "conflict": "conflict"}      # everything else is not known, also when another plan is in the way
__all__ = ["asking", "batch_view", "can_be_put_away", "ends_at", "leads_view", "plan_view", "planned_view", "settled", "text"]
