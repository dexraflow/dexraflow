"""One place for how Dexraflow calls outside services: a timeout on every call, and a
retry with a growing wait on rate limits and temporary failures.

A retry honours the service's own hint: the `Retry-After` header, in seconds or as a date.
A call that is not safe to repeat (one that creates something) is retried only when the
service clearly did not act on it: an HTTP 429, or a connection that was never made.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable

import requests
from requests.auth import HTTPBasicAuth
from requests.utils import get_auth_from_url

ATTEMPTS = 4
MAX_WAIT = 60.0          # never wait longer than this for one retry, whatever the hint says
TIMEOUT = 30             # seconds, for any call that does not set its own


class Unreachable(Exception):
    """The service could not be reached. `ambiguous` is True when the request may have arrived."""

    def __init__(self, reason: str, ambiguous: bool = False):
        super().__init__(reason)
        self.reason, self.ambiguous = reason, ambiguous


class _Session(requests.Session):
    def rebuild_auth(self, prepared_request: Any, response: Any) -> None:
        """After a redirect: a login never goes along to another host, and none is read from netrc."""
        if self.should_strip_auth(response.request.url, prepared_request.url):
            prepared_request.headers.pop("Authorization", None)


def _own_login(request: Any) -> Any:
    """Leave the login as the connector set it, or as it is written in the address (https://name:password@host)."""
    in_address = get_auth_from_url(request.url)
    return HTTPBasicAuth(*in_address)(request) if any(in_address) else request


def session() -> requests.Session:
    """The session for every connector. A plain `requests.Session` replaces the connector's own
    `Authorization` header with the entry for the host, or the `default` entry, in ~/.netrc:
    a password for something else would go to this service. A session with an `auth` of its own
    does not look there. A proxy and certificates from the environment still count (`trust_env`)."""
    s = _Session()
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


def wait_for(attempt: int, response: Any = None) -> float:
    """How long to wait before try number `attempt + 2`: the service's hint, else 1, 2, 4... seconds."""
    hint = retry_after(response) if response is not None else None
    return min(MAX_WAIT, hint if hint is not None else float(2 ** attempt))


def send(call: Callable[[], Any], *, repeatable: bool = True, attempts: int = ATTEMPTS) -> Any:
    """Run `call` (which makes one HTTP request and returns the response) with retries.

    Returns the last response: the caller turns a remaining error status into its own error.
    Raises Unreachable when no answer came back at all.
    """
    response = None
    for attempt in range(attempts):
        last = attempt == attempts - 1
        try:
            response = call()
        except requests.ConnectTimeout as e:          # never connected: nothing was sent, always safe to repeat
            if last:
                raise Unreachable("the connection timed out") from e
            time.sleep(wait_for(attempt))
            continue
        except (requests.ConnectionError, requests.Timeout) as e:
            what = "no answer came back in time" if isinstance(e, requests.Timeout) else "the connection failed"
            if not repeatable:
                raise Unreachable(what, ambiguous=True) from e
            if last:
                raise Unreachable(what) from e
            time.sleep(wait_for(attempt))
            continue
        status = response.status_code
        if status == 429 or (status >= 500 and repeatable):
            if last:
                return response
            time.sleep(wait_for(attempt, response))
            continue
        return response
    return response
