"""The Python SDK for a Dexraflow server. It sends requests and reads answers, and decides nothing.

    from dexraflow.client import Dexraflow

    dx = Dexraflow("https://dexraflow.example.com", api_key=...)
    found = dx.recovery.plan(policy="lead-handoff", execution="8812").wait()
    print("To approve:", found.approve_with)
    # A person approves: dexraflow recovery approve RB-7 --remote
    result = dx.recovery.apply("RB-7").wait()

In development: the server it talks to is not released yet.
"""
from __future__ import annotations

import os
import random
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Generic, Iterable, Iterator, TypeVar
from urllib.parse import quote, urlsplit

import requests

from .errors import DexraflowError, hide
from .http import own_session

GOOD = ("recovered", "not_needed", "complete", "not_due")
OVER = ("finished", "failed", "cancelled")
TRIES, LONGEST = 5, 30.0
AT_LEAST = 5.0                           # seconds for one answer, however little time is left: a short wait is still one whole look
OF_ONE = re.compile(r"/v1/(jobs|keys|connections|policies(?!/check$)|recovery/(plans|batches|operations))/.")      # addresses with a number or a name of the customer's in them
T = TypeVar("T")


class ApiError(DexraflowError):
    """What the server refused. `code` and `reason` are for programs, the text and `fix` for people."""

    def __init__(self, said: dict[str, Any], status: int):
        super().__init__(str(said.get("code") or "DX601"), str(said.get("detail") or f"The server answered {status}"), "", str(said.get("fix") or ""), str(said.get("reason") or ""))
        self.status, self.retryable, self.request_id = status, bool(said.get("retryable")), str(said.get("request_id") or "")
        self.problems: list[dict] = said.get("problems") or []


class NotReadable(ApiError):
    """400: the request cannot be read."""


class NotSignedIn(ApiError):
    """401: no valid login or key."""


class NotAllowed(ApiError):
    """403: this login or key may not do that."""


class NotFound(ApiError):
    """404: not there, or not yours. The answer is the same."""


class Conflict(ApiError):
    """409: expired, changed, or decided already. `reason` says which."""


class Invalid(ApiError):
    """422: a policy that is not valid, or a reused key with other content."""


class TooMany(ApiError):
    """429: too many requests, or too many waiting jobs."""


class Unavailable(ApiError):
    """The server could not be reached, or cannot work now."""


KINDS: dict[int, type[ApiError]] = {400: NotReadable, 401: NotSignedIn, 403: NotAllowed, 404: NotFound, 409: Conflict, 413: NotReadable, 422: Invalid, 429: TooMany}


class Cancelled(ApiError):
    """Somebody cancelled the job, or whoever started it was turned off, before it was done. So nobody knows what it would have found."""


class TookTooLong(DexraflowError):
    """Nobody waits any longer. That does not end the job: ask for it again with `dx.jobs.get(id)`."""


@dataclass(frozen=True)
class Action:
    kind: str
    label: str
    operation: str
    outcome: str = ""


@dataclass(frozen=True)
class Plan:
    id: str
    status: str
    code: str
    lead: int | None
    actions: list[Action]
    not_fixed: list[str]
    planned_by: str
    why: str
    raw: dict[str, Any] = field(repr=False)
    left_out: list[str] = field(default_factory=list)           # fields that the policy leaves as they are. They are not written later
    not_due: list[str] = field(default_factory=list)            # changes that the policy's `only_when` does not want for this lead


@dataclass(frozen=True)
class Batch:
    id: str
    code: str
    plans: list[Plan]
    waiting: list[str]
    raw: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class Lead:
    """How one lead stands. Look at `status` of each: a finished job does not mean that every lead is recovered."""
    lead: int | None
    contact: str | None
    plan: str | None
    status: str
    why: str
    actions: list[Action]

    @property
    def good(self) -> bool:
        return self.status in GOOD


@dataclass(frozen=True)
class NoPlan:
    position: int | None
    state: str
    why: str


@dataclass(frozen=True)
class Planned:
    approve_with: str
    plans: list[Plan]
    without_plan: list[NoPlan]
    held: list[str]
    new: bool


