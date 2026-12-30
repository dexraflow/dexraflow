"""lemlist as a recovery destination: one lead into one campaign, found again by the address.

lemlist itself refuses a lead that is in the campaign already (HTTP 409), and with `deduplicate` also
one that is in another campaign. So a lost answer cannot make a second enrollment. Adding a lead does not
launch it here: whether it then waits for a review or is emailed is the campaign's own setting.

Vendor documentation, checked 2026-12-30:
  https://developer.lemlist.com/api-reference/getting-started/authentication
  https://developer.lemlist.com/api-reference/getting-started/rate-limits
  https://developer.lemlist.com/api-reference/endpoints/leads/create-lead-in-campaign
  https://developer.lemlist.com/api-reference/endpoints/leads/get-lead-by-email
  https://developer.lemlist.com/api-reference/endpoints/contacts/get-contact
  https://developer.lemlist.com/api-reference/endpoints/unsubscribes/get-unsubscribed-variable
  https://developer.lemlist.com/api-reference/endpoints/campaigns/get-campaign-settings

The key has no scopes: whoever holds it can do everything in the team. Looking sends GET requests only.
"""
from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import quote

import requests

from .. import http
from ..config import allowed_write_campaigns
from ..errors import mask
from .destinations import (AUTH, EXISTS, INVALID, NOT_FOUND, PERMISSION, RATE_LIMITED, REFUSED, UNAVAILABLE, Campaign, DestinationError, Enrollment,
                           OutreachDestination)

API = "https://api.lemlist.com/api"
MARK = "dexraflowRecovery"               # a variable on the lead, by which Dexraflow finds its own again
# 409 since 2026-12-01, 400 with the same words before.
_THERE, _ELSEWHERE = re.compile(r"already in the campaign|LEAD_ALREADY_IN_CAMPAIGN", re.I), re.compile(r"already in other campaign|LEAD_ALREADY_IN_OTHER_CAMPAIGN", re.I)
REFUSALS = {400: INVALID, 401: AUTH, 402: PERMISSION, 403: PERMISSION, 404: NOT_FOUND, 405: INVALID, 409: REFUSED}
CODE = {AUTH: "DX209", PERMISSION: "DX305"}


def _at(value: str) -> str:
    return quote(value, safe="")


