"""What has to be done once a day, the copy of the audit log, and one contact who is to be forgotten."""
import json
from datetime import timedelta

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
from batch_world import T0, lead  # noqa: E402
from made_up_s3 import MadeUpS3, NoAnswer, S3Error  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from server_world import ServerWorld  # noqa: E402

from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.server import admin as A  # noqa: E402
from dexraflow.server import audit_copy as C  # noqa: E402
from dexraflow.server import upkeep as U  # noqa: E402
from dexraflow.server.approvals import Journal  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
VALUE = "61.0625"                        # the score of one lead


@pytest.fixture
def w(tmp_path):
    world = ServerWorld(tmp_path)
    yield world
    world.close()


def everything(w, tenant):
    return "".join(str(w.pg.sql(f"select * from {t} where tenant=%s", (tenant,))) for t in ("jobs", "recovery_plans", "recovery_operations", "recovery_batches", "recovery_events", "recovery_attempts", "audit_log"))


def interrupted(c, eid="7001", first=1):
    """A plan that was approved and begun, and whose worker ended. Its number."""
    c.gtm.batch(2, eid, fails=(2,), leads=[lead(first), lead(first + 1, qualification_score=61.0625)])
    target = c.planned(eid)
    assert c.approver.approve(target).status_code == 200
    n = c.approvals()[-1]["id"]
    c.world.pg.sql("update recovery_plans set status='applying' where tenant=%s and id=%s", (c.tenant, n))
    return n


def daily(w, days=0, **more):
    said = []
    bad = U.daily(w.pg.worker, w.pg.schema, Journal(w.journal), "staff Kim Keeper", clock=lambda: w.now() + timedelta(days=days), out=said.append, **more)
    return bad, "\n".join(said)


# ------------------------------------------------------------ every day
def test_an_interrupted_plan_does_not_keep_its_values_for_ever(w):
    c = w.ready()
    n = interrupted(c)
    assert daily(w, 29) == (0, f"Customer {c.tenant}: 0 interrupted plans closed, the values of 0 records removed, 0 lines of the audit log copied")
    assert c.ledger().plan(n)["status"] == "applying"
    bad, said = daily(w, 31)
    p = c.ledger().plan(n)
    assert not bad and "1 interrupted plans closed" in said and p["status"] == "unresolved" and "nobody looked" in p["result"], (said, p)      # not "failed": nobody knows
    assert any(e["what"] == "cancelled" and e["target"] == f"RP-{n}" for e in Journal(w.journal).entries(c.tenant))      # and its approval is over
    assert not c.gtm.hubspot.writes and VALUE in everything(w, c.tenant)
    w.pg.sql("update jobs set finished_at = finished_at - interval '200 days' where finished_at is not null")
    assert daily(w, 200)[0] == 0 and VALUE not in everything(w, c.tenant)
    assert daily(w, 200)[1].count(": 0 interrupted plans closed, the values of 0 records removed") == 1       # twice does no harm


def test_what_a_worker_is_at_is_left_for_the_next_day(w):
    c = w.ready()
    n = interrupted(c)
    w.pg.sql("insert into jobs (tenant, kind, status, request, by_whom, lease_no, lease_until) values (%s, 'apply', 'running', '{}', 'x', 1, now() + interval '1 minute')", (c.tenant,))
    bad, said = daily(w, 31)
    assert bad == 1 and f"Still open: RP-{n}" in said and c.ledger().plan(n)["status"] == "applying" and not w.pg.sql("select 1 from jobs where kind='close'")
    w.pg.sql("update jobs set status='finished', lease_until=null where kind='apply'")
    assert daily(w, 31)[0] == 0 and c.ledger().plan(n)["status"] == "unresolved"


