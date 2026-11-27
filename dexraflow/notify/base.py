"""The notifier contract: where Dexraflow tells people what it did or suggests.

A notifier is one file in this folder with a `Notifier` subclass.
The contract tests in `dexraflow/testing/contracts.py` check it for any notifier.
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from ..capabilities import SEND_MESSAGE, Connector


class Notifier(Connector, ABC):
    name = "notifier"
    capabilities = frozenset({SEND_MESSAGE})

    @abstractmethod
    def send(self, text: str, card: dict | None = None, to: str | None = None) -> bool:
        """Send one message to a person or a channel.

        Input: `text`, always complete by itself.
               `card`, optional structured version of the same message:
                 {title, sentence, facts: [(label, value)], next_step, footer, colour}.
                 Used only with the capability `rich_messages`; otherwise ignore it.
               `to`, optional person or channel. Used only with the capability
                 `choose_recipient`; otherwise the notifier's own default is used.
        Output: True when the message was accepted, False when it was not (not configured,
                rejected, rate limited, or the service was down).
        Errors: none. A notifier never raises: a failed message must not stop a run.
                It never logs the credential or the full webhook address.
        Writes: sends a message; changes nothing else.
        """
