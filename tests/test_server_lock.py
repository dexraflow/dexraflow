"""The lock on writing: a server for customers writes nothing until all fifteen security requirements are recorded as shown on it, whatever the API or the database say."""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
from made_up_s3 import MadeUpS3  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from server_world import ServerWorld  # noqa: E402

from dexraflow import remote  # noqa: E402
from dexraflow.client import Conflict  # noqa: E402
from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.recovery import engine as E  # noqa: E402
from dexraflow.recovery.service import APPLY as WRITE  # noqa: E402
from dexraflow.server import admin as A  # noqa: E402
from dexraflow.server import journal_s3, qualification  # noqa: E402
from dexraflow.server import worker as W  # noqa: E402
from dexraflow.server.approvals import Approvals, Journal, _unknown  # noqa: E402
from dexraflow.testing.fake_http import FakeResponse  # noqa: E402
from dexraflow.testing.recovery_sim import Crash  # noqa: E402

DOC = Path(__file__).parent.parent / "docs" / "recovery" / "security.md"
NOW = datetime(2027, 1, 15, 23, 30, tzinfo=timezone.utc)
HERE = ("0c9f4f1e-4a52-4b5e-9d1c-000000000001", "production")
SAYS = "does not write to any service yet"


class File:
    """A record that can be spoiled between two looks."""

    def __init__(self, text):
        self.text, self.reads = text, 0

    def read_text(self, encoding=None):
        self.reads += 1
        if isinstance(self.text, Exception):
            raise self.text
        return self.text

    def __str__(self):
        return "s3://made-up-bucket/qualification.json"


def full(**more):
    return {"server": HERE[0], "requirements": {f"S{n}": {"on": "2027-01-15", "by": "Kim Keeper", "evidence": f"report {n}"} for n in range(1, 16)}, **more}


def look(said, server=HERE, now=NOW):
    return qualification.look(File(said if isinstance(said, (str, Exception)) else json.dumps(said)), server, lambda: now)


# ------------------------------------------------------------ the record
def test_the_whole_record_of_this_server_counts():
    found = look(full())
    assert not found.why and not found.wrong and len(found.shown) == 15
    assert look(full(), now=NOW - timedelta(minutes=30)).why == ""


def row(**more):
    return lambda said: said["requirements"]["S7"].update(more)


@pytest.mark.parametrize("spoil, words", [
    (lambda s: s["requirements"].pop("S12"), "missing: S12"),
    (lambda s: s["requirements"].clear(), "missing: S1, S2"),
    (lambda s: s["requirements"].update(S0=s["requirements"]["S1"]), "no requirement `S0`"),
    (lambda s: s["requirements"].update(S16=s["requirements"]["S1"]), "no requirement `S16`"),
    (lambda s: s["requirements"].update(s1=s["requirements"].pop("S1")), "no requirement `s1`"),
    (lambda s: s.update(server="0c9f4f1e-4a52-4b5e-9d1c-000000000002"), "for another server"),
    (lambda s: s.update(server=HERE[0].upper()), "for another server"),
    (lambda s: s.pop("server"), "does not say for which server"),
    (lambda s: s.update(server=[HERE[0]]), "for another server"),
    (lambda s: s.update(note="all good"), "`note` does not belong"),
    (lambda s: s.pop("requirements"), "`requirements` is missing"),
    (lambda s: s.update(requirements=[f"S{n}" for n in range(1, 16)]), "`requirements` is missing, or is not an object"),
    (lambda s: s["requirements"].update(S7=True), "S7: it has to be an object"),
    (row(on="2027-01-16"), "S7: `on` is 2027-01-16, and that is in the future"),
    (row(on="2027-1-5"), "S7: `on` is not a day"),
    (row(on="2027-02-30"), "S7: `on` is not a day"),
    (row(on="２０２７-01-15"), "S7: `on` is not a day"),
    (row(on="2027-01-15T10:00:00Z"), "S7: `on` is not a day"),
    (row(on=20270115), "S7: `on` is empty or no text"),
    (row(by=""), "S7: `by` is empty"),
    (row(by="  \n"), "S7: `by` is empty"),
    (row(by=None), "S7: `by` is empty"),
    (row(evidence=""), "S7: `evidence` is empty"),
    (row(evidence="a\x1b[2Kb"), "S7: `evidence` is too long, or has a character"),
    (row(evidence="x" * 1001), "S7: `evidence` is too long"),
    (row(reviewed="yes"), "S7: `reviewed` does not belong"),
    (lambda s: s["requirements"]["S7"].pop("by"), "S7: `by` is empty"),
], ids=str)
def test_a_record_that_is_not_right_says_what_is_wrong(spoil, words):
    said = full()
    spoil(said)
    found = look(said)
    assert words in found.why and not found.unread, found.why
    assert len(found.shown) < 15


