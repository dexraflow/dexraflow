"""Slack as a recovery destination: one message to one channel, found again by its id.

An incoming webhook cannot be used for this, because it only answers "ok". A bot token can post a
message with metadata and read the channel's history. Slack has no key against duplicates, so a
message whose answer was lost is looked for and never sent again.

Vendor documentation, checked 2026-12-29:
  https://docs.slack.dev/reference/methods/chat.postMessage
  https://docs.slack.dev/reference/methods/conversations.history
  https://docs.slack.dev/messaging/message-metadata
  https://docs.slack.dev/apis/web-api/rate-limits

Scopes: groups:history (a private channel) or channels:history (a public one) to look; chat:write
only for `apply`. The app has to be in the channel.
"""
from __future__ import annotations

import html
import os
import re
from datetime import datetime
from typing import Any, Callable

import requests

from .. import http
from ..config import allowed_write_channels
from ..errors import hide, mask
from . import classify as c
from .destinations import AUTH, INVALID, PERMISSION, RATE_LIMITED, REFUSED, UNAVAILABLE, DestinationError, MessageDestination
from .model import Message

API = "https://slack.com/api"
EVENT = "dexraflow_recovery"            # the type of the metadata. Letters, digits, _ and - only
PAGE, MAX_MESSAGES = 200, 5000
KIND = {c.AUTHENTICATION: AUTH, c.PERMISSION: PERMISSION, c.RATE_LIMIT: RATE_LIMITED, c.INVALID_INPUT: INVALID}
CODE = {AUTH: "DX208", PERMISSION: "DX304", RATE_LIMITED: "DX401"}
WORDS = {"not_in_channel": "the Slack app is not in the channel. Invite it there",
         "channel_not_found": "Slack does not show this channel to the app. Check the id, and that the app was invited",
         "missing_scope": "the Slack bot token lacks a scope", "is_archived": "the Slack channel is archived"}
_TEXT = ("text", "fallback", "title", "title_link", "pretext", "value", "url", "author_name", "footer", "alt_text")


_LINK = re.compile(r"<(?:mailto:|tel:)?([^<>|]+)(?:\|([^<>]*))?>")
_INLINE = ("rich_text_section", "rich_text_preformatted", "rich_text_quote")


def _readable(raw: str) -> list[str]:
    """Slack stores ada@example.com as <mailto:ada@example.com|ada@example.com>. As people see it, then the targets."""
    seen = _LINK.sub(lambda m: m[2] or m[1], raw)
    return [html.unescape(x) for x in (seen, *(m[1] for m in _LINK.finditer(raw) if m[2]))]


def _strings(node: Any, quoted: bool = False) -> list[str]:
    """All text of a message, also in its blocks and attachments. A reply or a share shows an older message:
    its text is not news, so it is only given when `quoted` asks for it, and then alone."""
    if isinstance(node, list):
        return [s for x in node for s in _strings(x, quoted)]
    if not isinstance(node, dict):
        return []
    if node.get("is_msg_unfurl") or node.get("is_share"):
        return _strings({k: v for k, v in node.items() if k not in ("is_msg_unfurl", "is_share")}) if quoted else []
    if node.get("type") in _INLINE and isinstance(node.get("elements"), list):
        if quoted:
            return []
        parts = [e for e in node["elements"] if isinstance(e, dict)]
        return ["".join(str(e.get("text") or e.get("url") or " ") for e in parts), *(str(e["url"]) for e in parts if e.get("url") and e.get("text"))]
    out = []
    for k, v in node.items():
        if k == "root":                  # the message a reply answers
            out += _strings(v) if quoted else []
        elif isinstance(v, str):
            out += _readable(v) if k in _TEXT and not quoted else []
        elif k != "metadata":
            out += _strings(v, quoted)
    return out


