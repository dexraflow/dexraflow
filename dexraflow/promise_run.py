"""Run the promise checks during `dexraflow run` and say what they found (#36).

A run already knows, for every demo request, when it was submitted, when its contact was
created, when it got an owner and when the first reply was logged. Those four times are
the events the declared promises need, so nothing new is read from any tool, and nothing
is written to one.

For each promise the connected CRM and lead sources declare (once per name):

  kept         none of the checks in promise_checks found anything
  broken       at least one did; each finding is reported
  not checked  a side of the promise cannot be supplied, and why (never a failure)

Requests stuck at a step that a per-request check already reports (no contact, no owner,
no reply) are not reported a second time here: that step is marked "covered by <check>".
The checks that look at the whole stream (nothing came out, volume dropped, fill rate low)
see what no per-request check can, so they are always reported.

Times are counted from the request, as the per-request checks count them: an input never
starts before the request did, and an output that already existed (an old contact, an owner
assigned long ago) counts as having come out when the input did. A promise is about whether
something follows, not about records older than the request.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from . import promise_checks
from .promises import Promise, coverage
from .util import parse_ts

# The lead field that holds each stream's time. A stream with no field here is not checked.
STREAM_FIELDS = {"form_submitted": "submitted_at", "contact_created": "created_at",
                 "owner_assigned": "owner_assigned_at", "reply_logged": "replied_at"}
# The rules.yaml key that sets each promise's window, so a promise and its check never disagree.
WINDOW_RULES = {"form_to_contact": "form_to_contact_minutes", "contact_to_owner": "grace_minutes_no_owner",
                "owner_to_reply": "reply_window_minutes"}
# The per-request check that already reports requests stuck at this promise's step.
COVERED_BY = {"form_to_contact": "form_no_contact", "contact_to_owner": "no_owner", "owner_to_reply": "no_reply_remind"}
BASELINE_WEEKS = 4


@dataclass(frozen=True)
class Result:
    name: str
    title: str
    status: str                              # "kept", "broken" or "not checked"
    findings: tuple[promise_checks.Finding, ...] = ()
    covered_by: str | None = None            # the check that reports this promise's stuck requests
    why: str | None = None                   # for "not checked": why

    def as_dict(self) -> dict:
        return {"name": self.name, "title": self.title, "status": self.status, "covered_by": self.covered_by,
                "why": self.why, "findings": [{"check": f.check, "text": f.text, "count": f.count} for f in self.findings]}


def declared(connectors: Iterable[object]) -> list[Promise]:
    """Every promise the connectors declare, once per name, in the order of the path: a
    promise comes right after the one whose output is its input (form fill, contact, owner,
    reply), and unconnected ones keep the order they were declared in."""
    seen: dict[str, Promise] = {}
    for c in connectors:
        for p in getattr(c, "promises", ()) or ():
            seen.setdefault(p.name, p)
    left, ordered = list(seen.values()), []
    while left:
        produced = {p.comes_out.stream for p in left}
        first = next((p for p in left if p.goes_in.stream not in produced), left[0])
        while first is not None:
            ordered.append(first)
            left.remove(first)
            first = next((p for p in left if p.goes_in.stream == first.comes_out.stream), None)
    return ordered


def _window(p: Promise, rules: dict) -> Promise:
    key = WINDOW_RULES.get(p.name)
    if key and rules.get(key) is not None:
        return p.with_window(max(1, round(float(rules[key]))))
    return p


def _time(lead: dict, field: str) -> datetime | None:
    value = lead.get(field)
    value = parse_ts(value) if isinstance(value, str) else value
    if value is None and field == "owner_assigned_at" and lead.get("owner_id"):
        # Some CRMs cannot say when the owner was assigned (Salesforce keeps it only in field history),
        # but the record has an owner: count it from when the record was created, so it reads as
        # owned instead of "not one owner assigned", and its reply is still checked.
        return _time(lead, "created_at")
    return value


def events(p: Promise, leads: Iterable[dict]) -> tuple[list, list]:
    """(ins, outs) for one promise, keyed by email, counted from the request."""
    in_field, out_field = STREAM_FIELDS[p.goes_in.stream], STREAM_FIELDS[p.comes_out.stream]
    ins, outs = [], []
    for lead in leads:
        start = _time(lead, "started_at")
        went_in = _time(lead, in_field)
        if not lead.get("email") or went_in is None:
            continue
        went_in = max(went_in, start) if start else went_in
        ins.append((lead["email"], went_in))
        came_out = _time(lead, out_field)
        if came_out is not None:
            outs.append((lead["email"], max(came_out, went_in)))
    return ins, outs


def _entry_promises(promises: list[Promise]) -> set[str]:
    """The promises that start the path: what goes in is not what another promise produces.
    Volume is judged on these only, so one drop in demo requests is reported once, not once per step."""
    produced = {p.comes_out.stream for p in promises}
    return {p.name for p in promises if p.goes_in.stream not in produced}


def daily_counts(p: Promise, stored: Iterable[dict], leads: Iterable[dict], tz: ZoneInfo) -> dict[date, int]:
    """How many requests went in on each day, from the lead history plus this run's leads."""
    by_key = {r["lead_key"]: r for r in stored if r.get("lead_key")}
    by_key.update({l["lead_key"]: l for l in leads if l.get("lead_key")})
    ins, _ = events(p, by_key.values())
    return promise_checks.counts_by_day(ins, tz)