@dataclass(frozen=True)
class Applied:
    leads: list[Lead]
    stopped: str
    problems: list[dict[str, Any]]

    @property
    def all_good(self) -> bool:
        return all(x.good for x in self.leads)


def _actions(rows: list[dict]) -> list[Action]:
    return [Action(a["kind"], a["label"], a["operation"], a.get("outcome", "")) for a in rows]


def _plan(p: dict) -> Plan:
    return Plan(p["id"], p["status"], p["code"], p.get("lead"), _actions(p["actions"]), [r["label"] for r in p["body"].get("remaining", [])], p.get("planned_by", ""), p.get("why", ""), p,
                [x["field"] for x in p["body"].get("left_out", [])], [x["label"] for x in (p.get("review") or {}).get("not_due", [])])


class Job(Generic[T]):
    def __init__(self, client: "Dexraflow", said: dict, read: Callable[[dict], T]):
        self._client, self._read, self.raw = client, read, said

    @property
    def id(self) -> int:
        return int(self.raw["id"])

    @property
    def status(self) -> str:
        return str(self.raw["status"])

    def refresh(self) -> "Job[T]":
        return self._look(None)

    def _look(self, end: float | None) -> "Job[T]":
        self.raw = self._client._send("GET", f"/v1/jobs/{self.id}", again=True, end=end)
        return self

    def cancel(self) -> "Job[T]":
        """After the lead that is running."""
        self.raw = self._client._post(f"/v1/jobs/{self.id}/cancel")
        return self

    def wait(self, timeout: float = 600, tell: Callable[[dict], None] = lambda job: None) -> T:
        """What it became. A failed job is an error, and so is a look or a plan that was cancelled. For `apply`, each lead has its own `status`."""
        end, pause = time.monotonic() + timeout, 0.5
        while True:
            self._look(end)
            tell(self.raw)
            if self.status in OVER:
                break
            if time.monotonic() + pause > end:
                raise TookTooLong("DX602", f"Job {self.id} is still {self.status} after {timeout:g} seconds", "", "It goes on. Ask again later.", "took_too_long")
            time.sleep(pause)
            pause = min(pause * 1.5, 10)
        if self.status == "failed":
            r = self.raw["result"] or {}
            raise ApiError({"code": r.get("code"), "detail": r.get("why"), "reason": r.get("reason"), "fix": r.get("fix")}, 200)
        if self.status == "cancelled" and self.raw.get("kind") in ("inspect", "plan"):        # empty would mean: looked, and nothing is to be done
            why = (self.raw["result"] or {}).get("why") or f"{self.raw.get('stop_asked_by') or 'somebody'} cancelled it"
            raise Cancelled({"code": "DX602", "detail": f"Job {self.id} ended before it was done: {why}", "reason": "cancelled", "fix": "Ask again."}, 200)
        return self._read(self.raw)


