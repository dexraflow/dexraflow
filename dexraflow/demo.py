"""`dexraflow demo`: the whole flow on built-in, made-up data.

No accounts, no keys, no network. An in-memory CRM, a temporary SQLite file and a
temporary rules file are created and thrown away. Every person and company below is
fictional and every address ends in example.com.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import ask as asklib
from . import rulesfile, ui
from .config import load_rules
from .crm.memory import MemoryCRM
from .engine import Context, Engine, lead_key
from .notify import ConsoleNotifier
from .providers import FakeProvider
from .scorecard import present, weekly
from .sources.memory import MemorySource
from .storage import SqliteStorage
from .suggest import find_proposals, format_proposal

# This reference time reproduces the figures shown in the README screenshots.
_DEMO_NOW = datetime(2026, 11, 28, 15, tzinfo=timezone.utc)

OWNERS = {"101": "Riley Example", "102": "Sam Sample", "103": "Jo Placeholder"}
SLACK_PREFIX = "   [slack] "
MAX_WIDTH = 100                  # wider terminals still get lines short enough to read


# ---------------------------------------------------------------- fitting the output to the terminal
def slack_text(text: str) -> str:
    """A Slack message as plain words: *bold* loses its asterisks, <link|label> becomes the
    label, <@U0123ABCD> becomes @U0123ABCD. Code in backticks stays as it is."""
    text = re.sub(r"<(?:https?://|mailto:)[^|>]*\|([^>]*)>", r"\1", text)
    text = re.sub(r"<@([A-Z0-9]+)>", r"@\1", text)
    return re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"\1", text)


class DemoSlack(ConsoleNotifier):
    """What would go to Slack, printed as plain words in the terminal."""

    def send(self, text: str, card: dict | None = None, to: str | None = None) -> bool:
        self.out(self.prefix + slack_text(text))
        return True


def terminal_width() -> int | None:
    """The width to wrap to when the output is a terminal (with or without --plain), else None:
    a file or a pipe keeps whole lines."""
    try:
        if not sys.stdout.isatty():
            return None
    except (AttributeError, ValueError):
        return None
    return min(shutil.get_terminal_size((80, 24)).columns, MAX_WIDTH)


def wrap_line(line: str, width: int) -> list[str]:
    """`line` in pieces shorter than `width` (one column short, so the terminal never wraps it
    itself). A piece after the first is indented under the text: under the message for a
    [slack] line, two more spaces than the line's own indent otherwise."""
    visible = ui.strip(line)
    if len(visible) < width:
        return [line]
    indent = len(visible) - len(visible.lstrip(" "))
    hang = len(SLACK_PREFIX) if visible.startswith(SLACK_PREFIX) else indent + 2
    return textwrap.wrap(visible, width - 1, subsequent_indent=" " * min(hang, width // 2),
                         break_long_words=True, break_on_hyphens=False) or [""]


def fitted(out: Callable[[str], None], width: int | None) -> Callable[[str], None]:
    if not width:
        return out

    def write(text: str = "") -> None:
        for line in str(text).split("\n"):
            for piece in wrap_line(line, width):
                out(piece)
    return write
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


def _audit_world(now: datetime) -> tuple[MemoryCRM, MemorySource]:
    """Ninety days of made-up demo requests, some of them lost in the usual places."""
    crm, source = MemoryCRM(OWNERS), MemorySource()
    for i in range(36):
        at = (now - timedelta(days=3 + i * 2.4)).replace(minute=(7 * i) % 60, second=0, microsecond=0)
        email, kind = f"prospect{i:02d}@example.com", i % 12
        source.add(email, at, source="Contact sales form" if i % 3 == 0 else "Demo request form")
        if kind == 0:
            continue                                                    # never reached the CRM
        owner = None if kind == 1 else ("101", "102", "103")[i % 3]
        cid = crm.add_contact(email, at + timedelta(seconds=20), owner_id=owner)
        if kind == 1 and i > 12:
            crm.add_reply(cid, "call", at + timedelta(hours=6))         # nobody owned it, but someone called
        elif kind == 3:
            crm.add_deal(cid, at + timedelta(days=9))                   # no logged reply, yet a deal exists
        elif kind == 4:
            crm.contacts[cid]["owner_assigned_at"] = at + timedelta(hours=30)
            crm.add_reply(cid, "email", at + timedelta(hours=32))
        elif kind == 5:
            crm.add_reply(cid, "email", at + timedelta(hours=5))
        elif kind > 5:
            crm.add_reply(cid, "email", at + timedelta(minutes=20))
        if i == 7:
            source.add(email, at + timedelta(days=1), source="Demo request form")   # the same person asked twice
    source.add("qa.tester@example.com", now - timedelta(days=10))
    return crm, source


# ---------------------------------------------------------------- pacing, for a terminal and a screen recording
HEADER = "\n" + "=" * 72
COMMAND = re.compile(r"^(\s*)\$ (dexraflow .*)$")
STEP_LINE = re.compile(r"^\s+(would |action \d+ )")


def should_pace(no_delay: bool = False) -> bool:
    """Pace the demo only in an interactive terminal: never for a pipe or a file, with --plain,
    with --no-delay, or when DEXRAFLOW_NO_DELAY is set."""
    if no_delay or os.environ.get("DEXRAFLOW_NO_DELAY") or not ui.on_terminal():
        return False
    try:
        return sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def _stdout_write(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


class Pacer:
    """Prints what the demo says, with pauses that make it read like the product at work:
    a pause after each section header, a short one before each would/action line, a longer one
    before each [slack] message (a message arriving), and `$ dexraflow ...` commands typed out
    a character at a time. The text is exactly what an unpaced demo prints. `sleep` is the one
    delay function, so the tests replace it and never wait."""
    AFTER_HEADER, BEFORE_LINE, BEFORE_MESSAGE, PER_KEY, AFTER_COMMAND = 1.0, 0.3, 0.8, 0.025, 0.4

    def __init__(self, out: Callable[[str], None], sleep: Callable[[float], None] = time.sleep,
                 write: Callable[[str], None] = _stdout_write):
        self.out, self.sleep, self.write = out, sleep, write
        self.mid_line = False                 # a command is half typed: Ctrl-C then ends the line first

    def __call__(self, text: str = "") -> None:
        text = str(text)
        if text.startswith(HEADER):
            self.out(text)
            self.sleep(self.AFTER_HEADER)
            return
        lead = text[:len(text) - len(text.lstrip("\n"))]
        command = COMMAND.match(text[len(lead):])
        if command:
            for _ in lead:
                self.out("")
            self.type(command.group(1) + "$ ", command.group(2))
            return
        if text.startswith(SLACK_PREFIX):
            self.sleep(self.BEFORE_MESSAGE)
        elif STEP_LINE.match(text):
            self.sleep(self.BEFORE_LINE)
        self.out(text)

    def type(self, prompt: str, command: str) -> None:
        self.write(prompt)
        self.mid_line = True
        for ch in command:
            self.sleep(self.PER_KEY)
            self.write(ch)
        self.write("\n")
        self.mid_line = False
        self.sleep(self.AFTER_COMMAND)


def run_demo(out: Callable[[str], None] = print, now: datetime | None = None, short: bool = False,
             width: int | None = None, pace: bool = False, sleep: Callable[[float], None] = time.sleep,
             write: Callable[[str], None] = _stdout_write) -> int:
    """`short` stops after step 3 (report, act, approve and undo): the part the README recording shows.
    `now`: reference time for the synthetic data, defaulting to a fixed UTC time.
    `width`: wrap every line to fit a terminal that many columns wide (None: whole lines).
    `pace`: unfold step by step (see Pacer); `sleep` and `write` are for the tests."""
    now = _DEMO_NOW if now is None else now
    out = fitted(out, width)
    pacer = Pacer(out, sleep, write) if pace else None
    tmp = Path(tempfile.mkdtemp(prefix="dexraflow-demo-"))
    try:
        return _demo(pacer or out, now, tmp, short)
    except KeyboardInterrupt:
        if pacer and pacer.mid_line:
            write("\n")                       # end the half-typed command before "Stopped."
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _demo(out: Callable[[str], None], now: datetime, tmp: Path, short: bool = False) -> int:
    rules_path = tmp / "rules.yaml"
    rules_path.write_text((Path(__file__).parent / "default_rules.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    # New actions must fall inside the same scorecard window as the seeded data.
    with SqliteStorage(tmp / "demo.db", clock=lambda: now) as storage:
        return _demo_steps(out, now, tmp, rules_path, storage, short)


def _demo_steps(out: Callable[[str], None], now: datetime, tmp: Path, rules_path: Path,
                storage: SqliteStorage, short: bool = False) -> int:
    def step(n: int, title: str) -> None:
        out(f"\n{'=' * 72}\n {n}. {title}\n{'=' * 72}")

    crm, source = MemoryCRM(OWNERS), MemorySource()
    _seed_history(storage, now)
    _live_leads(crm, source, now)

    def engine() -> Engine:
        ctx = Context(crm, storage, DemoSlack(out, prefix=SLACK_PREFIX), load_rules(rules_path))
        return Engine(ctx, [source])

    steps = ["1. Every write starts off: a run only reports", "2. Turn the rules on, then run again",
             "3. Approve a suggestion, and undo one change"]
    if not short:
        steps += ["4. The scorecard", "5. Suggest: patterns in the history, with plain code", "6. Ask: change the rules in plain words",
                  "7. Look-back audit: what was lost before Dexraflow was installed"]
    for line in ui.result("A walk-through on made-up data: five new demo requests, four of them stuck.", ui.INFO,
                          ["  Dexraflow demo: made-up data, no accounts, no keys, nothing leaves this machine.",
                           "  Five demo requests just came in. Four of them are stuck in different places.", ""]
                          + [f"  {s}" for s in steps], summary_title="What you will see"):
        out(line)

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

    if short:
        out("\nThat is the short version. `dexraflow demo` goes on to the scorecard, the suggestions, `ask` and the look-back audit.")
        out(ui.next_line("dexraflow demo", "the whole walk-through"))
        return 0

    step(4, "The scorecard")
    card = weekly(storage, load_rules(rules_path), now, days=21, describe=e.describe)
    live = len(report["leads"])
    out(f"   The scorecard covers the last 21 days, so it counts more than the {live} requests above: it also includes")
    out(f"   {card['received'] - live} older sample requests that were already in the history ({card['received'] - live} + {live} = {card['received']}).")
    out("")
    out("   " + present(card, with_next=False).replace("\n", "\n   "))

    step(5, "Suggest: patterns in the history, found with plain code (no AI)")
    rules = load_rules(rules_path)
    proposals = find_proposals(storage.list_leads(limit=5000), storage.list_actions(limit=5000), rules, OWNERS, rules["timezone"])
    for p in proposals:
        out("   " + format_proposal(p, OWNERS).replace("\n", "\n   "))
    ready = [p for p in proposals if p["changes"]]      # one that leaves the owner open needs the user's pick
    if ready:
        p = ready[0]
        out(f"\n   $ dexraflow suggest apply {p['id']}")
        old = rules_path.read_text(encoding="utf-8")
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

    step(7, "Look-back audit: what was lost before Dexraflow was installed (read-only)")
    out("   $ dexraflow audit --days 90")
    from . import audit, audit_report
    old_crm, old_source = _audit_world(now)
    old_rules = {**load_rules(rules_path), "audit": {"exclude_emails": ["qa.tester@example.com"]}}
    with SqliteStorage(tmp / "audit.db", clock=lambda: now) as audit_storage:
        result = audit.run_audit(old_crm, [old_source], audit_storage, old_rules, days=90, now=now,
                                 progress=lambda line: out("   " + line))
    out("\n   " + audit_report.render(result, with_next=False).replace("\n", "\n   "))
    out(f"\n   The audit made {len(old_crm.writes)} changes to the CRM and sent nothing.")

    out("\nThat is the whole flow. Connect your own HubSpot next: it only reports until you turn a rule on.")
    out(ui.next_line("dexraflow", "with no arguments, it sets up your HubSpot connection in about two minutes"))
    return 0
