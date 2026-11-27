"""The rules schema: which fields of rules.yaml may be changed, to what, and when a
change is risky. `suggest` and `ask` both go through this file, so a rule change is
checked the same way whether a person, a pattern or an AI model proposed it.

Plain data and plain functions. Nothing here talks to a CRM, a database or a model.
"""
from __future__ import annotations

import copy
from typing import Any

MODES = ("auto", "suggest", "off")


def actions() -> dict[str, str]:
    """{action name: meaning}, read from the installed checks, so a new check needs no change here."""
    from . import checks
    return {c.action: c.meaning for c in checks.all_checks()}


WAITS = {   # path: (upper bound in minutes, what it controls)
    "form_to_contact_minutes": (240, "Minutes a form fill may have no contact before the contact is created."),
    "grace_minutes_no_owner": (1440, "Minutes a demo request may have no owner before one is assigned."),
    "reply_window_minutes": (1440, "Minutes without a logged reply before the owner is reminded."),
    "escalate_after_minutes": (2880, "Minutes without a logged reply before the manager is told."),
}
OWNERS = {
    "fallback_owner_id": "Rep who gets a lead when the rotation is empty.",
    "weekend_owner_id": "Rep who gets leads that arrive on Saturday or Sunday. Null: use the rotation.",
    "after_hours_owner_id": "Rep who gets leads that arrive outside business hours. Null: use the rotation.",
}
HOURS = {
    "business_hours_start": "Hour of day (0 to 23, the timezone in rules.yaml) when business hours start.",
    "business_hours_end": "Hour of day (1 to 24, the timezone in rules.yaml) when business hours end.",
}
ROTATION = "rotation_owner_ids"
SAFE_MIN_WAIT = 5   # below this a rule fires before the tools involved have finished syncing

def paths() -> tuple[str, ...]:
    """Every field of rules.yaml that may be changed."""
    return (*WAITS, *OWNERS, *HOURS, ROTATION, *(f"actions.{a}" for a in actions()))


def describe() -> dict[str, dict]:
    """The schema in words: every changeable path, its type and its meaning."""
    out: dict[str, dict] = {}
    for p, (top, what) in WAITS.items():
        out[p] = {"type": "integer", "range": f"0 to {top} (under {SAFE_MIN_WAIT} is treated as risky)", "meaning": what}
    for p, what in OWNERS.items():
        out[p] = {"type": "owner name or null", "meaning": what}
    for p, what in HOURS.items():
        out[p] = {"type": "integer", "meaning": what}
    out[ROTATION] = {"type": "list of owner names", "meaning": "Reps who take new leads in turn, in this order."}
    for a, what in actions().items():
        out[f"actions.{a}"] = {"type": "one of: " + ", ".join(MODES),
                               "meaning": what + " auto acts at once; suggest waits for approval; off only reports."}
    return out


def get(rules: dict, path: str) -> Any:
    if path.startswith("actions."):
        return (rules.get("actions") or {}).get(path.split(".", 1)[1])
    return rules.get(path)


def apply_changes(rules: dict, changes: list[dict]) -> dict:
    new = copy.deepcopy(rules)
    for c in changes:
        if c["path"].startswith("actions."):
            new.setdefault("actions", {})[c["path"].split(".", 1)[1]] = c["to"]
        else:
            new[c["path"]] = c["to"]
    return new


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def validate(changes: Any, rules: dict, owner_ids: set[str]) -> list[str]:
    """Every reason these changes are not allowed. An empty list means they fit the schema."""
    if not isinstance(changes, list) or not changes:
        return ["no changes were given"]
    errors, seen = [], set()
    for c in changes:
        if not isinstance(c, dict) or set(c) - {"path", "from", "to"} or "path" not in c or "to" not in c:
            errors.append("a change must have exactly a 'path' and a 'to' value")
            continue
        path, to = c["path"], c["to"]
        if not isinstance(path, str) or path not in paths():
            errors.append(f"'{path}' is not a field that can be changed")
            continue
        if path in seen:
            errors.append(f"'{path}' is changed twice")
        seen.add(path)
        if path in WAITS:
            if not _is_int(to) or not 0 <= to <= WAITS[path][0]:
                errors.append(f"{path} must be a whole number of minutes from 0 to {WAITS[path][0]}")
        elif path in HOURS:
            lo, hi = (0, 23) if path.endswith("start") else (1, 24)
            if not _is_int(to) or not lo <= to <= hi:
                errors.append(f"{path} must be a whole hour from {lo} to {hi}")
        elif path in OWNERS:
            if to is not None and (not isinstance(to, str) or to not in owner_ids):
                errors.append(f"{path} must be a known owner, or empty")
        elif path == ROTATION:
            if not isinstance(to, list) or any(not isinstance(x, str) or x not in owner_ids for x in to):
                errors.append("rotation_owner_ids must be a list of known owners")
            elif len(set(to)) != len(to):
                errors.append("rotation_owner_ids lists the same owner twice")
        elif to not in MODES:
            errors.append(f"{path} must be one of: {', '.join(MODES)}")
    if not errors:
        new = apply_changes(rules, changes)
        if new.get("business_hours_start", 9) >= new.get("business_hours_end", 18):
            errors.append("business hours must start before they end")
        if all(get(new, c["path"]) == get(rules, c["path"]) for c in changes):
            errors.append("this would not change anything: the rules already say that")
    return errors


def _risk_set(rules: dict, owner_count: int) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in WAITS:
        v = rules.get(p)
        if _is_int(v) and v < SAFE_MIN_WAIT:
            out[f"wait:{p}"] = (f"{p} would be {v} minute(s). Under {SAFE_MIN_WAIT} minutes Dexraflow would act "
                                f"before your tools have finished syncing, and it would step on normal leads.")
    modes = [(rules.get("actions") or {}).get(a) for a in actions()]
    if all(m == "off" for m in modes):
        out["all_off"] = "Every check would be off, so no stuck lead would be fixed or reported to Slack."
    if _is_int(rules.get("escalate_after_minutes")) and _is_int(rules.get("reply_window_minutes")) \
            and rules["escalate_after_minutes"] <= rules["reply_window_minutes"]:
        out["escalate_first"] = "The manager would be told before, or at the same moment as, the owner is reminded."
    rotation = [x for x in rules.get(ROTATION) or []]
    takers = set(rotation) or ({rules["fallback_owner_id"]} if rules.get("fallback_owner_id") else set())
    if owner_count >= 2 and len(takers) == 1:
        out["one_person"] = "Every new lead would go to one person, with nobody to reassign to."
    if not takers:
        out["nobody"] = "There would be no owner to assign leads to."
    return out


def risks(old: dict, new: dict, owner_count: int) -> list[str]:
    """Risky things this change would introduce (risks the old rules already had are not repeated)."""
    before, after = _risk_set(old, owner_count), _risk_set(new, owner_count)
    return [msg for key, msg in after.items() if key not in before]
