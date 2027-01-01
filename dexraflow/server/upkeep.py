"""What the operator does for one customer after the other: close what was interrupted long ago, take old values out, and forget one contact.

All of it as the worker's user, so that the database keeps the customers apart here too.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta
from typing import Any, Callable

import psycopg2

from ..errors import DexraflowError, mask
from ..recovery import ledger as L
from ..recovery.engine import RecoveryEngine
from ..recovery.model import NONE, RECOVERY_FAILED, digest
from ..recovery.service import within
from ..util import parse_ts, utcnow
from .approvals import CANCELLED, FORGOTTEN, SENT
from .db import Connection, _name, open_to
from .jobs import CLOSE, FINISHED, Jobs, Lease, me
from .ledger import PostgresLedger
from .store import Store
from .views import EARLIER_STATE, NOBODY
from .worker import purge

KEEP_DAYS, INTERRUPTED_DAYS = 90, 30     # for so long the values of what ended stay, and an interrupted plan waits for a person
AFTER_SENT = ", after something of it was sent. Whether it was written is not known"


class Upkeep:
    """For one customer. `who` is what the history and the audit log say."""

    def __init__(self, dsn: str, schema: str, tenant: int, journal: Any, who: str, clock: Callable[[], datetime] = utcnow):
        self.tenant, self.journal, self.who, self.clock = tenant, journal, who, clock
        self.connect = lambda: Connection(dsn, tenant, schema)
        self._purge = lambda days: purge(dsn, schema, tenant, days, clock)
        self.ledger, self.jobs, self.store = PostgresLedger(self.connect, clock), Jobs(self.connect), Store(self.connect)

    def __enter__(self) -> Upkeep:
        return self

    def __exit__(self, *_: Any) -> None:
        for x in (self.ledger, self.jobs, self.store):
            x.close()

    def close_plans(self, plans: list[dict], why: str) -> tuple[int, list[str]]:
        """(how many are closed, those that are not). In the journal first, so that no approval of theirs counts any more, whatever happens to the database.
        The journal can know that a request of a plan was sent, while the database, put back to an earlier state, calls the plan open. Then nobody knows how that ended."""
        plans = [p for p in plans if p["status"] in (L.WAITING, L.APPROVED, L.APPLYING)]
        self.journal.add_all(self.tenant, [{"what": CANCELLED, "target": f"RP-{p['id']}", "plan": digest(p["body"]), "by": self.who} for p in plans])
        sent = {e.get("plan") for e in self.journal.entries(self.tenant) if e["what"] == SENT}
        done, left = 0, []
        for p in plans:
            if digest(p["body"]) in sent and self.ledger.move(p["id"], L.UNRESOLVED, (L.WAITING, L.APPROVED), f"{why}{AFTER_SENT}", operations=RECOVERY_FAILED, by=self.who,
                                                              outcomes={a["key"]: "unresolved" for a in p["body"]["actions"]}):
                done += 1
            elif self.ledger.move(p["id"], L.CANCELLED, (L.WAITING, L.APPROVED), why, operations=NONE, by=self.who) or self._end_interrupted(p["id"], why, why == EARLIER_STATE and digest(p["body"]) in sent):
                done += 1
            else:
                left.append(f"RP-{p['id']}")
        return done, left

    def _end_interrupted(self, plan: int, why: str, forgot: bool = False) -> bool:
        """What it did stays unknown. That needs the same hold on the contact as applying it, so it is a job, which this program does itself. While a worker
        applies something for this customer there is none: then it stays open until the next time. `forgot`: the database was put back, and the journal knows that requests of
        this plan were sent. Then the database cannot say of any change that it was not attempted, also when it knows of other requests."""
        if self.ledger.plan(plan)["status"] != L.APPLYING:
            return True                          # it ended in the meantime
        request = {"target": f"RP-{plan}", "why": why}
        if self.jobs.applying():
            return False
        job = self.jobs.waits(CLOSE, request) or self.jobs.add(CLOSE, request, self.who)[0]["id"]
        if (number := self.jobs.take(job, me())) is None:
            return False                         # a worker was faster and does the same, or one that died applied something. Then this job waits for the next worker
        with closing(Jobs(self.connect)) as mine, Lease(mine, job, number), closing(PostgresLedger(self.connect, self.clock, (job, number))) as ledger:
            nothing: Any = None
            engine, p = RecoveryEngine(nothing, nothing, ledger, clock=self.clock), ledger.plan(plan)
            if forgot:
                ends = {key: "unresolved" if end == "not_attempted" else end for key, end in engine._known(p).items()}
                with ledger.claim(engine._record(p), plan):
                    ledger.move(plan, L.UNRESOLVED, (L.APPLYING,), f"{why}{AFTER_SENT}", operations=RECOVERY_FAILED, by=self.who, outcomes=ends)
            else:
                engine.reject(plan, self.who, why, cancel=True)
        self.jobs.finish(job, number, FINISHED, {"target": f"RP-{plan}", "closed": [f"RP-{plan}"], "problems": []})
        return True

    def purge(self, days: int) -> int:
        """Take the values of leads out of what ended more than `days` ago."""
        n = self._purge(days)
        self.store.note(self.who, "purged", f"the values of {n} records older than {days} days")
        return n

    def daily(self, keep: int = KEEP_DAYS, interrupted: int = INTERRUPTED_DAYS) -> dict[str, Any]:
        """An interrupted plan keeps the values of a lead until somebody decides about it. When nobody does, that must not be for ever."""
        old = self.clock() - timedelta(days=within("days", interrupted))
        done, left = self.close_plans([p for p in self.ledger.plans() if p["status"] == L.APPLYING and parse_ts(p["updated_at"]) < old], f"{NOBODY}{interrupted} days. Whether it was written is not known")
        removed = self._purge(keep)
        if done or removed:
            self.store.note(self.who, "daily", f"{done} interrupted plans closed, the values of {removed} records removed")
        return {"closed": done, "left": left, "removed": removed}

    def forget(self, contact: str) -> dict[str, Any]:
        """Everything that says something about this contact, but for their number at HubSpot. Noted outside of the database first: a backup still knows them."""
        if not contact.isdigit() or len(contact) > 20:
            raise DexraflowError("DX602", "This is not the number of a contact at HubSpot", fix="It is the number in the address of the contact's page.")
        self.journal.add(FORGOTTEN, self.tenant, contact=contact, by=self.who)
        looking = self.jobs.looking()
        done, left = self.close_plans([p for p in self.ledger.plans() if str(p["body"]["record"]["id"]) == contact], "the contact is to be forgotten")
        rows, executions, targets = self.ledger.forget(contact)
        rows += self.jobs.forget(contact, executions, targets)
        self.store.note(self.who, "forgot", f"contact {contact}")
        return {"rows": rows, "closed": done, "left": left + [f"job {n}" for n in looking], "paused": bool(left or looking) and self.store.paused() and not self.jobs.busy()}


def customers(dsn: str, schema: str) -> list[int]:
    with closing(open_to(dsn)) as c, c, c.cursor() as q:
        q.execute(f"select tenant from {_name(schema)}.customers()")
        return [int(t) for t, in q.fetchall()]


def clean(dsn: str, schema: str) -> None:
    """Sessions, logins and invites that are over."""
    with closing(open_to(dsn)) as c, c, c.cursor() as q:
        q.execute(f"select {_name(schema)}.clean()")


def daily(dsn: str, schema: str, journal: Any, who: str, copy: Callable[[int], int] | None = None, keep: int = KEEP_DAYS, interrupted: int = INTERRUPTED_DAYS,
          clock: Callable[[], datetime] = utcnow, out: Callable[[str], None] = print) -> int:
    """For every customer. How many there were problems with: one of them must not keep the others from it. To run it twice does no harm."""
    bad = 0
    for tenant in customers(dsn, schema):
        said = {}
        try:
            with Upkeep(dsn, schema, tenant, journal, who, clock) as one:
                said = one.daily(keep, interrupted)
            copied = copy(tenant) if copy else 0
        except (DexraflowError, psycopg2.Error, OSError) as e:
            bad += 1
            out(f"Customer {tenant}: {mask(e) if isinstance(e, DexraflowError) else type(e).__name__}")
            continue
        bad += bool(said["left"])
        out(f"Customer {tenant}: {said['closed']} interrupted plans closed, the values of {said['removed']} records removed, {copied} lines of the audit log copied"
            + (f". Still open: {', '.join(said['left'])}" if said["left"] else ""))
    clean(dsn, schema)
    return bad
