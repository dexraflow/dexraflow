"""Notifiers. Slack when SLACK_WEBHOOK_URL is set, the terminal otherwise."""
from __future__ import annotations

import os

from .base import Notifier
from .console import ConsoleNotifier
from .slack import SlackNotifier

__all__ = ["Notifier", "ConsoleNotifier", "SlackNotifier", "get_notifier"]


def get_notifier() -> Notifier:
    return SlackNotifier() if os.environ.get("SLACK_WEBHOOK_URL") else ConsoleNotifier()
