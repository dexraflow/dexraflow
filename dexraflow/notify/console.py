"""Print messages to the terminal. The default when no Slack webhook is set."""
from __future__ import annotations

from typing import Callable

from .base import Notifier


class ConsoleNotifier(Notifier):
    name = "console"
    status = "official"

    def __init__(self, out: Callable[[str], None] = print, prefix: str = "  [message] "):
        self.out, self.prefix = out, prefix

    def send(self, text: str, card: dict | None = None, to: str | None = None) -> bool:
        self.out(self.prefix + text)
        return True
