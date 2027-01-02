"""What only a server has: customers next to each other, several workers, and workers that die or freeze. On a real PostgreSQL."""
import multiprocessing
import os
import signal
import sys
import threading
import time
from datetime import timedelta

import pytest

psycopg2 = pytest.importorskip("psycopg2")

import pg_server  # noqa: E402
from batch_world import STEPS, BatchWorld  # noqa: E402
from recovery_world import World  # noqa: E402
from test_recovery_elsewhere import CHECK, DEAL, FULL, MAIL, SAVE, SHEET, as_written_before, inquiry, with_sheet  # noqa: E402

from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.recovery import ledger as L  # noqa: E402
from dexraflow.recovery.engine import Refused  # noqa: E402
from dexraflow.server import db, views  # noqa: E402
from dexraflow.server.jobs import APPLY, CLOSE, DETECT, FINISHED, PLAN, STOPPED, Jobs, Lease, me, next_jobs  # noqa: E402
from dexraflow.server.ledger import LeaseLost, PostgresLedger  # noqa: E402

if pg_server.owner_dsn() is None:
    if os.environ.get("DEXRAFLOW_REQUIRE_POSTGRES"):
        raise RuntimeError("PostgreSQL is needed here, and was not found")
    pytest.skip("needs PostgreSQL's programs, or DEXRAFLOW_TEST_POSTGRES", allow_module_level=True)

RECORD = "hubspot/4242/contact/555"
READABLE = [t for t in db.OWN[1:] if t not in ("api_keys", "pending_connections")]       # the worker may not even look into these


@pytest.fixture
def s():
    server = pg_server.Server()
    yield server
    server.drop()


@pytest.fixture
def a(s):
    return s.tenant("A")


def job(s, tenant, kind=APPLY):
    jobs = Jobs(s.connect(tenant))
    n = jobs.add(kind, {})[0]["id"]
    return jobs, n, jobs.take(n, me())


def worker(s, tenant, clock=None, kind="test"):
    """A ledger of a worker of its own, and what it needs to be ended."""
    _, n, number = job(s, tenant, kind)
    return PostgresLedger(s.connect(tenant), *([clock] if clock else []), lease=(n, number))


def ends(s, ledger):
    """The lease of this worker is over: its computer slept, or it lost its connection."""
    s.sql("update jobs set renewed_at = clock_timestamp() - interval '1 hour', lease_until = clock_timestamp() - interval '1 second' where id = %s", (ledger.lease[0],))


def in_postgres(s, tenant, world):
    world.ledger = worker(s, tenant, lambda: world.now)
    return world


def together(n, call):
    """`call(i)` in n threads that begin at the same moment: what each gave, or its error."""
    out, gate = [None] * n, threading.Barrier(n)

    def go(i):
        gate.wait()
        try:
            out[i] = call(i)
        except Exception as e:      # noqa: BLE001
            out[i] = e
    threads = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    return out


# ---------------------------------------------------------------- customers
def test_customers_do_not_see_each_other_in_any_table(s, tmp_path):
    a, b = s.tenant("A"), s.tenant("B")
    worlds = []
    for tenant, score in ((a, 81), (b, 93)):
        (tmp_path / str(score)).mkdir()
        w = in_postgres(s, tenant, World(tmp_path / str(score)))
        w.ran(lead={"qualification_score": score})
        w.engine().apply(w.approved()["id"])
        worlds.append(w)
    w = worlds[1]
    w.hubspot.add_contact("600", w.now, email="other@example.com")
    w.ran("7002", contact="600", lead={"email": "other@example.com", "qualification_score": 95})
    assert w.planned("7002")["id"] == 1002 and [p["id"] for p in worlds[0].ledger.plans()] == [1001]          # numbers count for each customer
    with pytest.raises(DexraflowError, match="no recovery plan RP-1002"):
        worlds[0].ledger.plan(1002)
    mine = "\n".join(str(r) for t in READABLE for r in worlds[0].ledger._c.execute(f"select * from {t}"))
    assert '"81"' in mine and '"93"' not in mine and '"95"' not in mine
    assert {r[0] for t in READABLE for r in worlds[0].ledger._c.execute(f"select tenant from {t}")} == {a}


