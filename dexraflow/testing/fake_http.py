"""A fake HTTP layer that plays back recorded-style fixtures. No request ever leaves the machine.

A fixture is a JSON file:

  {
    "description": "what this scenario is",
    "exchanges": [
      {"request": {"method": "GET", "url": "/crm/v3/owners", "json_contains": {...}, "params_contains": {...}},
       "response": {"status": 200, "json": {...}, "headers": {...}}}
    ],
    "expect": {...}          what the connector should return, in Dexraflow's own shape
  }

Exchanges are played in order. A call that does not match the next exchange fails the test,
and so does a fixture with exchanges left over: the connector made a call the fixture did not
expect, or did not make one it should have. Write fixtures from the vendor's API reference,
with made-up data and example.com addresses only. Never paste a real response.

FakeHTTP stands in for a `requests.Session` (`.request`, `.get`, `.post`, ...) and for
`requests.post`-style functions.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class FixtureError(AssertionError):
    pass


class FakeResponse:
    def __init__(self, status: int = 200, body: Any = None, headers: dict | None = None, text: str = ""):
        self.status_code, self._body, self.headers = status, body, headers or {}
        self.text = text if body is None else json.dumps(body)
        self.ok = status < 400

    def json(self) -> Any:
        if self._body is None:
            raise ValueError("no JSON in this response")
        return json.loads(self.text)            # a copy, as from a real service: what is changed there later does not change this answer

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"HTTP {self.status_code}")


def _contains(actual: Any, wanted: Any) -> bool:
    """True when `wanted` is found inside `actual` (dict subset, recursively)."""
    if isinstance(wanted, dict):
        return isinstance(actual, dict) and all(k in actual and _contains(actual[k], v) for k, v in wanted.items())
    if isinstance(wanted, list):
        return isinstance(actual, list) and all(any(_contains(a, w) for a in actual) for w in wanted)
    return actual == wanted


def load_fixture(folder: Path, name: str) -> dict:
    path = Path(folder) / f"{name}.json"
    if not path.exists():
        raise FixtureError(f"the fixture {path} is missing. Every connector needs it: see CONNECTORS.md.")
    data = json.loads(path.read_text(encoding="utf-8"))
    if "exchanges" not in data or "expect" not in data:
        raise FixtureError(f"{path} must have an 'exchanges' list and an 'expect' object.")
    return data


class FakeHTTP:
    def __init__(self, exchanges: list[dict] | None = None, where: str = "fixture"):
        self.exchanges, self.where = list(exchanges or []), where
        self.calls: list[dict] = []
        self.headers: dict[str, str] = {}      # a requests.Session has this; connectors set auth headers on it

    @classmethod
    def from_fixture(cls, folder: Path, name: str) -> tuple["FakeHTTP", dict]:
        data = load_fixture(folder, name)
        return cls(data["exchanges"], where=f"{name}.json"), data["expect"]

    def request(self, method: str, url: str, **kw: Any) -> FakeResponse:
        call = {"method": method.upper(), "url": url, "json": kw.get("json"), "params": kw.get("params")}
        self.calls.append(call)
        if len(self.calls) > len(self.exchanges):
            raise FixtureError(f"{self.where}: unexpected call number {len(self.calls)}: {call['method']} {url}. "
                               f"The fixture has only {len(self.exchanges)} exchange(s).")
        ex = self.exchanges[len(self.calls) - 1]
        want = ex.get("request", {})
        if want.get("method", call["method"]).upper() != call["method"] or want.get("url", "") not in url:
            raise FixtureError(f"{self.where}: call {len(self.calls)} was {call['method']} {url}, "
                               f"but the fixture expects {want.get('method')} ...{want.get('url')}")
        if "json_contains" in want and not _contains(call["json"], want["json_contains"]):
            raise FixtureError(f"{self.where}: call {len(self.calls)} sent {json.dumps(call['json'])[:300]}, "
                               f"which does not contain {json.dumps(want['json_contains'])}")
        if "params_contains" in want and not _contains({k: str(v) for k, v in (call["params"] or {}).items()}, want["params_contains"]):
            raise FixtureError(f"{self.where}: call {len(self.calls)} had the query {json.dumps(call['params'], default=str)[:300]}, "
                               f"which does not contain {json.dumps(want['params_contains'])}")
        r = ex.get("response", {})
        return FakeResponse(r.get("status", 200), r.get("json"), r.get("headers"))

    def get(self, url: str, **kw: Any) -> FakeResponse:
        return self.request("GET", url, **kw)

    def post(self, url: str, **kw: Any) -> FakeResponse:
        return self.request("POST", url, **kw)

    def patch(self, url: str, **kw: Any) -> FakeResponse:
        return self.request("PATCH", url, **kw)

    def put(self, url: str, **kw: Any) -> FakeResponse:
        return self.request("PUT", url, **kw)

    def delete(self, url: str, **kw: Any) -> FakeResponse:
        return self.request("DELETE", url, **kw)

    def assert_done(self) -> None:
        if len(self.calls) < len(self.exchanges):
            left = self.exchanges[len(self.calls)].get("request", {})
            raise FixtureError(f"{self.where}: the connector stopped after {len(self.calls)} call(s); the fixture still expects "
                               f"{left.get('method')} ...{left.get('url')}")