@pytest.mark.parametrize("text, words", [
    (json.dumps(full()).replace('"S2": {', '"S1": {', 1), "`S1` is in it twice"),
    (json.dumps(full()).replace('"by": "Kim Keeper"', '"by": "Kim Keeper", "by": "Kim Keeper"', 1), "`by` is in it twice"),
    ('{"server": "x", ' + json.dumps(full())[1:], "`server` is in it twice"),
    ("", "not JSON"), ("{", "not JSON"), ("[" * 200_000, "not JSON"), ("[]", "has to be an object"), ("true", "has to be an object"), ("null", "has to be an object"), ('"S1"', "has to be an object"),
    ("\ufeff" + json.dumps(full()), "not JSON"),
])
def test_a_record_that_can_be_read_in_two_ways_or_none_does_not_count(text, words):
    found = look(text)
    assert words in found.why and not found.shown and not found.unread, found.why


def test_a_record_that_is_not_there_or_does_not_answer():
    assert "is not set" in qualification.look(None, HERE).why
    assert "there is no record" in look(FileNotFoundError("gone")).why and not look(FileNotFoundError("gone")).unread
    for e in (PermissionError("no"), OSError("slow"), TimeoutError(), IsADirectoryError()):
        assert look(e).why and look(e).unread and "cannot be read" in look(e).why
    assert look(UnicodeDecodeError("utf-8", b"\xff", 0, 1, "no")).why


@pytest.mark.parametrize("environment", ["production", "", "Production", "prod", "TEST", "staging"])
def test_only_a_test_server_and_a_local_one_need_none(environment):
    for own in ("test", "local"):
        assert not qualification.look(None, (HERE[0], own)).why
    assert qualification.look(None, (HERE[0], environment)).why


def test_the_template_counts_for_nothing_until_it_is_filled_in():
    said = json.loads(qualification.template(HERE[0]))
    assert list(said["requirements"]) == [f"S{n}" for n in range(1, 16)] and look(said).why.startswith("missing: S1, S2")
    for r in said["requirements"].values():
        r.update(on="2027-01-14", by="Kim Keeper", evidence="a report")
    assert not look(said).why


def test_the_names_are_those_of_the_security_record():
    rows = re.findall(r"^\| \[(S\d+)\]\([^)]*\) \| ([^|]+) \|", DOC.read_text(), re.M)
    assert {s: name.strip() for s, name in rows} == qualification.REQUIREMENTS and len(rows) == 15


def test_a_record_in_s3_is_read_each_time(monkeypatch):
    s3 = MadeUpS3()
    monkeypatch.setattr(journal_s3, "client", lambda: s3)
    monkeypatch.setenv("DEXRAFLOW_ENVIRONMENT", "production")
    monkeypatch.setenv("DEXRAFLOW_QUALIFICATION", "s3://made-up-bucket/qualification.json")
    record = qualification.named()
    assert "there is no record" in qualification.look(record, HERE).why
    s3.put_object(Bucket="made-up-bucket", Key="qualification.json", Body=json.dumps(full()).encode(), ChecksumAlgorithm="SHA256")
    assert not qualification.look(record, HERE, lambda: NOW).why
    s3.put_object(Bucket="made-up-bucket", Key="qualification.json", Body=b"{}", ChecksumAlgorithm="SHA256")
    assert qualification.look(record, HERE, lambda: NOW).why


@pytest.mark.parametrize("environment", ["test", "local", None])
def test_a_server_without_a_record_refuses_one(environment, monkeypatch):
    """It would count for nothing there, and whoever set it believes that this is the server for customers."""
    monkeypatch.setenv("DEXRAFLOW_QUALIFICATION", "/nowhere/qualification.json")
    monkeypatch.setenv("DEXRAFLOW_ENVIRONMENT", environment) if environment else monkeypatch.delenv("DEXRAFLOW_ENVIRONMENT", raising=False)
    with pytest.raises(DexraflowError, match="only for a server with DEXRAFLOW_ENVIRONMENT=production"):
        qualification.named()
    monkeypatch.setenv("DEXRAFLOW_QUALIFICATION", " ")
    assert qualification.named() is None


# ------------------------------------------------------------ a whole server
needs_postgres = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")


@pytest.fixture
def w(tmp_path):
    world = ServerWorld(tmp_path, environment="production")
    yield world
    world.close()


@pytest.fixture
def c(w):
    return w.ready()


def approved(c, n=4, fails=(1, 2, 3, 4)):
    """An approval that is as good as any: it was given while the server could write."""
    c.gtm.batch(n, fails=fails)
    target = c.planned()
    c.world.qualified()
    r = c.approver.approve(target)
    assert r.status_code == 200, r.text
    c.world.record.unlink()
    return target


def put_in(c, target):
    """A job from somebody who owns the tables: no API was asked."""
    return c.world.pg.sql("insert into jobs (tenant, kind, request, by_whom, by_person) values (%s, 'apply', %s, 'Jo Placeholder', %s) returning id", (c.tenant, json.dumps({"target": target}), c.operator.id))[0][0]


