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

ATTEMPTS = 4
MAX_WAIT = 60.0          # never wait longer than this for one retry, whatever the hint says
TIMEOUT = 30             # seconds, for any call that does not set its own
limited_at: float | None = None      # when a service last answered 429, by time.monotonic(). Who asks several things at once then stops doing so


class Unreachable(Exception):
    """The service could not be reached. `ambiguous` is True when the request may have arrived."""

    def __init__(self, reason: str, ambiguous: bool = False):
        super().__init__(reason)
        self.reason, self.ambiguous = reason, ambiguous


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
    global limited_at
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
        if status == 429:
            limited_at = time.monotonic()
        if status == 429 or (status >= 500 and repeatable):
            if last:
                return response
            time.sleep(wait_for(attempt, response))
            continue
        return response
    return response
