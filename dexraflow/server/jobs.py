"""Jobs, and the lease with which exactly one worker at a time holds one.

A lease is a short reservation. The worker renews it while it lives. When it does not, the lease ends by the clock of the
database, and the next worker gets the job with a higher number. Every write to the ledger names the number, so whatever the
worker before still does, once it wakes up, is refused.

At most one job of a customer applies plans at a time. So a batch has one worker, and its stop, its limit and its pace are
those of that worker. A job that closes an interrupted plan by hand counts as one too: it needs the same hold on the contact.
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import psycopg2

from ..errors import DexraflowError
from ..recovery.model import digest
from .db import Connection, _name, open_to
from .ledger import LEASE_SECONDS, RENEW_SECONDS, LeaseLost

QUEUED, RUNNING, PAUSED, FINISHED, FAILED, STOPPED = "queued", "running", "waiting", "finished", "failed", "cancelled"
OVER = (FINISHED, FAILED, STOPPED)
INSPECT, PLAN, APPLY, CLOSE, DETECT = "inspect", "plan", "apply", "close", "detect"
CHECK, REVOKE = "check", "revoke"        # open one connection, and withdraw the login of one that was removed. The second cannot be stopped: until it is done, the login is still there
SILENT_SECONDS = 45                      # without an answer from the database. Under the 60 after which nothing is sent
MOST_OPEN = 100                          # jobs of one customer that wait or run, without the look that belongs to each policy
FIELDS = "id, kind, status, request, by_whom, by_person, by_key, created_at, finished_at, stop_asked, result, lease_no, died, request_digest"


def _job(r: tuple) -> dict:
    out = dict(zip(FIELDS.split(", "), r))
    return {**out, "request": json.loads(out["request"]), "result": json.loads(out["result"]) if out["result"] else None}


class Jobs:
    """The jobs of one customer."""

    def __init__(self, connect: Callable[[], Connection]):
        self._c, self._lock = connect(), threading.RLock()

    def close(self) -> None:
        self._c.close()

    def _write(self, *statements: tuple[str, tuple]) -> list:
        """All of them or none, after whoever writes for this customer now."""
        with self._lock:
            try:
                self._c.begin()
                out = [self._c.execute(sql, args) for sql, args in statements]
                rows = [(q.fetchall() if q.description else [], q.rowcount) for q in out]
                self._c.execute("commit")
                return rows
            except BaseException as e:
                self._c.execute("rollback")
                if isinstance(e, psycopg2.Error) and not isinstance(e, psycopg2.errors.UniqueViolation):
                    raise DexraflowError("DX502", f"The server's jobs are not available ({type(e).__name__})", fix="Try again.") from e
                raise

    def add(self, kind: str, request: dict, by: str = "", key: str | None = None, person: int | None = None, api_key: int | None = None, after: float = 0, audit: bool = False) -> tuple[dict, bool]:
        """(the job, whether it is new). The same key with the same request is the same job, however often it is sent. With `audit` it gets its line in the audit
        log together with it: when the same is sent again there is no new job, and so nobody would write the line any more."""
        same, line = digest([kind, request]), f"), line as (insert into audit_log (who, what, about) select by_whom, 'job_' || kind, 'job ' || id from made) select {FIELDS} from made"
        rows, n = self._write((("with made as (" if audit else "") + "insert into jobs (kind, request, by_whom, by_person, by_key, idempotency_key, request_digest, not_before) "
                               "select ?,?,?,?,?,?,?, clock_timestamp() + make_interval(secs => ?::double precision) where (select count(*) from jobs where status in (?,?,?) and (kind <> 'detect' or strpos(idempotency_key, 'event ') = 1)) < ? "
                               f"on conflict (tenant, idempotency_key) do nothing returning {FIELDS}" + (line if audit else ""),
                               (kind, json.dumps(request), by, person, api_key, key, same, after, QUEUED, RUNNING, PAUSED, MOST_OPEN)))[0]
        if n:
            return _job(rows[0]), True
        old = self._one(f"select {FIELDS} from jobs where idempotency_key=?", (key,)) if key else None
        if not old:
            raise DexraflowError("DX401", f"{MOST_OPEN} jobs are waiting already", fix="Wait until some of them are done.", reason="too_many_jobs")
        if old[-1] != same:
            raise DexraflowError("DX602", "This Idempotency-Key was used for another request", fix="Use a new key for a new request.", reason="key_reused")
        return _job(old), False

    def _one(self, sql: str, args: tuple) -> Any:
        with self._lock:
            try:
                return self._c.execute(sql, args).fetchone()
            except psycopg2.Error as e:         # its own words can hold the address of the server
                raise DexraflowError("DX502", f"The server's jobs are not available ({type(e).__name__})", fix="Try again.") from e

    def applying(self) -> bool:
        """Does a worker apply something for this customer now, or close it?"""
        return bool(self._one("select 1 from jobs where kind in (?,?) and status=? and lease_until > clock_timestamp()", (APPLY, CLOSE, RUNNING)))

    def waits(self, kind: str, request: dict) -> int | None:
        """The job that was asked for the same and that nobody took yet."""
        r = self._one("select id from jobs where kind=? and status=? and request=? order by id limit 1", (kind, QUEUED, json.dumps(request)))
        return r[0] if r else None

    def known(self, key: str) -> bool:
        return bool(self._one("select 1 from jobs where idempotency_key=?", (key,)))

    def get(self, job: int) -> dict:
        r = self._one(f"select {FIELDS} from jobs where id=?", (job,))
        if not r:
            raise DexraflowError("DX602", f"There is no job {job}", reason="not_found")
        return _job(r)

    def listed(self, status: str | None, kind: str | None, target: str | None, before: int | None, limit: int) -> list[dict]:
        """The newest first, those with a smaller number than `before`."""
        with self._lock:
            try:
                rows = self._c.execute(f"select {FIELDS} from jobs where (status = ? or ? = '') and (kind = ? or ? = '') and (request::json ->> 'target' = ? or ? = '') and id < ? order by id desc limit ?",
                                       (status or "", status or "", kind or "", kind or "", target or "", target or "", before or 2**62, limit)).fetchall()
            except psycopg2.Error as e:
                raise DexraflowError("DX502", f"The server's jobs are not available ({type(e).__name__})", fix="Try again.") from e
        return [_job(r) for r in rows]

    def last_look(self, version: int) -> dict | None:
        """What the look that belongs to this version of a policy last said."""
        r = self._one("select result from jobs where kind=? and idempotency_key=?", (DETECT, f"look {version}"))
        return {k: v for k, v in json.loads(r[0]).items() if k != "confirmed"} if r and r[0] else None

    def stop(self, job: int, by: str) -> dict:
        """One that waits ends at once, one that runs ends after the lead it is at. One that waits to look at what an interrupted
        write did still looks, and does nothing else: otherwise nobody would know. One whose worker is gone counts as waiting."""
        if self.get(job)["kind"] == REVOKE:
            raise DexraflowError("DX602", "Withdrawing a login cannot be stopped", fix="Connect the service again if it was a mistake.", reason="not_stopped")
        self._write(("update jobs set stop_asked=? where id=? and status in (?,?,?)", (by or "somebody", job, QUEUED, RUNNING, PAUSED)),
                    ("update jobs set status=?, finished_at=clock_timestamp() where id=? and (status=? or status=? and kind<>?)", (STOPPED, job, QUEUED, PAUSED, APPLY)),
                    ("update jobs set status=case when kind=? then ? else ? end, finished_at=case when kind=? then null else clock_timestamp() end where id=? and status=? and lease_until < clock_timestamp()",
                     (APPLY, PAUSED, STOPPED, APPLY, job, RUNNING)))
        return self.get(job)

    # -- the worker's side ----------------------------------------------------------
    def take(self, job: int, worker: str) -> int | None:
        """The number of the new lease, or None when another worker was faster."""
        try:
            rows, _ = self._write(("update jobs set status=?, lease_no=lease_no+1, died=case when status='running' then died+1 else 0 end, worker=?, renewed_at=clock_timestamp(), lease_until=clock_timestamp() + make_interval(secs => ?::double precision) "
                                   "where id=? and (status in (?,?) and not_before <= clock_timestamp() or status=? and lease_until < clock_timestamp()) returning lease_no",
                                   (RUNNING, worker, LEASE_SECONDS, job, QUEUED, PAUSED, RUNNING)))[0]
        except psycopg2.errors.UniqueViolation:     # another job of this customer applies plans now, or looks
            return None
        return int(rows[0][0]) if rows else None

    def renew(self, job: int, number: int) -> str | None:
        """Still here. None when the lease is over, else what `stop` was asked with, or "".
        It does not wait for the customer's other writes: a long one must not cost a worker its job."""
        with self._lock:
            try:
                self._c.begin(wait=False)
                r = self._c.execute("update jobs set renewed_at=clock_timestamp(), lease_until=clock_timestamp() + make_interval(secs => ?::double precision) "
                                    "where id=? and lease_no=? and status=? and lease_until > clock_timestamp() returning stop_asked", (LEASE_SECONDS, job, number, RUNNING)).fetchone()
                self._c.execute("commit")
            except BaseException:
                self._c.execute("rollback")
                raise
        return r[0] if r else None

    def finish(self, job: int, number: int, status: str, result: dict, again_in: float | None = None) -> bool:
        """Give the job back: over, or with `again_in` seconds to be taken up again. False when it was no longer this worker's."""
        over = again_in is None
        _, n = self._write((f"update jobs set status=?, result=?, finished_at={'clock_timestamp()' if over else 'null'}, not_before=clock_timestamp() + make_interval(secs => ?::double precision), lease_until=null "
                            "where id=? and lease_no=? and status=? and lease_until > clock_timestamp()", (status if over else PAUSED, json.dumps(result), again_in or 0, job, number, RUNNING)))[0]
        return bool(n)

    def purge(self, days: int) -> int:
        """Remove what jobs answered, and the words somebody gave, when the job ended more than `days` ago. That a job was there stays."""
        old = "finished_at < clock_timestamp() - make_interval(days => ?) and status not in ('queued', 'waiting', 'running')"
        with self._lock:
            rows = [(json.loads(r[1]), r[0]) for r in self._c.execute(f"select id, request from jobs where {old} and (result is not null or strpos(request, '\"why\"') > 0)", (days,)).fetchall()]
        for request, job in rows:
            request.pop("why", None)
            self._write((f"update jobs set result=null, request=? where id=? and {old}", (json.dumps(request), job, days)))
        return len(rows)

    def busy(self) -> bool:
        """Does a worker that is alive do anything for this customer now?"""
        return bool(self._one("select 1 from jobs where status=? and lease_until > clock_timestamp()", (RUNNING,)))

    def looking(self) -> list[int]:
        """The jobs that read leads now, or soon will. What they store when they end, nobody who forgets a contact can find yet."""
        with self._lock:
            return [r[0] for r in self._c.execute("select id from jobs where kind in (?,?) and status in (?,?,?) or kind=? and status=? order by id", (INSPECT, PLAN, QUEUED, RUNNING, PAUSED, DETECT, RUNNING)).fetchall()]

    def forget(self, contact: str, executions: set[str], targets: set[str]) -> int:
        """The same now, for the jobs that looked at one of these executions, or dealt with one of these plans or batches, and for each whose result names the contact:
        of an execution that was retried since, and in which the lead was right, nothing else knows any more."""
        with self._lock:
            # The database only chooses which results can name them. It cannot open one that holds a NUL, which any form in front of n8n lets through.
            rows = [(json.loads(r[1]), r[0], r[2]) for r in self._c.execute("select id, request, case when strpos(result, ?) > 0 then result end "
                    "from jobs where status not in ('queued', 'waiting', 'running') and kind <> 'detect' and (result is not null or strpos(request, '\"why\"') > 0)", (contact,)).fetchall()]

        def named(result: str) -> bool:
            said = json.loads(result)
            leads = said.get("leads") or [] if isinstance(said, dict) else None
            if not isinstance(leads, list):     # nothing here stores such a thing. The digits are in it, so it goes too
                return True
            return any(isinstance(x, dict) and str(x.get("contact")) == contact for x in leads)
        rows = [(request, job) for request, job, result in rows if request.get("execution") in executions or request.get("target") in targets or result and named(result)]
        for request, job in rows:
            request.pop("why", None)
            self._write(("update jobs set result=null, request=? where id=?", (json.dumps(request), job)))
        return len(rows)


