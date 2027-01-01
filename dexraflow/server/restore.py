"""Which server is this, and is its database still the one that it was?

A database can be put back to an earlier moment, and a server can be started with the wrong parts: the database of one, the journal of another. Then a key that
was turned off works again, and what was cancelled can be approved. The journal cannot be put back, so it is what everything is compared with:

- it says to which server it belongs: number, environment, and with which key the customers' keys are locked;
- it holds a marker, a number that only grows. The database has it too, and gets it first. A database with a lower one was put back.

`Guard` looks at both, for the API and the worker. `restored` repeats what the journal knows and holds everything until a person has looked (`checked`).
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import psycopg2

from ..errors import DexraflowError
from ..util import parse_ts, utcnow
from . import db
from .approvals import (CUSTOMER_REMOVED, DISCONNECTED, FORBIDDEN, FORGOTTEN, FOUR_EYES, KEY_OFF, MARKER, PERSON_OFF, POLICY_OFF, RELEASED, REMOVED, RESTORED,
                        ROLES, SERVER)
from .auth import APPROVER
from .journal_s3 import patiently, slowly

log = logging.getLogger("dexraflow.server")
HOUR = 3600                              # seconds between two markers, when nothing is applied
EVERY, AGAIN = 60, 5                     # seconds between two looks, and when the last one said no
KNOWN_FOR = 300                          # seconds for which the last good answer counts while the journal or the database cannot be read. Without them nothing can be applied anyway
BEFORE = timedelta(minutes=10)           # what was noted so shortly before the backup is repeated too: two clocks, and an act that was still on its way
FAR = 1_000_000                          # so far above every number that is known the new ones begin
FOUND = "put_back"                       # in dexraflow_meta from the first `restored` until `checked`: how the database was found
PUT_BACK = "The database was put back to an earlier state. Nothing is done until `dexraflow-server restored` was run"


def fingerprint(public: bytes) -> str:
    """Of the worker's public key, as it stands in front of each key that is locked with it."""
    return hashlib.sha256(public).hexdigest()[:8]


def introduce(journal: Any, about: dict[str, str], key: str, by: str, exchanged: bool = False) -> bool:
    """Note whose journal this is, or give False when that is there. A journal that belongs to another server is refused. `exchanged`: the worker has another key from now on."""
    mine = {"id": about["server"], "environment": about["environment"], "key": key}

    def why(known: list[dict]) -> str:
        was = next(({k: e.get(k) for k in mine} for e in reversed(known) if e["what"] == SERVER), None)
        if was is None or exchanged and {**was, "key": key} == mine != was:
            return ""
        return "there" if was == mine else "This journal belongs to another server, or to another key of the worker"
    if (said := journal.add(SERVER, 0, why, **mine, by=by)) not in ("", "there"):
        raise DexraflowError("DX102", said, fix="Look at DEXRAFLOW_JOURNAL, at DEXRAFLOW_WORKER_PUB or DEXRAFLOW_KMS_KEY, and at the address of the database: one of them is for another server.")
    return not said


def _marker(notes: list[dict]) -> int:
    return max((int(e["n"]) for e in notes if e["what"] == MARKER), default=0)