def states(c):
    return sorted(p["status"] for p in c.ledger().plans())


def result(c, n):
    return c.operator.call("GET", f"/v1/jobs/{n}").json()


@needs_postgres
def test_without_a_record_nothing_is_written_whatever_the_api_and_the_database_say(w, c):
    target = approved(c)
    single = c.ledger().plans()[0]["id"]
    for t in (target, f"RP-{single}"):
        n = put_in(c, t)
        w.work()
        j = result(c, n)
        assert j["status"] == "finished" and SAYS in j["result"]["stopped"] and j["result"]["looks"] == 1, j
    # Somebody makes the API and the database say that this is a test server. The worker knows what it is
    w.settings.server = (w.identity[0], "test")
    w.pg.sql("update dexraflow_meta set value='test' where key='environment'")
    r = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
    assert r.status_code == 202, r.text
    w.work()
    assert SAYS in result(c, r.json()["id"])["result"]["stopped"]
    assert not c.gtm.hubspot.writes and states(c) == ["approved"] * 4
    # The approval is not used up. With the record it is worth what it was
    w.settings.server = w.identity
    w.pg.sql("update dexraflow_meta set value='production' where key='environment'")
    w.qualified()
    assert c.apply(target)["status"] == "finished" and states(c) == ["recovered"] * 4 and c.gtm.hubspot.writes


@needs_postgres
def test_the_worker_opens_nothing_for_writing(w, c, monkeypatch):
    """Not only the job: whoever calls these inside the worker gets no key and no connection."""
    approved(c)
    made = []
    services = w.setup.services
    w.setup.services = lambda tenant, keys, writes, store: (made.append(writes), services(tenant, keys, writes, store))[1]
    n = put_in(c, "RB-1")
    jobs = W.Jobs(w.pg.connect(c.tenant))
    with W.closing(jobs):
        taken = jobs.take(n, "a test")
        r = W.Run(w.setup, c.tenant, jobs.get(n), W.Lease(jobs, n, taken), W.Store(w.pg.connect(c.tenant)))
        try:
            opened = []
            monkeypatch.setattr(w.setup.opener, "open", lambda *a, **k: opened.append(a))
            for do in (lambda: r.engine(WRITE), lambda: r.service.engine(WRITE), lambda: r.opened("hubspot", None, writes=True), r.may_write, lambda: r.still(1001)):
                with pytest.raises(DexraflowError) as e:
                    do()
                assert e.value.reason == "writes_off"
            assert not made and not opened and SAYS in r.why_not()
        finally:
            r.close()


@needs_postgres
def test_a_record_that_goes_away_in_the_middle_of_a_batch_stops_it(w, c):
    target = approved(c)
    w.qualified()
    ask, seen = c.gtm.hubspot.answer, set()

    def answer(method, path, kw):
        out = ask(method, path, kw)
        if method == "PATCH":
            seen.add(path)
        if len(seen) == 2:                                   # the second lead is on its way
            w.record.unlink(missing_ok=True)
        return out
    c.gtm.hubspot.answer = answer
    j = c.apply(target)
    c.gtm.hubspot.answer = ask
    assert SAYS in j["result"]["stopped"] and len(seen) == 2, (j, seen)
    assert states(c).count("approved") == 2 and states(c).count("recovered") == 1, states(c)       # and of the second one the rest was not written
    written = len(c.gtm.hubspot.writes)
    w.work()
    assert len(c.gtm.hubspot.writes) == written
    w.qualified()
    c.apply(target)
    assert states(c).count("recovered") == 3 and "approved" not in states(c)


@needs_postgres
@pytest.mark.parametrize("last", [2, 3])
def test_a_record_that_goes_away_right_before_the_request(w, c, monkeypatch, last):
    """2: while the use of the approval is noted. 3: in the last moment, after that."""
    target = approved(c, 2, (2,))
    w.qualified()
    here, name = [], {2: "before_sending", 3: "still"}[last]
    real = getattr(W.Run, name)

    def then(self, plan):
        here.append(plan)
        w.record.unlink(missing_ok=True)
        return real(self, plan)
    monkeypatch.setattr(W.Run, name, then)
    c.apply(target)
    assert not c.gtm.hubspot.writes and here
    assert states(c) == (["approved"] * 2 if last == 2 else ["approved", "failed"])      # in the last moment it was noted as used already, and it is never used twice


def silent(w, monkeypatch, name, when):
    """From here on the record cannot be read at this place, whenever `when` says so of the how manieth time it is."""
    real, times = getattr(W.Run, name), []
    good = w.record

    def then(self, plan):
        times.append(plan)
        self.setup.record = File(OSError("the store does not answer")) if when(len(times)) else good
        try:
            return real(self, plan)
        finally:
            self.setup.record = good
    monkeypatch.setattr(W.Run, name, then)
    return times


