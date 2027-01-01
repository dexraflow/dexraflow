"""Does this part of the server still work? For whoever starts it again when it does not, such as a container service.

    dexraflow-server health api|worker|egress          (or, faster to start: python -m dexraflow.server.health ...)

It asks the program next to it on the same computer, needs no login and no key, and loads nothing of the server. It says "alive", and not "well":
a database that is away is told by an alarm. Starting every part again would not bring it back, and would end what is on its way.
"""
from __future__ import annotations

import logging
import os
import socket
import sys
import time
from pathlib import Path

PORTS = {"api": 8710, "egress": 8711}
SILENT = 15 * 60                         # seconds without a sign of the worker. It gives one before each question that only reads and each wait, so a slow service alone is about two minutes of silence. Half an hour after the last step of a job (worker.MOST_SLOW) these count no more
SIGN_EVERY, SAY_EVERY = 5, 5 * 60        # seconds: into the file, and into the log, where an alarm can miss it
WAIT = 5
log = logging.getLogger("dexraflow.server")


class Heartbeat:
    """The worker's sign, given between two steps of its work: a thread of its own would go on when the work hangs."""

    def __init__(self, file: str | None):
        self._file, self._signed, self._said = Path(file) if file else None, float("-inf"), float("-inf")

    def __call__(self) -> None:
        now = time.monotonic()
        if now - self._said >= SAY_EVERY:
            self._said = now
            log.info("the worker is at work")
        if self._file and now - self._signed >= SIGN_EVERY:
            self._signed = now
            try:
                self._file.touch()
            except OSError as e:                # a full disk is no reason to end a batch in the middle
                log.warning("the heartbeat could not be written: %s", type(e).__name__)


class Ending:
    """Whether this program is to stop. A signal says so, in the middle of whatever the main thread does. `threading.Event` has a lock for that: when the thread
    has just taken it to look or to wait, the signal waits for it for ever, and with it the program. So here is no lock, and who waits looks now and then."""

    LOOK = 0.1

    def __init__(self) -> None:
        self._now = False

    def set(self, *_: object) -> None:
        self._now = True

    def clear(self) -> None:
        self._now = False

    def is_set(self) -> bool:
        return self._now

    def wait(self, seconds: float = float("inf")) -> bool:
        until = time.monotonic() + seconds
        while not self._now and (left := until - time.monotonic()) > 0:
            time.sleep(min(left, self.LOOK))
        return self._now


def _listens(port: int) -> str:
    """Asked on the address where it listens, and on this computer when that is every address."""
    at = os.environ.get("DEXRAFLOW_LISTEN") or "127.0.0.1"
    at = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(at, at)
    try:
        with socket.create_connection((at, port), timeout=WAIT) as s:
            s.settimeout(WAIT)
            s.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            return s.recv(64).split(b"\r\n", 1)[0].decode("ascii", "replace")
    except ConnectionResetError:                # taken and closed at once: it is full, and it works
        return ""


def check(part: str, port: int | None = None, api_port: int | None = None) -> str:
    """Why it has to be started again, or ""."""
    try:
        if part == "worker":
            if not (file := os.environ.get("DEXRAFLOW_HEARTBEAT")):
                return "DEXRAFLOW_HEARTBEAT is not set, so nobody can see whether the worker works"
            age = time.time() - Path(file).stat().st_mtime
            return "" if age < SILENT else f"the worker gave no sign for {age / 60:.0f} minutes"
        if part == "api":
            said = _listens(port or PORTS["api"])
            # 503 is uvicorn's answer when there are too many connections. Whoever ended it then would do the work of the flood
            return "" if said.startswith(("HTTP/1.1 200", "HTTP/1.1 503")) else f"the API answered {said[:40]!r}"
        for door in (port or PORTS["egress"], *([api_port] if api_port else [])):
            if (said := _listens(door)) and not said.startswith("HTTP/1.1 200"):
                return f"the way out answered {said[:40]!r}"
        return ""
    except OSError as e:
        return f"no sign of it ({type(e).__name__})"


def main(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="python -m dexraflow.server.health", description="Does this part of the server still work?")
    arguments(p)
    return run(p.parse_args(argv))


def arguments(p: object) -> None:
    p.add_argument("part", choices=("api", "worker", "egress"))      # type: ignore[attr-defined]
    p.add_argument("--port", type=int)                               # type: ignore[attr-defined]
    p.add_argument("--api-port", type=int, help="the API's door of the way out")      # type: ignore[attr-defined]


def run(a: object) -> int:
    why = check(a.part, a.port, a.api_port)      # type: ignore[attr-defined]
    print(why or "alive", file=sys.stderr if why else sys.stdout)
    return 1 if why else 0


if __name__ == "__main__":
    raise SystemExit(main())