class Guard:
    """What the API asks before each request, and the worker before each job. "" or why nothing may be done."""

    def __init__(self, dsn: str, schema: str, journal: Any, key: str = "", environment: str = ""):
        """`key` is the fingerprint of the worker's key, and `environment` what this program was told that it is. "" when it is not known."""
        self._dsn, self._schema, self._journal, self._key, self._environment = dsn, schema, journal, key, environment
        self._lock, self._said, self._at = threading.Lock(), None, 0.0      # type: threading.Lock, str | None, float
        self._good = self._marked = float("-inf")
        self.beat: Callable[[], None] = lambda: None         # the worker's (`health.py`)

    def _read(self) -> tuple[list[dict], dict[str, str]]:
        """The journal first: the database gets a new marker before the journal does, so read this way round it is never behind."""
        notes = self._journal.entries(0)
        try:
            return notes, db.about(self._dsn, self._schema)
        except psycopg2.Error as e:
            raise DexraflowError("DX502", f"The server's database is not available ({type(e).__name__})", fix="Try again.") from e

    def _mixed(self, notes: list[dict], about: dict[str, str]) -> str:
        """Do all parts belong to one server?"""
        whose = next((e for e in reversed(notes) if e["what"] == SERVER), None)
        if whose is None:
            return "The journal does not say to which server it belongs"
        if whose.get("id") != about["server"]:
            return "The database and the journal belong to two different servers"
        if whose.get("environment") != about["environment"]:
            return "The database and the journal do not name the same environment"
        if self._environment and self._environment != about["environment"]:
            return f"This program was told that it is {self._environment}, and the database says that it is {about['environment']}"
        if self._key and whose.get("key") != self._key:
            return "The worker's key is not the one that the journal names"
        return ""

    def start(self) -> tuple[str, str]:
        """The server's number and environment. A mix of two servers is an error at once. A database that was put back is none: then it runs, and does nothing.
        The journal of some years takes minutes to read. That goes on for as long as it is read, with `beat` as a sign of life."""
        say = slowly(log.info)
        with patiently(self._journal, lambda n, of: (self.beat(), say(n, of))[1]):
            notes, about = self._read()
        if why := self._mixed(notes, about):
            raise DexraflowError("DX102", why, "It was not started.", "Look at the addresses of the database and the journal, the worker's key and DEXRAFLOW_ENVIRONMENT.")
        return about["server"], about["environment"]

    def look(self, held: bool = True) -> str:
        """Now. Without `held` for the operator, who has work to do while everything is held."""
        return self._why(*self._read(), held)

    def _why(self, notes: list[dict], about: dict[str, str], held: bool = True) -> str:
        return self._mixed(notes, about) or (PUT_BACK if int(about["marker"]) < _marker(notes) else "") or (about["hold"] if held else "")

    def __call__(self) -> str:
        """The answer of the last minute. One request looks, and the others do not wait for it."""
        now = time.monotonic()
        if self._said is not None and now - self._at < (AGAIN if self._said else EVERY):
            return self._said
        if not self._lock.acquire(blocking=self._said is None):
            return self._said or ""
        try:
            if self._said is not None and time.monotonic() - self._at < (AGAIN if self._said else EVERY):
                return self._said                # somebody else looked while this one waited
            try:
                said = self.look()
                self._good = time.monotonic() if not said else self._good
            except DexraflowError as e:
                said = "" if time.monotonic() - self._good < KNOWN_FOR and not self._said else f"It cannot be checked whether the database is the right one: {e}"
            self._said, self._at = said, time.monotonic()
            return said
        finally:
            self._lock.release()

    def hourly(self) -> str:
        """What a worker asks before it takes a job. It also marks once in an hour, and after its start."""
        if time.monotonic() - self._marked > HOUR:
            try:
                self.mark()
            except DexraflowError as e:         # below it is asked in any case, and the next job tries it again
                log.warning("no new marker: %s", e)
        return self()

    def mark(self) -> str:
        """One further: from here on a database from before this moment is known as one that was put back. "" or why not."""
        if why := self._mark():                 # what is known now counts for the next question too. Otherwise a worker would take the same job again at once
            self._said, self._at = why, time.monotonic()
        return why

    def _mark(self) -> str:
        notes, about = self._read()
        if why := self._why(notes, about):
            return why
        n = 0
        try:
            with closing(db.open_to(self._dsn)) as c, c, c.cursor() as q:
                q.execute(f"set local search_path to {db._name(self._schema)}")
                q.execute("select value::bigint + 1 from dexraflow_meta where key = 'marker'")
                n = int(q.fetchone()[0])
                if n <= _marker(notes):          # put back since the look a moment ago. A new marker would hide that
                    return PUT_BACK
                q.execute("select mark(%s)", (n,))
        except psycopg2.Error as e:
            raise DexraflowError("DX502", f"The server's database is not available ({type(e).__name__})", fix="Try again.") from e
        if self._journal.add(MARKER, 0, lambda notes: "another one was as far" if _marker(notes) >= n else "", n=n):
            return self.look()                   # two workers at the same time
        self._marked = time.monotonic()
        return ""


def _numbers(journal: Any, listed: dict) -> dict[str, int]:
    """The highest number that is known outside of the database, for what counts over all customers."""
    out = {"tenants": 0, "people": 0, "api_keys": 0}
    tenants = {*journal.tenants(), *(int(t) for t in listed if str(t).isdigit())}
    people = [p for of in listed.values() for p in of]
    for t in tenants:
        out["tenants"] = max(out["tenants"], t)
        for e in journal.entries(t):
            people.append(e.get("person"))
            out["api_keys"] = max(out["api_keys"], int(e["key"]) if e["what"] == KEY_OFF else 0)
    out["people"] = max([int(p[1:]) for p in people if isinstance(p, str) and p[1:].isdigit()], default=0)
    return out


