"""What a check or a run found, and how healthy the monitoring itself is.

A run ends in one of five outcomes, and only one of them means "nothing is wrong":

  healthy       requests were checked and none is stuck
  findings      at least one request is stuck
  partial       something outside failed, so some requests could not be checked
  insufficient  there was nothing to check, so nothing could be verified
  failed        the check itself failed (for example the CRM refused the key)

A failed or partial run is never reported as healthy, and no run with zero requests is
either: "nothing to check" is not the same as "nothing is wrong".

Plain functions over the engine's report and the stored run history. No network.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .util import parse_ts

HEALTHY, FINDINGS, PARTIAL, INSUFFICIENT, FAILED = "healthy", "findings", "partial", "insufficient", "failed"
OUTCOMES = (HEALTHY, FINDINGS, PARTIAL, INSUFFICIENT, FAILED)
EXIT_CODES = {HEALTHY: 0, FAILED: 1, PARTIAL: 3, INSUFFICIENT: 4, FINDINGS: 5}
GTM_IDS = {"form_no_contact": "GTM-001", "no_owner": "GTM-002", "no_reply_remind": "GTM-003",
           "no_reply_escalate": "GTM-004"}
IN_WORDS = {HEALTHY: "no reliability failures detected", FINDINGS: "reliability failures detected",
            PARTIAL: "the check partly failed, so the result is not verified",
            INSUFFICIENT: "not enough data to verify anything", FAILED: "the check failed to run"}
CANNOT_SEE = ("\"No logged reply\" means no email, call or meeting is recorded on the contact in the CRM. "
              "A reply made elsewhere and never logged looks the same.",
              "Only connected lead sources are checked. A request from a form or tool that is not connected is "
              "not seen, and a form fill the CRM filed as spam is not returned by its API.")


def findings_from(report: dict) -> list[dict]:
    """One finding per stuck request and check, from a run's report (acted, would and waiting)."""
    out: dict[str, dict] = {}
    rows = [(r.get("lead_key"), r.get("check_name"), r) for r in report.get("acted") or []]
    rows += [(r.get("lead_key"), r.get("check"), r) for r in [*(report.get("would") or []), *(report.get("waiting") or [])]]
    for lead_key, check, r in rows:
        if not lead_key or not check:
            continue
        key = f"{lead_key}|{check}"
        out[key] = {"key": key, "email": r.get("email"), "check_name": check, "action": r.get("action"),
                    "reason": r.get("reason") or "", "gtm": GTM_IDS.get(check, "")}
    return list(out.values())


def outcome(report: dict | None, error: BaseException | None = None, sources_ready: bool = True) -> tuple[str, str]:
    """(outcome, why in plain words) for one run."""
    if error is not None or report is None:
        return FAILED, f"the check could not run ({type(error).__name__ if error else 'no result'})"
    skipped = report.get("skipped_items") or []
    found = findings_from(report)
    if skipped:
        return PARTIAL, (f"{len(skipped)} item(s) could not be read because something outside failed"
                         + (f"; {len(found)} problem(s) found in the rest" if found else ""))
    if found:
        return FINDINGS, f"{len(found)} problem(s) in {len({f['email'] for f in found})} request(s)"
    if not report.get("leads"):
        if not sources_ready:
            return INSUFFICIENT, ("no lead source is set up, so no requests were read. List your demo forms "
                                  "under hubspot_form_ids (`dexraflow connect hubspot` can pick them) or send leads "
                                  "to the inbound webhook")
        return INSUFFICIENT, f"no demo requests arrived in the last {report.get('days') or 'few'} days, so there was nothing to check"
    return HEALTHY, f"{len(report['leads'])} request(s) checked, none stuck"


def sources_ready(rules: dict) -> bool:
    """True when at least one lead source can produce requests with this configuration."""
    import os
    names = [str(s) for s in rules.get("sources") or []]
    if "hubspot_forms" in names and rules.get("hubspot_form_ids"):
        return True
    if "webhook" in names and os.environ.get("LEAD_WEBHOOK_SECRET"):
        return True
    return any(n not in ("hubspot_forms", "webhook") for n in names)


def stale_after(rules: dict) -> timedelta:
    mon = rules.get("monitor") or {}
    every = int(mon.get("every_minutes") or 60)
    return timedelta(minutes=int(mon.get("stale_after_minutes") or every * 2 + 10))


def status(runs: list[dict], rules: dict, now: datetime, queued_messages: int = 0) -> dict:
    """The monitoring's own health from the stored runs (newest first).

    Returns {state, text, last_run, last_success, failures_in_a_row, queued_messages}, where state is
    one of: never (nothing has run yet), stale (no successful run for too long), failing (the
    last run failed or partly failed), ok."""
    last = runs[0] if runs else None
    ok_runs = [r for r in runs if r.get("outcome") in (HEALTHY, FINDINGS, INSUFFICIENT)]
    last_success = ok_runs[0] if ok_runs else None
    streak = 0
    for r in runs:
        if r.get("outcome") in (FAILED, PARTIAL):
            streak += 1
        else:
            break
    info = {"last_run": last, "last_success": last_success, "failures_in_a_row": streak,
            "queued_messages": queued_messages, "stale_after_minutes": int(stale_after(rules).total_seconds() // 60)}
    if not last:
        return {**info, "state": "never", "text": "Nothing has run yet. Run `dexraflow check`, or start `dexraflow monitor`."}
    when = parse_ts(last_success.get("finished_at")) if last_success else None
    if when is None or now - when > stale_after(rules):
        since = f"since {when.isoformat(timespec='minutes')}" if when else "ever"
        return {**info, "state": "stale",
                "text": f"No successful check {since}. Reliability is not being verified right now."}
    if streak:
        return {**info, "state": "failing",
                "text": f"The last {streak} check(s) failed or partly failed. The last result cannot be trusted."}
    return {**info, "state": "ok", "text": f"Monitoring is working. The last check: {IN_WORDS[last['outcome']]}."}


def run_row(kind: str, started: datetime, finished: datetime, result: str, why: str, report: dict | None,
            new: int = 0, resolved: int = 0, code: str | None = None) -> dict[str, Any]:
    """The row stored for one run. Counts and codes only: no names, emails or record ids."""
    return {"kind": kind, "started_at": started.isoformat(), "finished_at": finished.isoformat(), "outcome": result,
            "why": why, "requests": len((report or {}).get("leads") or []),
            "findings": len(findings_from(report or {})), "new_findings": new, "resolved_findings": resolved,
            "skipped_items": len((report or {}).get("skipped_items") or []), "code": code}
