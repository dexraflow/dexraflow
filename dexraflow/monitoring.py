"""`dexraflow check`, `report`, `status` and `monitor`.

  check    one read-only check now: it reads the CRM and the lead sources, changes nothing in
           them and sends nothing, and records the result in local storage
  report   the findings stored by the last checks; no network
  status   the health of the monitoring itself: the last run, the last successful run, and
           whether it has gone stale; no network
  monitor  a check (as `dexraflow run`, following the modes in rules.yaml) every few minutes,
           in the foreground, until stopped

Every check and run is stored with its outcome (see health.py), so a failed check is never
taken for a quiet day. Stored rows hold counts, codes and the stuck requests' emails and
reasons, as the action log already does; never keys, tokens or form answers.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import time
from datetime import datetime, timedelta
from typing import Any, Callable

from . import errors, health, ui
from .util import utcnow

log = logging.getLogger("dexraflow.monitor")
Out = Callable[[str], None]
HEARTBEAT_ENV = "DEXRAFLOW_HEARTBEAT_URL"
MIN_EVERY, MAX_EVERY = 5, 1440


def execute(engine: Any, kind: str, *, dry_run: bool, now: Callable[[], datetime] = utcnow) -> dict:
    """Run the engine once, store the outcome and the findings, and return what happened:
    {report, outcome, why, new, resolved, error, row}. Never raises for a failed check: the
    failure is the outcome."""
    started = now()
    report, error = None, None
    try:
        report = engine.run(dry_run=dry_run)
        report.setdefault("days", engine.ctx.rules.get("lookback_days"))
    except Exception as e:       # recorded as a failed check, never as a quiet one
        error = e
    result, why = health.outcome(report, error, health.sources_ready(engine.ctx.rules))
    new: list[dict] = []
    resolved: list[dict] = []
    storage = engine.ctx.storage
    code = None
    if error is not None:
        told = errors.explain(error)
        code, why = told.code, f"{told.kind} [{told.code}]"
    try:
        if report is not None:
            new, resolved = storage.record_findings(health.findings_from(report), started.isoformat(),
                                                    resolve_missing=result in (health.HEALTHY, health.FINDINGS))
        row = storage.add_run(health.run_row(kind, started, now(), result, why, report, len(new), len(resolved), code))
    except Exception as e:       # storage itself failed: say so, the result is still shown
        log.error("could not store the result: %s", type(e).__name__)
        row = health.run_row(kind, started, now(), result, why, report, len(new), len(resolved), code)
    return {"report": report, "outcome": result, "why": why, "new": new, "resolved": resolved, "error": error, "row": row}


def _finding_line(f: dict, mask: Callable[[str], str] = lambda s: s) -> str:
    gtm = f.get("gtm") or health.GTM_IDS.get(f.get("check_name", ""), "")
    return f"  {gtm:<8} {f.get('check_name', ''):<18} {mask(f.get('email') or '')}: {f.get('reason', '')}"


def tone(result: str) -> str:
    return {health.HEALTHY: ui.GOOD, health.FAILED: ui.BAD}.get(result, ui.WARN)


def cmd_check(engine: Any, out: Out = print, as_json: bool = False, now: Callable[[], datetime] = utcnow) -> int:
    """`dexraflow check`: a read-only check of every stuck request now, with a report."""
    done = execute(engine, "check", dry_run=True, now=now)
    report, result = done["report"] or {}, done["outcome"]
    found = health.findings_from(report)
    if as_json:
        out(json.dumps({"outcome": result, "why": done["why"], "requests": len(report.get("leads") or []),
                        "findings": found, "new": [f["key"] for f in done["new"]],
                        "skipped_items": report.get("skipped_items") or []}, indent=2, default=str))
        return health.EXIT_CODES[result]
    if done["error"] is not None:
        out(errors.render(done["error"]))
    rules = engine.ctx.rules
    summary = [f"  {'Requests checked':<26} {len(report.get('leads') or [])} (the last {rules.get('lookback_days')} days)",
               f"  {'Problems found':<26} {len(found)}" + (f" in {len({f['email'] for f in found})} request(s)" if found else ""),
               f"  {'New since the last check':<26} {len(done['new'])}"]
    if done["resolved"]:
        summary.append(f"  {'Resolved since then':<26} {len(done['resolved'])}")
    follow = [_finding_line(f) for f in found]
    details = [f"  {i['kind']} {i['name']}: {i['reason']} [{i['code']}]" for i in report.get("skipped_items") or []]
    details += [f"  skipped the check {s['check']}: {s['reason']}" for s in report.get("skipped") or []]
    details += [f"  - {t}" for t in health.CANNOT_SEE]
    details.append("Read-only: nothing was changed in the CRM and nothing was sent. The result is stored locally "
                   "for `dexraflow report` and `dexraflow status`.")
    nxt, why = {health.FINDINGS: ("dexraflow monitor", "check every hour and get one message per new problem"),
                health.HEALTHY: ("dexraflow monitor", "keep checking every hour"),
                health.INSUFFICIENT: ("dexraflow connect hubspot", "pick the forms your demo requests come from"),
                health.PARTIAL: ("dexraflow doctor", "find out what could not be read"),
                health.FAILED: ("dexraflow doctor", "check the connection and the key")}[result]
    head = f"Reliability check: {health.IN_WORDS[result]}. {done['why'][:1].upper()}{done['why'][1:]}."
    for line in ui.result(head, tone(result), summary, follow=("Problems", follow), details=details,
                          next_command=nxt, next_why=why):
        out(line)
    return health.EXIT_CODES[result]


def cmd_report(storage: Any, out: Out = print, as_json: bool = False, include_resolved: bool = False) -> int:
    """`dexraflow report`: the findings stored by earlier checks. No network."""
    runs = storage.list_runs(limit=1)
    rows = storage.list_findings(open_only=not include_resolved)
    if as_json:
        out(json.dumps({"last_run": runs[0] if runs else None, "findings": rows}, indent=2, default=str))
        return 0
    if not runs:
        out("No check has run here yet, so there is nothing to report. Run `dexraflow check` first.")
        return 1
    last = runs[0]
    out(ui.verdict(f"Last check {last.get('finished_at', '')[:16].replace('T', ' ')} UTC: "
                   f"{health.IN_WORDS.get(last.get('outcome'), last.get('outcome'))}.", tone(last.get("outcome", ""))))
    if last.get("outcome") in (health.FAILED, health.PARTIAL):
        out("  The findings below come from earlier checks and may be out of date.")
    open_rows = [r for r in rows if not r.get("resolved_at")]
    out(f"  {len(open_rows)} open problem(s)" + (f", {len(rows) - len(open_rows)} resolved" if include_resolved else "") + ".")
    for r in rows:
        line = _finding_line(r) + f"  (first seen {str(r.get('first_seen', ''))[:16].replace('T', ' ')})"
        out(line + (f", resolved {str(r['resolved_at'])[:16].replace('T', ' ')}" if r.get("resolved_at") else ""))
    out("")
    out("  " + health.CANNOT_SEE[0])
    return 0


def cmd_status(storage: Any, rules: dict, out: Out = print, as_json: bool = False,
               now: Callable[[], datetime] = utcnow) -> int:
    """`dexraflow status`: is the monitoring itself working? Exit 0 only when it is.
    For an outside monitor (cron, an uptime checker): a non-zero exit means "not verified"."""
    info = health.status(storage.list_runs(limit=50), rules, now(), len(storage.queued_messages()))
    if as_json:
        out(json.dumps(info, indent=2, default=str))
        return 0 if info["state"] == "ok" else 1
    out(ui.verdict(info["text"], ui.GOOD if info["state"] == "ok" else ui.BAD if info["state"] in ("stale", "failing") else ui.WARN))
    last, good = info["last_run"], info["last_success"]
    if last:
        out(f"  {'Last check':<24} {last['finished_at'][:16].replace('T', ' ')} UTC ({last.get('kind')}): "
            f"{health.IN_WORDS.get(last['outcome'], last['outcome'])}")
    out(f"  {'Last successful check':<24} " + (f"{good['finished_at'][:16].replace('T', ' ')} UTC" if good else "none"))
    out(f"  {'Stale after':<24} {info['stale_after_minutes']} minutes without a successful check")
    if info["failures_in_a_row"]:
        out(f"  {'Failed in a row':<24} {info['failures_in_a_row']} (last: {last.get('why')})")
    if info["queued_messages"]:
        out(f"  {'Messages not delivered':<24} {info['queued_messages']} (kept; sent again on the next run)")
    out(f"  {'Open problems':<24} {len(storage.list_findings())}")
    if info["state"] != "ok":
        out(ui.next_line("dexraflow doctor" if info["state"] == "failing" else "dexraflow check", "see what is wrong"))
    return 0 if info["state"] == "ok" else 1


# ---------------------------------------------------------------- monitor
def heartbeat(url: str | None = None, get: Callable[..., Any] | None = None) -> bool:
    """Ping DEXRAFLOW_HEARTBEAT_URL after a successful check, so an outside service (such as
    healthchecks.io or an uptime monitor) notices when the checks stop. Sends no data."""
    url = url or os.environ.get(HEARTBEAT_ENV, "").strip()
    if not url:
        return False
    try:
        import requests
        from . import http
        (get or (lambda: http.send(lambda: requests.get(url, timeout=10))))()
        return True
    except Exception as e:     # a heartbeat that fails is logged; the outside service will notice the silence
        log.warning("heartbeat failed: %s", type(e).__name__)
        return False


def alert_text(f: dict) -> str:
    gtm = f.get("gtm") or health.GTM_IDS.get(f.get("check_name", ""), "")
    return (f"Dexraflow found a stuck demo request ({gtm}): {f.get('email')}: {f.get('reason')}. "
            f"Nothing was changed: the rule `{f.get('action')}` is off. `dexraflow report` lists all open problems.")


def alert_new(engine: Any, new: list[dict], now: str) -> int:
    """One message per new finding whose action is off (an action that is on sends its own
    message). Each finding is announced once, ever; a message the notifier refuses is kept and
    sent again by the next run."""
    modes = engine.ctx.rules.get("actions") or {}
    sent = 0
    for f in new:
        if modes.get(f.get("action"), "off") != "off":
            continue
        text = alert_text(f)
        if not engine._send(text, None):
            engine.ctx.storage.queue_message(f"finding:{f['key']}", text)
        else:
            sent += 1
        engine.ctx.storage.save_finding({**f, "alerted_at": now})
    return sent


def tick(build: Callable[[], Any], *, alerts: bool, out: Out = print, now: Callable[[], datetime] = utcnow,
         lock: Callable[[Any], Any] | None = None, record: Callable[[dict], Any] | None = None) -> dict:
    """One monitoring round: build the engine, run it as `dexraflow run` would, store the
    outcome, announce new findings, tell people when checking starts or stops working, and
    ping the heartbeat. Returns what `execute` returns."""
    try:
        engine = build()
    except Exception as e:      # e.g. a broken rules file or settings: a failed round, said plainly
        told = errors.explain(e)
        why = f"{told.kind} [{told.code}]"
        out(ui.verdict(f"{now().isoformat(timespec='seconds')} check failed before it started: {why}", ui.BAD))
        if record is not None:         # so `dexraflow status` shows it
            try:
                record(health.run_row("monitor", now(), now(), health.FAILED, why, None, code=told.code))
            except Exception:
                pass
        return {"outcome": health.FAILED, "why": why, "new": [], "error": e}
    storage = engine.ctx.storage
    before = storage.list_runs(limit=1)
    was_failing = bool(before) and before[0].get("outcome") in (health.FAILED, health.PARTIAL)
    try:
        if lock is not None:
            with lock(storage):
                done = execute(engine, "monitor", dry_run=False, now=now)
        else:
            done = execute(engine, "monitor", dry_run=False, now=now)
    except Exception as e:             # most often another run holds the lock: this round is skipped, and said so
        told = errors.explain(e)
        why = f"{told.kind} [{told.code}]"
        storage.add_run(health.run_row("monitor", now(), now(), health.FAILED, why, None, code=told.code))
        out(ui.verdict(f"{now().isoformat(timespec='seconds')} this round did not run: {why}", ui.BAD))
        return {"outcome": health.FAILED, "why": why, "new": [], "error": e}
    result = done["outcome"]
    stamp = now().isoformat(timespec="seconds")
    if result in (health.FAILED, health.PARTIAL):
        if not was_failing:            # once per streak, not every round
            engine._send(f"Dexraflow could not check your demo requests: {done['why']}. Until this is fixed, "
                         "stuck requests may go unnoticed. `dexraflow doctor` shows the cause.", None)
    else:
        if was_failing:
            engine._send("Dexraflow is checking your demo requests again.", None)
        if alerts and done["new"]:
            alert_new(engine, done["new"], stamp)
        heartbeat()
    out(ui.verdict(f"{stamp} {health.IN_WORDS[result]}: {done['why']}", tone(result)))
    try:
        storage.close()
    except Exception:
        pass
    return done


def next_wait(every: timedelta, failures_in_a_row: int) -> float:
    """Seconds until the next round: the interval, or sooner after a failure (1, 2, 4 ... minutes,
    never longer than the interval), so a short outage is noticed and recovered from quickly."""
    if failures_in_a_row <= 0:
        return every.total_seconds()
    return min(every.total_seconds(), 60.0 * (2 ** (failures_in_a_row - 1)))


def monitor(build: Callable[[], Any], rules: dict, *, every_minutes: int | None = None, once: bool = False,
            out: Out = print, sleep: Callable[[float], None] = time.sleep, now: Callable[[], datetime] = utcnow,
            lock: Callable[[Any], Any] | None = None, rounds: int | None = None,
            record: Callable[[dict], Any] | None = None) -> int:
    """`dexraflow monitor`: a round now, then one every `every_minutes`, until Ctrl-C or SIGTERM.
    It runs only while this process runs: when the machine sleeps or is off, nothing is checked,
    and `dexraflow status` (or the heartbeat) shows it."""
    mon = rules.get("monitor") or {}
    every = timedelta(minutes=int(every_minutes or mon.get("every_minutes") or 60))
    alerts = mon.get("alert_new_findings", True) is not False
    stop = {"now": False}

    def _stop(*_: Any) -> None:
        stop["now"] = True

    try:
        signal.signal(signal.SIGTERM, _stop)
    except (ValueError, OSError):      # not the main thread, or a platform without it
        pass
    out(f"Monitoring every {int(every.total_seconds() // 60)} minutes"
        + ("" if alerts else ", without messages for new problems") + ". Stop with Ctrl-C.")
    out("It checks only while this process runs; `dexraflow status` shows when the last check was.")
    failures, n, last = 0, 0, health.HEALTHY
    while True:
        done = tick(build, alerts=alerts, out=out, now=now, lock=lock, record=record)
        last = done["outcome"]
        failures = failures + 1 if last in (health.FAILED, health.PARTIAL) else 0
        n += 1
        if once or stop["now"] or (rounds is not None and n >= rounds):
            break
        wait, slept = next_wait(every, failures), 0.0
        while not stop["now"] and slept < wait:              # wake often enough to stop promptly
            step = min(5.0, wait - slept)
            sleep(step)
            slept += step
        if stop["now"]:
            break
    out("Monitoring stopped.")
    return health.EXIT_CODES[last] if once else 0
