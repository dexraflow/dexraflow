"""`dexraflow recovery ...`: look, propose, approve, apply.

Exit codes: 0 done, or nothing left to recover; 1 an error, a refused or failed correction, or a policy that does not fit the run;
4 not enough evidence, an outcome that could not be confirmed, a failed step that the policy does not cover, or nobody can
tell whether the workflow ran as often as the policy expects; 5 unfinished outcomes found, leads of a batch still waiting, or the workflow did not run.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
import time
from datetime import timedelta
from typing import Any, Callable, Iterable

from .. import ui
from ..config import db_path
from ..errors import DexraflowError
from ..util import parse_ts, spelled
from . import alerts
from . import classify as c
from . import fit, lastrun
from . import ledger as L
from . import policy as policies
from .batch import BAD_DATA, CONFLICT, DONE_WITH, FINE, LEFT_ALONE, OK, TO_RECOVER, UNSURE, counts, progress, state_of
from .engine import NOT_KNOWN
from .model import COMPLETE, CREATES, ENROLL, INCOMPLETE, LOOK_AT, MESSAGE, NOT_DUE, PLACE, REPORTED_SUCCESS, SETTLED, TASK, UNKNOWN, UPDATE, Execution, place
from .reconcile import LABEL, MISSING
from .service import APPLY, DECIDED, LEFT, LIMITS, LOOK, STORED, Detected, Planned, RecoveryService, batch_id, from_env, plan_id, text
from .service import as_json as _as_json
from .sources import EvidenceUnavailable

Out = Callable[[str], None]
ACTIONS = ("validate", "inspect", "detect", "plan", "show", "approve", "reject", "cancel", "apply", "status", "history", "report", "purge", "demo")
WITH_PLAN = ("show", "approve", "reject", "cancel", "apply")
EXIT_UNSURE, EXIT_FOUND = 4, 5
DOES = {"HubSpot": "repairs the HubSpot record", "lemlist": "adds the missing lead to the lemlist campaign", "Slack": "sends the missing Slack message"}
DATABASE_ONLY = ("show", "approve", "reject", "cancel", "status", "history", "report", "purge")


class _Once(argparse.Action):
    """Of two policies one would be left out without a word, and its workflow would look healthy."""
    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: Any, option_string: str | None = None) -> None:
        if getattr(namespace, self.dest) is not None:
            parser.error(f"{option_string} can be given once, so name one policy. Each is for one workflow: run the command once for each")
        setattr(namespace, self.dest, values)


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("action", choices=ACTIONS, help="what to do; `demo` needs no account")
    p.add_argument("target", nargs="?", metavar="RP-ID|RB-ID|FILE", help="the plan, such as RP-1001, or all plans of a batch, such as RB-1; for validate, the policy file")
    p.add_argument("--execution-id", metavar="ID", help="the n8n execution to look at; with validate, a real run to compare the policy with")
    p.add_argument("--policy", action=_Once, metavar="FILE", help="the recovery policy")
    p.add_argument("--by", metavar="NAME", help="who asks for, decides or applies a plan, for the history (default: your user name on this computer)")
    p.add_argument("--confirm", metavar="CODE", help="approve without a question: the code printed under the plan")
    p.add_argument("--remote", action="store_true", help="approve: a plan of the server you are logged in to (`dexraflow login`), signed on this computer. In development")
    p.add_argument("--signing-key", metavar="FILE", default="", help="approve --remote: the SSH key to sign with (default: the one in ~/.ssh)")
    p.add_argument("--reason", metavar="TEXT", help="why a plan is rejected or cancelled")
    p.add_argument("--dry-run", action="store_true", help="apply: check everything again and write nothing")
    p.add_argument("--max-leads", type=int, metavar="N", help="apply RB-ID: start at most this many leads now, the next run goes on from there")
    p.add_argument("--lookback-hours", type=int, default=24, metavar="N", help="detect: how far back, 1 to 336 (default 24)")
    p.add_argument("--limit", type=int, default=50, metavar="N", help="detect: at most this many executions, 1 to 200 (default 50)")
    p.add_argument("--include-success", action="store_true", help="detect: also check executions that n8n calls successful")
    p.add_argument("--plan", action="store_true", help="detect: also propose a plan for what can be recovered. It approves and writes nothing")
    p.add_argument("--every", type=int, metavar="MINUTES", help="detect: look again every 5 to 1440 minutes until stopped")
    p.add_argument("--notify", action="store_true", help="tell your Slack channel. plan: that a plan waits. detect: that a step keeps failing (no values, no contacts)")
    p.add_argument("--alert-after", type=int, metavar="N", help="detect --notify: after this many failed runs with the same cause, 2 to 200 (default 3)")
    p.add_argument("--days", type=int, default=90, metavar="N", help="purge: remove the values of what was settled longer ago than this (default 90)")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    p.add_argument("--no-delay", action="store_true", help="demo: print everything at once")


def shown(value: str) -> str:
    """A value that will be written, whole and unambiguous: quoted, with every character that
    does not print spelled out."""
    return spelled(json.dumps(value, ensure_ascii=False))


def _need(a: argparse.Namespace, *names: str) -> None:
    missing = [f"--{n.replace('_', '-')}" for n in names if not getattr(a, n)]
    if missing:
        raise DexraflowError("DX602", f"`dexraflow recovery {a.action}` needs {' and '.join(missing)}")


def _and(words: list[str]) -> str:
    return " and ".join(x for x in (", ".join(words[:-1]), *words[-1:]) if x)


def _written(body: dict) -> list[str]:
    """The services a plan writes to."""
    return list(dict.fromkeys(place(a["kind"]) for a in body["actions"]))


def _scope(services: list[str]) -> str:
    return f"Dexraflow {_and([does for name, does in DOES.items() if name in services] or [DOES['HubSpot']])}. It does not resume or change the n8n workflow."


def _where(body: dict) -> str:
    return _and([LOOK_AT[x] for x in _written(body)])


# ---------------------------------------------------------------- running
def run(a: argparse.Namespace, out: Out = print, ask: Callable[[str], str] = input, engine: Any = None) -> int:
    if a.action == "demo":
        from .demo import run_demo
        return run_demo(out=out, pace=not a.no_delay)
    if a.remote or a.signing_key:
        if a.action != "approve" or not a.remote or not a.target or a.confirm or a.by:
            raise DexraflowError("DX602", "--remote is for `approve` with a plan or batch, without --by and --confirm", fix="dexraflow recovery approve RB-1 --remote")
        from ..remote import approve
        return approve(a.target, a.signing_key, out=out, ask=ask)
    if a.action == "validate":
        if a.target and a.policy:
            raise DexraflowError("DX602", "Name one policy file", cause="Two were given, and only one would be checked.", fix="dexraflow recovery validate policy.yaml")
        return cmd_validate(a.target or a.policy, a.json, out, a.execution_id, engine)
    if a.action == "inspect" and not a.policy:
        _need(a, "execution_id")
        from .n8n import N8nEvidence
        return show_evidence((engine.source if engine else N8nEvidence.from_env()).execution(a.execution_id), a.json, out)
    if a.action in ("status", "history", "report", "purge") and engine is None and not db_path().exists():
        out(json.dumps({"operations": [], "plans": []}) if a.json else "No recovery has run here yet. See it first with `dexraflow recovery demo`.")
        return 0
    service = RecoveryService((lambda use: engine) if engine else from_env)
    # Made now, so that a missing setting is said before anything else. Only `apply` gets keys that can write.
    service.engine(STORED if a.action in DATABASE_ONLY else APPLY if a.action == "apply" and not a.dry_run else LOOK)
    by = (a.by or "").strip() or getpass.getuser()
    if a.action == "inspect":
        _need(a, "execution_id")
        return cmd_inspect(service, policies.load(a.policy), a.execution_id, a.json, out)
    if a.action == "detect":
        _need(a, "policy")
        return cmd_detect(service, a, by, out)
    if a.action == "plan":
        _need(a, "execution_id", "policy")
        return cmd_plan(service, policies.load(a.policy), a.execution_id, a.json, out, a.notify, by)
    if a.max_leads is not None and (a.action != "apply" or batch_id(a.target) is None or a.max_leads < 1):
        raise DexraflowError("DX602", "--max-leads is for `apply` with a batch, such as RB-1, and must be at least 1")
    if a.action in WITH_PLAN:
        rb = batch_id(a.target)
        if rb is not None:
            return cmd_batch(service, a, rb, by, out, ask)
        n = plan_id(a.target)
        if a.action == "show":
            p = service.ledger.plan(n)
            out(json.dumps(p, indent=2) if a.json else "\n".join(proposal(p)))
            return 0
        if a.action == "approve":
            return cmd_approve(service, n, by, a.confirm, a.json, out, ask)
        if a.action == "apply":
            return cmd_apply(service, n, a.dry_run, a.json, out, by)
        p: Any = service.close(a.target, by, a.reason or "", cancel=a.action == "cancel")
        out(json.dumps({"plan": f"RP-{n}", "status": p["status"]}) if a.json else f"RP-{n} is closed. Whether it was written is not known: check {_where(p['body'])}." if p["status"] == L.UNRESOLVED else
            f"RP-{n} is {p['status']}. Nothing was written to {' or '.join(_written(p['body']))}.")
        return 0
    if a.action == "purge":
        rows = service.purge(a.days)
        out(json.dumps({"purged": rows}) if a.json else f"Removed the values of {ui.plural(rows, 'settled record')} older than {a.days} days. "
            "What was done is still known, so nothing is repeated.")
        return 0
    if a.action == "history":
        events = service.history(a.target)
        out(json.dumps(events, indent=2) if a.json else "\n".join(_event(e) for e in events) or "Nothing has happened yet.")
        return 0
    return cmd_status(service.ledger, a.json, out) if a.action == "status" else cmd_report(service.ledger, a.json, out)


def cmd_validate(path: str | None, as_json: bool, out: Out, execution_id: str | None = None, engine: Any = None) -> int:
    if not path:
        raise DexraflowError("DX602", "Name the policy file: dexraflow recovery validate policy.yaml")
    try:
        p = policies.load(path)
    except policies.PolicyError as e:
        if not e.problems:
            raise
        rows = [{"line": x.line, "field": x.field, "problem": x.message} for x in e.problems]
        out(json.dumps({"valid": False, "problems": rows}, indent=2) if as_json else
            "\n".join([ui.verdict(f"The policy is not valid: {ui.plural(len(rows), 'problem')}.", ui.BAD), ""] + [f"  {text(x.text(path), 400)}" for x in e.problems]))
        return 1
    checks = fit.check(p, execution_id, fit.engine_for(engine)) if execution_id is not None else []
    whole = fit.verdict(checks)
    code = {fit.WRONG: 1, fit.NOT_CHECKED: EXIT_UNSURE}.get(whole, 0)
    if as_json:
        found = {"run": {"execution": execution_id, "result": whole, "checks": [{"result": x.state, "about": x.about, "said": x.said} for x in checks]}} if execution_id is not None else {}
        out(json.dumps({"valid": True, "policy": p.name, "version": p.version, "digest": p.digest, "allowed_actions": p.allowed_actions, "allowed_fields": p.allowed_fields, **found}))
        return code
    out(ui.verdict(f"The policy {p.name} (version {p.version}) is valid.", ui.GOOD))
    out(f"  It can propose: {', '.join(p.allowed_actions)}" + (f" ({', '.join(p.allowed_fields)})" if p.allowed_fields else ""))
    out("  It writes nothing by itself. " + ("Every write needs an approval." if p.mode == "approval_required" else "Its plans cannot be approved (read_only)."))
    if not p.correlation:
        out("  Tip: set `subject.correlation`, so that later executions about other leads can be told apart.")
    if execution_id is not None:
        _tell_fit(whole, checks, execution_id, out)
    return code


def _tell_fit(whole: str, checks: list[fit.Check], execution_id: str, out: Out) -> None:
    unsure = sum(x.state == fit.NOT_CHECKED for x in checks)
    said, tone = {fit.WRONG: ("does not fit this run", ui.BAD), fit.FITS: ("fits this run", ui.GOOD)}.get(
        whole, (f"was not checked in full: {ui.plural(unsure, 'thing')} could not be looked at", ui.WARN))
    out("\n" + ui.verdict(f"Execution {text(execution_id)}: the policy {said}.", tone))
    for x in checks:
        out(f"  {x.state:<12} {text(x.said, 500)}")
    out("\nNothing was changed or stored. One run that fits does not prove that the next one does.")


def _steps(ex: Execution) -> list[str]:
    word = {REPORTED_SUCCESS: "reported success", "NOT_EXECUTED": "did not run", "FAILED": "failed", UNKNOWN: "no reliable record"}
    rows = []
    for name in ex.known_steps or list(ex.steps):
        s = ex.step(name)
        why = f": {text(s.error.message, 90)}" if s.error else f" ({len(s.items)} items)" if s.batch else ""
        rows.append(f"  {text(name, 32):<33} {word[s.state]}{why}")
    return rows


def show_evidence(ex: Execution, as_json: bool, out: Out) -> int:
    if as_json:
        out(json.dumps({"execution": ex.id, "workflow": ex.workflow_id, "name": ex.workflow_name, "version": ex.workflow_version, "fingerprint": ex.fingerprint,
                        "status": ex.status, "readable": ex.readable, "why_unreadable": ex.why_unreadable, "retry_of": ex.retry_of,
                        "steps": [{"name": n, "state": ex.step(n).state, "error": ex.step(n).error and vars(ex.step(n).error)} for n in ex.known_steps]}, indent=2))
    else:
        out(ui.heading(f"n8n execution {text(ex.id)} of {text(ex.workflow_name or ex.workflow_id)}: {ex.status}"))
        out("\n".join(_steps(ex)) if ex.readable else f"  Its detail cannot be read: {ex.why_unreadable}.")
        out("\nThis is only what n8n says. A reported success is not a proof. HubSpot was not checked: add --policy FILE.")
    return 0 if ex.readable else EXIT_UNSURE


MARK = {COMPLETE: ("done", ui.GOOD), INCOMPLETE: ("missing", ui.WARN), UNKNOWN: ("unknown", ui.WARN), "CONFLICTED": ("conflict", ui.BAD), "OUT_OF_SCOPE": ("not covered", ui.WARN), NOT_DUE: ("not due", ui.GOOD)}


def _found(result: Any, one: bool = True) -> list[str]:
    """What was found for each change. Without a contact they all have one reason. Then it is said once, without their names. `one`: the execution was about one lead."""
    once = len({f.reason for f in result.findings}) == 1 and not result.object_id and (len(result.findings) > 1 or not one)
    rows = []
    for f in result.findings[:1] if once else result.findings:
        word, tone = MARK[f.verification]
        rows.append(f"  {ui.status(word.upper(), tone)}  {'' if once else f.label + ': '}{text(f.reason, 600)}." + (f" {place(f.kind)} said: {text(f.detail, 300)}" if f.detail else ""))
        if f.failure_class and f.verification not in SETTLED:
            rows.append(f"        cause: {c.CLASSES[f.failure_class].title.lower()}" + (". A person has to look at this" if f.human_required else ""))
        if f.only_when and (f.verification == NOT_DUE or f.verification != COMPLETE and result.object_id):        # without a contact it decided nothing
            rows.append(f"        {_rule(f.only_when)}")
        if f.could_stop:
            rows.append(f"        is this step only for some leads? Then say so in the policy, with `only_when` and `decided_at: {text(json.dumps(f.could_stop, ensure_ascii=False), 400)}`")
        rows += [f"        {_left(f.kind, x)}" for x in f.left_out]
        if f.wait_until:
            rows.append(f"        look again after {f.wait_until:%Y-%m-%d %H:%M} UTC")
        if f.recovery not in ("NONE", ""):
            rows.append(f"        recovery so far: {f.recovery.replace('_', ' ').lower()}")
    return rows


def _rule(x: dict[str, Any]) -> str:
    """The policy's `only_when` and the values it saw."""
    return "only when " + " and ".join(f"{text(y['value'])} {text(y['rule'], 400)} (here: {shown(y['saw']) if y['saw'] else 'no value'})" for y in x["all"]) + f". Decided in n8n at {_and([repr(text(n)) for n in x['decided_at']])}."