def _supplied(p: Promise, connectors: list) -> str | None:
    """Why a side of this promise cannot be checked, or None when both sides can."""
    for side in (p.goes_in, p.comes_out):
        if side.stream not in STREAM_FIELDS:
            return f"A run does not read \"{side.event}\", so the promise \"{p.title}\" was not checked."
    return next((s for s in coverage(connectors) if f"\"{p.title}\"" in s), None)


def check_all(crm: Any, sources: list, leads: list[dict], stored: list[dict], rules: dict, now: datetime,
              enabled_checks: Iterable[str]) -> list[Result]:
    """Every declared promise, kept, broken or not checked. Reads only the leads given."""
    connectors = [c for c in [crm, *sources] if c is not None]
    promises = [_window(p, rules) for p in declared(connectors)]
    entry = _entry_promises(promises)
    enabled = set(enabled_checks)
    tz = ZoneInfo(rules.get("timezone") or "UTC")
    day = (now.astimezone(tz) - timedelta(days=1)).date()        # the last finished day
    out: list[Result] = []
    for p in promises:
        why = _supplied(p, connectors)
        if why:
            out.append(Result(p.name, p.title, "not checked", why=why))
            continue
        ins, outs = events(p, leads)
        counts = daily_counts(p, stored, leads, tz) if p.name in entry else None
        found = promise_checks.check(p, ins, outs, now, counts, day if counts is not None else None)
        covered = COVERED_BY.get(p.name) if COVERED_BY.get(p.name) in enabled else None
        if covered:
            found = [f for f in found if f.check != "stuck"]
        out.append(Result(p.name, p.title, "broken" if found else "kept", tuple(found), covered))
    return out


def lines(results: list[dict]) -> list[str]:
    """The Promises section of `dexraflow run`, one line per promise and per finding."""
    out = []
    for r in results:
        if r["status"] == "not checked":
            out.append(f"  {r['title']}: not checked. {r['why']}")
            continue
        covered = f" Stuck requests: covered by {r['covered_by']}." if r.get("covered_by") else ""
        out.append(f"  {r['title']}: {r['status']}.{covered}")
        out += [f"    {f['text']}" for f in r["findings"]]
    return out


def slack_text(result: dict, finding: dict) -> str:
    """One message per broken promise and finding: counts only, no names and no addresses."""
    return (f"Promise broken: {result['title']}. {finding['text']} "
            "Dexraflow changed nothing for this; look at the tool that should have done it.")


def message_key(day: date, result: dict, finding: dict) -> str:
    """At most one message per promise, finding and day, however often the run is scheduled."""
    return f"promise:{day.isoformat()}:{result['name']}:{finding['check']}"
