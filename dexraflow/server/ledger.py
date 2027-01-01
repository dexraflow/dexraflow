"""The recovery ledger in PostgreSQL, for one customer, and for one worker when it is to write to services.

Every rule is in `dexraflow/recovery/ledger.py`. Here is only how the database is opened, locked and asked, and what replaces
the process number and the host of a computer: the lease of a job (see `jobs.py`).
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Callable, Iterator

import psycopg2

from ..errors import DexraflowError
from ..recovery import ledger as L
from ..recovery.ledger import Ledger
from ..util import utcnow
from .db import Connection

LEASE_SECONDS, RENEW_SECONDS, FRESH_SECONDS = 180, 30, 60
SEND_SECONDS = 20                        # from the last look at a service until the request to it: the notes in between may not take longer
LEASE_LOST = "lease_lost"
BUSY = "Try again. If this was a job that applies a plan, something may have been written: it is looked at before anything is sent again."


class LeaseLost(DexraflowError):
    """Another worker has this job, or may have it any moment. This one must do nothing more."""

    def __init__(self) -> None:
        super().__init__("DX502", "This worker no longer holds its job", "It did not report in time, so another worker may have taken over.",
                         fix="Nothing to do. The job goes on with another worker, which first looks at what was sent.", reason=LEASE_LOST)


class PostgresLedger(Ledger):
    Failure = psycopg2.Error

    def __init__(self, connect: Callable[[], Connection], clock: Callable[[], datetime] = utcnow, lease: tuple[int, int] | None = None):
        """`lease` is (job, its number). Without one the ledger can be read, and plans can be decided, but nothing can be sent to a service."""
        self.path, self._clock, self._lock, self.lease = "the server", clock, threading.RLock(), lease
        self.line: tuple[str, str, str] | None = None       # (who, what, about) for the audit log, written together with the next approval: of a batch, with the first one that is not refused
        self._ticks, self._fresh_until, self._send_until = time.monotonic, 0.0, None       # by this computer's own running time, which no clock change moves
        try:
            self._c = connect()
        except psycopg2.Error as e:
            raise self._busy(e) from e

    def _busy(self, e: Exception) -> DexraflowError:
        # The database's own words can hold a value of a customer, or the address of the server.
        return DexraflowError("DX502", f"The server's ledger is not available ({type(e).__name__})", fix=BUSY)

    def _read(self, sql: str, args: tuple = ()) -> Any:
        with self._lock:                        # one connection: a read in the middle of another thread's write would end that write's transaction
            return super()._read(sql, args)

    def _begin(self) -> None:
        self._c.begin()
        if self.lease:
            asked = self._ticks()
            try:
                row = self._c.execute("select lease_until > clock_timestamp(), extract(epoch from clock_timestamp() - renewed_at)::double precision from jobs "
                                      "where id=? and lease_no=? and status='running'", self.lease).fetchone()
            except psycopg2.Error:
                self._c.execute("rollback")
                raise
            if not row or not row[0]:
                self._c.execute("rollback")
                raise LeaseLost()
            self._fresh_until = asked + FRESH_SECONDS - row[1]

    def _insert(self, c: Any, sql: str, args: tuple) -> int:
        """With the job and the number of its lease, so that the history shows which worker it was."""
        head, values = sql.split(") values (")
        return int(c.execute(f"{head}, job, lease_no) values ({values[:-1]},?,?) returning id", (*args, *(self.lease or (None, None)))).fetchone()[0])

    def _event(self, c: Any, event: str, plan_id: int | None = None, op_key: str | None = None, **detail: Any) -> None:
        super()._event(c, event, plan_id, op_key, **detail)
        if self.line and event == f"plan_{L.APPROVED}":     # together: whoever approves again finds nothing that waits, and nobody would write the line any more
            c.execute("insert into audit_log (who, what, about) values (?,?,?)", self.line)
            self.line = None

    def people(self, plan_id: int) -> dict[str, str]:
        """Who asked for the plan is what the worker noted. The API may add to the history as well, but not in the name of a job."""
        row = self._read("select detail from recovery_events where plan_id=? and event='plan_created' and job is not null order by id limit 1", (plan_id,)).fetchone()
        asked = json.loads(row[0]).get("by") if row else None
        return {**{k: v for k, v in super().people(plan_id).items() if k != "planned"}, **({"planned": asked} if asked else {})}

    def in_a_row(self) -> int:
        """Of the leads that this job began last: how many, one after the other, did not end well in the run that began them. They failed, or were interrupted, or
        their end could not be noted. From the history, because a run that loses the database, or dies, can note nothing about itself. What a later run only read is no end."""
        well = ("apply_stopped", f"plan_{L.DONE}", f"plan_{L.NOT_NEEDED}")
        rows = self._read("select exists (select 1 from recovery_events e where e.plan_id=b.plan_id and e.job=b.job and e.lease_no=b.lease_no and e.id > b.id and e.event in (?,?,?)) "
                          "from recovery_events b where b.event=? and b.job=? order by b.id desc", (*well, f"plan_{L.APPLYING}", self.lease[0] if self.lease else None)).fetchall()
        return next((n for n, (ended,) in enumerate(rows) if ended), len(rows))

    def _may_send(self) -> bool:
        """A request can arrive late when its worker is frozen in this moment. So nothing is sent long after the last sign of life."""
        return bool(self.lease) and self._ticks() < self._fresh_until

    def _in_time(self) -> bool:
        """The answer of the database can take minutes to arrive. By then another worker may have the job, or a person may have changed the record."""
        return self._may_send() and (self._send_until is None or self._ticks() < self._send_until)

    # A worker whose lease is over gets the answer that a replaced one gets, which the engine knows how to handle.
    def holds(self, held: tuple[int, str]) -> bool:
        try:
            with self._tx() as c:
                return self._held(c, held)
        except LeaseLost:
            return False

    def set_recovery(self, key: str, state: str, verification: str | None = None, reason: str = "", held: tuple[int, str] | None = None) -> bool:
        try:
            done = super().set_recovery(key, state, verification, reason, held)
        except LeaseLost:
            if held is None:
                raise
            return False
        if self._send_until is None:
            return done
        in_time, self._send_until = self._in_time(), None        # the last note before the request goes out
        return done and in_time

    def move(self, plan_id: int, to: str, only_from: tuple[str, ...], *args: Any, held: tuple[int, str] | None = None, **kw: Any) -> bool:
        try:
            return super().move(plan_id, to, only_from, *args, held=held, **kw)
        except LeaseLost:
            if held is None:
                raise
            return False

    def start_attempt(self, op_key: str, plan_id: int, action: str, token: str) -> int | None:
        """Noted, and still in time to send. When it is not, the attempt stays noted as one that may have been sent, and the next worker looks."""
        self._send_until = self._ticks() + SEND_SECONDS
        n = None
        try:
            n = super().start_attempt(op_key, plan_id, action, token)
        except LeaseLost:
            pass
        finally:
            if n is None or not self._in_time():
                n, self._send_until = None, None
        return n

    # -- claims ---------------------------------------------------------------------
    @contextmanager
    def claim(self, record: str, plan_id: int) -> Iterator[str]:
        """Hold a contact for as long as the lease of this job lasts."""
        if not self.lease:
            raise DexraflowError("DX503", "Only a worker with a job can hold a contact", fix="Start a job for it.")
        token = uuid.uuid4().hex
        with self._tx() as c:
            row = c.execute("select k.plan_id, exists (select 1 from jobs j where j.id = k.job and j.lease_no = k.lease_no and j.status = 'running' and j.lease_until > clock_timestamp()) "
                            "from recovery_claims k where k.record=?", (record,)).fetchone()
            if row:
                if row[1]:
                    raise DexraflowError("DX503", f"Another job is applying RP-{row[0]} to the same record", fix="Wait for it to finish. Nothing was written by this job.")
                self._event(c, "claim_taken_over", plan_id, record_plan=row[0])
                c.execute("delete from recovery_claims where record=?", (record,))
            c.execute("insert into recovery_claims (record, plan_id, token, job, lease_no, claimed_at) values (?,?,?,?,?,?)", (record, plan_id, token, *self.lease, self._now()))
        try:
            yield token
        finally:
            try:
                self._release(record, token)
            except LeaseLost:
                pass                            # then the claim counts for nothing any more