def test_the_problem_of_one_customer_keeps_no_other_from_it(w, monkeypatch):
    a, b = w.ready("Customer A"), w.ready("Customer B")
    interrupted(a)
    n = interrupted(b)
    real = U.Upkeep.daily
    monkeypatch.setattr(U.Upkeep, "daily", lambda self, *x: real(self, *x) if self.tenant != a.tenant else (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
    bad, said = daily(w, 31)
    assert bad == 1 and f"Customer {a.tenant}: made up" in said and b.ledger().plan(n)["status"] == "unresolved"


def test_what_is_over_is_cleaned(w):
    w.ready()
    w.pg.sql("insert into invites (hash, note, ends_at) values ('a', 'old', now() - interval '31 days'), ('b', 'new', now() + interval '1 day')")
    daily(w)
    assert w.pg.sql("select hash from invites") == [("b",)]


def test_the_command_says_what_was_not_done(w, monkeypatch, capsys, tmp_path):
    c = w.ready()
    w.environment(monkeypatch)
    monkeypatch.delenv("DEXRAFLOW_OWNER_DSN")                   # what runs by itself each day has no right to change the tables
    said = []
    assert A.main(["daily"], said.append) == 0 and "was not copied: DEXRAFLOW_AUDIT_COPY is not set" in said[-1]
    monkeypatch.setenv("DEXRAFLOW_AUDIT_COPY", str(tmp_path / "missing"))
    assert A.main(["daily"], said.append) == 2 and "no folder" in capsys.readouterr().err
    (tmp_path / "copy").mkdir()
    monkeypatch.setenv("DEXRAFLOW_AUDIT_COPY", str(tmp_path / "copy"))
    monkeypatch.setattr(C, "SETTLED", 0)
    monkeypatch.setattr(C.copy, "__defaults__", (0,))
    assert A.main(["daily"], said.append) == 0 and " 0 lines of the audit log" not in said[-1]
    assert A.main(["audit-check"], said.append) == 0 and "lines compared" in said[-1]
    w.pg.sql("update audit_log set who='somebody else' where id=(select min(id) from audit_log)")
    assert A.main(["audit-check"], said.append) == 1 and "was changed" in said[-1] and c
    for wrong in (["daily", "--days", "0"], ["daily", "--interrupted", "0"]):
        assert A.main(wrong, said.append) == 1                   # each customer's line says it


# ------------------------------------------------------------ the copy of the audit log
@pytest.fixture(params=["folder", "s3"])
def store(request, tmp_path):
    if request.param == "folder":
        (tmp_path / "copy").mkdir()
        return C.open_copy(str(tmp_path / "copy"))
    return C.Bucket(MadeUpS3(page=2), "made-up-bucket", "audit")


def names(w, store, tenant):
    return store.names(f"{tenant:020d}")


def copied(w, store, tenant, settled=0):
    return C.copy(store, w.pg.audit, w.pg.schema, tenant, settled)


def checked(w, store, tenant):
    return C.check(store, w.pg.audit, w.pg.schema, tenant, Journal(w.journal))


def lines(w, tenant, n):
    for i in range(n):
        w.pg.sql("insert into audit_log (tenant, who, what, about) values (%s, 'somebody', 'made up', %s)", (tenant, f"line {i}"))


def test_the_copy_grows_by_what_is_new_and_holds_one_customer(w, store):
    a, b = w.pg.tenant("A"), w.pg.tenant("B")
    lines(w, a, 3)
    lines(w, b, 1)
    assert copied(w, store, a) == 3 and copied(w, store, a) == 0
    lines(w, a, 2)
    assert copied(w, store, a) == 2 and len(names(w, store, a)) == 2 and not names(w, store, b)
    assert checked(w, store, a) == (5, []) and checked(w, store, b) == (0, [])
    assert b'"customer": %d' % a in store.read(f"{a:020d}/{names(w, store, a)[0]}")


def test_a_long_log_goes_into_several_files(w, store, monkeypatch):
    monkeypatch.setattr(C, "PORTION", 2)
    a = w.pg.tenant("A")
    lines(w, a, 5)
    assert copied(w, store, a) == 5 and len(names(w, store, a)) == 3 and checked(w, store, a) == (5, [])


def test_what_is_too_young_waits(w, store):
    """A line gets its number before it can be seen: one with a lower number can still come."""
    a = w.pg.tenant("A")
    lines(w, a, 3)
    w.pg.sql("update audit_log set at = at - interval '10 minutes' where id <> (select min(id) + 1 from audit_log)")
    assert copied(w, store, a, C.SETTLED) == 1                  # also not the third, which is old enough: the second one is before it
    w.pg.sql("update audit_log set at = at - interval '10 minutes' where at > now() - interval '5 minutes'")
    assert copied(w, store, a, C.SETTLED) == 2 and checked(w, store, a) == (3, [])


@pytest.mark.parametrize("sql, words", [("update audit_log set who='nobody' where id=%s", "was changed"), ("update audit_log set at=at + interval '1 second' where id=%s", "was changed"),
                                        ("delete from audit_log where id=%s", "is gone")])
def test_whoever_owns_the_database_cannot_change_the_log_unnoticed(w, store, sql, words):
    a = w.pg.tenant("A")
    lines(w, a, 4)
    copied(w, store, a)
    second = w.pg.sql("select id from audit_log order by id offset 1 limit 1")[0][0]
    w.pg.sql(sql, (second,))
    assert checked(w, store, a) == (4, [f"Line {second} of the audit log {words}"])


def test_a_line_that_was_added_later_is_noticed(w, store):
    a, b = w.pg.tenant("A"), w.pg.tenant("B")
    lines(w, a, 1)
    lines(w, b, 1)                                              # takes a number in between
    lines(w, a, 1)
    copied(w, store, a)
    between = w.pg.sql("select id from audit_log where tenant=%s", (b,))[0][0]
    w.pg.sql("update audit_log set tenant=%s where tenant=%s", (a, b))
    assert checked(w, store, a) == (2, [f"Line {between} of the audit log was added later"])


def test_nothing_can_be_put_between_two_files_or_before_the_first(w, store):
    """Where an act was rolled back a number is free. Its date can be any."""
    a = w.pg.tenant("A")
    w.pg.sql("select nextval(pg_get_serial_sequence('audit_log', 'id'))")
    lines(w, a, 2)
    copied(w, store, a)
    w.pg.sql("select nextval(pg_get_serial_sequence('audit_log', 'id'))")
    lines(w, a, 1)
    copied(w, store, a)
    first, *_, last = [x for x, in w.pg.sql("select id from audit_log order by id")]
    assert checked(w, store, a) == (3, []) and len(names(w, store, a)) == 2
    for free in (first - 1, last - 1):
        w.pg.sql("insert into audit_log (id, tenant, who, what, at) overriding system value values (%s, %s, 'staff Kim Keeper', 'approver_listed', now() - interval '1 day')", (free, a))
    assert copied(w, store, a) == 0 and checked(w, store, a) == (3, [f"Line {n} of the audit log was added later" for n in (first - 1, last - 1)])


def test_a_customer_who_vanished_from_the_database_is_noticed(w, store):
    mine = [w.pg.tenant(x) for x in "ABCDE"]
    for t in mine:
        lines(w, t, 1)
        copied(w, store, t)
    a, b, c, d, e = mine
    j = Journal(w.journal)
    assert store.folders() == [f"{t:020d}" for t in mine] and C.vanished(store, mine, j) == []
    j.add("customer_removed", b)
    j.add("restored", 0, kept={str(a): 1, str(e): 1}, next=1000, next_customer=d)       # c came after the backup, and d after the restore
    assert C.vanished(store, [a], j) == [d, e]


def test_lines_that_a_restore_lost_are_no_forgery(w, store):
    a = w.pg.tenant("A")
    lines(w, a, 4)
    copied(w, store, a)
    ids = [x for x, in w.pg.sql("select id from audit_log order by id")]
    w.pg.sql("delete from audit_log where id > %s", (ids[1],))
    assert len(checked(w, store, a)[1]) == 2
    Journal(w.journal).add("restored", 0, kept={str(a): ids[1]}, next=ids[-1] + 1_000_000)
    assert checked(w, store, a) == (4, [])
    w.pg.sql("delete from audit_log where id = %s", (ids[0],))
    assert checked(w, store, a)[1] == [f"Line {ids[0]} of the audit log is gone"]        # what was in the backup has to be there


def test_a_changed_copy_is_noticed(w, tmp_path, monkeypatch):
    monkeypatch.setattr(C, "PORTION", 2)
    (tmp_path / "copy").mkdir()
    store, a = C.open_copy(str(tmp_path / "copy")), w.pg.tenant("A")
    lines(w, a, 6)
    copied(w, store, a)
    first, second, third = (tmp_path / "copy" / f"{a:020d}" / x for x in names(w, store, a))
    text = first.read_bytes()
    first.chmod(0o600)
    first.write_bytes(text.replace(b"somebody", b"nobody"))
    w.pg.sql("update audit_log set who='nobody' where id <= (select min(id) + 1 from audit_log)")      # the database too, so that both fit
    wrong = checked(w, store, a)[1]
    assert wrong == [f"The file {a:020d}/{second.name} does not follow the one before it"]
    first.write_bytes(b"{")
    assert any("cannot be read" in x for x in checked(w, store, a)[1])
    second.unlink()
    assert any(third.name in x for x in checked(w, store, a)[1])
    (first.parent / "note.txt").touch()
    with pytest.raises(DexraflowError, match="does not belong there"):
        checked(w, store, a)


def test_a_file_of_the_copy_is_never_replaced(w, store):
    name = f"{7:020d}/{1:012d}-{2:012d}"
    assert store.put(name, b"one") and not store.put(name, b"two") and store.read(name) == b"one"


def test_two_who_copy_at_the_same_time_make_one_copy(w, store, monkeypatch):
    a = w.pg.tenant("A")
    lines(w, a, 3)
    put, once = store.put, []

    def later(name, body):
        if not once:
            once.append(1)
            assert copied(w, store, a) == 3
        return put(name, body)
    monkeypatch.setattr(store, "put", later)
    assert copied(w, store, a) == 0 and checked(w, store, a) == (3, [])


def test_a_bucket_from_which_something_was_deleted_is_an_error(w):
    s3 = MadeUpS3()
    store, a = C.Bucket(s3, "made-up-bucket", "audit"), w.pg.tenant("A")
    lines(w, a, 2)
    copied(w, store, a)
    key, = s3.rows
    s3.rows[key].insert(0, ("v99", None))
    with pytest.raises(DexraflowError, match="deleted"):
        checked(w, store, a)
    s3.rows[key][0] = ("v99", b"another")
    with pytest.raises(DexraflowError, match="replaced"):
        copied(w, store, a)


@pytest.mark.parametrize("trouble", ["lost after", "lost before", S3Error(503, "SlowDown")])
def test_an_answer_that_got_lost_makes_no_second_file(w, trouble):
    s3 = MadeUpS3()
    s3.trouble["put"] = [trouble]
    store, a = C.Bucket(s3, "made-up-bucket", "audit"), w.pg.tenant("A")
    lines(w, a, 2)
    copied(w, store, a)
    assert checked(w, store, a) == (2, []) and len(s3.rows) == 1 and NoAnswer
    s3.trouble["list"] = [S3Error(403, "AccessDenied")]
    with pytest.raises(DexraflowError, match="403"):
        copied(w, store, a)


# ------------------------------------------------------------ one contact
def test_a_forgotten_contact_leaves_no_value_and_is_still_not_done_twice(w, monkeypatch):
    w.environment(monkeypatch)
    a, b = w.ready("Customer A"), w.ready("Customer B")
    for c in (a, b):
        c.gtm.batch(3, fails=(2, 3), leads=[lead(1), lead(2, qualification_score=61.0625), lead(3, qualification_score=62.0625)])
        target = c.planned()
        c.job(c.operator, "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"})
        assert c.approver.approve(target).status_code == 200 and c.apply(target)["status"] == "finished"
    writes, said = len(a.gtm.hubspot.writes), []
    assert VALUE in everything(w, a.tenant)
    n, data = next(x for x in w.pg.sql("select key, data from recovery_operations where tenant=%s", (a.tenant,)) if json.loads(x[1])["object_id"] == "1003")
    data = json.dumps({**json.loads(data), "observed": {"made_up": "1002"}})
    w.pg.sql("update recovery_operations set data=%s where tenant=%s and key=%s", (data, a.tenant, n))      # the same number as a value of somebody else
    assert A.main(["forget", str(a.tenant), "1002"], said.append) == 0 and "Remove them from HubSpot" in said[0]
    left = everything(w, a.tenant)
    assert VALUE not in left and VALUE in everything(w, b.tenant)              # nobody else, and no other customer
    assert "62.0625" in str(w.pg.sql("select data from recovery_plans where tenant=%s", (a.tenant,))) and w.pg.sql("select data from recovery_operations where tenant=%s and key=%s", (a.tenant, n)) == [(data,)]
    assert Journal(w.journal).entries(a.tenant)[-1]["what"] == "forgotten" and ("staff Kim Keeper", "forgot", "contact 1002") in w.pg.sql("select who, what, about from audit_log")
    j = a.job(a.operator, "/v1/recovery/plans", {"policy": a.policy, "execution": "7001"})
    assert not j["result"]["approve_with"] and len(a.gtm.hubspot.writes) == writes, json.dumps(j)
    assert A.main(["forget", str(a.tenant), "1002"], said.append) == 0                               # again


def test_a_lead_that_was_right_and_whose_execution_was_retried_is_forgotten_too(w, monkeypatch):
    """No plan names the first execution, and the ledger only knows the last one that was looked at. The answer of the job still shows the value."""
    w.environment(monkeypatch)
    a, b = w.ready("Customer A"), w.ready("Customer B")
    for c in (a, b):
        leads = [lead(1), lead(2, qualification_score=61.0625), lead(3)]
        c.gtm.batch(3, fails=(3,), at="Create follow-up task", leads=leads)
        c.job(c.operator, "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"})
        c.gtm.batch(3, "7002", fails=(3,), at="Create follow-up task", leads=leads, started=T0 + timedelta(minutes=5), mode="retry", retryOf="7001")
        c.job(c.operator, "/v1/recovery/inspect", {"policy": c.policy, "execution": "7002"})
        c.gtm.batch(1, "7003", leads=[lead(4)], started=T0 + timedelta(minutes=6))
        c.job(c.operator, "/v1/recovery/inspect", {"policy": c.policy, "execution": "7003"})
    results = lambda t: {json.loads(r)["execution"]: x is not None for r, x in w.pg.sql("select request, result from jobs where kind='inspect' and tenant=%s", (t,))}      # noqa: E731
    assert everything(w, a.tenant).count(VALUE) >= 2
    assert A.main(["forget", str(a.tenant), "1002"], print) == 0
    assert VALUE not in everything(w, a.tenant) and VALUE in everything(w, b.tenant)
    assert results(a.tenant) == {"7001": False, "7002": False, "7003": True} and all(results(b.tenant).values())      # and nobody else's


