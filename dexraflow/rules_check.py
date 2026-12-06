"""Check rules.yaml and say exactly which line and field is wrong.

`problems(text)` returns one entry per mistake: the line, the field and what is wrong with
it. `load_rules` in config.py refuses a file that has any. Plain code: no network, no model.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

import yaml

MODES = ("auto", "suggest", "off")
MINUTES = {"form_to_contact_minutes": 240, "grace_minutes_no_owner": 1440, "reply_window_minutes": 1440,
           "escalate_after_minutes": 2880}
OWNER_FIELDS = ("fallback_owner_id", "weekend_owner_id", "after_hours_owner_id")
FIELDS = ("timezone", "lookback_days", *MINUTES, *OWNER_FIELDS, "rotation_owner_ids", "business_hours_start",
          "business_hours_end", "manager_slack_mention", "slack_user_ids", "sources", "hubspot_form_ids", "audit", "actions",
          "checks", "monitor")
AUDIT_FIELDS = ("internal_domains", "exclude_emails", "late_owner_hours")
MONITOR_FIELDS = {"every_minutes": (5, 1440), "stale_after_minutes": (10, 10080), "alert_new_findings": None}
SLACK_USER_ID = re.compile(r"[UW][A-Z0-9]+")         # a Slack member id, such as U0123ABCD


@dataclass
class Problem:
    line: int | None
    field: str
    message: str

    def text(self, name: str = "rules.yaml") -> str:
        where = f"{name}, line {self.line}" if self.line else name
        return f"{where}, field `{self.field}`: {self.message}" if self.field else f"{where}: {self.message}"


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _lines(text: str) -> dict[str, int]:
    """{field: line number}, including `actions.<name>`. Lines start at 1."""
    out: dict[str, int] = {}
    root = yaml.compose(text)
    if not isinstance(root, yaml.MappingNode):
        return out
    for key, value in root.value:
        out[str(key.value)] = key.start_mark.line + 1
        if key.value in ("actions", "audit", "slack_user_ids", "checks", "monitor") and isinstance(value, yaml.MappingNode):
            for k, _ in value.value:
                out[f"{key.value}.{k.value}"] = k.start_mark.line + 1
    return out


def _did_you_mean(word: str, known: list[str]) -> str:
    close = difflib.get_close_matches(str(word), known, n=1, cutoff=0.6)
    return f" Did you mean `{close[0]}`?" if close else ""


def problems(text: str, actions: list[str] | None = None, sources: list[str] | None = None,
             checks: list[str] | None = None) -> list[Problem]:
    """Every mistake in the rules text. `actions`, `sources` and `checks` are the names that exist."""
    try:
        data = yaml.safe_load(text)
        lines = _lines(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        what = getattr(e, "problem", None) or "the file is not valid YAML"
        return [Problem(mark.line + 1 if mark else None, "", f"the file cannot be read as YAML ({what}). "
                        "Check the indentation and that every line has the form `name: value`.")]
    if data is None:
        return []
    if not isinstance(data, dict):
        return [Problem(1, "", "the file must be a list of `name: value` settings")]
    out: list[Problem] = []

    def bad(field: str, message: str) -> None:
        out.append(Problem(lines.get(field) or lines.get(field.split(".")[0]), field, message))

    for key in data:
        if key not in FIELDS:
            bad(str(key), f"this is not a setting Dexraflow knows.{_did_you_mean(key, list(FIELDS))}")
    for field, top in MINUTES.items():
        v = data.get(field)
        if field in data and (not _is_int(v) or not 0 <= v <= top):
            bad(field, f"must be a whole number of minutes from 0 to {top}, not {v!r}")
    if "lookback_days" in data and (not _is_int(data["lookback_days"]) or not 1 <= data["lookback_days"] <= 365):
        bad("lookback_days", f"must be a whole number of days from 1 to 365, not {data['lookback_days']!r}")
    hours = {}
    for field, (lo, hi) in {"business_hours_start": (0, 23), "business_hours_end": (1, 24)}.items():
        v = data.get(field)
        if field in data and (not _is_int(v) or not lo <= v <= hi):
            bad(field, f"must be a whole hour from {lo} to {hi}, not {v!r}")
        elif field in data:
            hours[field] = v
    if hours.get("business_hours_start", 9) >= hours.get("business_hours_end", 18) and hours:
        bad("business_hours_end" if "business_hours_end" in data else "business_hours_start",
            "business hours must start before they end")
    if "timezone" in data:
        tz = data["timezone"]
        try:
            if not isinstance(tz, str) or not tz.strip():
                raise ValueError
            ZoneInfo(tz)
        except Exception:      # ZoneInfoNotFoundError, ValueError, and odd names on some systems
            bad("timezone", f"{tz!r} is not a time zone name. Use one such as UTC, Europe/Berlin or America/New_York")
    for field in OWNER_FIELDS:
        v = data.get(field)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (str, int))):
            bad(field, f"must be one owner id from your CRM, or null, not {v!r}")
    for field, what in (("rotation_owner_ids", "owner ids"), ("hubspot_form_ids", "form ids"), ("sources", "source names")):
        v = data.get(field)
        if v is not None and (not isinstance(v, list) or any(isinstance(x, (dict, list, bool)) or x is None for x in v)):
            bad(field, f"must be a list of {what}, for example [a, b], not {v!r}")
        elif field == "sources" and sources is not None:
            for name in v or []:
                if str(name) not in sources:
                    bad(field, f"`{name}` is not a lead source.{_did_you_mean(name, sources)} Available: {', '.join(sorted(sources))}")
    if "manager_slack_mention" in data and data["manager_slack_mention"] is not None and not isinstance(data["manager_slack_mention"], str):
        bad("manager_slack_mention", 'must be text, for example "<@U0123ABCD>"')
    ids = data.get("slack_user_ids")
    if ids is not None and not isinstance(ids, dict):
        bad("slack_user_ids", 'must be owner ids with a Slack user id each, indented under `slack_user_ids:`, '
                              'for example  "101": U0123ABCD')
    for owner, uid in (ids or {}).items() if isinstance(ids, dict) else []:
        if isinstance(owner, (bool, list, dict)) or owner is None:
            bad("slack_user_ids", f"{owner!r} is not an owner id from your CRM")
        elif not isinstance(uid, str) or not SLACK_USER_ID.fullmatch(uid.strip()):
            bad(f"slack_user_ids.{owner}", f"{uid!r} is not a Slack user id. It starts with U or W followed by capital "
                                           "letters and digits, such as U0123ABCD (in Slack: the person's profile, "
                                           "More, Copy member ID)")
    au = data.get("audit")
    if au is not None and not isinstance(au, dict):
        bad("audit", "must be a list of settings indented under `audit:`")
    for name, v in (au or {}).items() if isinstance(au, dict) else []:
        if name not in AUDIT_FIELDS:
            bad(f"audit.{name}", f"this is not an audit setting Dexraflow knows.{_did_you_mean(name, list(AUDIT_FIELDS))}")
        elif name == "late_owner_hours":
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 720:
                bad("audit.late_owner_hours", f"must be a number of hours above 0 and at most 720, not {v!r}")
        elif v is not None and (not isinstance(v, list) or any(not isinstance(x, str) for x in v)):
            bad(f"audit.{name}", f"must be a list of text values, for example [yourcompany.com], not {v!r}")
    acts = data.get("actions")
    if acts is not None and not isinstance(acts, dict):
        bad("actions", "must be a list of `action: mode` lines, indented under `actions:`")
    for name, mode in (acts or {}).items() if isinstance(acts, dict) else []:
        mode = "off" if mode is False else mode            # YAML reads a bare `off` as false
        if actions is not None and name not in actions:
            bad(f"actions.{name}", f"this is not an action Dexraflow knows.{_did_you_mean(name, actions)}")
        elif mode not in MODES:
            bad(f"actions.{name}", f"must be one of {', '.join(MODES)}, not {mode!r}")
    chk = data.get("checks")
    if chk is not None and not isinstance(chk, dict):
        bad("checks", "must be a list of `check: true` or `check: false` lines, indented under `checks:`")
    for name, on in (chk or {}).items() if isinstance(chk, dict) else []:
        if checks is not None and name not in checks:
            bad(f"checks.{name}", f"this is not a check Dexraflow knows.{_did_you_mean(name, checks)} Available: {', '.join(checks)}")
        elif not isinstance(on, bool):
            bad(f"checks.{name}", f"must be true (run this check) or false (do not run it), not {on!r}")
    mon = data.get("monitor")
    if mon is not None and not isinstance(mon, dict):
        bad("monitor", "must be a list of settings indented under `monitor:`")
    for name, v in (mon or {}).items() if isinstance(mon, dict) else []:
        if name not in MONITOR_FIELDS:
            bad(f"monitor.{name}", f"this is not a monitor setting Dexraflow knows.{_did_you_mean(name, list(MONITOR_FIELDS))}")
        elif name == "alert_new_findings":
            if not isinstance(v, bool):
                bad("monitor.alert_new_findings", f"must be true or false, not {v!r}")
        elif v is not None:
            lo, hi = MONITOR_FIELDS[name]
            if not _is_int(v) or not lo <= v <= hi:
                bad(f"monitor.{name}", f"must be a whole number of minutes from {lo} to {hi}, not {v!r}")
    if isinstance(mon, dict) and _is_int(mon.get("every_minutes")) and _is_int(mon.get("stale_after_minutes")) \
            and mon["stale_after_minutes"] <= mon["every_minutes"]:
        bad("monitor.stale_after_minutes", "must be longer than every_minutes, or every check would look late")
    return sorted(out, key=lambda p: (p.line or 0, p.field))