class Recovery:
    def __init__(self, client: "Dexraflow"):
        self._c = client

    @staticmethod
    def _at(target: str) -> str:
        return f"/v1/recovery/{'batches' if target.upper().startswith('RB-') else 'plans'}/{quote(target.upper(), safe='')}"

    def inspect(self, policy: str, execution: str) -> Job[list[dict[str, Any]]]:
        """Look at one execution. Proposes nothing."""
        return Job(self._c, self._c._start("/v1/recovery/inspect", {"policy": policy, "execution": str(execution)}), lambda j: (j["result"] or {}).get("leads", []))

    def plan(self, policy: str, execution: str) -> Job[Planned]:
        """Look, and store a plan for each lead that can be recovered. Nothing is written to a service."""
        return Job(self._c, self._c._start("/v1/recovery/plans", {"policy": policy, "execution": str(execution)}), self._planned)

    def _planned(self, j: dict) -> Planned:
        r = j["result"] or {}
        if not r.get("approve_with"):
            plans = []
        elif r["approve_with"].startswith("RB-"):
            plans = self.batch(r["approve_with"]).plans
        else:
            plans = [self.get(r["approve_with"])]
        return Planned(r.get("approve_with") or "", plans, [NoPlan(x["position"], x["state"], x["why"]) for x in r.get("without_plan", [])], r.get("held", []), bool(r.get("new")))

    def get(self, plan: str) -> Plan:
        return _plan(self._c._get(self._at(plan)))

    def batch(self, batch: str) -> Batch:
        b = self._c._get(self._at(batch))
        return Batch(b["id"], b["code"], [_plan(p) for p in b["plans"]], b["waiting"], b)

    def list(self, status: str = "") -> list[dict[str, Any]]:
        """The newest 200, or those with this status."""
        return self._c._get("/v1/recovery/plans", **({"status": status} if status else {}))["plans"]

    def batches(self, waiting: bool = False) -> Iterator[dict[str, Any]]:
        """The newest first, page after page. With `waiting` only those of which a person can still approve a plan."""
        before = None
        while True:
            page = self._c._get("/v1/recovery/batches", **({"waiting": "true"} if waiting else {}), **({"before": before} if before else {}))
            yield from page["batches"]
            before = page["next"]
            if not before:
                return

    def waiting(self) -> list[str]:
        """What a person can approve now: batches once, and single plans. Also what was found without anybody asking."""
        found, before = dict[str, None](), None
        while True:                             # page after page: one batch can have more plans than a page
            page = self._c._get("/v1/recovery/plans", status="awaiting_approval", **({"before": before} if before else {}))
            found.update(dict.fromkeys(p["batch"] or p["id"] for p in page["plans"]))
            before = page["next"]
            if not before:
                return list(found)

    def approve(self, target: str, statement: str, signature: str) -> dict[str, Any]:
        """Only with the login of a person, and what they signed on their own computer: `dexraflow recovery approve RB-7 --remote`.
        A server that does not write yet refuses it, and `apply` too: `Conflict` with the reason `writes_off`. `project()["writes"]` says so before."""
        return self._c._post(f"{self._at(target)}/approve", {"statement": statement, "signature": signature})

    def reject(self, target: str, why: str = "") -> dict[str, Any]:
        """Reject a proposal or cancel an approval. For one that was interrupted this is a job that closes it. One that was closed before anybody approved it is put away, when it has `can_be_put_away`."""
        return self._c._start(f"{self._at(target)}/reject", {"why": why})

    def apply(self, target: str) -> Job[Applied]:
        """Carry out what a person approved, or look after what was interrupted."""
        def read(j: dict) -> Applied:
            r = j["result"] or {}
            return Applied([Lead(x["lead"], x["contact"], x["plan"], x["status"], x["why"], _actions(x["actions"])) for x in j.get("leads", [])], r.get("stopped", ""), r.get("problems", []))
        return Job(self._c, self._c._start(f"{self._at(target)}/apply", None), read)

    def operation(self, key: str) -> dict[str, Any]:
        return self._c._get(f"/v1/recovery/operations/{quote(key, safe='')}")

    def history(self, target: str = "") -> Iterator[dict[str, Any]]:
        """The newest first, page after page."""
        return self._c._pages("/v1/recovery/history", **({"target": target} if target else {}))


class Jobs:
    def __init__(self, client: "Dexraflow"):
        self._c = client

    def get(self, number: int) -> Job[dict[str, Any]]:
        return Job(self._c, self._c._get(f"/v1/jobs/{int(number)}"), lambda j: j)

    def list(self, status: str = "", kind: str = "", target: str = "", limit: int = 50) -> list[dict[str, Any]]:
        """The newest ones, such as `dx.jobs.list(kind="apply", target="RB-7")`. Without how each lead stands: `get` tells that."""
        return self._c._get("/v1/jobs", limit=limit, **{k: v for k, v in (("status", status), ("kind", kind), ("target", target)) if v})["jobs"]


