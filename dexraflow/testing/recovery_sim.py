"""Simulated n8n, HubSpot, lemlist and Slack servers for the recovery demo, tests and benchmark.

They stand in for the network session of the real adapters, so the code that talks to n8n and
HubSpot, lemlist and Slack is what runs. They answer in the documented shapes and hold made-up records only.
Faults are injected per request: refuse it, lose the answer before or after the write took
effect, or stop the process right after it.
"""
from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

import requests

from .fake_http import FakeResponse

BEFORE, AFTER, CRASH = "lost before", "lost after", "crash after"


class Crash(BaseException):
    """The process stops here. Not an Exception, so nothing in the code under test catches it."""


@dataclass
class Fault:
    method: str
    path: str                       # a piece of the address
    kind: str | int | dict          # BEFORE, AFTER, CRASH, an HTTP status, or the JSON of an answer with HTTP 200
    times: int = 1
    headers: dict = field(default_factory=dict)
    then: Callable[[], None] | None = None      # something else that happens at that moment
    late: bool = False              # with a JSON answer: only after the request took effect


class _Server:
    def __init__(self, clock: Callable[[], datetime]):
        self.clock, self.faults, self.calls, self.headers = clock, [], [], {}

    def request(self, method: str, url: str, **kw: Any) -> FakeResponse:
        path = unquote(urlsplit(url).path)
        self.calls.append((method, path))
        fault = next((f for f in self.faults if f.times and f.method == method and f.path in path), None)
        if fault:
            fault.times -= 1
            if fault.kind == BEFORE:
                raise requests.ReadTimeout("simulated: no answer")
            if isinstance(fault.kind, int):
                if fault.then:
                    fault.then()
                return FakeResponse(fault.kind, {"status": "error", "message": f"simulated {fault.kind}"}, fault.headers)
            if isinstance(fault.kind, (dict, list)) and not fault.late:
                return FakeResponse(200, fault.kind)
        answer = self.answer(method, path, kw)
        if fault:
            if fault.then:
                fault.then()
            if fault.kind == AFTER:
                raise requests.ReadTimeout("simulated: the answer was lost")
            if fault.kind == CRASH:
                raise Crash()
            if isinstance(fault.kind, (dict, list)):
                return FakeResponse(200, fault.kind)
        return answer

    def answer(self, method: str, path: str, kw: dict) -> FakeResponse:
        raise NotImplementedError