def _not_due(b: dict) -> list[tuple[str, str]]:
    """What a plan leaves out because the policy's own rule says so: (the change, the sentence)."""
    return [(LABEL[x["kind"]], _rule(x)) for x in b.get("not_due", [])]


def _left(kind: str, x: dict[str, str]) -> str:
    """One field that the policy does not write, and why."""
    return f"{x['field']} is {'left as it is' if kind == UPDATE else 'left out'}: {text(x['why'], 400)}."


def _not_written(b: dict) -> list[tuple[str, str]]:
    """What a plan leaves out: (the change, the sentence). The last one is about what that means later."""
    rows = b.get("left_out", [])
    return [(LABEL[x["kind"]], _left(x["kind"], x)) for x in rows] + ([("Later", FINISHED)] if {x["kind"] for x in rows} & {a["kind"] for a in b["actions"]} else [])


FINISHED = "when this plan is done, this execution counts as finished for the contact. What is left out here is not written later, and neither is a field that is added to the policy afterwards."


def _renamed(results: list) -> list[str]:
    """Fields that the source did not have at all, each once. A run that is otherwise complete is not listed, and nobody would see it."""
    seen: dict[str, list[str]] = {}
    for r in results:
        for f in r.findings:
            for x in f.left_out if r.confirmed else ():
                if x["because"] == MISSING and r.execution.id not in seen.setdefault(_left(f.kind, x), []):
                    seen[_left(f.kind, x)].append(r.execution.id)
    return [f"{line} Seen in {ui.plural(len(ids), 'execution')}: {', '.join(text(i) for i in ids[:5])}{' and others' if ids[5:] else ''}." for line, ids in seen.items()]


