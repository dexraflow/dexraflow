"""The scorecard: what happened to demo requests over the last days, from stored history.

How the counts fit together:
  * "Reached the CRM" counts requests that have a contact. It also says how many of those
    only have one because Dexraflow created it.
  * "What Dexraflow did" counts actions. An action that was done and later undone still
    counts as done, and the number undone is shown.
  * "Caught by Dexraflow" counts requests: those with at least one action done or waiting
    for approval. One request can have several actions, so the line states both numbers.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import html
from pathlib import Path
from statistics import median
from typing import Callable

from . import ui
from .audit_report import CSS
from .storage import Storage
from .util import elapsed, parse_ts, utcnow

BLOCKED = "blocked: missing scope"
DONE = ("applied", "undone")       # an undone action was done first, so it still counts as done


def _mins(v: float | None) -> str:
    if v is None:
        return "n/a"
    if v < 1:
        return f"{int(round(v * 60))} sec"
    return f"{v:.0f} min" if v < 120 else f"{v / 60:.1f} h"


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "n/a"


def weekly(storage: Storage, rules: dict, now: datetime | None = None, days: int = 7,
           describe: Callable[[dict], str] | None = None) -> dict:
    now = now or utcnow()
    since = now - timedelta(days=days)
    window = float(rules["reply_window_minutes"])
    leads = []
    for row in storage.list_leads(since=since.isoformat(), limit=5000):
        start = parse_ts(row.get("started_at"))
        if start and start <= now:
            leads.append({**row, "_start": start})
    actions = storage.list_actions(limit=5000, since=since.isoformat())

    def minutes(lead: dict, key: str) -> float | None:
        t = parse_ts(lead.get(key))
        return max(0.0, (t - lead["_start"]).total_seconds() / 60) if t else None

    to_owner = [m for l in leads if (m := minutes(l, "owner_assigned_at")) is not None]
    to_reply = [m for l in leads if (m := minutes(l, "replied_at")) is not None]

    def share(key: str, missing: str) -> list[dict]:
        groups: dict[str, list[dict]] = {}
        for l in leads:
            groups.setdefault(l.get(key) or missing, []).append(l)
        out = []
        for name, ls in sorted(groups.items()):
            inside = sum(1 for l in ls if (m := minutes(l, "replied_at")) is not None and m <= window)
            out.append({"name": name, "requests": len(ls), "inside": inside, "share": _pct(inside, len(ls))})
        return out

    # Every count below is about the requests of this period, so the lines can be compared.
    # An action on an older request is not mixed in; it is counted on a line of its own.
    in_period = {l["lead_key"] for l in leads}
    mine = [a for a in actions if a["lead_key"] in in_period]
    did: dict[str, int] = {}
    for a in mine:
        if a["status"] in DONE:
            did[a["action"]] = did.get(a["action"], 0) + 1
    created = {a["lead_key"] for a in mine if a["action"] == "create_contact" and a["status"] == "applied"}
    waiting = [{"email": l["email"], "owner": l.get("owner_name") or "No owner", "waiting": elapsed(now - l["_start"])}
               for l in sorted(leads, key=lambda l: l["_start"]) if not l.get("replied_at")]
    inside = sum(1 for m in to_reply if m <= window)
    reached = sum(1 for l in leads if l.get("contact_id"))
    return {
        "days": days, "window": _mins(window), "received": len(leads), "reached_crm": reached,
        "reached_share": _pct(reached, len(leads)),
        "created_by_dexraflow": sum(1 for l in leads if l.get("contact_id") and l["lead_key"] in created),
        "median_owner": _mins(median(to_owner) if to_owner else None),
        "median_reply": _mins(median(to_reply) if to_reply else None),
        "answered_inside": _pct(inside, len(leads)), "answered_inside_n": inside,
        "by_owner": share("owner_name", "No owner"), "by_form": share("source", "Unknown"),
        "caught": len({a["lead_key"] for a in mine if a["status"] in (*DONE, "suggested")}),
        "did": sorted(did.items(), key=lambda kv: (-kv[1], kv[0])),
        "actions_done": sum(did.values()),
        "actions_undone": sum(1 for a in mine if a["status"] == "undone"),
        "actions_waiting": sum(1 for a in mine if a["status"] == "suggested"),
        "older_requests_acted_on": len({a["lead_key"] for a in actions if a["status"] in (*DONE, "suggested")} - in_period),
        "pending": [{"id": a["id"], "text": describe(a) if describe else a["action"], "email": a.get("email")}
                    for a in actions if a["status"] == "suggested"],
        "blocked": sum(1 for a in actions if a["status"] == BLOCKED),
        "waiting": waiting, "waiting_total": len(waiting),
    }


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _caught(c: dict) -> str:
    """Requests caught, and how that number relates to the list of actions below it."""
    waiting = c["actions_waiting"]
    if not c["caught"]:
        return "0 requests"
    parts = [f"{_plural(c['actions_done'], 'action')} done"]
    if waiting:
        parts.append(f"{waiting} waiting for approval")
    return f"{_plural(c['caught'], 'request')}: {' and '.join(parts)} (a request can have more than one)"


def _metrics(c: dict) -> list[str]:
    return [f"  Demo requests received        {c['received']}",
             f"  Reached the CRM               {c['reached_crm']} ({c['reached_share']}; {c['created_by_dexraflow']} created by Dexraflow)",
             f"  Median time to owner          {c['median_owner']}",
             f"  Median time to first reply    {c['median_reply']}",
             f"  Answered inside {c['window']:<13} {c['answered_inside_n']} ({c['answered_inside']})",
             f"  Caught by Dexraflow           {_caught(c)}",
             f"  Still with no logged reply    {c['waiting_total']}"]


def _breakdown(c: dict) -> list[str]:
    lines: list[str] = []
    for title, rows in (("By owner", c["by_owner"]), ("By form", c["by_form"])):
        if rows:
            lines += ["", f"{title} (answered inside {c['window']})"]
            lines += [f"  {r['name']:<28} {r['inside']} of {r['requests']} ({r['share']})" for r in rows]
    if c["did"]:
        lines += ["", "What Dexraflow did (actions; an undone action still counts as done)"]
        lines += [f"  {name.replace('_', ' '):<28} {n}" for name, n in c["did"]]
        lines += [f"  {'total':<28} {c['actions_done']}" + (f" (of these, {c['actions_undone']} undone afterwards)" if c["actions_undone"] else "")]
    if c["older_requests_acted_on"]:
        lines += ["", f"Not counted above: actions in this period on {_plural(c['older_requests_acted_on'], 'older request')}, "
                      f"received before the last {c['days']} days."]
    if c["blocked"]:
        lines += ["", f"Blocked by a missing CRM permission: {c['blocked']}"]
    return lines[1:] if lines[:1] == [""] else lines


def _pending(c: dict) -> list[str]:
    return [f"  [{p['id']}] {p['email']}: {p['text']}   ->  dexraflow apply {p['id']}" for p in c["pending"]]


def _waiting(c: dict) -> list[str]:
    lines = [f"  {w['email']:<40} {w['owner']:<20} {w['waiting']}" for w in c["waiting"][:15]]
    if c["waiting_total"] > 15:
        lines.append(f"  and {c['waiting_total'] - 15} more")
    return lines


def render(c: dict) -> str:
    """The scorecard as one block of text (used by the demo and by `ask`'s tests)."""
    lines = [f"Dexraflow scorecard, last {c['days']} days", ""] + _metrics(c)
    breakdown = _breakdown(c)
    if breakdown:
        lines += [""] + breakdown
    if c["pending"]:
        lines += ["", "Waiting for your approval"] + _pending(c)
    if c["waiting"]:
        lines += ["", "Requests still with no logged reply"] + _waiting(c)
    return "\n".join(lines)


def verdict(c: dict) -> tuple[str, str]:
    """(one sentence, tone) for the scorecard."""
    n, days = c["received"], c["days"]
    if not n:
        return f"No demo requests arrived in the last {days} days.", ui.WARN
    answered = f"{c['answered_inside_n']} of {ui.plural(n, 'request')} in the last {days} days were answered inside {c['window']}"
    if c["blocked"]:
        return f"{answered}, and {ui.plural(c['blocked'], 'action')} {'is' if c['blocked'] == 1 else 'are'} blocked by a missing CRM permission.", ui.BAD
    if c["waiting_total"]:
        return f"{answered}; {c['waiting_total']} still {'has' if c['waiting_total'] == 1 else 'have'} no logged reply.", ui.WARN
    return f"{answered}, and every one got a logged reply.", ui.GOOD


def next_step(c: dict) -> tuple[str, str]:
    if c["pending"]:
        return f"dexraflow apply {c['pending'][0]['id']}", "approve the action that is waiting"
    if c["blocked"]:
        return "dexraflow doctor", "see which permission is missing"
    if c["waiting_total"]:
        return "dexraflow run --dry-run", "see what Dexraflow would do about the requests with no reply"
    if not c["received"]:
        return "dexraflow doctor", "check that your forms are connected"
    return "dexraflow suggest", "look for rule changes in your history"


def present(c: dict, with_next: bool = True) -> str:
    """The scorecard as a result: verdict, summary, worth following up, details, next."""
    text, tone = verdict(c)
    follow = (["Waiting for your approval"] + _pending(c) if c["pending"] else []) + \
             (([""] if c["pending"] else []) + ["Still with no logged reply"] + _waiting(c) if c["waiting"] else [])
    command, why = next_step(c) if with_next else (None, "")
    return "\n".join(ui.result(text, tone, _metrics(c), summary_title=f"Dexraflow scorecard, last {c['days']} days",
                               follow=("Worth following up", follow), details=_breakdown(c),
                               next_command=command, next_why=why))


def write_html(c: dict, path: Path | str) -> None:
    """One self-contained HTML page from `scorecard.weekly()`.
    It loads nothing from the network. The file contains contact data."""
    e = html.escape
    summary, _ = verdict(c)
    out = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>Dexraflow scorecard</title>",
        f"<style>{CSS}</style></head><body><main>",
        f"<h1>Dexraflow scorecard, last {e(str(c['days']))} days</h1>",
        f"<p class='sub'>{e(summary)}</p>",
        "<p class='warn'>This file contains contact data (email addresses). Keep it on your machine and share it with care.</p>",
        "<h2>Summary</h2><table>",
        f"<tr><td>Demo requests received</td><td class='n'>{c['received']}</td></tr>",
        f"<tr><td>Reached the CRM</td><td class='n'>{c['reached_crm']} ({e(c['reached_share'])}; {c['created_by_dexraflow']} created by Dexraflow)</td></tr>",
        f"<tr><td>Median time to owner</td><td class='n'>{e(c['median_owner'])}</td></tr>",
        f"<tr><td>Median time to first reply</td><td class='n'>{e(c['median_reply'])}</td></tr>",
        f"<tr><td>Answered inside {e(c['window'])}</td><td class='n'>{c['answered_inside_n']} ({e(c['answered_inside'])})</td></tr>",
        f"<tr><td>Caught by Dexraflow</td><td class='n'>{e(_caught(c))}</td></tr>",
        f"<tr><td>Still with no logged reply</td><td class='n'>{c['waiting_total']}</td></tr>",
        "</table>",
    ]
    for title, rows in (("By owner", c["by_owner"]), ("By form", c["by_form"])):
        if rows:
            out.append(f"<h2>{e(title)} (answered inside {e(c['window'])})</h2>")
            out.append("<div class='scroll'><table><tr><th>Name</th><th class='n'>Inside</th><th class='n'>Requests</th><th class='n'>Share</th></tr>")
            out += [
                f"<tr><td>{e(r['name'])}</td><td class='n'>{r['inside']}</td><td class='n'>{r['requests']}</td><td class='n'>{e(r['share'])}</td></tr>"
                for r in rows
            ]
            out.append("</table></div>")
    if c["did"]:
        out.append("<h2>What Dexraflow did (actions; an undone action still counts as done)</h2>")
        out.append("<table><tr><th>Action</th><th class='n'>Count</th></tr>")
        out += [f"<tr><td>{e(name.replace('_', ' '))}</td><td class='n'>{n}</td></tr>" for name, n in c["did"]]
        total_note = f" (of these, {c['actions_undone']} undone afterwards)" if c["actions_undone"] else ""
        out.append(f"<tr><td><b>total</b></td><td class='n'><b>{c['actions_done']}</b>{e(total_note)}</td></tr></table>")
    if c["older_requests_acted_on"]:
        out.append(
            f"<p class='sub'>Not counted above: actions in this period on "
            f"{e(_plural(c['older_requests_acted_on'], 'older request'))}, "
            f"received before the last {e(str(c['days']))} days.</p>"
        )
    if c["blocked"]:
        out.append(f"<p class='warn'>Blocked by a missing CRM permission: {c['blocked']}</p>")
    if c["pending"]:
        out.append("<h2>Waiting for your approval</h2><div class='scroll'><table><tr><th>ID</th><th>Email</th><th>Action</th></tr>")
        out += [
            f"<tr><td>{e(str(p['id']))}</td><td>{e(p['email'] or '')}</td><td>{e(p['text'])}</td></tr>"
            for p in c["pending"]
        ]
        out.append("</table></div>")
    if c["waiting"]:
        out.append("<h2>Requests still with no logged reply</h2><div class='scroll'><table><tr><th>Email</th><th>Owner</th><th class='n'>Waiting</th></tr>")
        out += [
            f"<tr><td>{e(w['email'])}</td><td>{e(w['owner'])}</td><td class='n'>{e(w['waiting'])}</td></tr>"
            for w in c["waiting"][:15]
        ]
        out.append("</table></div>")
        if c["waiting_total"] > 15:
            out.append(f"<p class='sub'>and {c['waiting_total'] - 15} more</p>")
    out.append("</main></body></html>")
    Path(path).write_text("\n".join(out), encoding="utf-8")
