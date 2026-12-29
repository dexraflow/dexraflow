"""Evidence from n8n's public API. Reads only: there is no code here that can change n8n.

Vendor documentation, checked 2026-12-25:
  https://docs.n8n.io/api/authentication/         header X-N8N-API-KEY, scopes
  https://docs.n8n.io/api/pagination/             limit (at most 250) and nextCursor
  https://docs.n8n.io/hosting/scaling/execution-data/   what is saved, and pruning
  https://github.com/n8n-io/n8n/tree/master/packages/cli/src/public-api/v1/handlers/executions/spec/paths

Seen on a real n8n 2.50.21 on 2026-12-29 (docs/recovery/validation.md), and handled here:
  - the list leaves out executions that are running or queued, unless their status is asked for
  - after a crash without saved progress, every output is a placeholder (isArtificialRecoveredEventItem)
  - after a crash, the start of the interrupted node is in seconds, all others are in milliseconds

Scopes: execution:read, execution:list. Environment: N8N_API_URL (ends in /api/v1), N8N_API_KEY.
Redacted data is never asked to be revealed, and no payload is ever stored.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

import requests

from .. import http
from ..errors import DexraflowError, mask
from .model import FAILED, REPORTED_SUCCESS, UNKNOWN, Execution, Step, StepError, digest, when
from .sources import EvidenceSource, EvidenceUnavailable, Listing

PAGE = 100              # n8n allows up to 250
DETAIL_PAGE = 20        # with payloads, a page can be large
ERROR_CHARS = 300
STATUSES = ("canceled", "crashed", "error", "new", "running", "success", "unknown", "waiting")
_STATUS_IN_TEXT = re.compile(r"\b(?:status code|HTTP|code)\s*:?\s*([45]\d\d)\b", re.I)
# Nodes that may stop on purpose: what comes after them is not known to have been wanted.
_BRANCHES = ("if", "switch", "filter", "splitInBatches", "compareDatasets", "removeDuplicates", "limit", "itemLists", "stopAndError",
             "textClassifier", "sentimentAnalysis")
# Nodes that hand on one item for each they get, so what comes after them was wanted. Every other
# node may hand on nothing: a Code node, a search, a community node.
_PASS_ON = ("set", "httpRequest", "noOp", "wait", "dateTime", "crypto", "hubspot", "salesforce", "pipedrive", "zohoCrm", "slack", "gmail",
            "emailSend", "microsoftOutlook", "microsoftTeams", "telegram", "discord", "twilio", "respondToWebhook")
_READS = re.compile(r"^(get|search|find|list|lookup|download)", re.I)
# Nodes that can do several things before they fail.
_OPAQUE = ("executeWorkflow", "code", "function", "functionItem", "executeCommand", "ssh")
_PLACEHOLDER = "isArtificialRecoveredEventItem"
_SECONDS = 100_000_000_000      # below this a number is seconds: as milliseconds it would be before 1974
_UNFINISHED = ("running", "new")
MAX_PAGES = 1000
_CODES = ("ECONNABORTED", "ETIMEDOUT", "ESOCKETTIMEDOUT", "ECONNRESET", "ECONNREFUSED", "ENOTFOUND", "EAI_AGAIN", "EPIPE", "EHOSTUNREACH")


def _error(raw: Any) -> StepError:
    """An n8n error, cut down to what classification needs. Its text is data from outside."""
    if isinstance(raw, str):
        raw = {"message": raw}
    if not isinstance(raw, dict):
        return StepError("the step failed without a readable error")
    cause = raw.get("cause") if isinstance(raw.get("cause"), dict) else {}
    text = " ".join(str(x) for x in (raw.get("message"), raw.get("description")) if x)
    # The HTTP Request node, set to continue on fail, puts the status next to the message.
    plain = next((str(x) for x in (raw.get("status"), raw.get("statusCode")) if re.fullmatch(r"[45]\d\d", str(x))), None)
    status = raw.get("httpCode") or plain or cause.get("status") or cause.get("statusCode")
    code = str(raw.get("code") or cause.get("code") or "")
    if not str(status or "").isdigit():
        if code.isdigit():
            status = code
        else:
            found = _STATUS_IN_TEXT.search(text)
            status = found.group(1) if found else (raw["httpCode"] if str(raw.get("httpCode")).isdigit() else None)
    if not code or code.isdigit():
        code = next((c for c in _CODES if c in text or c == str(raw.get("httpCode"))), "")
    return StepError(mask(text, emails=True, paths=True).replace("\n", " ")[:ERROR_CHARS] or str(raw.get("type") or "error"),
                     int(status) if status else None, code)


def _items(run: dict) -> list[dict]:
    """Every output item of one run, on every output (a node can send failures to its own output)."""
    out = []
    data = run.get("data")
    for branch in ((data.get("main") or []) if isinstance(data, dict) else []):
        out += [i["json"] if isinstance(i, dict) and isinstance(i.get("json"), dict) else {} for i in branch or []]
    return out


def _when(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < _SECONDS:
        value = value * 1000
    return when(value)


def _kind(node: dict) -> str:
    return str(node.get("type", "")).split(".")[-1]


def _passes_on(node: dict) -> bool:
    """Does this node always hand on an item, so that what follows it was meant to run?"""
    if node.get("alwaysOutputData"):
        return True
    params = node.get("parameters") if isinstance(node.get("parameters"), dict) else {}
    kind = _kind(node)
    if kind not in _PASS_ON or _READS.match(str(params.get("operation") or "")):
        return False
    return kind != "httpRequest" or str(params.get("method") or params.get("requestMethod") or "GET").upper() != "GET"


def _handed(runs: dict, run: dict) -> int | None:
    """How many items a run was given: what the runs it names as its source put out. None when n8n does not say."""
    total = None
    for s in run.get("source") or []:
        if not isinstance(s, dict) or not s.get("previousNode"):
            continue
        try:
            branch = runs[s["previousNode"]][int(s.get("previousNodeRun") or 0)]["data"]["main"][int(s.get("previousNodeOutput") or 0)]
        except (KeyError, IndexError, TypeError, ValueError):
            return None
        total = max(total or 0, len(branch or []))
    return total


def _links(workflow: dict) -> dict[str, set[str]]:
    links = workflow.get("connections")
    return {str(a): {str(x["node"]) for out in ((c or {}).get("main") or []) for x in out or []}
            for a, c in links.items()} if isinstance(links, dict) else {}


def _loops(links: dict[str, set[str]]) -> set[str]:
    """The nodes that lead back to themselves."""
    def reach(start: str) -> set[str]:
        seen, queue = set(), list(links.get(start, ()))
        while queue:
            n = queue.pop()
            if n not in seen:
                seen.add(n)
                queue += links.get(n, ())
        return seen
    return {n for n in links if n in reach(n)}


def _several(workflow: dict, runs: dict, due: set[str]) -> set[str]:
    """The steps that work on more than one record. One that failed has no output to count, and in
    the first round of a loop every step has one item, so its own output does not tell."""
    links = _links(workflow)
    inside = _loops(links)
    entries = [_handed(runs, r) for n in inside for r in (runs.get(n) or [])[:1]
               if not any(isinstance(s, dict) and s.get("previousNode") in inside for s in r.get("source") or [])]
    out = set() if entries and all(n == 1 for n in entries) else set(inside)      # a loop over one record is one record
    out |= {str(n) for n, rows in runs.items() if any((_handed(runs, r) or 0) > 1 for r in rows)}
    queue = list(out)
    while queue:                    # what did not run because of one of them would have been handed as many
        for after in links.get(queue.pop(), ()):
            if after in due and after not in out:
                out.add(after)
                queue.append(after)
    return out


def _step(name: str, runs: list[dict]) -> Step:
    items = [i for r in runs for i in _items(r)]
    starts = [t for t in (_when(r.get("startTime")) for r in runs) if t]
    ends = [t + timedelta(milliseconds=float(r.get("executionTime") or 0)) for t, r in ((_when(r.get("startTime")), r) for r in runs) if t]
    step = Step(name, REPORTED_SUCCESS, len(runs), items, None, min(starts, default=None), max(ends, default=None))
    for r in runs:
        status, raw = r.get("executionStatus"), r.get("error") or r.get("redactedError")
        if raw or status in ("error", "crashed"):
            step.state, step.error = FAILED, _error(raw)
        elif status in ("running", "new", "waiting", "unknown", "canceled") and step.state != FAILED:
            step.state = UNKNOWN
    # "Continue on fail" reports success and puts the error in the output.
    failed = next((i["error"] for i in items if i.get("error")), None)
    if failed and step.state == REPORTED_SUCCESS:
        step.state, step.error = FAILED, _error(failed)
    return step


def _due(workflow: dict, steps: dict[str, Step], status: str) -> set[str]:
    """The nodes that did not run only because one before them failed, or because the execution
    was cut off. Follows the connections from there, and stops where the workflow could have
    chosen not to go on. An execution that ended well skipped its nodes on purpose."""
    if status == "success":
        return set()
    links = workflow.get("connections")
    if not isinstance(links, dict):
        return set()
    nodes = {str(n.get("name")): n for n in workflow.get("nodes") or [] if isinstance(n, dict)}
    due: set[str] = set()
    cut_off = status in ("crashed", "canceled")
    queue = [name for name, s in steps.items() if s.state == FAILED or cut_off and (s.items or s.state != REPORTED_SUCCESS)]
    while queue:
        name = queue.pop()
        node, done = nodes.get(name, {}), steps.get(name)
        if _kind(node) in _BRANCHES:
            continue
        if not _passes_on(node) and not (done and done.state == REPORTED_SUCCESS and done.items):      # it did hand something on
            continue
        outputs = (links.get(name) or {}).get("main") or []
        if not outputs or not outputs[0] or any(outputs[1:]):      # nothing after it, or more than one way on
            continue
        for link in outputs[0]:
            after = str(link["node"])
            if after not in due and after not in steps:
                due.add(after)
                queue.append(after)
    return {n for n in due if not nodes.get(n, {}).get("disabled")}


def normalize(raw: dict, instance: str) -> Execution:
    """One execution as the public API returns it -> `Execution`. One that is not in the
    documented shape is unreadable, which is never the same as "nothing happened"."""
    try:
        return _normalize(raw, instance)
    except (TypeError, ValueError, AttributeError, KeyError, IndexError, OverflowError):
        try:
            started = when(raw.get("startedAt"))
        except ValueError:
            started = None
        return Execution("n8n", instance, str(raw.get("id") or ""), str(raw.get("workflowId") or ""), status="unknown", started_at=started,
                         retry_of=str(raw["retryOf"]) if raw.get("retryOf") else None, readable=False, why_unreadable="n8n sent it in a shape that is not the documented one")


def _normalize(raw: dict, instance: str) -> Execution:
    workflow = raw.get("workflowData") if isinstance(raw.get("workflowData"), dict) else {}
    nodes = [n for n in workflow.get("nodes") or [] if isinstance(n, dict) and not n.get("disabled")
             and not str(n.get("type", "")).endswith(".stickyNote")]
    status = raw.get("status") if raw.get("status") in STATUSES else "unknown"
    ex = Execution(connector="n8n", instance=instance, id=str(raw.get("id") or ""), workflow_id=str(raw.get("workflowId") or ""),
                   workflow_name=str(workflow.get("name") or ""), workflow_version=str(raw.get("workflowVersionId") or ""),
                   fingerprint=digest([[[n.get("name"), n.get("type"), n.get("parameters")] for n in nodes], workflow.get("connections")])[:16] if nodes else "",
                   status=status, started_at=when(raw.get("startedAt")), stopped_at=when(raw.get("stoppedAt")),
                   retry_of=str(raw["retryOf"]) if raw.get("retryOf") else None,
                   retry_success_id=str(raw["retrySuccessId"]) if raw.get("retrySuccessId") else None,
                   known_steps=[str(n.get("name")) for n in nodes])
    settings = workflow.get("settings") if isinstance(workflow.get("settings"), dict) else {}
    ex.unsaved = " and ".join(word for word, key in (("successful", "saveDataSuccessExecution"), ("failed", "saveDataErrorExecution")) if settings.get(key) == "none")

    def unreadable(why: str) -> Execution:
        ex.readable, ex.why_unreadable = False, why
        return ex

    data = raw.get("data")
    result = data.get("resultData") if isinstance(data, dict) else None
    runs = result.get("runData") if isinstance(result, dict) else None
    if isinstance(runs, dict):
        ex.steps = {str(k): _step(str(k), list(v)) for k, v in runs.items() if v}
        ex.due = _due(workflow, ex.steps, status)
        ex.several = _several(workflow, runs, ex.due)
        for name in ex.several & set(ex.steps):
            ex.steps[name].several = True
        for n in nodes:
            if str(n.get("name")) in ex.steps and (_kind(n) in _OPAQUE or "langchain" in str(n.get("type"))):
                ex.steps[str(n.get("name"))].opaque = True
            if n.get("retryOnFail") and str(n.get("name")) in ex.steps:
                ex.steps[str(n.get("name"))].retried = True
    if raw.get("dataTooLargeToDisplay"):
        return unreadable("n8n left the detail out because it is larger than EXECUTIONS_DATA_MAX_DISPLAY_SIZE")
    if isinstance(data, dict) and (data.get("redactionInfo") or {}).get("isRedacted"):
        return unreadable("n8n redacted the detail (the workflow's redaction policy)")
    if not isinstance(runs, dict):
        return unreadable("n8n has no saved detail for it (check the workflow's save settings)")
    if not nodes:
        return unreadable("n8n did not return the workflow it ran")
    if status == "error" and not ex.steps:
        return unreadable("n8n says it failed, but kept no record of any step")
    if any(_PLACEHOLDER in i for s in ex.steps.values() for i in s.items):
        return unreadable("n8n crashed, and kept only placeholders for what the steps produced "
                          "(turn on `Save execution progress` in the workflow's settings)")
    pinned = result.get("pinData") or workflow.get("pinData")
    if raw.get("mode") == "manual" and isinstance(pinned, dict) and any(pinned.values()):
        return unreadable("it is a test run from the editor with pinned data, which is not what the steps really produced")
    return ex


class N8nEvidence(EvidenceSource):
    name = "n8n"

    def __init__(self, base_url: str, api_key: str, session: Any = None, timeout: int = 30):
        self.base = base_url.rstrip("/")
        try:
            parts = urlsplit(self.base)
            usable = parts.scheme in ("http", "https") and parts.hostname and "@" not in parts.netloc and not parts.query and parts.port != 0
        except ValueError:
            usable = False
        if not usable:
            raise DexraflowError("DX102", "N8N_API_URL is not a web address such as https://n8n.example.com/api/v1")
        if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise DexraflowError("DX102", "N8N_API_URL must start with https://, so that the API key is not sent in the open")
        self.instance = parts.netloc
        self._timeout, self._s = timeout, session or requests.Session()
        self._s.headers.update({"X-N8N-API-KEY": api_key, "Accept": "application/json"})

    @classmethod
    def from_env(cls) -> "N8nEvidence":
        url, key = os.environ.get("N8N_API_URL", "").strip(), os.environ.get("N8N_API_KEY", "").strip()
        if not url or not key:
            raise DexraflowError("DX102", "Set N8N_API_URL and N8N_API_KEY in .env (see docs/recovery/README.md)",
                                 fix="Create an n8n API key with the scopes execution:read and execution:list. "
                                     "To see the whole flow without an account, run `dexraflow recovery demo`.")
        return cls(url, key)

    def _get(self, path: str, params: dict) -> dict:
        try:                                            # a redirect could carry the key to another server
            r = http.send(lambda: self._s.request("GET", f"{self.base}{path}", params=params, timeout=self._timeout, allow_redirects=False))
        except http.Unreachable as e:
            raise EvidenceUnavailable(f"Could not reach n8n at {self.instance} ({e.reason})", "DX501") from e
        except requests.RequestException as e:          # the answer broke off half-way
            raise EvidenceUnavailable(f"The answer of n8n at {self.instance} did not arrive whole", "DX501") from e
        if r.status_code in (401, 403):
            why = "rejected the API key" if r.status_code == 401 else "says the API key lacks a permission"
            raise EvidenceUnavailable(f"n8n {why} (HTTP {r.status_code})", "DX206")
        if r.status_code == 404:
            raise EvidenceUnavailable("n8n does not have that execution. It may have been pruned, never saved, or belong to another project",
                                      cause="n8n deletes finished executions after 14 days by default, and a workflow can be set not to save them.",
                                      fix="Check the id in n8n. Without the execution there is no evidence, so nothing can be recovered from it.")
        if r.status_code == 429:
            raise EvidenceUnavailable("n8n is limiting requests and kept doing so", "DX401")
        if r.status_code == 400 and {"startedAfter", "status"} & set(params):
            raise EvidenceUnavailable("n8n refused to list executions by their start time or state (HTTP 400)", "DX603",
                                      fix="Update n8n: older versions do not have these filters in their API. Tested with 2.50.21.")
        if r.status_code != 200:
            raise EvidenceUnavailable(f"n8n answered HTTP {r.status_code}", "DX501" if r.status_code >= 500 else "DX603")
        try:
            body = r.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise EvidenceUnavailable("n8n sent an answer that is not the documented JSON. Check that N8N_API_URL ends in /api/v1")
        return body

    def execution(self, execution_id: str) -> Execution:
        if not str(execution_id).isdigit():
            raise DexraflowError("DX602", f"{str(execution_id)[:40]!r} is not an n8n execution id. It is a number, shown in the execution's address")
        body = self._get(f"/executions/{execution_id}", {"includeData": "true"})
        if str(body.get("id")) != str(execution_id):
            raise EvidenceUnavailable("n8n answered with another execution than the one asked for")
        return normalize(body, self.instance)

    def executions(self, workflow_id: str, since: datetime, limit: int, detail: bool = False) -> Listing:
        """The executions since then, newest first. n8n's list leaves out what is running or queued, so
        that is asked for first: one that ends in between is then in the second answer."""
        lists = [self._page_through({"workflowId": workflow_id, "status": status}, limit, detail) for status in _UNFINISHED]
        going = [e for x in lists for e in x.executions if e.started_at is None or e.started_at >= since]
        out = self._page_through({"workflowId": workflow_id, "startedAfter": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")},
                                 limit, detail)
        out.complete = out.complete and all(x.complete for x in lists)
        there = {e.id for e in out.executions}
        out.executions = [e for e in {e.id: e for e in going}.values() if e.id not in there] + out.executions
        return out

    def _page_through(self, only: dict, limit: int, detail: bool) -> Listing:
        out, cursor, size, seen = Listing(), None, DETAIL_PAGE if detail else PAGE, set()
        while True:
            params = {**only, "limit": min(size, limit), "includeData": "true" if detail else "false"}
            if cursor:
                params["cursor"] = cursor
            body = self._get("/executions", params)
            rows = body.get("data")
            if not isinstance(rows, list):
                raise EvidenceUnavailable("n8n sent a list of executions without its rows")
            if not all(isinstance(r, dict) and str(r.get("id")).isdigit() for r in rows):
                raise EvidenceUnavailable("n8n sent a list of executions with unreadable rows")
            out.executions += [normalize(r, self.instance) for r in rows]
            cursor = body.get("nextCursor")
            if cursor and (cursor in seen or len(seen) >= MAX_PAGES):
                raise EvidenceUnavailable("n8n repeated a page of the list of executions, or never ended it")
            seen.add(cursor)
            if len(out.executions) >= limit:
                out.complete = not cursor and len(out.executions) <= limit
                out.executions = out.executions[:limit]
                return out
            if not cursor:
                return out
