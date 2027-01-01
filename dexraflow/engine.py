"""The engine: follow every demo request, run the checks, and act (or only report).

Nothing here knows a specific check, CRM or lead source. For each lead it asks each
check whether it is due, then follows the mode in rules.yaml:
  off      report what it would do; change nothing and log nothing
  suggest  log the action, tell people, wait for `dexraflow apply <id>`
  auto     do it, log it, tell people

Every action is one row in the action log, at most one per (lead, check), so nothing is
ever done twice. A lead is one email address; a reminder or an escalation also covers the
contact's other addresses (`once_per_contact`). Owner changes can be undone.

When something outside fails, the run does not stop halfway: the item is skipped, recorded
and reported, and the rest continues. An action is marked "applying" before the CRM is
touched, so a run that dies in the middle leaves a record of exactly where it stopped.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import requests

from . import checks as checks_pkg
from .capabilities import IN_WORDS, READ_REPLIES, ConnectorError
from .errors import CATALOG, code_of, mask
from .checks import Check, NotUndoable
from .crm import CRM, CRMError, MissingScope, WriteRefused
from .notify import ConsoleNotifier, Notifier
from .storage import Storage
from .util import elapsed, iso, parse_ts, utcnow

log = logging.getLogger("dexraflow.engine")

BLOCKED = "blocked: missing scope"
APPLYING = "applying"                    # set just before the CRM is touched; left behind only by a run that died
DONE = ("applied", "undone", "skipped")
OUTSIDE = (ConnectorError, requests.RequestException)    # a connector or the network failed: skip the item, go on
MAX_TRIES = 5                            # how often a failed action is tried again by later runs
NOTHING_CHANGED = "Nothing was changed in the CRM. It is safe to try again."
MAYBE_CHANGED = "It is not known whether the change reached the CRM. Look at the record before trying again."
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
    _status: dict[str, bool] | None = field(default=None, repr=False)      # owner id -> active; None: not read yet
    _names: dict[str, str] = field(default_factory=dict, repr=False)       # every owner's name, deactivated ones too
    skipped_owners: dict[str, str] = field(default_factory=dict, repr=False)   # owner id -> why it was passed over

    def owners(self) -> dict[str, str]:
        if self._owners is None:
            try:
                self._owners = {str(k): v for k, v in self.crm.owners().items()}
            except CRMError as e:
                log.warning("could not read owners: %s", e)
                self._owners = {}
        return self._owners

    def owner_status(self) -> dict[str, bool] | None:
        """{owner id: active} from the CRM, or None when the CRM could not say."""
        if self._status is None:
            try:
                listed = self.crm.owner_list()
                self._status = {o.id: o.active for o in listed}
                self._names = {o.id: o.name for o in listed}
            except CRMError as e:
                log.warning("could not read the owners list: %s", e)
                self._status = {}
        return self._status or None

    def unavailable(self, owner_id: str | None) -> str | None:
        """Why this owner cannot be given a lead now ("deactivated" or "missing"), or None.
        When the CRM cannot list its owners, nobody is passed over."""
        status = self.owner_status()
        if not owner_id or status is None:
            return None
        if owner_id not in status:
            return "missing"
        return None if status[owner_id] else "deactivated"

    def _usable(self, owner_id: str | None) -> bool:
        why = self.unavailable(owner_id)
        if why:
            self.skipped_owners[str(owner_id)] = why
        return why is None

    def configured_unavailable(self) -> dict[str, str]:
        """Every owner rules.yaml names (rotation, fallback, weekend, after hours) that cannot get leads."""
        named = [*(self.rules.get("rotation_owner_ids") or []),
                 *(self.rules.get(k) for k in ("fallback_owner_id", "weekend_owner_id", "after_hours_owner_id"))]
        return {str(o): why for o in dict.fromkeys(x for x in named if x) if (why := self.unavailable(str(o)))}

    def slack_mention(self, owner_id: str | None) -> str | None:
        """"<@U0123ABCD>" for a rep rules.yaml maps to a Slack user (slack_user_ids), else None."""
        uid = (self.rules.get("slack_user_ids") or {}).get(str(owner_id)) if owner_id else None
        return f"<@{uid}>" if uid else None

    def owner_name(self, owner_id: str | None) -> str:
        if not owner_id:
            return "nobody"
        return self.owners().get(str(owner_id)) or self._names.get(str(owner_id)) or f"owner {owner_id}"

    def link(self, row: dict) -> str:
        label = row.get("email") or row.get("contact_id") or "lead"
        url = self.crm.record_url(row["contact_id"]) if row.get("contact_id") else None
        return f"<{url}|{label}>" if url else label

    def next_owner(self, exclude: str | None = None) -> str | None:
        """The rotation entry after the owner Dexraflow assigned last; else the fallback owner.
        An owner who is deactivated or no longer in the CRM is passed over (and remembered in
        `skipped_owners` for the run's output); the order of the rotation does not change."""
        rotation = self.rules.get("rotation_owner_ids") or []
        if rotation:
            last = next(((a.get("after_value") or {}).get("owner_id") for a in self.storage.list_actions()
                         if a["status"] == "applied" and (a.get("after_value") or {}).get("owner_id") in rotation), None)
            start = rotation.index(last) + 1 if last in rotation else 0
            for owner in rotation[start:] + rotation[:start]:
                if owner != exclude and self._usable(owner):
                    return owner
        fallback = self.rules.get("fallback_owner_id")
        return fallback if fallback and fallback != exclude and self._usable(fallback) else None

    def routed_owner(self, lead: dict) -> str | None:
        """The weekend or after-hours owner for this lead, if rules.yaml names one."""
        start = lead.get("started_at") or lead.get("created_at")
        if not start:
            return None
        local = start.astimezone(ZoneInfo(self.rules.get("timezone") or "UTC"))
        if local.weekday() >= 5 and self.rules.get("weekend_owner_id"):
            owner = self.rules["weekend_owner_id"]
            return owner if self._usable(owner) else None             # passed over: the rotation decides
        in_hours = local.weekday() < 5 and self.rules["business_hours_start"] <= local.hour < self.rules["business_hours_end"]
        if not in_hours and self.rules.get("after_hours_owner_id"):
            owner = self.rules["after_hours_owner_id"]
            return owner if self._usable(owner) else None
        return None


def lead_key(account_id: str, email: str) -> str:
    return f"{account_id}:{email.strip().lower()}"


def to_row(lead: dict) -> dict:
    row = {k: v for k, v in lead.items() if k != "values"}
    for k in DT_FIELDS:
        row[k] = iso(row.get(k))
    return row


def skip(kind: str, name: str, error: BaseException) -> dict:
    """A record of one item a run could not handle: what it was, the error code, and why."""
    code = code_of(error)
    log.error("code=%s skipped %s: %s", code, kind, type(error).__name__)       # no lead data in the log
    return {"kind": kind, "name": name, "code": code, "type": CATALOG[code][0], "reason": mask(str(error))[:200]}


def build_leads(ctx: Context, sources: list, now: datetime, skipped: list | None = None,
                since: datetime | None = None) -> list[dict]:
    """One lead per email: its form fill, its contact, its owner and its first logged reply.

    The period starts `lookback_days` before `now`, or at `since` when one is given
    (`dexraflow run --dry-run --since`).

    With a `skipped` list, a source or a lead that cannot be read is put on that list and left
    out, and the rest are returned. Without one, the first failure is raised.
    A lead whose contact could not be looked up is never treated as "has no contact".
    """
    since = since or now - timedelta(days=int(ctx.rules.get("lookback_days", 7)))
    account = ctx.crm.account_id
    found: list[dict] = []
    for src in sources:
        try:
            found += [s for s in src.fetch(since, now, ctx) if s.get("email")]
        except OUTSIDE as e:
            if skipped is None:
                raise
            skipped.append(skip("lead source", getattr(src, "name", "source"), e))
    submissions = sorted(found, key=lambda s: s["submitted_at"])
    try:
        by_email = {c["email"]: c for c in ctx.crm.contacts_created_between(since, now) if c.get("email")}
    except OUTSIDE as e:
        if skipped is None:
            raise
        skipped.append(skip("contact list", ctx.crm.name, e))
        by_email = {}
    known = {r["lead_key"]: r for r in ctx.storage.list_leads(since=since.isoformat(), limit=5000)}
    leads: dict[str, dict] = {}
    for s in submissions:                                  # the earliest submission starts the clock
        email = s["email"].lower()
        leads.setdefault(email, {
            "lead_key": lead_key(account, email), "account_id": account, "email": email, "contact_id": None,
            "source": s.get("source") or "Form", "submitted_at": s["submitted_at"], "created_at": None,
            "owner_id": None, "owner_name": None, "owner_assigned_at": None, "replied_at": None, "reply_kind": None,
            "origin": s.get("origin"), "fields": s.get("fields"), "values": s.get("values") or {}})
    unreadable: set[str] = set()
    for email, lead in leads.items():
        try:
            _fill(ctx, lead, by_email.get(email), known.get(lead["lead_key"]) or {}, now)
        except OUTSIDE as e:
            if skipped is None:
                raise
            skipped.append(skip("lead", email, e))
            unreadable.add(email)
    return sorted((l for e, l in leads.items() if e not in unreadable), key=lambda l: l["started_at"], reverse=True)


def _fill(ctx: Context, lead: dict, contact: dict | None, previous: dict, now: datetime) -> None:
    """Add the contact, the owner and the first logged reply to one lead."""
    contact = contact or ctx.crm.contact_by_email(lead["email"])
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


class Engine:
    def __init__(self, ctx: Context, sources: list | None = None, checks: list[Check] | None = None):
        self.ctx, self.sources = ctx, sources or []
        self.checks = checks if checks is not None else checks_pkg.all_checks()
        self.ran_at: datetime | None = None          # the time of the last run, for the promise checks after it

    def _check(self, name: str) -> Check:
        check = next((c for c in [*self.checks, *checks_pkg.all_checks()] if c.name == name), None)    # a check turned off can still be applied or undone
        if not check:
            raise ActionError(f"no check named '{name}' is installed")
        return check

    # -- the run ---------------------------------------------------------------
    def run(self, now: datetime | None = None, dry_run: bool = False, since: datetime | None = None) -> dict:
        """Returns {"leads": [...], "acted": [action rows], "would": [what an off rule or a dry
        run would do], "skipped": [checks the CRM connector cannot support, and why],
        "skipped_items": [sources and leads left out because something outside failed],
        "attention": [earlier actions that failed or were interrupted], "waiting": [requests still due
        for a check whose action was already handled: done, waiting for approval, or undone by
        the user; none is acted on again], "resent": number of
        kept messages delivered, "owners_passed_over": {owner id: "deactivated" | "missing"}
        for owners rules.yaml names who cannot be given leads}.
        `since` replaces `lookback_days` for this run only (`dexraflow run --dry-run --since`)."""
        now = self.ran_at = now or utcnow()
        self.ctx.storage.check()             # storage must work before anything is read or changed
        report: dict[str, Any] = {"leads": [], "acted": [], "would": [], "skipped": [], "skipped_items": [],
                                  "attention": [], "waiting": [], "resent": 0, "backfilled": 0}
        if not dry_run:
            report["resent"] = self.resend()
        leads = report["leads"] = build_leads(self.ctx, self.sources, now, report["skipped_items"], since)
        if not dry_run:
            for lead in leads:
                self.ctx.storage.upsert_lead(to_row(lead))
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
            if self._backfilled(lead):     # found by the look-back audit: reported there, never acted on
                report["backfilled"] += 1
                continue
            try:
                for check in usable:
                    reason = check.due(lead, self.ctx.rules, now)
                    if reason:
                        self._handle(lead, check, reason, dry_run, report)
            except OUTSIDE as e:             # this lead is left for the next run; the others go on
                report["skipped_items"].append(skip("lead", lead["email"], e))
        if report["skipped_items"] and not dry_run:
            self._tell_skipped(report["skipped_items"])
        report["owners_passed_over"] = {**self.ctx.configured_unavailable(), **self.ctx.skipped_owners}
        return report

    def check_promises(self, leads: list[dict], now: datetime, dry_run: bool) -> list[dict]:
        """Every declared promise, from the leads a run built; `dexraflow run` calls this after
        the run (#36). Reports only: nothing is written to any tool. Outside a dry run, each
        finding of a broken promise is sent once per day; which ones were sent is stored, so a
        run every hour repeats none. Only a real notifier such as Slack gets them: with the
        terminal notifier they are already in the run's Promises section."""
        from . import promise_run
        weeks = promise_run.BASELINE_WEEKS + 1
        stored = self.ctx.storage.list_leads(since=(now - timedelta(weeks=weeks)).isoformat(), limit=5000)
        results = [r.as_dict() for r in promise_run.check_all(
            self.ctx.crm, self.sources, leads, stored, self.ctx.rules, now,
            [c.name for c in self.checks if not self.ctx.crm.missing(*c.requires)])]
        if dry_run or isinstance(self.ctx.notifier, ConsoleNotifier):
            return results
        day = now.astimezone(ZoneInfo(self.ctx.rules.get("timezone") or "UTC")).date()
        for r in results:
            for f in r["findings"]:
                key = promise_run.message_key(day, r, f)
                if not self.ctx.storage.sent_before(key) and self._send(promise_run.slack_text(r, f), None):
                    self.ctx.storage.mark_sent(key)
        return results

    def _backfilled(self, lead: dict) -> bool:
        """True for a request the look-back audit recorded: one that arrived before the audit
        ran. A later request from the same person is a new request and is followed as usual."""
        stored = self.ctx.storage.get_lead(lead["lead_key"]) or {}
        cutoff = parse_ts(stored.get("backfilled_at")) if stored.get("backfilled") else None
        return bool(cutoff and lead.get("started_at") and lead["started_at"] <= cutoff)

    def resend(self) -> int:
        """Deliver messages an earlier run could not send. Stops at the first one that fails again."""
        sent = 0
        for m in self.ctx.storage.queued_messages():
            if not self._send(m["text"], m.get("card")):
                break
            self.ctx.storage.delete_message(m["id"])
            sent += 1
        return sent

    def _send(self, text: str, card: dict | None) -> bool:
        try:
            return bool(self.ctx.notifier.send(text, card))
        except Exception as e:               # a notifier must never stop the run
            log.error("code=%s the notifier failed: %s", code_of(e), type(e).__name__)
            return False

    def _tell_skipped(self, items: list[dict]) -> None:
        """One message with counts and error codes only: no names and no addresses."""
        counts: dict[str, int] = {}
        for i in items:
            counts[f"{i['code']} {i['type']}"] = counts.get(f"{i['code']} {i['type']}", 0) + 1
        what = ", ".join(f"{n} × {k}" for k, n in sorted(counts.items()))
        self._send(f"Dexraflow skipped {len(items)} item(s) in this run because something outside failed ({what}). "
                   f"Nothing was half-changed. They are picked up on the next run.", None)

    def _covered_by(self, lead: dict, check: Check) -> dict | None:
        """This check's action for another request of the same contact (one made under another of
        its email addresses), while that request has no logged reply. After a reply, a request
        that is still open is a new one and gets its own action."""
        for row in self.ctx.storage.list_actions(limit=5000):
            if row["check_name"] == check.name and row["lead_key"] != lead["lead_key"] and lead.get("contact_id") \
                    and (row.get("account_id"), str(row.get("contact_id"))) == (lead["account_id"], str(lead["contact_id"])) \
                    and not (self.ctx.storage.get_lead(row["lead_key"]) or {}).get("replied_at"):
                return row
        return None

    @staticmethod
    def _waiting(lead: dict, check: Check, existing: dict, reason: str) -> dict:
        return {"email": lead["email"], "lead_key": lead["lead_key"], "check": check.name, "action": check.action,
                "id": existing["id"], "status": existing["status"], "reason": reason, "note": existing.get("note")}

    def _handle(self, lead: dict, check: Check, reason: str, dry_run: bool, report: dict) -> None:
        own = self.ctx.storage.find_action(lead["lead_key"], check.name)
        existing = own or (self._covered_by(lead, check) if check.once_per_contact else None)
        mode = (self.ctx.rules.get("actions") or {}).get(check.action, "off")
        if existing:
            if not own:                  # the contact's other request has the action, and any retry of it
                report["waiting"].append(self._waiting(lead, check, existing, reason))
            elif existing["status"] == BLOCKED and existing["mode"] == "auto" and mode == "auto" and not dry_run:
                row = self.apply(existing["id"])           # the permission may have been added since
                if row["status"] != BLOCKED:
                    report["acted"].append(row)
            elif existing["status"] == "failed" and not existing.get("uncertain") and existing["mode"] == "auto" \
                    and mode == "auto" and not dry_run and int(existing.get("tries") or 1) < MAX_TRIES:
                row = self.apply(existing["id"])           # nothing was changed last time, so trying again is safe
                report["acted" if row["status"] != "failed" else "attention"].append(row)
            elif existing["status"] in ("failed", APPLYING):
                report["attention"].append(existing)
            else:                        # handled before (done, waiting for approval, undone...): never acted on twice
                report["waiting"].append(self._waiting(lead, check, existing, reason))
            return
        if mode == "off" or dry_run:
            report["would"].append({"email": lead["email"], "lead_key": lead["lead_key"], "check": check.name,
                                    "action": check.action, "reason": reason, "mode": mode})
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
    def apply(self, action_id: int | str, force: bool = False) -> dict:
        row = self.ctx.storage.get_action(action_id)
        if not row:
            raise ActionError(f"action {action_id} not found")
        if row["status"] in DONE:
            return row                                     # idempotent: never act twice
        check = self._check(row["check_name"])
        was = row["status"]
        if (was == APPLYING or row.get("uncertain")) and not check.retry_safe and not force:
            raise ActionError(f"action {action_id} ({row['action'].replace('_', ' ')}) was interrupted and may already have "
                              f"happened. Look at the record in the CRM. If it did not happen, run: dexraflow apply {action_id} --force")
        # Written before the CRM is touched: if storage fails here, nothing is changed; if the
        # process dies after here, the row says the action was in progress.
        row = self.ctx.storage.update_action(row["id"], status=APPLYING, tries=int(row.get("tries") or 0) + 1)
        try:
            changes = check.apply(self.ctx, row) or {}
        except MissingScope as e:
            first_time = was != BLOCKED
            row = self.ctx.storage.update_action(row["id"], status=BLOCKED, note=f"missing scope: {', '.join(e.scopes) or 'unknown'}")
            log.error("action %s blocked: add the scope %s to the CRM token, then run `dexraflow apply %s`",
                      row["id"], ", ".join(e.scopes), row["id"])
            if first_time:
                self._tell(row)
            return row
        except WriteRefused as e:
            log.error("code=DX302 action %s refused by the write guard", row["id"])
            return self.ctx.storage.update_action(row["id"], status="refused", note=str(e))
        except Exception as e:               # the CRM, the network, or a bug: record it, never leave it half-said
            uncertain = bool(getattr(e, "ambiguous", False)) or not isinstance(e, OUTSIDE)
            code = code_of(e)
            log.error("code=%s action %s failed (%s)", code, row["id"], type(e).__name__)
            return self.ctx.storage.update_action(
                row["id"], status="failed", uncertain=uncertain, error_code=code,
                note=f"{mask(str(e))[:160]}. {MAYBE_CHANGED if uncertain else NOTHING_CHANGED} "
                     f"The log entry was kept and no message was sent.")
        lead_update = changes.pop("lead_update", None)
        changes.setdefault("status", "applied")
        if changes["status"] == "applied":
            changes.setdefault("note", None)
        row = self.ctx.storage.update_action(row["id"], uncertain=False, error_code=None, **changes)
        self._sync_lead(row, lead_update)
        self._tell(row)
        return row

    def undo(self, action_id: int | str) -> dict:
        row = self.ctx.storage.get_action(action_id)
        if not row:
            raise ActionError(f"action {action_id} not found")
        check = self._check(row["check_name"])
        if not check.undoable:
            raise ActionError(f"action {action_id} ({row['action']}) cannot be undone; only owner changes and reminders can")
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
            return "Undone", self._check(row["check_name"]).undone_wording(row, link, self.ctx), "quiet"
        title, sentence = self._check(row["check_name"]).wording(row, link, self.ctx)
        colour = "approval" if status == "suggested" else "alert" if row["action"] == "escalate" else "fixed"
        return title, sentence, colour

    def _rep_mention(self, row: dict) -> str | None:
        """The Slack mention of the rep a message is about: the owner just assigned, the owner
        just reminded, or the rep an escalation just reassigned to. Only once it has happened."""
        if row["status"] != "applied" or row["action"] not in ("assign_owner", "remind_owner", "escalate"):
            return None
        return self.ctx.slack_mention((row.get("after_value") or {}).get("owner_id"))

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
        undone = status == "undone"
        if after.get("owner_name"):
            old, new = (after, before) if undone else (before, after)       # an undo goes back the other way
            owner = (f"{old.get('owner_name') or 'Nobody'} → {new.get('owner_name') or 'Nobody'}"
                     if after.get("owner_id") != before.get("owner_id") else after["owner_name"])
        waited = elapsed(utcnow() - started) if started and not undone else None   # an undo is not about waiting
        facts = [("Lead", self.ctx.link(row)), ("Owner", owner), ("Why", row["reason"].capitalize()),
                 ("Waiting since the request", waited), ("Form", lead.get("source"))]
        text = f"{title}. {sentence}" + (f" {next_step.replace('*', '')}" if next_step else "")
        card = {"title": title, "sentence": sentence, "facts": facts, "next_step": next_step,
                "footer": f"Dexraflow action {rid} · {row['mode']} mode", "colour": colour}
        mention = self._rep_mention(row)
        if mention:                      # the rep this is about is tagged; without a mapping, the name alone, as before
            text, card["mention"] = f"{mention} {text}", mention
        ready = getattr(self.ctx.notifier, "ready", None)
        if not self._send(text, card) and (ready() if callable(ready) else True):
            # The notifier is set up but did not take the message: keep it for the next run.
            # One per action and status, so a message is never sent twice.
            self.ctx.storage.queue_message(f"{rid}:{status}", text, card)
