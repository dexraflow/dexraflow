"""Suggest: find patterns in the stored history with plain code (no AI) and turn each one
into a proposed change to rules.yaml, with the numbers behind it.

Input is what storage already holds: lead rows and action rows. Output is a list of
proposals: {id, kind, title, evidence: [str], changes: [{path, from, to}]}.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from . import rules_schema as schema

MIN_LEADS = 5          # never draw a conclusion from fewer leads than this
GAP = 0.25             # a group is "slow" when its on-time share is this far below the rest


def _ts(v: Any) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "0%"


def _proposal(kind: str, title: str, evidence: list[str], rules: dict, changes: list[dict]) -> dict:
    full = [{"path": c["path"], "from": schema.get(rules, c["path"]), "to": c["to"]} for c in changes]
    pid = hashlib.sha1(json.dumps([kind, full], sort_keys=True).encode()).hexdigest()[:6]
    return {"id": pid, "kind": kind, "title": title, "evidence": evidence, "changes": full}


def find_proposals(leads: list[dict], actions: list[dict], rules: dict, owners: dict[str, str],
                   tz: str = "UTC", now: datetime | None = None) -> list[dict]:
    """Every pattern worth acting on, as a proposed rule change. Deterministic, no AI."""
    zone = ZoneInfo(tz)
    window = float(rules["reply_window_minutes"])
    name = lambda oid: owners.get(str(oid), f"owner {oid}")   # noqa: E731
    rows = []
    for l in leads:
        start = _ts(l.get("started_at"))
        if not start or l.get("is_test"):
            continue
        replied = _ts(l.get("replied_at"))
        mins = (replied - start).total_seconds() / 60 if replied else None
        local = start.astimezone(zone)
        rows.append({"key": l.get("lead_key"), "owner": l.get("owner_id"), "weekend": local.weekday() >= 5,
                     "after_hours": local.weekday() < 5 and not (rules.get("business_hours_start", 9) <= local.hour
                                                                 < rules.get("business_hours_end", 18)),
                     "on_time": mins is not None and mins <= window, "reply_minutes": mins})
    on_time = lambda rs: sum(1 for r in rs if r["on_time"])   # noqa: E731
    rate = lambda rs: on_time(rs) / len(rs) if rs else 0.0    # noqa: E731
    out: list[dict] = []

    def best_owner(group: list[dict]) -> str | None:
        """The rep who answers this group's leads on time most often; else the fallback owner."""
        by: dict[str, list[dict]] = {}
        for r in group:
            if r["owner"]:
                by.setdefault(str(r["owner"]), []).append(r)
        ranked = sorted(((rate(rs), len(rs), o) for o, rs in by.items() if len(rs) >= 2 and o in owners), reverse=True)
        if ranked and ranked[0][0] > rate(group):
            return ranked[0][2]
        fb = rules.get("fallback_owner_id")
        return str(fb) if fb and str(fb) in owners else None

    # 1 and 2: slow days (weekends) and slow hours (outside business hours)
    for kind, flag, field, label in (("slow_weekends", "weekend", "weekend_owner_id", "at the weekend"),
                                     ("slow_after_hours", "after_hours", "after_hours_owner_id", "outside business hours")):
        slow, rest = [r for r in rows if r[flag]], [r for r in rows if not r[flag]]
        if len(slow) >= MIN_LEADS and len(rest) >= MIN_LEADS and rate(slow) <= rate(rest) - GAP and not rules.get(field):
            owner = best_owner(slow)
            if owner:
                out.append(_proposal(kind, f"Leads that arrive {label} wait much longer. Give them to {name(owner)}.", [
                    f"{label.capitalize()}: {on_time(slow)} of {len(slow)} answered inside {window:g} minutes ({_pct(on_time(slow), len(slow))}).",
                    f"All other times: {on_time(rest)} of {len(rest)} ({_pct(on_time(rest), len(rest))}).",
                ], rules, [{"path": field, "to": owner}]))

    # 3: a rep whose replies are much slower than the rest of the team
    rotation = [str(x) for x in rules.get("rotation_owner_ids") or []]
    for owner in rotation:
        mine, others = [r for r in rows if str(r["owner"]) == owner], [r for r in rows if r["owner"] and str(r["owner"]) != owner]
        if len(mine) >= MIN_LEADS and len(others) >= MIN_LEADS and rate(mine) <= rate(others) - 0.30 and len(rotation) >= 3:
            out.append(_proposal("slow_rep", f"{name(owner)} answers far fewer leads on time. Take them out of the rotation.", [
                f"{name(owner)}: {on_time(mine)} of {len(mine)} answered inside {window:g} minutes ({_pct(on_time(mine), len(mine))}).",
                f"Rest of the team: {on_time(others)} of {len(others)} ({_pct(on_time(others), len(others))}).",
            ], rules, [{"path": schema.ROTATION, "to": [o for o in rotation if o != owner]}]))

    # 4: reminders that are often ignored -> escalate sooner
    by_key = {r["key"]: r for r in rows}
    reminded = [a for a in actions if a.get("action") == "remind_owner" and a.get("status") == "applied" and a.get("lead_key") in by_key]
    escalate = float(rules["escalate_after_minutes"])
    ignored = [a for a in reminded if (m := by_key[a["lead_key"]]["reply_minutes"]) is None or m > escalate]
    if len(reminded) >= MIN_LEADS and len(ignored) / len(reminded) >= 0.5:
        sooner = max(int(window) + 15, int(round(escalate * 0.75 / 5) * 5))
        if sooner < escalate:
            out.append(_proposal("ignored_reminders", "Most reminders are ignored. Tell the manager sooner.", [
                f"{len(ignored)} of {len(reminded)} reminders got no logged reply before the escalation time ({_pct(len(ignored), len(reminded))}).",
                f"The manager is told after {escalate:g} minutes today.",
            ], rules, [{"path": "escalate_after_minutes", "to": sooner}]))

    # 5: the step where most leads get stuck
    stuck: dict[str, set] = {"form_no_contact": set(), "no_owner": set(), "no_reply_remind": set()}
    for a in actions:
        if a.get("check_name") in stuck and a.get("status") != "skipped":
            stuck[a["check_name"]].add(a.get("lead_key"))
    total = sum(len(v) for v in stuck.values())
    if total >= MIN_LEADS:
        check, keys = max(stuck.items(), key=lambda kv: len(kv[1]))
        if len(keys) / total >= 0.5:
            step = {"form_no_contact": ("between the form and the CRM", "create_contact"),
                    "no_owner": ("waiting for an owner", "assign_owner"),
                    "no_reply_remind": ("waiting for a reply", "remind_owner")}[check]
            evidence = [f"{len(keys)} of {total} stuck leads were stuck {step[0]} ({_pct(len(keys), total)})."]
            mode = (rules.get("actions") or {}).get(step[1])
            if mode != "auto":
                out.append(_proposal("stuck_step", f"Most stuck leads are {step[0]}. Let Dexraflow fix that step by itself.",
                                     evidence + [f"That fix is set to '{mode}' today, so each one waits for a person."],
                                     rules, [{"path": f"actions.{step[1]}", "to": "auto"}]))
            elif check == "no_owner" and int(rules["grace_minutes_no_owner"]) > 15:
                out.append(_proposal("stuck_step", f"Most stuck leads are {step[0]}. Assign an owner sooner.",
                                     evidence + [f"An owner is assigned after {rules['grace_minutes_no_owner']} minutes today."],
                                     rules, [{"path": "grace_minutes_no_owner", "to": 15}]))
    return out


def format_proposal(p: dict, owners: dict[str, str] | None = None) -> str:
    owners = owners or {}

    def show(path: str, v: Any) -> str:
        if isinstance(v, list):
            return "[" + ", ".join(owners.get(str(x), str(x)) for x in v) + "]"
        if path in schema.OWNERS and v is not None:
            return owners.get(str(v), str(v))
        return "empty" if v is None else str(v)
    lines = [f"[{p['id']}] {p['title']}"] + [f"    {e}" for e in p["evidence"]]
    lines += [f"    change: {c['path']}: {show(c['path'], c['from'])} -> {show(c['path'], c['to'])}" for c in p["changes"]]
    return "\n".join(lines)
