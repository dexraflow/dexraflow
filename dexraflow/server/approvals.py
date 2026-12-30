"""The worker checks every approval itself, and trusts neither the API nor the database for it.

- Who may approve is in the worker's own settings: a file with the public keys of each approver of each customer.
- What was cancelled, and what was used, is noted a second time outside of the database, in a journal that only grows.

So nobody who can change the database, or the API, can approve something, bring back what was cancelled, or use an approval twice.
Somebody who controls the worker itself still can: it holds the keys to the customer's services.
"""
from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator

from .. import approval
from ..errors import DexraflowError
from ..recovery.engine import NotSent
from ..recovery.model import digest
from ..util import parse_ts, utcnow

SENT, CANCELLED, REMOVED = "sent", "cancelled", "approver_removed"
AHEAD = timedelta(minutes=2)             # the clock of the approver's computer may be ahead by this
LOCK_WAIT = 5.0                          # seconds. One process that hangs with the journal in its hands must not hold up all customers


def _unusable(what: str) -> DexraflowError:
    return DexraflowError("DX502", what, fix="Nothing was written. Approvals cannot be checked until this is repaired.")


class Journal:
    """A file to which lines are only added. In a cloud it is a store in which nothing can be deleted or changed."""

    def __init__(self, path: Path | str, clock: Callable[[], datetime] = utcnow):
        self._path, self._clock, self._lock, self._at = Path(path), clock, threading.Lock(), 0
        self._known: list[dict] = []

    @contextmanager
    def _open(self, how: int) -> Iterator[int]:
        """The file, locked against other processes and threads, or an error after some seconds."""
        end = time.monotonic() + LOCK_WAIT
        if not self._lock.acquire(timeout=LOCK_WAIT):
            raise BlockingIOError("locked")
        try:                                    # it is never made here: a journal that is missing must not look like an empty one
            fd = os.open(self._path, os.O_RDWR | os.O_APPEND if how == fcntl.LOCK_EX else os.O_RDONLY)
            try:
                while True:
                    try:
                        fcntl.flock(fd, how | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() > end:
                            raise
                        time.sleep(0.02)
                yield fd
            finally:
                os.close(fd)
        finally:
            self._lock.release()

    def add(self, what: str, tenant: int, unless: Callable[[list[dict]], str] | None = None, **more: Any) -> str:
        """`unless` gets what the journal holds in the very moment of the note, and can say why there must be none. That is the answer."""
        line = json.dumps({"at": self._clock().isoformat(), "what": what, "tenant": tenant, **more}) + "\n"
        try:
            with self._open(fcntl.LOCK_EX) as fd:
                if unless is not None and (why := unless(self._read(fd, tenant))):
                    return why
                size = os.fstat(fd).st_size
                if size and os.pread(fd, 1, size - 1) != b"\n":       # the computer failed in the middle of a line. This one gets its own
                    line = "\n" + line
                try:
                    if os.write(fd, line.encode()) != len(line.encode()):
                        raise OSError("cut off")
                    os.fsync(fd)
                except OSError:
                    os.ftruncate(fd, size)      # half a note must not stay
                    raise
            return ""
        except OSError as e:
            raise _unusable(f"The journal of approvals cannot be written ({type(e).__name__})") from e

    def entries(self, tenant: int) -> list[dict]:
        try:
            with self._open(fcntl.LOCK_SH) as fd:
                return self._read(fd, tenant)
        except OSError as e:
            raise _unusable(f"The journal of approvals cannot be read ({type(e).__name__})") from e

    def _read(self, fd: int, tenant: int) -> list[dict]:
        """What is new since the last time, and with it all that is known about this customer."""
        size = os.fstat(fd).st_size
        if size < self._at:
            raise _unusable("The journal of approvals became shorter")
        new = b""
        while len(new) < size - self._at and (part := os.pread(fd, size - self._at - len(new), self._at + len(new))):
            new += part
        new = new[:new.rfind(b"\n") + 1]        # what has no end yet was cut off, and is read once a line follows it
        try:
            self._known += [e for line in new.split(b"\n") if (e := self._entry(line))]
        except ValueError as e:
            raise _unusable(f"The journal of approvals cannot be read ({type(e).__name__})") from e
        self._at += len(new)
        return [e for e in self._known if e["tenant"] == tenant]

    @staticmethod
    def _entry(line: bytes) -> dict | None:
        """None for a line that was cut off: whoever wrote it was told that it failed. Anything else that cannot be read is an error."""
        if not line.rstrip().endswith(b"}"):
            return None
        e = json.loads(line)
        if not isinstance(e, dict) or not isinstance(e.get("tenant"), int) or not isinstance(e.get("what"), str):
            raise ValueError("not a note")
        return e


def fits(said: dict[str, str], plan: dict, now: datetime) -> str:
    """Why the time in a signed statement does not count for this plan, or "". The API asks it too, so that nobody approves in vain."""
    start, end = parse_ts(said["from"]), parse_ts(said["until"])
    if now >= end:
        return "it is over"
    if start > now + AHEAD or end - start > timedelta(minutes=plan["body"]["approval_expiry_minutes"]):
        return "its time is not one that the policy allows"
    if start < parse_ts(plan["created_at"]) - AHEAD:
        return "it is older than the plan"
    return ""


class Approvals:
    """For one customer and one run of a worker. `genuine` is what the engine asks right before each write.

    `run` must never come twice, also not after the database was restored: it tells the writes of this run from an earlier use."""

    def __init__(self, approvers: Path | str, journal: Journal, tenant: int, run: str, clock: Callable[[], datetime] = utcnow):
        self._approvers, self.journal, self.tenant, self.run, self._clock = Path(approvers), journal, tenant, run, clock
        self._checked: dict[int, tuple[str, dict[str, str]]] = {}      # plan -> the code that was found genuine, and what was signed
        self._used: set[int] = set()

    def _keys(self, approver: str) -> list[str]:
        try:                                    # read each time, so that a removal counts at once
            return list(json.loads(self._approvers.read_text(encoding="utf-8")).get(str(self.tenant), {}).get(approver, []))
        except (OSError, ValueError, AttributeError, TypeError) as e:
            raise _unusable(f"The worker's list of approvers cannot be read ({type(e).__name__})") from e

    def genuine(self, plan: dict) -> str:
        """Why this approval does not count, or ""."""
        self._checked.pop(plan["id"], None)
        code, proof = digest(plan["body"]), plan["approval"].get("proof") or {}      # worked out here, not taken from the row
        text, now = proof.get("statement"), self._clock()
        if not isinstance(text, str) or not isinstance(proof.get("signature"), str):
            return "it is not signed"
        try:
            said = approval.read(text)
        except DexraflowError as e:
            return str(e)
        if said["customer"] != str(self.tenant):
            return "it is for another customer"
        if said["target"] == f"RP-{plan['id']}":
            if said["code"] != code:
                return "it is for another version of the plan"
        else:                                   # a batch: its code covers the code of each plan
            plans = proof.get("plans")
            if not said["target"].startswith("RB-") or not isinstance(plans, list) or digest([int(said["target"][3:]), plans]) != said["code"] or [plan["id"], code] not in plans:
                return "it is for another plan"
        if why := fits(said, plan, now):
            return why
        if not approval.signed_by(text, proof["signature"], said["approver"], self._keys(said["approver"])):
            return "no approver on the worker's list signed it"
        if why := self._withdrawn(self.journal.entries(self.tenant), plan["id"], code, said):
            return why
        self._checked[plan["id"]] = (code, said)
        return ""

    def _withdrawn(self, entries: list[dict], plan_id: int, code: str, said: dict[str, str]) -> str:
        start = parse_ts(said["from"])
        for e in entries:
            if e["what"] == REMOVED and e.get("person") == said["approver"] and parse_ts(e["at"]) >= start - AHEAD:
                return "its approver was removed"
            # By the code, and also by the number: whoever holds the database could show the API another content in the moment of the cancellation.
            if e["what"] == CANCELLED and (e.get("plan") == code or e.get("target") in (f"RP-{plan_id}", said["target"]) and parse_ts(e["at"]) >= start - AHEAD):
                return "it was cancelled"
            if e["what"] == SENT and e.get("plan") == code and e.get("run") != self.run:
                return "it was used before"
        return ""

    def used(self, plan_id: int) -> None:
        """Before a request goes out. It notes the plan that was checked, whatever the database says by now. What was cancelled since
        the check still counts: the journal is looked at once more in the same moment."""
        if plan_id not in self._checked:
            raise _unusable(f"RP-{plan_id} was not checked before it was to be sent")
        code, said = self._checked[plan_id]
        try:
            why = self.journal.add(SENT, self.tenant, lambda known: self._withdrawn(known, plan_id, code, said), plan=code, target=f"RP-{plan_id}", run=self.run)
        except DexraflowError as e:
            raise NotSent(str(e)) from e
        if why:
            raise NotSent(why, over=True)
        self._used.add(plan_id)

    def spent(self, plan_id: int) -> bool:
        return plan_id in self._used