@pytest.mark.parametrize("kind, status, named", [("inspect", "queued", True), ("inspect", "running", True), ("plan", "running", True), ("detect", "running", True), ("detect", "waiting", False), ("inspect", "finished", False)])
def test_a_job_that_still_reads_the_contact_is_named(w, monkeypatch, kind, status, named):
    """It stores what it read when it ends, and that can be after this."""
    w.environment(monkeypatch)
    c, said = w.ready(), []
    w.pg.sql("delete from jobs")                           # the look that belongs to the policy: there is one for each customer
    n, = w.pg.sql("insert into jobs (tenant, kind, status, request, by_whom) values (%s, %s, %s, '{}', 'x') returning id", (c.tenant, kind, status))[0]
    assert A.main(["forget", str(c.tenant), "1002"], said.append) == int(named) and (f"Not from job {n}: " in said[-1]) == named, said


def test_a_job_of_a_paused_customer_waits_until_somebody_resumes_them(w, monkeypatch):
    w.environment(monkeypatch)
    c, said = w.ready(), []
    assert A.main(["pause", str(c.tenant)], print) == 0
    assert c.operator.call("POST", "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"}).status_code == 202
    w.work()
    assert A.main(["forget", str(c.tenant), "1002"], said.append) == 1 and "because the customer is paused" in said[-1] and "soon" not in said[-1], said