class Policies:
    def __init__(self, client: "Dexraflow"):
        self._c = client

    def list(self) -> list[dict[str, Any]]:
        return self._c._get("/v1/policies")["policies"]

    def get(self, name: str) -> dict[str, Any]:
        """With its text, its versions, and how many plans of it are open."""
        return self._c._get(f"/v1/policies/{quote(name, safe='')}")

    def check(self, text: str) -> dict[str, Any]:
        """What is wrong with it, and how many open plans it would close. Stores nothing."""
        return self._c._post("/v1/policies/check", {"text": text})

    def store(self, text: str, instead_of: int | None = None) -> dict[str, Any]:
        """`instead_of`: the `version` that your text began from, 0 for a new policy. When somebody stored another one or switched it off since,
        that is a `Conflict`, and nothing is stored."""
        return self._c._post("/v1/policies", {"text": text, **({} if instead_of is None else {"instead_of": instead_of})})

    def disable(self, name: str) -> dict[str, Any]:
        return self._c._post(f"/v1/policies/{quote(name, safe='')}/disable")


class Connections:
    def __init__(self, client: "Dexraflow"):
        self._c = client

    def list(self) -> list[dict[str, Any]]:
        return self._c._get("/v1/connections")["connections"]

    def add(self, service: str, address: str, key: str, write_key: str = "") -> dict[str, Any]:
        """The key goes in, and never comes out again."""
        return self._c._post("/v1/connections", {"service": service, "address": address, "key": hide(key), **({"write_key": hide(write_key)} if write_key else {})})

    def remove(self, service: str) -> dict[str, Any]:
        return self._c._send("DELETE", f"/v1/connections/{quote(service, safe='')}")

    def check(self, service: str) -> "Job[dict[str, Any]]":
        """Open this one connection, whatever else is connected. Nothing is written there. `wait()` gives what was found."""
        return Job(self._c, self._c._start(f"/v1/connections/{quote(service, safe='')}/check", None), lambda j: j["result"])


class Keys:
    """The API keys of the project. Only a person with the role admin can use this: a program never makes or switches off a key."""

    def __init__(self, client: "Dexraflow"):
        self._c = client

    def list(self) -> list[dict[str, Any]]:
        return self._c._get("/v1/keys")["keys"]

    def new(self, name: str, roles: Iterable[str] = ("viewer", "operator"), days: int = 90) -> dict[str, Any]:
        """`key` in the answer is the only time that it is shown."""
        said = self._c._post("/v1/keys", {"name": name, "roles": [*roles], "days": days})
        hide(said["key"])
        return said

    def off(self, number: int) -> dict[str, Any]:
        """At once, and for good. Its jobs end before the next lead."""
        return self._c._send("DELETE", f"/v1/keys/{int(number)}")


def as_it_is(request: Any) -> Any:
    """For `requests`: the login is in the headers already. Without this, and with a session of the program's own, a password in ~/.netrc would be sent in place of the key."""
    return request


def shorter(limit: Any, most: float) -> Any:
    """`limit` as `requests` takes it: seconds, None, or a pair for the connection and the answer."""
    if isinstance(limit, tuple):
        return tuple(shorter(x, most) for x in limit)
    if limit is None:
        return most
    return min(limit, most) if isinstance(limit, (int, float)) else limit


