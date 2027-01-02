"""The recovery ledger: operations, plans, attempts, claims and an append-only event log.

It lives in the same SQLite file as the rest of Dexraflow, in tables of its own, created when
missing (the project's convention). An attempt is committed before its request is sent, so a
crash leaves a trace, and a claim is taken in an immediate transaction, so two workers never
correct one record at the same time.

A server keeps the same tables in PostgreSQL (`dexraflow/server/ledger.py`). It takes over everything here but the
few methods that say how the database is opened, locked and asked, so that there is one set of rules, not two.
So the SQL in this file must be such that both databases understand it.
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from ..errors import DexraflowError
from ..lock import _alive
from ..util import parse_ts, utcnow
from .model import APPROVED as OP_APPROVED
from .model import AWAITING, ENROLL, HELD, INCOMPLETE, MESSAGE, NONE, NOT_DUE, RECOVERED, REPORTED_SUCCESS, TASK, UNCOVERED, Finding, digest, target_of, words_of

# plan status
WAITING, APPROVED, REJECTED, CANCELLED, EXPIRED, INVALIDATED = "awaiting_approval", "approved", "rejected", "cancelled", "expired", "invalidated"
APPLYING, DONE, NOT_NEEDED, FAILED, UNRESOLVED = "applying", "recovered", "not_needed", "failed", "unresolved"
OPEN = (WAITING, APPROVED)
CLAIM_HOURS = 2
SELF = uuid.uuid4().hex          # this process: a container that starts again has the host name and the process id of the one before
PLAN_HOURS = 24                # a proposal nobody approved goes stale
LAPSED, REPLACED = "nobody approved it within a day", "a newer plan replaced it"
SCHEMA = 1
BUSY = "Check DEXRAFLOW_DB, and close what else uses it. If this was `apply`, something may have been written: run the same `apply` again. It looks first, and only reads what was sent."

# attempt results
INTENT, ACCEPTED, NOT_APPLIED, UNCERTAIN = "sent", "accepted", "not_applied", "uncertain"
NEVER_LEFT = "no request"         # as the reference of an attempt that was noted, and then not sent. It does not count as one
TELLING, TOLD, NOT_TOLD = "waiting_telling", "waiting_told", "waiting_not_told"         # the channel hears that plans wait
PORTION = 100                    # rows that a purge changes before it lets others write
TELLING_MINUTES = 10             # after that, whoever wanted to send it is gone
OUTCOMES = "outcomes_noted"      # of a plan that is not over. When it ends, they are in the event of its end
SEEN = {TASK: "task_seen", ENROLL: "enrollment_seen", MESSAGE: "message_seen"}


Words = str | tuple[str, ...]


def _each(words: Words) -> tuple[str, ...]:
    return (words,) if isinstance(words, str) else words


def _writes(body: dict) -> list:
    """What a plan would write, and on what condition, without the words that explain it. For what is looked up in another tool
    the words stay: they say what was seen there, and `apply` refuses a plan that no longer matches them."""
    return [{k: v for k, v in body["policy"].items() if k != "path"}, {k: v for k, v in body["workflow"].items() if k != "status"}, body["record"], body["preconditions"], body.get("channel"), body.get("outreach"),
            [[a.get(k) for k in ("key", "kind", "expected", "changes", "task_owner", "owner_before")] + [a["explanation"] if a["kind"] in HELD else ""] for a in body["actions"]],
            [[x["kind"], x["field"], x["because"]] for x in body.get("left_out", [])], [a.get("only_when") for a in body["actions"]], body.get("not_due")]


def _named(body: dict) -> list:
    """What a plan says about steps that the policy does not cover: those that failed, and those that a message or an enrollment should have waited for.
    Whoever decides has to read it in the plan, and it does not change for a run that is over: only an older version did not say it."""
    return [body.get("failed_elsewhere"), [[x for x in a["evidence"] if x.endswith(UNCOVERED)] for a in body["actions"]]]


@dataclass
class Decisions:
    """What people decided: about which operations, and about which changes, so that it holds after a policy was renamed too."""
    keys: set[str]
    changes: set[tuple[str, str, str | None, str]]             # (execution, kind, step, lead)

    def about(self, actions: Iterable[tuple[str, str, str, str]], executions: set[str]) -> bool:
        """Is one of these (key, kind, step, lead) decided for one of these executions?"""
        return any(key in self.keys or any((e, kind, s, item) in self.changes for e in executions for s in (step, None)) for key, kind, step, item in actions)


class Ledger:
    Failure: Any = sqlite3.Error        # what the database's own errors are

    def __init__(self, path: Path | str, clock: Callable[[], datetime] = utcnow):
        self.path, self._clock, self._lock = str(path), clock, threading.RLock()
        self._c: Any = None
        try:
            if self.path != ":memory:" and not Path(self.path).exists():      # it will hold contact values: for this user only
                os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        except OSError:
            pass                                # sqlite says what is wrong with the path
        try:
            self._c = sqlite3.connect(self.path, check_same_thread=False, timeout=10, isolation_level=None)
            self._c.executescript("""
                create table if not exists recovery_meta (key text primary key, value text not null);
                create table if not exists recovery_operations (
                  key text primary key, execution_state text not null, verification_state text not null,
                  recovery_state text not null, updated_at text not null, data text not null);
                create table if not exists recovery_plans (
                  id integer primary key, status text not null, digest text not null, same_as text not null,
                  created_at text not null, updated_at text not null, data text not null, approval text, result text);
                create table if not exists recovery_attempts (
                  id integer primary key autoincrement, op_key text not null, plan_id integer not null, action text not null,
                  started_at text not null, finished_at text, result text not null, reference text);
                create table if not exists recovery_claims (
                  record text primary key, plan_id integer not null, token text not null, pid integer not null,
                  host text not null, claimed_at text not null);
                create table if not exists recovery_batches (
                  id integer primary key, created_at text not null, digest text not null, data text not null);
                create table if not exists recovery_events (
                  id integer primary key autoincrement, at text not null, plan_id integer, op_key text, event text not null, detail text not null);
            """)
            self._c.execute("insert or ignore into recovery_meta values ('schema', ?)", (str(SCHEMA),))
            found = int(self._c.execute("select value from recovery_meta where key='schema'").fetchone()[0])
        except sqlite3.Error as e:
            raise DexraflowError("DX502", f"The recovery ledger in {self.path} could not be opened ({e})") from e
        if found > SCHEMA:
            raise DexraflowError("DX502", f"The recovery ledger in {self.path} was written by a newer Dexraflow",
                                 fix="Upgrade Dexraflow, or use another DEXRAFLOW_DB.")

    def close(self) -> None:
        self._c.close()

    def _begin(self) -> None:
        self._c.execute("begin immediate")

    def _insert(self, c: Any, sql: str, args: tuple) -> int:
        """Add one row to a table that counts its own numbers, and return the number."""
        return int(c.execute(sql, args).lastrowid or 0)

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        with self._lock:
            try:
                self._begin()
            except self.Failure as e:
                raise self._busy(e) from e
            try:
                yield self._c
            except BaseException as e:
                if self._c.in_transaction:      # on a full disk sqlite has ended it by itself
                    self._c.execute("rollback")
                if isinstance(e, self.Failure):
                    raise self._busy(e) from e
                raise
            try:
                self._c.execute("commit")
            except self.Failure as e:           # a program that reads it can let a transaction begin and not end
                if self._c.in_transaction:
                    self._c.execute("rollback")
                raise self._busy(e) from e

    def _busy(self, e: Exception) -> DexraflowError:
        return DexraflowError("DX502", f"The recovery ledger in {self.path} is not available ({e})", fix=BUSY)

    def _read(self, sql: str, args: tuple = ()) -> Any:
        """A program that holds the file for itself alone, such as a VACUUM, stops reads too."""
        try:
            return self._c.execute(sql, args)
        except self.Failure as e:
            raise self._busy(e) from e

    def now(self) -> datetime:
        return self._clock()

    def _now(self) -> str:
        return self._clock().isoformat()

    def _event(self, c: Any, event: str, plan_id: int | None = None, op_key: str | None = None, **detail: Any) -> None:
        self._note(c, event, plan_id, op_key, **detail)

    def _note(self, c: Any, event: str, plan_id: int | None = None, op_key: str | None = None, **detail: Any) -> int:
        return self._insert(c, "insert into recovery_events (at, plan_id, op_key, event, detail) values (?,?,?,?,?)",
                            (self._now(), plan_id, op_key, event, json.dumps(detail, default=str)))

    def event(self, event: str, plan_id: int | None = None, op_key: str | None = None, **detail: Any) -> None:
        with self._tx() as c:
            self._event(c, event, plan_id, op_key, **detail)

    def events(self, plan_id: int | None = None, limit: int | None = None) -> list[dict]:
        where, args = ("where plan_id=?", (plan_id,)) if plan_id is not None else ("", ())
        last, more = ("limit ?", (limit,)) if limit is not None else ("", ())
        rows = self._read(f"select id, at, plan_id, op_key, event, detail from recovery_events {where} order by id desc {last}", (*args, *more)).fetchall()
        return [{"id": r[0], "at": r[1], "plan": r[2], "operation": r[3], "event": r[4], **json.loads(r[5])} for r in reversed(rows)]

    def events_named(self, event: str) -> list[dict]:
        rows = self._read("select at, detail from recovery_events where event=? order by id", (event,)).fetchall()
        return [{**json.loads(r[1]), "at": r[0]} for r in rows]

    def unclear(self) -> dict[str, list]:
        """For each execution the leads that could not be told apart at the last look: [position, why]."""
        last = {e["execution"]: e["leads"] for e in self.events_named("leads_unclear")}
        return {k: v for k, v in last.items() if v}

    def note_unclear(self, execution_id: str, leads: list[tuple[int, str]]) -> None:
        now = [list(x) for x in leads]
        if self.unclear().get(execution_id, []) != now:
            self.event("leads_unclear", execution=execution_id, leads=now)

    # -- operations ---------------------------------------------------------------
    def record(self, f: Finding, **identity: Any) -> dict:
        """Keep what was found. What Dexraflow already did about it is never set back, and an
        execution never replaces what was found about a later retry of it."""
        with self._tx() as c:
            old = c.execute("select recovery_state, verification_state, data from recovery_operations where key=?", (f.key,)).fetchone()
            state = old[0] if old else NONE
            was = json.loads(old[2]) if old else {}
            f.recovery = state
            if was.get("execution_started") and was["execution_started"] > (identity.get("execution_started") or ""):
                return {"recovery": state}
            identity = {**identity, "object_id": identity.get("object_id") or was.get("object_id")}      # one failed read does not make it unknown
            data = {**identity, "kind": f.kind, "step": f.step, "reason": f.reason, "failure_class": f.failure_class or (None if f.verification == NOT_DUE else was.get("failure_class")),
                    "silent": f.failure_class if f.verification == INCOMPLETE and f.execution_state == REPORTED_SUCCESS else was.get("silent"), "expected": f.expected,
                    "observed": {x.field: x.before for x in f.changes}, "evidence": f.evidence, "first_seen": was.get("first_seen") or self._now()}
            row = (f.execution_state, f.verification, state, self._now(), json.dumps(data, default=str), f.key)
            if old:
                c.execute("update recovery_operations set execution_state=?, verification_state=?, recovery_state=?, updated_at=?, data=? where key=?", row)
            else:
                c.execute("insert into recovery_operations (execution_state, verification_state, recovery_state, updated_at, data, key) values (?,?,?,?,?,?)", row)
            if not old or old[1] != f.verification:
                self._event(c, "observed", None, f.key, verification=f.verification, execution=f.execution_state)
        return {"recovery": state}

    def operation(self, key: str) -> dict | None:
        r = self._read("select key, execution_state, verification_state, recovery_state, updated_at, data from recovery_operations where key=?", (key,)).fetchone()
        return self._op(r) if r else None

    @staticmethod
    def _op(r: tuple) -> dict:
        return {**json.loads(r[5]), "key": r[0], "execution": r[1], "verification": r[2], "recovery": r[3], "updated_at": r[4]}

    def operations(self, kind: str = "") -> list[dict]:
        return [self._op(r) for r in self._read(
            "select key, execution_state, verification_state, recovery_state, updated_at, data from recovery_operations "
            "where instr(data, ?) > 0 order by updated_at desc, key", (json.dumps({"kind": kind})[1:-1] if kind else "{",))]

    @staticmethod
    def _held(c: Any, held: tuple[int, str] | None, status: tuple[str, ...] = (APPLYING,)) -> bool:
        """Does this worker still hold the record, and is its plan still in that state? One that was
        suspended for hours can have been replaced, and must not touch what came after it."""
        return held is None or bool(c.execute(f"select 1 from recovery_plans p, recovery_claims k where p.id=? and k.token=? and p.status in ({','.join('?' * len(status))})",
                                              (*held, *status)).fetchone())

    def holds(self, held: tuple[int, str]) -> bool:
        try:
            return self._held(self._c, held)
        except self.Failure as e:
            raise self._busy(e) from e

    def set_recovery(self, key: str, state: str, verification: str | None = None, reason: str = "", held: tuple[int, str] | None = None) -> bool:
        with self._tx() as c:
            if not self._held(c, held):
                return False
            row = c.execute("select data from recovery_operations where key=?", (key,)).fetchone()
            if reason and row:                  # the reason from before the write is no longer true
                c.execute("update recovery_operations set data=? where key=?", (json.dumps({**json.loads(row[0]), "reason": reason}), key))
            c.execute("update recovery_operations set recovery_state=?, verification_state=coalesce(?, verification_state), updated_at=? where key=?",
                      (state, verification, self._now(), key))
        return True

    # -- plans --------------------------------------------------------------------
    def add_plan(self, body: dict, by: str = "", looked_at: datetime | None = None, usable: Callable[[dict], bool] = lambda meant: True) -> tuple[dict, bool]:
        """(the plan, whether it is new). The same proposal is stored once. An older open plan
        for one of the same operations is withdrawn: only one can be approved.

        With `looked_at`, no person asked for this plan. Then it gives way (DX503): to what a person decided, and to a plan made
        after that moment. An open plan that would write the same stays as it is, also when it is explained in other words,
        unless it does not name a failed step that is known now."""
        # The execution's status was not part of a plan before: an approval from then still counts.
        proposal = {**body, "workflow": {k: v for k, v in body["workflow"].items() if k != "status"}}
        same, keys = digest(proposal), {a["key"] for a in body["actions"]}
        about = " or ".join(["instr(data, ?) > 0"] * len(keys))          # found by the database: a batch has many open plans
        replaced: list[int] = []
        with self._tx() as c:
            if any(c.execute("select 1 from recovery_operations where key=? and recovery_state=?", (k, RECOVERED)).fetchone() for k in keys):
                raise DexraflowError("DX503", "Another command recovered this while the proposal was being made",
                                     fix="Run `dexraflow recovery plan` again to see the current state.")
            if looked_at and self.decisions(body["workflow"]["id"], since=looked_at).about([(a["key"], a["kind"], a["step"], body["workflow"].get("item", "")) for a in body["actions"]], {body["workflow"]["execution_id"]}):
                raise DexraflowError("DX503", "A person has decided about this already", fix="Ask for another plan with `dexraflow recovery plan`.")
            for (pid, status, same_as, data, approval, made) in c.execute(f"select id, status, same_as, data, approval, created_at from recovery_plans where status in (?,?,?) and ({about}) order by id",
                                                                               (WAITING, APPROVED, APPLYING, *keys)).fetchall():
                if not keys & {a["key"] for a in json.loads(data)["actions"]}:
                    continue
                if status == APPLYING:
                    raise DexraflowError("DX503", f"RP-{pid} is being applied to the same record",
                                         fix=f"Wait for it, or run `dexraflow recovery apply RP-{pid}` to have an interrupted one checked.")
                try:
                    until = parse_ts(json.loads(approval)["expires_at"]) if approval else parse_ts(made) + timedelta(hours=PLAN_HOURS)
                except (TypeError, KeyError, ValueError, OverflowError, OSError):
                    until = None                    # an approval that cannot be read counts for nothing
                old = json.loads(data)
                if until and self._clock() < until and (same_as == same or looked_at and _writes(old) == _writes(body) and _named(old) == _named(body) and (old["policy"] == body["policy"] or usable(old["policy"]))):
                    return self.plan(pid), False
                if looked_at and looked_at < parse_ts(made) <= self._clock():
                    raise DexraflowError("DX503", f"RP-{pid} was made in the meantime", fix="Look at that one.")
                c.execute("update recovery_plans set status=?, updated_at=?, result=? where id=?",
                          (INVALIDATED, self._now(), REPLACED, pid))
                self._event(c, "plan_invalidated", pid, why=REPLACED)
                replaced.append(pid)
                self._reset(c, data)
            pid = max(1000, c.execute("select coalesce(max(id), 0) from recovery_plans").fetchone()[0]) + 1
            full = {**body, "id": pid, "created_at": self._now()}
            c.execute("insert into recovery_plans values (?,?,?,?,?,?,?,null,null)",
                      (pid, WAITING, digest(full), same, full["created_at"], full["created_at"], json.dumps(full)))
            for k in keys:
                c.execute("update recovery_operations set recovery_state=?, updated_at=? where key=?", (AWAITING, self._now(), k))
            self._event(c, "plan_created", pid, digest=digest(full), actions=[a["kind"] for a in body["actions"]], **({"by": by[:100]} if by else {}), **({"replaces": replaced} if replaced else {}))
        return self.plan(pid), True

    @staticmethod
    def _reset(c: Any, data: str) -> None:
        """The operations of a plan that is over no longer wait for a decision."""
        for a in json.loads(data)["actions"]:
            c.execute("update recovery_operations set recovery_state=? where key=? and recovery_state in (?,?)", (NONE, a["key"], AWAITING, OP_APPROVED))

    def plan(self, plan_id: int) -> dict:
        r = self._read("select id, status, digest, created_at, updated_at, data, approval, result from recovery_plans where id=?", (plan_id,)).fetchone()
        if not r:
            raise DexraflowError("DX602", f"There is no recovery plan RP-{plan_id}", fix="List the plans with `dexraflow recovery status`.")
        return {"id": r[0], "status": r[1], "digest": r[2], "created_at": r[3], "updated_at": r[4], "body": json.loads(r[5]),
                "approval": json.loads(r[6]) if r[6] else None, "result": r[7]}

    def decisions(self, workflow: str, since: datetime | None = None) -> Decisions:
        """What people decided about this workflow, whatever became of it. A plan that only ran out or was replaced, without an
        approval, does not count. With `since` only what was changed from then on."""
        rows = self._read("select data from recovery_plans where (status not in (?,?,?) or approval is not null) and updated_at >= ? and instr(data, ?) > 0",
                          (WAITING, EXPIRED, INVALIDATED, since.isoformat() if since else "", json.dumps(workflow))).fetchall()
        out = Decisions(set(), set())
        for body in (json.loads(r[0]) for r in rows):
            about = body["workflow"]
            out.keys.update(a["key"] for a in body["actions"])
            if about["id"] == workflow:                 # a purged plan does not know the step any more
                out.changes.update((about["execution_id"], a["kind"], a.get("step"), about.get("item", "")) for a in body["actions"])
        return out

    def waiting(self, workflow: str, policy: str) -> list[dict]:
        """The plans that a person can still decide about."""
        oldest = (self._clock() - timedelta(hours=PLAN_HOURS)).isoformat()
        rows = self._read("select id from recovery_plans where status=? and created_at > ? and instr(data, ?) > 0 order by id", (WAITING, oldest, json.dumps(workflow))).fetchall()
        return [p for p in (self.plan(r[0]) for r in rows) if (p["body"]["workflow"]["id"], p["body"]["policy"]["name"]) == (workflow, policy)]

    def start_telling(self, plans: list[int]) -> int | None:
        """Take over telling a person that these plans wait. None when somebody was told about all of them, or is being told now."""
        with self._tx() as c:
            recent = (self._clock() - timedelta(minutes=TELLING_MINUTES)).isoformat()
            rows = c.execute("select plan_id, detail from recovery_events where event=? or event=? and at > ? and at <= ?", (TOLD, TELLING, recent, self._now())).fetchall()
            heard: set[int] = set()
            for pid, detail in rows:
                d = json.loads(detail)              # without "plans": noted by a development version
                old = c.execute("select data from recovery_batches where id=?", (d.get("batch"),)).fetchone() if "plans" not in d else None
                heard.update(d.get("plans") or (json.loads(old[0])["plans"] if old else [pid]))
            if set(plans) <= heard:
                return None
            return self._note(c, TELLING, plans=plans)

    def end_telling(self, event_id: int, sent: bool) -> None:
        with self._tx() as c:
            c.execute("update recovery_events set event=? where id=?", (TOLD if sent else NOT_TOLD, event_id))

    def outcomes(self, plan_id: int) -> dict[str, str]:
        """How each change of this plan ended, by the key of its operation, also after a later plan did it over. {} when it
        was never applied, or was applied by an older version."""
        return next((e["outcomes"] for e in reversed(self.events(plan_id)) if "outcomes" in e), {})

    def people(self, plan_id: int) -> dict[str, str]:
        """Who asked for the plan, decided and applied it, as far as it was noted."""
        names = {"plan_created": "planned", "plan_approved": "approved", f"plan_{REJECTED}": "rejected", f"plan_{CANCELLED}": "cancelled", f"plan_{APPLYING}": "applied"}
        events = [e for e in self.events(plan_id) if e["event"] in names]
        first = next((e for e in events if e["event"] == "plan_created"), None)          # it is made once. Of the others the last one counts
        return {k: v for k, v in {names[e["event"]]: e.get("by") for e in events if e["event"] != "plan_created" or e is first}.items() if v}

    def plans(self, status: str | None = None, before: int | None = None, limit: int | None = None, approved: bool = False) -> list[dict]:
        """The newest first. With `limit` only so many, of those with a smaller number than `before`. With `approved` those that somebody approved at some time."""
        rows = self._read("select id from recovery_plans where (status = ? or ? = '') and id < ?" + (" and approval is not null" if approved else "") + " order by id desc limit ?", (status or "", status or "", before or 2**62, limit or 2**31)).fetchall()
        return [self.plan(r[0]) for r in rows]

    def move(self, plan_id: int, to: str, only_from: tuple[str, ...], result: str | None = None, approval: dict | None = None,
             event: str = "", held: tuple[int, str] | None = None, operations: str = "", **detail: Any) -> bool:
        """Change a plan's status, but only from one of the given ones. False when another
        process was first. `operations` is the new state of what it was to do, but for what is recovered."""
        with self._tx() as c:
            if not self._held(c, held, only_from):
                return False
            n = c.execute(f"update recovery_plans set status=?, updated_at=?, result=coalesce(?, result), approval=coalesce(?, approval) "
                          f"where id=? and status in ({','.join('?' * len(only_from))})",
                          (to, self._now(), result, json.dumps(approval) if approval else None, plan_id, *only_from)).rowcount
            if n and operations:                # together: between two steps another command can apply the plan
                for a in json.loads(c.execute("select data from recovery_plans where id=?", (plan_id,)).fetchone()[0])["actions"]:
                    c.execute("update recovery_operations set recovery_state=?, updated_at=? where key=? and recovery_state != ?", (operations, self._now(), a["key"], RECOVERED))
            if n:
                self._event(c, event or f"plan_{to}", plan_id, **({"why": result} if result else {}), **detail)
        return bool(n)

    # -- batches ------------------------------------------------------------------
    def add_batch(self, data: dict) -> tuple[dict, bool]:
        """The plans made together for the leads of one execution, and whether that is new. What becomes of them is in the plans."""
        with self._tx() as c:
            found = c.execute("select id, data from recovery_batches order by id desc").fetchall()
            for bid, old in found:
                old = json.loads(old)
                if (old["execution"], old["plans"]) == (data["execution"], data["plans"]):
                    c.execute("update recovery_batches set data=? where id=?", (json.dumps(data), bid))
                    return {**data, "id": bid}, False
            bid = max([x[0] for x in found], default=0) + 1
            c.execute("insert into recovery_batches values (?,?,?,?)", (bid, self._now(), digest(data["plans"]), json.dumps(data)))
            self._event(c, "batch_planned", batch=bid, plans=len(data["plans"]), leads=data["leads"])
        return {**data, "id": bid}, True

    def batch(self, batch_id: int) -> dict:
        r = self._read("select id, created_at, data from recovery_batches where id=?", (batch_id,)).fetchone()
        if not r:
            raise DexraflowError("DX602", f"There is no batch RB-{batch_id}", fix="List them with `dexraflow recovery status`.")
        return {**json.loads(r[2]), "id": r[0], "created_at": r[1]}

    def batches(self) -> list[dict]:
        return [self.batch(r[0]) for r in self._read("select id from recovery_batches order by id desc").fetchall()]

    # -- tasks and messages that were there ---------------------------------------
    def saw(self, op_key: str, words: Words, kind: str = TASK) -> None:
        """This task, message or enrollment was there, and nothing says Dexraflow made it. An event, because events outlive a purge."""
        new = [x for x in _each(words) if not self.seen(op_key, x)]
        if new and not any(a["result"] != NOT_APPLIED for a in self.attempts(op_key)):
            self.event(SEEN[kind], op_key=op_key, subject=digest([new[0]]), **{"also": digest([x]) for x in new[1:]})

    def seen(self, op_key: str, words: Words, chain: tuple[str, str, str, str, set[str], str] | None = None) -> bool:
        """Under any of its `words`. With `chain` (kind, step, account, workflow, executions, lead) also under the key of a renamed policy."""
        return any(self._seen(op_key, digest([x]), chain) for x in _each(words))

    def _seen(self, op_key: str, subject: str, chain: tuple[str, str, str, str, set[str], str] | None) -> bool:
        rows = self._read("select op_key, detail from recovery_events where event in (?,?,?) and instr(detail, ?) > 0", (*SEEN.values(), subject)).fetchall()
        for key, detail in rows:
            if subject in (json.loads(detail).get(x) for x in ("subject", "also")):
                o = {} if key == op_key or not chain else self.operation(key) or {}
                if key == op_key or chain and (o.get("kind"), o.get("step")) == chain[:2] and self._same_chain(o, *chain[2:]):
                    return True
        return False

    def enrolled(self, account: str, object_id: str, email: str, campaign: str) -> bool:
        """Was this person in this campaign at an earlier look, or may Dexraflow have added them, whichever execution that
        was about? The address counts too, for a contact that was deleted and made again. After a purge only the id is left."""
        for o in self.operations(ENROLL):
            if (o.get("kind"), o.get("account")) != (ENROLL, account) or \
                    str(o.get("object_id")) != str(object_id) and str((o.get("expected") or {}).get("email", "")).casefold() != email.casefold():
                continue
            if self.seen(o["key"], campaign) or any(self._campaign(x["plan"], o["key"]) in ("", campaign) for x in self.attempts(o["key"]) if x["result"] != NOT_APPLIED):
                return True
        return False

    def _campaign(self, plan_id: int, op_key: str) -> str:
        """The campaign an attempt was for. "" when a purge by an older version removed it."""
        r = self._read("select data from recovery_plans where id=?", (plan_id,)).fetchone()
        a = next((a for a in (json.loads(r[0])["actions"] if r else []) if a["key"] == op_key), {})
        return a.get("campaign") or (a.get("expected") or {}).get("campaign", "")

    @staticmethod
    def _same_chain(o: dict, account: str, workflow_id: str, family: set[str], item: str = "") -> bool:
        """Of this execution or a retry of it, and of this lead. One noted without a lead counts for each."""
        if item and o.get("item") and o["item"] != item:
            return False
        return o.get("workflow_id") == workflow_id and (o.get("root_id") or o.get("execution_id")) in family and o.get("account", account) == account

    # -- attempts -----------------------------------------------------------------
    def attempts(self, op_key: str) -> list[dict]:
        return [dict(zip(("id", "plan", "action", "started_at", "finished_at", "result", "reference"), r)) for r in self._read(
            "select id, plan_id, action, started_at, finished_at, result, reference from recovery_attempts where op_key=? order by id", (op_key,))]

    def sent(self, plan: dict) -> bool:
        """Did, or can, any request for this plan have changed something?"""
        return any(x["plan"] == plan["id"] and x["result"] != NOT_APPLIED for a in plan["body"]["actions"] for x in self.attempts(a["key"]))

    @staticmethod
    def used_up(attempts: list[dict]) -> int:
        """How many of them count against the policy's `max_attempts`."""
        return sum((x["result"], x["reference"]) != (NOT_APPLIED, NEVER_LEFT) for x in attempts)

    def attempted(self, attempt: dict, op_key: str) -> dict:
        """The action of the plan an attempt was made for. {} when it was purged."""
        r = self._read("select data from recovery_plans where id=?", (attempt["plan"],)).fetchone()
        return next((a for a in (json.loads(r[0])["actions"] if r else []) if a["key"] == op_key and "expected" in a), {})

    def task_attempts(self, account: str, workflow_id: str, family: set[str], step: str, subject: Words, kind: str = TASK,
                      target: tuple = (None, None), item: str = "") -> list[dict]:
        """Every attempt to create this task, add this person or send this message, for this execution or a retry of it, under any key:
        a renamed policy or another spelling of n8n's address gives a new key, and it may be there all the same."""
        out = []
        for (key,) in self._read("select distinct op_key from recovery_attempts where action=?", (kind,)).fetchall():
            if not self._same_chain(self.operation(key) or {}, account, workflow_id, family, item):
                continue
            for x in self.attempts(key):
                a = self.attempted(x, key)          # what was sent. The policy may ask for something else by now
                if not a or a["step"] == step or set(_each(subject)) & set(words_of(a["expected"])) and target_of(kind, a["expected"]) == target:
                    out.append(x)
        return out

    def start_attempt(self, op_key: str, plan_id: int, action: str, token: str) -> int | None:
        """Note the write before it is sent. None when this worker no longer holds the record: it
        was suspended for hours, and another command took over or closed the plan."""
        with self._tx() as c:
            if not self._held(c, (plan_id, token)) or not self._may_send():
                return None
            n = self._insert(c, "insert into recovery_attempts (op_key, plan_id, action, started_at, result) values (?,?,?,?,?)",
                             (op_key, plan_id, action, self._now(), INTENT))
            self._event(c, "attempt_started", plan_id, op_key, action=action, attempt=n)
        return n

    def _may_send(self) -> bool:
        """Is this worker still sure that nobody replaced it?"""
        return True

    def finish_attempt(self, attempt_id: int, result: str, reference: str = "", why: str = "") -> None:
        with self._tx() as c:
            c.execute("update recovery_attempts set finished_at=?, result=?, reference=? where id=?", (self._now(), result, reference, attempt_id))
            row = c.execute("select plan_id, op_key from recovery_attempts where id=?", (attempt_id,)).fetchone()
            self._event(c, "attempt_finished", row[0], row[1], attempt=attempt_id, result=result, why=why, reference=reference)

    # -- claims -------------------------------------------------------------------
    @contextmanager
    def claim(self, record: str, plan_id: int) -> Iterator[str]:
        token, me, host = f"{SELF}.{uuid.uuid4().hex}", os.getpid(), socket.gethostname()
        with self._tx() as c:
            row = c.execute("select plan_id, pid, host, claimed_at, token from recovery_claims where record=?", (record,)).fetchone()
            if row:
                old = self._clock() - (parse_ts(row[3]) or self._clock()) > timedelta(hours=CLAIM_HOURS)
                gone = row[2] == host and (not _alive(row[1]) or row[1] == me and not row[4].startswith(SELF))
                if not (old or gone):
                    raise DexraflowError("DX503", f"Another process is applying RP-{row[0]} to the same record",
                                         fix="Wait for it to finish. Nothing was written by this command.")
                self._event(c, "claim_taken_over", plan_id, record_plan=row[0])
            c.execute("insert or replace into recovery_claims values (?,?,?,?,?,?)", (record, plan_id, token, me, host, self._now()))
        try:
            yield token
        finally:
            self._release(record, token)

    def _release(self, record: str, token: str) -> None:
        with self._tx() as c:
            c.execute("delete from recovery_claims where record=? and token=?", (record, token))

    # -- retention ----------------------------------------------------------------
    def purge(self, days: int) -> int:
        """Remove the values and evidence of what was settled more than `days` ago. Keys, states,
        attempts and events stay: they are what stops a finished operation from being repeated."""
        before = (self._clock() - timedelta(days=days)).isoformat()

        def expire(c: Any, pid: int, data: str) -> bool:
            c.execute("update recovery_plans set status=?, result=? where id=?", (EXPIRED, "nobody acted on it in time", pid))      # no approval lasts a day
            self._event(c, "plan_expired", pid)
            self._reset(c, data)
            return False                        # it is counted when its values go, below

        def close(c: Any, eid: int, detail: str) -> bool:
            d = json.loads(detail)
            if d["leads"]:                          # long ago: no longer listed as open
                c.execute("update recovery_events set detail=? where id=?", (json.dumps({**d, "leads": []}), eid))
            return bool(d["leads"])

        def silence(c: Any, bid: int, data: str) -> bool:
            d = json.loads(data)
            said = any([x.pop("why", None) for x in d["others"]])          # a list: all of them, not only up to the first
            if said:
                c.execute("update recovery_batches set data=? where id=?", (json.dumps(d), bid))
            return said

        n = self._portions("recovery_plans", "id", "data", "updated_at < ? and status in (?,?)", (before, WAITING, APPROVED), expire)
        n += self._portions("recovery_plans", "id", "data", "updated_at < ? and status not in (?,?,?)", (before, WAITING, APPROVED, APPLYING), self._empty_plan)
        n += self._portions("recovery_events", "id", "detail", "event='leads_unclear' and at < ?", (before,), close)
        n += self._portions("recovery_batches", "id", "data", "created_at < ?", (before,), silence)
        n += self._portions("recovery_operations", "key", "data", "updated_at < ?", (before,), self._empty_operation)
        with self._tx() as c:
            self._event(c, "purged", days=days, rows=n)
        return n

    @staticmethod
    def _empty_plan(c: Any, pid: int, data: str) -> bool:
        body = json.loads(data)
        if body.get("purged"):
            return False
        kept = {"id": pid, "created_at": body["created_at"], "purged": True, "policy": body["policy"], "workflow": body["workflow"],
                "record": body["record"], "actions": [{"key": a["key"], "kind": a["kind"], "label": a["label"], **({"campaign": a["expected"]["campaign"]} if a["kind"] == ENROLL else {})}
                                                      for a in body["actions"]]}
        c.execute("update recovery_plans set data=?, result=null where id=?", (json.dumps(kept), pid))
        for eid, detail in c.execute("select id, detail from recovery_events where plan_id=?", (pid,)).fetchall():
            d = json.loads(detail)              # a reason can hold a value, or the name of a campaign
            if d.pop("why", None) is not None:
                c.execute("update recovery_events set detail=? where id=?", (json.dumps(d), eid))
        return True

    @staticmethod
    def _empty_operation(c: Any, key: str, data: str) -> bool:
        d = json.loads(data)
        had = bool(d.get("expected") or d.get("evidence") or d.get("observed") or d.get("reason"))
        if had:
            d.update(expected={}, observed={}, evidence=[], reason="")
            c.execute("update recovery_operations set data=? where key=?", (json.dumps(d), key))
        return had

    def forget(self, object_id: str) -> tuple[int, set[str], set[str]]:
        """Take out now what `purge` takes out later, for one contact: every value, all evidence and all words about it. What was done, and that it was done with
        the contact of this number, stays: it is what stops it from being done twice. A plan that is still open has to be closed before.
        (how many rows, the executions, and the plans and batches in which the contact was)"""
        executions, targets = set[str](), set[str]()

        def plan(c: Any, pid: int, data: str) -> bool:
            body = json.loads(data)
            if str(body["record"]["id"]) != object_id:
                return False
            executions.add(body["workflow"]["execution_id"])
            targets.add(f"RP-{pid}")
            return self._empty_plan(c, pid, data)

        def operation(c: Any, key: str, data: str) -> bool:
            d = json.loads(data)
            if str(d.get("object_id")) != object_id:
                return False
            executions.add(str(d.get("execution_id") or ""))
            return self._empty_operation(c, key, data)

        def batch(c: Any, bid: int, data: str) -> bool:
            d = json.loads(data)
            mine = [x for x in d["others"] if str(x.get("contact")) == object_id]
            if mine or {f"RP-{n}" for n in d["plans"]} & targets:
                executions.add(d["execution"])
                targets.add(f"RB-{bid}")
            said = any([x.pop("why", None) for x in mine])
            if said:
                c.execute("update recovery_batches set data=? where id=?", (json.dumps(d), bid))
            return said
        n = self._portions("recovery_plans", "id", "data", "status not in (?,?,?)", (WAITING, APPROVED, APPLYING), plan)
        n += self._portions("recovery_operations", "key", "data", "instr(data, ?) > 0", (json.dumps(object_id),), operation)
        n += self._portions("recovery_batches", "id", "data", "id > ?", (0,), batch)
        with self._tx() as c:
            self._event(c, "forgotten", rows=n)
        return n, executions - {""}, targets

    def _portions(self, table: str, key: str, column: str, which: str, args: tuple, do: Callable[[Any, Any, str], bool]) -> int:
        """`do` for each of these rows, some at a time: whoever writes for this customer meanwhile waits for one portion, not for all.
        Each row is read anew, because it can have changed since."""
        n, all_of_them = 0, [r[0] for r in self._read(f"select {key} from {table} where {which} order by {key}", args).fetchall()]
        for i in range(0, len(all_of_them), PORTION):
            with self._tx() as c:
                for one in all_of_them[i:i + PORTION]:
                    if row := c.execute(f"select {column} from {table} where {key}=? and {which}", (one, *args)).fetchone():
                        n += do(c, one, row[0])
        return n