@needs_postgres
@pytest.mark.parametrize("name", ["before_sending", "still"])
@pytest.mark.parametrize("leads, fails", [(1, (1,)), (3, (1, 2, 3))])
@pytest.mark.parametrize("nth", [1, 2, 3])
def test_a_record_that_cannot_be_read_right_before_a_change_ends_nothing(w, c, monkeypatch, name, leads, fails, nth):
    """`nth`: before which change of the first lead. From the second on, and after the use was noted, only the same run may go on with the approval."""
    target = approved(c, leads, fails)
    w.qualified()
    silent(w, monkeypatch, name, lambda n: n == nth)
    n = put_in(c, target)
    w.work()
    if result(c, n)["status"] == "waiting":                  # nothing had left, so it was put back like for a silent database
        assert name == "before_sending" and nth == 1 and "cannot be read" in result(c, n)["result"]["problem"], result(c, n)
        assert states(c).count("approved") >= 1 and result(c, n)["result"]["code"] == "DX502"
        w.pg.sql("update jobs set not_before = clock_timestamp()")
        w.work()
    assert result(c, n)["status"] == "finished" and not result(c, n)["result"]["problems"], result(c, n)
    assert states(c) == ["recovered"] * leads
    assert len(c.gtm.hubspot.writes) == 3 * leads, c.gtm.hubspot.writes      # a score, an owner and a task for each, once


@needs_postgres
@pytest.mark.parametrize("name", ["before_sending", "still"])
@pytest.mark.parametrize("leads, fails", [(1, (1,)), (3, (1, 2, 3))])
def test_a_record_that_can_never_be_read_right_before_a_change_comes_to_an_end(w, c, monkeypatch, name, leads, fails):
    target = approved(c, leads, fails)
    w.qualified()
    asked = silent(w, monkeypatch, name, lambda n: True)
    n = put_in(c, target)
    for _ in range(W.MOST_SILENT + 5):
        w.work()
        w.pg.sql("update jobs set not_before = clock_timestamp() where status = 'waiting'")
    j = result(c, n)
    assert not c.gtm.hubspot.writes and j["status"] in ("failed", "finished"), j
    if name == "before_sending":                             # no request was near, so the approval is as good as before
        assert j["status"] == "failed" and j["result"]["code"] == "DX502" and states(c) == ["approved"] * leads, j
        assert len(asked) == W.MOST_SILENT + 1
    else:                                                    # its use was noted, so it is over
        assert states(c) == ["failed"] * leads and "used up" in str(c.ledger().plans()), j
        assert len(asked) == leads * (len(E.PATIENCE) + 1)


def one(c):
    """An approved plan with three changes, on a server that may write."""
    target = approved(c, 1, (1,))
    c.world.qualified()
    return target


def waiting(w, c, meanwhile=lambda seconds: None):
    """The engine's own waits. The made-up time goes on in them."""
    waits = []

    def sleep(seconds):
        c.gtm.now += timedelta(seconds=seconds)
        waits.append(seconds)
        meanwhile(seconds)
    w.setup.engine["sleep"] = sleep
    return waits


def nth_time(monkeypatch, of, name, nth, then):
    real, times = getattr(of, name), []

    def asked(self, plan):
        times.append(plan)
        if len(times) == nth:
            then()
        return real(self, plan)
    monkeypatch.setattr(of, name, asked)


@needs_postgres
@pytest.mark.parametrize("long", [5, 20, 10 ** 6])
@pytest.mark.parametrize("of, name, nth", [(Approvals, "genuine", 2), (Approvals, "genuine", 3), (W.Run, "before_sending", 1), (W.Run, "before_sending", 2),
                                           (Approvals, "used", 1), (Approvals, "used", 2), (W.Run, "still", 1), (Approvals, "still", 1), (W.Run, "still", 3)])
def test_a_silent_store_of_journal_and_record_ends_nothing(w, c, monkeypatch, of, name, nth, long):
    """In a cloud both lie in the same S3, together with the list of approvers. The silence begins in this moment. Every note that could not be made is one that is not there."""
    target, start, opened = one(c), [], Journal._open
    here, record = w.setup.journal, w.record

    def silent():
        return bool(start) and (c.gtm.now - start[0]).total_seconds() < long

    def open_(self, how):
        if self is here and silent():
            raise OSError("the store does not answer")
        return opened(self, how)

    class Record:
        def read_text(self, encoding=None):
            if silent():
                raise OSError("the store does not answer")
            return record.read_text()
    monkeypatch.setattr(Journal, "_open", open_)
    w.setup.record = Record()
    nth_time(monkeypatch, of, name, nth, lambda: start.append(c.gtm.now))
    waits, n = waiting(w, c), put_in(c, target)
    for _ in range(W.MOST_SILENT + 5):
        w.work()
        c.gtm.now += timedelta(seconds=20 if long < 100 else 1)
        w.pg.sql("update jobs set not_before = clock_timestamp() where status = 'waiting'")
    j, waits, unused = result(c, n), [s for s in waits if s >= 2], (name, nth) in {("genuine", 2), ("before_sending", 1), ("used", 1)}
    assert start
    if long < 100:
        assert j["status"] == "finished" and not j["result"]["problems"] and states(c) == ["recovered"], j
        assert len(c.gtm.hubspot.writes) == 3 and sum(waits) == (0 if unused else 6 if long == 5 else 30)
    elif unused:                                             # the approval was not used, so it stays
        assert j["status"] == "failed" and states(c) == ["approved"] and not waits and not c.gtm.hubspot.writes, j
    else:
        assert states(c) == ["failed"] and waits == list(E.PATIENCE) and len(c.gtm.hubspot.writes) == (0 if nth == 1 else nth - 1 if name != "genuine" else 1), (j, waits)