def _escaped(text: str) -> str:
    """So that nothing in a value is read as a mention, a command or a link with another name. Slack links a bare address."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class SlackChannels(MessageDestination):
    name = "slack"

    def __init__(self, token: str, allowed: set[str] | None = None, read_only: bool = True, session: Any = None, team: str = ""):
        self._token, self._allowed, self.read_only = hide(token.strip()), set(allowed or ()), read_only
        self._s, self._team = session or requests.Session(), team
        self.account_id = ""
        self.scopes: set[str] | None = None         # None: Slack did not say

    @classmethod
    def from_env(cls, for_apply: bool = False) -> "SlackChannels":
        """Only `apply` can post, whatever ALLOWED_WRITE_CHANNELS says. No call is made here."""
        return cls(os.environ.get("SLACK_BOT_TOKEN", ""), allowed_write_channels() if for_apply else set(), read_only=not for_apply)

    def _call(self, method: str, name: str, write: bool = False, **kw: Any) -> dict:
        """One call. Slack answers HTTP 200 also when it refuses, so `ok` decides."""
        if not self._token:
            raise DestinationError(AUTH, "SLACK_BOT_TOKEN is not set, so the Slack channel cannot be read", code="DX102")
        if not re.fullmatch(r"[!-~]+", self._token):          # requests would repeat it in its error
            raise DestinationError(AUTH, "SLACK_BOT_TOKEN has characters that do not belong in a token", code="DX208")
        try:
            r = http.send(lambda: self._s.request(method, f"{API}/{name}", headers={"Authorization": f"Bearer {self._token}"}, timeout=(http.CONNECT, http.TIMEOUT) if write else http.TIMEOUT,
                                                  allow_redirects=False, **kw), repeatable=not write, attempts=1 if write else http.ATTEMPTS)
        except http.Unreachable as e:
            raise DestinationError(UNAVAILABLE, f"Slack could not be reached ({e.reason})", e.ambiguous, "DX501") from e
        except requests.RequestException as e:          # sent, and the answer broke off
            raise DestinationError(UNAVAILABLE, "Slack's answer did not arrive whole", write, "DX501") from e
        if r.status_code == 429:
            raise DestinationError(RATE_LIMITED, "Slack is limiting requests", code="DX401", wait=http.retry_after(r))
        if r.status_code != 200:
            raise DestinationError(UNAVAILABLE, f"Slack answered HTTP {r.status_code}", write, "DX501")
        try:
            answer = http.answer(r)
        except ValueError:
            answer = None
        if not isinstance(answer, dict) or not isinstance(answer.get("ok"), bool):
            raise DestinationError(INVALID, "Slack sent an answer that is not the documented JSON", write)
        if answer["ok"]:
            granted = (getattr(r, "headers", None) or {}).get("x-oauth-scopes")
            self.scopes = {s.strip() for s in granted.split(",")} if isinstance(granted, str) else self.scopes
            return answer
        said = str(answer.get("error") or "")
        kind = KIND.get(c.SLACK_REFUSED.get(said, ""))
        needed = f" ({mask(str(answer['needed']))[:80]})" if said == "missing_scope" and answer.get("needed") else ""
        words = WORDS.get(said, f"Slack refused it: {mask(said)[:60] or 'without a reason'}") + needed
        if kind:
            raise DestinationError(kind, words, code=CODE.get(kind, "DX601"))
        raise DestinationError(UNAVAILABLE, words, write, "DX501")          # not known to mean that nothing was posted

    def check_account(self) -> None:
        if not self.account_id:
            found = str(self._call("POST", "auth.test").get("team_id") or "")
            if not found:
                raise DestinationError(INVALID, "Slack did not say which workspace the bot token belongs to")
            if self._team and found != self._team:
                raise DestinationError(REFUSED, f"the Slack bot token belongs to another workspace than {self._team}", code="DX202")
            self.account_id = found

    # -- reads ------------------------------------------------------------------
    def can_read(self, channel: str) -> None:
        """Raises when the channel's history is out of reach."""
        self._call("GET", "conversations.history", params={"channel": channel, "limit": 1})

    def questions(self, channel: str, since: datetime) -> list[Callable[[], object]]:
        return [lambda: self.messages(channel, since)]

    def messages(self, channel: str, since: datetime) -> list[Message]:
        """What was posted in the channel itself. Replies inside a thread are not in this list."""
        self.check_account()
        out: list[Message] = []
        cursor, seen = "", set()
        while True:
            params = {"channel": channel, "oldest": f"{since.timestamp():.6f}", "limit": PAGE, "include_all_metadata": "true", **({"cursor": cursor} if cursor else {})}
            j = self._once(f"history {params}", lambda: self._call("GET", "conversations.history", params=params))      # noqa: B023  asked at once, never later
            try:
                # A deleted message that had replies stays in the list, as "This message was deleted".
                out += [self._message(m) for m in j["messages"] if m.get("subtype") != "tombstone"]
                cursor = str((j.get("response_metadata") or {}).get("next_cursor") or "")
            except (AttributeError, KeyError, TypeError) as e:
                raise DestinationError(INVALID, "Slack sent a list of messages that cannot be read") from e
            if not cursor:
                if j.get("has_more"):
                    raise DestinationError(INVALID, "Slack has more messages, but did not say how to read them")
                return out
            if cursor in seen:
                raise DestinationError(INVALID, "Slack repeated a page of the messages")
            if len(out) >= MAX_MESSAGES or len(seen) >= MAX_MESSAGES // 10:
                raise DestinationError(UNAVAILABLE, f"the channel has more than {MAX_MESSAGES} messages since then, so they were not all read")
            seen.add(cursor)

    @staticmethod
    def _message(m: dict) -> Message:
        about = m.get("metadata") or {}
        ours = about.get("event_type") == EVENT and isinstance(about.get("event_payload"), dict)
        return Message(str(m["ts"]), "\n".join(_strings(m)), str(about["event_payload"].get("key") or "") if ours else "",
                       bool(m.get("bot_id") or m.get("app_id")), "\n".join(_strings(m, quoted=True)))

    # -- the one write ------------------------------------------------------------
    def check_writable(self, action: str, channel: str) -> None:
        if self.read_only:
            raise DestinationError(REFUSED, f"write refused ({action}): this command only reads", code="DX302")
        if channel not in self._allowed:
            raise DestinationError(REFUSED, f"write refused ({action}): the Slack channel {channel} is not in ALLOWED_WRITE_CHANNELS", code="DX302")

    def post(self, channel: str, text: str, key: str) -> str:
        self.check_writable("send_channel_message", channel)
        body = {"channel": channel, "text": _escaped(text), "mrkdwn": False, "unfurl_links": False, "unfurl_media": False,
                "metadata": {"event_type": EVENT, "event_payload": {"key": key}}}
        return str(self._call("POST", "chat.postMessage", write=True, json=body).get("ts") or "")
