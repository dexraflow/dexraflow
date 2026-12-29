"""Calendly: read demo bookings as lead submissions.

EXPERIMENTAL. It passes the contract tests against fixtures. Nobody has confirmed it against
a real Calendly account yet.

The clock starts when a booking was made, not when the meeting takes place. Calendly can list
events only by the time the meeting starts, so this source lists every event that starts after
the beginning of the period, however far ahead, reads the invitees, and keeps those who booked
inside the period.

A cancelled booking still counts: the person asked for a demo. A rescheduled one counts once,
from the first booking: Calendly keeps that one, cancelled, and links the new one to it.

It only reads. Environment: CALENDLY_API_TOKEN, CALENDLY_SCOPE.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Iterator

import requests

from .. import http
from ..util import parse_ts
from ..promises import TYPES
from .base import LeadSource, SourceError

API = "https://api.calendly.com"
PAGE = 100               # the most rows Calendly gives per page
MAX_PAGES = 200          # stop a paging that never ends
SCOPES = ("user", "organization")


def _when(value: Any) -> datetime | None:
    try:
        return parse_ts(value)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _one_booking_only(event: dict) -> bool:
    """True for an event that only ever had room for one invitee, who booked it when it was created."""
    counter = event.get("invitees_counter") or {}
    return counter.get("limit") == 1 and counter.get("total") == 1


class Calendly(LeadSource):
    name = "calendly"
    status = "experimental"
    env_vars = ("CALENDLY_API_TOKEN", "CALENDLY_SCOPE")
    promises = (TYPES["form_to_contact"],)      # a booking becomes a contact
    coverage_notes = ("Calendly bookings the token cannot see: a user's token shows only that user's own meetings, "
                      "so one first booked with a colleague and then moved to this user is not counted.",)

    def __init__(self, token: str | None = None, scope: str | None = None, session: Any = None):
        self._token = token if token is not None else os.environ.get("CALENDLY_API_TOKEN", "")
        self._scope = (scope if scope is not None else os.environ.get("CALENDLY_SCOPE", "")).strip().lower() or "user"
        self._s = session or requests.Session()

    def _request(self, path: str, params: dict) -> Any:
        r = self._s.request("GET", f"{API}{path}", params=params or None, timeout=http.TIMEOUT,
                            headers={"Authorization": f"Bearer {self._token}"})
        reset = r.headers.get("X-RateLimit-Reset")
        if r.status_code == 429 and reset and not r.headers.get("Retry-After"):
            r.headers["Retry-After"] = reset      # Calendly's own name for the seconds to wait
        return r

    def _get(self, path: str, **params: Any) -> dict:
        """One read. Retries on a rate limit or a server error; raises SourceError otherwise.
        The token never appears in an error message or a log line."""
        try:
            r = http.send(lambda: self._request(path, params))
        except http.Unreachable as e:
            raise self._error(f"calendly: Calendly could not be reached ({e.reason})", "DX501") from e
        if r.status_code == 429:
            raise self._error(f"calendly: Calendly kept limiting requests after {http.ATTEMPTS} tries", "DX401")
        if r.status_code >= 500:
            raise self._error(f"calendly: Calendly kept failing after {http.ATTEMPTS} tries (HTTP {r.status_code})", "DX501")
        if r.status_code == 401:
            raise self._error("calendly: Calendly refused the token (HTTP 401). Check CALENDLY_API_TOKEN.", "DX201")
        if r.status_code == 403:
            raise self._error("calendly: the token may not read this (HTTP 403). It needs the scopes scheduled_events:read and "
                              "users:read, and CALENDLY_SCOPE=organization needs an admin or owner.", "DX301")
        if r.status_code >= 400:
            raise self._error(f"calendly: Calendly answered HTTP {r.status_code}", "DX601")
        try:
            data = r.json()
        except ValueError as e:
            raise self._error("calendly: Calendly did not answer with JSON", "DX601") from e
        if not isinstance(data, dict):
            raise self._error("calendly: Calendly's answer was not a JSON object", "DX601")
        return data

    @staticmethod
    def _error(text: str, code: str) -> SourceError:
        err = SourceError(text)
        err.code = code        # type: ignore[attr-defined]
        return err

    def _rows(self, path: str, **params: Any) -> Iterator[dict]:
        """Every row of a list, page by page."""
        for _ in range(MAX_PAGES):
            data = self._get(path, count=PAGE, **params)
            yield from (row for row in data.get("collection") or [] if isinstance(row, dict))
            token = (data.get("pagination") or {}).get("next_page_token")
            if not token:
                return
            params["page_token"] = token
        raise self._error(f"calendly: more than {MAX_PAGES} pages; the paging does not end", "DX601")

    def _whose(self) -> dict[str, str]:
        """The query value that says whose events to list: the token's user, or the whole organization."""
        me = self._get("/users/me").get("resource") or {}
        uri = me.get("uri" if self._scope == "user" else "current_organization")
        if not uri:
            raise self._error("calendly: Calendly did not say which user the token belongs to", "DX601")
        return {self._scope: uri}

    def fetch(self, since: datetime, until: datetime, ctx: Any) -> list[dict]:
        if not self._token:
            raise self._error("Set CALENDLY_API_TOKEN in .env (see .env.example).", "DX102")
        if self._scope not in SCOPES:
            raise self._error(f"CALENDLY_SCOPE must be one of: {', '.join(SCOPES)}.", "DX102")
        start = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        out: list[dict] = []
        for event in self._rows("/scheduled_events", min_start_time=start, sort="start_time:asc", **self._whose()):
            made = _when(event.get("created_at"))
            if made and (made > until or (made < since and _one_booking_only(event))):
                continue                          # nobody booked it inside the period: save the request
            uuid = str(event.get("uri") or "").rstrip("/").rsplit("/", 1)[-1]
            if not uuid:
                continue
            for invitee in self._rows(f"/scheduled_events/{uuid}/invitees"):
                submission = self._submission(event, invitee)
                if submission and since <= submission["submitted_at"] <= until:
                    out.append(submission)
        return out

    @staticmethod
    def _submission(event: dict, invitee: dict) -> dict | None:
        """One invitee as a submission. None without an email or a time, and for a rescheduled
        booking: the first one is on the list too, and holds the time the person asked."""
        email = str(invitee.get("email") or "").strip().lower()
        at = _when(invitee.get("created_at"))
        if "@" not in email or at is None or invitee.get("old_invitee"):
            return None
        name = str(invitee.get("name") or "").strip()
        first, _, last = name.partition(" ")
        answers = {str(a["question"]): a.get("answer") for a in invitee.get("questions_and_answers") or []
                   if isinstance(a, dict) and a.get("question")}
        label = f"Calendly: {event['name']}" if event.get("name") else "Calendly"
        return {"email": email, "submitted_at": at, "source": label,
                "values": {**answers, "name": name, "firstname": invitee.get("first_name") or first,
                           "lastname": invitee.get("last_name") or last.strip(), "email": email}}
