"""The API and the worker together: from a failed execution to a verified correction."""
import json

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
from pg_server import owner_dsn  # noqa: E402
from server_world import ServerWorld  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")


@pytest.fixture
def w(tmp_path):
    world = ServerWorld(tmp_path)
    yield world
    world.close()


def test_from_a_failed_execution_to_a_verified_batch(w):
    c = w.ready()
    c.gtm.batch(4, fails=(2, 3))
    target = c.planned()
    assert target.startswith("RB-")
    before = len(c.gtm.hubspot.writes) if hasattr(c.gtm.hubspot, "writes") else None
    r = c.approver.approve(target)
    assert r.status_code == 200, r.text
    assert {p["status"] for p in r.json()["plans"]} == {"approved"}
    done = c.apply(target)
    assert done["status"] == "finished", done
    print(done, before)
    assert {x["status"] for x in done["leads"] if x["plan"]} == {"recovered"}


# ------------------------------------------------------------ jobs that go wrong
def detection(c):
    return c.world.pg.sql("select status, result from jobs where tenant = %s and kind = 'detect' order by id desc limit 1", (c.tenant,))[0]


def looked(c):
    status, result = detection(c)
    return status, json.loads(result)


def test_failures_are_found_and_planned_without_anybody_asking(w):
    c = w.ready()
    c.gtm.batch(3, fails=(2,))
    w.work()
    status, result = looked(c)
    assert status == "waiting" and result["planned"] == ["RB-1"] and not result["problem"] and not c.gtm.hubspot.writes and not c.approvals()
    w.pg.sql("update jobs set not_before = clock_timestamp()")
    w.work()
    assert looked(c)[1]["planned"] == [] and looked(c)[1]["waiting"] == ["RB-1"]              # not a second time
    c.approver.call("POST", "/v1/recovery/batches/RB-1/reject", {})
    w.pg.sql("update jobs set not_before = clock_timestamp()")
    w.work()
    assert looked(c)[1]["left"][0]["why"] == "decided" and not looked(c)[1]["planned"]


@pytest.mark.parametrize("fault", ["n8n is down", "an error nobody thought of"])
def test_a_look_that_fails_says_so_and_comes_again(w, fault, monkeypatch):
    c = w.ready()
    c.gtm.batch(3, fails=(2,))
    if fault == "n8n is down":
        c.gtm.n8n.answer = lambda *a: (_ for _ in ()).throw(__import__("requests").ConnectionError("made-up-secret-value"))
    else:
        monkeypatch.setattr("dexraflow.recovery.service.RecoveryService.detect", lambda *a, **k: {}["ada@example.com"])
    w.work()
    status, result = looked(c)
    assert status == "waiting" and result["problem"] and result["code"].startswith("DX") and "made-up-secret" not in str(result) and "ada@" not in str(result)


def test_a_worker_with_a_wrong_clock_takes_no_job(w, monkeypatch):
    """A slow one would use an approval that is over. A fast one would give up too early on a write that is still on its way."""
    from dexraflow.server import worker as W
    from dexraflow.util import utcnow
    setup, done = w.setup, []
    setup.clock = utcnow
    monkeypatch.setattr(W, "next_jobs", lambda *_: [(1, 1)] if not done else [])
    monkeypatch.setattr(W, "do", lambda *_: done.append(1) or True)
    for ahead, jobs in ((-300, 0), (300, 0), (3, 1)):
        monkeypatch.setattr(W, "clock_ahead", lambda _: ahead)
        assert W.once(setup) == jobs


def test_an_error_nobody_thought_of_ends_a_job_at_once(w, monkeypatch):
    c = w.ready()
    monkeypatch.setattr("dexraflow.recovery.service.RecoveryService.plan", lambda *a, **k: {}["ada@example.com"])
    j = c.job(c.operator, "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"})
    assert j["status"] == "failed" and j["result"]["code"] == "DX901" and "ada@" not in str(j)


