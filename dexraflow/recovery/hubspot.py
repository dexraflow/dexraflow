"""HubSpot as a recovery destination. All traffic goes through `HubSpotCRM`, so the write guard
(ALLOWED_WRITE_PORTALS, and the token's own account) also covers recovery.

Vendor documentation, checked 2026-12-25:
  https://developers.hubspot.com/docs/api-reference/crm-contacts-v3/guide
  https://developers.hubspot.com/docs/api-reference/search/guide
  https://developers.hubspot.com/docs/api-reference/crm-tasks-v3/guide
  https://developers.hubspot.com/docs/api-reference/crm-associations-v4/guide
  https://github.com/HubSpot/HubSpot-public-api-spec-collection   (propertiesWithHistory)

Scopes: crm.objects.contacts.read and crm.objects.owners.read to look; crm.objects.contacts.write
only for `apply`.
"""
from __future__ import annotations

import functools
import json
import os
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote

import requests

from ..crm.base import CRMError, MissingScope, WriteRefused
from ..crm.hubspot import API, TASK_TO_CONTACT, HubSpotCRM, HubSpotError, NotPrepared, scopes_from_error
from ..errors import mask
from ..util import utcnow
from .destinations import (AUTH, INVALID, NOT_FOUND, NOT_SENT, PERMISSION, RATE_LIMITED, REFUSED, UNAVAILABLE, Destination,
                           DestinationError, Match)
from .model import FieldState, Snapshot, Task, when

CONTACT = f"{API}/crm/v3/objects/contacts"
MAX_TASKS = 500
GONE = "HubSpot has no such contact. It was never saved, or it was deleted or merged"


def _documented(read):
    """An answer that is not in the documented shape is a failed read, never an empty one."""
    @functools.wraps(read)
    def wrapper(*args: Any, **kw: Any) -> Any:
        try:
            return read(*args, **kw)
        except (TypeError, ValueError, AttributeError, KeyError, IndexError) as e:
            raise DestinationError(INVALID, "HubSpot sent an answer in a shape that is not the documented one") from e
    return wrapper


def _translate(e: Exception, action: str) -> DestinationError:
    if isinstance(e, WriteRefused):
        return DestinationError(REFUSED, str(e), code="DX302")
    if isinstance(e, MissingScope):
        return DestinationError(PERMISSION, str(e), code="DX301")
    if isinstance(e, NotPrepared):
        return DestinationError(NOT_SENT, str(e), code=e.code)
    if isinstance(e, HubSpotError):
        if e.status == 403:
            return DestinationError(PERMISSION, f"the HubSpot token lacks {', '.join(scopes_from_error(e.body, action)) or 'a scope'}", code="DX301")
        kind = {401: AUTH, 404: NOT_FOUND, 429: RATE_LIMITED}.get(e.status or 0)
        kind = kind or (UNAVAILABLE if e.status is None or e.status >= 500 or e.status in (408, 423) else INVALID)
        said = e.body.get("message") if kind == INVALID and isinstance(e.body, dict) else None      # names the property and the rule it broke
        return DestinationError(kind, str(e), e.ambiguous or e.status == 408, e.code, e.wait,                # 408: it may have arrived
                                mask(str(said), emails=True)[:300] if said else "")
    return DestinationError(UNAVAILABLE, str(e))