def test_the_database_alone_keeps_customers_apart(s, tmp_path):
    """The first wall is gone here: a statement that asks for everybody's rows, or names another customer."""
    a, b = s.tenant("A"), s.tenant("B")
    worker(s, b).event("theirs")
    c, api = db.Connection(s.worker, a, s.schema), db.Connection(s.api, a, s.schema)
    for table in db.OWN:
        column = "id" if table == "tenants" else "tenant"
        assert (api if table == "pending_connections" else c).execute(f"select count(*) from {table} where {column}=?", (b,)).fetchone()[0] == 0
        assert s.sql(f"select count(*) from {table} where {column} = %s", (b,))[0][0] or table not in ("tenants", "jobs", "recovery_events")
    for sql in ("update recovery_events set event='changed' where tenant=?", "update tenants set turn=true where id=?"):
        c.begin()
        assert c.execute(sql, (b,)).rowcount == 0
        c.execute("rollback")
    c.begin()
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        c.execute("insert into recovery_events (at, event, detail, tenant) values ('', 'forged', '{}', ?)", (b,))
    c.execute("rollback")
    nobody = psycopg2.connect(s.worker)
    with nobody, nobody.cursor() as q:                  # a statement that forgot to say for whom
        q.execute(f"set dexraflow.version to '{db.SCHEMA}'; select count(*) from {s.schema}.recovery_events")
        assert q.fetchone()[0] == 0
    nobody.close()


def test_a_user_for_whom_the_walls_do_not_hold_is_refused(s, a):
    with pytest.raises(DexraflowError, match="walls between customers"):
        db.Connection(s.owner, a, s.schema)


@pytest.mark.parametrize("sql", [
    "alter table recovery_events disable row level security", "drop policy own on recovery_events", "set role owner", "set session authorization owner",
    "delete from recovery_events", "delete from recovery_attempts", "delete from recovery_plans", "insert into tenants (name) values ('x')", "truncate recovery_events"])
def test_the_servers_users_cannot_change_the_walls_or_delete_the_history(s, a, sql):
    for role in ("api", "worker"):
        c = db.Connection(getattr(s, role), a, s.schema)
        c.begin()
        with pytest.raises(psycopg2.Error):
            c.execute(sql)
        c.execute("rollback")


def test_the_api_can_decide_but_cannot_begin_a_write(s, a, tmp_path):
    w = in_postgres(s, a, World(tmp_path))
    w.ran()
    plan = w.planned()
    api = PostgresLedger(s.connect(a, "api"), lambda: w.now)
    assert w.engine(writes=False, ledger=api).approve(plan["id"], "Sam Sample", plan["digest"])["status"] == L.APPROVED
    for call in (lambda: api.claim(RECORD, plan["id"]).__enter__(), lambda: w.engine(ledger=api).apply(plan["id"])):
        with pytest.raises(DexraflowError, match="Only a worker"):
            call()
    for sql in ("insert into recovery_attempts (op_key, plan_id, action, started_at, result) values ('k', 1, 'x', '', 'sent')",
                "insert into recovery_claims (record, plan_id, token, job, lease_no, claimed_at) values ('r', 1, 't', 1, 1, '')", "update jobs set lease_no = 9"):
        c = db.Connection(s.api, a, s.schema)
        c.begin()
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            c.execute(sql)
        c.execute("rollback")
    assert w.hubspot.writes == []


# ---------------------------------------------------------------- jobs and leases
def test_a_job_goes_to_exactly_one_worker(s, a):
    n = Jobs(s.connect(a)).add(PLAN, {})[0]["id"]
    took = together(8, lambda i: Jobs(s.connect(a)).take(n, f"worker {i}"))
    assert sorted(took, key=str) == [1] + [None] * 7


