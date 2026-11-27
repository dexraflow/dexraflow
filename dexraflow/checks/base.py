"""The check interface. A check is one file in this folder with a `Check` subclass.

A check answers four questions about one lead:
  due()     is this lead stuck in the way this check looks for? (returns the reason)
  plan()    what would fix it? (before, after, and a problem if it cannot be fixed)
  apply()   do it, through the CRM connector's write guard
  wording() how to say what happened, in plain words

The engine does the rest: modes (auto, suggest, off), the action log, idempotency,
notifications and undo. A new check needs no change to the engine or to other checks.

A lead is a dict with: lead_key, email, contact_id, source, submitted_at, created_at,
started_at, owner_id, owner_name, replied_at, values (form fields). Times are datetimes.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any


class NotUndoable(RuntimeError):
    pass


class Check(ABC):
    name = ""          # stored in the action log, e.g. "no_owner"
    action = ""        # the key under `actions:` in rules.yaml, e.g. "assign_owner"
    order = 100        # checks run in this order for each lead
    undoable = False
    meaning = ""       # one sentence for the rules schema and the README
    requires: tuple[str, ...] = ()   # CRM capabilities this check cannot work without

    @abstractmethod
    def due(self, lead: dict, rules: dict, now: datetime) -> str | None:
        """The reason this lead needs this check's action right now, or None."""

    @abstractmethod
    def plan(self, ctx: Any, lead: dict) -> tuple[dict, dict, str | None]:
        """(before, after, problem). `problem` is set when nothing can be done."""

    @abstractmethod
    def apply(self, ctx: Any, row: dict) -> dict:
        """Carry out the action in `row`. Returns changes for the action row; the optional
        key `lead_update` holds changes for the stored lead."""

    def undo(self, ctx: Any, row: dict) -> dict:
        raise NotUndoable(f"{self.action} cannot be undone")

    def needs_approval(self, after: dict) -> bool:
        """In suggest mode: is there something for a person to approve?"""
        return True

    @abstractmethod
    def wording(self, row: dict, lead_link: str, ctx: Any) -> tuple[str, str]:
        """(title, sentence) for a row whose status is 'applied' or 'suggested'."""


def start_of(lead: dict) -> datetime | None:
    return lead.get("started_at") or lead.get("created_at")
