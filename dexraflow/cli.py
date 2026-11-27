"""The `dexraflow` command.

  dexraflow demo                 the whole flow on built-in made-up data (no accounts, no keys)
  dexraflow run [--dry-run]      follow demo requests and act on the stuck ones
  dexraflow apply <id>           do a suggested (or blocked) action
  dexraflow undo <id>            put back the previous owner
  dexraflow scorecard            what happened over the last days
  dexraflow suggest              rule changes proposed from your history (no AI)
  dexraflow ask "<request>"      change the rules in plain words
  dexraflow connector list       connectors and their status
  dexraflow connector new <name> --type crm|source|notifier
  dexraflow connector check <name>

Every action is "off" until rules.yaml turns it on, so `run` only reports at first.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable

from . import __version__
from . import ask as asklib
from . import rules_schema as schema
from . import rulesfile
from .config import ConfigError, load_rules, rules_path
from .crm import CRMError, get_crm
from .engine import ActionError, Context, Engine
from .notify import get_notifier
from .providers import MissingKey, Provider, ProviderError, get_provider
from .scorecard import render, weekly
from .sources import get_sources
from .storage import Storage, open_storage
from .suggest import find_proposals, format_proposal
from .util import load_dotenv, utcnow

Out = Callable[[str], None]


def build_engine() -> Engine:
    rules = load_rules()
    ctx = Context(get_crm(os.environ.get("DEXRAFLOW_CRM") or "hubspot"), open_storage(), get_notifier(), rules)
    return Engine(ctx, get_sources(rules.get("sources") or []))


# ---------------------------------------------------------------- run / apply / undo
def cmd_run(engine: Engine, dry_run: bool, out: Out = print) -> int:
    report = engine.run(dry_run=dry_run)
    out(f"Followed {len(report['leads'])} demo request(s) from the last {engine.ctx.rules['lookback_days']} days.")
    for s in report["skipped"]:
        out(f"  skipped the check {s['check']} ({s['action'].replace('_', ' ')}): {s['reason']}")
    for row in report["acted"]:
        out(f"  action {row['id']} [{row['status']}] {row['email']}: {engine.describe(row)}")
    for w in report["would"]:
        why = "dry run" if dry_run and w["mode"] != "off" else "this rule is off"
        out(f"  would {w['action'].replace('_', ' ')} for {w['email']}: {w['reason']} ({why})")
    if not report["acted"] and not report["would"]:
        out("  Nothing is stuck.")
    if any(w["mode"] == "off" for w in report["would"]):
        out("Nothing was changed. Turn a rule on in rules.yaml (or with `dexraflow ask`) to let Dexraflow act.")
    elif dry_run:
        out("Dry run: nothing was changed, logged or posted.")
    return 0


def cmd_action(engine: Engine, verb: str, action_id: str, out: Out = print) -> int:
    try:
        row = engine.apply(action_id) if verb == "apply" else engine.undo(action_id)
    except ActionError as e:
        out(f"Not done: {e}")
        return 1
    out(f"Action {row['id']} is now '{row['status']}': {engine.describe(row)}")
    return 0 if row["status"] in ("applied", "undone", "skipped") else 1


# ---------------------------------------------------------------- suggest
def cmd_suggest(argv: list[str], storage: Storage, owners: dict[str, str], path: Path, out: Out = print) -> int:
    command, arg = (argv[0] if argv else "list"), (argv[1] if len(argv) > 1 else None)
    if command not in ("list", "apply", "undo", "history"):
        out("Use: dexraflow suggest [list | apply <id> | undo [n] | history]")
        return 1
    if command == "history":
        entries = rulesfile.history(path)
        for e in entries:
            out(f"{e['id']:>3}  {e['at'][:16].replace('T', ' ')}  {e['by']:8}  {e['summary']}")
        if not entries:
            out("No rule change has been applied yet.")
        return 0
    if command == "undo":
        try:
            e = rulesfile.undo(path, int(arg) if arg else None)
        except (rulesfile.RulesFileError, ValueError) as err:
            out(f"Not undone: {err}")
            return 1
        out(f"Undone. {e['summary']}")
        return 0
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
    known = set(owners) | set(rules.get("rotation_owner_ids") or []) | {rules[k] for k in schema.OWNERS if rules.get(k)}
    problems = schema.validate(p["changes"], rules, known) or schema.risks(rules, schema.apply_changes(rules, p["changes"]), len(known))
    if problems:
        out("Not applied:\n  " + "\n  ".join(problems))
        return 1
    old = path.read_text()
    out(format_proposal(p, owners) + "\n\n" + rulesfile.diff(old, rulesfile.render(old, p["changes"])) + "\n")
    entry = rulesfile.apply(path, p["changes"], by="suggest", summary=p["title"], evidence=p["evidence"])
    out(f"Applied as change {entry['id']}. Undo with: dexraflow suggest undo {entry['id']}")
    return 0


# ---------------------------------------------------------------- ask
def cmd_ask(words: list[str], *, provider_factory: Callable[[], Provider], owners: dict[str, str], path: Path,
            scorecard: dict | None = None, confirm: Callable[[str], str] = input, out: Out = print) -> int:
    if not words:
        out('Use: dexraflow ask "<request in plain words>"   or   dexraflow ask undo')
        return 1
    if words == ["undo"]:
        try:
            e = rulesfile.undo(path, by="ask")
        except rulesfile.RulesFileError as err:
            out(f"Not undone: {err}")
            return 1
        out(f"Undone. {e['summary']}")
        return 0
    request = " ".join(words)
    try:
        result = asklib.interpret(request, provider_factory(), path, owners, scorecard)
    except MissingKey as e:
        out(str(e))
        return 2
    except (ProviderError, asklib.AskError) as e:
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


# ---------------------------------------------------------------- entry point
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dexraflow", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"dexraflow {__version__}")
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="run the whole flow on built-in made-up data")
    r = sub.add_parser("run", help="follow demo requests and act on the stuck ones")
    r.add_argument("--dry-run", action="store_true", help="report only: change, log and post nothing")
    for verb, text in (("apply", "do a suggested or blocked action"), ("undo", "put back the previous owner")):
        sub.add_parser(verb, help=text).add_argument("action_id")
    s = sub.add_parser("scorecard", help="what happened over the last days")
    s.add_argument("--days", type=int, default=7)
    s.add_argument("--json", action="store_true")
    sub.add_parser("suggest", help="rule changes proposed from your history").add_argument("args", nargs="*")
    sub.add_parser("ask", help="change the rules in plain words").add_argument("words", nargs="*")
    k = sub.add_parser("connector", help="list connectors, scaffold a new one, or check one against its contract")
    k.add_argument("action", choices=["list", "new", "check"])
    k.add_argument("name", nargs="?")
    k.add_argument("--type", dest="kind", choices=["crm", "source", "notifier"])
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    load_dotenv()
    try:
        if a.command == "demo":
            from .demo import run_demo
            return run_demo()
        if a.command == "connector":
            from . import connector_kit as kit
            try:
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
            except kit.KitError as e:
                print(f"dexraflow: {e}")
                return 1
        path = rules_path()
        if a.command == "scorecard":
            data = weekly(open_storage(), load_rules(path), days=a.days)
            print(json.dumps(data, indent=2, default=str) if a.json else render(data))
            return 0
        if a.command == "suggest" and a.args[:1] in (["undo"], ["history"]):
            return cmd_suggest(a.args, open_storage(), {}, path)
        if a.command == "ask" and a.words == ["undo"]:
            return cmd_ask(a.words, provider_factory=get_provider, owners={}, path=path)
        if a.command in ("suggest", "ask") and not path.exists():
            print(f"{path} was not found. Copy rules.yaml from the repository first.")
            return 1
        engine = build_engine()
        if a.command == "run":
            return cmd_run(engine, a.dry_run)
        if a.command in ("apply", "undo"):
            return cmd_action(engine, a.command, a.action_id)
        owners = engine.ctx.owners()
        if a.command == "suggest":
            return cmd_suggest(a.args, engine.ctx.storage, owners, path)
        return cmd_ask(a.words, provider_factory=get_provider, owners=owners, path=path,
                       scorecard=weekly(engine.ctx.storage, engine.ctx.rules))
    except (ConfigError, CRMError, ValueError) as e:
        print(f"dexraflow: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