def test_the_same_key_is_the_same_job_also_when_sent_at_the_same_time(s, a):
    got = together(8, lambda i: Jobs(s.connect(a)).add(APPLY, {"target": "RB-1"}, "Sam Sample", "key-1"))
    assert len({j["id"] for j, _ in got}) == 1 and sum(new for _, new in got) == 1
    with pytest.raises(DexraflowError) as e:
        Jobs(s.connect(a)).add(APPLY, {"target": "RB-2"}, "Sam Sample", "key-1")
    assert e.value.reason == "key_reused"
    assert Jobs(s.connect(s.tenant("B"))).add(APPLY, {"target": "RB-2"}, "", "key-1")[1]          # a key belongs to its customer


def test_one_customer_has_one_worker_that_applies_and_others_are_not_kept_waiting(s, a):
    b = s.tenant("B")
    jobs = Jobs(s.connect(a))
    first, second = (jobs.add(APPLY, {"n": i})[0]["id"] for i in range(2))
    number = jobs.take(first, me())
    assert number and jobs.take(second, me()) is None and next_jobs(s.worker, s.schema) == []
    for i in range(30):
        jobs.add(PLAN, {"n": i})
    late = Jobs(s.connect(b)).add(PLAN, {})[0]["id"]
    assert next_jobs(s.worker, s.schema)[0] == (b, late)                       # the one that was not served yet, before the one with 30
    assert jobs.finish(first, number, FINISHED, {}) and jobs.take(second, me())


def test_an_interrupted_plan_is_not_closed_by_hand_while_one_is_applied(s, a):
    jobs, n, number = job(s, a)
    close = jobs.add(CLOSE, {})[0]["id"]
    assert jobs.take(close, me()) is None and next_jobs(s.worker, s.schema) == []
    jobs.finish(n, number, FINISHED, {})
    assert next_jobs(s.worker, s.schema) == [(a, close)] and jobs.take(close, me()) and jobs.take(jobs.add(APPLY, {})[0]["id"], me()) is None


def test_a_job_that_waits_ends_at_once_and_one_that_runs_after_its_lead(s, a):
    jobs, n, number = job(s, a)
    assert jobs.stop(n, "Sam Sample")["status"] == "running" and jobs.renew(n, number) == "Sam Sample"
    jobs.finish(n, number, FINISHED, {}, again_in=0)
    assert jobs.get(n)["status"] == "waiting" and jobs.stop(n, "Sam Sample")["status"] == "waiting" and jobs.take(n, me())       # it still looks at what was sent
    jobs, n, number = job(s, a, DETECT)
    jobs.finish(n, number, FINISHED, {}, again_in=60)
    assert jobs.stop(n, "Sam Sample")["status"] == STOPPED and jobs.take(n, me()) is None
    api = Jobs(s.connect(a, "api"))
    late = api.add(PLAN, {})[0]["id"]
    assert api.stop(late, "Sam Sample")["status"] == STOPPED and api.stop(late, "Jo Placeholder")["stop_asked"] == "Sam Sample"


def test_an_old_lease_is_refused_for_every_write_to_the_ledger(s, a):
    old = worker(s, a)
    with old.claim("r", 1001) as token:
        ends(s, old)
        for call in (lambda: old.event("x"), lambda: old.add_batch({"execution": "1", "plans": [], "leads": 0}), lambda: old.finish_attempt(1, L.ACCEPTED), lambda: old.purge(1),
                     lambda: old.start_telling([1]), lambda: old.saw("k", "w"), lambda: old.move(1001, L.APPROVED, (L.WAITING,)), lambda: old.claim("other", 1).__enter__()):
            with pytest.raises(LeaseLost):
                call()
        assert old.start_attempt("k", 1001, "x", token) is None and old.holds((1001, token)) is False
        assert old.move(1001, L.DONE, (L.APPLYING,), held=(1001, token)) is False and old.set_recovery("k", "x", held=(1001, token)) is False
    assert s.sql("select count(*) from recovery_events")[0][0] == 0