def _which(result: Any) -> str:
    """Which record this is about, for a heading."""
    ex = result.execution
    return (f", lead {ex.position} of {ex.of}" if ex.of else "") + (f", contact {result.object_id}" if result.object_id else "")


def _code(results: list) -> int:
    states = {f.verification for r in results for f in r.findings}
    return EXIT_FOUND if INCOMPLETE in states or "CONFLICTED" in states else EXIT_UNSURE if states - {*SETTLED} or any(r.failed_elsewhere for r in results) else 0


def _seen(kinds: Any) -> list[str]:
    """The services that were read: HubSpot always."""
    return ["HubSpot", *(PLACE[k] for k in PLACE if k in kinds)]


COUNTED = {FINE: "complete", TO_RECOVER: "can be recovered", BAD_DATA: "with invalid data", CONFLICT: "in conflict", UNSURE: "not known", LEFT_ALONE: "not due"}


def _counted(found: dict[str, int]) -> str:
    return ", ".join(f"{n} {COUNTED[s]}" for s, n in found.items() if n)


def _batch_json(results: list) -> dict:
    ex = results[0].execution
    return {"execution": ex.id, "workflow": ex.workflow_id, "leads": len(results), "counts": counts(results), "refused_before_the_list": _refused(ex), "records": [_as_json(r) for r in results]}


def _refused(ex: Execution) -> dict[str, int]:
    return (ex.whole or ex).refused


def _not_listed(refused: dict[str, int]) -> list[str]:
    return [f"{ui.plural(n, 'item')} {'was' if n == 1 else 'were'} refused at {text(step)!r}, in front of the step that lists the leads. Check in n8n that no lead is missing here."
            for step, n in refused.items()]


def _batch_found(results: list, out: Out) -> None:
    ex, seen = results[0].execution, _seen([f.kind for r in results for f in r.findings])
    out(ui.verdict(f"n8n execution {text(ex.id)} ({ex.status}) handled {len(results)} leads: {_counted(counts(results))}.",
                   ui.GOOD if all(state_of(r) in DONE_WITH for r in results) and not _refused(ex) else ui.WARN))
    for line in _not_listed(_refused(ex)):
        out(line)
    for r in results:
        if any(f.verification not in SETTLED for f in r.findings):
            out(f"\nLead {r.execution.position}" + (f", contact {r.object_id}" if r.object_id else ""))
            out("\n".join(_found(r, one=False)))
    if undone := _undone((r.execution.position, r.not_covered, r.failed_elsewhere) for r in results):
        out("\n" + "\n".join(undone))
    out(f"\nRead-only: nothing was written to {', '.join(seen)} or n8n.")


def cmd_inspect(service: RecoveryService, policy: Any, execution_id: str, as_json: bool, out: Out) -> int:
    r, *more = results = service.inspect(policy, execution_id)
    if more:
        if as_json:
            out(json.dumps(_batch_json(results), indent=2))
        else:
            _batch_found(results, out)
            if any(state_of(x) == TO_RECOVER for x in results):
                out(ui.next_line(f"dexraflow recovery plan --execution-id {text(r.execution.id)} --policy {text(policy.path)}", "propose a correction for each lead"))
        return _code(results)
    if as_json:
        out(json.dumps(_as_json(r), indent=2))
        return _code([r])
    out(ui.heading(f"What n8n says about execution {text(r.execution.id)} ({r.execution.status})"))
    out("\n".join(_steps(r.execution)) if r.execution.readable else f"  Its detail cannot be read: {r.execution.why_unreadable}.")
    for line in _not_listed(_refused(r.execution)):
        out("\n" + line)
    seen = _seen([f.kind for f in r.findings])
    out("\n" + ui.heading(f"What {_and(seen)} show{'s' if len(seen) == 1 else ''}{f' (contact {r.object_id})' if r.object_id else ''}"))
    out("\n".join(_found(r) + _failed(r)))
    out(f"\nRead-only: nothing was written to {', '.join(seen)} or n8n.")
    if any(f.recoverable for f in r.findings):
        out(ui.next_line(f"dexraflow recovery plan --execution-id {text(r.execution.id)} --policy {text(policy.path)}", "propose a correction"))
    return _code([r])


def _alert(service: RecoveryService, policy: Any, found: list, complete: bool, notifier: Any, after: int, hours: int) -> tuple[list, str]:
    """(what keeps failing, what became of the message). It never raises: looking goes on
    when the message cannot be sent."""
    from ..notify import ConsoleNotifier
    problems: list = []
    try:
        engine = service.engine(LOOK)
        problems = alerts.recurring(found, engine.ledger, {policy.step_for(k) for k in policy.kinds() if k not in PLACE}, after, engine.clock() - timedelta(hours=hours))
        due = alerts.due(problems, engine.ledger, after, alerts.channel_name(notifier))
        if not due:
            sure = complete and all(r.execution.fetched and not any(f.execution_state == REPORTED_SUCCESS and f.verification == UNKNOWN for f in r.findings)
                                    for r in found)
            return problems, "already_sent" if problems else "none" if sure else "unsure"
        if not alerts.tell(due, engine.ledger, notifier, hours):
            return problems, "failed"
        return problems, "printed" if isinstance(notifier, ConsoleNotifier) else "sent"
    except Exception as e:
        print(f"The alert failed: {text(e, 260)}", file=sys.stderr)
        return problems, "failed"


TOLD = {"none": "No step keeps failing in the same way.", "already_sent": "A step keeps failing. An alert about it came before, and is not repeated yet.",
        "unsure": "No step was seen to keep failing, but not everything could be looked at.", "printed": "A step keeps failing. The alert was only printed here.",
        "sent": "A step keeps failing. The channel was told.", "failed": "An alert could not be sent, or not be noted. The next look tries again."}


QUIET_TOLD = {"already_sent": "That the workflow did not run was told before, and is not repeated yet.", "sent": "The channel was told that the workflow did not run.",
              "printed": "That the workflow did not run was only printed here.", "failed": "The message that the workflow did not run could not be sent. The next look tries again."}


def _tell_quiet(service: RecoveryService, policy: Any, seen: Detected, notifier: Any) -> str:
    """What became of the message that the workflow did not run. "": there is nothing to tell. It never raises, as `_alert`."""
    from ..notify import ConsoleNotifier
    if not seen.last_run or seen.last_run.state != lastrun.NOT_RUN:
        return ""
    try:
        said = lastrun.tell(seen.last_run, policy, service.ledger, notifier)
        return "printed" if said == "sent" and isinstance(notifier, ConsoleNotifier) else said
    except Exception as e:
        print(f"The message failed: {text(e, 260)}", file=sys.stderr)
        return "failed"


def _not_known(service: RecoveryService, workflow_id: str) -> bool:
    """True only when n8n answered that it has no execution of this workflow. No answer proves nothing."""
    try:
        return not lastrun.listed_ever(service.engine(LOOK).source, workflow_id)
    except EvidenceUnavailable:
        return False


def _channel(as_json: bool) -> Any:
    from ..notify import ConsoleNotifier, get_notifier
    channel = get_notifier()
    if isinstance(channel, ConsoleNotifier):
        hint = "" if os.environ.get("SLACK_WEBHOOK_URL") else " Set SLACK_WEBHOOK_URL to get them in Slack."
        print(f"Alerts are only printed here.{hint}", file=sys.stderr)
        if as_json:                 # keep the output JSON
            channel.out = lambda line: print(line, file=sys.stderr)
    return channel


