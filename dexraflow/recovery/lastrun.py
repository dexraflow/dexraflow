"""Did the workflow run at all? A trigger that stopped leaves no failed execution, so nothing else here would notice.

n8n lists only what it keeps. So "it ran" is a fact, and "it did not run" is said only when n8n was seen to keep this
workflow's successful runs. Everything else is "cannot tell". Whether a workflow is switched on is not read: that would
need one more permission for the n8n key.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import ui
from ..util import parse_ts
from .ledger import Ledger
from .policy import Policy
from .sources import EvidenceSource, EvidenceUnavailable

RAN, NOT_RUN, CANNOT_TELL = "ran", "not_run", "cannot_tell"
EVER = datetime(1970, 1, 1, tzinfo=timezone.utc)
NEWEST, READ = 50, 10                   # how many runs are listed, and at most how many of them are opened
BY_HAND = ("manual", "evaluation", "retry")       # n8n's `mode` of a run that a person started. It says nothing about the trigger
QUIET = timedelta(hours=23)             # between two messages, as in `alerts`
SENT = "not_run_sent"
ON_PURPOSE = "If it was switched off on purpose, take `workflow.expect_run_every_hours` out of the policy."


@dataclass(frozen=True)
class LastRun:
    state: str                          # RAN, NOT_RUN or CANNOT_TELL
    hours: int                          # what the policy expects
    why: str
    execution: str = ""                 # the last run that n8n shows and no person started
    started_at: datetime | None = None
    workflow: str = ""                  # its name

    def as_json(self) -> dict:
        return {"state": self.state, "expected_every_hours": self.hours, "why": self.why, "last_execution": self.execution or None,
                "last_started_at": self.started_at.isoformat() if self.started_at else None}


def listed_ever(source: EvidenceSource, workflow_id: str) -> bool:
    """Does n8n show any execution of this workflow, however old, also one that still runs? It answers with an empty list for an id it does not have."""
    return bool(source.executions(workflow_id, EVER, 1).executions)


def nothing_listed(workflow_id: str) -> str:
    """For a person, when `listed_ever` says no. An empty list must not look like "all is well"."""
    return (f"n8n shows no execution of a workflow with the id {workflow_id}, however old. So nothing was checked. Compare `workflow.id` in the policy with the "
            "end of the workflow's address in n8n. If the id is right, the workflow never ran, or its executions were deleted or not saved: n8n lists only what it saves.")


def check(source: EvidenceSource, policy: Policy, now: datetime) -> LastRun:
    """For a policy with `expect_run_every_hours`."""
    hours, last, kept = policy.expect_run_every_hours, None, False

    def unknown(why: str) -> LastRun:
        return LastRun(CANNOT_TELL, hours, why, last.id if last else "", last.started_at if last else None, last.workflow_name if last else "")
    try:
        rows = source.executions(policy.workflow_id, EVER, NEWEST).executions
        if not rows:
            return unknown("n8n shows no run of this workflow at all. Check `workflow.id`. n8n also shows none when it never ran, or when its runs were deleted or not saved")
        for e in sorted((e for e in rows if e.started_at), key=lambda e: e.started_at or EVER, reverse=True)[:READ]:
            run = source.execution(e.id)
            if run.raw.get("mode") in BY_HAND or not run.started_at:
                continue
            last = last or run
            if run.started_at > now - timedelta(hours=hours):
                return LastRun(RAN, hours, "", run.id, run.started_at, run.workflow_name)
            if run.status == "success":
                kept = True
                break
    except EvidenceUnavailable as e:
        return unknown(f"n8n could not be read: {e}")
    if any(e.started_at is None for e in rows):
        return unknown("a run is queued in n8n, or has no start time")
    if last is None:
        return unknown("the newest runs that n8n shows were all started by hand")
    if last.unsaved:
        return unknown(f"n8n is told not to save the {last.unsaved} runs of this workflow")
    if not kept:
        return unknown("none of the newest runs that n8n shows was successful, so it may not save those")
    return LastRun(NOT_RUN, hours, f"no run started in the last {ui.plural(hours, 'hour')}", last.id, last.started_at, last.workflow_name)


def tell(seen: LastRun, policy: Policy, ledger: Ledger, notifier: Any) -> str:
    """One message that it did not run, and the same again after about a day. Only for NOT_RUN: a message about what is not known would come each day."""
    from .alerts import _plain, channel_name
    channel = channel_name(notifier)
    before = [parse_ts(e["at"]) for e in ledger.events_named(SENT) if (e["channel"], e["workflow"], e["last"]) == (channel, policy.workflow_id, seen.execution)]
    if before and before[-1] and ledger.now() - before[-1] < QUIET:
        return "already_sent"
    if not notifier.send(f"Dexraflow: the n8n workflow {_plain(seen.workflow or policy.workflow_id)} did not run. {said(seen)}\nThis check changed nothing."):
        return "failed"
    ledger.event(SENT, channel=channel, workflow=policy.workflow_id, last=seen.execution)
    return "sent"


def said(seen: LastRun) -> str:
    """For a person. It holds no value and no address."""
    at = f"execution {seen.execution}, started {seen.started_at.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC" if seen.started_at else ""
    if seen.state == RAN:
        return f"The workflow runs. The last one is {at}."
    last = f" The last one that n8n shows is {at}." if at else ""
    if seen.state == CANNOT_TELL:
        return f"Whether the workflow ran in the last {ui.plural(seen.hours, 'hour')} cannot be told: {seen.why}.{last}"
    return f"{seen.why[:1].upper()}{seen.why[1:]}.{last} Look in n8n whether it is switched on, its trigger works, and it still saves successful runs. {ON_PURPOSE}"
