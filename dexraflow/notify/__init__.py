"""Notifiers. Each file in this folder that defines a `Notifier` subclass is a notifier,
found by its `name`. By default: Slack when SLACK_WEBHOOK_URL is set, the terminal otherwise.
Set DEXRAFLOW_NOTIFIER=<name> to pick another one."""
from __future__ import annotations

import importlib
import os
import pkgutil

from .base import Notifier
from .console import ConsoleNotifier
from .slack import SlackNotifier

__all__ = ["Notifier", "ConsoleNotifier", "SlackNotifier", "available", "get_notifier"]


def available() -> dict[str, type[Notifier]]:
    for m in pkgutil.iter_modules(__path__):
        if m.name != "base":
            importlib.import_module(f"{__name__}.{m.name}")
    return {cls.name: cls for cls in Notifier.__subclasses__()}


def get_notifier() -> Notifier:
    chosen = os.environ.get("DEXRAFLOW_NOTIFIER")
    if chosen:
        found = available()
        if chosen not in found:
            raise ValueError(f"unknown notifier '{chosen}'. Available: {', '.join(sorted(found))}")
        return found[chosen]()
    return SlackNotifier() if os.environ.get("SLACK_WEBHOOK_URL") else ConsoleNotifier()
