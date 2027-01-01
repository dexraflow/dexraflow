"""Where the outcome lives. The engine reads and corrects a destination only through this."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .model import Message, Snapshot, Task
from .together import Asked

RATE_LIMITED, UNAVAILABLE, AUTH, PERMISSION, INVALID, NOT_FOUND, REFUSED, EXISTS = (
    "rate limited", "unavailable", "authentication", "permission", "invalid", "not found", "refused", "is there already")
NOT_SENT = "not sent"            # a write that would have had to ask something first. The engine looks again


class DestinationError(Exception):
    """A call that failed. `ambiguous` is True when a write may or may not have taken effect."""

    def __init__(self, kind: str, message: str, ambiguous: bool = False, code: str = "DX601", wait: float | None = None, detail: str = ""):
        super().__init__(message)
        self.kind, self.ambiguous, self.code, self.wait = kind, ambiguous, code, wait
        self.detail = detail                 # the destination's own words. They can hold a contact's values


@dataclass
class Match:
    state: str                    # "one", "none", "many" or "unknown"
    object_id: str | None = None
    why: str = ""


class Destination(Asked, ABC):
    name = ""
    account_id = ""

    @abstractmethod
    def check_account(self) -> None:
        """Raise when the key belongs to another account than the one that is configured."""

    @abstractmethod
    def find(self, key: str, value: str, prop: str = "") -> Match:
        """The record a subject id points to. An empty search is "unknown", never "none"."""

    @abstractmethod
    def read(self, object_id: str, fields: list[str]) -> Snapshot | None:
        """The current values with the time each was set. None when the record does not exist."""

    @abstractmethod
    def tasks(self, object_id: str) -> list[Task]:
        """Every task linked to the record. Raises when the list cannot be read completely."""

    @abstractmethod
    def active_owners(self) -> set[str]: ...

    def questions(self, key: str, value: str, tasks: bool, owners: bool) -> list[Callable[[], object]]:
        """The reads that a look at this record will need, so that they can be sent at the same time. An adapter without it is asked one by one."""
        return []

    @abstractmethod
    def check_writable(self, action: str) -> None:
        """Raise DestinationError(REFUSED) when a write would be refused. Changes nothing."""

    # Writes. Each sends one request, once, and asks and waits for nothing before it: that is what `prepare` is for. Only `engine.apply` calls them.
    @abstractmethod
    def set_fields(self, object_id: str, values: dict[str, str]) -> None: ...

    @abstractmethod
    def create_task(self, object_id: str, owner_id: str | None, subject: str, body: str, due: datetime | None = None) -> str:
        """Without `due` it is due at once. It is only given when the policy has `due_in_days`."""


class MessageDestination(Asked, ABC):
    """Where people are told. It holds no record, so it cannot say which contact a message is
    about: the engine compares the text."""
    name = ""
    account_id = ""                  # empty until `check_account` was answered

    @abstractmethod
    def check_account(self) -> None:
        """Find out which account the key belongs to. Raises when there is no working key."""

    @abstractmethod
    def messages(self, channel: str, since: datetime) -> list[Message]:
        """Every message in the channel since then. Raises when the list cannot be read completely."""

    def questions(self, channel: str, since: datetime) -> list[Callable[[], object]]:
        """As in `Destination`."""
        return []

    @abstractmethod
    def check_writable(self, action: str, channel: str) -> None:
        """Raise DestinationError(REFUSED) when a write would be refused. Changes nothing."""

    @abstractmethod
    def post(self, channel: str, text: str, key: str) -> str:
        """Send one request, once, for a message that `messages` finds again by `key`. Returns its id."""


@dataclass
class Enrollment:
    """One person in one campaign."""
    id: str
    campaign: str
    campaign_name: str = ""
    key: str = ""                    # the operation Dexraflow added the person for


@dataclass
class Campaign:
    id: str
    name: str
    status: str                      # running, paused, draft, ended, archived or errors
    launches: bool | None = None     # does it start on new leads without a person? None: it did not say
    only: tuple[str, ...] = ()       # it starts only on leads whose email has one of these statuses. Empty: on every lead


class OutreachDestination(Asked, ABC):
    """Where a person is written to over time. The service has to refuse a second enrollment by itself."""
    name = ""
    account_id = ""                  # empty until `check_account` was answered

    @abstractmethod
    def check_account(self) -> None:
        """Find out which account the key belongs to. Raises when there is no working key."""

    @abstractmethod
    def enrollments(self, email: str) -> list[Enrollment]:
        """Every campaign this address is in. Raises when that cannot be told for sure."""

    @abstractmethod
    def standing(self, email: str) -> tuple[str, bool]:
        """Why this address must not be written to, or "", and whether the service knows the person already."""

    @abstractmethod
    def campaign(self, campaign_id: str) -> Campaign: ...

    def questions(self, email: str, campaign_id: str = "") -> list[Callable[[], object]]:
        """As in `Destination`. With a campaign also what decides whether the lead may be added to it."""
        return []

    @abstractmethod
    def check_writable(self, action: str, campaign_id: str) -> None:
        """Raise DestinationError(REFUSED) when a write would be refused. Changes nothing."""

    @abstractmethod
    def enroll(self, campaign_id: str, email: str, values: dict[str, str], key: str) -> str:
        """Send one request, once. Raises DestinationError(EXISTS) when the person is in the campaign already. Returns the id."""
