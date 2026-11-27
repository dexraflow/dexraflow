"""Post to Slack through an incoming webhook (SLACK_WEBHOOK_URL).

A message is one coloured attachment: what happened, the facts in two columns, the next
step, and a small footer. If Slack rejects it, the plain text is posted instead.
"""
from __future__ import annotations

import logging
import os

import requests

from ..capabilities import RICH_MESSAGES, SEND_MESSAGE
from .base import Notifier

log = logging.getLogger("dexraflow.slack")
COLOURS = {"fixed": "#0b6e69", "approval": "#e8962e", "alert": "#b8322b", "quiet": "#7c8e8a"}


def attachment(text: str, card: dict) -> dict:
    blocks: list[dict] = [{"type": "section", "text": {"type": "mrkdwn", "text": f"*{card['title']}*\n{card['sentence']}"}}]
    facts = [f"*{label}*\n{value}" for label, value in card.get("facts") or [] if value]
    if facts:
        blocks.append({"type": "section", "fields": [{"type": "mrkdwn", "text": f} for f in facts[:10]]})
    if card.get("next_step"):
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": card["next_step"]}})
    if card.get("footer"):
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": card["footer"]}]})
    return {"color": COLOURS.get(card.get("colour", "quiet"), COLOURS["quiet"]), "fallback": text, "blocks": blocks}


class SlackNotifier(Notifier):
    name = "slack"
    status = "official"
    capabilities = frozenset({SEND_MESSAGE, RICH_MESSAGES})   # an incoming webhook posts to its own channel
    env_vars = ("SLACK_WEBHOOK_URL",)

    def __init__(self, webhook_url: str | None = None, post=requests.post):
        self.url = webhook_url or os.environ.get("SLACK_WEBHOOK_URL", "")
        self._post = post

    def send(self, text: str, card: dict | None = None, to: str | None = None) -> bool:
        if not self.url:
            return False
        if card:
            r = self._post(self.url, json={"attachments": [attachment(text, card)]}, timeout=20)
            if r.status_code < 400:
                return True
            log.warning("Slack rejected the structured message (HTTP %s); sending plain text", r.status_code)
        r = self._post(self.url, json={"text": text}, timeout=20)
        if r.status_code >= 400:
            log.error("Slack webhook returned HTTP %s", r.status_code)
        return r.status_code < 400