def test_a_plan_of_a_paused_customer_whose_worker_died_waits_until_somebody_resumes_them(w, monkeypatch):
    w.environment(monkeypatch)
    c, said = w.ready(), []
    c.gtm.batch(1, fails=(1,))
    n = int(c.planned()[3:])
    contact = str(c.ledger().plan(n)["body"]["record"]["id"])
    w.pg.sql("update recovery_plans set status='applying' where id=%s", (n,))
    w.pg.sql("insert into jobs (tenant, kind, status, request, by_whom, lease_no, lease_until) values (%s, 'apply', 'running', %s, 'x', 1, now() - interval '1 hour')", (c.tenant, json.dumps({"target": f"RP-{n}"})))
    A.main(["pause", str(c.tenant)], print)
    for _ in range(3):
        w.work()
        assert A.main(["forget", str(c.tenant), contact], said.append) == 1 and f"RP-{n}" in said[-1] and "because the customer is paused" in said[-1], said
    assert w.pg.sql("select count(*) from jobs where kind='close'") == [(1,)]        # and not one more each time
    A.main(["resume", str(c.tenant)], print)
    w.work()
    assert A.main(["forget", str(c.tenant), contact], said.append) == 0, said


def test_a_paused_customer_with_a_worker_that_is_alive_is_not_to_be_resumed(w, monkeypatch):
    w.environment(monkeypatch)
    c, said = w.ready(), []
    c.gtm.batch(1, fails=(1,))
    n = int(c.planned()[3:])
    contact = str(c.ledger().plan(n)["body"]["record"]["id"])
    w.pg.sql("update recovery_plans set status='applying' where id=%s", (n,))
    w.pg.sql("insert into jobs (tenant, kind, status, request, by_whom, lease_no, lease_until) values (%s, 'apply', 'running', %s, 'x', 1, now() + interval '3 minutes')", (c.tenant, json.dumps({"target": f"RP-{n}"})))
    A.main(["pause", str(c.tenant)], print)
    assert A.main(["forget", str(c.tenant), contact], said.append) == 1 and "a worker is at it" in said[-1] and "esume" not in said[-1]
    w.pg.sql("update jobs set status='finished', lease_until=null, finished_at=now() where kind='apply'")
    assert A.main(["forget", str(c.tenant), contact], said.append) == 0, said


