"""The look-back audit: what happened to demo requests before Dexraflow was installed.

  collect()   read submissions, contacts, owners, logged replies and deals (read-only)
  classify()  one record per person, with a leak class and a forward trace
  seed()      store the audited requests as history, flagged as backfilled

Strictly read-only towards the CRM and Slack: the CRM is wrapped in `ReadOnlyCRM`, which
exposes read methods only, and no notifier is ever built. Nothing leaves this machine and
no AI model is called. Every number in the result is a count of `records`.

An interrupted audit continues where it stopped: each finished piece is saved in a local
state file next to the database, which is deleted when the audit completes.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from . import promises, ui
from .capabilities import READ_DEALS, READ_REPLIES, ConnectorError
from .crm import CRM, MissingScope
from .engine import lead_key
from .storage import Storage
from .util import parse_ts, utcnow

MIN_DAYS, MAX_DAYS, DEFAULT_DAYS = 7, 365, 90
LEAKS = ("never_contact", "no_owner", "no_reply", "late_owner", "late_reply")
CLASS_WORDS = {
    "never_contact": "Never became a contact",
    "no_owner": "Contact with no owner",
    "no_reply": "No logged reply",
    "late_owner": "Owner assigned late",
    "late_reply": "Reply later than the reply window",
    "ok": "Answered in time",
    "recent": "Too recent to judge",
}
TRACE_WORDS = {"deal": "later became a deal", "contacted": "contacted another way or late", "lost": "no further activity"}
READ_METHODS = ("owners", "contacts_created_between", "contact_by_email", "contact_by_id", "contacts_by_emails",
                "first_reply", "first_replies", "deals_for", "record_url", "form_submissions", "form_name", "supports", "missing")
Progress = Callable[[str], None]


class AuditError(RuntimeError):
    pass


class ReadOnlyCRM:
    """A CRM connector with the writes taken away. The audit only ever holds this."""

    def __init__(self, crm: CRM):
        object.__setattr__(self, "_crm", crm)

    def __getattr__(self, name: str) -> Any:
        if name in READ_METHODS or name in ("name", "account_id", "capabilities", "scope_gaps", "status"):
            return getattr(self._crm, name)
        raise AuditError(f"the look-back audit is read-only: it may not use '{name}' on the CRM connector")

    def __setattr__(self, name: str, value: Any) -> None:
        raise AuditError("the look-back audit is read-only")


# ---------------------------------------------------------------- settings
def settings(rules: dict, extra_domains: list[str] | None = None) -> dict:
    """The audit's settings from rules.yaml (`audit:`), with defaults."""
    raw = rules.get("audit") or {}
    domains = [str(d).strip().lower().lstrip("@") for d in (raw.get("internal_domains") or []) + list(extra_domains or [])]
    return {"internal_domains": sorted({d for d in domains if d}),
            "exclude_emails": sorted({str(e).strip().lower() for e in raw.get("exclude_emails") or [] if e}),
            "late_owner_hours": float(raw.get("late_owner_hours", 24)),
            "reply_window_minutes": float(rules["reply_window_minutes"]),
            "form_to_contact_minutes": float(rules["form_to_contact_minutes"]),
            "grace_minutes_no_owner": float(rules["grace_minutes_no_owner"])}


def check_days(days: int) -> int:
    if not MIN_DAYS <= int(days) <= MAX_DAYS:
        raise AuditError(f"--days must be between {MIN_DAYS} and {MAX_DAYS}, not {days}")
    return int(days)


# ---------------------------------------------------------------- state file (resume)
def _dump(o: Any) -> Any:
    if isinstance(o, datetime):
        return {"__t": o.isoformat()}
    raise TypeError(type(o).__name__)


def _load(d: dict) -> Any:
    return parse_ts(d["__t"]) if set(d) == {"__t"} else d


