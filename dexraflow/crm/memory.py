"""An in-memory CRM. Used by `dexraflow demo` and the tests: no account, no network."""
from __future__ import annotations

import itertools
from datetime import datetime

from ..util import utcnow
from ..capabilities import CRM_ALL
from .base import CRM, MissingScope, WriteRefused


class MemoryCRM(CRM):
    name = "memory"
    status = "official"            # built in: used by the demo and the tests, not for real data
    capabilities = CRM_ALL

    def __init__(self, owners: dict[str, str] | None = None, account_id: str = "demo",
                 writes_allowed: bool = True, missing_scopes: tuple[str, ...] = ()):
        self.account_id = account_id
        self._owners = dict(owners or {})
        self.writes_allowed, self.missing_scopes = writes_allowed, set(missing_scopes)
        self.contacts: dict[str, dict] = {}
        self.engagements: dict[str, list[dict]] = {}
        self.tasks: dict[str, dict] = {}
        self.writes: list[tuple[str, str]] = []
        self._ids = itertools.count(1001)

    @classmethod
    def from_env(cls) -> "MemoryCRM":
        return cls()

    # -- fixtures ---------------------------------------------------------------
    def add_contact(self, email: str, created_at: datetime, owner_id: str | None = None, **extra) -> str:
        cid = str(next(self._ids))
        self.contacts[cid] = {"id": cid, "email": email.lower(), "created_at": created_at, "owner_id": owner_id,
                              "owner_assigned_at": created_at if owner_id else None, "first_name": "",
                              "last_name": "", **extra}
        return cid

    def add_reply(self, contact_id: str, kind: str, at: datetime) -> None:
        self.engagements.setdefault(str(contact_id), []).append({"kind": kind, "at": at})

    # -- reads ------------------------------------------------------------------
    def owners(self) -> dict[str, str]:
        return dict(self._owners)

    def contacts_created_between(self, since: datetime, until: datetime) -> list[dict]:
        return [dict(c) for c in self.contacts.values() if since <= c["created_at"] <= until]

    def contact_by_email(self, email: str) -> dict | None:
        return next((dict(c) for c in self.contacts.values() if c["email"] == email.lower()), None)

    def contact_by_id(self, contact_id: str) -> dict | None:
        c = self.contacts.get(str(contact_id))
        return dict(c) if c else None

    def first_reply(self, contact_id: str, after: datetime) -> dict | None:
        hits = [e for e in self.engagements.get(str(contact_id), []) if e["at"] > after]
        return dict(min(hits, key=lambda e: e["at"])) if hits else None

    # -- writes -----------------------------------------------------------------
    def _guard(self, action: str) -> None:
        if not self.writes_allowed:
            raise WriteRefused(f"write refused ({action}): account {self.account_id} is not in ALLOWED_WRITE_PORTALS")
        if action in self.missing_scopes:
            raise MissingScope(action, ["crm.objects.contacts.write"])
        self.writes.append((action, self.account_id))

    def set_owner(self, contact_id: str, owner_id: str | None) -> None:
        self._guard("set_owner")
        c = self.contacts[str(contact_id)]
        c.update(owner_id=owner_id, owner_assigned_at=utcnow() if owner_id else None)

    def create_contact(self, properties: dict[str, str]) -> dict:
        self._guard("create_contact")
        cid = self.add_contact(properties["email"], utcnow(), first_name=properties.get("firstname", ""),
                               last_name=properties.get("lastname", ""))
        return dict(self.contacts[cid])

    def create_task(self, contact_id: str, owner_id: str | None, subject: str, body: str = "") -> str:
        self._guard("create_task")
        tid = str(next(self._ids))
        self.tasks[tid] = {"contact_id": str(contact_id), "owner_id": owner_id, "subject": subject, "body": body}
        return tid
