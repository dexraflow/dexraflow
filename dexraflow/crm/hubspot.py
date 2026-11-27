"""HubSpot connector.

Reads are plain API calls. Every write goes through `write()`, the write guard: it
refuses unless the portal id is listed in ALLOWED_WRITE_PORTALS and the token really
belongs to that portal. A 403 on a write becomes `MissingScope` with the scope to add.

Environment: HUBSPOT_ACCESS_TOKEN, HUBSPOT_PORTAL_ID, ALLOWED_WRITE_PORTALS,
and optionally HUBSPOT_APP_DOMAIN (default app.hubspot.com) for record links.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

import requests

from ..capabilities import CRM_ALL
from ..config import allowed_write_accounts
from ..util import parse_ts
from .base import CRM, CRMError, MissingScope, WriteRefused

log = logging.getLogger("dexraflow.hubspot")
API = "https://api.hubapi.com"
CONTACT_PROPERTIES = ["email", "firstname", "lastname", "createdate", "hubspot_owner_id", "hubspot_owner_assigneddate"]
# Scopes per call, from HubSpot's API reference.
SCOPES = {"set_owner": ["crm.objects.contacts.write"], "create_contact": ["crm.objects.contacts.write"],
          "create_task": ["crm.objects.contacts.write"], "read_emails": ["sales-email-read"],
          "read_calls": ["crm.objects.contacts.read"], "read_meetings": ["crm.objects.contacts.read"]}
TASK_TO_CONTACT = 204   # HubSpot association type "Task to contact"


class HubSpotError(CRMError):
    status: int | None = None
    body: Any = None


def scopes_from_error(body: Any, action: str) -> list[str]:
    """Scope names HubSpot put in a 403 body, else the documented ones for `action`."""
    found: list[str] = []

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            for k, v in o.items():
                if k in ("requiredGranularScopes", "missingScopes", "requiredScopes") and isinstance(v, list):
                    found.extend(str(x) for x in v)
                else:
                    walk(v)
        elif isinstance(o, list):
            for x in o:
                walk(x)
    walk(body)
    documented = SCOPES.get(action, [])
    return [x for x in documented if x in found] or documented or list(dict.fromkeys(found))


class HubSpotCRM(CRM):
    name = "hubspot"
    status = "official"
    capabilities = CRM_ALL
    env_vars = ("HUBSPOT_ACCESS_TOKEN", "HUBSPOT_PORTAL_ID", "ALLOWED_WRITE_PORTALS", "HUBSPOT_APP_DOMAIN")

    def __init__(self, token: str, portal_id: str, allowed_writes: set[str] | None = None,
                 app_domain: str = "app.hubspot.com", session: Any = None, timeout: int = 30):
        self.account_id = str(portal_id)
        self._allowed = allowed_write_accounts() if allowed_writes is None else {str(x) for x in allowed_writes}
        self._domain, self._timeout = app_domain, timeout
        self._s = session or requests.Session()
        self._s.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        self._token_portal: str | None = None
        self.scope_gaps: set[str] = set()     # read scopes found missing (never fatal)

    @classmethod
    def from_env(cls) -> "HubSpotCRM":
        token, portal = os.environ.get("HUBSPOT_ACCESS_TOKEN", ""), os.environ.get("HUBSPOT_PORTAL_ID", "")
        if not token or not portal:
            raise CRMError("Set HUBSPOT_ACCESS_TOKEN and HUBSPOT_PORTAL_ID in .env (see .env.example). "
                           "To try Dexraflow without an account, run: dexraflow demo")
        return cls(token, portal, app_domain=os.environ.get("HUBSPOT_APP_DOMAIN") or "app.hubspot.com")

    # -- transport --------------------------------------------------------------
    def _call(self, method: str, url: str, **kw: Any) -> dict:
        for attempt in range(4):
            r = self._s.request(method, url, timeout=self._timeout, **kw)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                err = HubSpotError(f"{method} {url.split('?')[0]} -> HTTP {r.status_code}")
                err.status = r.status_code
                try:
                    err.body = r.json()
                except ValueError:
                    err.body = None
                raise err
            try:
                return r.json() if r.text else {}
            except ValueError:
                return {}
        raise HubSpotError(f"{method} {url.split('?')[0]} failed after retries")

    def write(self, method: str, url: str, *, action: str, **kw: Any) -> dict:
        """THE write guard: every change to HubSpot goes through here."""
        if not self.account_id or self.account_id not in self._allowed:
            raise WriteRefused(f"write refused ({action}): portal {self.account_id or '<unknown>'} is not in ALLOWED_WRITE_PORTALS")
        if self._token_portal is None:
            self._token_portal = str(self._call("GET", f"{API}/account-info/v3/details").get("portalId") or "")
        if self._token_portal != self.account_id:
            raise WriteRefused(f"write refused ({action}): the token belongs to another portal than {self.account_id}")
        try:
            return self._call(method, url, **kw)
        except HubSpotError as e:
            if e.status == 403:
                raise MissingScope(action, scopes_from_error(e.body, action)) from e
            raise

    # -- reads ------------------------------------------------------------------
    def owners(self) -> dict[str, str]:
        rows = self._call("GET", f"{API}/crm/v3/owners", params={"limit": 100}).get("results", [])
        return {str(o["id"]): " ".join(x for x in (o.get("firstName"), o.get("lastName")) if x) or f"owner {o['id']}"
                for o in rows}

    @staticmethod
    def _contact(c: dict) -> dict:
        p = c.get("properties", {}) or {}
        return {"id": str(c.get("id")), "email": (p.get("email") or "").strip().lower(),
                "created_at": parse_ts(p.get("createdate")), "owner_id": p.get("hubspot_owner_id") or None,
                "owner_assigned_at": parse_ts(p.get("hubspot_owner_assigneddate")),
                "first_name": (p.get("firstname") or "").strip(), "last_name": (p.get("lastname") or "").strip()}

    def _search(self, filters: list[dict]) -> list[dict]:
        out, after = [], None
        while True:
            body: dict[str, Any] = {"filterGroups": [{"filters": filters}], "properties": CONTACT_PROPERTIES, "limit": 100,
                                    "sorts": [{"propertyName": "createdate", "direction": "ASCENDING"}]}
            if after:
                body["after"] = after
            j = self._call("POST", f"{API}/crm/v3/objects/contacts/search", json=body)
            out += [self._contact(c) for c in j.get("results", [])]
            after = j.get("paging", {}).get("next", {}).get("after")
            if not after:
                return out

    def contacts_created_between(self, since: datetime, until: datetime) -> list[dict]:
        ms = lambda d: str(int(d.timestamp() * 1000))   # noqa: E731
        return self._search([{"propertyName": "createdate", "operator": "GTE", "value": ms(since)},
                             {"propertyName": "createdate", "operator": "LTE", "value": ms(until)}])

    def contact_by_email(self, email: str) -> dict | None:
        found = self._search([{"propertyName": "email", "operator": "EQ", "value": email}])
        return found[0] if found else None

    def contact_by_id(self, contact_id: str) -> dict | None:
        try:
            return self._contact(self._call("GET", f"{API}/crm/v3/objects/contacts/{contact_id}",
                                            params={"properties": ",".join(CONTACT_PROPERTIES)}))
        except HubSpotError as e:
            if e.status == 404:
                return None
            raise

    def first_reply(self, contact_id: str, after: datetime) -> dict | None:
        """Read from the contact's associations, not its activity-date properties (tasks
        created by a workflow update those without anyone replying). Inbound emails from
        the lead are not a reply."""
        best: dict | None = None
        for kind in ("emails", "calls", "meetings"):
            try:
                j = self._call("GET", f"{API}/crm/v4/objects/contacts/{contact_id}/associations/{kind}", params={"limit": 100})
                ids = [str(r["toObjectId"]) for r in j.get("results", [])]
                if not ids:
                    continue
                batch = self._call("POST", f"{API}/crm/v3/objects/{kind}/batch/read", json={
                    "inputs": [{"id": i} for i in ids[:100]], "properties": ["hs_timestamp", "hs_createdate", "hs_email_direction"]})
            except HubSpotError as e:
                if e.status != 403:
                    raise
                self.scope_gaps.update(scopes_from_error(e.body, f"read_{kind}"))
                continue
            for o in batch.get("results", []):
                p = o.get("properties", {}) or {}
                if kind == "emails" and (p.get("hs_email_direction") or "").upper() == "INCOMING_EMAIL":
                    continue
                ts = parse_ts(p.get("hs_timestamp")) or parse_ts(p.get("hs_createdate"))
                if ts and ts > after and (best is None or ts < best["at"]):
                    best = {"at": ts, "kind": kind[:-1]}
        return best

    def record_url(self, contact_id: str) -> str | None:
        return f"https://{self._domain}/contacts/{self.account_id}/record/0-1/{contact_id}"

    def form_submissions(self, form_id: str, since: datetime, until: datetime) -> list[dict]:
        """Submissions to one form. Spam-blocked submissions are not returned by HubSpot."""
        out, after = [], None
        while True:
            params: dict[str, Any] = {"limit": 50}
            if after:
                params["after"] = after
            j = self._call("GET", f"{API}/form-integrations/v1/submissions/forms/{form_id}", params=params)
            results = j.get("results", [])
            for r in results:                       # newest first
                ts = parse_ts(r.get("submittedAt"))
                if ts is None or ts > until:
                    continue
                if ts < since:
                    return out
                values = {v.get("name"): v.get("value") for v in r.get("values", [])}
                email = (values.get("email") or "").strip().lower()
                if email:
                    out.append({"email": email, "submitted_at": ts, "source": "HubSpot form", "values": values})
            after = j.get("paging", {}).get("next", {}).get("after")
            if not after or not results:
                return out

    # -- writes -----------------------------------------------------------------
    def set_owner(self, contact_id: str, owner_id: str | None) -> None:
        self.write("PATCH", f"{API}/crm/v3/objects/contacts/{contact_id}", action="set_owner",
                   json={"properties": {"hubspot_owner_id": owner_id or ""}})

    def create_contact(self, properties: dict[str, str]) -> dict:
        return self._contact(self.write("POST", f"{API}/crm/v3/objects/contacts", action="create_contact",
                                        json={"properties": properties}))

    def create_task(self, contact_id: str, owner_id: str | None, subject: str, body: str = "") -> str:
        props = {"hs_task_subject": subject, "hs_task_body": body, "hs_task_status": "NOT_STARTED",
                 "hs_task_priority": "HIGH", "hs_task_type": "TODO", "hs_timestamp": datetime.now(timezone.utc).isoformat()}
        if owner_id:
            props["hubspot_owner_id"] = owner_id
        j = self.write("POST", f"{API}/crm/v3/objects/tasks", action="create_task", json={
            "properties": props, "associations": [{"to": {"id": contact_id}, "types": [
                {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": TASK_TO_CONTACT}]}]})
        return str(j.get("id"))