class State:
    """Finished pieces of a running audit, in a local JSON file. It holds contact data, so
    it is removed as soon as the audit completes."""

    def __init__(self, path: Path | None, params: dict, fresh: bool = False):
        self.path, self.params, self.data, self.resumed = path, params, {}, False
        if path and path.exists() and not fresh:
            try:
                saved = json.loads(path.read_text(encoding="utf-8"), object_hook=_load)
            except (ValueError, OSError):
                saved = {}
            same = {k: v for k, v in (saved.get("params") or {}).items() if k != "until"} == {k: v for k, v in params.items() if k != "until"}
            started = parse_ts((saved.get("params") or {}).get("until"))
            if same and started and timedelta(0) <= parse_ts(params["until"]) - started < timedelta(hours=24):
                self.params, self.data, self.resumed = saved["params"], saved.get("data") or {}, True

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def put(self, key: str, value: Any) -> None:
        self.data[key] = value
        if self.path:
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps({"params": self.params, "data": self.data}, default=_dump), encoding="utf-8")
            tmp.replace(self.path)

    def finish(self) -> None:
        if self.path and self.path.exists():
            self.path.unlink()


def _chunks(items: list, size: int) -> list[list]:
    return [items[i:i + size] for i in range(0, len(items), size)]


# ---------------------------------------------------------------- collect
def estimate(crm: Any, people: int) -> tuple[int, int]:
    """(requests to the CRM, minutes), a rough figure from the number of people found."""
    bulk = type(getattr(crm, "_crm", crm)).contacts_by_emails is not CRM.contacts_by_emails
    if bulk:        # batch reads: 100 contacts a request, then a few requests per 100 for replies and deals
        calls = math.ceil(people / 100) * (1 + 3 * 2 + 2) + 2
    else:           # one request per person for the contact, and up to two more
        calls = people * 3 + 2
    return calls, max(1, math.ceil(calls * 0.5 / 60))


def _label(src: Any, part: str, ctx: Any) -> str:
    """How a source names one of its pieces. A source written before labels could read
    anything takes no `ctx`."""
    try:
        return src.part_label(part, ctx)
    except TypeError:
        return src.part_label(part)


