"""Pipedrive: a CRM connector that only reads. EXPERIMENTAL until confirmed on a real sandbox account.

Dexraflow follows the person in Pipedrive and calls it a "contact". A lead there has no email
address of its own: one that came from a demo request is linked to its person.

A person in Pipedrive always has an owner, often the user whose token the form tool uses. List
such users in PIPEDRIVE_UNASSIGNED_USER_IDS: a person owned by one of them is reported as having
no owner, which is what Dexraflow's checks mean by "no owner".

Persons and activities come from the API v2. The list of users and the synced emails exist only
in v1.

Environment: PIPEDRIVE_API_TOKEN, PIPEDRIVE_COMPANY_DOMAIN, and optionally
PIPEDRIVE_UNASSIGNED_USER_IDS.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator

import requests

from .. import http
from ..capabilities import CRM_READS, READ_REPLIES
from ..promises import TYPES
from ..util import parse_ts
from .base import CRM, CRMError

DOMAIN = re.compile(r"(?:https://)?([a-z0-9][a-z0-9-]*)(?:\.pipedrive\.com/?)?", re.IGNORECASE)
PAGE = 500               # the most rows the v2 lists give per page
SEARCH_PAGE = 100        # the most rows a search or a list of emails gives per page
TERM = 100               # the longest search term Pipedrive takes
MAX_PAGES = 1000         # stop a paging that never ends
REPLY_TYPES = ("call", "meeting", "email")      # the activity types that are a rep's own touch


class PipedriveError(CRMError):
    status: int | None = None
    code = "DX601"


def _error(text: str, code: str, status: int | None = None) -> PipedriveError:
    err = PipedriveError(text)
    err.code, err.status = code, status
    return err


def _checked_id(value: Any) -> int:
    """A Pipedrive id, checked before it goes into a path."""
    text = str(value or "").strip()
    if not (text.isascii() and text.isdigit()):
        raise CRMError("not a Pipedrive id")
    return int(text)


class PipedriveCRM(CRM):
    name = "pipedrive"
    status = "experimental"
    capabilities = CRM_READS | {READ_REPLIES}
    env_vars = ("PIPEDRIVE_API_TOKEN", "PIPEDRIVE_COMPANY_DOMAIN", "PIPEDRIVE_UNASSIGNED_USER_IDS")
    promises = (TYPES["contact_to_owner"], TYPES["owner_to_reply"])
    coverage_notes = ("Emails in Pipedrive that the token's user cannot see: another user's emails show only when that "
                      "user shares them. A reply among them looks like no reply.",)

    def __init__(self, token: str, company_domain: str, unassigned: Iterable[str] = (), session: Any = None):
        domain = DOMAIN.fullmatch(company_domain.strip())
        if not domain:
            raise _error("PIPEDRIVE_COMPANY_DOMAIN must be the first part of your Pipedrive address, "
                         "for example yourcompany for https://yourcompany.pipedrive.com", "DX102")
        self.account_id = domain[1].lower()
        self._base = f"https://{self.account_id}.pipedrive.com"
        self._unassigned = {str(user) for user in unassigned}
        self._s = session or requests.Session()
        self._s.headers.update({"x-api-token": token, "Accept": "application/json"})
        self.scope_gaps: set[str] = set()     # read scopes found missing (never fatal)

    @classmethod
    def from_env(cls) -> "PipedriveCRM":
        token = os.environ.get("PIPEDRIVE_API_TOKEN", "").strip()
        domain = os.environ.get("PIPEDRIVE_COMPANY_DOMAIN", "")
        if not token or not domain.strip():
            raise _error("Set PIPEDRIVE_API_TOKEN and PIPEDRIVE_COMPANY_DOMAIN in .env "
                         "(see .env.example and docs/connectors/pipedrive.md).", "DX102")
        unassigned = os.environ.get("PIPEDRIVE_UNASSIGNED_USER_IDS", "").replace(",", " ").split()
        if not all(user.isascii() and user.isdigit() for user in unassigned):
            raise _error("PIPEDRIVE_UNASSIGNED_USER_IDS must be user ids separated by commas, for example 12345,67890", "DX102")
        return cls(token, domain, unassigned)

    # -- transport: every request goes through here ------------------------------
    def _request(self, path: str, params: dict) -> Any:
        # No redirects: requests would send the token along to whatever address the answer names.
        r = self._s.request("GET", f"{self._base}{path}", params=params or None, timeout=http.TIMEOUT, allow_redirects=False)
        reset = r.headers.get("x-ratelimit-reset")
        if r.status_code == 429 and reset and not r.headers.get("Retry-After"):
            r.headers["Retry-After"] = reset      # Pipedrive's own name for the seconds to wait
        return r

    def _get(self, path: str, **params: Any) -> dict:
        """One read. Retries on a rate limit or a server error; raises PipedriveError otherwise.
        The message never holds the token, the path or the query: those can carry an id or an email."""
        try:
            r = http.send(lambda: self._request(path, params))
        except http.Unreachable as e:
            raise _error(f"Could not reach Pipedrive ({e.reason})", "DX501") from e
        status = r.status_code
        if status == 429:
            raise _error("Pipedrive is limiting requests (the account's API budget for today may be used up)", "DX401", status)
        if status >= 500:
            raise _error(f"Pipedrive had a temporary failure (HTTP {status})", "DX501", status)
        if status == 401:
            raise _error("Pipedrive rejected the API token (HTTP 401). Check PIPEDRIVE_API_TOKEN.", "DX201", status)
        if status == 403:
            raise _error("Pipedrive refused the request (HTTP 403): the token's user may not read this.", "DX301", status)
        if 300 <= status < 400:
            raise _error("Pipedrive sent the request on to another address. Check PIPEDRIVE_COMPANY_DOMAIN.", "DX102", status)
        if status >= 400:
            raise _error(f"Pipedrive answered HTTP {status}", "DX601", status)
        try:
            data = r.json()
        except ValueError as e:
            raise _error("Pipedrive did not answer with JSON", "DX601", status) from e
        if not isinstance(data, dict) or data.get("success") is False:
            raise _error("Pipedrive's answer was not the expected JSON", "DX601", status)
        return data

    def _pages(self, path: str, **params: Any) -> Iterator[Any]:
        """The `data` of every page of a v2 list, following its cursor."""
        for _ in range(MAX_PAGES):
            answer = self._get(path, **params)
            yield answer.get("data")
            cursor = (answer.get("additional_data") or {}).get("next_cursor")
            if not cursor:
                return
            params["cursor"] = cursor
        raise _error(f"Pipedrive sent more than {MAX_PAGES} pages; the paging does not end", "DX601")

    # -- reads ------------------------------------------------------------------
    def owners(self) -> dict[str, str]:
        """The active users: {id: name}."""
        return {o.id: o.name for o in self.owner_list() if o.active}

    def owner_list(self) -> list:
        """Every user, active ones first; deactivated users are kept so old leads still show a name."""
        from ..owners import Owner
        users = [u for u in self._get("/api/v1/users").get("data") or [] if u.get("id")]
        owners = [Owner(str(u["id"]), str(u.get("name") or u["id"]), bool(u.get("active_flag"))) for u in users]
        return [o for o in owners if o.active] + [o for o in owners if not o.active]

    def _contact(self, p: dict) -> dict:
        emails = [e for e in p.get("emails") or [] if e.get("value")]
        email = next((e for e in emails if e.get("primary")), emails[0] if emails else {})
        owner = str(p.get("owner_id") or "")
        return {"id": str(p.get("id")), "email": str(email.get("value") or "").strip().lower(),
                "created_at": parse_ts(p.get("add_time")),
                "owner_id": owner if owner and owner not in self._unassigned else None,
                "owner_assigned_at": None,          # a person does not say when its owner was set
                "first_name": (p.get("first_name") or "").strip(), "last_name": (p.get("last_name") or "").strip()}

    def contacts_created_between(self, since: datetime, until: datetime) -> list[dict]:
        """Pipedrive cannot filter persons by when they were created, so this reads the newest
        first and stops at the first one from before the period."""
        out: list[dict] = []
        for page in self._pages("/api/v2/persons", sort_by="add_time", sort_direction="desc", limit=PAGE):
            for contact in (self._contact(p) for p in page or [] if not p.get("is_deleted")):
                if contact["created_at"] and contact["created_at"] < since:
                    return out[::-1]
                if contact["created_at"] and contact["created_at"] <= until:
                    out.append(contact)
        return out[::-1]

    def contact_by_email(self, email: str) -> dict | None:
        """The oldest person with this address, as their main or any other address: Pipedrive
        allows several persons with one address."""
        wanted, found = email.strip().lower(), []
        if not wanted:
            return None
        # A longer address does not fit into a search, so its start is searched and the rest compared here.
        exact = "true" if len(wanted) <= TERM else "false"
        for page in self._pages("/api/v2/persons/search", term=wanted[:TERM], fields="email", exact_match=exact, limit=SEARCH_PAGE):
            for item in (row.get("item") or {} for row in (page or {}).get("items") or []):
                if item.get("id") and wanted in (str(e).strip().lower() for e in item.get("emails") or []):
                    found.append(item["id"])
        return self.contact_by_id(min(found)) if found else None      # a search result has no creation time

    def contact_by_id(self, contact_id: str) -> dict | None:
        try:
            person = self._get(f"/api/v2/persons/{_checked_id(contact_id)}").get("data")
        except PipedriveError as e:
            if e.status == 404:
                return None
            raise
        return self._contact(person) if person and not person.get("is_deleted") else None

    def first_reply(self, contact_id: str, after: datetime) -> dict | None:
        """The first call, meeting or email activity marked as done, or synced email a rep sent,
        after `after`. A planned activity does not count."""
        person = _checked_id(contact_id)
        replies = [r for r in (*self._done_activities(person, after), *self._sent_emails(person)) if r["at"] and r["at"] > after]
        return min(replies, key=lambda r: r["at"], default=None)

    def _done_activities(self, person: int, after: datetime) -> Iterator[dict]:
        # Marking an activity as done updates it, so nothing done after `after` is left out here.
        since = after.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for page in self._pages("/api/v2/activities", person_id=person, done="true", updated_since=since, limit=PAGE):
            for a in page or []:
                if a.get("done") and a.get("type") in REPLY_TYPES and not a.get("is_deleted"):
                    yield {"at": parse_ts(a.get("marked_as_done_time")) or parse_ts(a.get("add_time")), "kind": a["type"]}

    def _sent_emails(self, person: int) -> Iterator[dict]:
        start = 0
        for _ in range(MAX_PAGES):
            try:
                answer = self._get(f"/api/v1/persons/{person}/mailMessages", start=start, limit=SEARCH_PAGE)
            except PipedriveError as e:
                if e.status != 403:
                    raise
                self.scope_gaps.add("mail:read")
                return
            rows = answer.get("data") or []
            for mail in (row.get("data") or {} for row in rows):
                from_lead = any(sender.get("linked_person_id") == person for sender in mail.get("from") or [])
                if mail.get("sent_flag") and not mail.get("draft_flag") and not from_lead:
                    yield {"at": parse_ts(mail.get("message_time")), "kind": "email"}
            more = ((answer.get("additional_data") or {}).get("pagination") or {}).get("more_items_in_collection")
            if not more or not rows:
                return
            start += len(rows)
        raise _error(f"Pipedrive sent more than {MAX_PAGES} pages; the paging does not end", "DX601")

    def record_url(self, contact_id: str) -> str | None:
        return f"{self._base}/person/{contact_id}"
