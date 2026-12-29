"""Still no logged reply: tell the manager, and reassign to the next rep."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ..capabilities import ASSIGN_OWNER, READ_REPLIES
from ..util import fmt_minutes, utcnow
from .base import Check, NotUndoable, require_own_owner, start_of
from .no_reply_remind import NO_REPLY


class NoReplyEscalate(Check):
    name, action, order, undoable = "no_reply_escalate", "escalate", 40, True
    meaning = "Still no logged reply: tell the manager and reassign to the next rep."
    once_per_contact = True          # two requests under two of its addresses: told once, reassigned once
    requires = (READ_REPLIES,)       # reassigning also needs assign_owner; without it the manager is only told

    def due(self, lead: dict, rules: dict, now: datetime) -> str | None:
        after = float(rules["escalate_after_minutes"])
        if lead.get("contact_id") and lead.get("owner_id") and not lead.get("replied_at") \
                and start_of(lead) <= now - timedelta(minutes=after):
            return f"{NO_REPLY} after {fmt_minutes(after)}"
        return None

    def plan(self, ctx: Any, lead: dict) -> tuple[dict, dict, str | None]:
        current = lead["owner_id"]
        target = ctx.next_owner(exclude=current) if ctx.crm.supports(ASSIGN_OWNER) else None
        return ({"owner_id": current, "owner_name": ctx.owner_name(current)},
                {"owner_id": target, "owner_name": ctx.owner_name(target) if target else None}, None)

    def needs_approval(self, after: dict) -> bool:
        return bool(after.get("owner_id"))       # with nobody to reassign to, the manager is simply told

    def apply(self, ctx: Any, row: dict) -> dict:
        target = row["after_value"].get("owner_id")
        if not target:
            return {}
        current = ctx.crm.contact_by_id(row["contact_id"])
        if not current:
            return {"status": "skipped", "note": "the contact no longer exists"}
        if current.get("owner_id") != row["before_value"].get("owner_id"):
            return {"status": "skipped", "note": "the owner was changed in the meantime"}
        ctx.crm.set_owner(row["contact_id"], target)
        return {"lead_update": {"owner_id": target, "owner_name": ctx.owner_name(target),
                                "owner_assigned_at": utcnow().isoformat()}}

    def undo(self, ctx: Any, row: dict) -> dict:
        if not (row.get("after_value") or {}).get("owner_id"):
            raise NotUndoable("this escalation only told the manager; no owner was changed")
        require_own_owner(ctx, row)
        previous = row["before_value"].get("owner_id")
        ctx.crm.set_owner(row["contact_id"], previous)
        return {"lead_update": {"owner_id": previous, "owner_name": ctx.owner_name(previous) if previous else None}}

    def wording(self, row: dict, lead_link: str, ctx: Any) -> tuple[str, str]:
        mention = (ctx.rules.get("manager_slack_mention") or "").strip()
        base = f"{mention + ' ' if mention else ''}{lead_link} has {row['reason']}. Current owner: *{row['before_value'].get('owner_name')}*."
        who = row["after_value"].get("owner_name")
        if not row["after_value"].get("owner_id"):
            return ("Manager told; no other rep to reassign to",      # sent at once: nothing waits for approval
                    f"{base} There is no other rep in the rotation to reassign to, so the lead stays with its owner "
                    "and nothing waits for your approval.")
        if row["status"] == "suggested":         # this message is the manager being told; the owner change waits
            return ("Manager told; reassignment waits for your approval",
                    f"{base} Suggested: reassign to *{who}*. Nothing changes in the CRM until you approve it.")
        return "Escalated and reassigned", f"{base} Reassigned to *{who}*."
