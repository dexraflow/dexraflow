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
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from .. import http
from ..capabilities import CRM_ALL, READ_DEALS
from ..promises import TYPES
from ..config import allowed_write_accounts
from ..errors import DexraflowError, hide
from ..util import parse_ts
from .base import CRM, CRMError, MissingScope, TaskWorkedOn, WriteRefused

log = logging.getLogger("dexraflow.hubspot")
API = "https://api.hubapi.com"
CONTACT_PROPERTIES = ["email", "firstname", "lastname", "createdate", "hubspot_owner_id", "hubspot_owner_assigneddate"]
# Scopes per call, from HubSpot's API reference.
SCOPES = {"set_owner": ["crm.objects.contacts.write"], "create_contact": ["crm.objects.contacts.write"],
          "create_task": ["crm.objects.contacts.write"], "delete_task": ["crm.objects.contacts.write"], "read_emails": ["sales-email-read"],
          "read_calls": ["crm.objects.contacts.read"], "read_meetings": ["crm.objects.contacts.read"],
          "read_deals": ["crm.objects.deals.read"],
          # The recovery engine (dexraflow/recovery): the same scopes as above, nothing new.
          "update_contact_properties": ["crm.objects.contacts.write"], "assign_contact_owner": ["crm.objects.contacts.write"],
          "create_follow_up_task": ["crm.objects.contacts.write"], "read_tasks": ["crm.objects.contacts.read"],
          "read_contact": ["crm.objects.contacts.read"], "read_owners": ["crm.objects.owners.read"]}
BATCH = 100             # HubSpot: "batch operations are limited to 100 records at a time"
ASSOCIATION_INPUTS = 1000   # HubSpot: at most 1,000 ids in one associations batch read
ADDITIONAL = "hs_additional_emails"     # a contact's other addresses, joined with ";"
SEARCH_GROUPS = 5       # HubSpot: at most 5 filter groups (joined by OR) in one search
ACTIVITY_PAGE = 500      # HubSpot: at most 500 associated records in one page
ACTIVITY_PAGES = 4       # pages of emails, calls or meetings read for one contact: 2,000 of each
TASK_TO_CONTACT = 204   # HubSpot association type "Task to contact"


class HubSpotError(CRMError):
    status: int | None = None
    body: Any = None
    code = "DX601"
    ambiguous = False      # True when a write may or may not have reached HubSpot
    wait: float | None = None   # after a rate limit: the seconds HubSpot asked us to wait, if it said
    detail: str | None = None   # the method and address of the call: shown only with --debug, never logged


