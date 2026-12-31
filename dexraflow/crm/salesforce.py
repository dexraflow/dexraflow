"""Salesforce: a CRM connector. EXPERIMENTAL until confirmed on a real sandbox account.

Demo requests in Salesforce usually arrive as Leads (Web-to-Lead, or a form tool's
integration), so this connector reads Leads by default. Set SALESFORCE_OBJECT=Contact for an
org that creates Contacts instead. Either way, Dexraflow calls the record a "contact".

A Lead that sits in a queue has nobody working it. Salesforce never leaves OwnerId empty, so
this connector reports a record owned by a queue (an id starting with 00G) as having no
owner, which is what Dexraflow's checks mean by "no owner".

Reads use the REST API and SOQL. Every write goes through `_write`, the write guard: it
refuses unless the org id is listed in ALLOWED_WRITE_PORTALS and the token really belongs to
that org. A 403 on a write becomes `MissingScope` with the permission to add.

Environment: SALESFORCE_ACCESS_TOKEN, SALESFORCE_INSTANCE_URL, SALESFORCE_ORG_ID,
ALLOWED_WRITE_PORTALS, and optionally SALESFORCE_OBJECT (Lead or Contact, default Lead) and
SALESFORCE_API_VERSION (default below).
"""
from __future__ import annotations

import os
import re
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from .. import http
from ..capabilities import CRM_ALL, DELETE_TASK
from ..config import allowed_write_accounts
from ..promises import TYPES
from ..util import parse_ts
from .base import CRM, CRMError, MissingScope, WriteRefused

API_VERSION = "62.0"          # Winter '25. Any version the org supports works; set SALESFORCE_API_VERSION to change it.
OBJECTS = ("Lead", "Contact")
QUEUE_PREFIX = "00G"          # ids of queues (Group records); users start with 005
ID = re.compile(r"^[a-zA-Z0-9]{15}(?:[a-zA-Z0-9]{3})?$")
REPLY_SUBTYPES = ("Email", "Call")     # Task.TaskSubtype values that are a rep's own touch; ListEmail (mass email) is not
NOT_PROVIDED = "[not provided]"         # Lead requires LastName and Company; used when the form gave neither
# Permissions per write, in Salesforce's words, for MissingScope.
PERMISSIONS = {"set_owner": ["Edit on {obj}", "Transfer Leads or Transfer Record"],
               "create_contact": ["Create on {obj}"], "create_task": ["Edit Tasks"]}
FIELDS = {"Lead": ["Id", "Email", "FirstName", "LastName", "CreatedDate", "OwnerId"],
          "Contact": ["Id", "Email", "FirstName", "LastName", "CreatedDate", "OwnerId"]}
PROPERTY_FIELDS = {"email": "Email", "firstname": "FirstName", "lastname": "LastName", "company": "Company",
                   "jobtitle": "Title", "phone": "Phone", "website": "Website"}


class SalesforceError(CRMError):
    status: int | None = None
    body: Any = None
    code = "DX601"
    ambiguous = False      # True when a write may or may not have reached Salesforce
    detail: str | None = None   # the method and path of the call: shown only with --debug, never logged


