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

SENT, CANCELLED, REMOVED, BATCH = "sent", "cancelled", "approver_removed", "batch"
TAKEN_BACK = BATCH_TAKEN_BACK, PLAN_TAKEN_BACK = "its batch was cancelled", "it was cancelled"       # why an approval does not count. The plan that the worker closes for it ends with these words
SEVERAL = "several"                      # notes that are one line
SERVER, MARKER, RESTORED = "server", "marker", "restored"      # for customer 0: whose journal this is, how far the database had got, and that it was put back
# What takes something away is noted before it is done. The database can be put back to a moment before it, this cannot.
KEY_OFF, PERSON_OFF, ROLES, FORBIDDEN, RELEASED, DISCONNECTED = "key_off", "person_off", "roles", "forbidden", "released", "disconnected"
POLICY_OFF, PAUSED, FOUR_EYES, FORGOTTEN, CUSTOMER_REMOVED, LISTED = "policy_off", "paused", "four_eyes", "forgotten", "customer_removed", "approver_listed"
STAFF = "staff"                          # for customer 0: what the operator did to the whole server, for which there is no audit log
AHEAD = timedelta(minutes=2)             # the clock of the approver's computer may be ahead by this
LOCK_WAIT = 5.0                          # seconds. One process that hangs with the journal in its hands must not hold up all customers


def _unusable(what: str) -> DexraflowError:
    return DexraflowError("DX502", what, fix="Nothing was written. Approvals cannot be checked until this is repaired.")


def _certainly_not(e: DexraflowError) -> DexraflowError:
    e.nothing_noted = True      # type: ignore[attr-defined]
    return e


def _not_noted(what: str) -> DexraflowError:
    """The same, when it is certain that the note is not there."""
    return _certainly_not(_unusable(what))


def _unknown(what: str) -> DexraflowError:
    """The note can be there."""
    e = DexraflowError("DX502", what, fix="It is not known whether this was noted. Do it again, until it ends without an error.")
    e.maybe_noted = True        # type: ignore[attr-defined]
    return e


def _noted(what: str) -> DexraflowError:
    """The note is there, and the journal cannot be used."""
    return DexraflowError("DX502", what, fix="The note was written, but what it is about may not be done yet. Repair the journal, because no approval can be checked until then. Then do it again.")