class SimHubSpot(_Server):
    """Contacts with property history, tasks, owners. `portal` is the made-up account."""

    def __init__(self, clock: Callable[[], datetime], portal: str = "4242", owners: tuple[str, ...] = ("101", "102")):
        super().__init__(clock)
        self.portal, self.owner_ids = portal, owners
        self.defined = {"email", "firstname", "lead_score", "qualification_status", "hubspot_owner_id", "external_lead_id", "lifecyclestage", "hs_email_optout"}
        self.contacts: dict[str, dict[str, list[dict]]] = {}
        self.tasks: dict[str, dict] = {}
        self.search_sees: Callable[[str], bool] = lambda cid: True
        self._ids = itertools.count(9001)

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p in self.calls if m in ("PATCH", "DELETE", "PUT") or (m == "POST" and p.endswith(("/tasks", "/contacts")))]

    def add_contact(self, cid: str, at: datetime | None = None, **values: str) -> str:
        self.contacts[cid] = {}
        for k, v in values.items():
            self.change(cid, k, v, "INTEGRATION", at)
        return cid

    def change(self, cid: str, name: str, value: str, by: str = "CRM_UI", at: datetime | None = None) -> None:
        self.contacts[cid].setdefault(name, []).append({"value": str(value), "timestamp": (at or self.clock()).isoformat(), "sourceType": by})

    def value(self, cid: str, name: str) -> str | None:
        rows = self.contacts[cid].get(name)
        return (rows[-1]["value"] or None) if rows else None

    def add_task(self, cid: str, subject: str, body: str = "", at: datetime | None = None, owner: str | None = "101") -> str:
        """A task that n8n or a person made. `owner` None: nobody's, as n8n's HubSpot node makes it when the id is text."""
        tid = str(next(self._ids))
        self.tasks[tid] = {"contact": cid, "properties": {"hs_task_subject": subject, "hs_task_body": body, "hs_task_status": "NOT_STARTED", "hubspot_owner_id": owner,
                                                          "hs_createdate": (at or self.clock()).isoformat()}}
        return tid

    def _row(self, cid: str, wanted: str, history: str = "") -> dict:
        names = [n for n in wanted.split(",") if n in self.defined]
        out: dict[str, Any] = {"id": cid, "properties": {n: self.value(cid, n) for n in names}}
        if history:
            out["propertiesWithHistory"] = {n: list(reversed(self.contacts[cid].get(n, []))) for n in history.split(",") if n in self.defined}
        return out

    def answer(self, method: str, path: str, kw: dict) -> FakeResponse:
        params, body = kw.get("params") or {}, kw.get("json") or {}
        if path == "/account-info/v3/details":
            return FakeResponse(200, {"portalId": int(self.portal)})
        if path == "/crm/v3/owners":
            rows = self.owner_ids if params.get("archived") != "true" else ()
            return FakeResponse(200, {"results": [{"id": o, "firstName": "Owner", "lastName": o} for o in rows]})
        if path == "/crm/v3/objects/contacts/search":
            f = body["filterGroups"][0]["filters"][0]
            hits = [c for c in self.contacts if self.value(c, f["propertyName"]) == f["value"] and self.search_sees(c)]
            return FakeResponse(200, {"total": len(hits), "results": [self._row(c, f["propertyName"]) for c in hits[:body["limit"]]]})
        if path == "/crm/v3/objects/tasks/batch/read":
            return FakeResponse(200, {"results": [{"id": i["id"], "properties": self.tasks[i["id"]]["properties"]} for i in body["inputs"] if i["id"] in self.tasks]})
        if path == "/crm/v3/objects/tasks" and method == "POST":
            tid = self.add_task(str(body["associations"][0]["to"]["id"]), body["properties"]["hs_task_subject"], body["properties"].get("hs_task_body", ""), owner=None)
            self.tasks[tid]["properties"].update({k: v for k, v in body["properties"].items() if k in ("hubspot_owner_id", "hs_timestamp")})
            return FakeResponse(201, {"id": tid, "properties": self.tasks[tid]["properties"]})
        m = re.fullmatch(r"/crm/v4/objects/contacts/(\d+)/associations/tasks", path)
        if m:
            return FakeResponse(200, {"results": [{"toObjectId": int(t)} for t, row in self.tasks.items() if row["contact"] == m[1]]})
        m = re.fullmatch(r"/crm/v3/objects/contacts/([^/]+)", path)
        if m:
            cid = next((c for c in self.contacts if self.value(c, "email") == m[1]), None) if params.get("idProperty") == "email" else m[1]
            if cid not in self.contacts:
                return FakeResponse(404, {"message": "resource not found"})
            if method == "PATCH":
                unknown = [k for k in body["properties"] if k not in self.defined]
                if unknown:
                    return FakeResponse(400, {"message": f"Property \"{unknown[0]}\" does not exist"})
                for k, v in body["properties"].items():
                    self.change(cid, k, v, "INTEGRATION")
                return FakeResponse(200, self._row(cid, ",".join(body["properties"])))
            return FakeResponse(200, self._row(cid, params.get("properties", ""), params.get("propertiesWithHistory", "")))
        return FakeResponse(404, {"message": f"the simulation has no {method} {path}"})