def soql_string(value: str) -> str:
    """A SOQL string literal: quotes and backslashes escaped."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def soql_datetime(d: datetime) -> str:
    """A SOQL dateTime literal in UTC (no quotes)."""
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sf_ts(value: Any) -> datetime | None:
    """Salesforce writes times as 2026-11-24T10:00:01.000+0000; Python 3.10 needs +00:00."""
    if isinstance(value, str):
        value = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", value)
    return parse_ts(value)


def checked_id(value: str) -> str:
    """A Salesforce record id, checked before it goes into a query or a path."""
    value = str(value or "").strip()
    if not ID.match(value):
        raise CRMError("not a Salesforce record id")
    return value


def error_codes(body: Any) -> list[str]:
    """Salesforce errors come as a list of {"message", "errorCode"}."""
    rows = body if isinstance(body, list) else [body] if isinstance(body, dict) else []
    return [str(r.get("errorCode")) for r in rows if isinstance(r, dict) and r.get("errorCode")]


class SalesforceCRM(CRM):
    name = "salesforce"
    status = "experimental"
    capabilities = CRM_ALL - {DELETE_TASK}      # declare a capability only once its method works
    env_vars = ("SALESFORCE_ACCESS_TOKEN", "SALESFORCE_INSTANCE_URL", "SALESFORCE_ORG_ID", "SALESFORCE_OBJECT",
                "SALESFORCE_API_VERSION", "ALLOWED_WRITE_PORTALS")
    # The same path as HubSpot: a new lead gets an owner (not a queue), then a logged reply.
    # Declarations only: the windows are the defaults, and rules.yaml sets the ones the checks use.
    promises = (TYPES["contact_to_owner"], TYPES["owner_to_reply"])

    def __init__(self, token: str, account_id: str, allowed_writes: set[str] | None = None,
                 instance_url: str = "https://example.my.salesforce.com", object_name: str = "Lead",
                 api_version: str = API_VERSION, session: Any = None, timeout: int = 30):
        if object_name not in OBJECTS:
            raise CRMError(f"SALESFORCE_OBJECT must be one of {', '.join(OBJECTS)}")
        self.account_id = str(account_id)
        self._allowed = allowed_write_accounts() if allowed_writes is None else {str(x) for x in allowed_writes}
        self._instance = instance_url.rstrip("/")
        self._base = f"{self._instance}/services/data/v{api_version.lstrip('v')}"
        self._obj, self._timeout = object_name, timeout
        self._s = session or http.own_session()
        self._s.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        self._token_org: str | None = None

    @classmethod
    def from_env(cls) -> "SalesforceCRM":
        token = os.environ.get("SALESFORCE_ACCESS_TOKEN", "")
        instance = os.environ.get("SALESFORCE_INSTANCE_URL", "")
        org = os.environ.get("SALESFORCE_ORG_ID", "")
        if not token or not instance or not org:
            err = CRMError("Set SALESFORCE_ACCESS_TOKEN, SALESFORCE_INSTANCE_URL and SALESFORCE_ORG_ID in .env "
                           "(see .env.example and docs/connectors/salesforce.md).")
            err.code = "DX102"
            raise err
        if not instance.startswith("https://"):
            err = CRMError("SALESFORCE_INSTANCE_URL must start with https://, for example https://yourcompany.my.salesforce.com")
            err.code = "DX102"
            raise err
        return cls(token, org, instance_url=instance, object_name=os.environ.get("SALESFORCE_OBJECT") or "Lead",
                   api_version=os.environ.get("SALESFORCE_API_VERSION") or API_VERSION)

    # -- transport: every request goes through here ------------------------------
    def _call(self, method: str, url: str, *, repeatable: bool = True, **kw: Any) -> Any:
        """One request, with a timeout and retries (see dexraflow/http.py). The error message
        never holds the address: a path or a query can carry a record id or an email."""
        where, host = f"{method} {urlsplit(url).path}", urlsplit(url).netloc or "salesforce"
        try:
            r = http.send(lambda: self._s.request(method, url, timeout=self._timeout, **kw), repeatable=repeatable)
        except http.Unreachable as e:
            err = SalesforceError(f"Could not reach Salesforce at {host} ({e.reason})")
            err.code, err.ambiguous, err.detail = "DX501", e.ambiguous, where
            raise err from e
        if r.status_code >= 400:
            status = r.status_code
            try:
                body = r.json()
            except ValueError:
                body = None
            codes = error_codes(body)
            if status == 429 or "REQUEST_LIMIT_EXCEEDED" in codes:
                err = SalesforceError(f"Salesforce at {host} is limiting requests (the org's API limit may be used up)")
                err.code = "DX401"
            elif status >= 500:
                err = SalesforceError(f"Salesforce at {host} had a temporary failure (HTTP {status})")
                err.code, err.ambiguous = "DX501", not repeatable
            elif status == 401:
                err = SalesforceError("Salesforce rejected the access token (HTTP 401). Session tokens expire: get a new one.")
                err.code = "DX201"
            else:
                err = SalesforceError(f"Salesforce answered HTTP {status} to a {method} request"
                                      + (f" ({', '.join(codes)})" if codes else ""))
                err.code = "DX301" if status == 403 else "DX601"
            err.status, err.body, err.detail = status, body, where
            raise err
        try:
            return r.json() if r.text else {}
        except ValueError:
            return {}

    def _write(self, method: str, url: str, *, action: str, **kw: Any) -> Any:
        """THE write guard: every change to Salesforce goes through here. Do not bypass it."""
        if not self.account_id or self.account_id not in self._allowed:
            raise WriteRefused(f"write refused ({action}): org {self.account_id or '<unknown>'} is not in ALLOWED_WRITE_PORTALS")
        if self._token_org is None:
            rows = self._query("SELECT Id FROM Organization LIMIT 1")
            self._token_org = str(rows[0].get("Id") or "") if rows else ""
        if self._token_org[:15] != self.account_id[:15]:     # 15- and 18-character forms of one id
            raise WriteRefused(f"write refused ({action}): the token belongs to another org than {self.account_id}")
        try:
            return self._call(method, url, repeatable=method != "POST", **kw)   # a POST creates a record
        except SalesforceError as e:
            if e.status == 403 or "INSUFFICIENT_ACCESS_OR_READONLY" in error_codes(e.body):
                raise MissingScope(action, [p.format(obj=self._obj) for p in PERMISSIONS.get(action, [])]) from e
            raise

    def _query(self, soql: str) -> list[dict]:
        """Every page of a SOQL query: the first answer, then each nextRecordsUrl until done."""
        j = self._call("GET", f"{self._base}/query", params={"q": soql})
        out = list(j.get("records", []))
        while not j.get("done", True) and j.get("nextRecordsUrl"):
            j = self._call("GET", f"{self._instance}{j['nextRecordsUrl']}")
            out += j.get("records", [])
        return out

    # -- reads ------------------------------------------------------------------
    def owners(self) -> dict[str, str]:
        """The active users who can own records: {id: name}."""
        return {o.id: o.name for o in self.owner_list() if o.active}

    def owner_list(self) -> list:
        """Every standard user, active ones first; deactivated users are kept so old leads still show a name."""
        from ..owners import Owner
        rows = self._query("SELECT Id, Name, IsActive FROM User WHERE UserType = 'Standard' ORDER BY Name")
        owners = [Owner(str(r["Id"]), str(r.get("Name") or r["Id"]), bool(r.get("IsActive"))) for r in rows if r.get("Id")]
        return [o for o in owners if o.active] + [o for o in owners if not o.active]

    def _contact(self, r: dict) -> dict:
        owner = str(r.get("OwnerId") or "")
        return {"id": str(r.get("Id")), "email": (r.get("Email") or "").strip().lower(),
                "created_at": sf_ts(r.get("CreatedDate")),
                "owner_id": owner if owner and not owner.startswith(QUEUE_PREFIX) else None,
                # Salesforce keeps no owner-assigned time on the record itself (only in field
                # history, when it is switched on), so this is unknown.
                "owner_assigned_at": None,
                "first_name": (r.get("FirstName") or "").strip(), "last_name": (r.get("LastName") or "").strip()}

    def _select(self, where: str) -> list[dict]:
        fields = ", ".join(FIELDS[self._obj])
        return [self._contact(r) for r in self._query(f"SELECT {fields} FROM {self._obj} WHERE {where} ORDER BY CreatedDate ASC")]

    def contacts_created_between(self, since: datetime, until: datetime) -> list[dict]:
        return self._select(f"CreatedDate >= {soql_datetime(since)} AND CreatedDate <= {soql_datetime(until)}")

    def contact_by_email(self, email: str) -> dict | None:
        found = self._select(f"Email = {soql_string(email.strip())}")    # SOQL compares text without regard to case
        return found[0] if found else None

    def contact_by_id(self, contact_id: str) -> dict | None:
        try:
            r = self._call("GET", f"{self._base}/sobjects/{self._obj}/{checked_id(contact_id)}",
                           params={"fields": ",".join(FIELDS[self._obj])})
        except SalesforceError as e:
            if e.status == 404:
                return None
            raise
        return self._contact(r)

    def first_reply(self, contact_id: str, after: datetime) -> dict | None:
        """The first email or call a rep logged (a Task), or meeting (an Event), on the record
        after `after`. An open reminder task does not count: only Tasks whose subtype is Email
        or Call. When each was logged is its CreatedDate."""
        who, since = soql_string(checked_id(contact_id)), soql_datetime(after)
        subtypes = ", ".join(soql_string(s) for s in REPLY_SUBTYPES)
        best: dict | None = None
        tasks = self._query(f"SELECT Id, TaskSubtype, CreatedDate FROM Task WHERE WhoId = {who} "
                            f"AND TaskSubtype IN ({subtypes}) AND CreatedDate > {since} ORDER BY CreatedDate ASC LIMIT 1")
        events = self._query(f"SELECT Id, CreatedDate FROM Event WHERE WhoId = {who} "
                             f"AND CreatedDate > {since} ORDER BY CreatedDate ASC LIMIT 1")
        for kind, rows in (("task", tasks), ("meeting", events)):
            for r in rows:
                at = sf_ts(r.get("CreatedDate"))
                if at and at > after and (best is None or at < best["at"]):
                    best = {"at": at, "kind": (r.get("TaskSubtype") or "").lower() if kind == "task" else kind}
        return best

    def record_url(self, contact_id: str) -> str | None:
        host = urlsplit(self._instance).netloc.replace(".my.salesforce.com", ".lightning.force.com")
        return f"https://{host}/lightning/r/{self._obj}/{contact_id}/view"

    # -- writes: each one goes through self._write ---------------------------------
    def set_owner(self, contact_id: str, owner_id: str | None) -> None:
        if not owner_id:
            # Salesforce never leaves OwnerId empty. Putting a lead back in its queue is not
            # supported yet, so an undo of an owner change is done by hand in Salesforce.
            raise CRMError("Salesforce records always have an owner, so the owner cannot be cleared. "
                           "Reassign the record in Salesforce instead.")
        self._write("PATCH", f"{self._base}/sobjects/{self._obj}/{checked_id(contact_id)}", action="set_owner",
                    json={"OwnerId": checked_id(owner_id)})

    def create_contact(self, properties: dict[str, str]) -> dict:
        fields = {PROPERTY_FIELDS[k]: v for k, v in properties.items() if k in PROPERTY_FIELDS and v}
        if self._obj == "Contact":
            fields.pop("Company", None)            # a Contact has no Company field
            fields.pop("Website", None)
            fields.setdefault("LastName", NOT_PROVIDED)
        else:
            fields.setdefault("LastName", NOT_PROVIDED)
            fields.setdefault("Company", NOT_PROVIDED)
        j = self._write("POST", f"{self._base}/sobjects/{self._obj}", action="create_contact", json=fields)
        return {"id": str(j.get("id")), "email": (fields.get("Email") or "").strip().lower(),
                "created_at": datetime.now(timezone.utc), "owner_id": None, "owner_assigned_at": None,
                "first_name": fields.get("FirstName", ""), "last_name": "" if fields["LastName"] == NOT_PROVIDED else fields["LastName"]}

    def create_task(self, contact_id: str, owner_id: str | None, subject: str, body: str = "") -> str:
        task: dict[str, Any] = {"WhoId": checked_id(contact_id), "Subject": subject[:255], "Description": body,
                                "Status": "Not Started", "Priority": "High", "ActivityDate": date.today().isoformat()}
        if owner_id:
            task["OwnerId"] = checked_id(owner_id)
        j = self._write("POST", f"{self._base}/sobjects/Task", action="create_task", json=task)
        return str(j.get("id"))