@pytest.mark.parametrize("stored, gone", [('"1002"', True), ("1002", True), ('[{"contact": "1002"}]', True), ('{"leads": 1002}', True), ('{"leads": [null, 1002, {"contact": 1002}]}', True),
                                          ('{"leads": null, "x": "1002"}', False), ('{"leads": [{"contact": "11002"}]}', False)])
def test_whatever_a_job_stored_does_not_stop_forgetting(w, monkeypatch, stored, gone):
    w.environment(monkeypatch)
    for t in (one := w.pg.tenant("One"), w.pg.tenant("Another")):
        w.pg.sql("insert into jobs (tenant, kind, status, request, by_whom, result) values (%s, 'inspect', 'finished', '{\"execution\": \"1\"}', 'x', %s)", (t, stored))
    assert A.main(["forget", str(one), "1002"], print) == 0
    assert w.pg.sql("select result is null from jobs order by tenant") == [(gone,), (False,)]


def test_a_value_that_the_database_cannot_open_does_not_stop_forgetting(w, monkeypatch):
    """A NUL in what somebody typed into a form, for another lead of the same execution. Without this the server would stay held after a restore, too."""
    w.environment(monkeypatch)
    c = w.ready(edit=("{expected_from: source.status, one_of: [qualified, unqualified]}", "{expected_from: source.status}"))
    c.gtm.batch(3, fails=(3,), at="Create follow-up task", leads=[lead(1), lead(2, qualification_score=61.0625), lead(3, status="a\u0000b")])
    c.job(c.operator, "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"})
    assert "\\u0000" in w.pg.sql("select result from jobs where kind='inspect'")[0][0] and VALUE in everything(w, c.tenant)
    assert A.main(["forget", str(c.tenant), "1002"], print) == 0 and VALUE not in everything(w, c.tenant)
    assert A.main(["restored"], print) == 0