class SimSlack(_Server):
    """One workspace with private channels, as Slack's documentation describes it: HTTP 200 also for a
    refusal, metadata only when asked for, and addresses in a text turned into links."""

    def __init__(self, clock: Callable[[], datetime], team: str = "T0SIMULATED", channels: tuple[str, ...] = ("C0123456789",)):
        super().__init__(clock)
        self.team, self.channels, self.page = team, {c: [] for c in channels}, 1000
        self.shows: Callable[[dict], bool] = lambda m: True
        self._ids = itertools.count(1)

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p in self.calls if p.endswith("chat.postMessage")]

    def add(self, channel: str, text: str, at: datetime | None = None, **more: Any) -> dict:
        text = re.sub(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", lambda m: f"<mailto:{m[0]}|{m[0]}>", text)
        text = re.sub(r"(?<![<|])https?://[^\s<>|&]+", lambda m: f"<{m[0]}>", text)
        m = {"type": "message", "ts": f"{int((at or self.clock()).timestamp())}.{next(self._ids):06d}", "text": text, "bot_id": "B0SIMULATED", **more}
        self.channels[channel].append(m)
        return m

    def answer(self, method: str, path: str, kw: dict) -> FakeResponse:
        no = lambda why: FakeResponse(200, {"ok": False, "error": why})      # noqa: E731
        params, body = kw.get("params") or {}, kw.get("json") or {}
        if not str((kw.get("headers") or {}).get("Authorization")).startswith("Bearer xoxb-"):
            return no("invalid_auth")
        if path == "/api/auth.test":
            return FakeResponse(200, {"ok": True, "team_id": self.team, "user_id": "U0SIMULATED", "bot_id": "B0SIMULATED"}, {"x-oauth-scopes": "chat:write,groups:history"})
        channel = str(params.get("channel") or body.get("channel"))
        if channel not in self.channels:
            return no("channel_not_found")
        if path == "/api/conversations.history":
            rows = [m for m in reversed(self.channels[channel]) if float(m["ts"]) > float(params.get("oldest") or 0) and self.shows(m)]
            at, n = int(params.get("cursor") or 0), min(int(params.get("limit") or 100), self.page)
            shown = [m if params.get("include_all_metadata") == "true" else {k: v for k, v in m.items() if k != "metadata"} for m in rows[at:at + n]]
            more = at + n < len(rows)
            return FakeResponse(200, {"ok": True, "messages": shown, "has_more": more, "response_metadata": {"next_cursor": str(at + n) if more else ""}})
        if path == "/api/chat.postMessage" and method == "POST":
            if not body.get("text"):
                return no("no_text")
            if body.get("thread_ts"):           # a reply is not in the channel's own list, but its parent counts it
                parent = next(m for m in self.channels[channel] if m["ts"] == body["thread_ts"])
                parent.update(thread_ts=parent["ts"], reply_count=parent.get("reply_count", 0) + 1)
                return FakeResponse(200, {"ok": True, "channel": channel, "ts": f"{int(self.clock().timestamp())}.{next(self._ids):06d}"})
            m = self.add(channel, body["text"], **({"metadata": body["metadata"]} if body.get("metadata") else {}))
            return FakeResponse(200, {"ok": True, "channel": channel, "ts": m["ts"], "message": m})
        if path == "/api/chat.delete" and method == "POST":
            m = next((m for m in self.channels[channel] if m["ts"] == body.get("ts")), None)
            if m is None:
                return no("message_not_found")
            self.channels[channel].remove(m)
            if m.get("reply_count"):
                self.channels[channel].append({"type": "message", "subtype": "tombstone", "text": "This message was deleted.", "hidden": True,
                                               **{k: m[k] for k in ("ts", "thread_ts", "reply_count")}})
            return FakeResponse(200, {"ok": True, "channel": channel, "ts": m["ts"]})
        return no("unknown_method")


class SimLemlist(_Server):
    """One team with campaigns, as lemlist's documentation describes it: errors are plain text, a lead is
    refused with 409 where it is already, and a contact stays when its lead is removed."""

    def __init__(self, clock: Callable[[], datetime], team: str = "tea_simulated", campaigns: tuple[str, ...] = ("cam_A1B2C3D4E5F6G7H8I",)):
        super().__init__(clock)
        self.team = team
        self.campaigns = {c: {"_id": c, "name": "New leads", "status": "running"} for c in campaigns}
        self.launches: dict[str, bool | None] = dict.fromkeys(campaigns, False)       # None: the plan does not have the settings page
        self.leads: list[dict] = []
        self.contacts: dict[str, dict] = {}
        self.unsubscribed: set[str] = set()                 # addresses and domains
        self.ignores_capitals = False                       # a real one did on 2026-12-30, but its documentation does not promise it
        self.shows: Callable[[dict], bool] = lambda lead: True
        self._ids = itertools.count(1)

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p in self.calls if m != "GET"]

    def add(self, campaign: str, email: str, **variables: str) -> dict:
        contact = self.contacts.setdefault(email, {"_id": f"ctc_{next(self._ids)}", "email": email, "unsubscribed": False, "fields": {}})
        contact["fields"] = {**variables, **contact["fields"]}
        lead = {"_id": f"lea_{next(self._ids)}", "contactId": contact["_id"], "createdAt": self.clock().isoformat(), "state": "scanned", "status": "review",
                "campaign": campaign, "variables": {**variables, **contact["fields"], "email": email}}         # it takes what the contact kept
        self.leads.append(lead)
        return lead

    def _same(self, a: str, b: str) -> bool:
        return a.lower() == b.lower() if self.ignores_capitals else a == b

    def remove(self, email: str) -> None:
        self.leads = [x for x in self.leads if x["variables"]["email"] != email]

    def answer(self, method: str, path: str, kw: dict) -> FakeResponse:
        params, body = kw.get("params") or {}, kw.get("json") or {}
        login, key = kw.get("auth") or ("", "")
        if login or not key:
            return FakeResponse(401, text="The authentication you supplied is incorrect")
        path = path.removeprefix("/api")
        if path == "/team":
            return FakeResponse(200, {"_id": self.team, "name": "Simulated", "hooks": [{"targetUrl": "https://hooks.example.com/secret"}]})
        m = re.fullmatch(r"/leads/(.+)", path)
        if m and params.get("version") == "v2":
            rows = [{**x, "campaign": {"id": x["campaign"], **{k: self.campaigns[x["campaign"]][k] for k in ("name", "status")}}}
                    for x in self.leads if self._same(x["variables"]["email"], m[1]) and self.shows(x)]
            return FakeResponse(200, rows) if rows else FakeResponse(404, text="Lead not found")
        if path == "/contacts" and params.get("idsOrEmails"):
            c = next((c for e, c in self.contacts.items() if self._same(e, params["idsOrEmails"])), None)
            if c and self.ignores_capitals:                 # and it answers in small letters
                c = {**c, "email": c["email"].lower()}
            return FakeResponse(200, [{**c, "campaigns": [{"campaignId": x["campaign"], "leadId": x["_id"]} for x in self.leads if x["contactId"] == c["_id"]]}]) if c else \
                FakeResponse(404, {"error": "Contact not found"})
        if path.startswith("/contacts/"):                   # it does not decode the address, so an encoded @ is no address
            return FakeResponse(400, {"error": "Match error: Failed Match.Where validation in field [0]"})
        m = re.fullmatch(r"/v2/unsubscribes/variables/(.+)", path)
        if m:
            return FakeResponse(200, {"value": m[1], "source": "user"}) if m[1] in self.unsubscribed else FakeResponse(404, text="Variable not found")
        m = re.fullmatch(r"/campaigns/([^/]+)(/settings|/leads/)?", path)
        if m and m[1] not in self.campaigns:
            return FakeResponse(404, text="Campaign not found")
        if m and not m[2]:
            return FakeResponse(200, self.campaigns[m[1]])
        if m and m[2] == "/settings":
            on = self.launches[m[1]]
            return FakeResponse(402, text="This needs another plan") if on is None else FakeResponse(200, {"automation": {"autoReview": on, "autoReviewConditions": []}})
        if m and method == "POST":
            email = str(body.get("email"))
            there = [x["campaign"] for x in self.leads if x["variables"]["email"] == email]
            if m[1] in there:
                return FakeResponse(409, text="Lead already in the campaign")
            if there and params.get("deduplicate") == "true":
                return FakeResponse(409, text="Lead already in other campaign")
            lead = self.add(m[1], email, **{k: v for k, v in body.items() if k != "email"})
            return FakeResponse(200, {"_id": lead["_id"], "campaignId": m[1], "campaignName": self.campaigns[m[1]]["name"], "email": email, "isPaused": False, "contactId": lead["contactId"]})
        return FakeResponse(405, text="Method not allowed")