class LemlistCampaigns(OutreachDestination):
    name = "lemlist"

    def __init__(self, key: str, allowed: set[str] | None = None, read_only: bool = True, session: Any = None):
        self._key, self._allowed, self.read_only = key.strip(), set(allowed or ()), read_only
        self._s = session or requests.Session()
        self.account_id = ""

    @classmethod
    def from_env(cls, for_apply: bool = False) -> "LemlistCampaigns":
        """Only `apply` can add a lead, whatever ALLOWED_WRITE_CAMPAIGNS says. No call is made here."""
        return cls(os.environ.get("LEMLIST_API_KEY", ""), allowed_write_campaigns() if for_apply else set(), read_only=not for_apply)

    def _call(self, method: str, path: str, missing: str = "", write: bool = False, **kw: Any) -> Any:
        """One call. None only for a 404 in the very words lemlist documents for "there is none"."""
        if not self._key:
            raise DestinationError(AUTH, "LEMLIST_API_KEY is not set, so lemlist cannot be read", code="DX102")
        if not re.fullmatch(r"[!-~]+", self._key):
            raise DestinationError(AUTH, "LEMLIST_API_KEY has characters that do not belong in a key", code="DX209")
        try:
            r = http.send(lambda: self._s.request(method, f"{API}{path}", auth=("", self._key), headers={"Accept": "application/json"}, timeout=http.TIMEOUT,
                                                  allow_redirects=False, **kw), repeatable=not write, attempts=1 if write else http.ATTEMPTS)
        except http.Unreachable as e:
            raise DestinationError(UNAVAILABLE, f"lemlist could not be reached ({e.reason})", e.ambiguous, "DX501") from e
        except requests.RequestException as e:          # sent, and the answer broke off
            raise DestinationError(UNAVAILABLE, "lemlist's answer did not arrive whole", write, "DX501") from e
        if r.status_code == 429:
            raise DestinationError(RATE_LIMITED, "lemlist is limiting requests", code="DX401", wait=http.retry_after(r))
        if r.status_code == 200:
            try:
                return r.json()
            except ValueError as e:
                raise DestinationError(INVALID, "lemlist sent an answer that is not the documented JSON", write) from e
        said = str(getattr(r, "text", "") or "")[:500]
        if r.status_code == 404 and missing and missing.casefold() in said.casefold():
            return None
        if r.status_code not in REFUSALS:
            raise DestinationError(UNAVAILABLE, f"lemlist answered HTTP {r.status_code}", write, "DX501")
        kind = REFUSALS[r.status_code]
        if _THERE.search(said):
            raise DestinationError(EXISTS, "the lead is already in the campaign")
        if _ELSEWHERE.search(said):
            raise DestinationError(REFUSED, "the lead is already in another campaign")
        words = {401: "lemlist rejected the API key", 402: "the lemlist plan does not include this"}.get(r.status_code)
        # Its own words can hold a contact's address or a colleague's.
        raise DestinationError(kind, words or f"lemlist refused it (HTTP {r.status_code})", code=CODE.get(kind, "DX601"), detail="" if words else mask(said, emails=True)[:200])

    def check_account(self) -> None:
        if not self.account_id:
            team = self._call("GET", "/team")            # also holds webhook addresses: only the id is taken
            self.account_id = str(team.get("_id") or "") if isinstance(team, dict) else ""
            if not self.account_id:
                raise DestinationError(INVALID, "lemlist did not say which team the API key belongs to")

    # -- reads ------------------------------------------------------------------
    def _contact(self, email: str) -> dict:
        found = self._call("GET", f"/contacts/{_at(email)}", missing="Contact not found")
        if found is None:
            return {}
        if not isinstance(found, dict) or not found.get("_id") or not isinstance(found.get("unsubscribed", False), bool):
            raise DestinationError(INVALID, "lemlist sent a contact that cannot be read")
        return found

    def enrollments(self, email: str) -> list[Enrollment]:
        rows = self._call("GET", f"/leads/{_at(email)}", missing="Lead not found", params={"version": "v2"})
        if not isinstance(rows, (list, type(None))):
            raise DestinationError(INVALID, "lemlist sent a list of leads that cannot be read")
        out = []
        try:
            for x in rows or ():
                about = x.get("variables") or {}
                if str(about.get("email") or email).strip().casefold() != email.casefold():
                    raise DestinationError(INVALID, "lemlist answered with a lead that has another address")
                out.append(Enrollment(str(x["_id"]), str(x["campaign"]["id"]), str(x["campaign"].get("name") or ""), str(about.get(MARK) or "")))
            listed = {str(x["campaignId"]) for x in self._contact(email).get("campaigns") or []}
        except (AttributeError, KeyError, TypeError) as e:
            raise DestinationError(INVALID, "lemlist sent a list of leads that cannot be read") from e
        if listed - {x.campaign for x in out}:          # one of the two lags, or a lead was removed
            raise DestinationError(UNAVAILABLE, "its list of leads and the contact do not agree on which campaigns this person is in", code="DX501")
        return out

    def opted_out(self, email: str) -> str:
        if self._contact(email).get("unsubscribed"):
            return "the contact is unsubscribed in lemlist"
        for value, what in ((email, "the address"), (email.rpartition("@")[2], "the address's domain")):
            found = self._call("GET", f"/v2/unsubscribes/variables/{_at(value)}", missing="Variable not found")
            if found is not None:
                return f"{what} is on lemlist's unsubscribe list"
        return ""

    def campaign(self, campaign_id: str) -> Campaign:
        found = self._call("GET", f"/campaigns/{_at(campaign_id)}")
        if not isinstance(found, dict) or str(found.get("_id")) != campaign_id or not isinstance(found.get("status"), str):
            raise DestinationError(INVALID, "lemlist sent a campaign that cannot be read")
        try:
            settings = self._call("GET", f"/campaigns/{_at(campaign_id)}/settings")
            launches = settings["automation"]["autoReview"]
        except DestinationError as e:
            if e.kind != PERMISSION:                    # smaller plans do not have this page
                raise
            launches = None
        except (KeyError, TypeError):
            launches = None
        return Campaign(campaign_id, str(found.get("name") or ""), found["status"], launches if isinstance(launches, bool) else None)

    # -- the one write ------------------------------------------------------------
    def check_writable(self, action: str, campaign_id: str) -> None:
        if self.read_only:
            raise DestinationError(REFUSED, f"write refused ({action}): this command only reads", code="DX302")
        if campaign_id not in self._allowed:
            raise DestinationError(REFUSED, f"write refused ({action}): the lemlist campaign {campaign_id} is not in ALLOWED_WRITE_CAMPAIGNS", code="DX302")

    def enroll(self, campaign_id: str, email: str, values: dict[str, str], key: str) -> str:
        self.check_writable("enroll_in_campaign", campaign_id)
        # fillEmptyOnly: what lemlist already knows about the person is never replaced. No enrichment is asked for: it costs credits.
        lead = self._call("POST", f"/campaigns/{_at(campaign_id)}/leads/", write=True, params={"deduplicate": "true", "updateStrategy": "fillEmptyOnly"},
                          json={**values, "email": email, MARK: key})
        return str(lead.get("_id") or "") if isinstance(lead, dict) else ""
