"""The storage interface: the action log and the lead history. Rows are plain dicts.

To add a backend (Postgres, a hosted database, ...), add one file in this folder with a
`Storage` subclass and register it in `open_storage`. Nothing else needs to change.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

ACTION_FIELDS = ("account_id", "contact_id", "email", "lead_key", "check_name", "action", "before_value",
                 "after_value", "mode", "status", "reason")
LEAD_FIELDS = ("lead_key", "account_id", "email", "contact_id", "source", "submitted_at", "created_at",
               "started_at", "owner_id", "owner_name", "owner_assigned_at", "replied_at", "reply_kind",
               "origin", "fields")


class StorageError(RuntimeError):
    pass


class Storage(ABC):
    backend = "storage"

    # -- action log: one row per (lead, check), ever --------------------------
    @abstractmethod
    def find_action(self, lead_key: str, check_name: str) -> dict | None: ...

    @abstractmethod
    def add_action(self, row: dict) -> tuple[dict, bool]:
        """Insert unless this lead already has an action for this check. Returns (row, created)."""

    @abstractmethod
    def get_action(self, action_id: int | str) -> dict | None: ...

    @abstractmethod
    def update_action(self, action_id: int | str, **data: Any) -> dict: ...

    @abstractmethod
    def list_actions(self, limit: int = 200, since: str | None = None) -> list[dict]:
        """Newest first."""

    # -- lead history ---------------------------------------------------------
    @abstractmethod
    def get_lead(self, lead_key: str) -> dict | None: ...

    @abstractmethod
    def upsert_lead(self, row: dict) -> dict: ...

    @abstractmethod
    def list_leads(self, since: str | None = None, limit: int = 500) -> list[dict]:
        """Newest first by started_at."""