def _say_planned(seen: Detected, policy: Any, path: str, out: Out) -> None:
    """What `detect --plan` proposed, and what it left alone. Nothing is approved by it."""
    if not seen.planned:
        out("\nNo plan was made." + ("" if seen.left else " Nothing was found that Dexraflow can safely correct."))
    for x in seen.planned:
        n = len(x.batch["plans"]) if x.batch else 1
        out(f"\n{x.id} {'proposes' if x.new else 'still proposes'} a correction for {ui.plural(n, 'lead')} of execution {text(x.execution)}."
            + (" The policy is read_only, so it cannot be approved." if policy.mode == "read_only" else f" Review it: dexraflow recovery approve {x.id}"))
        for e in x.held:
            out(f"  One lead got no plan now: {text(e, 260)}")
    for eid, why in seen.left:
        out(f"\nExecution {text(eid)} got no plan: {LEFT[why]}." + (f" Ask for one: dexraflow recovery plan --execution-id {text(eid)} --policy {text(path)}" if why == DECIDED else ""))
    if seen.planned:
        out("Nothing was written. Every plan needs an approval.")


def cmd_detect(service: RecoveryService, a: argparse.Namespace, by: str, out: Out) -> int:
    after = alerts.DEFAULT_AFTER if a.alert_after is None else a.alert_after
    if a.alert_after is not None and not a.notify:
        raise DexraflowError("DX602", "--alert-after needs --notify")
    for name, lo, hi in (("lookback_hours", *LIMITS["lookback_hours"]), ("limit", *LIMITS["limit"]), ("every", 5, 1440), ("alert_after", 2, 200)):
        v = getattr(a, name)
        if v is not None and not lo <= v <= hi:
            raise DexraflowError("DX602", f"--{name.replace('_', '-')} must be {lo} to {hi}")
    if a.notify and after > a.limit:
        raise DexraflowError("DX602", f"--limit {a.limit} is less than the {after} failed runs an alert needs, so no alert could come")
    policy, first = policies.load(a.policy), True
    start, confirmed = policy.digest, set()
    channel = _channel(a.json) if a.notify else None
    while True:
        try:
            if a.plan and not first:                # edited in the meantime: a plan of the old one could not be approved
                policy = policies.load(a.policy)
            if policy.digest != start:
                start, confirmed = policy.digest, set()
            seen = service.detect(policy, a.lookback_hours, a.limit, a.include_success, confirmed)
            confirmed = seen.confirmed
            found, complete = seen.results, seen.complete
            planned = service.propose_found(policy, seen, by, timedelta(minutes=a.every or 60)) if a.plan else []
        except (DexraflowError, policies.PolicyError) as e:
            if first or not a.every:                # a wrong setting should stop at once, an outage later should not
                raise
            print(f"This round failed, the next is in {a.every} minutes: {text(e, 260)}", file=sys.stderr)
            time.sleep(a.every * 60)
            continue
        first = False
        quiet = seen.last_run and seen.last_run.state != lastrun.RAN
        strange = not found and not service.engine(LOOK).listed and _not_known(service, policy.workflow_id)
        code = EXIT_FOUND if seen.last_run and seen.last_run.state == lastrun.NOT_RUN else _code(found) or (0 if complete and not quiet else EXIT_UNSURE)
        problems, told = _alert(service, policy, found, complete, channel, after, a.lookback_hours) if channel else ([], "")
        quiet_told = _tell_quiet(service, policy, seen, channel) if channel else ""
        if a.json:
            more = {"recurring": [p.as_json() for p in problems], "alert": told} if channel else {}
            if seen.last_run:
                more["last_run"] = {**seen.last_run.as_json(), **({"alert": quiet_told} if quiet_told else {})}
            if strange:
                more["workflow_not_known"] = True
            if a.plan:
                more["planned"] = [{"execution": x.results[0].execution.id, "id": x.id, "new": x.new, "held": [str(e) for e in x.held]} for x in planned]
                more["left"] = [{"execution": eid, "reason": why} for eid, why in seen.left]
            if lost := {r.execution.id: _refused(r.execution) for r in found if _refused(r.execution)}:
                more["refused_before_the_list"] = lost
            out(json.dumps({"complete": complete, "unfinished": seen.unfinished, "executions": [_as_json(r) for r in found], **more}, indent=2))
        else:
            open_ones = [r for r in found if not r.confirmed]
            lost = {r.execution.id: _refused(r.execution) for r in found if _refused(r.execution)}
            ids = lambda rows: len({r.execution.id for r in rows})     # noqa: E731
            out(ui.verdict(f"{ui.plural(ids(found), 'execution')} looked at in the last {a.lookback_hours} hours, {ids(open_ones)} not confirmed complete.",
                           ui.WARN if open_ones or lost or quiet or strange else ui.GOOD))
            if seen.last_run and not strange:           # that says the same
                out(f"\n{text(lastrun.said(seen.last_run), 600)}")
            for eid, refused in lost.items():
                out(f"\nExecution {text(eid)}: " + " ".join(_not_listed(refused)))
            for r in open_ones:
                out(f"\nExecution {text(r.execution.id)}{_which(r)}")
                out("\n".join(_found(r) + _failed(r)))
            for line in _renamed(found):
                out("\n" + line)
            if not complete:
                out(f"\nThere were more than {a.limit} executions, so some were not looked at. Raise --limit, or look back less far.")
            if seen.unfinished:
                out(f"\n{ui.plural(seen.unfinished, 'execution')} still running, queued or waiting in n8n, so not looked at.")
            if strange:
                out(f"\nn8n shows no execution of a workflow with the id {text(policy.workflow_id)}, however old. So nothing was checked. Compare `workflow.id` in the policy with the "
                    "end of the workflow's address in n8n. If the id is right, the workflow never ran, or its executions were deleted or not saved: n8n lists only what it saves.")
            elif not found:
                out("\nn8n listed nothing to look at. It lists only what it saves: check in the workflow's settings that failed executions are saved.")
            if not (a.include_success or policy.check_successful):
                out("\nOnly executions that did not succeed were checked. --include-success checks the others too.")
            if a.plan:
                _say_planned(seen, policy, a.policy, out)
            if channel:
                out("\n" + TOLD[told])
                if quiet_told:
                    out(QUIET_TOLD[quiet_told])
        if a.plan and a.notify and policy.mode != "read_only":
            _tell_all(service, policy, channel)
        if not a.every:
            return code
        time.sleep(a.every * 60)


# ---------------------------------------------------------------- the proposal
ENDED = {"canceled": "stopped by hand before it ended", "crashed": "cut off by a crash of n8n"}


def _change(a: dict) -> list[str]:
    """Exactly what one action writes."""
    out = []
    if a["kind"] == TASK:
        out.append(f"  create the task {shown(a['expected']['subject'])}" + (f" for owner {text(a['task_owner'])}" if a.get("task_owner") else ", without an owner"))
        if a["expected"]["body"]:
            out.append(f"  with the note {shown(a['expected']['body'])}")
        if "due_in_days" in a["expected"]:
            days = int(a["expected"]["due_in_days"])
            out.append(f"  due {24 * days} hours ({ui.plural(days, 'day')}) after it is made" if days else "  due at once")
    if a["kind"] == ENROLL:
        out.append(f"  add {shown(a['expected']['email'])} to the lemlist campaign {text(a['expected']['campaign'])}, with")
        out += [f"    {k}: {shown(v)}" for k, v in a["expected"].items() if k not in ("campaign", "email")] or ["    no other values"]
        out.append("  and a variable dexraflowRecovery, by which it is found again. Values that lemlist already has are kept")
    if a["kind"] == MESSAGE:
        out.append(f"  post to the Slack channel {text(a['expected']['channel'])}:")
        out += [f"    {shown(line)}" for line in a["expected"]["message"].split("\n")]
        out.append("  and a last line that says Dexraflow sent it, with the id by which it is found again")
    return out + [f"  {x['field']}: {shown(str(x['before'])) if x['before'] else 'empty'} -> {shown(x['after'])}" for x in (a["changes"] if a["kind"] not in CREATES else [])]


