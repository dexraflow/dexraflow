"""Runs `dexraflow` for batch_lab.py and notes every request it sends, one line each, in a file that outlives it.

Not for use by hand. The lab starts it as a process of its own, with these settings in the environment:

    DXLAB_LOG         the file the requests are noted in
    DXLAB_ONLY        what may be written to: the lab's own contacts, addresses, campaign and channel, and how many writes
    DXLAB_HOLD        "message:2:after": stand still at the second message, once its answer is there, so that the lab can
                      kill the process at that moment. "before": just before the request leaves
    DXLAB_SIMULATED   the address on this computer that stands in for the three services

It changes nothing in what Dexraflow asks for or gets back. It looks at requests only, not at Dexraflow's own objects, so
its counts do not depend on what Dexraflow says about itself.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import runpy
import sys
import time
from typing import Any
from urllib.parse import unquote, urlsplit

import requests

SERVICES = {"api.hubapi.com": "hubspot", "slack.com": "slack", "api.lemlist.com": "lemlist"}
KINDS = (("hubspot", "PATCH", r"/crm/v3/objects/contacts/(\d+)", "update"), ("hubspot", "POST", r"/crm/v3/objects/tasks", "task"),
         ("lemlist", "POST", r"/api/campaigns/([^/]+)/leads/", "lead"), ("slack", "POST", r"/api/chat\.postMessage", "message"))
READS = r"/crm/v3/objects/contacts/search|/crm/v3/objects/tasks/batch/read|/api/auth\.test"


def kind_of(service: str, method: str, path: str, body: dict) -> str:
    """What a request would change, or "" for one that only reads."""
    if service == "n8n" and method != "GET":
        raise SystemExit("counted.py: Dexraflow tried to change something in n8n")
    for s, m, pattern, kind in KINDS:
        if (s, m) == (service, method) and re.fullmatch(pattern, path):
            return "owner" if kind == "update" and set(body.get("properties") or {}) == {"hubspot_owner_id"} else kind
    if method != "GET" and not re.fullmatch(READS, path):
        raise SystemExit(f"counted.py: the lab does not know the request {method} {path}")
    return ""


def about(kind: str, path: str, body: dict) -> str:
    """The contact or the address a write is about."""
    if kind in ("update", "owner"):
        return path.rsplit("/", 1)[1]
    if kind == "task":
        return str(body["associations"][0]["to"]["id"])
    found = re.search(r"dxlab-\d+-\w+@example\.com", str(body.get("email") if kind == "lead" else body.get("text")), re.I)
    return found[0].lower() if found else ""


class Counter:
    def __init__(self) -> None:
        self.log = os.open(os.environ["DXLAB_LOG"], os.O_APPEND | os.O_WRONLY | os.O_CREAT, 0o600)
        self.only = json.loads(os.environ["DXLAB_ONLY"])
        self.hold = (os.environ.get("DXLAB_HOLD") or "::").split(":")
        self.instead, self.n, self.seen = os.environ.get("DXLAB_SIMULATED", ""), 0, {}
        self.send = requests.Session.send

    def note(self, **row: Any) -> None:
        os.write(self.log, (json.dumps({"at": round(time.time(), 3), "pid": os.getpid(), "n": self.n, **row}) + "\n").encode())

    def allowed(self, kind: str, path: str, body: dict, who: str) -> bool:
        place = path == f"/api/campaigns/{self.only['campaign']}/leads/" if kind == "lead" else kind != "message" or body.get("channel") == self.only["channel"]
        return place and who in self.only["emails" if kind in ("lead", "message") else "contacts"] and sum(self.seen.values()) < self.only["most"]

    def __call__(self, session: Any, request: Any, **kw: Any) -> Any:
        url = urlsplit(request.url)
        service, path = SERVICES.get(url.netloc, "n8n"), unquote(url.path)
        raw = request.body or b""
        body = json.loads(raw) if raw and "json" in str(request.headers.get("content-type")) else {}
        self.n += 1
        row = {"service": service, "method": request.method, "path": re.sub(r"\d{5,}|cam_\w+|[^/]+@[^/]+|[^/]+%40[^/]+", "*", path), "kind": ""}
        try:
            row["kind"] = kind = kind_of(service, request.method, path, body)
        except SystemExit:                          # noted, so that the lab cannot miss it
            self.note(event="refused by the lab", **row)
            raise
        stop = False
        if kind:
            who = about(kind, path, body)
            row |= {"about": who, "what": hashlib.sha256(raw if isinstance(raw, bytes) else raw.encode()).hexdigest()[:12]}
            if not self.allowed(kind, path, body, who):
                self.note(event="refused by the lab", **row)
                raise SystemExit("counted.py: this write is not one of the lab's, so it was not sent")
            self.seen[kind] = self.seen.get(kind, 0) + 1
            stop = self.hold[:2] == [kind, str(self.seen[kind])]
        if stop and self.hold[2] == "before":
            self.stand_still(row)
        self.note(event="sent", **row)
        if self.instead and service != "n8n":
            request.url = f"{self.instead}/{service}{url.path}" + (f"?{url.query}" if url.query else "")
        began = time.monotonic()
        try:
            r = self.send(session, request, **kw)
        except requests.RequestException as e:
            self.note(event="no answer", why=type(e).__name__, **row)
            raise
        left = r.headers.get("x-hubspot-ratelimit-daily-remaining")
        self.note(event="answered", status=r.status_code, seconds=round(time.monotonic() - began, 3), **({"left": int(left)} if left else {}), **row)
        if stop:
            self.stand_still(row)
        return r

    def stand_still(self, row: dict) -> None:
        self.note(event="held", **row)
        while True:
            time.sleep(60)


if __name__ == "__main__":
    counter = Counter()
    requests.Session.send = lambda self, request, **kw: counter(self, request, **kw)       # type: ignore[method-assign]
    sys.argv = ["dexraflow", *sys.argv[1:]]
    sys.path[0] = os.getcwd()                       # not this folder: its lab.py is nobody's business here
    runpy.run_module("dexraflow", run_name="__main__")
