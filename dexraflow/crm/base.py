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

from ..capabilities import (ASSIGN_OWNER, CREATE_CONTACT, CREATE_TASK, DELETE_TASK, READ_DEALS, READ_REPLIES, Connector,
                            ConnectorError, NotSupported)


class CRMError(ConnectorError):
    """The CRM could not be reached, refused the credentials, or answered with an error."""


class WriteRefused(CRMError):
    """The write guard said no (the account is not in ALLOWED_WRITE_PORTALS)."""


class TaskWorkedOn(CRMError):
    """The task is no longer untouched (a rep started or completed it), so it was left in place."""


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

    def owner_list(self) -> list:
        """Every owner with whether it is active, for picking reps and skipping removed ones.

        Input: none.
        Output: a list of owners.Owner (id, display name, active). No email address.
                By default every owner from `owners` counts as active; a CRM that knows about
                deactivated owners overrides this.
        Errors: CRMError as for `owners`.
        Writes: no.
        """
        from ..owners import Owner
        return [Owner(str(k), v, True) for k, v in self.owners().items()]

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
                Messages sent by the lead do not count. None means "no reply": raise CRMError
                when the connector could not read enough of the history to say so.
        Errors: CRMError as for `owners`; NotSupported when the capability is not declared.
        Writes: no.
        """
        raise NotSupported(f"the {self.name} connector cannot {READ_REPLIES.replace('_', ' ')}")

    # -- bulk reads (optional to override; used by the look-back audit) ------------
    def contacts_by_emails(self, emails: list[str]) -> dict[str, dict]:
        """Many contacts by email address, in as few requests as the CRM allows.

        Input: `emails`, any case.
        Output: {lower-case email: contact dict} for the ones that exist; the rest are absent.
        Errors: CRMError as for `owners`.
        Writes: no.
        The default asks one at a time with `contact_by_email`. Override it when the CRM
        has a batch read.
        """
        out: dict[str, dict] = {}
        for email in emails:
            contact = self.contact_by_email(email)
            if contact:
                out[email.strip().lower()] = contact
        return out

    def first_replies(self, wanted: list[tuple[str, datetime]]) -> dict[str, dict]:
        """The first logged reply for many contacts. Needs the capability `read_replies`.

        Input: `wanted`, a list of (contact id, after) pairs; `after` is timezone-aware.
        Output: {contact id: {"at": datetime, "kind": str}} for the contacts that have a
                reply after their `after`; the rest are absent.
        Errors: as for `first_reply`.
        Writes: no.
        The default asks one at a time with `first_reply`.
        """
        out: dict[str, dict] = {}
        for contact_id, after in wanted:
            reply = self.first_reply(contact_id, after)
            if reply:
                out[str(contact_id)] = reply
        return out

    def deals_for(self, contact_ids: list[str]) -> dict[str, list[dict]]:
        """The deals linked to contacts. Needs the optional capability `read_deals`.

        Input: `contact_ids`.
        Output: {contact id: [{"id": str, "created_at": timezone-aware datetime or None,
                "stage": str, "won": bool or None}]} for contacts that have deals.
        Errors: MissingScope when the CRM refuses for lack of permission; CRMError
                otherwise; NotSupported when the capability is not declared.
        Writes: no.
        """
        raise NotSupported(f"the {self.name} connector cannot {READ_DEALS.replace('_', ' ')}")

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

    def delete_task(self, task_id: str) -> None:
        """Delete a task that nobody has started. Needs the capability `delete_task`.

        Input: `task_id`, as `create_task` returned it.
        Output: none. A task that no longer exists counts as already removed.
        Errors: TaskWorkedOn when the task was started or completed (it is left in place);
                otherwise as for `set_owner`. The write guard refuses before any request is made.
        Writes: YES.
        """
        raise NotSupported(f"the {self.name} connector cannot {DELETE_TASK.replace('_', ' ')}")