def collect(crm: CRM, sources: list, storage: Storage, rules: dict, days: int = DEFAULT_DAYS, now: datetime | None = None,
            state_path: Path | None = None, fresh: bool = False, progress: Progress = lambda s: None) -> dict:
    """Read everything the audit needs. Returns {"since", "until", "submissions", "contacts",
    "owners", "replies", "deals", "limits", "forms"}. Only reads are made."""
    days = check_days(days)
    ro = ReadOnlyCRM(crm)
    ctx = SimpleNamespace(crm=ro, storage=storage, rules=rules, notifier=None)
    parts = [(src, part) for src in sources for part in src.parts(ctx)]
    state = State(state_path, {"days": days, "until": (now or utcnow()).isoformat(), "account": str(crm.account_id),
                               "parts": [f"{s.name}:{p}" for s, p in parts]}, fresh)
    until = parse_ts(state.params["until"])
    since = until - timedelta(days=days)
    if state.resumed:
        progress(f"Continuing the audit that was interrupted ({len(state.data)} piece(s) already read).")
    limits: dict[str, Any] = {"replies": ro.supports(READ_REPLIES), "deals": ro.supports(READ_DEALS), "notes": []}

    # 1. submissions, one piece per form or source
    submissions: list[dict] = []
    empty: list[str] = []
    kinds: dict[str, str] = {}           # label -> "form" or "source"
    n_forms = sum(1 for src, _ in parts if getattr(src, "kind", "source") == "form")
    what = " and ".join(x for x in (ui.plural(n_forms, "form") if n_forms else "",
                                     ui.plural(len(parts) - n_forms, "source") if len(parts) - n_forms else "") if x) or "no form or source"
    progress(f"Reading submissions from {what}, {since:%d %b %Y} to {until:%d %b %Y}.")
    for n, (src, part) in enumerate(parts, 1):
        kind = getattr(src, "kind", "source")
        label = _label(src, part, ctx)                       # a HubSpot form's name, read once
        kinds[label] = kind
        key = f"subs:{src.name}:{part}"
        got = state.get(key)
        if got is None:
            got = [{**s, "form": s.get("form") or s.get("source") or src.name} for s in src.fetch_part(part, since, until, ctx)
                   if s.get("email") and s.get("submitted_at")]
            state.put(key, got)
        submissions += got
        for s in got:
            kinds.setdefault(s["form"], kind)
        if not got:
            empty.append(label)
        progress(f"  {kind} {n} of {len(parts)} ({label}): {ui.plural(len(got), 'submission')}")
    emails = sorted({s["email"].strip().lower() for s in submissions})
    calls, minutes = estimate(ro, len(emails))
    progress(f"{ui.plural(len(submissions), 'submission')} from {ui.plural(len(emails), 'person', 'people')}. "
             f"Next: about {ui.plural(calls, 'request')} to the CRM, roughly {ui.plural(minutes, 'minute')}.")

    # 2. owners and contacts
    owners = state.get("owners")
    if owners is None:
        owners = {str(k): v for k, v in ro.owners().items()}
        state.put("owners", owners)
    contacts: dict[str, dict] = state.get("contacts") or {}
    done = set(state.get("contacts_done") or [])
    todo = [e for e in emails if e not in done]
    for chunk in _chunks(todo, 100):
        contacts.update({k.lower(): v for k, v in ro.contacts_by_emails(chunk).items()})
        done.update(chunk)
        state.put("contacts", contacts)
        state.put("contacts_done", sorted(done))
        progress(f"  contacts: {len(done)} of {len(emails)} people looked up")

    # 3. logged replies: the first one after each person's first submission
    first: dict[str, datetime] = {}
    for s in submissions:
        e = s["email"].strip().lower()
        first[e] = min(first.get(e, s["submitted_at"]), s["submitted_at"])
    replies: dict[str, dict] = state.get("replies") or {}
    ids = list(dict.fromkeys(c["id"] for _, c in sorted(contacts.items())))      # one contact can hold several addresses
    if limits["replies"]:
        done = set(state.get("replies_done") or [])
        wanted: dict[str, datetime] = {}
        for e, c in sorted(contacts.items()):
            if e in first and c["id"] not in done:
                after = max(c["created_at"] or first[e], first[e] - timedelta(minutes=15))
                wanted[c["id"]] = min(after, wanted.get(c["id"], after))    # two addresses of one contact: the earlier request
        for chunk in _chunks(list(wanted.items()), 100):
            replies.update(ro.first_replies(chunk))
            done.update(cid for cid, _ in chunk)
            state.put("replies", replies)
            state.put("replies_done", sorted(done))
            progress(f"  logged replies: {len(done)} of {len(ids)} contacts checked")
        gaps = sorted(getattr(crm, "scope_gaps", None) or [])
        if gaps:
            limits["notes"].append(f"Some replies could not be read: the CRM token lacks the scope(s) {', '.join(gaps)}.")
    # (a CRM that cannot read replies is named in the coverage, from its declared promises)

    # 4. deals (optional)
    deals: dict[str, list[dict]] = state.get("deals") or {}
    if limits["deals"]:
        done = set(state.get("deals_done") or [])
        todo = [cid for cid in ids if cid not in done]
        try:
            for chunk in _chunks(todo, 100):
                deals.update(ro.deals_for(chunk))
                done.update(chunk)
                state.put("deals", deals)
                state.put("deals_done", sorted(done))
                progress(f"  deals: {len(done)} of {len(ids)} contacts checked")
        except MissingScope as e:
            limits["deals"] = False
            limits["notes"].append(f"Deals could not be read: the CRM token lacks the scope {', '.join(e.scopes)}. "
                                   "The audit cannot tell which lost requests later became a deal.")
    else:
        limits["notes"].append(f"The {crm.name} connector cannot read deals, so the audit cannot tell which requests later became a deal.")
    result = {"since": since, "until": until, "days": days, "account_id": str(crm.account_id), "submissions": submissions,
              "contacts": contacts, "owners": owners, "replies": replies, "deals": deals, "limits": limits,
              "forms": sorted({s["form"] for s in submissions} | {f"{label} (no submissions)" for label in empty}),
              "form_notes": [note for src in sources for note in (getattr(src, "notes", None) or [])],
              "tool_notes": promises.tool_notes([crm, *sources]),
              "promise_notes": promises.coverage([crm, *sources]),
              "kinds": {**kinds, **{f"{label} (no submissions)": kinds.get(label, "source") for label in empty}},
              "connected": [f"{s.name}:{p}" for s, p in parts], "url": ro.record_url, "state": state}
    return result


