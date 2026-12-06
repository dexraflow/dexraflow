"""Detect the four supported inbound-lead failures on made-up data.

Builds an in-memory CRM and lead source with five demo requests at a fixed time, runs the real
Dexraflow engine once with every action off (so it only reports), and prints what it found and
why. No account, key or network is used, nothing is written outside a temporary folder, and the
output is the same on every run.

    python examples/synthetic-failures/run.py           # what the engine found, check by check
    python examples/synthetic-failures/run.py --check   # the same as `dexraflow check` reports it
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dexraflow.config import load_rules
from dexraflow.crm.memory import MemoryCRM
from dexraflow.engine import Context, Engine
from dexraflow.notify import ConsoleNotifier
from dexraflow.sources.memory import MemorySource
from dexraflow.storage import SqliteStorage

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)        # a fixed time: the output never changes
OWNERS = {"101": "Riley Example", "102": "Sam Sample"}
DEFAULT_RULES = Path(__file__).resolve().parents[2] / "dexraflow" / "default_rules.yaml"

# What each check looks for, in words, keyed by the check's name (see FAILURE_MODES.md).
FAILURE_MODES = {"form_no_contact": "GTM-001 form submitted, no CRM contact",
                 "no_owner": "GTM-002 contact has no owner",
                 "no_reply_remind": "GTM-003 no logged reply inside the reply window",
                 "no_reply_escalate": "GTM-004 still no logged reply after the escalation window"}


def world() -> tuple[MemoryCRM, MemorySource]:
    """Five made-up demo requests: four stuck in different places, one answered in time."""
    ago = lambda minutes: NOW - timedelta(minutes=minutes)            # noqa: E731
    crm, source = MemoryCRM(OWNERS), MemorySource()
    source.add("alex.example@example.com", ago(25))                  # the form fill never became a contact
    source.add("blake.sample@example.com", ago(50))                  # a contact, but nobody owns it
    crm.add_contact("blake.sample@example.com", ago(50))
    source.add("casey.placeholder@example.com", ago(95))             # owned, no logged reply after 60 minutes
    crm.add_contact("casey.placeholder@example.com", ago(95), owner_id="101")
    source.add("devon.demo@example.com", ago(190))                   # owned, no logged reply after 2 hours
    crm.add_contact("devon.demo@example.com", ago(190), owner_id="102")
    source.add("emery.test@example.com", ago(40))                    # answered in time: not reported
    cid = crm.add_contact("emery.test@example.com", ago(40), owner_id="101")
    crm.add_reply(cid, "call", ago(28))
    return crm, source


def detect(out=print) -> dict:
    """Run the engine once, read-only, and print each finding. Returns the engine's report."""
    crm, source = world()
    rules = load_rules(DEFAULT_RULES)                                # every action is "off": report only
    with tempfile.TemporaryDirectory() as tmp, SqliteStorage(Path(tmp) / "example.db", clock=lambda: NOW) as storage:
        engine = Engine(Context(crm, storage, ConsoleNotifier(out), rules), [source])
        report = engine.run(NOW)
    out(f"Followed {len(report['leads'])} demo requests at {NOW:%Y-%m-%d %H:%M} UTC. Every action is off, so nothing was changed.")
    for item in report["would"]:
        mode = FAILURE_MODES.get(item["check"], item["check"])
        out(f"  {item['email']:<32} {mode}")
        out(f"  {'':<32} why: {item['reason']}; Dexraflow would {item['action'].replace('_', ' ')} if this rule were on.")
    found = {w["email"] for w in report["would"]}
    quiet = [lead["email"] for lead in report["leads"] if lead["email"] not in found]
    out(f"Not reported: {', '.join(quiet) or 'nobody'} (answered in time).")
    out(f"CRM writes made: {len(crm.writes)}.")
    return report


def check(out=print) -> int:
    """The same requests through `dexraflow check`: the report a first real check prints, with
    its outcome and exit code (5: reliability failures detected)."""
    from dexraflow import monitoring
    crm, source = world()
    rules = load_rules(DEFAULT_RULES)
    with tempfile.TemporaryDirectory() as tmp, SqliteStorage(Path(tmp) / "example.db", clock=lambda: NOW) as storage:
        engine = Engine(Context(crm, storage, ConsoleNotifier(out), rules), [source])
        run = engine.run
        engine.run = lambda now=None, dry_run=False: run(NOW, dry_run=dry_run)      # the fixed time
        return monitoring.cmd_check(engine, out=out, now=lambda: NOW)


if __name__ == "__main__":
    import sys
    sys.exit(check() if "--check" in sys.argv else detect() and 0)