class HubSpotDestination(Destination):
    name = "hubspot"

    def __init__(self, crm: HubSpotCRM, read_only: bool = True):
        self._crm, self.read_only, self.account_id = crm, read_only, crm.account_id

    @classmethod
    def from_env(cls, for_apply: bool = False) -> "HubSpotDestination":
        """Looking uses HUBSPOT_ACCESS_TOKEN and cannot write, whatever ALLOWED_WRITE_PORTALS says.
        `apply` uses HUBSPOT_WRITE_TOKEN when it is set, so the everyday token can be read-only."""
        crm = HubSpotCRM.from_env()
        if not for_apply:
            crm._allowed = set()
            return cls(crm, read_only=True)
        token = os.environ.get("HUBSPOT_WRITE_TOKEN", "").strip()
        return cls(HubSpotCRM(token, crm.account_id) if token else crm, read_only=False)

    def questions(self, key: str, value: str, tasks: bool, owners: bool) -> list[Callable[[], object]]:
        cid = value.strip()
        if key != "hubspot_contact_id" or not cid.isdigit():         # what else to ask depends on which contact is found
            return []
        return [lambda: self.find(key, value), *([lambda: self.tasks(cid)] if tasks else []), *([self.active_owners] if owners else [])]

    def _get(self, action: str, method: str, url: str, **kw: Any) -> dict:
        """A read. Never for a write: within one look it is sent once."""
        ask = lambda: self._ask(action, method, url, **kw)       # noqa: E731
        return ask() if action == "read_account" else self._once(f"{method} {url} {json.dumps(kw, sort_keys=True)}", ask)

    def _ask(self, action: str, method: str, url: str, **kw: Any) -> dict:
        try:
            answer = self._crm._call(method, url, **kw)
        except CRMError as e:
            raise _translate(e, action) from e
        except requests.RequestException as e:          # the answer broke off half-way
            raise DestinationError(UNAVAILABLE, "HubSpot's answer did not arrive whole", code="DX501") from e
        if not isinstance(answer, dict) or not answer:
            raise DestinationError(INVALID, "HubSpot sent an answer that is not the documented JSON")
        return answer

    def check_account(self) -> None:
        portal = str(self._get("read_account", "GET", f"{API}/account-info/v3/details").get("portalId") or "")
        if portal != self.account_id:
            raise DestinationError(REFUSED, f"the HubSpot token belongs to another account than {self.account_id}", code="DX202")

    # -- reads ------------------------------------------------------------------
    @_documented
    def find(self, key: str, value: str, prop: str = "") -> Match:
        value = value.strip()
        if key == "hubspot_contact_id":
            if not value.isdigit():
                return Match("unknown", why="the contact id in the execution is not a HubSpot record id")
            if self.look and self.look.fields:              # the read that follows asks for the same contact. It answers this too
                row = self._found(value, self.look.fields)
                if row is None:
                    return Match("none", why=GONE)
                if str(row.get("id") or "") == value:
                    return Match("one", value)
            return self._by_address(value, {"properties": "email"}, value, None)
        if key == "email":
            if "@" not in value:
                return Match("unknown", why="the email in the execution is not an email address")
            return self._by_address(quote(value, safe="@"), {"properties": "email", "idProperty": "email"}, None, value.lower())
        body = {"filterGroups": [{"filters": [{"propertyName": prop, "operator": "EQ", "value": value}]}], "properties": [prop], "limit": 2}
        found = self._get("read_contact", "POST", f"{CONTACT}/search", json=body)
        rows = found.get("results")
        if not isinstance(rows, list):
            raise DestinationError(INVALID, "HubSpot sent a search answer without its results")
        if len(rows) > 1 or (found.get("total") or 0) > 1:
            return Match("many", why=f"more than one contact has this {prop}")
        if not rows:
            return Match("unknown", why="HubSpot's search found no contact. New records take a while to appear there, so this proves nothing")
        # Search can lag behind. Only the record itself says whether it still has this value.
        cid = str(rows[0].get("id") or "")
        row = self._get("read_contact", "GET", f"{CONTACT}/{cid}", params={"properties": prop}) if cid.isdigit() else {}
        if str(row.get("id")) != cid or str((row.get("properties") or {}).get(prop) or "").strip().casefold() != value.casefold():
            return Match("unknown", why=f"HubSpot's search named a contact that no longer has this {prop}")
        return Match("one", cid)

    def _by_address(self, at: str, params: dict, want_id: str | None, want_email: str | None) -> Match:
        try:
            row = self._get("read_contact", "GET", f"{CONTACT}/{at}", params=params)
        except DestinationError as e:
            if e.kind == NOT_FOUND:
                return Match("none", why=GONE)
            raise
        got, email = str(row.get("id") or ""), str((row.get("properties") or {}).get("email") or "").lower()
        if (want_id and got != want_id) or (want_email and email != want_email):
            return Match("many", why="HubSpot answered with a different record, so the contact was probably merged")
        return Match("one", got) if got else Match("unknown", why="HubSpot sent a contact without an id")

    def _found(self, object_id: str, fields: list[str]) -> dict | None:
        names = ",".join(dict.fromkeys(fields))
        try:
            return self._get("read_contact", "GET", f"{CONTACT}/{object_id}", params={"properties": names, "propertiesWithHistory": names})
        except DestinationError as e:
            if e.kind == NOT_FOUND:
                return None
            raise

    @_documented
    def read(self, object_id: str, fields: list[str]) -> Snapshot | None:
        row = self._found(object_id, fields)
        if row is None:
            return None
        values, history = row.get("properties"), row.get("propertiesWithHistory")
        if str(row.get("id")) != str(object_id) or not isinstance(values, dict):
            raise DestinationError(INVALID, "HubSpot answered with a different or incomplete record")
        out = {}
        for name in dict.fromkeys(fields):
            entries = history.get(name) if isinstance(history, dict) else None
            known = isinstance(entries, list) or (isinstance(history, dict) and values.get(name) in (None, ""))
            rows = [(when(h.get("timestamp")), h) for h in entries or []]
            if any(t is None for t, _ in rows):
                known = False
            newest = max((r for r in rows if r[0]), key=lambda r: r[0], default=None)
            if newest and (newest[1].get("value") or "") != (values.get(name) or ""):
                known = False                      # the two answers disagree: something is being written right now
            if not newest and values.get(name) not in (None, ""):
                known = False
            out[name] = FieldState(name in values, values.get(name), newest[0] if newest else None,
                                   str(newest[1].get("sourceType") or "") if newest else "", known)
        return Snapshot(str(object_id), out, utcnow())

    @_documented
    def tasks(self, object_id: str) -> list[Task]:
        ids: list[str] = []
        after, seen = None, set()
        while True:
            params: dict[str, Any] = {"limit": 100}
            if after:
                params["after"] = after
            j = self._get("read_tasks", "GET", f"{API}/crm/v4/objects/contacts/{object_id}/associations/tasks", params=params)
            if not isinstance(j.get("results"), list) or any(not isinstance(r, dict) or not r.get("toObjectId") for r in j["results"]):
                raise DestinationError(INVALID, "HubSpot sent a list of tasks that cannot be read")
            ids += [str(r["toObjectId"]) for r in j["results"]]
            after = ((j.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                break
            if after in seen or len(seen) >= MAX_TASKS:
                raise DestinationError(INVALID, "HubSpot repeated a page of the task list, or never ended it")
            seen.add(after)
            if len(ids) >= MAX_TASKS:
                raise DestinationError(UNAVAILABLE, f"the contact has more than {MAX_TASKS} tasks, so they were not all read")
        ids, out = list(dict.fromkeys(ids)), []
        for i in range(0, len(ids), 100):
            body = {"inputs": [{"id": x} for x in ids[i:i + 100]], "properties": ["hs_task_subject", "hs_task_body", "hs_createdate", "hs_task_status", "hubspot_owner_id"]}
            for o in self._get("read_tasks", "POST", f"{API}/crm/v3/objects/tasks/batch/read", json=body).get("results") or []:
                p = o.get("properties")
                if not isinstance(p, dict) or "hs_task_subject" not in p or "hs_task_body" not in p:
                    raise DestinationError(INVALID, "HubSpot sent a task without its subject or note")
                out.append(Task(str(o.get("id")), p.get("hs_task_subject") or "", p.get("hs_task_body") or "",
                                when(p.get("hs_createdate") or o.get("createdAt")), p.get("hs_task_status") or "",
                                str(p["hubspot_owner_id"] or "") if "hubspot_owner_id" in p else None))
        if {t.id for t in out} != set(ids):
            raise DestinationError(UNAVAILABLE, "HubSpot returned only some of the contact's tasks")
        return out

    @_documented
    def active_owners(self) -> set[str]:
        return set(self._once("owners", self._owners))

    def _owners(self) -> set[str]:
        try:
            return set(self._crm.owners())
        except CRMError as e:
            raise _translate(e, "read_owners") from e
        except requests.RequestException as e:
            raise DestinationError(UNAVAILABLE, "HubSpot's answer did not arrive whole", code="DX501") from e

    # -- writes -----------------------------------------------------------------
    def check_writable(self, action: str) -> None:
        self._no_reader(action)
        self._ask_whose(action, functools.partial(self._crm._check_write, action))

    def prepare(self) -> bool:
        return not self.read_only and bool(self._ask_whose("prepare", self._crm.prepare))

    def _no_reader(self, action: str) -> None:
        if self.read_only:
            raise DestinationError(REFUSED, f"write refused ({action}): this command only reads", code="DX302")

    @staticmethod
    def _ask_whose(action: str, ask: Callable[[], Any]) -> Any:
        try:
            return ask()
        except CRMError as e:
            raise _translate(e, action) from e
        except (requests.RequestException, AttributeError, TypeError, ValueError) as e:       # nothing was sent yet
            raise DestinationError(UNAVAILABLE, "HubSpot could not confirm which account the key belongs to", code="DX501") from e

    def _write(self, action: str, method: str, url: str, body: dict) -> dict:
        self._no_reader(action)
        try:                                            # the guard is in it, and asks nobody: the look right before this must not grow old
            answer = self._crm.write(method, url, action=action, once=True, json=body)
        except CRMError as e:
            raise _translate(e, action) from e
        except requests.RequestException as e:          # sent, and the answer broke off
            raise DestinationError(UNAVAILABLE, "HubSpot's answer did not arrive whole", True, "DX501") from e
        return answer if isinstance(answer, dict) else {}

    def set_fields(self, object_id: str, values: dict[str, str]) -> None:
        action = "assign_contact_owner" if set(values) == {"hubspot_owner_id"} else "update_contact_properties"
        self._write(action, "PATCH", f"{CONTACT}/{object_id}", {"properties": dict(values)})

    def create_task(self, object_id: str, owner_id: str | None, subject: str, body: str, due: datetime | None = None) -> str:
        props = {"hs_task_subject": subject, "hs_task_body": body, "hs_task_status": "NOT_STARTED", "hs_task_type": "TODO",
                 "hs_timestamp": (due or datetime.now(timezone.utc)).isoformat()}         # when it is due
        if owner_id:
            props["hubspot_owner_id"] = owner_id
        made = self._write("create_follow_up_task", "POST", f"{API}/crm/v3/objects/tasks", {"properties": props, "associations": [
            {"to": {"id": object_id}, "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": TASK_TO_CONTACT}]}]})
        return str(made.get("id") or "")
