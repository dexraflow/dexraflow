"""Where the outcome lives. The engine reads and corrects a destination only through this."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from .model import Snapshot, Task

RATE_LIMITED, UNAVAILABLE, AUTH, PERMISSION, INVALID, NOT_FOUND, REFUSED = (
    "rate limited", "unavailable", "authentication", "permission", "invalid", "not found", "refused")


class DestinationError(Exception):
    """A call that failed. `ambiguous` is True when a write may or may not have taken effect."""

    def __init__(self, kind: str, message: str, ambiguous: bool = False, code: str = "DX601", wait: float | None = None, detail: str = ""):
        super().__init__(message)
        self.kind, self.ambiguous, self.code, self.wait = kind, ambiguous, code, wait
        self.detail = detail                 # the destination's own words. They can hold a contact's values

    @property
    def full(self) -> str:
        return f"{self}: {self.detail}" if self.detail else str(self)


@dataclass
class Match:
    state: str                    # "one", "none", "many" or "unknown"
    object_id: str | None = None
    why: str = ""


class Destination(ABC):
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

    @abstractmethod
    def check_writable(self, action: str) -> None:
        """Raise DestinationError(REFUSED) when a write would be refused. Changes nothing."""

    # Writes. Each sends one request, once. Only `engine.apply` calls them.
    @abstractmethod
    def set_fields(self, object_id: str, values: dict[str, str]) -> None: ...

    @abstractmethod
    def create_task(self, object_id: str, owner_id: str | None, subject: str, body: str) -> str: ...