def test_the_next_worker_gets_a_higher_number_and_the_first_cannot_come_back(s, a):
    jobs, n, first = job(s, a)
    ledger = PostgresLedger(s.connect(a), lease=(n, first))
    assert jobs.take(n, me()) is None and jobs.renew(n, first) == ""
    ends(s, ledger)
    assert jobs.renew(n, first) is None                                     # over is over, also when nobody else came yet
    second = jobs.take(n, me())
    assert second == first + 1 and jobs.renew(n, first) is None and jobs.finish(n, first, FINISHED, {}) is False
    with pytest.raises(LeaseLost):
        ledger.event("x")
    PostgresLedger(s.connect(a), lease=(n, second)).event("y")
    assert s.sql("select event, job, lease_no from recovery_events") == [("y", n, second)]


def test_nothing_is_sent_long_after_the_last_sign_of_life(s, a, tmp_path):
    w = in_postgres(s, a, World(tmp_path))
    w.ran()
    n = w.approved()["id"]
    s.sql("update jobs set renewed_at = clock_timestamp() - interval '61 seconds'")          # the lease itself still holds
    with pytest.raises(Refused):
        w.engine().apply(n)
    assert w.hubspot.writes == [] and w.ledger.attempts(w.ledger.plan(n)["body"]["actions"][0]["key"]) == []
    s.sql("update jobs set renewed_at = clock_timestamp()")


class Slow:
    """The database's answer to the nth commit takes this long to arrive."""

    def __init__(self, ledger, at, seconds):
        self.c, self.left, self.seconds, self.passed = ledger._c, at, seconds, 0.0
        ledger._c, ledger._ticks = self, lambda: time.monotonic() + self.passed

    def __getattr__(self, name):
        return getattr(self.c, name)

    def execute(self, sql, args=()):
        out = self.c.execute(sql, args)
        if sql == "commit":
            self.left -= 1
            self.passed += self.seconds if not self.left else 0
        return out


@pytest.mark.parametrize("seconds,sent", [(5, 1), (25, 0), (200, 0)])
@pytest.mark.parametrize("at", ["start_attempt", "set_recovery"])
def test_nothing_is_sent_when_the_answer_of_the_database_came_late(s, a, tmp_path, monkeypatch, at, seconds, sent):
    """The worker is awake, and its lease may even be renewed. But in that time a person, or the next worker, can have written something newer."""
    w = in_postgres(s, a, World(tmp_path))
    w.ran()
    n = w.approved()["id"]
    before, armed = getattr(PostgresLedger, at), []

    def late(self, *args, **kw):
        if not armed:
            armed.append(Slow(self, 1, seconds))
        return before(self, *args, **kw)
    monkeypatch.setattr(PostgresLedger, at, late)
    if sent:
        assert w.engine().apply(n)["status"] == L.DONE
    else:
        with pytest.raises(Refused):
            w.engine().apply(n)
        assert w.ledger.plan(n)["status"] == L.APPLYING                    # noted as one that may have been sent: from now on it is only looked at
    assert len(w.hubspot.writes) == sent


def test_a_ledger_works_again_after_it_waited_too_long(s, a, monkeypatch):
    monkeypatch.setattr(db, "LOCK_SECONDS", 1)
    w, other = worker(s, a), db.Connection(s.worker, a, s.schema)
    other.begin()                                                           # a frozen worker holds the customer's row
    with pytest.raises(DexraflowError) as e:
        w.event("x")
    assert e.value.code == "DX502" and w.plans() == []                      # a read works at once
    other.execute("rollback")
    w.event("y")
    assert [x[0] for x in s.sql("select event from recovery_events")] == ["y"]


