"""Leads that arrived through the inbound webhook (see dexraflow/webhook.py)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from ..util import parse_ts
from .base import LeadSource


class WebhookLeads(LeadSource):
    name = "webhook"
    status = "official"
    env_vars = ("LEAD_WEBHOOK_SECRET",)

    def fetch(self, since: datetime, until: datetime, ctx: Any) -> list[dict]:
        out = []
        for row in ctx.storage.list_leads(since=since.isoformat(), limit=5000):
            if row.get("origin") == "webhook" and row.get("submitted_at"):
                fields = row.get("fields") or {}
                out.append({"email": row["email"], "submitted_at": parse_ts(row["submitted_at"]),
                            "source": row.get("source") or "Webhook", "values": {"email": row["email"], **fields},
                            "origin": "webhook", "fields": fields})
        return out
