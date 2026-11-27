"""The lead source interface: where demo requests come from.

A source is one file in this folder with a `LeadSource` subclass. `fetch` returns
submissions: {email, submitted_at (datetime), source (label), values (form fields)}.
Optional keys `origin` and `fields` are kept on the stored lead.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any


class LeadSource(ABC):
    name = "source"

    @abstractmethod
    def fetch(self, since: datetime, until: datetime, ctx: Any) -> list[dict]:
        """Submissions between `since` and `until`. `ctx` gives access to crm, storage and rules."""
