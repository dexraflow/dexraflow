"""Settings from the environment and rules from rules.yaml.

Secrets (CRM token, Slack webhook, AI key) come from the environment or a local .env file
and never from rules.yaml. Every action is "off" unless rules.yaml turns it on.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

MODES = ("auto", "suggest", "off")
RULES_DEFAULTS: dict[str, Any] = {
    "timezone": "UTC",                 # used for weekends and business hours
    "lookback_days": 7,                # how far back a run follows leads
    "form_to_contact_minutes": 15,
    "grace_minutes_no_owner": 30,
    "reply_window_minutes": 60,
    "escalate_after_minutes": 120,
    "fallback_owner_id": None,
    "rotation_owner_ids": [],
    "weekend_owner_id": None,
    "after_hours_owner_id": None,
    "business_hours_start": 9,
    "business_hours_end": 18,
    "manager_slack_mention": "",
    "sources": ["hubspot_forms", "webhook"],
    "hubspot_form_ids": [],
    "actions": {},                     # filled per check; a missing action is "off"
}


class ConfigError(RuntimeError):
    pass


def rules_path() -> Path:
    return Path(os.environ.get("DEXRAFLOW_RULES", "rules.yaml"))


def db_path() -> Path:
    return Path(os.environ.get("DEXRAFLOW_DB", "dexraflow.db"))


def load_rules(path: Path | None = None) -> dict[str, Any]:
    """rules.yaml merged over the defaults. A missing file means the defaults: every write off."""
    from . import checks
    p = path or rules_path()
    raw: dict[str, Any] = {}
    if p.exists():
        raw = yaml.safe_load(p.read_text()) or {}
        if not isinstance(raw, dict):
            raise ConfigError(f"{p}: the rules file must be a mapping of settings")
    rules = {**RULES_DEFAULTS, **raw}
    actions = {c.action: "off" for c in checks.all_checks()}
    for name, mode in (raw.get("actions") or {}).items():
        mode = "off" if mode is False else mode      # YAML reads a bare `off` as false
        if mode not in MODES:
            raise ConfigError(f"{p}: actions.{name} must be one of {', '.join(MODES)}, not {mode!r}")
        actions[name] = mode
    rules["actions"] = actions
    rules["rotation_owner_ids"] = [str(x) for x in rules.get("rotation_owner_ids") or []]
    for k in ("fallback_owner_id", "weekend_owner_id", "after_hours_owner_id"):
        rules[k] = str(rules[k]) if rules.get(k) else None
    return rules


def allowed_write_accounts() -> set[str]:
    """CRM account ids writes are allowed against (ALLOWED_WRITE_PORTALS, comma separated)."""
    return {p.strip() for p in os.environ.get("ALLOWED_WRITE_PORTALS", "").split(",") if p.strip()}
