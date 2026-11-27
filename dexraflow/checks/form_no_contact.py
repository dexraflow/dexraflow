"""A form fill that never reached the CRM: create the contact."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ..capabilities import CREATE_CONTACT
from ..util import fmt_minutes, utcnow
from .base import Check

# Form fields copied onto a contact Dexraflow creates (standard contact properties only).
CONTACT_FIELDS = ("email", "firstname", "lastname", "company", "jobtitle", "phone", "website")


class FormNoContact(Check):
    name, action, order = "form_no_contact", "create_contact", 10
    meaning = "A form fill has no contact: create the contact from the form fields."
    requires = (CREATE_CONTACT,)

    def due(self, lead: dict, rules: dict, now: datetime) -> str | None:
        wait = float(rules["form_to_contact_minutes"])
        if not lead.get("contact_id") and lead.get("submitted_at") and lead["submitted_at"] <= now - timedelta(minutes=wait):
            return f"form fill had no contact after {fmt_minutes(wait)}"
        return None

    def plan(self, ctx: Any, lead: dict) -> tuple[dict, dict, str | None]:
        values = lead.get("values") or {}
        props = {k: str(values[k]) for k in CONTACT_FIELDS if values.get(k)}
        props["email"] = lead["email"]
        return {"contact_id": None}, {"properties": props, "source": lead.get("source")}, None

    def apply(self, ctx: Any, row: dict) -> dict:
        existing = ctx.crm.contact_by_email(row["email"])
        if existing:
            return {"status": "skipped", "contact_id": existing["id"], "note": "the contact appeared in the meantime",
                    "lead_update": {"contact_id": existing["id"]}}
        contact = ctx.crm.create_contact(row["after_value"]["properties"])
        return {"contact_id": contact["id"], "after_value": {**row["after_value"], "contact_id": contact["id"]},
                "lead_update": {"contact_id": contact["id"], "created_at": utcnow().isoformat()}}

    def wording(self, row: dict, lead_link: str, ctx: Any) -> tuple[str, str]:
        source = (row.get("after_value") or {}).get("source") or "form"
        if row["status"] == "suggested":
            return "Approval needed: create a missing contact", f"A {source} fill from {lead_link} has no contact: {row['reason']}."
        return ("Missing contact created", f"A {source} fill from {lead_link} never reached the CRM ({row['reason']}). "
                                           f"The contact was created from the form fields.")