@needs_postgres
@pytest.mark.parametrize("nth", [1, 2])
def test_a_use_that_may_have_been_noted_is_not_tried_again(w, c, monkeypatch, nth):
    target, add, times = one(c), Journal.add, []

    def lost(self, what, *a, **kw):
        out = add(self, what, *a, **kw)
        if what == "sent":
            times.append(what)
            if len(times) == nth:
                raise _unknown("the answer was lost")
        return out
    monkeypatch.setattr(Journal, "add", lost)
    waits, n = waiting(w, c), put_in(c, target)
    w.work()
    assert result(c, n)["status"] == "finished" and len(times) == nth and max(waits, default=0) < 2
    assert states(c) == [("approved", "failed")[nth - 1]] and len(c.gtm.hubspot.writes) == nth - 1


ENDS = {"paused": lambda w, c, n: w.admin.pause(c.tenant, True),
        "operator off": lambda w, c, n: w.admin.turn_off(c.tenant, c.operator.id, w.setup.journal),
        "cancelled": lambda w, c, n: c.operator.call("POST", f"/v1/jobs/{n}/cancel").raise_for_status(),
        "disconnected": lambda w, c, n: c.admin.call("DELETE", "/v1/connections/hubspot").raise_for_status(),
        "forbidden": lambda w, c, n: w.admin.forbid(c.tenant, "hubspot", c.gtm.hubspot.portal),
        "restarted": lambda w, c, n: w.setup.ending.set()}


@needs_postgres
@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("why, nth", [("the record", 1), ("the record", 2), ("hubspot is busy", 1), ("hubspot is busy", 2)])
def test_an_end_that_somebody_wants_during_a_wait_counts_before_the_first_change(w, c, monkeypatch, end, why, nth):
    """A lead of which something was written is done to its end, and so is one when only the worker is restarted: its approval is used up."""
    target, refused = one(c), int(why != "the record")       # a request that HubSpot refused changed nothing
    if why == "the record":
        silent(w, monkeypatch, "still", lambda n: n == nth)
    else:
        ask, seen = c.gtm.hubspot.answer, []

        def answer(method, path, kw):
            if method == "PATCH":
                seen.append(path)
                if len(seen) == nth:
                    return FakeResponse(429, {}, headers={"Retry-After": "30"})
            return ask(method, path, kw)
        c.gtm.hubspot.answer = answer
    done = []

    def meanwhile(seconds):
        if seconds >= 2 and not done:
            done.append(len(c.gtm.hubspot.writes))
            ENDS[end](w, c, n)
    waits = waiting(w, c, meanwhile)
    n = put_in(c, target)
    w.work()
    assert done == [nth - 1 + refused]
    if nth == 1 and end != "restarted":
        assert states(c) == ["failed"] and len(c.gtm.hubspot.writes) == refused and "used up" in str(c.ledger().plans())
        assert len([s for s in waits if s >= 2]) == 1        # it does not wait for somebody to change their mind
    else:
        assert states(c) == ["recovered"] and len(c.gtm.hubspot.writes) == 3 + refused


@needs_postgres
@pytest.mark.parametrize("end", [x for x in ENDS if x != "restarted"])
def test_an_end_that_somebody_wants_before_the_first_change_leaves_the_approval(w, c, monkeypatch, end):
    """A look can wait for minutes too. Nothing is noted yet, so the job ends or waits as if it had been asked before the lead."""
    target = one(c)
    n = put_in(c, target)
    nth_time(monkeypatch, W.Run, "before_sending", 1, lambda: ENDS[end](w, c, n))
    w.work()
    assert states(c) == ["approved"] and not c.gtm.hubspot.writes
    status = w.pg.sql("select status from jobs where id = %s", (n,))[0][0]
    assert status == {"paused": "waiting", "cancelled": "cancelled"}.get(end, "finished"), w.pg.sql("select status, result from jobs")
    if end == "paused":
        w.admin.pause(c.tenant, False)
        w.work()
        assert states(c) == ["recovered"] and len(c.gtm.hubspot.writes) == 3


