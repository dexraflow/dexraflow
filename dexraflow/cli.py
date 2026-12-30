"""The `dexraflow` command.

  dexraflow                      the home screen: a menu of the commands below (the setup wizard on first run)
  dexraflow init                 set up this folder: rules.yaml (every action off), then connect HubSpot
  dexraflow connect hubspot      the guided HubSpot setup: permissions explained, key checked, forms picked
  dexraflow check [--json]       find stuck demo requests now; read-only
  dexraflow report [--all]       the problems found by the last checks (no network)
  dexraflow status               is monitoring working? last check, last success, stale or failing
  dexraflow monitor [--every N]  check every N minutes until stopped (--once: one round, for cron)
  dexraflow demo [--short]       the whole flow on built-in made-up data (no accounts, no keys); in a
                                 terminal it unfolds step by step, --no-delay prints it at once
  dexraflow doctor [--send-test] check the setup: settings, keys, scopes, Slack, storage, clock
  dexraflow run [--dry-run]      follow demo requests and act on the stuck ones
  dexraflow apply <id>           do a suggested (or blocked) action
  dexraflow undo <id>            put back the previous owner
  dexraflow scorecard            what happened over the last days
  dexraflow audit [--days 90]    look back: what was lost before Dexraflow (read-only)
  dexraflow suggest              rule changes proposed from your history (no AI)
  dexraflow ask "<request>"      change the rules in plain words
  dexraflow suggest undo [n]     undo the last change to rules.yaml, or change n, whatever made it
                                 (suggest, ask or owners pick; `ask undo [n]` is the same;
                                 `suggest history` lists the changes)
  dexraflow connector list       connectors and their status
  dexraflow connector new <name> --type crm|source|notifier
  dexraflow connector check <name>
  dexraflow owners               the CRM's owners: name, ID and whether active (read-only)
  dexraflow owners pick          choose who gets new demo requests (writes rules.yaml, after asking)
  dexraflow recovery <action>    repair the HubSpot side of an n8n workflow that stopped half-way, after your
                                 approval: demo, validate, inspect, detect, plan, show, approve, reject,
                                 cancel, apply, status, history, report, purge
  dexraflow report-bug           a summary that is safe to paste into an issue
  dexraflow rules init           write the default rules.yaml to this folder (never overwrites one)

Add --debug to any command to see the technical details of an error (secrets stay masked),
--plain for plain text without colour, and --mask to hide the middle of email addresses.
--no-banner leaves out the welcome banner of the home screen.

Every action is "off" until rules.yaml turns it on, so `run` only reports at first.

Exit codes: 0 done; 1 an error, or a failed setup check; 2 `ask` has no AI key;
3 a run finished but skipped items because something outside failed.
`dexraflow check`: 0 no reliability failures detected; 5 failures detected; 4 not enough data
to verify anything; 3 partly failed; 1 the check failed. `dexraflow recovery` uses 5 and 4 the same way. `dexraflow status`: 0 only when
monitoring is working.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from . import __version__
from . import ask as asklib
from . import errors, logs, ui
from . import rules_schema as schema
from . import rulesfile
from .config import db_path, init_rules, load_rules, no_rules, rules_path
from .crm import get_crm
from .engine import ActionError, Context, Engine
from .lock import RunLock
from .notify import get_notifier
from .providers import MissingKey, Provider, ProviderError, get_provider
from .scorecard import present, weekly, write_html as write_scorecard_html
from .sources import get_sources
from .storage import Storage, open_storage
from .suggest import find_proposals, format_proposal, with_owner
from .util import load_dotenv, utcnow

Out = Callable[[str], None]
EXIT_SKIPPED = 3      # a run finished, but left items out because something outside failed
EXIT_USAGE = 2        # a flag was wrong: nothing was read or changed
SINCE_MAX_DAYS = 365  # the same limit as lookback_days


def build_engine() -> Engine:
    rules = load_rules()
    ctx = Context(get_crm(os.environ.get("DEXRAFLOW_CRM") or "hubspot"), open_storage(), get_notifier(), rules)
    return Engine(ctx, get_sources(rules.get("sources") or []), checks=enabled_checks(rules))


def enabled_checks(rules: dict) -> list:
    """Every check except those turned off under `checks:` in rules.yaml."""
    from . import checks as checks_pkg
    off = {name for name, on in (rules.get("checks") or {}).items() if on is False}
    return [c for c in checks_pkg.all_checks() if c.name not in off]


# ---------------------------------------------------------------- run / apply / undo
def waiting_on_people(report: dict) -> list[dict]:
    """One entry per request that is still stuck but has nothing new to do: the latest check."""
    latest: dict[str, dict] = {}
    for w in report.get("waiting") or []:
        latest[w["lead_key"]] = w
    return list(latest.values())


def waiting_line(w: dict) -> str:
    """Why a request is still stuck although this run had nothing new to do, and what is next."""
    what, rid, note = w["action"].replace("_", " "), w["id"], (w.get("note") or "").rstrip(".")
    head = f"  {w['email']}: {w['reason']}"
    if w["status"] == "undone":
        return (f"{head}. Undone by you{', no owner' if w['check'] == 'no_owner' else ''} (action {rid}); "
                "Dexraflow does not try it again.")
    if w["status"] == "suggested":
        return f"{head}. {what.capitalize()} waits for your approval: dexraflow apply {rid}"
    if w["status"] == "applied":
        return f"{head}. Already done ({what}, action {rid}); it is up to a person now."
    if w["status"] == "refused":
        return f"{head}. The write guard refused to {what} (action {rid}): the account is not in ALLOWED_WRITE_PORTALS."
    return f"{head}. Action {rid} ({what}) is {w['status']}" + (f": {note}." if note else ".")


def _run_verdict(report: dict, dry_run: bool) -> tuple[str, str]:
    acted, would = report["acted"], report["would"]
    items, attention = report.get("skipped_items") or [], report.get("attention") or []
    stuck = len({r["email"] for r in [*acted, *would]})
    n = len(report["leads"])
    if items:
        return (f"The run finished, but {ui.plural(len(items), 'item')} {'was' if len(items) == 1 else 'were'} skipped "
                "because a service failed; nothing was half-changed."), ui.WARN
    if attention:
        return f"{ui.plural(len(attention), 'action')} from an earlier run {'needs' if len(attention) == 1 else 'need'} a look.", ui.WARN
    if acted:
        done = sum(1 for r in acted if r["status"] == "applied")
        waiting = sum(1 for r in acted if r["status"] == "suggested")
        touched = len({r["email"] for r in acted})
        on = f"{touched} of {ui.plural(stuck, 'stuck request')}" if touched < stuck else ui.plural(stuck, "stuck request")
        text = (f"Dexraflow acted on {on}: {ui.plural(done, 'action')} done"
                + (f", {waiting} waiting for your approval." if waiting else "."))
        return text, ui.WARN if waiting or touched < stuck else ui.GOOD
    if would:
        are = f"{ui.plural(stuck, 'request')} {'is' if stuck == 1 else 'are'} stuck"
        if dry_run and any(w["mode"] != "off" for w in would):
            return f"Dry run: {are}; nothing was changed, logged or posted.", ui.WARN
        return f"{are.capitalize()}; nothing was changed because the rules for {'it' if stuck == 1 else 'them'} are off.", ui.WARN
    people = waiting_on_people(report)
    if people:
        return (f"Nothing new to do. {ui.plural(len(people), 'request')} still {'waits' if len(people) == 1 else 'wait'} "
                "on a person."), ui.WARN
    if not n:
        return f"No demo requests in the last {report.get('days') or 'few'} days.", ui.WARN
    return f"Nothing is stuck: {'the one request is' if n == 1 else f'all {n} requests are'} on track.", ui.GOOD


def _run_next(report: dict, dry_run: bool) -> tuple[str, str]:
    waiting = [r for r in report["acted"] if r["status"] == "suggested"]
    attention = report.get("attention") or []
    if attention:
        row = attention[0]
        force = row.get("uncertain") or row["status"] == "applying"
        return f"dexraflow apply {row['id']}" + (" --force" if force else ""), "after looking at the record" if force else "try it again"
    waiting += [w for w in waiting_on_people(report) if w["status"] == "suggested"]
    if waiting:
        return f"dexraflow apply {waiting[0]['id']}", "approve the action that is waiting"
    if report.get("skipped_items"):
        return "dexraflow doctor", "check the connection; the next run picks the skipped items up"
    if any(w["mode"] == "off" for w in report["would"]):
        return "dexraflow run --dry-run", "after setting one rule in rules.yaml to suggest, to see what it would do"
    if report["would"] and dry_run:
        return "dexraflow run", "do it for real"
    return "dexraflow scorecard", "see how requests did over the last days"


class SinceError(ValueError):
    """A `--since` date that a run cannot use; the message says why."""


def since_start(text: str, rules: dict, now: datetime) -> datetime:
    """The start of the day `text` (YYYY-MM-DD) in the time zone from rules.yaml.

    Refuses a date that is not a real date, one after today there, and one more than
    SINCE_MAX_DAYS days before today (the limit `lookback_days` has)."""
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(rules.get("timezone") or "UTC")
    try:
        day = date.fromisoformat(text)
    except ValueError:
        raise SinceError(f"--since {text!r} is not a date: write it as YYYY-MM-DD, for example 2026-12-01.") from None
    today = now.astimezone(zone).date()
    if day > today:
        raise SinceError(f"--since {day} is in the future: today is {today} ({zone.key}).")
    if (today - day).days > SINCE_MAX_DAYS:
        raise SinceError(f"--since {day} is more than {SINCE_MAX_DAYS} days ago: the earliest date is "
                         f"{today - timedelta(days=SINCE_MAX_DAYS)}, the same limit as lookback_days.")
    return datetime.combine(day, datetime.min.time(), zone)


def period_text(rules: dict, since: datetime | None) -> str:
    """The period a run followed, for its report."""
    if since is None:
        return f"from the last {rules['lookback_days']} days"
    return f"since {since.date()} ({since.tzinfo.key}, set with --since)"


def cmd_run(engine: Engine, dry_run: bool, out: Out = print, record: bool = False,
            since: datetime | None = None) -> int:
    if record:              # stored with its outcome, so `dexraflow status` sees runs started by cron too
        from . import monitoring
        done = monitoring.execute(engine, "run", dry_run=dry_run)
        if done["error"] is not None:
            raise done["error"]
        report = done["report"]
    elif since is not None:
        report = engine.run(dry_run=dry_run, since=since)
    else:
        report = engine.run(dry_run=dry_run)
    report.setdefault("days", engine.ctx.rules["lookback_days"] if since is None
                      else ((getattr(engine, "ran_at", None) or utcnow()) - since).days + 1)
    if "promises" not in report:         # the declared promises, from the requests this run followed (#36)
        report["promises"] = engine.check_promises(report["leads"], getattr(engine, "ran_at", None) or utcnow(), dry_run)
    acted, would = report["acted"], report["would"]
    items, attention = report.get("skipped_items") or [], report.get("attention") or []
    summary = [f"  Followed {ui.plural(len(report['leads']), 'demo request')} {period_text(engine.ctx.rules, since)}.",
               f"  {'Stuck':<26} {len({r['email'] for r in [*acted, *would, *(report.get('waiting') or [])]})}",
               f"  {'Done by this run':<26} {sum(1 for r in acted if r['status'] == 'applied')}",
               f"  {'Waiting for your approval':<26} {sum(1 for r in acted if r['status'] == 'suggested')}",
               f"  {'Would do (not done)':<26} {sum(1 for w in would if w['mode'] != 'off')}"]
    off = sum(1 for w in would if w["mode"] == "off")
    if off:
        summary.append(f"  {'Off in rules.yaml':<26} {off}")
    people = waiting_on_people(report)
    if people:
        summary.append(f"  {'Still waiting on a person':<26} {len(people)}")
    if items:
        summary.append(f"  {'Skipped, picked up later':<26} {len(items)}")
    follow = []
    for row in attention:
        how = f"dexraflow apply {row['id']}" + ("" if not (row.get("uncertain") or row["status"] == "applying") else " --force (after looking at the record)")
        follow.append(f"  action {row['id']} needs a look [{row['status']}] {row['email']}: {row.get('note') or 'it was interrupted'} Try again with: {how}")
    follow += [f"  action {r['id']} waits for your approval, {r['email']}: {engine.describe(r)}   ->  dexraflow apply {r['id']}"
               for r in acted if r["status"] == "suggested"]
    follow += [waiting_line(w) for w in people]
    details: list[str] = []
    for s in report["skipped"]:
        details.append(f"  skipped the check {s['check']} ({s['action'].replace('_', ' ')}): {s['reason']}")
    for row in acted:
        details.append(f"  action {row['id']} [{row['status']}] {row['email']}: {engine.describe(row)}")
    for w in would:
        why = "dry run" if dry_run and w["mode"] != "off" else "this rule is off"
        details.append(f"  would {w['action'].replace('_', ' ')} for {w['email']}: {w['reason']} ({why})")
    for owner, why in sorted((report.get("owners_passed_over") or {}).items()):
        what = "is deactivated in the CRM" if why == "deactivated" else "is no longer in the CRM"
        details.append(f"  passed over: {engine.ctx.owner_name(owner)} ({owner}) {what}, so no lead is given to them. "
                       "`dexraflow owners pick` updates the list.")
    if report.get("backfilled"):
        details.append(f"  left alone: {ui.plural(report['backfilled'], 'older request')} recorded by the look-back audit. "
                       "They are in the audit report, and Dexraflow does not act on them.")
    if not acted and not would and not people:
        details.append("  Nothing is stuck.")
    if report.get("promises"):
        from . import promise_run
        details.append("Promises (what each connected tool should do next, checked from this run's requests):")
        details += promise_run.lines(report["promises"])
    if report.get("resent"):
        details.append(f"  Sent {ui.plural(report['resent'], 'message')} that an earlier run could not deliver.")
    if items:
        details.append(f"Skipped {ui.plural(len(items), 'item')} because something outside failed. Nothing was half-changed; "
                       "the next run picks them up:")
        for i in items:
            details.append(f"  {i['kind']} {i['name']}: {i['reason']} [{i['code']}, {i['type']}] See {errors.TROUBLESHOOTING}#{i['code'].lower()}")
    if any(w["mode"] == "off" for w in would):
        details.append(("The rules that are off changed nothing. " if acted else "Nothing was changed. ")
                       + "Turn a rule on in rules.yaml (or with `dexraflow ask`) to let Dexraflow act.")
    elif dry_run:
        details.append("Dry run: nothing was changed, logged or posted.")
    if items:
        details.append(f"The run finished with skipped items (exit code {EXIT_SKIPPED}).")
    text, tone = _run_verdict(report, dry_run)
    command, why = _run_next(report, dry_run)
    for line in ui.result(text, tone, summary, follow=("Worth following up", follow), details=details,
                          next_command=command, next_why=why):
        out(line)
    return EXIT_SKIPPED if items else 0


def cmd_action(engine: Engine, verb: str, action_id: str, out: Out = print, force: bool = False) -> int:
    try:
        row = engine.apply(action_id, force=force) if verb == "apply" else engine.undo(action_id)
    except ActionError as e:
        out(f"Not done: {e}")
        return 1
    out(f"Action {row['id']} is now '{row['status']}': {engine.describe(row)}")
    return 0 if row["status"] in ("applied", "undone", "skipped") else 1


# ---------------------------------------------------------------- audit
def audit_files() -> tuple[Path, Path]:
    """(marker written once an audit has run or been offered, state file of a running audit)."""
    base = str(db_path())
    return Path(base + ".audit"), Path(base + ".audit-state.json")


def cmd_audit(crm: Any, sources: list, storage: Storage, rules: dict, *, days: int = 90, html: str | None = None,
              csv: str | None = None, summary: bool = False, fresh: bool = False, exclude_domain: list[str] | None = None,
              deal_rate: str | None = None, deal_value: float | None = None, save: bool = True,
              state_path: Path | None = None, details: bool = False, out: Out = print) -> int:
    from . import audit, audit_report
    progress = ui.Progress(out)
    try:
        rate = audit.parse_rate(deal_rate)
        audit.value_estimate({"totals": {"trace": {"lost": 0}}}, rate, deal_value)      # refuse a half-given estimate before reading
        out(f"Look-back audit of the last {audit.check_days(days)} days, read-only: nothing is changed in your tools; "
            + ("a local history file is kept." if save else "nothing is stored on this machine either."))
        result = audit.run_audit(crm, sources, storage, rules, days=days, state_path=state_path, fresh=fresh,
                                 extra_domains=exclude_domain, save=save, progress=progress)
        estimate = audit.value_estimate(result, rate, deal_value)
    except audit.AuditError as e:
        progress.clear()
        out(f"dexraflow: {e}")
        return 1
    except KeyboardInterrupt:
        progress.clear()
        out("Stopped. You can run the same command again; it continues where it stopped.")
        return 130
    progress.clear()
    out("")
    out(audit_report.render(result, estimate, names=not summary, with_next=False, details=details))
    if html:
        audit_report.write_html(result, html, estimate)
        out(f"\nWrote {html}. It contains contact data: keep it on your machine.")
    if csv:
        n = audit_report.write_csv(result, csv)
        out(f"{'' if html else chr(10)}Wrote {csv} with {ui.plural(n, 'request')} to follow up. "
            "It contains contact data: keep it on your machine.")
    command, why = audit_report.next_step(result, names=not summary, csv_written=bool(csv))
    out("")
    out(ui.next_line(command, why))
    return 0


def offer_audit(engine: Engine | Callable[[], Engine], ask: Callable[[str], str] = input, interactive: bool | None = None, out: Out = print) -> None:
    """Once, on the first run of a new install: offer the look-back audit."""
    marker, state = audit_files()
    if marker.exists():
        return
    marker.write_text(utcnow().isoformat() + "\n", encoding="utf-8")
    if interactive is None:
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if not interactive:
        out("Tip: `dexraflow audit` looks back over the last 90 days and shows what was lost. It is read-only.")
        return
    try:
        answer = ask("Look back over the last 90 days? Read-only. [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() in ("y", "yes"):
        engine = engine() if callable(engine) else engine
        cmd_audit(engine.ctx.crm, engine.sources, engine.ctx.storage, engine.ctx.rules, state_path=state, out=out)
        out("")
    else:
        out("Skipped. You can run it any time with: dexraflow audit")


# ---------------------------------------------------------------- undoing a rules change
def undo_rules(path: Path, arg: str | None, out: Out = print) -> int:
    """`dexraflow suggest undo [n]` and `dexraflow ask undo [n]`: the same thing. Every change to
    rules.yaml, whether suggest, ask or owners pick made it, is in one history; this undoes the
    last one, or change n (`dexraflow suggest history` lists them)."""
    try:
        e = rulesfile.undo(path, int(arg) if arg else None)
    except ValueError:
        out(f"Not undone: {arg!r} is not a change number. `dexraflow suggest history` lists them.")
        return 1
    except rulesfile.RulesFileError as err:
        out(f"Not undone: {err}")
        return 1
    out(f"Undone change {e['undo_of']}: {e['summary'].split(': ', 1)[-1]}")
    return 0


# ---------------------------------------------------------------- suggest
def cmd_suggest(argv: list[str], storage: Storage, owners: dict[str, str], path: Path, out: Out = print,
                confirm: Callable[[str], str] = input) -> int:
    command, arg = (argv[0] if argv else "list"), (argv[1] if len(argv) > 1 else None)
    if command not in ("list", "apply", "undo", "history"):
        out("Use: dexraflow suggest [list | apply <id> [owner] | undo [n] | history]")
        return 1
    if command == "history":
        entries = rulesfile.history(path)
        for e in entries:
            out(f"{e['id']:>3}  {e['at'][:16].replace('T', ' ')}  {e['by']:8}  {e['summary']}")
        if not entries:
            out("No rule change has been applied yet.")
        return 0
    if command == "undo":
        return undo_rules(path, arg, out)
    rules = load_rules(path)
    since = (utcnow() - timedelta(days=28)).isoformat()
    found = find_proposals(storage.list_leads(since=since, limit=5000), storage.list_actions(limit=5000, since=since),
                           rules, owners, rules.get("timezone") or "UTC")
    if command == "list":
        for p in found:
            out(format_proposal(p, owners) + "\n")
        out("Apply one with: dexraflow suggest apply <id>" if found else
            "No proposals. Either the history is too short (a pattern needs at least 5 leads) or nothing stands out.")
        return 0
    p = next((x for x in found if x["id"] == arg), None)
    if not p:
        out(f"No proposal with id {arg!r}. Run `dexraflow suggest` to see the current ones.")
        return 1
    if p.get("pick"):                 # the proposal left the owner open: the user names one
        wanted = " ".join(argv[2:]).strip()
        chosen = wanted if wanted in owners else next((oid for oid, n in owners.items() if n.lower() == wanted.lower()), None)
        if not chosen:
            out(format_proposal(p, owners) + "\n")
            out(f"'{wanted}' is not one of your reps." if wanted else "This proposal leaves the rep to you.")
            out(f"Run: dexraflow suggest apply {p['id']} <owner>, with one of: "
                + ", ".join(f"{n} ({oid})" for oid, n in sorted(owners.items(), key=lambda kv: kv[1])))
            return 1
        p = with_owner(p, chosen)
    known = set(owners) | set(rules.get("rotation_owner_ids") or []) | {rules[k] for k in schema.OWNERS if rules.get(k)}
    problems = schema.validate(p["changes"], rules, known) or schema.risks(rules, schema.apply_changes(rules, p["changes"]), len(known))
    if problems:
        out("Not applied:\n  " + "\n  ".join(problems))
        return 1
    old = path.read_text(encoding="utf-8-sig")
    out(format_proposal(p, owners) + "\n\n" + rulesfile.diff(old, rulesfile.render(old, p["changes"])) + "\n")
    try:                     # every change to rules.yaml is shown first and written only on a yes
        answer = confirm("Apply this change to rules.yaml? [y/N] ")
    except (EOFError, OSError):
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        out("Not applied. rules.yaml is unchanged.")
        return 1
    entry = rulesfile.apply(path, p["changes"], by="suggest", summary=p["title"], evidence=p["evidence"])
    out(f"Applied as change {entry['id']}. Undo with: dexraflow suggest undo {entry['id']}")
    return 0


# ---------------------------------------------------------------- ask
def cmd_ask(words: list[str], *, provider_factory: Callable[[], Provider], owners: dict[str, str], path: Path,
            scorecard: dict | None = None, confirm: Callable[[str], str] = input, out: Out = print) -> int:
    if not words:
        out('Use: dexraflow ask "<request in plain words>"   or   dexraflow ask undo [n]')
        return 1
    if words[0] == "undo" and len(words) <= 2:
        return undo_rules(path, words[1] if len(words) == 2 else None, out)
    request = " ".join(words)
    try:
        result = asklib.interpret(request, provider_factory(), path, owners, scorecard)
    except MissingKey as e:
        out(str(e))
        out(f"[{e.code}] More: {errors.TROUBLESHOOTING}#{e.code.lower()}")
        return 2
    except ProviderError as e:
        out("Nothing was changed.\n" + errors.explain(e).text())
        return 1
    except asklib.AskError as e:
        out(f"Nothing was changed. {e}")
        return 1
    if result.status != "change":
        out(result.message)
        for p in result.problems:
            out(f"  - {p}")
        return 1
    if result.message:
        out(result.message + "\n")
    out("This is the change:\n" + asklib.before_after(result.changes, owners) + "\n\n" + result.diff + "\n")
    try:
        answer = confirm("Apply this change to rules.yaml? [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        out("Not applied. rules.yaml is unchanged.")
        return 1
    entry = rulesfile.apply(path, result.changes, by="ask", summary=request[:160])
    out(f"Applied as change {entry['id']}. Undo with: dexraflow ask undo")
    return 0


# ---------------------------------------------------------------- rules init
def cmd_owners(action: str = "list", *, crm: Any = None, ask: Callable[[str], str] = input, out: Out = print) -> int:
    """`dexraflow owners`: the CRM's owners with name, ID and whether active (read-only).
    `dexraflow owners pick`: choose who gets new demo requests and write rotation_owner_ids."""
    from . import owners as owners_mod
    from .crm.base import CRMError
    import yaml
    from .util import read_text
    try:
        crm = crm or get_crm(os.environ.get("DEXRAFLOW_CRM") or "hubspot")
    except CRMError:
        out(ui.verdict(owners_mod.NOT_CONNECTED, ui.BAD))
        return 1
    path = rules_path()
    if action == "pick":
        return owners_mod.pick_and_write(crm, path, ask=ask, out=out)
    try:
        found = owners_mod.read(crm)
    except owners_mod.OwnersError as e:
        out(ui.verdict(str(e), ui.BAD))
        return 1
    data = (yaml.safe_load(read_text(path)) or {}) if path.exists() else {}
    rotation = [str(x) for x in (data.get("rotation_owner_ids") or [])] if isinstance(data, dict) else []
    active = sum(1 for o in found if o.active)
    out(ui.verdict(f"{ui.plural(len(found), 'owner')} in {crm.name}: {active} active, {len(found) - active} deactivated.",
                   ui.GOOD if found else ui.WARN))
    out("")
    slack = {str(k): str(v) for k, v in (data.get("slack_user_ids") or {}).items()} if isinstance(data, dict) else {}
    for line in owners_mod.table(found, rotation, slack):
        out(line)
    gone = [o for o in rotation if o not in {x.id for x in found if x.active}]
    if gone:
        out("")
        out(ui.paint(f"rotation_owner_ids lists {', '.join(gone)}, who {'is' if len(gone) == 1 else 'are'} not active, "
                     "so a run passes over them.", ui.WARN))
    out("")
    out(ui.next_line("dexraflow owners pick", "choose who gets new demo requests"))
    return 0


def cmd_rules_init(out: Out = print) -> int:
    """`dexraflow rules init`: write the packaged default rules.yaml to the current folder."""
    try:
        target = init_rules()
    except FileExistsError:
        out("rules.yaml is already here, so it was left as it is. Nothing was written.")
        return 1
    out(f"Wrote {target.name} to this folder. Every action in it is off, so a run only reports until you turn one on.")
    out(ui.next_line("dexraflow doctor", "after listing your demo forms under hubspot_form_ids and setting timezone"))
    return 0


# ---------------------------------------------------------------- entry point
def start_run(dry_run: bool, out: Out = print, since: str | None = None) -> int:
    """`dexraflow run`: the setup checks first, then the list of limits, then the run itself.
    `--since` (with `--dry-run` only) replaces lookback_days for this run, and is checked
    before anything is read."""
    from . import doctor
    start = None
    if since is not None:
        if not dry_run:
            out("--since works only with --dry-run: a real run on older requests could act on them, or mark "
                "open problems as resolved. Nothing was read or changed. Try: dexraflow run --dry-run --since "
                + since)
            return EXIT_USAGE
        try:
            start = since_start(since, load_rules(), utcnow())
        except SinceError as e:
            out(f"{e} Nothing was read or changed.")
            return EXIT_USAGE
    facts = doctor.examine(ai_probe=None)
    if facts.failed:
        for text in doctor.render(facts, only_failures=True):
            out(text)
        out("Stopped before reading or changing anything. `dexraflow doctor` shows the full check.")
        for line in facts.failed:
            logs.record_error(line.code or "DX901", errors.CATALOG.get(line.code or "DX901")[0], "run")
        return 1
    found = doctor.limits(facts)
    if found:
        out("Before this run, so you know what will not happen:")
        for text in found:
            out(f"  - {text}")
    engine = build_engine()
    offer_audit(engine, out=out)             # once, on a new install, after the setup checks pass
    if dry_run:
        return cmd_run(engine, True, out, since=start)
    with RunLock(engine.ctx.storage.lock_path()):
        return cmd_run(engine, False, out, record=True)


def start_check(as_json: bool = False, out: Out = print) -> int:
    """`dexraflow check`: the setup checks first (so a wrong key is a failed check, not a quiet
    one), then a read-only check of every demo request."""
    from . import doctor, health, monitoring
    facts = doctor.examine(ai_probe=None)
    if facts.failed:
        if not as_json:
            for text in doctor.render(facts, only_failures=True):
                out(text)
            out("The check did not run, so nothing was verified. `dexraflow doctor` shows the full setup check.")
        else:
            out(json.dumps({"outcome": health.FAILED, "why": "the setup check failed",
                            "failed": [x.name for x in facts.failed]}, indent=2))
        try:
            with open_storage() as storage:           # recorded, so `status` shows the failure
                now = utcnow()
                storage.add_run(health.run_row("check", now, now, health.FAILED, "the setup check failed", None,
                                               code=facts.failed[0].code))
        except Exception:
            pass
        return health.EXIT_CODES[health.FAILED]
    if not as_json:
        for text in doctor.limits(facts):
            out(f"  - {text}")
    return monitoring.cmd_check(build_engine(), out=out, as_json=as_json)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="dexraflow", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"dexraflow {__version__}")
    ap.add_argument("--debug", action="store_true", help="show the technical details of an error (secrets stay masked)")
    ap.add_argument("--plain", action="store_true", help="plain text: no colour and no symbols")
    ap.add_argument("--mask", action="store_true", help="hide the middle of email addresses, for screenshots and recordings")
    ap.add_argument("--no-banner", action="store_true", help="leave out the welcome banner")
    common = argparse.ArgumentParser(add_help=False)
    for flag in ("--debug", "--plain", "--mask", "--no-banner"):
        common.add_argument(flag, action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="command", required=True)

    def add(name: str, text: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, help=text, parents=[common])

    demo = add("demo", "run the whole flow on built-in made-up data")
    demo.add_argument("--short", action="store_true", help="only the first three steps: report, act, approve and undo")
    demo.add_argument("--no-delay", action="store_true",
                      help="print everything at once instead of step by step (also DEXRAFLOW_NO_DELAY=1)")
    add("login", "log in to a Dexraflow server, to approve plans there (in development)").add_argument("--server", required=True, metavar="URL")
    add("logout", "forget that login on this computer")
    d = add("doctor", "check the setup; read-only")
    d.add_argument("--send-test", action="store_true", help="post one test message to Slack")
    r = add("run", "follow demo requests and act on the stuck ones")
    r.add_argument("--dry-run", action="store_true", help="report only: change, log and post nothing")
    r.add_argument("--since", metavar="YYYY-MM-DD",
                   help="with --dry-run: follow requests from this date (rules.yaml time zone) instead of lookback_days")
    ap_apply = add("apply", "do a suggested, blocked or failed action")
    ap_apply.add_argument("action_id")
    ap_apply.add_argument("--force", action="store_true", help="retry an action that was interrupted, after checking the record")
    add("undo", "put back the previous owner").add_argument("action_id")
    s = add("scorecard", "what happened over the last days")
    s.add_argument("--days", type=int, default=7)
    s.add_argument("--json", action="store_true")
    s.add_argument("--html", metavar="FILE", help="write a one-page report (contains contact data)")
    au = add("audit", "look back: what was lost before Dexraflow was installed (read-only)")
    au.add_argument("--days", type=int, default=90, help="how far back to look, 7 to 365 (default 90)")
    au.add_argument("--html", metavar="FILE", help="write a one-page report (contains contact data)")
    au.add_argument("--csv", metavar="FILE", help="write the requests worth following up now (contains contact data)")
    au.add_argument("--summary", action="store_true", help="totals only: no names, emails or record ids")
    au.add_argument("--exclude-domain", action="append", default=[], metavar="DOMAIN", help="your own domain; may be given more than once")
    au.add_argument("--deal-rate", metavar="RATE", help="your lead-to-deal rate, e.g. 0.2 or 20%% (for an estimate)")
    au.add_argument("--deal-value", type=float, metavar="AMOUNT", help="your average deal value (for an estimate)")
    au.add_argument("--fresh", action="store_true", help="start again instead of continuing an interrupted audit")
    au.add_argument("--no-save", action="store_true", help="do not store the audited requests as history")
    au.add_argument("--details", action="store_true", help="show every row and table, including the empty ones")
    add("suggest", "rule changes proposed from your history").add_argument("args", nargs="*")
    add("ask", "change the rules in plain words").add_argument("words", nargs="*")
    k = add("connector", "list connectors, scaffold a new one, or check one against its contract")
    k.add_argument("action", choices=["list", "new", "check"])
    k.add_argument("name", nargs="?")
    k.add_argument("--type", dest="kind", choices=["crm", "source", "notifier"])
    ow = add("owners", "list the CRM's owners (name, ID, active) or pick who gets new demo requests")
    ow.add_argument("action", nargs="?", choices=["list", "pick"], default="list",
                    help="list (read-only, the default) or pick (writes rotation_owner_ids in rules.yaml, after asking)")
    add("init", "set up this folder: the rules file, then the HubSpot connection")
    cn = add("connect", "connect a CRM, with the permissions explained (read-only detection)")
    cn.add_argument("crm", choices=["hubspot"])
    ck = add("check", "find stuck demo requests now; read-only, the result is stored for report and status")
    ck.add_argument("--json", action="store_true", help="print the result as JSON")
    rp = add("report", "the problems found by the last checks (no network)")
    rp.add_argument("--json", action="store_true", help="print the findings as JSON")
    rp.add_argument("--all", action="store_true", help="include resolved problems")
    st = add("status", "is monitoring working: last check, last success, stale or failing (no network)")
    st.add_argument("--json", action="store_true", help="print the status as JSON")
    mo = add("monitor", "check every few minutes until stopped (as `run`, following rules.yaml)")
    mo.add_argument("--every", type=int, metavar="MINUTES", help="minutes between checks, 5 to 1440 (rules.yaml: monitor.every_minutes, default 60)")
    mo.add_argument("--once", action="store_true", help="one round, then stop: for cron or a scheduler")
    rc = add("recovery", "repair the HubSpot side of an n8n workflow that stopped half-way, after your approval")
    from .recovery import cli as recovery_cli
    recovery_cli.add_arguments(rc)
    add("report-bug", "print a summary that is safe to paste into an issue")
    rl = add("rules", "create the rules file")
    rl.add_argument("action", choices=["init"], help="init: write the default rules.yaml to this folder")
    return ap


def _plain_output() -> None:
    """A terminal that cannot show a character (an arrow on an old Windows console) gets a
    `?` instead of a crash."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _dispatch(a: argparse.Namespace) -> int:
    if a.command == "demo":
        from .demo import run_demo, should_pace, terminal_width
        return run_demo(short=a.short, width=terminal_width(), pace=should_pace(a.no_delay))
    if a.command in ("login", "logout"):
        from . import remote
        return remote.login(a.server) if a.command == "login" else remote.logout()
    if a.command == "doctor":
        from . import doctor
        code = doctor.run(send_test=a.send_test)
        if code == 0 and not audit_files()[0].exists():
            if sys.stdin.isatty() and sys.stdout.isatty():
                offer_audit(build_engine, interactive=True)      # once; the engine is built only on a yes
            else:                            # doctor stays read-only: no marker file is written here
                print("Next: `dexraflow audit` looks back over the last 90 days and shows what was lost. It is read-only.")
        return code
    if a.command == "owners":
        return cmd_owners(a.action)
    if a.command == "recovery":
        from .recovery import cli as recovery_cli
        return recovery_cli.run(a)
    if a.command == "report-bug":
        from . import bugreport
        return bugreport.run()
    if a.command == "rules":
        return cmd_rules_init()
    if a.command == "connector":
        from . import connector_kit as kit
        if a.action == "list":
            return kit.cmd_list()
        if not a.name:
            print(f"Use: dexraflow connector {a.action} <name>" + (" --type crm|source|notifier" if a.action == "new" else ""))
            return 1
        if a.action == "new":
            if not a.kind:
                print("Say what kind of connector it is: --type crm, --type source or --type notifier")
                return 1
            return kit.cmd_new(a.name, a.kind)
        return kit.cmd_check(a.name)
    if a.command == "init":
        from . import connect
        return connect.init()
    if a.command == "connect":
        from . import connect
        return connect.connect_hubspot()
    path = rules_path()
    if a.command in ("report", "status"):
        from . import monitoring
        if not db_path().exists():           # looking creates nothing
            print("Nothing has run here yet. Run `dexraflow check`, or start `dexraflow monitor`.")
            return 1
        storage = open_storage()
        if a.command == "report":
            return monitoring.cmd_report(storage, as_json=a.json, include_resolved=a.all)
        return monitoring.cmd_status(storage, load_rules(path), as_json=a.json)
    if a.command == "check":
        from . import monitoring
        return start_check(as_json=a.json)
    if a.command == "monitor":
        from . import monitoring
        every = a.every
        if every is not None and not monitoring.MIN_EVERY <= every <= monitoring.MAX_EVERY:
            print(f"--every must be {monitoring.MIN_EVERY} to {monitoring.MAX_EVERY} minutes, not {every}.")
            return 1
        def record(row: dict) -> None:
            with open_storage() as storage:
                storage.add_run(row)
        return monitoring.monitor(build_engine, load_rules(path), every_minutes=every, once=a.once,
                                  lock=lambda storage: RunLock(storage.lock_path()), record=record)
    if a.command == "scorecard":
        data = weekly(open_storage(), load_rules(path), days=a.days)
        if a.html:
            write_scorecard_html(data, a.html)
        if a.json:
            print(json.dumps(data, indent=2, default=str))
        else:
            print(present(data))
            if a.html:
                print(f"\nWrote {a.html}. It contains contact data: keep it on your machine.")
        return 0
    if a.command == "suggest" and a.args[:1] in (["undo"], ["history"]):
        return cmd_suggest(a.args, open_storage(), {}, path)
    if a.command == "ask" and a.words[:1] == ["undo"] and len(a.words) <= 2:
        return cmd_ask(a.words, provider_factory=get_provider, owners={}, path=path)
    if a.command in ("suggest", "ask") and not path.exists():
        print(no_rules(path))
        return 1
    if a.command == "audit":
        rules = load_rules(path)            # no notifier is built: the audit never sends anything
        marker, state = audit_files()
        storage = open_storage()
        with RunLock(storage.lock_path()):   # the audit stores history, so it does not overlap with a run
            code = cmd_audit(get_crm(os.environ.get("DEXRAFLOW_CRM") or "hubspot"), get_sources(rules.get("sources") or []),
                             storage, rules, days=a.days, html=a.html, csv=a.csv, summary=a.summary, fresh=a.fresh,
                             details=a.details,
                             exclude_domain=a.exclude_domain, deal_rate=a.deal_rate, deal_value=a.deal_value,
                             save=not a.no_save, state_path=state)
        if code == 0:
            marker.write_text(utcnow().isoformat() + "\n", encoding="utf-8")
        return code
    if a.command == "run":
        return start_run(a.dry_run, since=a.since)
    engine = build_engine()
    if a.command in ("apply", "undo"):
        with RunLock(engine.ctx.storage.lock_path()):
            return cmd_action(engine, a.command, a.action_id, force=getattr(a, "force", False))
    owners = engine.ctx.owners()
    if a.command == "suggest":
        return cmd_suggest(a.args, engine.ctx.storage, owners, path)
    return cmd_ask(a.words, provider_factory=get_provider, owners=owners, path=path,
                   scorecard=weekly(engine.ctx.storage, engine.ctx.rules))


