"""Tell people when the same step of a workflow keeps failing.

It counts runs, not records: repairing a contact does not make its failure go away. Only the step
that failed counts, not the steps after it that never ran, so one cause gives one alert. A message
names the workflow, the step and the cause, never a contact, a value or an error text.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .. import ui
from ..errors import mask
from ..util import parse_ts
from . import classify as c
from .ledger import Ledger
from .model import FAILED, INCOMPLETE, PLACE, RECOVERED, REPORTED_SUCCESS, Execution, digest, place
from .reconcile import Reconciliation

DEFAULT_AFTER = 3
QUIET = timedelta(hours=23)         # between two messages about one problem. Under a day, so that a daily cron job never comes too early
MAX_LINES = 5
SENT = "alert_sent"
_ADDRESS = re.compile(r"\S*://\S+|\S+@\S+|\bwww\.\S+|\b[\w-]+(?:\.[\w-]+)+(?::\d+)?/\S*|\b[\w-]+:\d+/\S*|\b(?:localhost|[\w-]+(?:\.[\w-]+)+):\d+")


@dataclass(frozen=True)
class Recurring:
    instance: str                   # which n8n server: two of them can use the same ids
    workflow_id: str
    workflow_name: str
    step: str                       # empty: n8n does not show which one
    cause: str                      # a failure class
    runs: tuple[str, ...]           # the first execution of each run: a retry is not a second failure
    latest: str                     # the newest execution that shows this cause, to look at
    covered: bool                   # the policy describes this step, so it writes to HubSpot
    kind: str = ""                  # ENROLL or MESSAGE when the policy says that this step writes to lemlist or Slack

    @property
    def fix(self) -> str:
        if self.cause == c.MISSING:
            return f"n8n calls this step successful, but {place(self.kind)} does not show the result. Check what the step sends"
        advice = c.defect(self.cause, self.kind) or "Open the execution in n8n to see why"
        return advice if self.covered else advice.replace("the HubSpot credential", "the credential of this node")

    @property
    def key(self) -> tuple[str, str, str, str]:
        return self.instance, self.workflow_id, digest(self.step)[:16], self.cause

    def as_json(self) -> dict:
        return {"workflow": self.workflow_id, "name": self.workflow_name, "step": self.step or None, "cause": self.cause, "runs": len(self.runs),
                "latest_execution": self.latest, "fix": self.fix}


def _age(e: Execution) -> tuple[float, str]:
    return e.started_at.timestamp() if e.started_at else 0, e.id.zfill(20)


def causes(result: Reconciliation, ledger: Ledger, since: datetime) -> dict[tuple[str, str], Execution]:
    """(step, failure class) of everything that went wrong by itself in one run and its retries,
    each with the newest execution that shows it. A retry of an older run brings that one along:
    what failed before `since` is not news."""
    ex = result.execution
    if not ex.fetched:              # n8n did not answer: that is no failure of the workflow
        return {}
    kinds = {f.step: f.kind for f in result.findings if f.kind in PLACE}
    out = {(s.name, c.classify_step(s, kinds.get(s.name, ""))[0]): e for e in sorted((ex, *(e for e in ex.earlier if e.started_at and e.started_at >= since)), key=_age)
           for s in (*(e.whole or e).steps.values(), *e.steps.values()) if s.state == FAILED}
    for f in result.findings:       # n8n called it a success, and HubSpot showed that it was not
        if f.execution_state != REPORTED_SUCCESS:
            continue
        cause = f.failure_class if f.verification == INCOMPLETE else (ledger.operation(f.key) or {}).get("silent") if f.recovery == RECOVERED else ""
        if cause:                   # after a repair: as it was before it
            out.setdefault((f.step, cause), ex)
    if ex.item and any(s.state == FAILED for s in (ex.whole or ex).steps.values()):       # it failed at another lead, which is looked at too
        return out
    return out or ({("", c.UNSUPPORTED): ex} if ex.status in ("error", "crashed") else {})


def recurring(found: list[Reconciliation], ledger: Ledger, covered: set[str], after: int, since: datetime) -> list[Recurring]:
    """The problems seen in at least `after` runs, the most frequent first."""
    groups: dict[tuple[str, str], list[tuple[str, Execution]]] = {}
    for r in found:
        for problem, shown in causes(r, ledger, since).items():
            groups.setdefault(problem, []).append((r.execution.root_id or r.execution.id, shown))
    out = []
    for (step, cause), seen in groups.items():
        runs = sorted({run for run, _ in seen})
        last = max((e for _, e in seen), key=_age)
        if len(runs) >= after:
            kind = next((f.kind for r in found for f in r.findings if f.step == step and f.kind in PLACE), "")
            out.append(Recurring(last.instance, last.workflow_id, last.workflow_name, step, cause, tuple(runs), last.id, step in covered, kind))
    return sorted(out, key=lambda x: (-len(x.runs), x.step, x.cause))


def due(problems: list[Recurring], ledger: Ledger, after: int, channel: str) -> list[Recurring]:
    """Those to tell people about now: not told in this channel in the last day, and
    `after` runs that no earlier message counted. A message has room for a few, so the ones never
    told come first, then the ones told longest ago."""
    told: dict[tuple, tuple[Any, set[str]]] = {}
    for e in ledger.events_named(SENT):              # oldest first
        if e["channel"] != channel:
            continue
        key = (e["instance"], e["workflow"], e["step_id"], e["cause"])
        told[key] = (parse_ts(e["at"]), told.get(key, (None, set()))[1] | set(e["runs"]))
    out: list[tuple[float, Recurring]] = []
    for p in problems:
        at, counted = told.get(p.key, (None, set()))
        if (at is None or ledger.now() - at >= QUIET) and len(set(p.runs) - counted) >= after:
            out.append((at.timestamp() if at else 0.0, p))
    return [p for _, p in sorted(out, key=lambda x: x[0])]


def _plain(value: str) -> str:
    """A name from the workflow editor, for a message. Without keys, email and web addresses, and
    without < and >, which Slack reads as a mention or a link."""
    from .cli import text
    return text(_ADDRESS.sub("[address]", mask(value, emails=True).replace("<", " ").replace(">", " ")), 80)


def message(problems: list[Recurring], hours: int) -> str:
    first = problems[0]
    lines = [f"Dexraflow: the n8n workflow {_plain(first.workflow_name or first.workflow_id)} keeps failing in the same way. In the last {ui.plural(hours, 'hour')}:"]
    for p in problems[:MAX_LINES]:
        where = _plain(p.step) if p.step else "A step that n8n does not name"
        lines.append(f"- {where}: {ui.plural(len(p.runs), 'run')}, {c.CLASSES[p.cause].title.lower()}. {p.fix}. Latest execution: {_plain(p.latest)}")
    if len(problems) > MAX_LINES:
        lines.append(f"- and {len(problems) - MAX_LINES} more")
    lines.append(f"This check changed nothing in HubSpot or n8n. Look at one with `dexraflow recovery inspect --execution-id {_plain(first.latest)}`")
    return "\n".join(lines)


def channel_name(notifier: Any) -> str:
    return str(getattr(notifier, "name", ""))


def tell(problems: list[Recurring], ledger: Ledger, notifier: Any, hours: int) -> bool:
    """Send one message, and remember it only when it was taken: a lost one is sent again by the
    next round. Only the problems it names are remembered. False when it could not be sent."""
    if not notifier.send(message(problems, hours)):
        return False
    for p in problems[:MAX_LINES]:
        instance, workflow, step_id, _ = p.key
        ledger.event(SENT, channel=channel_name(notifier), instance=instance, workflow=workflow, step=_plain(p.step), step_id=step_id, cause=p.cause, runs=list(p.runs))
    return True
