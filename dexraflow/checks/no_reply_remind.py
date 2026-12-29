"""No logged reply inside the reply window: remind the owner and create a task."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ..capabilities import CREATE_TASK, READ_REPLIES, NotSupported
from ..crm.base import TaskWorkedOn
from ..util import fmt_minutes
from .base import Check, NotUndoable, start_of

NO_REPLY = "no logged reply"    # only replies logged in the CRM can be seen


class NoReplyRemind(Check):
    name, action, order, undoable = "no_reply_remind", "remind_owner", 30, True
    meaning = "No logged reply after the reply window: remind the owner and create a task."
    requires = (READ_REPLIES, CREATE_TASK)
    once_per_contact = True     # a contact that asked under two of its addresses: one task for the rep
    retry_safe = False      # a task that was created but never confirmed would be created a second time

    def due(self, lead: dict, rules: dict, now: datetime) -> str | None:
        window = float(rules["reply_window_minutes"])
        if lead.get("contact_id") and lead.get("owner_id") and not lead.get("replied_at") \
                and start_of(lead) <= now - timedelta(minutes=window):
            return f"{NO_REPLY} after {fmt_minutes(window)}"
        return None

    def plan(self, ctx: Any, lead: dict) -> tuple[dict, dict, str | None]:
        owner = {"owner_id": lead["owner_id"], "owner_name": ctx.owner_name(lead["owner_id"])}
        return dict(owner), {**owner, "task_id": None}, None

    def apply(self, ctx: Any, row: dict) -> dict:
        after = row["after_value"]
        task_id = ctx.crm.create_task(row["contact_id"], after["owner_id"], subject="Reply to this demo request",
                                      body=f"Dexraflow: {row['reason']}. Reply and log it on the contact.")
        return {"after_value": {**after, "task_id": task_id}}

    def undo(self, ctx: Any, row: dict) -> dict:
        task_id = (row.get("after_value") or {}).get("task_id")
        if not task_id:
            raise NotUndoable("the reminder task was never confirmed, so there is no task to delete")
        try:
            ctx.crm.delete_task(task_id)
        except TaskWorkedOn as e:
            raise NotUndoable("the rep already worked on this reminder, so it was left in place") from e
        except NotSupported as e:
            raise NotUndoable(f"the {ctx.crm.name} connector cannot delete tasks") from e
        return {}

    def undone_wording(self, row: dict, lead_link: str, ctx: Any) -> str:
        return f"{lead_link}: the reminder task for *{row['after_value'].get('owner_name')}* was deleted."

    def wording(self, row: dict, lead_link: str, ctx: Any) -> tuple[str, str]:
        who = f"*{row['after_value'].get('owner_name')}*"
        if row["status"] == "suggested":
            return "Approval needed: remind the owner", f"{lead_link} has {row['reason']}. Suggested: remind {who} and create a task."
        return "Reminder sent", f"{lead_link} has {row['reason']}. {who} was reminded and has a new task in the CRM."
