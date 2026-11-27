"""The engine: follow every demo request, run the checks, and act (or only report).

Nothing here knows a specific check, CRM or lead source. For each lead it asks each
check whether it is due, then follows the mode in rules.yaml:
  off      report what it would do; change nothing and log nothing
  suggest  log the action, tell people, wait for `dexraflow apply <id>`
  auto     do it, log it, tell people

Every action is one row in the action log, at most one per (lead, check), so nothing is
ever done twice. Owner changes can be undone.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from . import checks as checks_pkg
from .capabilities import IN_WORDS, READ_REPLIES
from .checks import Check, NotUndoable
from .crm import CRM, CRMError, MissingScope, WriteRefused
from .notify import Notifier
from .storage import Storage
from .util import elapsed, iso, parse_ts, utcnow

log = logging.getLogger("dexraflow.engine")

BLOCKED = "blocked: missing scope"
DONE = ("applied", "undone", "skipped")
DT_FIELDS = ("submitted_at", "created_at", "started_at", "owner_assigned_at", "replied_at")


class ActionError(RuntimeError):
    pass


@dataclass
class Context:
    """What a check may use: the CRM, storage, rules and a few shared helpers."""
    crm: CRM
    storage: Storage
    notifier: Notifier
    rules: dict
    _owners: dict[str, str] | None = field(default=None, repr=False)

    def owners(self) -> dict[str, str]:
        if self._owners is None:
            try:
                self._owners = {str(k): v for k, v in self.crm.owners().items()}
            except CRMError as e:
                log.warning("could not read owners: %s", e)
                self._owners = {}
        return self._owners

    def owner_name(self, owner_id: str | None) -> str:
        if not owner_id:
            return "nobody"
        return self.owners().get(str(owner_id)) or f"owner {owner_id}"

    def link(self, row: dict) -> str:
        label = row.get("email") or row.get("contact_id") or "lead"
        url = self.crm.record_url(row["contact_id"]) if row.get("contact_id") else None
        return f"<{url}|{label}>" if url else label

    def next_owner(self, exclude: str | None = None) -> str | None:
        """The rotation entry after the owner Dexraflow assigned last; else the fallback owner."""
        rotation = self.rules.get("rotation_owner_ids") or []
        if rotation:
            last = next(((a.get("after_value") or {}).get("owner_id") for a in self.storage.list_actions()
                         if a["status"] == "applied" and (a.get("after_value") or {}).get("owner_id") in rotation), None)
            start = rotation.index(last) + 1 if last in rotation else 0
            for owner in rotation[start:] + rotation[:start]:
                if owner != exclude:
                    return owner
        fallback = self.rules.get("fallback_owner_id")
        return fallback if fallback and fallback != exclude else None

    def routed_owner(self, lead: dict) -> str | None:
        """The weekend or after-hours owner for this lead, if rules.yaml names one."""
        start = lead.get("started_at") or lead.get("created_at")
        if not start:
            return None
        local = start.astimezone(ZoneInfo(self.rules.get("timezone") or "UTC"))
        if local.weekday() >= 5 and self.rules.get("weekend_owner_id"):
            return self.rules["weekend_owner_id"]
        in_hours = local.weekday() < 5 and self.rules["business_hours_start"] <= local.hour < self.rules["business_hours_end"]
        if not in_hours and self.rules.get("after_hours_owner_id"):
            return self.rules["after_hours_owner_id"]
        return None


def lead_key(account_id: str, email: str) -> str:
    return f"{account_id}:{email.strip().lower()}"


def to_row(lead: dict) -> dict:
    row = {k: v for k, v in lead.items() if k != "values"}
    for k in DT_FIELDS:
        row[k] = iso(row.get(k))
    return row


def build_leads(ctx: Context, sources: list, now: datetime) -> list[dict]:
    """One lead per email: its form fill, its contact, its owner and its first logged reply."""
    since = now - timedelta(days=int(ctx.rules.get("lookback_days", 7)))
    account = ctx.crm.account_id
    submissions = sorted((s for src in sources for s in src.fetch(since, now, ctx) if s.get("email")),
                         key=lambda s: s["submitted_at"])
    by_email = {c["email"]: c for c in ctx.crm.contacts_created_between(since, now) if c.get("email")}
    known = {r["lead_key"]: r for r in ctx.storage.list_leads(since=since.isoformat(), limit=5000)}
    leads: dict[str, dict] = {}
    for s in submissions:                                  # the earliest submission starts the clock
        email = s["email"].lower()
        leads.setdefault(email, {
            "lead_key": lead_key(account, email), "account_id": account, "email": email, "contact_id": None,
            "source": s.get("source") or "Form", "submitted_at": s["submitted_at"], "created_at": None,
            "owner_id": None, "owner_name": None, "owner_assigned_at": None, "replied_at": None, "reply_kind": None,
            "origin": s.get("origin"), "fields": s.get("fields"), "values": s.get("values") or {}})
    for email, lead in leads.items():
        contact = by_email.get(email) or ctx.crm.contact_by_email(email)
        previous = known.get(lead["lead_key"]) or {}
        if contact:
            lead.update(contact_id=contact["id"], created_at=contact["created_at"], owner_id=contact.get("owner_id"),
                        owner_assigned_at=contact.get("owner_assigned_at") if contact.get("owner_id") else None)
            if lead["owner_id"]:
                lead["owner_name"] = ctx.owner_name(lead["owner_id"])
            if previous.get("replied_at"):
                lead.update(replied_at=parse_ts(previous["replied_at"]), reply_kind=previous.get("reply_kind"))
            elif ctx.crm.supports(READ_REPLIES):      # a reply counts from the request (or from contact creation, whichever is later)
                after = max(contact["created_at"], lead["submitted_at"] - timedelta(minutes=15))
                reply = ctx.crm.first_reply(contact["id"], after)
                if reply:
                    lead.update(replied_at=reply.get("at") or now, reply_kind=reply.get("kind"))
        lead["started_at"] = lead["submitted_at"] or lead["created_at"]
    return sorted(leads.values(), key=lambda l: l["started_at"], reverse=True)


class Engine:
    def __init__(self, ctx: Context, sources: list | None = None, checks: list[Check] | None = None):
        self.ctx, self.sources = ctx, sources or []
        self.checks = checks if checks is not None else checks_pkg.all_checks()

    def _check(self, name: str) -> Check:
        check = next((c for c in self.checks if c.name == name), None)
        if not check:
            raise ActionError(f"no check named '{name}' is installed")
        return check

    # -- the run ---------------------------------------------------------------
    def run(self, now: datetime | None = None, dry_run: bool = False) -> dict:
        """Returns {"leads": [...], "acted": [action rows], "would": [what an off rule or a dry
        run would do], "skipped": [checks the CRM connector cannot support, and why]}."""
        now = now or utcnow()
        leads = build_leads(self.ctx, self.sources, now)
        if not dry_run:
            for lead in leads:
                self.ctx.storage.upsert_lead(to_row(lead))
        report: dict[str, Any] = {"leads": leads, "acted": [], "would": [], "skipped": []}
        usable = []
        for check in self.checks:        # a check the connector cannot support is skipped, and said so
            missing = self.ctx.crm.missing(*check.requires)
            if missing:
                report["skipped"].append({"check": check.name, "action": check.action, "missing": missing,
                                          "reason": f"the {self.ctx.crm.name} connector cannot "
                                                    f"{' or '.join(IN_WORDS.get(m, m) for m in missing)}"})
            else:
                usable.append(check)
        for lead in leads:
            for check in usable:
                reason = check.due(lead, self.ctx.rules, now)
                if reason:
                    self._handle(lead, check, reason, dry_run, report)
        return report

    def _handle(self, lead: dict, check: Check, reason: str, dry_run: bool, report: dict) -> None:
        existing = self.ctx.storage.find_action(lead["lead_key"], check.name)
        mode = (self.ctx.rules.get("actions") or {}).get(check.action, "off")
        if existing:
            if existing["status"] == BLOCKED and existing["mode"] == "auto" and mode == "auto" and not dry_run:
                row = self.apply(existing["id"])           # the permission may have been added since
                if row["status"] != BLOCKED:
                    report["acted"].append(row)
            return
        if mode == "off" or dry_run:
            report["would"].append({"email": lead["email"], "check": check.name, "action": check.action,
                                    "reason": reason, "mode": mode})
            return
        before, after, problem = check.plan(self.ctx, lead)
        row, created = self.ctx.storage.add_action({
            "account_id": self.ctx.crm.account_id, "contact_id": lead.get("contact_id"), "email": lead["email"],
            "lead_key": lead["lead_key"], "check_name": check.name, "action": check.action,
            "before_value": before, "after_value": after, "mode": mode, "status": "suggested", "reason": reason})
        if not created:
            return
        if problem:
            row = self.ctx.storage.update_action(row["id"], status="skipped", note=problem)
            self._tell(row)
        elif mode == "auto" or not check.needs_approval(after):
            row = self.apply(row["id"])
        else:
            self._tell(row)
        report["acted"].append(row)

    # -- apply and undo (also used by the command line) -------------------------
    def apply(self, action_id: int | str) -> dict:
        row = self.ctx.storage.get_action(action_id)
        if not row:
            raise ActionError(f"action {action_id} not found")
        if row["status"] in DONE:
            return row                                     # idempotent: never act twice
        check = self._check(row["check_name"])
        try:
            changes = check.apply(self.ctx, row) or {}
        except MissingScope as e:
            first_time = row["status"] != BLOCKED
            row = self.ctx.storage.update_action(row["id"], status=BLOCKED, note=f"missing scope: {', '.join(e.scopes) or 'unknown'}")
            log.error("action %s blocked: add the scope %s to the CRM token, then run `dexraflow apply %s`",
                      row["id"], ", ".join(e.scopes), row["id"])
            if first_time:
                self._tell(row)
            return row
        except WriteRefused as e:
            log.error("action %s refused by the write guard: %s", row["id"], e)
            return self.ctx.storage.update_action(row["id"], status="refused", note=str(e))
        except CRMError as e:
            log.error("action %s failed: %s", row["id"], e)
            return self.ctx.storage.update_action(row["id"], status="failed", note=str(e)[:160])
        lead_update = changes.pop("lead_update", None)
        changes.setdefault("status", "applied")
        if changes["status"] == "applied":
            changes.setdefault("note", None)
        row = self.ctx.storage.update_action(row["id"], **changes)
        self._sync_lead(row, lead_update)
        self._tell(row)
        return row

    def undo(self, action_id: int | str) -> dict:
        row = self.ctx.storage.get_action(action_id)
        if not row:
            raise ActionError(f"action {action_id} not found")
        check = self._check(row["check_name"])
        if not check.undoable:
            raise ActionError(f"action {action_id} ({row['action']}) cannot be undone; only owner changes can")
        if row["status"] != "applied":
            raise ActionError(f"action {action_id} is '{row['status']}', there is nothing to undo")
        try:
            changes = check.undo(self.ctx, row) or {}
        except NotUndoable as e:
            raise ActionError(f"action {action_id}: {e}") from e
        except MissingScope as e:
            raise ActionError(f"undo blocked: missing scope {', '.join(e.scopes)}") from e
        except CRMError as e:
            raise ActionError(f"undo failed: {e}") from e
        row = self.ctx.storage.update_action(row["id"], status="undone")
        self._sync_lead(row, changes.get("lead_update"))
        self._tell(row)
        return row

    def _sync_lead(self, row: dict, update: dict | None) -> None:
        if update and self.ctx.storage.get_lead(row["lead_key"]):
            self.ctx.storage.upsert_lead({"lead_key": row["lead_key"], **update})

    # -- wording ---------------------------------------------------------------
    def describe(self, row: dict) -> str:
        """One plain line for the terminal and the scorecard."""
        title, _, _ = self._parts(row, row.get("email") or "lead")
        return f"{title}: {row['reason']}" + (f" ({row['note']})" if row.get("note") else "")

    def _parts(self, row: dict, link: str) -> tuple[str, str, str]:
        what, status, note = row["action"].replace("_", " "), row["status"], row.get("note") or ""
        if status == BLOCKED:
            scope = note.replace("missing scope: ", "")
            return ("Blocked: a CRM permission is missing",
                    f"Dexraflow could not {what} for {link} ({row['reason']}). The CRM token needs the scope `{scope}`.", "alert")
        if status in ("failed", "refused"):
            return f"Not done: {what} {status}", f"{link}: {row['reason']}. {note}".strip(), "alert"
        if status == "skipped":
            return "Skipped: no longer needed", f"{link}: {row['reason']}. {note[:1].upper() + note[1:]}.", "quiet"
        if status == "undone":
            previous = (row.get("before_value") or {}).get("owner_id")
            return "Undone", f"{link} is back with *{self.ctx.owner_name(previous)}*.", "quiet"
        title, sentence = self._check(row["check_name"]).wording(row, link, self.ctx)
        colour = "approval" if status == "suggested" else "alert" if row["action"] == "escalate" else "fixed"
        return title, sentence, colour

    def _tell(self, row: dict) -> None:
        title, sentence, colour = self._parts(row, self.ctx.link(row))
        rid, status = row["id"], row["status"]
        next_step = None
        if status == "suggested":
            next_step = f"*To approve:* `dexraflow apply {rid}`"
        elif status == BLOCKED:
            next_step = f"*To fix:* add the scope to the CRM token, then `dexraflow apply {rid}`"
        elif status == "applied" and self._check(row["check_name"]).undoable and (row.get("after_value") or {}).get("owner_id"):
            next_step = f"*To undo:* `dexraflow undo {rid}`"
        lead = self.ctx.storage.get_lead(row["lead_key"]) or {}
        started = parse_ts(lead.get("started_at"))
        after, before = row.get("after_value") or {}, row.get("before_value") or {}
        owner = None
        if after.get("owner_name"):
            owner = f"{before.get('owner_name') or 'Nobody'} → {after['owner_name']}" if after.get("owner_id") != before.get("owner_id") else after["owner_name"]
        facts = [("Lead", self.ctx.link(row)), ("Owner", owner), ("Why", row["reason"].capitalize()),
                 ("Waiting since the request", elapsed(utcnow() - started) if started else None), ("Form", lead.get("source"))]
        text = f"{title}. {sentence}" + (f" {next_step.replace('*', '')}" if next_step else "")
        self.ctx.notifier.send(text, {"title": title, "sentence": sentence, "facts": facts, "next_step": next_step,
                                      "footer": f"Dexraflow action {rid} · {row['mode']} mode", "colour": colour})