@needs_postgres
def test_who_was_turned_off_is_seen_while_the_record_is_silent(w, c, monkeypatch):
    target = one(c)
    n = put_in(c, target)
    good, record = w.record, File(OSError("the store does not answer"))
    nth_time(monkeypatch, W.Run, "still", 1, lambda: setattr(w.setup, "record", record))

    def meanwhile(seconds):
        ENDS["operator off"](w, c, n)
        w.setup.record = good
    waiting(w, c, meanwhile)
    w.work()
    assert states(c) == ["failed"] and not c.gtm.hubspot.writes


@needs_postgres
def test_a_record_that_cannot_be_read_is_asked_again(w, c):
    target = approved(c)
    w.qualified()
    good = w.record.read_text()
    w.setup.record = File(OSError("the store does not answer"))
    n = put_in(c, target)
    for k in (1, 2):                                         # the first time it is asked again at once, then a minute later
        w.work()
        w.pg.sql("update jobs set not_before = clock_timestamp()")
        j = result(c, n)
        assert j["status"] == "waiting" and j["result"]["silent"] == k + 1 and "cannot be read" in j["result"]["problem"], j
    assert not c.gtm.hubspot.writes and states(c) == ["approved"] * 4
    w.setup.record.text = good
    w.work()
    assert result(c, n)["status"] == "finished" and states(c) == ["recovered"] * 4


@needs_postgres
@pytest.mark.parametrize("change", [lambda s: s["requirements"].pop("S12") and None, lambda s: s.update(server="another"), lambda s: "{", lambda s: s["requirements"]["S1"].update(on="2099-01-01")])
def test_a_record_that_is_not_right_writes_nothing(w, c, change):
    target = approved(c)
    w.qualified(change)
    put_in(c, target)
    w.work()
    assert not c.gtm.hubspot.writes and states(c) == ["approved"] * 4
    assert c.operator.call("POST", f"/v1/recovery/batches/{target}/apply").json()["reason"] == "writes_off"


@needs_postgres
@pytest.mark.parametrize("through", ["the job itself", "the api"])
def test_what_was_interrupted_is_read_back_under_the_lock(w, c, through):
    """A request had left when the worker died, and then the record was taken away. What it did is found out, by reading only."""
    target = approved(c, 2, (2,))
    w.qualified()
    n = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply").json()["id"]
    ask = c.gtm.hubspot.answer

    def answer(method, path, kw):
        out = ask(method, path, kw)
        if method == "PATCH":
            raise Crash()
        return out
    c.gtm.hubspot.answer = answer
    with pytest.raises(Crash):
        w.work()
    c.gtm.hubspot.answer = ask
    w.record.unlink()
    sent = list(c.gtm.hubspot.writes)
    assert sent and "applying" in states(c)
    w.pg.sql("update jobs set lease_until = clock_timestamp() - interval '1 second' where status = 'running'")
    if through == "the api":
        w.pg.sql("update jobs set status = 'failed', lease_until = null")
        r = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
        assert r.status_code == 202, r.text               # it only reads
        n = r.json()["id"]
    made, services = [], w.setup.services
    w.setup.services = lambda tenant, keys, writes, store: (made.append(writes), services(tenant, keys, writes, store))[1]
    for _ in range(4):
        w.work()
        w.pg.sql("update jobs set not_before = clock_timestamp()")
        c.gtm.now += timedelta(minutes=6)
    assert "applying" not in states(c), (states(c), result(c, n))
    assert c.gtm.hubspot.writes == sent and made and not any(made)
    r = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
    assert r.status_code == 409 and r.json()["reason"] == "writes_off", r.text


@needs_postgres
def test_with_the_record_a_server_for_customers_works(w, c):
    w.qualified()
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    assert c.approver.approve(target).status_code == 200 and c.apply(target)["status"] == "finished"
    assert states(c) == ["recovered"] * 3 and all(c.gtm.whole(i) for i in (1, 2, 3))


@needs_postgres
def test_a_test_server_and_a_local_one_are_as_before(tmp_path):
    for environment in ("test", "local"):
        (tmp_path / environment).mkdir()
        w = ServerWorld(tmp_path / environment, environment=environment)
        try:
            w.setup.record = w.settings.record = None
            c = w.ready()
            c.gtm.batch(2, fails=(2,))
            target = c.planned()
            assert c.operator.call("GET", "/v1/project").json()["writes"] is True
            assert c.approver.approve(target).status_code == 200 and c.apply(target)["status"] == "finished" and c.gtm.hubspot.writes
        finally:
            w.close()