class Journal:
    """A file to which lines are only added. In a cloud it is a store in which nothing can be deleted or changed."""

    def __init__(self, path: Path | str, clock: Callable[[], datetime] = utcnow):
        self._path, self._clock, self._lock, self._at = Path(path), clock, threading.Lock(), 0
        self._file, self._end = None, b""       # type: ignore[var-annotated]      # which file was read, and the last of what was read of it
        self._known: dict[int, list[dict]] = {}       # by customer, so that the notes of one do not slow down the others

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
                # Somebody can have put another file in its place while this one was waited for. A note in the old one would be lost.
                if self._which(os.fstat(fd)) != self._which(os.stat(self._path)):
                    raise _unusable("The journal of approvals was replaced")
                yield fd
            finally:
                os.close(fd)
        finally:
            self._lock.release()

    @staticmethod
    def _which(s: os.stat_result) -> tuple[int, int]:
        return s.st_dev, s.st_ino

    def add(self, what: str, tenant: int, unless: Callable[[list[dict]], str] | None = None, **more: Any) -> str:
        """`unless` gets what the journal holds in the very moment of the note, and can say why there must be none. That is the answer."""
        if any(isinstance(v, (dict, list)) and "{" in json.dumps(v) for v in more.values()):      # with a "}" inside, a line that was cut off could end like a whole one
            return self._several(tenant, [{"what": what, **more}], unless)
        return self._add(tenant, {"what": what, "tenant": tenant, **more}, unless)

    def add_all(self, tenant: int, notes: list[dict], unless: Callable[[list[dict]], str] | None = None) -> str:
        """All of them or none, with nothing in between: they are one line."""
        if len(notes) < 2:
            return self.add(tenant=tenant, unless=unless, **notes[0]) if notes else ""
        return self._several(tenant, notes, unless)

    def _several(self, tenant: int, notes: list[dict], unless: Callable[[list[dict]], str] | None) -> str:
        return self._add(tenant, {"what": SEVERAL, "tenant": tenant, "notes": [json.dumps(n) for n in notes]}, unless)

    def tenants(self) -> set[int]:
        """Every customer of whom anything was noted."""
        self.entries(0)
        return set(self._known) - {0}

    def _add(self, tenant: int, note: dict, unless: Callable[[list[dict]], str] | None) -> str:
        line = json.dumps({"at": self._clock().isoformat(), **note})
        wrong = _not_noted
        line = line[:-1].replace("}", "\\u007d") + "}\n"       # so that only a whole line ends with one, whatever a person is called
        try:
            with self._open(fcntl.LOCK_EX) as fd:
                try:
                    known = self._read(fd, tenant)      # always: a file that was put back is noticed, and gets no note that would be lost
                    if unless is not None and (why := unless(known)):
                        return why
                except DexraflowError as e:
                    raise _certainly_not(e)
                size = os.fstat(fd).st_size
                if size and os.pread(fd, 1, size - 1) != b"\n":       # the computer failed in the middle of a line. This one gets its own
                    line = "\n" + line
                wrong = _unknown
                try:
                    if os.write(fd, line.encode()) != len(line.encode()):
                        raise OSError("cut off")
                    os.fsync(fd)
                except OSError:
                    os.ftruncate(fd, size)      # half a note must not stay. A file to which one can only add refuses this
                    wrong = _unusable
                    raise
            return ""
        except OSError as e:
            raise wrong(f"The journal of approvals cannot be written ({type(e).__name__})") from e

    def entries(self, tenant: int) -> list[dict]:
        try:
            with self._open(fcntl.LOCK_SH) as fd:
                return self._read(fd, tenant)
        except OSError as e:
            raise _unusable(f"The journal of approvals cannot be read ({type(e).__name__})") from e

    def _read(self, fd: int, tenant: int) -> list[dict]:
        """What is new since the last time, and with it all that is known about this customer."""
        size, file = os.fstat(fd).st_size, self._which(os.fstat(fd))
        if size < self._at or self._file not in (None, file) or os.pread(fd, len(self._end), self._at - len(self._end)) != self._end:
            raise _unusable("The journal of approvals is not the one that was read before: it became shorter, or was replaced. Every part of the server has to be started again")
        self._file = file
        new = b""
        while len(new) < size - self._at and (part := os.pread(fd, size - self._at - len(new), self._at + len(new))):
            new += part
        new = new[:new.rfind(b"\n") + 1]        # what has no end yet was cut off, and is read once a line follows it
        try:
            read = [e for line in new.split(b"\n") if (e := self._entry(line))]
        except ValueError as e:
            raise _unusable(f"The journal of approvals cannot be read ({type(e).__name__})") from e
        for e in read:
            self._known.setdefault(e["tenant"], []).extend(_each(e))
        self._at += len(new)
        self._end = (self._end + new)[-300:]
        return list(self._known.get(tenant, ()))

    @staticmethod
    def _entry(line: bytes) -> dict | None:
        """None for a line that was cut off: whoever wrote it was told that it failed. Anything else that cannot be read is an error."""
        if not line.rstrip().endswith(b"}"):
            return None
        e = json.loads(line)
        if not isinstance(e, dict) or not isinstance(e.get("tenant"), int) or not isinstance(e.get("what"), str) or not isinstance(e.get("at"), str):
            raise ValueError("not a note")
        if e["what"] == SEVERAL:                # each is a text of its own, so that no line that was cut off ends like a whole one
            e = {**e, "notes": [json.loads(n) for n in e.get("notes") or ()]}
            if not e["notes"] or not all(isinstance(n, dict) and isinstance(n.get("what"), str) for n in e["notes"]):
                raise ValueError("not several notes")
        return e


def _each(e: dict) -> list[dict]:
    """The notes of a line or an object. When it was, and about whom, is said once for all of them."""
    return [{**n, "at": e["at"], "tenant": e["tenant"]} for n in e["notes"]] if "notes" in e else [e]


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


def noted(entries: list[dict], target: str, plans: list[dict]) -> bool:
    """Did the worker note that this batch has exactly these plans? If not, somebody may have changed what the database shows of it."""
    these = {p["id"]: None if p["body"].get("purged") else digest(p["body"]) for p in plans}         # of one whose values were taken out, only the number is left
    for e in entries:
        if e["what"] == BATCH and e.get("target") == target:
            then = dict(zip(e.get("numbers", ()), e.get("plans", ())))
            if then.keys() == these.keys() and all(code in (None, then[n]) for n, code in these.items()):
                return True
    return False


def removed_lately(entries: list[dict], person: str, start: datetime) -> bool:
    """Was the role of an approver taken from this person so shortly before `start` that the worker would not count it?"""
    return any(e["what"] == REMOVED and e.get("person") == person and parse_ts(e["at"]) >= start - AHEAD for e in entries)