def proposal(p: dict) -> list[str]:
    b = p["body"]
    rp = f"RP-{p['id']}"
    if b.get("purged"):
        return [f"{rp}: {p['status']}. Its values were removed by `recovery purge`."]
    w = b["workflow"]
    out = [ui.heading(f"{rp}: proposed recovery ({p['status'].replace('_', ' ')})"),
           f"  {'Workflow':<18} {text(w['name'] or w['id'])} ({text(w['id'])}), n8n execution {text(w['execution_id'])}"
           + (f", which was {ENDED[w['status']]}" if w.get("status") in ENDED else "") + (f", lead {w['lead']} of {w['of']}" if w.get("of") else ""),
           f"  {'Record':<18} HubSpot contact {b['record']['id']} in account {b['record']['account']}",
           f"  {'Policy':<18} {b['policy']['name']}, version {b['policy']['version']}", *(f"  {x}" for x in _not_listed(b.get("refused_before_the_list", {}))), "",
           ui.heading("What already worked (not repeated)")] + [f"  {text(s)}" for s in b["succeeded"] or ["nothing"]]
    for i, a in enumerate(b["actions"], 1):
        cls = c.CLASSES[a["failure_class"]]
        out += ["", ui.heading(f"Change {i}: {a['label']}")]
        out += _change(a)
        out += [f"  {'For this lead':<18} {_rule(a['only_when'])}"] if a.get("only_when") else []
        out += [f"  {'Why it is needed':<18} {text(a['explanation'], 600)}.", f"  {'What went wrong':<18} {cls.title}. {'; '.join(text(x, 400) for x in a['evidence'])}",
                f"  {'Side effects':<18} {a['side_effects']}", f"  {'Reversible':<18} {a['reversible']}"]
    out += ["", ui.heading("Why this is considered safe")] + _safe(b)
    if b["preconditions"]:
        out.append(f"  It also requires: {', '.join(f'{k} = {text(v)}' for k, v in b['preconditions'])}.")
    left = _not_written(b)
    if b["remaining"] or b["not_covered"] or left:
        out += ["", ui.heading("Not fixed by this plan")] + [f"  {r['label']}: {text(r['why'], 260)}." for r in b["remaining"]]
        out += [f"  {label}: {why}" for label, why in left]
        out += _undone([(None, b["not_covered"], b.get("failed_elsewhere", []))])
    if rules := _not_due(b):
        out += ["", ui.heading("Not due for this lead, so not done")] + [f"  {label}: {why}" for label, why in rules]
    out += ["", ui.heading("To fix in n8n for good")] + [f"  {d}." for d in dict.fromkeys(c.defect(a["failure_class"], a["kind"]) for a in b["actions"])]
    if p["approval"]:
        out += ["", f"Approved by {text(p['approval']['by'])} at {p['approval']['at'][:16]} UTC, valid until {p['approval']['expires_at'][:16]} UTC."]
    if p["result"]:
        out += ["", f"Outcome: {text(p['result'], 300)}."]
    return out + ["", f"Code of exactly this plan: {p['digest'][:12]}", _scope(_written(b))]


def _safe(b: dict) -> list[str]:
    slack, lemlist, crm = bool(b.get("channel")), bool(b.get("outreach")), any(a["kind"] not in PLACE for a in b["actions"])
    out = []
    if crm:
        out.append("  HubSpot was read directly, and shows these values missing and unchanged since the execution started.")
    if lemlist:
        out += ["  lemlist was read directly: this person is in no campaign there and has not opted out, in lemlist or in HubSpot.",
                "  lemlist refuses a second enrollment by itself, and Dexraflow sends the request once."]
    if slack:
        out += ["  The Slack channel was read from the start of the execution, and has no such message. n8n's record shows",
                "  that this step did not send it. If the answer to our own request is lost, it is looked for, not sent again."]
    out += ["  No later execution is about this contact. All of it is checked again right before writing,"]
    out += (["  and any difference stops the plan. HubSpot has no conditional write, so a change in the",
             "  moment between that last check and the write would not be seen."] if crm else
            ["  and any difference stops the plan."])
    return out


# ---------------------------------------------------------------- several leads at once
STANDS_AT = {L.WAITING: "waiting for a decision", L.APPROVED: "approved", L.APPLYING: "sent, not verified yet", L.DONE: "recovered", L.NOT_NEEDED: "were done already",
             L.FAILED: "failed", L.UNRESOLVED: "uncertain", L.REJECTED: "rejected", L.CANCELLED: "cancelled", L.EXPIRED: "expired", L.INVALIDATED: "no longer fit"}


def _stand(plans: list[dict]) -> str:
    return ", ".join(f"{n} {STANDS_AT[s]}" for s, n in progress(plans).items())


def _who(leads: list[str]) -> str:
    """Lead 3, or leads 1, 2, 5. With many, how many there are, and the first of them."""
    return f"lead {leads[0]}" if len(leads) == 1 else f"leads {', '.join(leads)}" if len(leads) <= 20 else f"{len(leads)} leads: {', '.join(leads[:20])} and {len(leads) - 20} more"


def _undone(leads: Iterable[tuple[Any, list[str], list[dict[str, str]]]]) -> list[str]:
    """The steps that failed or did not run and that no rule covers, each once, with the leads it is about. What failed comes first."""
    steps: dict[tuple[str, str], list[str]] = {}
    for lead, names, failed in leads:
        why = {x["step"]: x["error"] for x in failed}
        for name in names:
            steps.setdefault((name, why.get(name, "")), []).extend([str(lead)] if lead else [])
    return [f"  n8n step {text(name)}: " + ("failed" if why else "did not run, or not to its end") + ", and the policy does not cover it" + (f" ({_who(who)})" if who else "")
            + (f". n8n says: {text(why, 300).rstrip('.')}." if why else ".")
            for (name, why), who in sorted(steps.items(), key=lambda x: not x[0][1])]


def _failed(result: Any) -> list[str]:
    return _undone([(None, [x["step"] for x in result.failed_elsewhere], result.failed_elsewhere)])


def _in_part(plans: list[dict]) -> list[dict]:
    """The plans that leave something of their lead to a person."""
    return [p for p in plans if p["body"].get("remaining")]


EACH_ALONE = ["  Each lead is written by itself: what goes wrong with one stops none of the others, and the email address",
              "  of the HubSpot contact has to be the lead's own."]


def batch_proposal(batch: dict, plans: list[dict], code: str, written: dict[int, list[str]] | None = None) -> list[str]:
    """Every value that would be written, lead by lead. What holds for all of them is said once."""
    whole = [p for p in plans if not p["body"].get("purged")]
    ended = whole[0]["body"]["workflow"].get("status") if whole else ""
    out = [ui.heading(f"RB-{batch['id']}: plans for {len(plans)} of {ui.plural(batch['leads'], 'lead')}"),
           f"  {'Workflow':<18} {text(batch['name'] or batch['workflow'])} ({text(batch['workflow'])}), n8n execution {text(batch['execution'])}" + (f", which was {ENDED[ended]}" if ended in ENDED else ""),
           f"  {'Policy':<18} {batch['policy']}", f"  {'When planned':<18} {_counted(batch['counts'])}" + (f". {part} of the plans can do only a part" if (part := len(_in_part(plans))) else ""), f"  {'Now':<18} {_stand(plans)}",
           *(f"  {x}" for x in _not_listed(batch.get("refused_before_the_list", {})))]
    if whole:
        out.append(f"  {'Account':<18} HubSpot {whole[0]['body']['record']['account']}")
    for p in plans:
        b = p["body"]
        out += ["", f"RP-{p['id']}  lead {b['workflow'].get('lead', '?')}, contact {b['record']['id']}: {STANDS_AT[p['status']]}"]
        if b.get("purged"):
            out.append("  Its values were removed by `recovery purge`.")
            continue
        for a in b["actions"]:
            out += _change(a) + ([f"    {_rule(a['only_when'])}"] if a.get("only_when") else [])
            out.append(f"    why: {text(a['explanation'], 600)}. {'; '.join(text(x, 400) for x in a['evidence'])}")
        out += [f"  not fixed: {r['label']}: {text(r['why'], 260)}" for r in b["remaining"]]
        out += [f"  not fixed: {label}: {why}" for label, why in _not_written(b)[:len(b.get("left_out", []))]]
        out += [f"  not due: {label}: {why}" for label, why in _not_due(b)]
        out += [f"  Outcome: {text(p['result'], 300)}."] if p["result"] else []
        out += [f"  Written all the same: {_and(written[p['id']])}."] if (written or {}).get(p["id"]) else []
    if batch["others"]:
        out += ["", ui.heading("Not recovered, and why")]
        out += [f"  lead {x['lead']}" + (f", contact {x['contact']}" if x["contact"] else "") + f", {COUNTED[x['state']]}: {text(x.get('why') or 'see `recovery report`', 400)}" for x in batch["others"]]
    if undone := _undone((p["body"]["workflow"].get("lead"), p["body"]["not_covered"], p["body"].get("failed_elsewhere", [])) for p in whole):
        out += ["", ui.heading("Not fixed by these plans"), *undone]
    kinds = {a["kind"]: a for p in whole for a in p["body"]["actions"]}
    if kinds:
        out += ["", ui.heading("What each kind of change can set off")]
        for a in kinds.values():
            out += [f"  {a['label']}: {a['side_effects']}", f"    Reversible: {a['reversible']}"]
        every = {"actions": list(kinds.values()), **{k: True for k in ("channel", "outreach") if any(p["body"].get(k) for p in whole)}}
        out += ["", ui.heading("Why this is considered safe, for each lead")] + _safe(every)
        out += EACH_ALONE
        out += [f"  {FINISHED[0].upper()}{FINISHED[1:]}"] if any(len(_not_written(p["body"])) > len(p["body"].get("left_out", [])) for p in whole) else []
        needed = {f"{k} = {text(v)}" for p in whole for k, v in p["body"]["preconditions"]}
        out += [f"  It also requires: {', '.join(sorted(needed))}."] if needed else []
        out += ["", ui.heading("To fix in n8n for good")] + [f"  {d}." for d in dict.fromkeys(c.defect(a["failure_class"], a["kind"]) for p in whole for a in p["body"]["actions"])]
    return out + ["", f"Code of exactly these plans, those that wait: {code[:12]}", _scope(list(dict.fromkeys(x for p in plans for x in _written(p["body"]))))]