def test_an_event_only_brings_the_next_look_forward(w):
    c = w.ready()
    w.work()
    c.gtm.batch(3, fails=(2,))
    key = w.admin.add_key(c.tenant, c.operator.id, "n8n", ["events"])
    body = {"execution": "7001", "workflow": "lead_qualification"}
    first, again = (w.call(key, "POST", "/v1/executions/events", body) for _ in range(2))
    assert first.status_code == 202 and len(first.json()["jobs"]) == 1
    assert w.pg.sql('select count(*) from jobs where strpos(request, %s) > 0', ('"once": true',))[0][0] <= 2 and again.status_code == 202
    assert w.call(key, "POST", "/v1/executions/events", {**body, "workflow": "another"}).status_code == 404
    assert w.call(key, "GET", "/v1/recovery/plans").status_code == 403 and w.call(key, "POST", "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"}).status_code == 403
    w.pg.sql("update jobs set not_before = clock_timestamp()")
    w.work()
    assert c.operator.call("GET", "/v1/recovery/plans").json()["plans"] and not c.approvals()
    assert w.pg.sql("select count(*) from jobs where status = 'waiting'")[0][0] == 1                 # the hint made no look that repeats itself


def test_a_policy_that_is_switched_off_or_replaced_ends_its_plans_and_its_look(w):
    c = w.ready()
    c.gtm.batch(3, fails=(2,))
    target = c.planned()
    c.approver.approve(target)
    text = c.gtm.path.read_text().replace("Follow up with the new lead", "Call the new lead")
    assert c.admin.call("POST", "/v1/policies", {"text": text}).status_code == 201
    assert {p["status"] for p in c.ledger().plans()} == {"cancelled"}
    r = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
    assert r.status_code == 409 and not c.gtm.hubspot.writes
    w.pg.sql("update jobs set not_before = clock_timestamp()")
    w.work()
    assert w.pg.sql("select count(*) from jobs where kind = 'detect' and status = 'waiting'")[0][0] == 1
    assert c.admin.call("POST", f"/v1/policies/{c.policy}/disable").json()["enabled"] is False
    assert c.operator.call("POST", "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"}).json()["reason"] == "policy_off"
    w.pg.sql("update jobs set not_before = clock_timestamp()")
    w.work()
    assert w.pg.sql("select count(*) from jobs where kind = 'detect' and status = 'waiting'")[0][0] == 0


def test_a_worker_that_is_restarted_goes_on_with_the_leads_that_are_left(w):
    c = w.ready()
    c.gtm.batch(4, fails=(1, 2, 3, 4))
    target = c.planned()
    c.approver.approve(target)
    r = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
    ask = c.gtm.hubspot.answer

    def answer(method, path, kw):
        if method == "PATCH":
            w.setup.ending.set()
        return ask(method, path, kw)
    c.gtm.hubspot.answer = answer
    w.work()
    c.gtm.hubspot.answer = ask
    assert [p["status"] for p in c.ledger().plans()].count("recovered") == 1
    w.work(w.worker())
    j = c.operator.call("GET", f"/v1/jobs/{r.json()['id']}").json()
    assert j["status"] == "finished" and {x["status"] for x in j["leads"]} == {"recovered"}, j


def test_what_was_interrupted_can_be_closed_by_a_person(w):
    from dexraflow.testing.recovery_sim import Crash
    c = w.ready()
    c.gtm.batch(2, fails=(1, 2))
    target = c.planned()
    c.approver.approve(target)
    c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
    ask = c.gtm.hubspot.answer

    def answer(method, path, kw):
        if method == "PATCH":
            raise Crash()
        return ask(method, path, kw)
    c.gtm.hubspot.answer = answer
    with pytest.raises(Crash):
        w.work()
    c.gtm.hubspot.answer = ask
    w.pg.sql("update jobs set status = 'cancelled', lease_until = null where kind = 'apply'")          # nobody looks after it any more
    r = c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "looked at it"})
    assert r.status_code == 202 and r.json()["kind"] == "close"
    w.work()
    states = {p["status"] for p in c.ledger().plans()}
    assert states == {"unresolved", "cancelled"} and len(c.gtm.hubspot.writes) == 1, (states, c.operator.call("GET", f"/v1/jobs/{r.json()['id']}").json())


