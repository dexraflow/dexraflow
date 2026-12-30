"""`dexraflow report-bug`: a summary that is safe to paste into a public issue.

It holds versions, the operating system, which features are switched on, and recent error
codes. It never holds a key, a webhook address, an account id, or anything about a lead or
a contact: no names, no email addresses, no record ids. It makes no network call.
"""
from __future__ import annotations

import os
import platform
import sys
from importlib import metadata
from typing import Callable

from . import __version__, logs
from .config import check_rules, db_path, load_rules, rules_path
from .errors import CATALOG, mask

SETTINGS = ("HUBSPOT_ACCESS_TOKEN", "HUBSPOT_PORTAL_ID", "HUBSPOT_WRITE_TOKEN", "N8N_API_URL", "N8N_API_KEY", "ALLOWED_WRITE_PORTALS", "SLACK_WEBHOOK_URL",
            "SLACK_BOT_TOKEN", "ALLOWED_WRITE_CHANNELS", "LEMLIST_API_KEY", "ALLOWED_WRITE_CAMPAIGNS",
            "LEAD_WEBHOOK_SECRET", "ANTHROPIC_API_KEY", "DEXRAFLOW_CRM", "DEXRAFLOW_NOTIFIER", "DEXRAFLOW_AI_MODEL",
            "DEXRAFLOW_RULES", "DEXRAFLOW_DB", "DEXRAFLOW_LOG")
SHOW_VALUE = ("DEXRAFLOW_CRM", "DEXRAFLOW_NOTIFIER", "DEXRAFLOW_AI_MODEL")     # names of things, never secrets


def _version(package: str) -> str:
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return "not installed"


def lines() -> list[str]:
    out = ["Dexraflow bug report", "Safe to share: no keys, no account ids, no lead or contact data.", ""]
    out += ["Versions",
            f"  dexraflow: {__version__}",
            f"  python: {sys.version.split()[0]} ({platform.python_implementation()})",
            f"  system: {platform.system()} {platform.release()} ({platform.machine()})",
            *(f"  {p}: {_version(p)}" for p in ("requests", "PyYAML", "tzdata", "anthropic")), ""]
    out.append("Settings (set or not set; values are never shown)")
    for name in SETTINGS:
        value = os.environ.get(name, "")
        shown = f"set to {mask(value)}" if value and name in SHOW_VALUE else "set" if value else "not set"
        out.append(f"  {name}: {shown}")
    out.append("")
    out.append("Features")
    path = rules_path()
    found = check_rules(path) if path.exists() else []
    if not path.exists():
        out.append("  rules file: not found, the built-in defaults are used")
    elif found:
        out.append(f"  rules file: {len(found)} problem(s): " + "; ".join(f"line {p.line}, field {p.field or '(file)'}" for p in found[:5]))
    else:
        rules = load_rules(path)
        out.append("  rules file: valid")
        out.append("  actions: " + ", ".join(f"{k}={v}" for k, v in sorted(rules["actions"].items())))
        out.append("  lead sources: " + (", ".join(str(s) for s in rules.get("sources") or []) or "none"))
        out.append(f"  HubSpot forms listed: {len(rules.get('hubspot_form_ids') or [])}")
        out.append(f"  reps in the rotation: {len(rules.get('rotation_owner_ids') or [])}")
        out.append(f"  time zone: {rules.get('timezone')}")
    out.append(f"  CRM connector: {os.environ.get('DEXRAFLOW_CRM') or 'hubspot'}")
    out.append(f"  notifier: {os.environ.get('DEXRAFLOW_NOTIFIER') or ('slack' if os.environ.get('SLACK_WEBHOOK_URL') else 'terminal')}")
    out.append("")
    out.append("Storage")
    db = db_path()
    if not db.exists():
        out.append("  database: not created yet")
    else:
        try:
            import sqlite3
            c = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
            try:
                rows = c.execute("select json_extract(data, '$.status'), count(*) from actions group by 1").fetchall()
                leads = c.execute("select count(*) from leads").fetchone()[0]
                tables = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
                waiting = c.execute("select count(*) from outbox").fetchone()[0] if "outbox" in tables else 0
            finally:
                c.close()
            out.append(f"  leads followed: {leads}")
            out.append("  actions by status: " + (", ".join(f"{s}={n}" for s, n in sorted(rows, key=lambda r: str(r[0]))) or "none"))
            out.append(f"  messages waiting to be sent: {waiting}")
        except Exception as e:           # a damaged or foreign file: say so, without its contents
            out.append(f"  database: could not be read ({type(e).__name__})")
    out.append(f"  a run lock is present: {'yes' if os.path.exists(str(db) + '.lock') else 'no'}")
    out.append("")
    out.append("Recent error codes (from the local log file)")
    codes = logs.recent_codes()
    for code, n, day in codes[:15]:
        kind, title = CATALOG.get(code, ("unknown", "unknown"))[:2]
        out.append(f"  {code} ({kind}): {title}. Seen {n} time(s), last on {day}.")
    if not codes:
        out.append("  none" if logs.log_path() else "  the log file is switched off")
    out = [mask(line, emails=True, paths=True) for line in out]
    return out + ["", "Paste this into a new issue and add what you did and what you expected:",
                  "  https://github.com/dexraflow/dexraflow/issues/new"]


def run(out: Callable[[str], None] = print) -> int:
    for line in lines():
        out(line)
    return 0
