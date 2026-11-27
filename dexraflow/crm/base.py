"""The CRM connector contract. A connector is one file in this folder with a `CRM` subclass.

Reads are required. Writes are optional: declare the ones you implement in `capabilities`
and leave the rest alone (they raise `NotSupported`). Every write must go through a write
guard that refuses unless the account id is listed in ALLOWED_WRITE_PORTALS.

A contact is a dict:
  id                 str, the CRM's id for the contact
  email              str, lower case ("" if the CRM has none)
  created_at         timezone-aware datetime
  owner_id           str, or None when nobody owns the contact
  owner_assigned_at  timezone-aware datetime, or None
  first_name, last_name   str ("" when missing)

The contract tests in `dexraflow/testing/contracts.py` check all of this for any connector.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from ..capabilities import (ASSIGN_OWNER, CREATE_CONTACT, CREATE_TASK, READ_REPLIES, Connector, ConnectorError,
                            NotSupported)


class CRMError(ConnectorError):
    """The CRM could not be reached, refused the credentials, or answered with an error."""


class WriteRefused(CRMError):
    """The write guard said no (the account is not in ALLOWED_WRITE_PORTALS)."""


class MissingScope(CRMError):
    """The CRM refused for lack of permission. `.scopes` names what to add."""

    def __init__(self, action: str, scopes: list[str]):
        self.action, self.scopes = action, scopes
        super().__init__(f"{action}: missing scope {', '.join(scopes) or '(unknown)'}")


class CRM(Connector, ABC):
    name = "crm"
    account_id = ""          # the CRM account (portal, org) this connector talks to

    @classmethod
    def from_env(cls) -> "CRM":
        """Build the connector from environment variables.

        Input: none; reads only the variables listed in `env_vars`.
        Output: a ready connector.
        Errors: CRMError naming the missing variable. Never prints a credential.
        Writes: no.
        """
        raise CRMError(f"{cls.name}: from_env is not implemented")

    # -- reads (required) ---------------------------------------------------------
    @abstractmethod
    def owners(self) -> dict[str, str]:
        """The sales reps.

        Input: none.
        Output: {owner id: display name}; an empty dict when there are none.
        Errors: CRMError on wrong or expired credentials or a failed request. Must retry
                on a rate limit (HTTP 429) instead of failing at once.
        Writes: no.
        """

    @abstractmethod
    def contacts_created_between(self, since: datetime, until: datetime) -> list[dict]:
        """Contacts created in a time window.

        Input: `since` and `until`, timezone-aware datetimes (inclusive).
        Output: a list of contact dicts (see the top of this file), every page of results,
                oldest first; an empty list when there are none. A contact with missing
                fields is returned with "" or None in their place, never dropped or raised on.
        Errors: CRMError as for `owners`.
        Writes: no.
        """

    @abstractmethod
    def contact_by_email(self, email: str) -> dict | None:
        """One contact by email address.

        Input: `email`, any case.
        Output: a contact dict, or None when there is no such contact.
        Errors: CRMError as for `owners`.
        Writes: no.
        """

    @abstractmethod
    def contact_by_id(self, contact_id: str) -> dict | None:
        """One contact by the CRM's id.

        Input: `contact_id`.
        Output: a contact dict, or None when it does not exist (or was deleted).
        Errors: CRMError as for `owners`.
        Writes: no.
        """

    def first_reply(self, contact_id: str, after: datetime) -> dict | None:
        """The first reply logged on a contact. Needs the capability `read_replies`.

        Input: `contact_id`; `after`, a timezone-aware datetime.
        Output: {"at": timezone-aware datetime, "kind": "email" | "call" | "meeting"} for the
                earliest outbound email, call or meeting logged after `after`, or None.
                Messages sent by the lead do not count.
        Errors: CRMError as for `owners`; NotSupported when the capability is not declared.
        Writes: no.
        """
        raise NotSupported(f"the {self.name} connector cannot {READ_REPLIES.replace('_', ' ')}")

    def record_url(self, contact_id: str) -> str | None:
        """A link to the contact in the CRM's own interface, or None. No request is made."""
        return None

    # -- writes (optional; each goes through the connector's write guard) ----------
    def set_owner(self, contact_id: str, owner_id: str | None) -> None:
        """Assign a contact to an owner. Needs the capability `assign_owner`.

        Input: `contact_id`; `owner_id`, or None to clear the owner.
        Output: none.
        Errors: WriteRefused when the account is not in ALLOWED_WRITE_PORTALS (and then no
                request is made); MissingScope when the CRM refuses for lack of permission;
                CRMError otherwise; NotSupported when the capability is not declared.
        Writes: YES.
        """
        raise NotSupported(f"the {self.name} connector cannot {ASSIGN_OWNER.replace('_', ' ')}")

    def create_contact(self, properties: dict[str, str]) -> dict:
        """Create a contact. Needs the capability `create_contact`.

        Input: `properties`, with at least "email"; other keys are standard fields such as
               firstname, lastname, company, jobtitle, phone, website.
        Output: the new contact as a contact dict.
        Errors: as for `set_owner`.
        Writes: YES.
        """
        raise NotSupported(f"the {self.name} connector cannot {CREATE_CONTACT.replace('_', ' ')}")

    def create_task(self, contact_id: str, owner_id: str | None, subject: str, body: str = "") -> str:
        """Create a task for an owner, linked to a contact. Needs the capability `create_task`.

        Input: `contact_id`, `owner_id` (may be None), `subject`, `body`.
        Output: the new task's id as a str.
        Errors: as for `set_owner`.
        Writes: YES.
        """
        raise NotSupported(f"the {self.name} connector cannot {CREATE_TASK.replace('_', ' ')}")