def cmd_plan_batch(service: RecoveryService, policy: Any, p: Planned, as_json: bool, out: Out, notify: bool) -> int:
    many, results, batch, new = service.batches(), p.results, p.batch, p.new
    if as_json:
        out(json.dumps({"batch": batch and {**batch, "code": many.code(batch)[0]}, "new": new, "plans": many.plans(batch) if batch else [], "held": [str(e) for e in p.held], **_batch_json(results)}, indent=2))
        return 0 if batch or not _code(results) else EXIT_UNSURE
    if batch is None:
        _batch_found(results, out)
        done = _code(results) == 0
        for e in p.held:
            out(f"{text(e)}. {text(e.fix or '', 300)}")
        out("Nothing to recover." if done else "No new plan." if p.held else "No plan: there is nothing Dexraflow can safely propose.")
        return 0 if done else EXIT_UNSURE
    plans = many.plans(batch)
    out("\n".join(batch_proposal(batch, plans, many.code(batch)[0])))
    out("")
    if policy.mode == "read_only":
        out("The policy is read_only, so these plans cannot be approved. Nothing was written.")
        return 0
    out("Nothing was written. This is a proposal" + ("." if new else ", the same one as before."))
    if waiting := [p["id"] for p in plans if p["status"] == L.WAITING]:
        out(ui.next_line(f"dexraflow recovery approve RB-{batch['id']}", f"review and decide. To leave one lead out first: dexraflow recovery reject RP-{waiting[0]}"))
    if notify and new:
        out("The channel was told." if _tell_waiting(service, p) else "The message could not be sent. The plans are stored all the same.")
    return 0


def cmd_batch(service: RecoveryService, a: argparse.Namespace, n: int, by: str, out: Out, ask: Callable[[str], str]) -> int:
    many = service.batches()
    batch = service.ledger.batch(n)
    if a.action == "show":
        plans, code = many.plans(batch), many.code(batch)[0]
        out(json.dumps({**batch, "code": code, "progress": progress(plans), "plans": plans}, indent=2) if a.json else "\n".join(batch_proposal(batch, plans, code, many.written(plans))))
        return 0
    if a.action in ("reject", "cancel"):
        done: Any = service.close(f"RB-{n}", by, a.reason or "", cancel=a.action == "cancel")
        word = "cancelled" if a.action == "cancel" else "rejected"
        now = many.plans(batch)
        left, still = (sum(p["status"] == s for p in now) for s in (L.APPLYING, L.APPROVED))
        out(json.dumps({"batch": f"RB-{n}", word: [f"RP-{x}" for x in done], "started": left, "approved": still}) if a.json else
            f"RB-{n}: {ui.plural(len(done), 'plan')} {word}. Nothing was written for {'it' if len(done) == 1 else 'them'}."
            + (f" {ui.plural(left, 'plan')} was started before: look at it with `dexraflow recovery show RB-{n}`, and close it by its own id." if left else "")
            + (f" {ui.plural(still, 'plan')} {'is' if still == 1 else 'are'} approved and can still be applied. To stop that: dexraflow recovery cancel RB-{n}" if still else ""))
        return 1 if still and not done else 0
    if a.action == "approve":
        confirm = a.confirm
        if confirm is None:
            if a.json or not sys.stdin.isatty() and ask is input:
                raise DexraflowError("DX303", "An approval needs a person who has seen the plans", "This is not an interactive terminal.",
                                     f"Look at them with `dexraflow recovery show RB-{n}`, then approve them with --confirm and the code printed there.")
            code, waiting = many.code(batch)
            out("\n".join(batch_proposal(batch, many.plans(batch), code)))
            out("")
            answer = ask(f"Approve exactly these {ui.plural(len(waiting), 'plan')} that wait, as {text(by)}? Type RB-{n} to approve, anything else to stop: ")
            if answer.strip().upper() != f"RB-{n}":
                out("Not approved. Nothing changed.")
                return 1
            confirm = code[:12]
        r = service.approve(f"RB-{n}", by, confirm)
        if a.json:
            out(json.dumps({"batch": f"RB-{n}", "approved": [f"RP-{x}" for x in r["approved"]], "refused": r["refused"]}))
        else:
            out(ui.verdict(f"RB-{n}: {ui.plural(len(r['approved']), 'plan')} approved by {text(by)}.", ui.WARN if r["refused"] else ui.GOOD))
            for x in r["refused"]:
                out(f"  RP-{x['plan']} was not approved: {text(x['why'], 300)}")
            out("Nothing has been written yet.")
            if r["approved"]:
                out(ui.next_line(f"dexraflow recovery apply RB-{n}", "make the corrections, one lead after the other, and read each one back"))
        return 1 if r["refused"] else 0
    if a.dry_run:
        rows = service.check_batch(n, a.max_leads)
        bad = [r for r in rows if r["problem"]]
        now = many.plans(batch)
        ended = {p["status"] for p in now} - {*OK, L.REJECTED, L.CANCELLED}
        not_seen = sum(p["status"] in (L.WAITING, L.APPROVED, L.APPLYING) for p in now if p["id"] not in {r["plan"] for r in rows})       # because of --max-leads
        closed = not ended & {L.WAITING, L.APPROVED, L.APPLYING}         # nothing to try: how the batch stands, as `apply` says it
        if a.json:
            out(json.dumps({"batch": f"RB-{n}", "dry_run": True, "progress": progress(now), "write_permission_checked": False, "would_write": sum(not r["problem"] and any(x["state"] == "ready" for x in r["actions"]) for r in rows), "not_looked_at": not_seen, "leads": rows}, indent=2))
        elif closed:
            out(ui.verdict(f"Dry run of RB-{n}: nothing is open. {_stand(now)}.", ui.WARN if ended else ui.GOOD))
            out("Nothing was written.")
        else:
            out(ui.verdict(f"Dry run of RB-{n}: {len(rows) - len(bad)} of {ui.plural(len(rows), 'open plan')} would be applied"
                           + (f", and {not_seen} more {'was' if not_seen == 1 else 'were'} not looked at, because of --max-leads {a.max_leads}." if not_seen else "."), ui.WARN if bad else ui.GOOD))
            for r in bad:
                out(f"  RP-{r['plan']}, contact {r['contact']}: {text(r['problem'], 600)}")
            out("Nothing was written. Whether the key may write was not checked.")
        if closed and ended - {L.UNRESOLVED}:
            return 1
        return EXIT_UNSURE if bad or closed and ended else 0

    def tell(r: dict) -> None:
        good, unsure = r["status"] in OK, r["status"] in (L.UNRESOLVED, L.APPLYING)
        done = [] if good else [x["label"] for x in r["results"] if x["outcome"] == "recovered"]
        word = "RECOVERED" if r["status"] == L.DONE else "ALREADY DONE" if good else "UNCERTAIN" if unsure else "PARTLY DONE" if done else "NOT DONE"
        out(f"  {ui.status(word, ui.GOOD if good else ui.WARN if unsure else ui.BAD)}  RP-{r['plan']}, lead {r['lead']}, contact {r['contact']}" + (f": {text(r['why'], 600)}" if r["why"] else "") + (f". Written before that: {_and(done)}" if done else ""))
    r = service.apply_batch(n, a.max_leads, (lambda row: None) if a.json else tell, by)
    now = many.plans(batch)
    if a.json:
        out(json.dumps({"batch": f"RB-{n}", **r, "progress": progress(now), "in_part": [f"RP-{p['id']}" for p in _in_part(now)], "without_plan": len(batch["others"])}, indent=2))
    else:
        out(ui.verdict(f"RB-{n}: {_stand(now)}." if r["rows"] or r["left"] else f"RB-{n}: nothing is approved and open. {_stand(now)}.",
                       ui.GOOD if all(p["status"] in OK for p in now) else ui.WARN))
        if r["stopped"]:
            out(f"  Stopped early: {text(r['stopped'], 600)}")
        if any(p["status"] == L.UNRESOLVED for p in now):
            out("  What is uncertain is not sent again. Please check those contacts by hand.")
        part, never = len(_in_part([p for p in now if p["status"] in OK])), len(batch["others"])
        if part or never:
            out("  Left to a person: " + _and([x for x in (f"something for {part} of the leads that were recovered" if part else "",
                                                          f"{ui.plural(never, 'lead')} without a plan" if never else "") if x]) + f". See `dexraflow recovery show RB-{n}`.")
        if r["left"]:
            out(ui.next_line(f"dexraflow recovery apply RB-{n}", f"go on with the {ui.plural(r['left'], 'lead')} left. What was sent and not verified is only read"))
        out(_scope(list(dict.fromkeys(x for p in now for x in _written(p["body"])))))
    states = {x["status"] for x in r["rows"]}
    waits = False
    if states <= {*OK} and not r["left"]:           # this run went well, or had nothing to do: how the batch stands
        states = {p["status"] for p in now} - {L.REJECTED, L.CANCELLED}
        waits = bool(states & {L.WAITING, L.APPROVED})
        states -= {L.WAITING, L.APPROVED}
    by_limit = r["stopped"].startswith("the limit of")
    if states - {*OK, L.UNRESOLVED, L.APPLYING} or r["stopped"] and not by_limit:
        return 1
    return EXIT_UNSURE if states & {L.UNRESOLVED, L.APPLYING} else EXIT_FOUND if r["left"] or waits else 0