class Approvals:
    """For one customer and one run of a worker. `genuine` is what the engine asks right before each write.

    `run` must never come twice, also not after the database was restored: it tells the writes of this run from an earlier use."""

    def __init__(self, approvers: Any, journal: Any, tenant: int, run: str, clock: Callable[[], datetime] = utcnow, server: tuple[str, str] = ("", "")):
        """`server` is its number and environment, from the worker's own settings. Without them no approval counts."""
        self._approvers, self.journal, self.tenant, self.run, self._clock = Path(approvers) if isinstance(approvers, str) else approvers, journal, tenant, run, clock
        self._server = server
        self._checked: dict[int, tuple[str, dict[str, str], list[str]]] = {}      # plan -> the code that was found genuine, what was signed, and the keys that counted
        self._used: set[int] = set()
        self._over_with: list[str] = []          # the codes of the plans that this run has sent something for. The last one is the one it is at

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
        if (said["server"], said["environment"]) != self._server:
            return "it is for another server"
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
        if parse_ts(plan["approval"]["expires_at"]) > parse_ts(said["until"]):
            return "the database says that it ends later than what was signed"
        keys = self._keys(said["approver"])
        if not approval.signed_by(text, proof["signature"], said["approver"], keys):
            return "no approver on the worker's list signed it"
        if why := self._withdrawn(self.journal.entries(self.tenant), plan["id"], code, said):
            return why
        self._checked[plan["id"]] = (code, said, keys)
        return ""

    def batch(self, target: str, plans: list[dict]) -> None:
        """Which plans belong to a batch, noted when they were made. So a cancelled batch covers all of them, whatever the database
        says in the moment of the cancellation."""
        codes, numbers = [digest(p["body"]) for p in plans], [p["id"] for p in plans]
        self.journal.add(BATCH, self.tenant, lambda known: "it is noted" if noted(known, target, plans) else "", target=target, plans=codes, numbers=numbers)

    def _withdrawn(self, entries: list[dict], plan_id: int, code: str, said: dict[str, str]) -> str:
        start, batches = parse_ts(said["from"]), set()
        for e in entries:
            if e["what"] == BATCH and code in e.get("plans", ()):
                batches.add(e.get("target"))
            elif e["what"] == CANCELLED and e.get("target") in batches:         # in this order: a number can come back after the database was restored
                return BATCH_TAKEN_BACK
            if e["what"] == REMOVED and e.get("person") == said["approver"] and parse_ts(e["at"]) >= start - AHEAD:
                return "its approver was removed"
            # By the code, and also by the number: whoever holds the database could show the API another content in the moment of the cancellation.
            if e["what"] == CANCELLED and (e.get("plan") == code or e.get("target") in (f"RP-{plan_id}", said["target"]) and parse_ts(e["at"]) >= start - AHEAD):
                return PLAN_TAKEN_BACK
            if e["what"] == SENT and e.get("plan") == code and e.get("run") != self.run:
                return "it was used before"
        return ""

    def used(self, plan_id: int) -> None:
        """Before a request goes out. It notes the plan that was checked, whatever the database says by now. What was cancelled since
        the check still counts: the journal is looked at once more in the same moment."""
        if plan_id not in self._checked:
            raise _unusable(f"RP-{plan_id} was not checked before it was to be sent")
        code = self._checked[plan_id][0]
        try:
            why = self.journal.add(SENT, self.tenant, lambda known: self._over(known, plan_id), plan=code, target=f"RP-{plan_id}", run=self.run)
        except DexraflowError as e:
            raise NotSent(str(e), again=getattr(e, "nothing_noted", False)) from e
        if why:
            raise NotSent(why, over=True)
        self._used.add(plan_id)
        if code not in self._over_with:
            self._over_with.append(code)

    def _over(self, known: list[dict], plan_id: int) -> str:
        """What can have changed since the check. By the time that was signed, and not by the one in the database."""
        code, said, keys = self._checked[plan_id]
        if self._clock() >= parse_ts(said["until"]):
            return "it is over"
        if code in self._over_with[:-1]:         # a run does its plans one after the other. One that comes back was put there by somebody
            return "it was used before"
        if not set(keys) <= set(self._keys(said["approver"])):
            return "its approver was taken off the worker's list"
        return self._withdrawn(known, plan_id, code, said)

    def still(self, plan_id: int) -> str:
        """In the last moment, when all notes are made: why it does not count any more, or ""."""
        return self._over(self.journal.entries(self.tenant), plan_id)

    def spent(self, plan_id: int) -> bool:
        return plan_id in self._used