def test_missed_outcomes_of_successful_executions_are_found_when_the_policy_says_so(w):
    c = w.ready()
    c.gtm.batch(3, fails=(2,), goes_on=True)                                                          # n8n: success
    w.work()
    assert looked(c)[1]["planned"] == [] and looked(c)[1]["confirmed"] == []
    text = c.gtm.path.read_text().replace("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    assert c.admin.call("POST", "/v1/policies", {"text": text}).status_code == 201
    w.work()
    assert looked(c)[1]["planned"] and not c.gtm.hubspot.writes


def test_everyone_can_see_how_the_look_is_doing_and_what_it_leaves_to_a_person(w):
    c = w.ready()
    c.gtm.batch(3, fails=(2,), error={"message": "timeout of 10000ms exceeded", "code": "ECONNABORTED"}, at="Create follow-up task")
    look = lambda: c.operator.call("GET", "/v1/policies").json()["policies"][0]["last_look"]     # noqa: E731
    assert look() is None
    w.work()
    assert look()["looked_at"] and not look()["problem"]
    assert {x["action"] for x in look()["for_a_person"]} >= {"create_follow_up_task"}, look()
    assert "example.com" not in str(look()) and "confirmed" not in look()


def test_a_policy_that_is_switched_on_again_is_looked_at_again(w):
    c = w.ready()
    w.work()
    c.admin.call("POST", f"/v1/policies/{c.policy}/disable")
    w.pg.sql("update jobs set not_before = clock_timestamp()")
    w.work()
    assert detection(c)[0] == "cancelled"
    c.gtm.batch(3, fails=(2,))
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()}).status_code == 201
    w.work()
    assert c.operator.call("GET", "/v1/recovery/plans").json()["plans"], detection(c)


def test_a_confirmed_execution_is_not_read_at_every_look(w):
    c = w.ready()
    text = c.gtm.path.read_text().replace("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    assert c.admin.call("POST", "/v1/policies", {"text": text}).status_code == 201
    c.gtm.batch(3, fails=(), goes_on=True)
    w.work()
    assert looked(c)[1]["confirmed"] == ["7001"], looked(c)
    asked, ask = [], c.gtm.hubspot.request
    c.gtm.hubspot.request = lambda method, url, **kw: (asked.append(url), ask(method, url, **kw))[1]
    w.pg.sql("update jobs set not_before = clock_timestamp()")
    w.work()
    assert looked(c)[1]["confirmed"] == ["7001"] and not [x for x in asked if "/objects/" in x], asked


# ------------------------------------------------------------ the worker's own settings
@pytest.mark.parametrize("value, together", [("1", True), ("", False), ("yes", False)])
def test_the_faster_reading_is_a_setting_of_the_worker(tmp_path, monkeypatch, value, together):
    from dexraflow.recovery.together import at_once
    from dexraflow.server import run, worker
    from dexraflow.server.restore import Guard
    from dexraflow.server.vault import make_key
    make_key(tmp_path)
    monkeypatch.setattr(Guard, "start", lambda self: ("made-up", "local"))
    for name, v in {"DEXRAFLOW_WORKER_DSN": "dbname=none", "DEXRAFLOW_APPROVERS": str(tmp_path / "approvers.json"), "DEXRAFLOW_JOURNAL": str(tmp_path / "journal"),
                    "DEXRAFLOW_WORKER_KEY": str(tmp_path / "worker.key"), "DEXRAFLOW_ENVIRONMENT": "", "DEXRAFLOW_TEST_ACCOUNTS": "", "DEXRAFLOW_READ_TOGETHER": value}.items():
        monkeypatch.setenv(name, v)
    started = []
    monkeypatch.setattr(worker, "serve", started.append)
    monkeypatch.setattr(run.signal, "signal", lambda *a: None)
    assert run.worker(local=True) == 0
    assert started[0].engine == ({"together": at_once} if together else {})