def next_jobs(dsn: str, schema: str = "public") -> list[tuple[int, int]]:
    """(customer, job) that can be taken now, one for each customer, the one who waited longest first."""
    c = open_to(dsn)
    try:
        with c, c.cursor() as q:
            q.execute(f"select tenant, job from {_name(schema)}.next_jobs()")
            return [(int(a), int(b)) for a, b in q.fetchall()]
    finally:
        c.close()


@dataclass
class Lease:
    """Renews a taken job in the background until it is left. `lost` and `stop` are what the worker has to look at."""
    jobs: Jobs                               # a connection of its own: the ledger's is busy while something is written
    job: int
    number: int
    every: float = RENEW_SECONDS
    lost: bool = False
    asked: str = ""
    seen: float = field(default_factory=time.monotonic)      # when the database last said that the job is still held
    _end: threading.Event = field(default_factory=threading.Event)
    _thread: Any = None

    def __enter__(self) -> Lease:
        self._thread = threading.Thread(target=self._go, daemon=True, name=f"lease-{self.job}")
        self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._end.set()
        self._thread.join(timeout=15)

    def _go(self) -> None:
        while not self._end.wait(self.every):
            if self.renew() and self.lost:      # the database said so. After a silence the job can still be this worker's
                return

    def renew(self) -> bool:
        """Did the database answer? Without an answer nobody knows whether somebody asked for a stop."""
        before = time.monotonic()
        try:
            said = self.jobs.renew(self.job, self.number)
        except (psycopg2.Error, DexraflowError):         # the next try may work. If it does not, no further lead is begun
            self.lost = self.lost or time.monotonic() - self.seen > SILENT_SECONDS
            return False
        self.seen = before
        self.lost, self.asked = said is None, said or self.asked
        return True

    def stop(self) -> str:
        """For `Batches.apply`: a reason to end before the next lead, or ""."""
        if self.lost:
            return str(LeaseLost())
        return f"{self.asked} stopped it" if self.asked else ""


def me() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