class Dexraflow:
    """`api_key` is a program's key, `token` the login of a person. Without either, DEXRAFLOW_API_KEY."""

    def __init__(self, server: str = "", api_key: str = "", token: str = "", session: Any = None, timeout: float = 30, sleep: Callable[[float], None] = time.sleep):
        self.server = (server or os.environ.get("DEXRAFLOW_SERVER", "")).rstrip("/")
        parts = urlsplit(self.server)
        if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")) or not parts.hostname or "@" in parts.netloc or parts.query:
            raise DexraflowError("DX102", "The server's address must start with https://", fix="Give it as the first value, or set DEXRAFLOW_SERVER.")
        key = (token or api_key or os.environ.get("DEXRAFLOW_API_KEY", "")).strip()          # one that was read from a file has a line break
        if not key:
            raise DexraflowError("DX102", "No API key", fix="Give `api_key`, or set DEXRAFLOW_API_KEY.")
        if not re.fullmatch(r"[!-~]+", key):      # `requests` would show all of it in its own error
            raise DexraflowError("DX102", "The API key has characters that do not belong in a key", fix="Copy it again.")
        self._key, self._s, self._timeout, self._sleep = hide(key), session or own_session(), timeout, sleep
        self.recovery, self.jobs, self.policies, self.connections = Recovery(self), Jobs(self), Policies(self), Connections(self)
        self.keys = Keys(self)

    def me(self) -> dict[str, Any]:
        return self._get("/v1/me")

    def project(self) -> dict[str, Any]:
        """Its name, whether it is paused, and how many people can approve."""
        return self._get("/v1/project")

    def new_project(self, name: str, invite: str = "") -> dict[str, Any]:
        """Only with the login of a person who has no project yet, and only where the server allows it."""
        return self._post("/v1/projects", {"name": name, **({"invite": invite} if invite else {})})

    def people(self) -> list[dict[str, Any]]:
        return self._get("/v1/people")["people"]

    def targets(self) -> list[dict[str, Any]]:
        """Which accounts, campaigns and channels Dexraflow may write to."""
        return self._get("/v1/targets")["targets"]

    def audit(self) -> Iterator[dict[str, Any]]:
        """Who set up, changed or switched off what, the newest first, page after page."""
        return self._pages("/v1/audit")

    def connectors(self) -> list[dict[str, Any]]:
        return self._get("/v1/connectors/capabilities")["connectors"]

    def _pages(self, path: str, **query: Any) -> Iterator[dict[str, Any]]:
        before = None
        while True:
            page = self._get(path, **query, **({"before": before} if before else {}))
            yield from page["events"]
            before = page["next"]
            if not before:
                return

    def _get(self, path: str, **query: Any) -> dict:
        return self._send("GET", path, query=query, again=True)

    def _post(self, path: str, body: Any = None) -> dict:
        return self._send("POST", path, body)

    def _start(self, path: str, body: Any) -> dict:
        """With a key of its own, which stays the same when an answer is lost: so it is one job, however often it is sent."""
        return self._send("POST", path, body, again=True, headers={"Idempotency-Key": uuid.uuid4().hex})

    def _send(self, method: str, path: str, body: Any = None, query: dict | None = None, again: bool = False, headers: dict | None = None, end: float | None = None) -> dict:
        def too_late(pause: float, why: str) -> TookTooLong | None:
            if end is None or time.monotonic() + pause <= end:
                return None
            return TookTooLong("DX602", f"The Dexraflow server did not say in time how the job stands ({why})", "", "Waiting no longer does not end the job. Ask again later.", "took_too_long")
        for left in reversed(range(TRIES if again else 1)):
            timeout = self._timeout if end is None else shorter(self._timeout, max(AT_LEAST, end - time.monotonic()))
            pause = min(LONGEST, 0.5 * 2 ** (TRIES - left)) * (0.5 + random.random() / 2)
            try:
                r = self._s.request(method, self.server + path, json=body, params=query or None, timeout=timeout, allow_redirects=False, auth=as_it_is,
                                    headers={"Authorization": f"Bearer {self._key}", "Accept": "application/json", **(headers or {})})
            except requests.RequestException as e:
                if late := too_late(pause, type(e).__name__):
                    raise late from e
                if left:
                    self._sleep(pause)
                    continue
                raise Unavailable({"code": "DX501", "detail": f"The Dexraflow server did not answer ({type(e).__name__})", "fix": "Try again.", "retryable": True}, 0) from e
            try:
                said = r.json()
            except ValueError:
                said = {}
            if 200 <= r.status_code < 300 and isinstance(said, dict) and said:
                return said
            if left and r.status_code in (408, 429, 502, 503, 504):
                try:
                    pause = max(pause, min(LONGEST, float(r.headers.get("Retry-After", 0))))
                except ValueError:
                    pass
                if late := too_late(pause, f"status {r.status_code}"):
                    raise late
                self._sleep(pause)
                continue
            if r.status_code == 404 and not OF_ONE.match(path):         # an older server gives the same answer as for a wrong number
                said = {**(said if isinstance(said, dict) else {}), "detail": f"This server does not know {method} {path}", "fix": "It is older than this version of Dexraflow. Ask whoever runs it for a newer version."}
            raise KINDS.get(r.status_code, Unavailable if r.status_code >= 500 else ApiError)(said if isinstance(said, dict) else {}, r.status_code)
        raise AssertionError("not reached")