def restored(owner: str, worker: str, schema: str, journal: Any, listed: dict, by: str, copied: Callable[[int], int] | None = None, clock: Callable[[], datetime] = utcnow) -> dict[str, Any]:
    """After the database was put back, before anything else. It can be run again when it did not come to its end.

    `listed` is the worker's list of approvers, `copied` the last number of a customer in the copy of the audit log. What is not taken from the journal: a customer,
    a person, a policy or a connection that came after the backup is gone. What it returns names those of which anything was noted."""
    from .upkeep import Upkeep
    notes, about, out = journal.entries(0), db.about(owner, schema), {"repeated": [], "gone": []}      # type: Any, Any, dict[str, Any]
    whose = next((e for e in reversed(notes) if e["what"] == SERVER), {})
    if (whose.get("id"), whose.get("environment")) != (about["server"], about["environment"]):
        raise DexraflowError("DX102", "The database and the journal belong to two different servers", "Nothing was changed.")
    journalled = journal.tenants()
    with closing(db.open_to(owner)) as c:
        def do(sql: str, args: tuple = ()) -> Any:
            q.execute(sql, args)
            return [r[0] for r in q.fetchall()] if q.description else q.rowcount
        with c, c.cursor() as q:                 # first, and by itself: whatever goes wrong from here on, nothing is done with this database
            do(f"set local search_path to {db._name(schema)}")
            do("update dexraflow_meta set value = 'Everything is held after a restore, until `dexraflow-server checked` was run' where key = 'hold'")
            # What only the first run can see. A later one would find the marker and the lines that this one makes, and take them for those of the backup.
            q.execute("select tenant, max(id) from audit_log group by 1")
            do("insert into dexraflow_meta select %s, json_build_object('marker', value::bigint, 'kept', %s::json)::text from dexraflow_meta where key = 'marker' on conflict do nothing", (FOUND, json.dumps(dict(q.fetchall()))))
            found = json.loads(do("select value from dexraflow_meta where key = %s", (FOUND,))[0])
        then = [parse_ts(e["at"]) for e in notes if e["what"] == MARKER and int(e["n"]) == found["marker"]]
        since = min(then) - BEFORE if then else datetime.min.replace(tzinfo=timezone.utc)      # nobody knows how old the backup is: then everything is repeated
        numbers = _numbers(journal, listed)
        with c, c.cursor() as q:
            do(f"set local search_path to {db._name(schema)}")
            tenants = do("select id from tenants order by id for update")
            for t in sorted(journalled - set(tenants)):
                if not any(e["what"] == CUSTOMER_REMOVED for e in journal.entries(t)):
                    out["gone"].append(t)
            do("update tenants set paused = true, repairs_from = clock_timestamp()")
            do("update api_keys set off_at = coalesce(off_at, clock_timestamp())")
            do("delete from browser_sessions; delete from flows; delete from pending_connections; delete from invites where used_at is null; update dexraflow_meta set value = 'off' where key = 'signup'")
            do("delete from connections where broken = 'removed'")      # the job that would have withdrawn the login at HubSpot ends below, and nobody else would take the row away
            do("update connections set confirmed_at = null")
            # A job is not to go on with what counted then. The look that belongs to a policy stays, or nobody would look any more.
            do("update jobs set lease_no = lease_no + 1000, lease_until = null, status = case when kind = 'detect' and strpos(idempotency_key, 'look ') = 1 then 'waiting' else 'cancelled' end, "
               "finished_at = case when kind = 'detect' and strpos(idempotency_key, 'look ') = 1 then null else clock_timestamp() end, not_before = clock_timestamp() where status in ('queued', 'waiting', 'running')")
            for t in tenants:
                notes_of = journal.entries(t)
                if any(e["what"] == CUSTOMER_REMOVED for e in notes_of):
                    remove(do, t)
                    out["repeated"].append({"customer": t, "what": CUSTOMER_REMOVED})
                    continue
                for e in notes_of:
                    if _repeat(do, t, e, parse_ts(e["at"]) >= since):
                        out["repeated"].append({"customer": t, **{k: v for k, v in e.items() if k not in ("tenant", "by")}})
            kept = {t: found["kept"].get(str(t), 0) for t in do("select id from tenants")}
            for table in ("tenants", "people", "api_keys", "audit_log"):
                highest = max(numbers.get(table, 0), do(f"select coalesce(max(id), 0) from {table}")[0], do("select coalesce(pg_sequence_last_value(pg_get_serial_sequence(%s, 'id')::regclass), 0)", (table,))[0],
                              max((copied(t) for t in tenants), default=0) if copied and table == "audit_log" else 0)
                do(f"alter table {table} alter column id restart with {int(highest) + FAR}")
                numbers[table] = int(highest) + FAR
            for t in sorted(kept):               # with a new number: the next one after the backup can be in the copy of the log already, for a line that is lost
                do("insert into audit_log (tenant, who, what, about) values (%s, %s, 'restored', '')", (t, by))
            n = max(_marker(notes), int(about["marker"])) + 1
            do("update dexraflow_meta set value = %s where key = 'marker'", (str(n),))
    for t in sorted(kept):
        with Upkeep(worker, schema, t, journal, by, clock) as one:
            _, left = one.close_plans(one.ledger.plans(), "the database was put back to an earlier state")
            if left:
                raise DexraflowError("DX503", f"Not all plans of customer {t} could be closed: {', '.join(left)}", "Everything is still held.", "Is a worker running? Run this again.")
            for contact in sorted({str(e["contact"]) for e in journal.entries(t) if e["what"] == FORGOTTEN}):
                one.forget(contact)
                out["repeated"].append({"customer": t, "what": FORGOTTEN, "contact": contact})
    # Last. Until the journal has the marker, `checked` knows that this did not come to its end.
    journal.add_all(0, [{"what": RESTORED, "by": by, "kept": {str(t): x for t, x in kept.items()}, "next": numbers["audit_log"], "next_customer": numbers["tenants"]}, {"what": MARKER, "n": n}])
    return out