def test_a_read_does_not_end_the_write_of_another_thread(s, a):
    w = worker(s, a)
    jobs, n, number = job(s, a, PLAN)

    def go(i):
        for k in range(60):
            w.plans() if i % 2 else w.event("x", None, None, i=i, k=k)
            jobs.get(n) if i % 2 else jobs.renew(n, number)
        return "done"
    assert together(6, go) == ["done"] * 6 and s.sql("select count(*) from recovery_events")[0][0] == 180


def test_a_cancelled_job_does_not_wait_for_the_next_renewal(s, a):
    jobs, n, number = job(s, a)
    with Lease(Jobs(s.connect(a)), n, number, every=1000) as lease:
        jobs.stop(n, "Sam Sample")
        lease.renew()                                                       # what the worker does before each lead
        assert lease.stop() == "Sam Sample stopped it"


def test_a_worker_that_hears_nothing_from_the_database_begins_no_further_lead(s, a, monkeypatch):
    jobs, n, number = job(s, a)
    with Lease(Jobs(s.connect(a)), n, number, every=1000) as lease:
        monkeypatch.setattr(lease.jobs, "renew", lambda *_: (_ for _ in ()).throw(psycopg2.OperationalError("gone")))
        lease.renew()
        assert lease.stop() == ""
        lease.seen -= 46
        lease.renew()
        assert lease.lost and "no longer holds" in lease.stop()


def test_the_lease_is_renewed_again_after_a_long_silence(s, a, monkeypatch):
    jobs, n, number = job(s, a)
    monkeypatch.setattr("dexraflow.server.jobs.SILENT_SECONDS", 0.1)
    with Lease(Jobs(s.connect(a)), n, number, every=0.05) as lease:
        with monkeypatch.context() as m:
            m.setattr(lease.jobs, "renew", lambda *_: (_ for _ in ()).throw(psycopg2.OperationalError("gone")))
            time.sleep(0.5)
            assert lease.lost
        s.sql("update jobs set lease_until = clock_timestamp() + interval '2 seconds'")
        time.sleep(0.5)
        assert not lease.lost and s.sql("select lease_until > clock_timestamp() + interval '100 seconds' from jobs")[0][0]
        s.sql("update jobs set lease_no = lease_no + 1")                    # but one that another worker has never comes back
        time.sleep(0.5)
        assert lease.lost and not lease._thread.is_alive()


@pytest.mark.parametrize("kind,then", [(APPLY, "waiting"), (DETECT, STOPPED), (PLAN, STOPPED)])
def test_a_job_whose_worker_is_gone_can_be_cancelled(s, a, kind, then):
    """Otherwise it keeps every other job that applies something out, also the one that would settle what was interrupted."""
    jobs, n, number = job(s, a, kind)
    s.sql("update jobs set lease_until = clock_timestamp() - interval '1 second'")
    assert jobs.finish(n, number, FINISHED, {}) is False                    # its lease is over: somebody else has to look
    assert Jobs(s.connect(a, "api")).stop(n, "Sam Sample")["status"] == then
    close = jobs.add(CLOSE, {})[0]["id"]
    assert jobs.take(close, me()) == 1


# ---------------------------------------------------------------- what the user of the API may do in the database
def refused(c, sql, args=()):
    c.begin()
    try:
        c.execute(sql, args)
    except psycopg2.errors.InsufficientPrivilege:
        return True
    finally:
        c.execute("rollback")
    return False