def _tell_waiting(service: RecoveryService, p: Planned, channel: Any = None) -> bool:
    """Tell the channel that a plan waits, but only once. False when it could not be sent."""
    from ..notify import get_notifier
    return service.tell(p, lambda: (channel or get_notifier()).send(_waiting(p, service.replaced(p)))) is not False


def _tell_all(service: RecoveryService, policy: Any, channel: Any) -> None:
    """Also about what was left alone in this look: a message can have failed before. Nothing here ends the watching."""
    try:
        for x in service.waiting(policy):
            if not _tell_waiting(service, x, channel):
                print(f"The message about {x.id} could not be sent. The next look tries again.", file=sys.stderr)
    except DexraflowError as e:
        print(f"Not every message about a waiting plan could be sent. The next look tries again: {text(e, 260)}", file=sys.stderr)


def _waiting(p: Planned, replaced: list[int]) -> str:
    """No values, no contacts."""
    if p.batch:
        return (f"Dexraflow has a batch of {ui.plural(len(p.batch['plans']), 'recovery plan')} waiting for approval: RB-{p.batch['id']} (n8n execution {p.batch['execution']}, "
                                   f"{ui.plural(p.batch['leads'], 'lead')}). Review it with `dexraflow recovery approve RB-{p.batch['id']}`")
    plan: Any = p.plan
    kinds = [x["kind"] for x in plan["body"]["actions"]]
    crm = sum(k not in PLACE for k in kinds)
    more = [words for k, words in ((ENROLL, "1 lead added to a lemlist campaign"), (MESSAGE, "1 Slack message")) if k in kinds]
    what = _and([f"{ui.plural(crm, 'change')} to one HubSpot contact", *more]) if crm else f"{_and(more)}, about one HubSpot contact" if ENROLL in kinds else f"{_and(more)} about one HubSpot contact"
    instead = f" It replaces {_and([f'RP-{n}' for n in replaced])}: what was found is not the same any more." if replaced else ""
    return (f"Dexraflow has a recovery plan waiting for approval: RP-{plan['id']} ({what}, n8n execution {plan['body']['workflow']['execution_id']}). Review it with `dexraflow recovery approve RP-{plan['id']}`{instead}")


def cmd_plan(service: RecoveryService, policy: Any, execution_id: str, as_json: bool, out: Out, notify: bool = False, by: str = "") -> int:
    p = service.plan(policy, execution_id, by)
    if p.several:
        return cmd_plan_batch(service, policy, p, as_json, out, notify)
    plan, result, new = p.plan, p.results[0], p.new
    if as_json:
        out(json.dumps({"plan": plan, "new": new, **_as_json(result)}, indent=2))
        return 0 if plan or not _code([result]) else EXIT_UNSURE
    if plan is None:
        done, seen, lost = _code([result]) == 0, _seen(policy.kinds()), _not_listed(_refused(result.execution))
        off = [f.verification == NOT_DUE for f in result.findings]
        shown = "nothing that the policy describes was due for this lead" if all(off) else f"{_and(seen)} show{'s' if len(seen) == 1 else ''} every outcome{' of it' if lost else ''}{' that was due' if any(off) else ''}"
        out(ui.verdict(f"Nothing to recover{' for the one lead on the list' if lost else ''}: {shown}." if done
                       else "No plan: there is nothing Dexraflow can safely propose.", ui.GOOD if done and not lost else ui.WARN))
        for line in lost:
            out(line)
        out("\n".join(_found(result) + _failed(result)))
        return 0 if done else EXIT_UNSURE
    out("\n".join(proposal(plan)))
    if not new and "failed_elsewhere" not in plan["body"] and (failed := _failed(result)):
        out("\nIt was approved before Dexraflow named what failed beside it:\n" + "\n".join(failed))
    out("")
    if policy.mode == "read_only":
        out("The policy is read_only, so this plan cannot be approved. Nothing was written.")
        return 0
    out("Nothing was written. This is a proposal" + ("." if new else ", the same one as before."))
    if plan["status"] == L.WAITING:
        out(ui.next_line(f"dexraflow recovery approve RP-{plan['id']}", "review and decide"))
    if notify and new:
        out("The channel was told." if _tell_waiting(service, p) else "The message could not be sent. The plan is stored all the same.")
    return 0


def cmd_approve(service: RecoveryService, n: int, by: str, confirm: str | None, as_json: bool, out: Out, ask: Callable[[str], str]) -> int:
    p = service.ledger.plan(n)
    if confirm is None:
        if as_json or not sys.stdin.isatty() and ask is input:
            raise DexraflowError("DX303", "An approval needs a person who has seen the plan", "This is not an interactive terminal.",
                                 f"Look at it with `dexraflow recovery show RP-{n}`, then approve it with --confirm and the code printed there.")
        out("\n".join(proposal(p)))
        out("")
        answer = ask(f"Approve exactly this, as {text(by)}? Type RP-{n} to approve, anything else to stop: ")
        if answer.strip().upper() != f"RP-{n}":
            out("Not approved. Nothing changed.")
            return 1
        confirm = p["digest"][:12]
    p = service.approve(f"RP-{n}", by, confirm)
    if as_json:
        out(json.dumps({"plan": f"RP-{n}", "status": p["status"], "approval": p["approval"]}))
        return 0
    out(ui.verdict(f"RP-{n} is approved by {text(by)} until {parse_ts(p['approval']['expires_at']):%Y-%m-%d %H:%M} UTC.", ui.GOOD))
    out("Nothing has been written yet.")
    out(ui.next_line(f"dexraflow recovery apply RP-{n}", "make the correction and read it back"))
    return 0


WORDS = {"recovered": ("RECOVERED", ui.GOOD), "not_needed": ("ALREADY DONE", ui.GOOD), "failed": ("FAILED", ui.BAD), "unresolved": ("UNCERTAIN", ui.WARN),
         "unverified": ("NOT VERIFIED", ui.WARN), "not_attempted": ("NOT ATTEMPTED", ui.WARN)}