# ---------------------------------------------------------------- classify
def _excluded(email: str, cfg: dict) -> bool:
    return email in cfg["exclude_emails"] or email.rsplit("@", 1)[-1] in cfg["internal_domains"]


def classify(data: dict, cfg: dict) -> dict:
    """One record per person. Each request is counted once, in the first leak class that applies."""
    until: datetime = data["until"]
    by_person: dict[str, list[dict]] = {}
    for s in sorted(data["submissions"], key=lambda s: s["submitted_at"]):
        by_person.setdefault(s["email"].strip().lower(), []).append(s)
    records, excluded = [], 0
    for email, subs in by_person.items():
        if _excluded(email, cfg):
            excluded += 1
            continue
        start = subs[0]["submitted_at"]
        age = (until - start).total_seconds() / 60
        c = data["contacts"].get(email)
        reply = data["replies"].get(c["id"]) if c else None
        rec: dict[str, Any] = {
            "email": email, "form": subs[0]["form"], "source": subs[0].get("source") or subs[0]["form"],
            "origin": subs[0].get("origin"), "fields": subs[0].get("fields"),
            "submitted_at": start, "repeats": len(subs) - 1, "contact_id": c["id"] if c else None,
            "created_at": c["created_at"] if c else None, "owner_id": (c or {}).get("owner_id"),
            "owner_name": data["owners"].get(str(c["owner_id"]), f"owner {c['owner_id']}") if c and c.get("owner_id") else None,
            "owner_assigned_at": c.get("owner_assigned_at") if c and c.get("owner_id") else None,
            "replied_at": reply["at"] if reply else None, "reply_kind": reply.get("kind") if reply else None,
            "deal_id": None, "url": data["url"](c["id"]) if c else None}
        owner_minutes = (rec["owner_assigned_at"] - start).total_seconds() / 60 if rec["owner_assigned_at"] else None
        reply_minutes = (rec["replied_at"] - start).total_seconds() / 60 if rec["replied_at"] else None
        if not c:
            cls = "never_contact" if age > cfg["form_to_contact_minutes"] else "recent"
        elif not rec["owner_id"]:
            cls = "no_owner" if age > cfg["grace_minutes_no_owner"] else "recent"
        elif not data["limits"]["replies"]:
            cls = "late_owner" if owner_minutes is not None and owner_minutes > cfg["late_owner_hours"] * 60 else "ok"
        elif reply_minutes is None:
            cls = "no_reply" if age > cfg["reply_window_minutes"] else "recent"
        elif owner_minutes is not None and owner_minutes > cfg["late_owner_hours"] * 60:
            cls = "late_owner"
        elif reply_minutes > cfg["reply_window_minutes"]:
            cls = "late_reply"
        else:
            cls = "ok"
        rec["class"] = cls
        rec["trace"] = None
        if cls in LEAKS:      # forward trace: what happened afterwards
            later = [d for d in data["deals"].get(c["id"], []) if not d.get("created_at") or d["created_at"] >= start - timedelta(minutes=15)] if c else []
            if later:
                rec["trace"], rec["deal_id"] = "deal", later[0]["id"]
            elif rec["replied_at"]:
                rec["trace"] = "contacted"
            else:
                rec["trace"] = "lost"
        records.append(rec)
    records.sort(key=lambda r: r["submitted_at"], reverse=True)

    def counts(rows: list[dict]) -> dict:
        return {"people": len(rows), "submissions": sum(1 + r["repeats"] for r in rows), "repeats": sum(r["repeats"] for r in rows),
                "reached_crm": sum(1 for r in rows if r["contact_id"]), "got_owner": sum(1 for r in rows if r["owner_id"]),
                "got_reply": sum(1 for r in rows if r["replied_at"]),
                "classes": {k: sum(1 for r in rows if r["class"] == k) for k in (*LEAKS, "ok", "recent")},
                "trace": {k: sum(1 for r in rows if r["trace"] == k) for k in TRACE_WORDS},
                "leaked": sum(1 for r in rows if r["class"] in LEAKS)}

    def group(key: Callable[[dict], str]) -> dict[str, dict]:
        groups: dict[str, list[dict]] = {}
        for r in records:
            groups.setdefault(key(r), []).append(r)
        return {k: counts(v) for k, v in sorted(groups.items())}

    return {"since": data["since"], "until": until, "days": data["days"], "account_id": data["account_id"],
            "forms": data["forms"], "form_notes": data.get("form_notes") or [], "kinds": data.get("kinds") or {},
            "tool_notes": data.get("tool_notes") or [], "promise_notes": data.get("promise_notes") or [],
            "connected": data["connected"], "limits": data["limits"], "settings": cfg,
            "submissions_read": len(data["submissions"]), "excluded": excluded, "totals": counts(records),
            "by_form": group(lambda r: r["form"]), "by_month": group(lambda r: r["submitted_at"].strftime("%Y-%m")),
            "records": records}


