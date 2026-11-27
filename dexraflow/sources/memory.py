"""A fixed list of submissions. Used by `dexraflow demo` and the tests."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from .base import LeadSource


class MemorySource(LeadSource):
    name = "memory"
    status = "official"            # built in: used by the demo and the tests

    def __init__(self, submissions: list[dict] | None = None):
        self.submissions = list(submissions or [])

    def add(self, email: str, submitted_at: datetime, source: str = "Demo request form", **values: str) -> None:
        self.submissions.append({"email": email.lower(), "submitted_at": submitted_at, "source": source,
                                 "values": {"email": email.lower(), **values}})

    def fetch(self, since: datetime, until: datetime, ctx: Any) -> list[dict]:
        return [dict(s) for s in self.submissions if since <= s["submitted_at"] <= until]