def test_the_api_cannot_rewrite_history_or_take_a_job_from_its_worker(s, a, tmp_path):
    w = in_postgres(s, a, World(tmp_path))
    w.ran()
    w.approved()
    jobs, n, _ = job(s, a, PLAN)
    late = jobs.add(PLAN, {})[0]["id"]
    api = s.connect(a, "api")()
    for sql in ("update recovery_plans set data='{}'", "update recovery_plans set id=77", "update recovery_plans set digest='x'", "update recovery_operations set key='x'",
                "insert into recovery_events (id, at, event, detail) overriding system value values (99,'','x','{}')", "insert into recovery_events (at, event, detail, job, lease_no) values ('','x','{}',1,1)",
                f"update jobs set status='finished' where id={n}", f"update jobs set status='queued' where id={n}", f"update jobs set status='running' where id={late}",
                f"update jobs set status='finished' where id={late}", "create function f() returns int language sql as 'select 1'"):
        assert refused(api, sql), sql
    assert not refused(api, f"update jobs set status='cancelled' where id={late}")
    assert Jobs(s.connect(a, "api")).stop(late, "Sam Sample")["status"] == STOPPED


def test_a_user_who_can_add_functions_is_not_accepted(s, a):
    s.sql(f"grant create on schema {s.schema} to {db.API}")
    with pytest.raises(DexraflowError, match="can add functions"):
        s.connect(a, "api")()


def test_the_lease_is_renewed_in_the_background_and_carries_the_wish_to_stop(s, a):
    jobs, n, number = job(s, a)
    s.sql("update jobs set lease_until = clock_timestamp() + interval '1 second'")
    with Lease(Jobs(s.connect(a)), n, number, every=0.1) as lease:
        time.sleep(1.3)
        assert not lease.lost and lease.stop() == "" and s.sql("select lease_until > clock_timestamp() + interval '100 seconds' from jobs")[0][0]
        jobs.stop(n, "Sam Sample")
        time.sleep(0.4)
        assert lease.stop() == "Sam Sample stopped it"
        s.sql("update jobs set lease_no = lease_no + 1")
        time.sleep(0.4)
        assert lease.lost and "no longer holds" in lease.stop()


def test_a_long_write_of_the_customer_does_not_cost_a_worker_its_job(s, a):
    jobs, n, number = job(s, a)
    other = db.Connection(s.worker, a, s.schema)
    other.begin()                                                           # holds the customer's row
    t = time.monotonic()
    assert jobs.renew(n, number) == "" and time.monotonic() - t < 2
    other.execute("rollback")


# ---------------------------------------------------------------- the five methods where a mistake means a double write
def test_a_contact_is_held_by_one_worker_until_its_lease_ends(s, a):
    ledgers = [worker(s, a) for _ in range(6)]
    claims = [x.claim(RECORD, 1001) for x in ledgers]          # kept: Python ends one that nobody holds any more
    held = together(6, lambda i: claims[i].__enter__())
    assert sum(isinstance(x, str) for x in held) == 1 and sum(isinstance(x, DexraflowError) and x.code == "DX503" for x in held) == 5
    first = ledgers[next(i for i, x in enumerate(held) if isinstance(x, str))]
    ends(s, first)
    again = [x for x in ledgers if x is not first]
    claims = [x.claim(RECORD, 1001) for x in again]
    held = together(5, lambda i: claims[i].__enter__())
    assert sum(isinstance(x, str) for x in held) == 1


def test_one_plan_is_approved_moved_and_attempted_once(s, a, tmp_path):
    w = in_postgres(s, a, World(tmp_path))
    w.ran()
    plan = w.planned()
    ledgers = [worker(s, a, lambda: w.now) for _ in range(8)]
    said = together(8, lambda i: w.engine(writes=False, ledger=ledgers[i]).approve(plan["id"], f"Person {i}", plan["digest"]))
    assert len({x["approval"]["by"] for x in said if isinstance(x, dict)}) == 1
    assert [e["event"] for e in w.ledger.events(plan["id"])].count("plan_approved") == 1
    ran = together(8, lambda i: w.engine(ledger=ledgers[i]).apply(plan["id"]))
    assert sum(isinstance(x, dict) and x["status"] == L.DONE for x in ran) >= 1 and len(w.hubspot.writes) == 1, ran


