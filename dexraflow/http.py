"""One place for how Dexraflow calls outside services: a timeout on every call, and a
retry with a growing wait on rate limits and temporary failures.

A retry honours the service's own hint: the `Retry-After` header, in seconds or as a date.
A call that is not safe to repeat (one that creates something) is retried only when the
service clearly did not act on it: an HTTP 429, or a connection that was never made.
"""
from __future__ import annotations

import os
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable

import requests
from requests.auth import HTTPBasicAuth
from requests.utils import get_auth_from_url

ATTEMPTS = 4
MAX_WAIT = 60.0          # never wait longer than this for one retry, whatever the hint says
TIMEOUT = 30             # seconds, for any call that does not set its own
CONNECT = 5              # and for each step of making a connection for a write: what was checked right before it must not grow old meanwhile.
                         # When only the TLS handshake got no answer, the write counts as one that may have arrived: nothing is sent twice, and a person looks
limited_at: float | None = None      # when a service last answered 429, by time.monotonic(). Who asks several things at once then stops doing so


@dataclass(frozen=True)
class Limits:
    """For whoever asks on behalf of others: `before` is called before each request that only reads, and raises when it is enough.
    `waiting` is called before each wait for the next try, whatever is asked: a sign that this goes on, and does not hang."""
    before: Callable[[], None]
    waiting: Callable[[], None] = lambda: None


limits: ContextVar[Limits | None] = ContextVar("dexraflow_limits", default=None)
MOST_BYTES = 16 * 1024 * 1024            # of one answer, unpacked. Read as JSON it can take thirty times as much memory
_HALF = re.compile(rb"\\u[dD][89a-fA-F]")


class TooMuch(requests.RequestException):
    """An answer that is larger than anything a service has a reason to send."""


class Session(requests.Session):
    """For a server. Nothing of the computer's own settings is used, such as a password in ~/.netrc, no redirect is followed, and an
    answer is counted while it is unpacked: a few packed bytes can become very many."""

    def __init__(self, most: int = MOST_BYTES) -> None:
        super().__init__()
        self.headers["Accept-Encoding"] = "identity"         # not packed at all. Some answer packed all the same, and that is counted too
        self.trust_env, self._most = False, most
        if proxy := os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"):
            self.proxies = {"https": proxy}
        self.verify = os.environ.get("REQUESTS_CA_BUNDLE") or True

    def get_redirect_target(self, resp: Any) -> None:
        """There is none: whoever asked gets the redirect itself, and decides that it is no answer."""

    def send(self, request: Any, **kw: Any) -> Any:
        r = super().send(request, **{**kw, "stream": True})
        parts, size = [], 0
        for part in r.iter_content(65536):
            size += len(part)
            if size > self._most:
                r.close()
                raise TooMuch(f"more than {self._most // 1024 // 1024} MB")
            parts.append(part)
        r._content = b"".join(parts)
        return r


def _whole(x: Any) -> Any:
    if isinstance(x, str):
        try:
            x.encode()
            return x
        except UnicodeEncodeError:
            return x.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if isinstance(x, dict):
        return {_whole(k): _whole(v) for k, v in x.items()}
    return [_whole(v) for v in x] if isinstance(x, list) else x


def answer(response: Any) -> Any:
    """The JSON of an answer. Half of a character, which some programs make when they cut a text, becomes the sign for "not readable":
    no database and no other service would take it."""
    body, raw = response.json(), getattr(response, "content", None)
    return body if isinstance(raw, bytes) and not _HALF.search(raw) else _whole(body)


class Unreachable(Exception):
    """The service could not be reached. `ambiguous` is True when the request may have arrived."""

    def __init__(self, reason: str, ambiguous: bool = False):
        super().__init__(reason)
        self.reason, self.ambiguous = reason, ambiguous


class _OwnSession(requests.Session):
    def rebuild_auth(self, prepared_request: Any, response: Any) -> None:
        """After a redirect: a login never goes along to another host, and none is read from netrc."""
        if self.should_strip_auth(response.request.url, prepared_request.url):
            prepared_request.headers.pop("Authorization", None)


def _own_login(request: Any) -> Any:
    """Leave the login as the connector set it, or as it is written in the address (https://name:password@host)."""
    in_address = get_auth_from_url(request.url)
    return HTTPBasicAuth(*in_address)(request) if any(in_address) else request


def own_session() -> requests.Session:
    """The session for every connector and the SDK on a person's computer. A server uses `Session`.

    A plain `requests.Session` replaces the connector's own `Authorization` header with the entry for
    the host, or the `default` entry, in ~/.netrc: a password for something else would go to this
    service. A session with an `auth` of its own does not look there. A proxy and certificates from
    the environment still count (`trust_env`)."""
    s = _OwnSession()
    s.auth = _own_login
    return s


def retry_after(response: Any, now: datetime | None = None) -> float | None:
    """Seconds the service asked us to wait, from the Retry-After header, or None."""
    value = (getattr(response, "headers", None) or {}).get("Retry-After")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        when = parsedate_to_datetime(str(value))
        when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - (now or datetime.now(timezone.utc))).total_seconds())
    except (TypeError, ValueError):
        return None


def wait_for(attempt: int, response: Any = None, most: float = MAX_WAIT) -> float:
    """How long to wait before try number `attempt + 2`: the service's hint, else 1, 2, 4... seconds."""
    hint = retry_after(response) if response is not None else None
    return min(most, hint if hint is not None else float(2 ** attempt))


def _wait(seconds: float) -> None:
    if bounds := limits.get():
        bounds.waiting()
    time.sleep(seconds)


def send(call: Callable[[], Any], *, repeatable: bool = True, attempts: int = ATTEMPTS, most: float = MAX_WAIT) -> Any:
    """Run `call` (which makes one HTTP request and returns the response) with retries. `most`: seconds to wait before each, at most.

    Returns the last response: the caller turns a remaining error status into its own error.
    Raises Unreachable when no answer came back at all.
    """
    global limited_at
    response = None
    for attempt in range(attempts):
        last = attempt == attempts - 1
        if repeatable and (bounds := limits.get()):
            bounds.before()
        try:
            response = call()
        except TooMuch as e:
            raise Unreachable(f"the answer was too large: {e}", ambiguous=not repeatable) from e
        except requests.ConnectTimeout as e:          # never connected: nothing was sent, always safe to repeat
            if last:
                raise Unreachable("the connection timed out") from e
            _wait(wait_for(attempt))
            continue
        except (requests.ConnectionError, requests.Timeout) as e:
            what = "no answer came back in time" if isinstance(e, requests.Timeout) else "the connection failed"
            if not repeatable:
                raise Unreachable(what, ambiguous=True) from e
            if last:
                raise Unreachable(what) from e
            _wait(wait_for(attempt))
            continue
        status = response.status_code
        if status == 429:
            limited_at = time.monotonic()
        if status == 429 or (status >= 500 and repeatable):
            if last:
                return response
            _wait(wait_for(attempt, response, most))
            continue
        return response
    return response