# ------------------------------------------------------------ what people are told
@needs_postgres
def test_the_api_refuses_to_approve_and_to_apply(w, c):
    c.gtm.batch(2, fails=(2,))
    batch = c.planned()                                      # finding, inspecting and planning work
    c.gtm.batch(1, eid="7002", fails=(1,))
    assert c.job(c.operator, "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"})["status"] == "finished"
    single = f"RP-{c.ledger().plans()[0]['id']}"
    for path in ("/v1/project", "/v1/me"):
        assert c.operator.call("GET", path).json()["writes"] is False
    before = w.pg.sql("select count(*) from jobs")
    for target, part in ((batch, "batches"), (single, "plans")):
        for r in (c.approver.approve(target), c.operator.call("POST", f"/v1/recovery/{part}/{target}/apply")):
            said = r.json()
            assert r.status_code == 409 and said["reason"] == "writes_off" and SAYS in said["detail"] and "making plans work" in said["fix"], r.text
            assert "S1" not in r.text and str(w.folder) not in r.text and "Kim" not in r.text       # why exactly is not for customers
    assert w.pg.sql("select count(*) from jobs") == before and not c.approvals()
    assert c.approver.call("POST", f"/v1/recovery/batches/{batch}/reject", {"why": "not needed"}).status_code == 200
    w.qualified()
    assert all(c.operator.call("GET", path).json()["writes"] is True for path in ("/v1/project", "/v1/me"))


@needs_postgres
def test_an_apply_that_was_accepted_before_is_still_answered(w, c):
    target = approved(c)
    w.qualified()
    path = f"/v1/recovery/batches/{target}/apply"
    first = c.operator.call("POST", path, idempotency_key="the-same-word-1").json()
    w.record.unlink()
    again = c.operator.call("POST", path, idempotency_key="the-same-word-1")
    assert again.status_code == 202 and again.json()["id"] == first["id"]
    assert c.operator.call("POST", path, idempotency_key="another-word-01").json()["reason"] == "writes_off"
    w.work()
    assert not c.gtm.hubspot.writes


@needs_postgres
def test_the_command_line_and_the_sdk_say_it_and_nothing_is_signed(w, c, monkeypatch):
    from test_server_client import person, program
    c.gtm.batch(2, fails=(2,))
    target, said = c.planned(), []
    monkeypatch.setattr("dexraflow.approval.sign", lambda *a: pytest.fail("it signed"))
    with pytest.raises(DexraflowError) as e:
        remote.approve(target, str(c.approver.key), out=said.append, ask=lambda q: pytest.fail("it asked"), client=person(w, c.approver), now=w.now)
    assert e.value.reason == "writes_off" and SAYS in str(e.value) and "Nothing was signed" in e.value.cause
    dx = program(w, c)
    with pytest.raises(Conflict) as e:
        dx.recovery.apply(target)
    assert e.value.reason == "writes_off" and SAYS in str(e.value) and dx.project()["writes"] is False
    with pytest.raises(Conflict) as e:
        person(w, c.approver).recovery.approve(target, "a statement", "a signature")
    assert e.value.reason == "writes_off"


# ------------------------------------------------------------ what whoever runs it is told
@pytest.fixture
def staff(w, monkeypatch, capsys):
    w.environment(monkeypatch, ENVIRONMENT="production", QUALIFICATION=w.record)
    monkeypatch.delenv("DEXRAFLOW_OWNER_DSN")                # it only reads

    def ask(*args, code):
        said = []
        assert A.main([str(x) for x in args], said.append) == code, (said, capsys.readouterr().err)
        return "\n".join(said) + capsys.readouterr().err
    return ask


@needs_postgres
def test_the_command_shows_what_is_missing(w, staff, monkeypatch):
    out = staff("qualification", code=1)
    assert w.identity[0] in out and "0 of 15 count" in out and "there is no record" in out and all(f"  S{n} " in out for n in range(1, 16))
    w.record.write_text(staff("qualification", "--template", code=0))
    assert "missing: S1, S2" in staff("qualification", code=1)
    w.qualified(lambda s: (s["requirements"].pop("S12"), s["requirements"]["S3"].update(on="2099-01-01")) and None)
    out = staff("qualification", code=1)
    assert "13 of 15 count" in out and "missing: S12" in out and "WRONG: `on` is 2099-01-01" in out and "shown on 2026-11-20 by Kim Keeper: the made-up report 1" in out
    w.qualified()
    out = staff("qualification", code=0)
    assert "All 15 are recorded for this server" in out
    monkeypatch.delenv("DEXRAFLOW_QUALIFICATION")
    assert "DEXRAFLOW_QUALIFICATION is not set" in staff("qualification", code=1)
    assert not w.pg.sql("select 1 from audit_log")


@needs_postgres
def test_the_command_at_a_test_server(tmp_path, monkeypatch, capsys):
    w = ServerWorld(tmp_path, environment="test")
    try:
        w.environment(monkeypatch, ENVIRONMENT="test")
        for args in (["qualification"], ["qualification", "--template"]):
            assert A.main(args) == 2 and "only a server for customers has a record" in capsys.readouterr().err
        monkeypatch.setenv("DEXRAFLOW_QUALIFICATION", str(w.record))
        assert A.main(["qualification"]) == 2 and "DEXRAFLOW_ENVIRONMENT=production" in capsys.readouterr().err
    finally:
        w.close()


