"""`dexraflow demo`: the whole flow on built-in, made-up data.

No accounts, no keys, no network. An in-memory CRM, a temporary SQLite file and a
temporary rules file are created and thrown away. Every person and company below is
fictional and every address ends in example.com.
"""
from __future__ import annotations

import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import ask as asklib
from . import rulesfile
from .config import load_rules
from .crm.memory import MemoryCRM
from .engine import Context, Engine, lead_key
from .notify import ConsoleNotifier
from .providers import FakeProvider
from .scorecard import render, weekly
from .sources.memory import MemorySource
from .storage import SqliteStorage
from .suggest import find_proposals, format_proposal

OWNERS = {"101": "Riley Example", "102": "Sam Sample", "103": "Jo Placeholder"}
RULES_ON = [("rotation_owner_ids", ["101", "102", "103"]), ("fallback_owner_id", "101"),
            ("actions.create_contact", "auto"), ("actions.assign_owner", "auto"),
            ("actions.remind_owner", "auto"), ("actions.escalate", "suggest")]


def _seed_history(storage: SqliteStorage, now: datetime) -> None:
    """Three weeks of made-up history: weekdays answered quickly, weekends mostly not."""
    day0 = (now - timedelta(days=21)).replace(hour=14, minute=0, second=0, microsecond=0)
    n = 0
    for d in range(21):
        day = day0 + timedelta(days=d)
        weekend = day.weekday() >= 5
        for k in range(2 if weekend else 3):
            n += 1
            start = day + timedelta(minutes=47 * k)
            if weekend:   # only Jo Placeholder answers at the weekend
                owner, reply = ("103", 25) if k == 0 and d % 14 < 7 else (("101", "102")[k % 2], None)
            else:
                owner, reply = ("101", "102")[n % 2], (18 if n % 9 else 210)
            email = f"visitor{n:02d}@example.com"
            storage.upsert_lead({
                "lead_key": lead_key("demo", email), "account_id": "demo", "email": email, "contact_id": str(5000 + n),
                "source": "Demo request form", "submitted_at": start.isoformat(), "created_at": start.isoformat(),
                "started_at": start.isoformat(), "owner_id": owner, "owner_name": OWNERS[owner],
                "owner_assigned_at": (start + timedelta(minutes=2)).isoformat(),
                "replied_at": (start + timedelta(minutes=reply)).isoformat() if reply else None,
                "reply_kind": "email" if reply else None})


def _live_leads(crm: MemoryCRM, source: MemorySource, now: datetime) -> None:
    ago = lambda m: now - timedelta(minutes=m)   # noqa: E731
    source.add("alex.example@example.com", ago(25), firstname="Alex", lastname="Example", company="Example Co")
    source.add("blake.sample@example.com", ago(50), firstname="Blake", lastname="Sample")
    crm.add_contact("blake.sample@example.com", ago(50))
    source.add("casey.placeholder@example.com", ago(95))
    crm.add_contact("casey.placeholder@example.com", ago(95), owner_id="101")
    source.add("devon.demo@example.com", ago(190))
    crm.add_contact("devon.demo@example.com", ago(190), owner_id="102")
    source.add("emery.test@example.com", ago(40))
    cid = crm.add_contact("emery.test@example.com", ago(40), owner_id="101")
    crm.add_reply(cid, "call", ago(28))


