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
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .. import approval
from ..errors import DexraflowError
from ..recovery.model import digest
from ..util import parse_ts, utcnow

SENT, CANCELLED, REMOVED = "sent", "cancelled", "approver_removed"
AHEAD = timedelta(minutes=2)             # the clock of the approver's computer may be ahead by this


def _unusable(what: str) -> DexraflowError:
    return DexraflowError("DX502", what, fix="Nothing was written. Approvals cannot be checked until this is repaired.")


class Journal:
    """A file to which lines are only added. In a cloud it is a store in which nothing can be deleted or changed."""

    def __init__(self, path: Path | str, clock: Callable[[], datetime] = utcnow):
        self._path, self._clock, self._lock, self._at = Path(path), clock, threading.Lock(), 0
        self._known: list[dict] = []

    def add(self, what: str, tenant: int, **more: Any) -> None:
        line = json.dumps({"at": self._clock().isoformat(), "what": what, "tenant": tenant, **more}) + "\n"
        try:                                    # it is never made here: a journal that is missing must not look like an empty one
            fd = os.open(self._path, os.O_WRONLY | os.O_APPEND)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                if os.write(fd, line.encode()) != len(line.encode()):
                    raise OSError("cut off")
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as e:
            raise _unusable(f"The journal of approvals cannot be written ({type(e).__name__})") from e

    def entries(self, tenant: int) -> list[dict]:
        with self._lock:
            try:
                with open(self._path, "rb") as f:
                    fcntl.flock(f, fcntl.LOCK_SH)
                    if f.seek(0, os.SEEK_END) < self._at:
                        raise _unusable("The journal of approvals became shorter")
                    f.seek(self._at)
                    new = f.read()
                self._known += [json.loads(line) for line in new.splitlines()]
                self._at += len(new)
            except (OSError, ValueError) as e:
                raise _unusable(f"The journal of approvals cannot be read ({type(e).__name__})") from e
            return [e for e in self._known if e["tenant"] == tenant]


class Approvals:
    """For one customer and one run of a worker. `genuine` is what the engine asks right before each write."""

    def __init__(self, approvers: Path | str, journal: Journal, tenant: int, run: str, clock: Callable[[], datetime] = utcnow):
        self._approvers, self.journal, self.tenant, self.run, self._clock = Path(approvers), journal, tenant, run, clock

    def _keys(self, approver: str) -> list[str]:
        try:                                    # read each time, so that a removal counts at once
            return list(json.loads(self._approvers.read_text(encoding="utf-8")).get(str(self.tenant), {}).get(approver, []))
        except (OSError, ValueError, AttributeError, TypeError) as e:
            raise _unusable(f"The worker's list of approvers cannot be read ({type(e).__name__})") from e

    def genuine(self, plan: dict) -> str:
        """Why this approval does not count, or ""."""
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
        start, end = parse_ts(said["from"]), parse_ts(said["until"])
        if now >= end:
            return "it is over"
        if start > now + AHEAD or end - start > timedelta(minutes=plan["body"]["approval_expiry_minutes"]):
            return "its time is not one that the policy allows"
        if start < parse_ts(plan["created_at"]) - AHEAD:
            return "it is older than the plan"
        if not approval.signed_by(text, proof["signature"], said["approver"], self._keys(said["approver"])):
            return "no approver on the worker's list signed it"
        for e in self.journal.entries(self.tenant):
            if e["what"] == REMOVED and e.get("person") == said["approver"] and parse_ts(e["at"]) >= start - AHEAD:
                return "its approver was removed"
            if e.get("plan") == code and e["what"] == CANCELLED:
                return "it was cancelled"
            if e.get("plan") == code and e["what"] == SENT and e.get("run") != self.run:
                return "it was used before"
        return ""

    def used(self, plan: dict) -> None:
        """Before a request goes out."""
        self.journal.add(SENT, self.tenant, plan=digest(plan["body"]), run=self.run)
