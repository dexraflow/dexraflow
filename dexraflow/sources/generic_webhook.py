"""GenericWebhook: read leads from any JSON endpoint that lists form submissions.

EXPERIMENTAL. It passes the contract tests against fixtures. Nobody has confirmed it against
a real endpoint yet.

Many form tools and webhook collectors can list what they received as JSON. This source
polls one such address. (To have a tool push leads to Dexraflow instead, use the `webhook`
source and `python -m dexraflow.webhook`.)

The endpoint must answer a GET like this:

  GET <GENERIC_WEBHOOK_URL>?since=<ISO 8601>&until=<ISO 8601>[&cursor=<text>]
  Authorization: Bearer <GENERIC_WEBHOOK_API_TOKEN>

  {"items": [{"email": "...", "submitted_at": "...", "source": "...", "fields": {...}}],
   "next_cursor": "..." or null}

`submitted_at` is ISO 8601 text (no offset means UTC) or a Unix time in seconds or
milliseconds. It only reads. It sends nothing but the three query values above.

Environment: GENERIC_WEBHOOK_URL, GENERIC_WEBHOOK_API_TOKEN.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from .. import http
from ..util import parse_ts
from ..promises import TYPES
from .base import LeadSource, SourceError

MAX_PAGES = 200          # stop a broken endpoint that never ends its paging


def _when(value: Any) -> datetime | None:
    """ISO 8601 text, Unix seconds or Unix milliseconds -> timezone-aware datetime, or None."""
    try:
        if isinstance(value, (int, float)) or str(value or "").strip().isdigit():
            n = float(value)
            return datetime.fromtimestamp(n / 1000 if n > 1e11 else n, tz=timezone.utc)
        return parse_ts(value)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class GenericWebhook(LeadSource):
    name = "generic_webhook"
    status = "experimental"
    env_vars = ("GENERIC_WEBHOOK_URL", "GENERIC_WEBHOOK_API_TOKEN")
    promises = (TYPES["form_to_contact"],)      # a lead it lists becomes a contact

    def __init__(self, url: str | None = None, token: str | None = None, session: Any = None):
        self._url = url if url is not None else os.environ.get("GENERIC_WEBHOOK_URL", "")
        self._token = token if token is not None else os.environ.get("GENERIC_WEBHOOK_API_TOKEN", "")
        self._s = session or http.own_session()

    def _get(self, **params: Any) -> dict:
        """One read. Retries on a rate limit or a server error; raises SourceError otherwise.
        The token and the address never appear in an error message or a log line."""
        if not self._url or not self._token:
            raise self._error("Set GENERIC_WEBHOOK_URL and GENERIC_WEBHOOK_API_TOKEN in .env (see .env.example).", "DX102")
        try:
            r = http.send(lambda: self._s.request("GET", self._url, params=params, timeout=http.TIMEOUT,
                                                  headers={"Authorization": f"Bearer {self._token}"}))
        except http.Unreachable as e:
            raise self._error(f"generic_webhook: the endpoint could not be reached ({e.reason})", "DX501") from e
        if r.status_code == 429:
            raise self._error(f"generic_webhook: the endpoint kept limiting requests after {http.ATTEMPTS} tries", "DX401")
        if r.status_code >= 500:
            raise self._error(f"generic_webhook: the endpoint kept failing after {http.ATTEMPTS} tries (HTTP {r.status_code})", "DX501")
        if r.status_code in (401, 403):
            raise self._error(f"generic_webhook: the endpoint refused the credential (HTTP {r.status_code}). "
                              "Check GENERIC_WEBHOOK_API_TOKEN.", "DX201" if r.status_code == 401 else "DX301")
        if r.status_code >= 400:
            raise self._error(f"generic_webhook: the endpoint answered HTTP {r.status_code}", "DX601")
        try:
            data = r.json()
        except ValueError as e:
            raise self._error("generic_webhook: the endpoint did not answer with JSON", "DX601") from e
        if not isinstance(data, dict):
            raise self._error("generic_webhook: the endpoint must answer with a JSON object that has an 'items' list", "DX601")
        return data

    @staticmethod
    def _error(text: str, code: str) -> SourceError:
        err = SourceError(text)
        err.code = code        # type: ignore[attr-defined]
        return err

    def fetch(self, since: datetime, until: datetime, ctx: Any) -> list[dict]:
        out: list[dict] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            params = {"since": since.isoformat(), "until": until.isoformat()}
            if cursor:
                params["cursor"] = cursor
            data = self._get(**params)
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                email = str(item.get("email") or "").strip().lower()
                at = _when(item.get("submitted_at"))
                if not email or "@" not in email or at is None or not (since <= at <= until):
                    continue                      # no email, no usable time, or outside the window: skip the row
                fields = item.get("fields") if isinstance(item.get("fields"), dict) else {}
                out.append({"email": email, "submitted_at": at, "source": str(item.get("source") or "Generic webhook"),
                            "values": {**{str(k): v for k, v in fields.items()}, "email": email}})
            cursor = data.get("next_cursor") or None
            if not cursor:
                return out
        raise SourceError(f"generic_webhook: more than {MAX_PAGES} pages; the endpoint's paging does not end")