def value_estimate(result: dict, deal_rate: float | None, deal_value: float | None) -> dict | None:
    """Only with the user's own two figures. There are no default figures."""
    if deal_rate is None and deal_value is None:
        return None
    if deal_rate is None or deal_value is None:
        raise AuditError("For an estimate give both --deal-rate (your lead-to-deal rate, e.g. 0.2 or 20%) and --deal-value.")
    if not 0 < deal_rate <= 1 or deal_value <= 0:
        raise AuditError("--deal-rate must be above 0 and at most 1 (or 100%), and --deal-value must be above 0.")
    lost = result["totals"]["trace"]["lost"]
    return {"lost": lost, "deal_rate": deal_rate, "deal_value": deal_value, "estimate": lost * deal_rate * deal_value}


def parse_rate(text: str | None) -> float | None:
    if text is None:
        return None
    try:
        t = text.strip()
        return float(t[:-1]) / 100 if t.endswith("%") else float(t)
    except ValueError as e:
        raise AuditError(f"--deal-rate must be a number such as 0.2 or 20%, not {text!r}") from e


# ---------------------------------------------------------------- seed the history
def seed(result: dict, storage: Storage) -> int:
    """Store every audited request as history, flagged as backfilled. Running it again
    updates the same rows. Backfilled requests never trigger actions (see Engine._backfilled)."""
    cutoff = result["until"].isoformat()
    for r in result["records"]:
        row = {"lead_key": lead_key(result["account_id"], r["email"]), "account_id": result["account_id"], "email": r["email"],
               "contact_id": r["contact_id"], "source": r["source"], "submitted_at": r["submitted_at"].isoformat(),
               "created_at": r["created_at"].isoformat() if r["created_at"] else None,
               "started_at": r["submitted_at"].isoformat(), "owner_id": r["owner_id"], "owner_name": r["owner_name"],
               "owner_assigned_at": r["owner_assigned_at"].isoformat() if r["owner_assigned_at"] else None,
               "replied_at": r["replied_at"].isoformat() if r["replied_at"] else None, "reply_kind": r["reply_kind"],
               "backfilled": True, "backfilled_at": cutoff}
        if r.get("origin"):
            row.update(origin=r["origin"], fields=r.get("fields"))
        storage.upsert_lead(row)
    return len(result["records"])


def run_audit(crm: CRM, sources: list, storage: Storage, rules: dict, days: int = DEFAULT_DAYS, now: datetime | None = None,
              state_path: Path | None = None, fresh: bool = False, extra_domains: list[str] | None = None,
              save: bool = True, progress: Progress = lambda s: None) -> dict:
    """Collect, classify and (unless `save` is False) seed the history. Returns the result."""
    try:
        data = collect(crm, sources, storage, rules, days, now, state_path, fresh, progress)
    except ConnectorError as e:
        raise AuditError(f"The audit stopped: {e}. Nothing was changed. Run the same command again to continue.") from e
    result = classify(data, settings(rules, extra_domains))
    result["seeded"] = seed(result, storage) if save else 0
    data["state"].finish()
    return result
