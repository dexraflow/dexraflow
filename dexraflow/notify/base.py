"""The notifier interface: where Dexraflow tells people what it did or suggests."""
from __future__ import annotations

from abc import ABC, abstractmethod


class Notifier(ABC):
    name = "notifier"

    @abstractmethod
    def send(self, text: str, card: dict | None = None) -> bool:
        """Post a message. `text` is always complete by itself; `card` is an optional
        structured version: {title, sentence, facts: [(label, value)], next_step, footer, colour}."""