@needs_postgres
@pytest.mark.parametrize("which", ["api", "worker"])
def test_both_programs_take_the_record_from_their_settings(w, monkeypatch, which, caplog):
    from test_server_restore import parts, start
    from test_server_run import given
    caplog.set_level("INFO")
    more = {"ENVIRONMENT": "production", "QUALIFICATION": w.record}
    for name in ("TEST_ACCOUNTS", "EGRESS"):
        monkeypatch.delenv(f"DEXRAFLOW_{name}", raising=False)
    given(monkeypatch, listen="127.0.0.1")
    begun, = start(monkeypatch, which, {**parts(w, which), **more})
    if which == "worker":
        assert begun.server == w.identity and str(begun.record) == str(w.record)
    assert "writes to no service of a customer: there is no record" in caplog.text
    caplog.clear()
    w.qualified()
    start(monkeypatch, which, {**parts(w, which), **more})
    assert "all security requirements are recorded for it" in caplog.text
    with pytest.raises(DexraflowError, match="only for a server with"):
        start(monkeypatch, which, {**parts(w, which), "QUALIFICATION": w.record, "ENVIRONMENT": "local"})


@needs_postgres
def test_after_a_restore_an_old_record_opens_nothing_by_itself(w, c, staff, monkeypatch, tmp_path):
    """The server keeps its number, so the record would fit. Everything is held until people looked, and then nothing old is left that could be applied."""
    from test_server_restore import back_up, guarded, put_back, tool
    if not (tool("pg_dump") and tool("pg_restore")):
        pytest.skip("needs pg_dump and pg_restore")
    monkeypatch.setenv("DEXRAFLOW_OWNER_DSN", w.pg.owner)
    guarded(w)
    target = approved(c)
    w.qualified()
    w.guard().mark()
    back_up(w, tmp_path / "backup")
    w.guard().mark()
    put_back(w, tmp_path / "backup")
    guarded(w)
    n = put_in(c, target)
    w.work()
    assert not c.gtm.hubspot.writes and "put back" in staff("qualification", code=2)
    staff("restored", code=0)
    out = staff("qualification", code=0)
    assert "Nothing is done on this server at the moment" in out and "The database was put back on" in out and "S12 above all" in out
    guarded(w)
    w.work()
    assert not c.gtm.hubspot.writes
    out = staff("checked", code=0)
    assert "dexraflow-server qualification" in out and "counts again" in out
    guarded(w)
    staff("resume", c.tenant, code=0)
    w.work()
    assert not c.gtm.hubspot.writes and "approved" not in states(c) and n


# ------------------------------------------------------------ the console
try:
    from test_server_console import browser, everybody, tab, words  # noqa: F401
except pytest.skip.Exception:                                # without playwright
    browser = None

NOTHING_YET = "This server writes nothing yet"


@needs_postgres
@pytest.mark.skipif(browser is None, reason="needs playwright")
class TestConsole:
    @pytest.fixture
    def w(self, tmp_path, monkeypatch):
        from console_world import Served
        world = Served(tmp_path, monkeypatch, environment="production")
        yield world
        world.close()

    def test_it_tells_nobody_to_approve(self, w, c, tab):  # noqa: F811
        c.gtm.batch(3, fails=(2, 3))
        target = c.planned()
        single = f"RP-{c.ledger().plans()[0]['id']}"
        t = tab(everybody(c))
        for where in ("overview", f"recovery/{target}", f"recovery/{single}"):
            said = words(t.open(where))
            assert NOTHING_YET in said and "To approve this" not in said and "dexraflow recovery approve" not in said and "Waits for a decision" not in said, (where, said)
        assert t.page.get_by_role("button", name="Reject", exact=True).count() == 1
        w.qualified()
        for where in ("overview", f"recovery/{target}", f"recovery/{single}"):
            said = words(t.go(where))
            assert NOTHING_YET not in said and ("dexraflow recovery approve" in said) == (where != "overview"), (where, said)

    def test_what_was_approved_has_no_button_to_apply(self, w, c, tab):  # noqa: F811
        target = approved(c, 3, (2, 3))
        t = tab(everybody(c))
        said = words(t.open(f"recovery/{target}"))
        assert NOTHING_YET in said and not t.page.get_by_role("button", name="Apply what was approved").count()
        w.pg.sql("update recovery_plans set status = 'applying' where id = (select min(id) from recovery_plans)")      # one was interrupted: that is still looked at
        t.go("overview")
        t.go(f"recovery/{target}")
        assert t.page.get_by_role("button", name="Look what became of it", exact=True).count() == 1 and not t.page.get_by_role("button", name="Apply what was approved").count()
        w.pg.sql("update recovery_plans set status = 'approved' where status = 'applying'")
        said = words(t.go("overview"))
        assert NOTHING_YET in said and "because this server writes nothing yet" in said and target in said
        w.qualified()
        t.go(f"recovery/{target}")
        assert t.page.get_by_role("button", name="Apply what was approved").count() == 1