def test_an_open_plan_of_a_forgotten_contact_is_over(w, monkeypatch):
    w.environment(monkeypatch)
    c = w.ready()
    c.gtm.batch(3, fails=(2, 3), leads=[lead(1), lead(2, qualification_score=61.0625), lead(3)])
    target = c.planned()
    assert c.approver.approve(target).status_code == 200
    assert A.main(["forget", str(c.tenant), "1002"], print) == 0
    assert VALUE not in everything(w, c.tenant)
    c.apply(target)
    assert {p["body"]["record"]["id"]: p["status"] for p in c.ledger().plans()}["1002"] == "cancelled"
    assert "1002" not in str(c.gtm.hubspot.writes)


@pytest.mark.parametrize("wrong", ["ada@example.com", "", "1002 or 1", "1" * 21])
def test_only_a_number_of_a_contact_is_forgotten(w, monkeypatch, wrong):
    w.environment(monkeypatch)
    c = w.ready()
    assert A.main(["forget", str(c.tenant), wrong]) == 2 and not Journal(w.journal).entries(c.tenant)


def test_a_contact_is_noted_before_anything_is_taken_out(w, monkeypatch):
    """A backup still knows them. Without the note nobody would take them out of it again."""
    w.environment(monkeypatch)
    c = w.ready()
    c.gtm.batch(2, fails=(2,), leads=[lead(1), lead(2, qualification_score=61.0625)])
    c.planned()
    real = Journal.add_all
    monkeypatch.setattr(Journal, "add_all", lambda self, tenant, notes, *a: real(self, tenant, notes, *a) if tenant == 0 else (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
    monkeypatch.setattr(Journal, "add", lambda self, what, tenant, unless=None, **more: self.add_all(tenant, [{"what": what, **more}], unless))
    assert A.main(["forget", str(c.tenant), "1002"]) == 2 and VALUE in everything(w, c.tenant)