class NotPrepared(HubSpotError):
    """A write that must not wait was not sent, because something would have to be asked first. See `prepare`."""
    code = "DX501"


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
    capabilities = CRM_ALL | {READ_DEALS}     # deals are read only by the look-back audit, and are optional
    env_vars = ("HUBSPOT_ACCESS_TOKEN", "HUBSPOT_PORTAL_ID", "ALLOWED_WRITE_PORTALS", "HUBSPOT_APP_DOMAIN")
    # What HubSpot promises after a form fill (see docs/promises.md). Declarations only: the
    # windows are the defaults, and rules.yaml still sets the ones the checks use.
    promises = (TYPES["contact_to_owner"], TYPES["owner_to_reply"])

    def __init__(self, token: Any, portal_id: str, allowed_writes: set[str] | None = None,
                 app_domain: str = "app.hubspot.com", session: Any = None, timeout: int = 30):
        """`token` is the token itself, or what gives a valid one before each request: `now(write)`, `held()` for the one that needs
        no question, and `refused(token)` when HubSpot did not take it (`dexraflow/server/tokens.py`)."""
        self.account_id = str(portal_id)
        self._allowed = allowed_write_accounts() if allowed_writes is None else {str(x) for x in allowed_writes}
        self._domain, self._timeout = app_domain, timeout
        self._s = session or http.own_session()
        self._tokens = None if isinstance(token, str) else token
        self._s.headers.update({"Content-Type": "application/json", **({} if self._tokens else {"Authorization": f"Bearer {hide(token)}"})})
        self._token_of = ""                   # the token for which `_token_portal` was asked
        self._token_portal: str | None = None
        self.scope_gaps: set[str] = set()     # read scopes found missing (never fatal)
        self.server_date: str | None = None   # HubSpot's clock, from the last answer (used by `doctor`)

    @classmethod
    def from_env(cls) -> "HubSpotCRM":
        token, portal = os.environ.get("HUBSPOT_ACCESS_TOKEN", ""), os.environ.get("HUBSPOT_PORTAL_ID", "")
        if not token or not portal:
            err = CRMError("Set HUBSPOT_ACCESS_TOKEN and HUBSPOT_PORTAL_ID in .env (see .env.example). "
                           "To try Dexraflow without an account, run: dexraflow demo")
            err.code = "DX102"
            raise err
        return cls(token, portal, app_domain=os.environ.get("HUBSPOT_APP_DOMAIN") or "app.hubspot.com")

    # -- transport --------------------------------------------------------------
    def _valid(self, write: bool) -> str:
        """A token that is valid now, from what gives them. Without one nothing is sent."""
        try:
            token = self._tokens.now(write)     # type: ignore[union-attr]
        except DexraflowError as e:
            err = HubSpotError(str(e))
            err.code, err.status = e.code, {"DX102": 401, "DX401": 429}.get(e.code)
            raise err from e
        if token != self._token_of:             # another token: whose it is has to be asked again before a write
            self._token_of, self._token_portal = token, None
        return token

    def _call(self, method: str, url: str, *, repeatable: bool = True, attempts: int = http.ATTEMPTS, write: bool = False, token: str = "", **kw: Any) -> dict:
        """One request, with a timeout and retries (see dexraflow/http.py). `repeatable` is
        False for a call that creates something: it is then retried only when HubSpot
        clearly did not act on it. With `token` it is sent with this one, and nobody is asked for another."""
        used: list[str] = []

        def ask() -> Any:
            own = {}
            if self._tokens:
                used.append(token or self._valid(write))
                own = {"headers": {"Authorization": f"Bearer {used[-1]}"}}
            return self._s.request(method, url, timeout=timeout, **{"allow_redirects": False, **own, **kw})
        # The message never holds the request address: its path can carry a record id.
        where, host = f"{method} {url.split('?')[0]}", urlsplit(url).netloc or "api.hubapi.com"
        timeout = self._timeout if repeatable and method == "GET" else (min(http.CONNECT, self._timeout), self._timeout)
        try:
            r = http.send(ask, repeatable=repeatable, attempts=attempts)
            if r.status_code == 401 and self._tokens:        # it can end earlier than HubSpot said. A read is asked once more, with a new one. A write never is: whoever sent it looks first
                self._tokens.refused(used[-1])
                r = r if write else http.send(ask, repeatable=repeatable, attempts=attempts)
        except http.Unreachable as e:
            err = HubSpotError(f"Could not reach HubSpot at {host} ({e.reason})")
            err.code, err.ambiguous, err.detail = "DX501", e.ambiguous, where
            raise err from e
        self.server_date = (getattr(r, "headers", None) or {}).get("Date") or self.server_date
        if 300 <= r.status_code < 400:          # following it would send the token, or a write, to an address that nobody chose
            err = HubSpotError(f"HubSpot at {host} answered with a redirect (HTTP {r.status_code}), which is not followed")
            err.code, err.status, err.detail, err.ambiguous = "DX603", r.status_code, where, not repeatable
            raise err
        if r.status_code >= 400:
            status = r.status_code
            if status == 429:
                err = HubSpotError(f"HubSpot at {host} is limiting requests and kept doing so after {attempts} tries"
                                   if attempts > 1 else f"HubSpot at {host} is limiting requests")
                err.code, err.wait = "DX401", http.retry_after(r)
            elif status >= 500:
                err = HubSpotError(f"HubSpot at {host} had a temporary failure (HTTP {status})")
                err.code, err.ambiguous = "DX501", not repeatable
            elif status == 401:
                err = HubSpotError("HubSpot rejected the access token (HTTP 401)")
                err.code = "DX201"
            else:
                err = HubSpotError(f"HubSpot answered HTTP {status} to a {method} request")
                err.code = "DX301" if status == 403 else "DX601"
            err.status, err.detail = status, where
            try:
                err.body = http.answer(r)
            except ValueError:
                err.body = None
            raise err
        try:
            return http.answer(r) if r.text else {}
        except ValueError:
            return {}

    def write(self, method: str, url: str, *, action: str, once: bool = False, **kw: Any) -> dict:
        """THE write guard: every change to HubSpot goes through here. `once` sends the request
        a single time, for a caller that must look at the record again before each try. Nothing is asked
        and nothing waits before it: what is not known yet raises NotPrepared, and nothing was sent."""
        self._check_write(action, ask=not once)
        if once:
            kw["attempts"] = 1
            if self._tokens:
                kw["token"] = self._tokens.held()
                if not kw["token"] or kw["token"] != self._token_of:        # it ends soon, or it is not the one whose account was asked
                    raise NotPrepared("the login at HubSpot has to be renewed first, so nothing was sent")
        try:
            return self._call(method, url, repeatable=method != "POST" and not once, **({"write": True} if self._tokens else {}), **kw)   # a POST creates a record
        except HubSpotError as e:
            if e.status == 403:
                raise MissingScope(action, scopes_from_error(e.body, action)) from e
            raise

    def _check_write(self, action: str, ask: bool = True) -> None:
        """Refuse unless this portal is allowed and the token belongs to it. A write that reads
        first (delete_task) calls this before its read, so a refused write makes no request at all.
        Without `ask` it sends nothing itself."""
        if not self.account_id or self.account_id not in self._allowed:
            raise WriteRefused(f"write refused ({action}): portal {self.account_id or '<unknown>'} is not in ALLOWED_WRITE_PORTALS")
        if self._token_portal is None:
            if not ask:
                raise NotPrepared("whose account the HubSpot token is for has to be asked first, so nothing was sent")
            self._ask_portal()
        if self._token_portal != self.account_id:
            raise WriteRefused(f"write refused ({action}): the token belongs to another portal than {self.account_id}")

    def _ask_portal(self) -> None:
        self._token_portal = str(self._call("GET", f"{API}/account-info/v3/details").get("portalId") or "")

    def prepare(self) -> bool:
        """Ask now for what a write needs to know: a token that lasts a while, and whose it is. True when the account was asked,
        so what was read before that may be old. For an account that may not be written to nothing is asked. The guard refuses that one, and a token of another account."""
        if self.account_id not in self._allowed:
            return False
        if self._tokens:
            self._valid(False)
        if self._token_portal is not None:
            return False
        self._ask_portal()
        return True

    # -- reads ------------------------------------------------------------------
    def owners(self) -> dict[str, str]:
        """The active owners: {id: name}."""
        return {o.id: o.name for o in self._owner_pages(archived=False)}

    def owner_list(self) -> list:
        """Active owners, then deactivated ones (HubSpot lists those with archived=true)."""
        active = self._owner_pages(archived=False)
        seen = {o.id for o in active}
        return active + [o for o in self._owner_pages(archived=True) if o.id not in seen]

    def _owner_pages(self, archived: bool) -> list:
        from ..owners import parse_hubspot
        out, after, seen = [], None, set()
        while True:
            params: dict[str, Any] = {"limit": 100, "archived": "true" if archived else "false"}
            if after:
                params["after"] = after
            j = self._call("GET", f"{API}/crm/v3/owners", params=params)
            if not isinstance(j, dict) or not isinstance(j.get("results"), list):
                raise CRMError("HubSpot's owner list has no `results`")
            out += parse_hubspot(j["results"], active=not archived)      # id and name only; no email is kept
            after = j.get("paging", {}).get("next", {}).get("after")
            if not after:
                return out
            if after in seen or len(seen) >= 1000:
                raise CRMError("HubSpot repeated a page of the owner list, or never ended it")
            seen.add(after)

    @staticmethod
    def _contact(c: dict) -> dict:
        p = c.get("properties", {}) or {}
        return {"id": str(c.get("id")), "email": (p.get("email") or "").strip().lower(),
                "created_at": parse_ts(p.get("createdate")), "owner_id": p.get("hubspot_owner_id") or None,
                "owner_assigned_at": parse_ts(p.get("hubspot_owner_assigneddate")),
                "first_name": (p.get("firstname") or "").strip(), "last_name": (p.get("lastname") or "").strip()}

    @staticmethod
    def _additional(row: dict) -> list[str]:
        """The contact's other addresses, from a row read with the property ADDITIONAL."""
        return [e.strip() for e in ((row.get("properties") or {}).get(ADDITIONAL) or "").lower().split(";") if e.strip()]

    def _search(self, filters: list[dict]) -> list[dict]:
        return [self._contact(c) for c in self._search_any([filters], CONTACT_PROPERTIES)]

    def _search_any(self, groups: list[list[dict]], properties: list[str]) -> list[dict]:
        """The contacts, as HubSpot sends them, that match every filter of at least one group."""
        out, after = [], None
        while True:
            body: dict[str, Any] = {"filterGroups": [{"filters": g} for g in groups], "properties": properties, "limit": 100,
                                    "sorts": [{"propertyName": "createdate", "direction": "ASCENDING"}]}
            if after:
                body["after"] = after
            j = self._call("POST", f"{API}/crm/v3/objects/contacts/search", json=body)
            out += j.get("results", [])
            after = j.get("paging", {}).get("next", {}).get("after")
            if not after:
                return out

    def contacts_created_between(self, since: datetime, until: datetime) -> list[dict]:
        ms = lambda d: str(int(d.timestamp() * 1000))   # noqa: E731
        return self._search([{"propertyName": "createdate", "operator": "GTE", "value": ms(since)},
                             {"propertyName": "createdate", "operator": "LTE", "value": ms(until)}])

    def contact_by_email(self, email: str) -> dict | None:
        """The contact with this primary address, else the oldest one that has it as an additional
        address. One search asks for both, so a lead with no contact costs no extra request."""
        email = email.strip().lower()
        rows = self._search_any([[{"propertyName": name, "operator": "EQ", "value": email}] for name in ("email", ADDITIONAL)],
                                [*CONTACT_PROPERTIES, ADDITIONAL])
        primary = [c for c in map(self._contact, rows) if c["email"] == email]
        found = primary or [self._contact(row) for row in rows if email in self._additional(row)]
        return found[0] if found else None

    def contact_by_id(self, contact_id: str) -> dict | None:
        try:
            return self._contact(self._call("GET", f"{API}/crm/v3/objects/contacts/{contact_id}",
                                            params={"properties": ",".join(CONTACT_PROPERTIES)}))
        except HubSpotError as e:
            if e.status == 404:
                return None
            raise

    def _activity_ids(self, contact_id: str, kind: str) -> tuple[list[str], bool]:
        """The contact's linked emails, calls or meetings, and whether that is all of them
        (False when HubSpot had more after ACTIVITY_PAGES pages)."""
        ids: list[str] = []
        params: dict[str, Any] = {"limit": ACTIVITY_PAGE}
        for _ in range(ACTIVITY_PAGES):
            j = self._call("GET", f"{API}/crm/v4/objects/contacts/{contact_id}/associations/{kind}", params=dict(params))
            ids += [str(r["toObjectId"]) for r in j.get("results", [])]
            after = ((j.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                return ids, True
            params["after"] = after
        return ids, False

    def first_reply(self, contact_id: str, after: datetime) -> dict | None:
        """Read from the contact's associations, not its activity-date properties (tasks
        created by a workflow update those without anyone replying). Inbound emails from
        the lead are not a reply.

        None means every linked email, call and meeting was read. A contact with more than
        ACTIVITY_PAGES pages of one kind raises HubSpotError when no reply was among those read;
        when one was, it is returned, though an earlier one may be among those not read."""
        best: dict | None = None
        unread: list[str] = []
        for kind in ("emails", "calls", "meetings"):
            try:
                ids, complete = self._activity_ids(contact_id, kind)
                rows = self._batch_read(kind, ids, ["hs_timestamp", "hs_createdate", "hs_email_direction"])
            except HubSpotError as e:
                if e.status != 403:
                    raise
                self.scope_gaps.update(scopes_from_error(e.body, f"read_{kind}"))
                continue
            if not complete:
                unread.append(kind)
            for o in rows:
                p = o.get("properties", {}) or {}
                if kind == "emails" and (p.get("hs_email_direction") or "").upper() == "INCOMING_EMAIL":
                    continue
                ts = parse_ts(p.get("hs_timestamp")) or parse_ts(p.get("hs_createdate"))
                if ts and ts > after and (best is None or ts < best["at"]):
                    best = {"at": ts, "kind": kind[:-1]}
        if best is None and unread:
            raise HubSpotError(f"HubSpot lists more than {ACTIVITY_PAGE * ACTIVITY_PAGES:,} {' and '.join(unread)} on this contact, "
                               "and no reply was among those read, so Dexraflow cannot tell whether anyone replied")
        return best

    # -- bulk reads, used by the look-back audit ---------------------------------
    def _batch_read(self, kind: str, ids: list[str], properties: list[str], id_property: str | None = None) -> list[dict]:
        out: list[dict] = []
        for i in range(0, len(ids), BATCH):
            body: dict[str, Any] = {"inputs": [{"id": x} for x in ids[i:i + BATCH]], "properties": properties}
            if id_property:
                body["idProperty"] = id_property
            out += self._call("POST", f"{API}/crm/v3/objects/{kind}/batch/read", json=body).get("results", [])
        return out

    def _associated(self, to: str, contact_ids: list[str]) -> dict[str, list[str]]:
        """{contact id: [ids of the linked `to` objects]}, following each contact's own paging."""
        out: dict[str, list[str]] = {}
        pending: list[dict] = [{"id": str(c)} for c in contact_ids]
        while pending:
            chunk, pending = pending[:ASSOCIATION_INPUTS], pending[ASSOCIATION_INPUTS:]
            j = self._call("POST", f"{API}/crm/v4/associations/contacts/{to}/batch/read", json={"inputs": chunk})
            for r in j.get("results", []):
                cid = str((r.get("from") or {}).get("id"))
                out.setdefault(cid, []).extend(str(t["toObjectId"]) for t in r.get("to", []) if t.get("toObjectId") is not None)
                more = ((r.get("paging") or {}).get("next") or {}).get("after")
                if more:
                    pending.append({"id": cid, "after": more})
        return out

    def contacts_by_emails(self, emails: list[str]) -> dict[str, dict]:
        """A contact counts for each of its addresses, the primary one and the additional ones.
        The batch read finds the primary ones; what it leaves is searched among the additional ones."""
        wanted = sorted({e.strip().lower() for e in emails if e and e.strip()})
        properties = [*CONTACT_PROPERTIES, ADDITIONAL]
        out: dict[str, dict] = {}

        def add(rows: list[dict]) -> None:
            for row in rows:
                contact = self._contact(row)
                if contact["email"] in wanted:
                    out[contact["email"]] = contact             # the primary address wins
                for other in self._additional(row):
                    if other in wanted:
                        out.setdefault(other, contact)

        add(self._batch_read("contacts", wanted, properties, id_property="email"))
        missing = [e for e in wanted if e not in out]
        for i in range(0, len(missing), SEARCH_GROUPS):
            add(self._search_any([[{"propertyName": ADDITIONAL, "operator": "EQ", "value": e}]
                                  for e in missing[i:i + SEARCH_GROUPS]], properties))
        return out

    def first_replies(self, wanted: list[tuple[str, datetime]]) -> dict[str, dict]:
        after = {str(cid): when for cid, when in wanted}
        best: dict[str, dict] = {}
        for kind in ("emails", "calls", "meetings"):
            try:
                linked = self._associated(kind, list(after))
                ids = sorted({i for linked_ids in linked.values() for i in linked_ids})
                rows = {str(o.get("id")): o.get("properties") or {}
                        for o in self._batch_read(kind, ids, ["hs_timestamp", "hs_createdate", "hs_email_direction"])}
            except HubSpotError as e:
                if e.status != 403:
                    raise
                self.scope_gaps.update(scopes_from_error(e.body, f"read_{kind}"))
                continue
            for cid, linked_ids in linked.items():
                for oid in linked_ids:
                    p = rows.get(oid) or {}
                    if kind == "emails" and (p.get("hs_email_direction") or "").upper() == "INCOMING_EMAIL":
                        continue                 # a message from the lead is not a reply
                    ts = parse_ts(p.get("hs_timestamp")) or parse_ts(p.get("hs_createdate"))
                    if ts and cid in after and ts > after[cid] and (cid not in best or ts < best[cid]["at"]):
                        best[cid] = {"at": ts, "kind": kind[:-1]}
        return best

    def deals_for(self, contact_ids: list[str]) -> dict[str, list[dict]]:
        try:
            linked = self._associated("deals", [str(c) for c in contact_ids])
            ids = sorted({i for linked_ids in linked.values() for i in linked_ids})
            rows = {str(o.get("id")): o.get("properties") or {}
                    for o in self._batch_read("deals", ids, ["createdate", "dealstage", "hs_is_closed_won"])}
        except HubSpotError as e:
            if e.status == 403:
                raise MissingScope("read_deals", scopes_from_error(e.body, "read_deals")) from e
            raise
        won = {"true": True, "false": False}
        return {cid: [{"id": oid, "created_at": parse_ts((rows.get(oid) or {}).get("createdate")),
                       "stage": (rows.get(oid) or {}).get("dealstage") or "",
                       "won": won.get(str((rows.get(oid) or {}).get("hs_is_closed_won")).lower())} for oid in linked_ids]
                for cid, linked_ids in linked.items() if linked_ids}

    def record_url(self, contact_id: str) -> str | None:
        return f"https://{self._domain}/contacts/{self.account_id}/record/0-1/{contact_id}"

    def form_name(self, form_id: str) -> str | None:
        """The name a form has in HubSpot, or None when HubSpot does not know the form.
        One read (GET /marketing/v3/forms/{formId}, scope `forms`, the same scope as reading
        its submissions). Raises HubSpotError for anything else, such as a missing scope."""
        try:
            name = self._call("GET", f"{API}/marketing/v3/forms/{form_id}").get("name")
        except HubSpotError as e:
            if e.status == 404:
                return None
            raise
        return str(name).strip() or None if name else None

    def list_forms(self, limit: int = 500) -> list[dict]:
        """The account's forms as [{id, name}], for choosing which ones are demo requests.
        GET /marketing/v3/forms (scope `forms`), every page up to `limit` forms. Read-only."""
        out, after = [], None
        while len(out) < limit:
            params: dict[str, Any] = {"limit": 100}
            if after:
                params["after"] = after
            j = self._call("GET", f"{API}/marketing/v3/forms", params=params)
            out += [{"id": str(r.get("id")), "name": str(r.get("name") or "").strip() or f"form {r.get('id')}"}
                    for r in j.get("results", []) if r.get("id")]
            after = (j.get("paging") or {}).get("next", {}).get("after")
            if not after:
                break
        return out[:limit]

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

    def delete_task(self, task_id: str) -> None:
        """Only while the task is NOT_STARTED: a task a rep has worked on is real activity.
        HubSpot's DELETE archives the task (it goes to the recycling bin), it is not purged."""
        self._check_write("delete_task")
        try:
            j = self._call("GET", f"{API}/crm/v3/objects/tasks/{task_id}", params={"properties": "hs_task_status"})
        except HubSpotError as e:
            if e.status == 404:
                return              # already gone: nothing left to remove
            raise
        status = (j.get("properties") or {}).get("hs_task_status")
        if status != "NOT_STARTED":                 # unknown counts as worked on: never guess towards deleting
            raise TaskWorkedOn(f"task {task_id} is {status or 'of unknown status'}")
        try:
            self.write("DELETE", f"{API}/crm/v3/objects/tasks/{task_id}", action="delete_task")
        except HubSpotError as e:
            if e.status != 404:     # removed in the meantime
                raise