def test_the_same_proposal_made_by_many_at_once_is_one_plan(s, a, tmp_path):
    w = in_postgres(s, a, World(tmp_path))
    w.ran()
    ledgers = [worker(s, a, lambda: w.now) for _ in range(8)]
    made = together(8, lambda i: w.engine(writes=False, ledger=ledgers[i]).plan(w.policy, "7001"))
    assert {x[0]["id"] for x in made} == {1001} and sum(x[2] for x in made) == 1 and len(w.ledger.plans()) == 1


def test_an_approval_that_did_not_name_a_failed_step_is_asked_for_again_and_the_review_names_it(s, a, tmp_path, monkeypatch):
    w = in_postgres(s, a, inquiry(tmp_path, [(SAVE, None), (DEAL, FULL)], direct=True, deal=dict(MAIL)))
    old = as_written_before(w, monkeypatch, lambda w: w.approved())
    with pytest.raises(Refused, match="the plan does not say that"):
        w.engine().apply(old["id"])
    old = as_written_before(w, monkeypatch, lambda w: w.approved())
    plan, _, new = w.engine(writes=False).plan(w.policy, "7001")
    assert new and (plan["status"], w.ledger.plan(old["id"])["status"]) == (L.WAITING, L.INVALIDATED) and not w.slack.writes
    shown = views.review(w.ledger.plan(plan["id"]))
    assert CHECK in str(shown["changes"][0]["evidence"]) and f"n8n step {DEAL}: failed" in shown["not_covered"][0]


def test_an_approved_batch_that_did_not_name_a_failed_step_is_asked_for_again_and_the_review_names_it(s, a, tmp_path, monkeypatch):
    w = in_postgres(s, a, BatchWorld(tmp_path))
    w.batch(2, fails=(1, 2), goes_on=True)
    with_sheet(w, executionStatus="error", error={**FULL, "context": {"itemIndex": 0}}, data=None).update(status="error", finished=False)
    old, new = as_written_before(w, monkeypatch, lambda w: w.approved_batch()), w.proposed()
    assert new["id"] != old["id"] and {w.ledger.plan(n)["status"] for n in old["plans"]} == {L.INVALIDATED}
    shown = views.batch_review(w.engine(writes=False), new, [w.ledger.plan(n) for n in new["plans"]])
    assert f"n8n step {SHEET}: failed" in shown["not_covered"][0]


def test_many_different_plans_at_once_get_numbers_without_gaps(s, a, tmp_path):
    w = in_postgres(s, a, World(tmp_path))
    for i in range(8):
        w.hubspot.add_contact(str(600 + i), w.now, email=f"lead{i}@example.com")
        w.ran(str(7100 + i), contact=str(600 + i), lead={"email": f"lead{i}@example.com"})
    ledgers = [worker(s, a, lambda: w.now) for _ in range(8)]
    made = together(8, lambda i: w.engine(writes=False, ledger=ledgers[i]).plan(w.policy, str(7100 + i)))
    assert sorted(x[0]["id"] for x in made) == list(range(1001, 1009)), made


def test_the_note_about_a_write_is_there_before_the_request_goes_out(s, a, tmp_path):
    """Seen from another connection, so it was committed, and with a commit that waits for the disk."""
    w = in_postgres(s, a, World(tmp_path))
    w.ran()
    n, real, seen = w.approved()["id"], w.hubspot.request, []

    def request(method, url, **kw):
        if method == "PATCH":
            seen.append(s.sql("select result, job is not null from recovery_attempts"))
        return real(method, url, **kw)
    w.hubspot.request = request
    w.engine().apply(n)
    assert seen == [[(L.INTENT, True)]] and w.ledger._c.execute("show synchronous_commit").fetchone()[0] == "on"


