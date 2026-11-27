"""The CRM interface. A connector is one file in this folder with a `CRM` subclass.

Reads are free. Every write must go through the connector's write guard, which refuses
unless the account id is listed in ALLOWED_WRITE_PORTALS.

A contact is a dict: {id, email, created_at (datetime), owner_id, owner_assigned_at,
first_name, last_name}.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime


class CRMError(RuntimeError):
    pass


class WriteRefused(CRMError):
    """The write guard said no (the account is not in ALLOWED_WRITE_PORTALS)."""


class MissingScope(CRMError):
    """The CRM refused for lack of permission. `.scopes` names what to add."""

    def __init__(self, action: str, scopes: list[str]):
        self.action, self.scopes = action, scopes
        super().__init__(f"{action}: missing scope {', '.join(scopes) or '(unknown)'}")


class CRM(ABC):
    name = "crm"
    account_id = ""

    @classmethod
    def from_env(cls) -> "CRM":
        """Build the connector from environment variables."""
        raise CRMError(f"{cls.name}: from_env is not implemented")

    # -- reads ----------------------------------------------------------------
    @abstractmethod
    def owners(self) -> dict[str, str]:
        """{owner id: display name} of the sales reps."""

    @abstractmethod
    def contacts_created_between(self, since: datetime, until: datetime) -> list[dict]: ...

    @abstractmethod
    def contact_by_email(self, email: str) -> dict | None: ...

    @abstractmethod
    def contact_by_id(self, contact_id: str) -> dict | None: ...

    @abstractmethod
    def first_reply(self, contact_id: str, after: datetime) -> dict | None:
        """Earliest logged email, call or meeting on the contact after `after`:
        {"at": datetime | None, "kind": "email" | "call" | "meeting"}, or None."""

    def record_url(self, contact_id: str) -> str | None:
        return None

    # -- writes (each goes through the connector's write guard) ----------------
    @abstractmethod
    def set_owner(self, contact_id: str, owner_id: str | None) -> None: ...

    @abstractmethod
    def create_contact(self, properties: dict[str, str]) -> dict: ...

    @abstractmethod
    def create_task(self, contact_id: str, owner_id: str | None, subject: str, body: str = "") -> str: ...