def cmd_apply(service: RecoveryService, n: int, dry_run: bool, as_json: bool, out: Out, by: str = "") -> int:
    if dry_run:
        p, rows, problem = service.check(n)
        ok = not problem
        if as_json:
            out(json.dumps({"plan": f"RP-{n}", "status": p["status"], "dry_run": True, "write_permission_checked": False, "would_write": any(r["state"] == "ready" for r in rows) and ok, "problem": problem, "actions": rows}, indent=2))
        else:
            out(ui.verdict(f"Dry run of RP-{n} ({p['status'].replace('_', ' ')}): " + ("it is approved and still fits." if ok else f"it would not be written: {text(problem, 600)}."), ui.GOOD if ok else ui.WARN))
            out("\n".join(f"  {r['label']}: {r['state']}" + (f" ({text(r['why'], 600)})" if r["why"] else "") for r in rows) + "\nNothing was written. Whether the key may write was not checked.")
        return 0 if ok else EXIT_UNSURE
    r = service.apply(n, by)
    if as_json:
        out(json.dumps({"plan": f"RP-{n}", **r}, indent=2))
    else:
        body = service.ledger.plan(n)["body"]
        good, unsure = r["status"] in (L.DONE, L.NOT_NEEDED), r["status"] in (L.UNRESOLVED, L.APPLYING)
        out(ui.verdict(f"RP-{n}: " + {L.DONE: "recovered, but how the contact stands now is not known." if any(NOT_KNOWN in x["why"] for x in r["results"]) else f"recovered, and verified in {_and(_written(body))}.", L.NOT_NEEDED: "nothing was left to do.", L.FAILED: "not completed.",
                                     L.UNRESOLVED: "the outcome is uncertain. This plan will not send it again. " + ("Please check " + _where(body) if body.get("channel") or body.get("outreach") else "Please check the contact") + " by hand.",
                                     L.APPLYING: "sent, but not verified yet."}[r["status"]], ui.GOOD if good else ui.WARN if unsure else ui.BAD))
        if r.get("note"):
            out(f"  {r['note']}")
        for x in r["results"]:
            out(f"  {ui.status(*WORDS[x['outcome']])}  {x['label']}: {text(x['why'], 600)}" + (f". {x['place']} said: {text(x['detail'], 300)}" if x.get("detail") else ""))
        if r["status"] == L.APPLYING:
            out(ui.next_line(f"dexraflow recovery apply RP-{n}", "only reads: it checks what the first one did"))
            out(f"  If it can never be checked, look at {_where(body)} and close the plan: dexraflow recovery cancel RP-{n}")
        out(_scope(_written(body)))
    return 0 if r["status"] in (L.DONE, L.NOT_NEEDED) else 1 if r["status"] == L.FAILED else EXIT_UNSURE


# ---------------------------------------------------------------- what is known
def _event(e: dict) -> str:
    more = ", ".join(f"{k}: {text(v, 80)}" for k, v in e.items() if k not in ("id", "at", "plan", "operation", "event", "digest", "outcomes") and v not in ("", None, []))
    return f"  {e['at'][:19]}  {f'RP-' + str(e['plan']) if e['plan'] else '-':<8} {e['event'].replace('_', ' ')}" + (f"  ({more})" if more else "")


def cmd_status(ledger: L.Ledger, as_json: bool, out: Out) -> int:
    ops, plans = ledger.operations(), ledger.plans()
    count = lambda rows, key: {k: sum(r[key] == k for r in rows) for k in sorted({r[key] for r in rows})}     # noqa: E731
    waiting = [p for p in plans if p["status"] in (L.WAITING, L.APPROVED, L.APPLYING)]
    batches, taken = [], set()
    for b in ledger.batches():                  # the newest first: a plan that is in two is counted there
        theirs = [p for p in waiting if p["id"] in set(b["plans"]) - taken]
        if theirs:
            batches.append((b, theirs))
            taken |= {p["id"] for p in theirs}
    if as_json:
        out(json.dumps({"detected": len(ops), "leads_not_told_apart": sum(map(len, ledger.unclear().values())), "execution": count(ops, "execution"), "verification": count(ops, "verification"), "recovery": count(ops, "recovery"),
                        "plans": count(plans, "status"), "open_plans": [f"RP-{p['id']}" for p in waiting],
                        "open_batches": [{"batch": f"RB-{b['id']}", "leads": b["leads"], "open": progress(x)} for b, x in batches]}, indent=2))
        return 0
    done = lambda *names: sum(p["status"] in names or bool(names == ("approved",) and p["approval"]) for p in plans)     # noqa: E731
    attempted = sum(len(ledger.attempts(o["key"])) for o in ops)
    out(ui.heading("Recovery so far"))
    for name, n in (("Operations seen", len(ops)), ("Verified complete", sum(o["verification"] == COMPLETE for o in ops)),
                    ("Verified incomplete", sum(o["verification"] == INCOMPLETE for o in ops)), ("Unknown or conflicting", sum(o["verification"] in (UNKNOWN, "CONFLICTED") for o in ops)),
                    ("Leads not told apart", sum(map(len, ledger.unclear().values()))), ("Plans proposed", len(plans)), ("Plans approved", done("approved")), ("Writes attempted", attempted),
                    *([("Not due", n)] if (n := sum(o["verification"] == NOT_DUE for o in ops)) else []), ("Recovered by Dexraflow", sum(o["recovery"] == "RECOVERED" for o in ops))):
        out(f"  {name:<24} {n}")
    if waiting:
        out("\n" + ui.heading("Open plans"))
        for b, theirs in batches:
            late = all(p["status"] == L.APPROVED and parse_ts(p["approval"]["expires_at"]) <= ledger.now() for p in theirs)
            next_ = "show" if late else "approve" if any(p["status"] == L.WAITING for p in theirs) else "apply"
            out(f"  RB-{b['id']}  {_stand(theirs)}{', but the approval expired' if late else ''}: dexraflow recovery {next_} RB-{b['id']}")
        for p in waiting:
            if p["id"] in taken:
                continue
            what = {L.WAITING: ("waits for a decision", "approve"), L.APPROVED: ("approved, not applied", "apply"), L.APPLYING: ("started, not verified", "apply")}[p["status"]]
            late = p["approval"] and p["status"] == L.APPROVED and parse_ts(p["approval"]["expires_at"]) <= ledger.now()
            out(f"  RP-{p['id']}  {'the approval expired' if late else what[0]}: dexraflow recovery {'show' if late else what[1]} RP-{p['id']}")
    return 0


def cmd_report(ledger: L.Ledger, as_json: bool, out: Out) -> int:
    """Three separate things: the records that were repaired, what is still open, and what is
    wrong in the workflows themselves."""
    ops = ledger.operations()
    row = lambda o: {"operation": o["key"], "what": o["kind"], "contact": o.get("object_id"), "execution": o.get("execution_id"),      # noqa: E731
                     "verification": o["verification"], "recovery": o["recovery"], "why": o["reason"]}
    repaired = [row(o) for o in ops if o["recovery"] == "RECOVERED"]
    still = [row(o) for o in ops if o["verification"] not in (*SETTLED, "OUT_OF_SCOPE")]
    defects: dict[tuple, int] = {}
    for o in ops:
        k = c.CLASSES.get(o.get("failure_class") or "")
        if k and k.defect:
            seen = (o.get("workflow_id"), o["step"], k.title, c.defect(k.name, o["kind"]))
            defects[seen] = defects.get(seen, 0) + 1
    rows = [{"workflow": w, "step": s, "cause": t, "fix": d, "seen": n} for (w, s, t, d), n in defects.items()]
    if as_json:
        out(json.dumps({"records_repaired": repaired, "still_open": still, "not_told_apart": ledger.unclear(), "workflow_defects": rows}, indent=2))
        return 0
    for title, items, line in (
            ("Records repaired", repaired, lambda r: f"contact {r['contact']}: {r['what'].replace('_', ' ')} (execution {r['execution']})"),
            ("Still open", still, lambda r: f"contact {r['contact'] or 'unknown'}: {r['what'].replace('_', ' ')}: {text(r['why'], 200)}"),
            ("To fix in the workflows (repairing a record does not fix these)", rows, lambda r: f"{text(r['step'])}: {r['cause'].lower()}, seen {ui.plural(r['seen'], 'time')}. {r['fix']}")):
        out(ui.heading(title))
        out("\n".join(f"  {line(r)}" for r in items) or "  none")
        out("")
        if items is still and ledger.unclear():
            out(ui.heading("Leads that could not be told apart, so nothing is known about them"))
            out("\n".join(f"  execution {text(k)}, lead {n}: {text(why, 200)}" for k, v in ledger.unclear().items() for n, why in v) + "\n")
    out(_scope([place(o["kind"]) for o in ops]))
    return 0