# ---------------------------------------------------------------- a worker that dies or freezes
def test_a_worker_that_wakes_up_in_a_batch_does_nothing_more(s, a, tmp_path):
    w = BatchWorld(tmp_path)
    w.batch(4, fails=(1, 2, 3, 4), at=STEPS[1], wrote=())
    in_postgres(s, a, w)
    w.approved_batch()
    first, second, real, done = w.ledger, worker(s, a, lambda: w.now), w.hubspot.request, []

    def request(method, url, **kw):
        out = real(method, url, **kw)
        if method == "PATCH" and not done:                 # frozen right after the first request, until another worker has done everything
            ends(s, first)
            done.append(len(w.hubspot.writes))
            w.now += timedelta(seconds=200)
            done.append(w.batches(ledger=second).apply(1))
            done.append(len(w.hubspot.writes))
        return out
    w.hubspot.request = request
    with pytest.raises(LeaseLost):                         # which tells the worker to drop the job, without a word in the ledger
        w.batches(ledger=first).apply(1)
    assert len(w.hubspot.writes) == done[2], "the first worker wrote after it was replaced"
    assert not s.sql("select id from recovery_events where job = %s and id > (select min(id) from recovery_events where job = %s)", (first.lease[0], second.lease[0]))
    after = {p["body"]["workflow"]["lead"]: p["status"] for p in second.plans()}
    assert after == {1: L.FAILED, 2: L.DONE, 3: L.DONE, 4: L.DONE}         # what the first one had not begun needs a new look and a new approval
    assert [x["result"] for p in second.plans() if p["status"] == L.FAILED for x in second.attempts(p["body"]["actions"][0]["key"])] == [L.ACCEPTED]


def test_a_frozen_worker_that_was_cancelled_writes_nothing_more(s, a, tmp_path):
    w = in_postgres(s, a, World(tmp_path, "full-handoff.yaml"))
    w.edit("approval_expiry_minutes: 30", "approval_expiry_minutes: 1000")
    w.ran()
    n = w.approved()["id"]
    first, second, real = w.ledger, worker(s, a, lambda: w.now), w.hubspot.request

    def request(method, url, **kw):
        out = real(method, url, **kw)
        if method == "PATCH" and len(w.hubspot.writes) == 1 and first.lease:
            ends(s, first)
            w.engine(writes=False, ledger=second).reject(n, "Sam Sample", cancel=True)
        return out
    w.hubspot.request = request
    with pytest.raises(DexraflowError):
        w.engine(ledger=first).apply(n)
    assert len(w.hubspot.writes) == 1 and second.plan(n)["status"] == L.UNRESOLVED


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot kill in this way")
def test_a_killed_process_leaves_no_half_write_and_its_contact_is_free_after_the_lease(s, a):
    _, n, number = job(s, a, "test")
    many = multiprocessing.get_context("spawn")
    ready = many.Event()
    p = many.Process(target=pg_server.claims_and_dies, args=(s.worker, s.schema, a, n, number, ready), daemon=True)
    p.start()
    assert ready.wait(30)
    os.kill(p.pid, signal.SIGKILL)
    p.join(10)
    other = worker(s, a)
    with pytest.raises(DexraflowError, match="Another job"):
        other.claim(RECORD, 1001).__enter__()
    s.sql("update jobs set lease_until = clock_timestamp() - interval '1 second' where id = %s", (n,))
    with other.claim(RECORD, 1001):
        assert [e["event"] for e in other.events()] == ["claim_taken_over"]


def test_a_lost_connection_is_opened_again_and_an_unusable_database_is_an_ordinary_error(s, a):
    ledger = worker(s, a)
    ledger.event("one")
    s.sql(f"select pg_terminate_backend(pid) from pg_stat_activity where usename = '{db.WORKER}' and pid <> pg_backend_pid() and query like %s", (f"%{s.schema}%",))
    s.sql("select pg_terminate_backend(%s)", (ledger._c._c.info.backend_pid,))
    with pytest.raises(DexraflowError) as e:
        ledger.event("two")
    assert e.value.code == "DX502" and s.owner.split()[0] not in str(e.value)
    ledger.event("three")
    assert [x["event"] for x in ledger.events()] == ["one", "three"]
