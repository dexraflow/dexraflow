"""The scorecard: what happened to demo requests over the last days, from stored history."""
from __future__ import annotations

from datetime import datetime, timedelta
from statistics import median
from typing import Callable

from .storage import Storage
from .util import elapsed, parse_ts, utcnow

BLOCKED = "blocked: missing scope"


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

    did: dict[str, int] = {}
    for a in actions:
        if a["status"] == "applied":
            did[a["action"]] = did.get(a["action"], 0) + 1
    waiting = [{"email": l["email"], "owner": l.get("owner_name") or "No owner", "waiting": elapsed(now - l["_start"])}
               for l in sorted(leads, key=lambda l: l["_start"]) if not l.get("replied_at")]
    inside = sum(1 for m in to_reply if m <= window)
    reached = sum(1 for l in leads if l.get("contact_id"))
    return {
        "days": days, "window": _mins(window), "received": len(leads), "reached_crm": reached,
        "reached_share": _pct(reached, len(leads)),
        "median_owner": _mins(median(to_owner) if to_owner else None),
        "median_reply": _mins(median(to_reply) if to_reply else None),
        "answered_inside": _pct(inside, len(leads)), "answered_inside_n": inside,
        "by_owner": share("owner_name", "No owner"), "by_form": share("source", "Unknown"),
        "caught": len({a["lead_key"] for a in actions if a["status"] in ("applied", "suggested")}),
        "did": sorted(did.items(), key=lambda kv: -kv[1]),
        "pending": [{"id": a["id"], "text": describe(a) if describe else a["action"], "email": a.get("email")}
                    for a in actions if a["status"] == "suggested"],
        "blocked": sum(1 for a in actions if a["status"] == BLOCKED),
        "waiting": waiting, "waiting_total": len(waiting),
    }


def render(c: dict) -> str:
    lines = [f"Dexraflow scorecard, last {c['days']} days", "",
             f"  Demo requests received        {c['received']}",
             f"  Reached the CRM               {c['reached_crm']} ({c['reached_share']})",
             f"  Median time to owner          {c['median_owner']}",
             f"  Median time to first reply    {c['median_reply']}",
             f"  Answered inside {c['window']:<13} {c['answered_inside_n']} ({c['answered_inside']})",
             f"  Caught by Dexraflow           {c['caught']}",
             f"  Still with no logged reply    {c['waiting_total']}"]
    for title, rows in (("By owner", c["by_owner"]), ("By form", c["by_form"])):
        if rows:
            lines += ["", f"{title} (answered inside {c['window']})"]
            lines += [f"  {r['name']:<28} {r['inside']} of {r['requests']} ({r['share']})" for r in rows]
    if c["did"]:
        lines += ["", "What Dexraflow did"] + [f"  {name.replace('_', ' '):<28} {n}" for name, n in c["did"]]
    if c["blocked"]:
        lines += ["", f"Blocked by a missing CRM permission: {c['blocked']}"]
    if c["pending"]:
        lines += ["", "Waiting for your approval"]
        lines += [f"  [{p['id']}] {p['email']}: {p['text']}   ->  dexraflow apply {p['id']}" for p in c["pending"]]
    if c["waiting"]:
        lines += ["", "Requests still with no logged reply"]
        lines += [f"  {w['email']:<40} {w['owner']:<20} {w['waiting']}" for w in c["waiting"][:15]]
        if c["waiting_total"] > 15:
            lines.append(f"  and {c['waiting_total'] - 15} more")
    return "\n".join(lines)
