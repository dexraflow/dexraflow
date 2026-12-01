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
               "origin", "fields", "backfilled", "backfilled_at")


class StorageError(RuntimeError):
    code = "DX502"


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

    # -- safety: optional for a backend, with safe defaults ---------------------
    def check(self) -> None:
        """Raise StorageError unless storage can be read and written right now. Changes nothing.
        The engine calls this before a run, so a storage problem stops it before any CRM write."""

    def lock_path(self):
        """Where the run lock for this storage lives, or None when it needs none."""
        return None

    # Messages a notifier did not take, kept until the next run. The defaults keep them in
    # memory only; a backend that should survive a restart stores them (SQLite does).
    def queue_message(self, key: str, text: str, card: dict | None = None) -> bool:
        """Keep a message for later. One per `key`, ever. Returns False when it was already kept."""
        box = self.__dict__.setdefault("_outbox", [])
        if any(m["key"] == key for m in box):
            return False
        box.append({"id": len(box) + 1, "key": key, "text": text, "card": card})
        return True

    def queued_messages(self, limit: int = 50) -> list[dict]:
        """Oldest first: [{id, key, text, card}]."""
        return list(self.__dict__.get("_outbox", []))[:limit]

    def delete_message(self, message_id: int | str) -> None:
        box = self.__dict__.get("_outbox", [])
        box[:] = [m for m in box if str(m["id"]) != str(message_id)]

    def close(self) -> None:
        """Release any resources held by this storage."""

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
