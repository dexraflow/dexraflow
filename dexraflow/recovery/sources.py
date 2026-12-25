"""Where evidence comes from. A connector turns a tool's own records into `Execution`."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime

from ..errors import DexraflowError
from .model import Execution


class EvidenceUnavailable(DexraflowError):
    """The evidence could not be read. This never means that nothing happened."""

    def __init__(self, what: str, code: str = "DX603", cause: str | None = None, fix: str | None = None):
        super().__init__(code, what, cause, fix)


@dataclass
class Listing:
    executions: list[Execution] = field(default_factory=list)
    complete: bool = True          # False: there were more than the limit


class EvidenceSource(ABC):
    name = ""

    @abstractmethod
    def execution(self, execution_id: str) -> Execution:
        """One execution with its steps. Raises EvidenceUnavailable when it cannot be read."""

    @abstractmethod
    def executions(self, workflow_id: str, since: datetime, limit: int, detail: bool = False) -> Listing:
        """Executions started after `since`, newest first, at most `limit`."""