class SimN8n(_Server):
    """Stored executions, served as n8n's public API does."""

    def __init__(self, clock: Callable[[], datetime]):
        super().__init__(clock)
        self.executions: dict[str, dict] = {}

    def add(self, eid: str, workflow: str, nodes: list[str], runs: dict[str, Any], status: str = "error", started: datetime | None = None, **more: Any) -> dict:
        """`runs`: node -> its output (a dict, or a list of dicts for several items), or an Exception-like {"!error": {...}}."""
        at = started or self.clock()
        data = {}
        for i, (name, out) in enumerate(runs.items()):
            run: dict[str, Any] = {"startTime": int((at + timedelta(seconds=i)).timestamp() * 1000), "executionTime": 400, "executionIndex": i,
                                   "source": [], "executionStatus": "success"}
            if isinstance(out, dict) and "!error" in out:
                run.update(executionStatus="error", error=out["!error"])
            else:
                run["data"] = {"main": [[{"json": x} for x in (out if isinstance(out, list) else [out])]]}
            data[name] = [run]
        self.executions[eid] = {
            "id": eid, "workflowId": workflow, "status": status, "finished": status == "success", "mode": "webhook", "retryOf": None, "retrySuccessId": None,
            "startedAt": at.isoformat(), "stoppedAt": (at + timedelta(seconds=len(runs))).isoformat(), "workflowVersionId": "v1",
            "workflowData": {"id": workflow, "name": "Lead qualification", "nodes": [{"name": n, "type": "n8n-nodes-base.httpRequest", "parameters": {"method": "POST"}} for n in nodes],
                             "connections": {a: {"main": [[{"node": b, "type": "main", "index": 0}]]} for a, b in zip(nodes, nodes[1:])}},
            "data": {"resultData": {"runData": data, "lastNodeExecuted": list(runs)[-1] if runs else None}}, **more}
        return self.executions[eid]

    def answer(self, method: str, path: str, kw: dict) -> FakeResponse:
        params = kw.get("params") or {}
        detail = params.get("includeData") == "true"
        strip = lambda e: e if detail else {k: v for k, v in e.items() if k not in ("data", "workflowData")}      # noqa: E731
        m = re.fullmatch(r"/api/v1/executions/(\d+)", path)
        if m:
            e = self.executions.get(m[1])
            return FakeResponse(200, strip(e)) if e else FakeResponse(404, {"message": "Not Found"})
        if path == "/api/v1/executions":
            # Seen on a real n8n 2.50.21: running executions are left out unless their status is asked for,
            # and one that is still queued has no start time, so `startedAfter` drops it.
            want, after = params.get("status"), params.get("startedAfter")
            since = datetime.fromisoformat(after.replace("Z", "+00:00")) if after else None
            rows = [e for e in self.executions.values() if params.get("workflowId") in (None, e["workflowId"]) and (e["status"] == want if want else e["status"] != "running")
                    and (since is None or (e["startedAt"] and datetime.fromisoformat(e["startedAt"]) > since))]
            rows.sort(key=lambda e: e["startedAt"] or "", reverse=True)
            at, n = int(params.get("cursor") or 0), int(params["limit"])
            return FakeResponse(200, {"data": [strip(e) for e in rows[at:at + n]], "nextCursor": str(at + n) if at + n < len(rows) else None})
        return FakeResponse(404, {"message": "Not Found"})
