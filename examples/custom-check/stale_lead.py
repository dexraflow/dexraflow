"""A custom reliability check: flag a demo request that has an owner but no logged reply after a day.

A check is one class with `due` (is this lead stuck, and why?), `plan` (what would change),
`apply` (do it, through the CRM connector) and `wording` (how to say it). This file defines one
and runs it next to the four built-in checks on made-up data, with every action off, so it
only reports. Nothing in the engine or the other checks changes.

    python examples/custom-check/stale_lead.py

To ship a check with Dexraflow, put the class in its own file in `dexraflow/checks/` (it is
found automatically) and add tests in `tests/test_checks.py`. See CONTRIBUTING.md, "Add a check".
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dexraflow import checks
from dexraflow.checks.base import Check, start_of
from dexraflow.config import load_rules
from dexraflow.crm.memory import MemoryCRM
from dexraflow.engine import Context, Engine
from dexraflow.notify import ConsoleNotifier
from dexraflow.sources.memory import MemorySource
from dexraflow.storage import SqliteStorage

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
DEFAULT_RULES = Path(__file__).resolve().parents[2] / "dexraflow" / "default_rules.yaml"


class StaleLead(Check):
    name, action, order = "stale_lead", "flag_stale", 50
    meaning = "An owned lead with no logged reply after a day: flag it."

    def due(self, lead: dict, rules: dict, now: datetime) -> str | None:
        start = start_of(lead)
        if lead.get("owner_id") and not lead.get("replied_at") and start and start <= now - timedelta(days=1):
            return "no logged reply after a day"
        return None

    def plan(self, ctx: Any, lead: dict) -> tuple[dict, dict, str | None]:
        return {}, {"flag": "stale"}, None                 # before, after, and no problem

    def apply(self, ctx: Any, row: dict) -> dict:
        return {}                                          # a real check would write through ctx.crm here

    def wording(self, row: dict, lead_link: str, ctx: Any) -> tuple[str, str]:
        return "Stale lead flagged", f"{lead_link} has {row['reason']}."


def run(out=print) -> dict:
    crm, source = MemoryCRM({"101": "Riley Example"}), MemorySource()
    source.add("old.lead@example.com", NOW - timedelta(days=2))
    crm.add_contact("old.lead@example.com", NOW - timedelta(days=2), owner_id="101")
    source.add("fresh.lead@example.com", NOW - timedelta(minutes=20))
    crm.add_contact("fresh.lead@example.com", NOW - timedelta(minutes=20), owner_id="101")
    rules = load_rules(DEFAULT_RULES)
    rules["lookback_days"] = 7
    rules["actions"]["flag_stale"] = "off"                   # a new action starts off, like every action
    every_check = checks.all_checks() + [StaleLead()]
    with tempfile.TemporaryDirectory() as tmp, SqliteStorage(Path(tmp) / "example.db", clock=lambda: NOW) as storage:
        report = Engine(Context(crm, storage, ConsoleNotifier(out), rules), [source], every_check).run(NOW)
    for item in report["would"]:
        out(f"{item['check']:<18} {item['email']:<26} {item['reason']}")
    return report


if __name__ == "__main__":
    run()