def run_demo(out: Callable[[str], None] = print, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    tmp = Path(tempfile.mkdtemp(prefix="dexraflow-demo-"))
    try:
        return _demo(out, now, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _demo(out: Callable[[str], None], now: datetime, tmp: Path) -> int:
    def step(n: int, title: str) -> None:
        out(f"\n{'=' * 72}\n {n}. {title}\n{'=' * 72}")

    rules_path = tmp / "rules.yaml"
    rules_path.write_text((Path(__file__).parent / "default_rules.yaml").read_text())
    storage = SqliteStorage(tmp / "demo.db")
    crm, source = MemoryCRM(OWNERS), MemorySource()
    _seed_history(storage, now)
    _live_leads(crm, source, now)

    def engine() -> Engine:
        ctx = Context(crm, storage, ConsoleNotifier(out, prefix="   [slack] "), load_rules(rules_path))
        return Engine(ctx, [source])

    out("DEXRAFLOW DEMO: made-up data, no accounts, no keys, nothing leaves this machine.")
    out("Five demo requests just came in. Four of them are stuck in different places.")

    step(1, "Every write starts off: `dexraflow run` only reports")
    report = engine().run(now)
    out(f"   Followed {len(report['leads'])} demo requests. Nothing was changed.")
    for w in report["would"]:
        out(f"   would {w['action'].replace('_', ' ')} for {w['email']}: {w['reason']}")

    step(2, "Turn the rules on, then run again")
    rulesfile.apply(rules_path, [{"path": p, "to": v} for p, v in RULES_ON], by="demo", summary="turn the rules on")
    out("   rules.yaml: create_contact, assign_owner and remind_owner are 'auto'; escalate is 'suggest'.")
    e = engine()
    report = e.run(now)
    for row in report["acted"]:
        out(f"   action {row['id']} [{row['status']}] {row['email']}: {e.describe(row)}")

    step(3, "Approve the suggestion, and undo one change")
    pending = next(r for r in report["acted"] if r["status"] == "suggested")
    out(f"   $ dexraflow apply {pending['id']}")
    out(f"   action {pending['id']} is now '{e.apply(pending['id'])['status']}'")
    assigned = next(r for r in report["acted"] if r["action"] == "assign_owner")
    out(f"   $ dexraflow undo {assigned['id']}")
    out(f"   action {assigned['id']} is now '{e.undo(assigned['id'])['status']}'")
    again = engine().run(now)
    out(f"   Run again: {len(again['acted'])} new actions. Nothing is ever done twice.")

    step(4, "The scorecard")
    out("   " + render(weekly(storage, load_rules(rules_path), now, days=21, describe=e.describe)).replace("\n", "\n   "))

    step(5, "Suggest: patterns in the history, found with plain code (no AI)")
    rules = load_rules(rules_path)
    proposals = find_proposals(storage.list_leads(limit=5000), storage.list_actions(limit=5000), rules, OWNERS, rules["timezone"])
    for p in proposals:
        out("   " + format_proposal(p, OWNERS).replace("\n", "\n   "))
    if proposals:
        p = proposals[0]
        out(f"\n   $ dexraflow suggest apply {p['id']}")
        old = rules_path.read_text()
        out("   " + rulesfile.diff(old, rulesfile.render(old, p["changes"])).replace("\n", "\n   "))
        entry = rulesfile.apply(rules_path, p["changes"], by="suggest", summary=p["title"], evidence=p["evidence"])
        out(f"   Applied as change {entry['id']}. `dexraflow suggest undo` would revert it.")

    step(6, "Ask: change the rules in plain words")
    out("   (This demo uses a canned model reply. No AI key is used and nothing is sent anywhere.)")
    for request, reply in (
        ("remind reps after 30 minutes, not 60",
         {"status": "change", "message": "Reminders will go out after 30 minutes.", "changes": [{"path": "reply_window_minutes", "value": 30}]}),
        ("turn every check off",
         {"status": "change", "message": "All four actions set to off.",
          "changes": [{"path": f"actions.{a}", "value": "off"} for a in ("create_contact", "assign_owner", "remind_owner", "escalate")]}),
    ):
        out(f'\n   $ dexraflow ask "{request}"')
        provider = FakeProvider(reply)
        result = asklib.interpret(request, provider, rules_path, OWNERS, weekly(storage, load_rules(rules_path), now, days=21))
        sent = provider.calls[0]["payload"]
        out(f"   The model was sent: {', '.join(sorted(sent))} (no lead or contact data).")
        if result.status == "change":
            out("   " + asklib.before_after(result.changes, OWNERS).replace("\n", "\n   "))
            out("   Apply this change to rules.yaml? [y/N] y   (answered for you in the demo)")
            entry = rulesfile.apply(rules_path, result.changes, by="ask", summary=request)
            out(f"   Applied as change {entry['id']}. `dexraflow ask undo` would revert it.")
        else:
            out(f"   {result.message}")
            for problem in result.problems:
                out(f"     - {problem}")

    out("\nThat is the whole flow. Next: connect your own HubSpot (see the README) and run `dexraflow run`.")
    out("It will only report until you turn a rule on.")
    return 0