GLOBAL_FLAGS = ("--debug", "--plain", "--mask", "--no-banner")


def _debug(a: argparse.Namespace | None = None, argv: list[str] | None = None) -> bool:
    return (bool(getattr(a, "debug", False)) or "--debug" in (argv or [])
            or os.environ.get("DEXRAFLOW_DEBUG", "").lower() in ("1", "true", "yes"))


def _guarded(a: argparse.Namespace, debug: bool) -> int:
    try:
        return _dispatch(a)
    except KeyboardInterrupt:
        print("Stopped.")
        return 130
    except Exception as e:      # every error leaves as a coded, plain message; the trace only with --debug
        told = errors.explain(e)
        logs.record_error(told.code, told.kind, a.command)
        print(errors.render(e, debug))
        return 1


def run_args(args: list[str], debug: bool = False) -> int:
    """Run one command as if it had been typed in the shell (used by the home screen)."""
    try:
        a = _parser().parse_args(args)
    except SystemExit as e:                # a mistyped flag: argparse has already said what is wrong
        return int(e.code or 0)
    return _guarded(a, debug or _debug(a))


def interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    _plain_output()
    ui.configure(plain="--plain" in argv, mask="--mask" in argv)
    from . import banner
    banner.configure(enabled="--no-banner" not in argv)
    try:
        if not [x for x in argv if x not in GLOBAL_FLAGS] and interactive():
            load_dotenv()
            logs.setup(_debug(argv=argv), to_file=True)
            from . import home
            return home.start(run=lambda args: run_args(args, _debug(argv=argv)))
        a = _parser().parse_args(argv)
        load_dotenv()
        logs.setup(_debug(a), to_file=a.command not in ("demo", "connector", "report-bug") and getattr(a, "action", "") != "demo")
        return _guarded(a, _debug(a))
    finally:
        ui.restore()


if __name__ == "__main__":
    sys.exit(main())
