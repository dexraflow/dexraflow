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
    "slack_user_ids": {},              # CRM owner id -> Slack user id, so messages tag the rep
    "sources": ["hubspot_forms", "webhook"],
    "hubspot_form_ids": [],
    "actions": {},                     # filled per check; a missing action is "off"
    "checks": {},                      # a check set to false here is not run at all
    "monitor": {"every_minutes": 60, "alert_new_findings": True, "stale_after_minutes": None},
}


class ConfigError(RuntimeError):
    """A setting or the rules file is wrong. `problems` lists every mistake in the rules file."""
    code = "DX101"
    problems: list = []


CREATE_RULES = "Create one with `dexraflow rules init`, or copy rules.yaml from the repository."
DEFAULT_RULES_FILE = Path(__file__).parent / "default_rules.yaml"


def no_rules(path: Path | None = None) -> str:
    """What to say when the rules file is missing, for both ways of installing Dexraflow."""
    path = path or rules_path()
    where = "No rules.yaml here." if path == Path("rules.yaml") else f"No rules file at {path}."
    return f"{where} {CREATE_RULES}"


def init_rules(folder: Path | None = None) -> Path:
    """Write the packaged default rules to rules.yaml in `folder` (the current folder).
    Refuses with FileExistsError when the file is already there: it is never overwritten."""
    target = (folder or Path.cwd()) / "rules.yaml"
    with open(target, "x", encoding="utf-8", newline="\n") as f:          # "x": fail if it exists
        f.write(DEFAULT_RULES_FILE.read_text(encoding="utf-8"))
    return target


def rules_path() -> Path:
    return Path(os.environ.get("DEXRAFLOW_RULES", "rules.yaml"))


def db_path() -> Path:
    return Path(os.environ.get("DEXRAFLOW_DB", "dexraflow.db"))


def check_rules(path: Path | None = None) -> list:
    """Every mistake in the rules file, with its line and field. A missing file has none."""
    from . import checks, rules_check, sources
    p = path or rules_path()
    if not p.exists():
        return []
    try:
        text = p.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        return [rules_check.Problem(None, "", f"the file cannot be read ({type(e).__name__}). Save it as UTF-8 text")]
    found = checks.all_checks()
    return rules_check.problems(text, [c.action for c in found], list(sources.available()), [c.name for c in found])


def settings_in_file(path: Path | None = None) -> set[str]:
    """The names of the settings the rules file sets itself (the rest come from the defaults)."""
    p = path or rules_path()
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8-sig")) if p.exists() else None
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return set()
    return {str(k) for k in raw} if isinstance(raw, dict) else set()


def load_rules(path: Path | None = None) -> dict[str, Any]:
    """rules.yaml merged over the defaults. A missing file means the defaults: every write off.
    A file with a mistake is refused, naming the line and the field."""
    from . import checks
    p = path or rules_path()
    found = check_rules(p)
    if found:
        more = f" (and {len(found) - 1} more: run `dexraflow doctor` to see them all)" if len(found) > 1 else ""
        err = ConfigError(found[0].text(str(p)) + more)
        err.problems = found
        raise err
    raw: dict[str, Any] = (yaml.safe_load(p.read_text(encoding="utf-8-sig")) or {}) if p.exists() else {}
    rules = {**RULES_DEFAULTS, **raw}
    actions = {c.action: "off" for c in checks.all_checks()}
    for name, mode in (raw.get("actions") or {}).items():
        actions[name] = "off" if mode is False else mode      # YAML reads a bare `off` as false
    rules["actions"] = actions
    rules["rotation_owner_ids"] = [str(x) for x in rules.get("rotation_owner_ids") or []]
    rules["slack_user_ids"] = {str(k): str(v).strip() for k, v in (rules.get("slack_user_ids") or {}).items() if v}
    for k in ("fallback_owner_id", "weekend_owner_id", "after_hours_owner_id"):
        rules[k] = str(rules[k]) if rules.get(k) else None
    return rules


def allowed_write_accounts() -> set[str]:
    """CRM account ids writes are allowed against (ALLOWED_WRITE_PORTALS, comma separated)."""
    return {p.strip() for p in os.environ.get("ALLOWED_WRITE_PORTALS", "").split(",") if p.strip()}


def allowed_write_channels() -> set[str]:
    """Slack channel ids a recovery may post to (ALLOWED_WRITE_CHANNELS, comma separated)."""
    return {p.strip() for p in os.environ.get("ALLOWED_WRITE_CHANNELS", "").split(",") if p.strip()}


def allowed_write_campaigns() -> set[str]:
    """lemlist campaign ids a recovery may add a lead to (ALLOWED_WRITE_CAMPAIGNS, comma separated)."""
    return {p.strip() for p in os.environ.get("ALLOWED_WRITE_CAMPAIGNS", "").split(",") if p.strip()}
