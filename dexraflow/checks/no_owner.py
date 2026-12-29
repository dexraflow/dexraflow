"""A demo request with no owner: assign the next rep."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ..capabilities import ASSIGN_OWNER
from ..util import fmt_minutes, utcnow
from .base import Check, require_own_owner, start_of


class NoOwner(Check):
    name, action, order, undoable = "no_owner", "assign_owner", 20, True
    meaning = "No owner after the grace time: assign the next rep in the rotation."
    requires = (ASSIGN_OWNER,)

    def due(self, lead: dict, rules: dict, now: datetime) -> str | None:
        grace = float(rules["grace_minutes_no_owner"])
        if lead.get("contact_id") and not lead.get("owner_id") and start_of(lead) <= now - timedelta(minutes=grace):
            return f"no owner after {fmt_minutes(grace)}"
        return None

    def plan(self, ctx: Any, lead: dict) -> tuple[dict, dict, str | None]:
        target = ctx.routed_owner(lead) or ctx.next_owner()
        after = {"owner_id": target, "owner_name": ctx.owner_name(target) if target else None}
        problem = None if target else "rules.yaml has no rotation_owner_ids and no fallback_owner_id"
        return {"owner_id": None}, after, problem

    def apply(self, ctx: Any, row: dict) -> dict:
        current = ctx.crm.contact_by_id(row["contact_id"])
        if not current:
            return {"status": "skipped", "note": "the contact no longer exists"}
        if current.get("owner_id"):
            return {"status": "skipped", "note": "an owner was set in the meantime"}
        owner = row["after_value"]["owner_id"]
        ctx.crm.set_owner(row["contact_id"], owner)
        return {"lead_update": {"owner_id": owner, "owner_name": ctx.owner_name(owner),
                                "owner_assigned_at": utcnow().isoformat()}}

    def undo(self, ctx: Any, row: dict) -> dict:
        require_own_owner(ctx, row)
        previous = (row.get("before_value") or {}).get("owner_id")
        ctx.crm.set_owner(row["contact_id"], previous)
        return {"lead_update": {"owner_id": previous, "owner_name": ctx.owner_name(previous) if previous else None,
                                "owner_assigned_at": None}}

    def wording(self, row: dict, lead_link: str, ctx: Any) -> tuple[str, str]:
        who = f"*{row['after_value'].get('owner_name')}*"
        if row["status"] == "suggested":
            return "Approval needed: assign an owner", f"{lead_link} has {row['reason']}. Suggested owner: {who}."
        return "Owner assigned", f"{lead_link} had {row['reason']}. It now belongs to {who}."