def _repeat(do: Callable[..., Any], t: int, e: dict, late: bool) -> bool:
    """One note, once more. Only what takes something away: giving something is for a person. `late`: it was noted after the backup was made, or shortly before.
    What never comes back, such as a person who was turned off, is repeated however long ago it was."""
    what, at = e["what"], e["at"]
    if what == PERSON_OFF:
        return bool(do("update people set off_at = clock_timestamp() where tenant = %s and 'p' || id = %s and off_at is null", (t, e["person"])))
    if what == RELEASED:
        return bool(do("delete from connections where tenant = %s and service = %s and account = %s and created_at <= %s", (t, e["service"], e["account"], at)))
    if what == DISCONNECTED:
        return bool(do("delete from connections where tenant = %s and service = %s and created_at <= %s", (t, e["service"], at)))
    if what == POLICY_OFF:
        return bool(do("insert into policy_versions (tenant, name, digest, body, enabled, by_whom) select tenant, name, digest, body, false, 'restored' from "
                       "(select * from policy_versions where tenant = %s and name = %s order by id desc limit 1) x where enabled and created_at <= %s", (t, e["policy"], at)))
    if not late:
        return False
    if what == REMOVED:
        return bool(do("update people set roles = array_remove(roles, %s) where tenant = %s and 'p' || id = %s and %s = any(roles)", (APPROVER, t, e["person"], APPROVER)))
    if what == ROLES:
        return bool(do("update people set roles = array(select r from unnest(roles) r where r = any(%s)) where tenant = %s and 'p' || id = %s and not roles <@ %s", (e["roles"], t, e["person"], e["roles"])))
    if what == FORBIDDEN:
        return bool(do("delete from allowed_targets where tenant = %s and service = %s and target = %s", (t, e["service"], e["target"])))
    if what == FOUR_EYES and e["on"]:
        return bool(do("update tenants set four_eyes = true where id = %s and not four_eyes", (t,)))
    return False


def remove(do: Callable[..., Any], tenant: int) -> None:
    """Every row of a customer. What stays: the journal, which holds numbers, codes and the names of who decided, and the copy of the audit log."""
    do("delete from browser_sessions s using people p where p.tenant = %s and s.issuer = p.issuer and s.subject = p.subject", (tenant,))
    do("delete from flows where tenant = %s", (tenant,))
    for table in ("pending_connections", "recovery_claims", "recovery_attempts", "recovery_events", "recovery_batches", "recovery_plans", "recovery_operations", "jobs", "connections", "allowed_targets",
                  "policy_versions", "api_keys", "audit_log", "people"):
        do(f"delete from {table} where tenant = %s", (tenant,))
    do("delete from tenants where id = %s", (tenant,))


def checked(owner: str, schema: str, journal: Any, by: str) -> None:
    """A person looked. Every customer is still paused, and goes on after `resume`."""
    if why := Guard(owner, schema, journal).look(held=False):
        raise DexraflowError("DX502", why, reason="held")
    if int(db.about(owner, schema)["marker"]) > _marker(journal.entries(0)):
        raise DexraflowError("DX502", "`dexraflow-server restored` did not come to its end", fix="Run it again.", reason="held")
    with closing(db.open_to(owner)) as c, c, c.cursor() as q:
        q.execute(f"set local search_path to {db._name(schema)}")
        q.execute("update dexraflow_meta set value = '' where key = 'hold' and value <> ''")
        if not q.rowcount:
            raise DexraflowError("DX602", "Nothing is held")
        q.execute("delete from dexraflow_meta where key = %s", (FOUND,))
        q.execute("insert into audit_log (tenant, who, what) select id, %s, 'checked' from tenants", (by,))
