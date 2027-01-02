"""The API and the worker together: from a failed execution to a verified correction."""
import json
from datetime import timedelta

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
import psycopg2  # noqa: E402
import requests  # noqa: E402
from batch_world import lead  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from server_world import Person, ServerWorld  # noqa: E402
from test_recovery_elsewhere import with_sheet  # noqa: E402
from test_recovery_only_when import TASK, hot_list, list_policy  # noqa: E402

from dexraflow.server import db  # noqa: E402
from dexraflow.server.approvals import CANCELLED, Journal, _unknown  # noqa: E402
from dexraflow.server.store import Store  # noqa: E402
from dexraflow.testing.fake_http import FakeResponse  # noqa: E402
from dexraflow.testing.recovery_sim import BEFORE, Fault  # noqa: E402
from dexraflow.util import parse_ts  # noqa: E402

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
    assert {p["status"] for p in c.ledger().plans()} == {"invalidated"}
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


def test_the_look_and_the_jobs_name_a_failed_step_that_the_policy_does_not_cover(w):
    c = w.ready()
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text().replace("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")}).status_code == 201
    c.gtm.batch(2, fails=(), goes_on=True)
    with_sheet(c.gtm, executionStatus="error", error={"message": "No row for lead2@example.com", "httpCode": "400"}, data=None).update(status="error", finished=False)
    w.work()
    look = c.operator.call("GET", "/v1/policies").json()["policies"][0]["last_look"]
    assert [(x["execution"], x["step"], x["leads"]) for x in look["failed_elsewhere"]] == [("7001", "Log to sheet", 2)] and "No row for <email> (HTTP 400)" in look["failed_elsewhere"][0]["error"]
    assert "example.com" not in str(look) and not look["waiting"] and not look["for_a_person"] and looked(c)[1]["confirmed"] == []


def test_a_field_that_the_source_no_longer_has_stays_in_the_look_after_the_execution_is_confirmed(w):
    c = w.ready()
    text = c.gtm.path.read_text().replace("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n").replace("{expected_from: source.status", "{expected_from: source.state, when_empty: leave_out")
    assert c.admin.call("POST", "/v1/policies", {"text": text}).status_code == 201
    c.gtm.batch(3, fails=(), goes_on=True)
    for _ in range(2):
        w.work()
        status, r = looked(c)
        assert r["confirmed"] == ["7001"] and [(x["execution"], x["field"], x["leads"]) for x in r["missing_fields"]] == [("7001", "qualification_status", 3)]
        assert "That is not the same as empty" in r["missing_fields"][0]["why"]
        w.pg.sql("update jobs set not_before = clock_timestamp()")
    c.gtm.n8n.request, real = lambda *a, **kw: FakeResponse(500, {}), c.gtm.n8n.request
    w.work()
    assert looked(c)[1]["problem"] and looked(c)[1]["missing_fields"]           # a look that failed forgets nothing
    c.gtm.n8n.request = real
    look = c.operator.call("GET", "/v1/policies").json()["policies"][0]["last_look"]
    assert look["missing_fields"] and "confirmed" not in look and "example.com" not in str(look)


def test_a_plan_says_to_the_reviewer_what_it_leaves_as_it_is(w):
    c = w.ready()
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text().replace("{expected_from: source.status", "{expected_from: source.status, when_empty: leave_out")}).status_code == 201
    c.gtm.batch(2, fails=(2,), leads=[lead(1), lead(2, status=None)])
    w.work()
    n = c.operator.call("GET", "/v1/recovery/plans").json()["plans"][0]["id"]
    rows = c.operator.call("GET", f"/v1/recovery/plans/{n}").json()["review"]["not_fixed"]
    assert rows[0] == {"label": "Update contact properties", "why": "qualification_status is left as it is: source.status is empty."} and rows[1]["label"] == "Later" and "counts as finished" in rows[1]["why"]


def test_a_lead_for_whom_a_step_is_not_due_is_left_alone_and_the_answer_says_so(w):
    c = w.ready()
    c.gtm.path.write_text(list_policy(TASK))
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()}).status_code == 201
    hot_list(c.gtm, ["hot", "warm", "cold"], "healthy", TASK)
    while w.work():
        pass
    looks = [x["last_look"] for x in c.operator.call("GET", "/v1/policies").json()["policies"] if x["name"] == "hot_leads"]
    assert looks[0]["looked_at"] and all(not x["waiting"] and not x["for_a_person"] and not x["only_seen"] and not x["problem"] for x in looks) and not c.ledger().plans()
    j = c.job(c.operator, "/v1/recovery/plans", {"policy": "hot_leads", "execution": "7001"})
    assert [(x["position"], x["state"]) for x in j["result"]["without_plan"]] == [(1, "complete"), (2, "not_due"), (3, "not_due")]
    assert "only when source.tier is hot, and it is not" in j["result"]["without_plan"][1]["why"]
    hot_list(c.gtm, ["hot", "warm", "hot"], "early", TASK)
    c.gtm.path.write_text(list_policy(TASK).replace("check_successful: true}", "check_successful: true, accept_failures_of: [Enrich]}"))
    c.gtm.hubspot.tasks.clear()
    c.gtm.n8n.executions["7002"] = {**c.gtm.n8n.executions.pop("7001"), "id": "7002"}
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()}).status_code == 201
    c.job(c.operator, "/v1/recovery/plans", {"policy": "hot_leads", "execution": "7002"})
    b = c.operator.call("GET", "/v1/recovery/batches/RB-1").json()
    assert [x["lead"] for x in b["not_due"]] == [2] and b["review"]["not_recovered"] == [] and len(b["plans"]) == 2
    assert b["plans"][0]["review"]["changes"][0]["only_when"] == "only when source.tier is hot (here: \"hot\"). Decided in n8n at 'Hot?'."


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


# ------------------------------------------------------------ the same request again, after the first one ended half-way
def other(c, n=1):
    """The policy's text, with other words in it."""
    return c.gtm.path.read_text().replace("Follow up with the new lead", f"Call the new lead {n}")


def cancellations(c):
    return [(e["target"], e["plan"]) for e in Journal(c.world.journal).entries(c.tenant) if e["what"] == CANCELLED]


def lines(w, what):
    return [r[0] for r in w.pg.sql("select about from audit_log where what=%s order by id", (what,))]


def reject(who, target, **headers):
    r = who.call("POST", f"/v1/recovery/{'plans' if target.startswith('RP') else 'batches'}/{target}/reject", {}, **headers)
    return r.status_code, r.json().get("reason")


@pytest.fixture
def fails(monkeypatch):
    """fails("words"): the database refuses the next statement that has these words, once."""
    run = db.Connection._run

    def once(words):
        left = [words]

        def broken(self, sql, args=()):
            if left and left[0] in sql:
                left.pop()
                raise psycopg2.OperationalError("made up")
            return run(self, sql, args)
        monkeypatch.setattr(db.Connection, "_run", broken)
        return left
    return once


@pytest.mark.parametrize("instead", [True, False])
@pytest.mark.parametrize("where", ["the journal", "the journal, after it was written", "the plans", "the audit log"])
def test_storing_a_policy_again_finishes_what_the_first_try_left(w, monkeypatch, fails, where, instead):
    """It was stored, and then the journal or the database failed. The second try found it stored, and left the plans of the old one open and approved."""
    c = w.ready()
    c.gtm.batch(1, fails=(1,))
    assert c.approver.approve(c.planned()).status_code == 200
    body = {"text": other(c), **({"instead_of": 1} if instead else {})}
    if where.startswith("the journal"):
        add_all, tries = w.settings.journal.add_all, []

        def lost(*a, **k):
            tries.append(1)
            if where != "the journal" or len(tries) > 1:
                add_all(*a, **k)
            if len(tries) == 1:
                raise _unknown("made up")
        monkeypatch.setattr(w.settings.journal, "add_all", lost)
    else:
        left = fails("update recovery_plans set status" if where == "the plans" else "insert into audit_log")
    assert c.admin.call("POST", "/v1/policies", body).status_code == 503
    again = c.admin.call("POST", "/v1/policies", body)
    assert again.status_code == 201 and again.json()["enabled"] and (where.startswith("the journal") or not left)
    plan = c.ledger().plans()[0]
    assert (plan["status"], plan["result"]) == ("invalidated", "its policy was changed") and len(cancellations(c)) == 1 and not c.approvals()
    assert lines(w, "policy_stored") == [f"{c.policy} version {n + 1}" for n in range(len(w.pg.sql("select 1 from policy_versions")))]
    assert c.admin.call("POST", "/v1/policies", body).status_code == 201                              # and a third one has nothing left to do
    assert len(cancellations(c)) == 1 and w.pg.sql("select count(*) from recovery_events where event='plan_invalidated'")[0][0] == 1


def test_a_plan_that_stayed_open_for_long_is_noted_again(w, fails):
    """The number of a plan is covered only for approvals that began until two minutes after the note. Somebody can have approved since."""
    c = w.ready()
    c.gtm.batch(1, fails=(1,))
    c.planned()
    fails("update recovery_plans set status")
    assert c.admin.call("POST", "/v1/policies", {"text": other(c), "instead_of": 1}).status_code == 503
    c.gtm.now += timedelta(minutes=3)
    assert c.admin.call("POST", "/v1/policies", {"text": other(c), "instead_of": 1}).status_code == 201
    assert len(cancellations(c)) == 2 and len(set(cancellations(c))) == 1


def test_the_look_proposes_anew_what_only_waited_when_the_policy_was_changed(w):
    """Nobody decided about these leads. What a person rejected or approved stays decided."""
    c = w.ready()
    for eid in ("7001", "7002", "7003"):
        c.gtm.batch(fails=(1,), eid=eid, leads=[lead(int(eid[-1]))])
    plans = {eid: c.planned(eid) for eid in ("7001", "7002", "7003")}
    assert c.approver.call("POST", f"/v1/recovery/plans/{plans['7002']}/reject", {}).status_code == 200 and c.approver.approve(plans["7003"]).status_code == 200
    assert c.admin.call("POST", "/v1/policies", {"text": other(c)}).status_code == 201
    old = {f"RP-{p['id']}": p["status"] for p in c.ledger().plans()}
    assert old == {plans["7001"]: "invalidated", plans["7002"]: "rejected", plans["7003"]: "invalidated"}
    assert {t for t, _ in cancellations(c)} == set(plans.values())
    w.work()
    new = [p for p in c.ledger().plans() if f"RP-{p['id']}" not in old]
    assert [(p["status"], p["body"]["workflow"]["execution_id"]) for p in new] == [("awaiting_approval", "7001")]
    assert {(x["execution"], x["why"]) for x in looked(c)[1]["left"]} == {("7002", "decided"), ("7003", "decided")}
    listed = {x["id"]: x["settled"] for x in c.operator.call("GET", "/v1/recovery/plans").json()["plans"]}
    assert listed[plans["7003"]] is False                    # it was approved, and nothing was done for that lead: the overview still names it
    assert c.approver.approve(f"RP-{new[0]['id']}").status_code == 200 and c.apply(f"RP-{new[0]['id']}")["leads"][0]["status"] == "recovered"      # the notes about the old plan do not reach it


def waits(c):
    return [f"RP-{p['id']}" for p in c.ledger().plans() if p["status"] == "awaiting_approval"]


def test_going_back_to_the_old_text_closes_what_was_cancelled_already(w, fails):
    """The cancellation was noted, and then the database failed. Otherwise somebody approves a plan that can never be applied."""
    c = w.ready()
    c.gtm.batch(1, fails=(1,))
    first = c.planned()
    fails("update recovery_plans set status")
    assert c.admin.call("POST", "/v1/policies", {"text": other(c)}).status_code == 503 and waits(c) == [first]
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()}).status_code == 201 and waits(c) == []
    w.work()
    (second,) = waits(c)
    assert c.approver.approve(second).status_code == 200 and c.apply(second)["leads"][0]["status"] == "recovered"
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()}).status_code == 201 and len(cancellations(c)) == 1


@pytest.mark.parametrize("when", ["before it closes anything", "after it saw which version counts"])
@pytest.mark.parametrize("slow", ["store", "switch off"])
def test_the_slower_of_two_leaves_the_plans_of_the_newer_version_alone(w, monkeypatch, when, slow):
    """A colleague stores another version while the first request is on its way, and a plan of that one is approved by then."""
    c = w.ready()
    c.gtm.batch(1, fails=(1,))
    first, again = c.planned(), []

    def colleague():
        again.append(1)
        assert c.admin.call("POST", "/v1/policies", {"text": other(c, 3)}).status_code == 201
        w.pg.sql("update jobs set not_before = clock_timestamp()")
        w.work()
        (new,) = waits(c)
        assert c.approver.approve(new).status_code == 200
        again.append(new)
    if when == "after it saw which version counts":
        name, of = "entries", w.settings.journal                 # what is read right after it
    else:
        name, of = "add_policy" if slow == "store" else "disable_policy", Store
    real = getattr(of, name)

    def held(*a, **k):
        out = real(*a, **k)
        if not again:
            colleague()
        return out
    monkeypatch.setattr(of, name, held)
    r = c.admin.call("POST", "/v1/policies", {"text": other(c, 2)}) if slow == "store" else c.admin.call("POST", f"/v1/policies/{c.policy}/disable")
    assert r.status_code in (200, 201), r.text
    assert [f"RP-{p['id']}" for p in c.approvals()] == [again[1]] and {t for t, _ in cancellations(c)} == {first}
    assert c.apply(again[1])["leads"][0]["status"] == "recovered"


def test_whoever_asked_for_a_closed_plan_cannot_approve_the_one_that_takes_its_place(w):
    """Otherwise a new version of the policy, with any other words, would let them approve what they asked for."""
    c = w.ready()
    w.work()
    w.admin.four_eyes(c.tenant, True)
    both, second = (Person(w, c.tenant, name, ("viewer", "operator", "approver")) for name in ("Bo Both", "Pat Pretend"))
    c.gtm.batch(1, fails=(1,))
    ask = lambda who: c.job(who, "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"})["result"]["approve_with"]      # noqa: E731
    assert both.approve(ask(both)).json()["reason"] == "own_plan"
    for n in (1, 2):                                        # also when that one is closed again
        assert c.admin.call("POST", "/v1/policies", {"text": other(c, n)}).status_code == 201
        w.work()
        (new,) = waits(c)
        assert both.approve(new).json()["reason"] == "own_plan"
    assert c.admin.call("POST", "/v1/policies", {"text": other(c, 3)}).status_code == 201
    w.pg.sql("update jobs set not_before = clock_timestamp() + interval '1 hour' where kind = 'detect'")       # this time a person is faster than the look
    new = ask(second)                                       # now it is this person's, and nobody is left out for good
    assert second.approve(new).json()["reason"] == "own_plan" and both.approve(new).status_code == 200


@pytest.mark.parametrize("then", ["put away", "expired"])
def test_a_closed_plan_still_says_who_asked_however_it_ended_since(w, then):
    """Bo asks, a new version closes it, and the look makes another one in its place. Then Bo puts the first one away, and approves their own change."""
    c = w.ready()
    w.work()
    w.admin.four_eyes(c.tenant, True)
    both = Person(w, c.tenant, "Bo Both", ("viewer", "operator", "approver"))
    c.gtm.batch(1, fails=(1,))
    first = c.job(both, "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"})["result"]["approve_with"]
    assert c.admin.call("POST", "/v1/policies", {"text": other(c)}).status_code == 201
    w.work()
    (new,) = waits(c)
    if then == "put away":
        assert reject(both, first)[0] == 200
    else:
        w.pg.sql("update recovery_plans set status='expired' where id=%s", (int(first[3:]),))
    assert both.approve(new).json()["reason"] == "own_plan" and c.approver.approve(new).status_code == 200


def test_a_rejection_that_broke_off_is_no_new_proposal_when_the_same_text_is_stored_again(w, fails):
    """It was noted in the journal, and then the database failed. That note was taken for one of a new version, the plan was closed, and the next look proposed the same again."""
    c = w.ready()
    w.work()
    c.gtm.batch(1, fails=(1,))
    first = c.planned()
    fails("update recovery_plans set status")
    assert reject(c.approver, first)[0] == 503 and lines(w, "rejected") == [first] and len(cancellations(c)) == 1
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()}).status_code == 201
    w.pg.sql("update jobs set not_before = clock_timestamp() where kind = 'detect'")
    w.work()
    assert waits(c) == [first] and len(c.ledger().plans()) == 1
    assert reject(c.approver, first)[0] == 200 and [p["status"] for p in c.ledger().plans()] == ["rejected"]
    w.pg.sql("update jobs set not_before = clock_timestamp() where kind = 'detect'")
    w.work()
    assert len(c.ledger().plans()) == 1


def closed(c, n=1):
    """A new version closes what waits."""
    assert c.admin.call("POST", "/v1/policies", {"text": other(c, n)}).status_code == 201


@pytest.mark.parametrize("how", ["a new version", "switched off"])
def test_a_proposal_that_nobody_approved_in_time_ends_as_that(w, how):
    """It was over already. As a closed one it came back to the overview after a day."""
    c = w.ready()
    c.gtm.batch(1, fails=(1,))
    c.planned()
    opens = lambda: (c.admin.call("GET", f"/v1/policies/{c.policy}").json()["open_plans"], c.admin.call("POST", "/v1/policies/check", {"text": other(c)}).json()["open_plans"])      # noqa: E731
    c.gtm.now += timedelta(hours=23)
    assert opens() == (1, 1)
    c.gtm.now += timedelta(hours=1)
    assert opens() == (0, 0)
    if how == "a new version":
        closed(c)
    else:
        assert c.admin.call("POST", f"/v1/policies/{c.policy}/disable").status_code == 200
    (p,) = c.ledger().plans()
    assert (p["status"], p["result"], p["approval"]) == ("expired", "nobody approved it within a day", None) and len(cancellations(c)) == 1       # nobody can approve it by turning the clock back
    assert w.pg.sql("select recovery_state from recovery_operations group by 1") == [("NONE",)]
    assert [x["settled"] for x in c.operator.call("GET", "/v1/recovery/plans").json()["plans"]] == [True]


def test_a_closed_proposal_can_be_put_away(w):
    c = w.ready()
    c.gtm.batch(1, fails=(1,))
    first = c.planned()
    closed(c)
    w.work()
    (second,) = waits(c)
    assert c.operator.call("POST", f"/v1/recovery/plans/{first}/reject", {}).status_code == 403 and c.admin.call("POST", f"/v1/recovery/plans/{first}/reject", {}).status_code == 403
    r = c.approver.call("POST", f"/v1/recovery/plans/{first}/reject", {"why": "done by hand"}, idempotency_key="put-it-away-1")
    assert r.status_code == 200 and (r.json()["status"], r.json()["why"]) == ("rejected", "put away after it was closed: done by hand") and lines(w, "rejected") == [first]
    assert c.approver.call("POST", f"/v1/recovery/plans/{first}/reject", {"why": "done by hand"}, idempotency_key="put-it-away-1").status_code == 200        # the answer was lost
    assert reject(c.approver, first) == (409, "closed") and lines(w, "rejected") == [first]
    assert w.pg.sql("select recovery_state from recovery_operations group by 1") == [("AWAITING_APPROVAL",)]      # of the newer plan
    assert c.approver.approve(second).status_code == 200 and c.apply(second)["leads"][0]["status"] == "recovered"


def test_the_closed_proposals_of_a_batch_are_put_away_together(w):
    """And nothing else of it: one was approved, and one is still uncertain."""
    c = w.ready()
    c.gtm.batch(4, fails=(1, 2, 3, 4))
    batch = c.planned()
    one, two, *rest = sorted(p["id"] for p in c.ledger().plans())
    assert c.approver.approve(f"RP-{one}").status_code == 200
    w.pg.sql("update recovery_plans set status='unresolved' where id=%s", (two,))
    closed(c)
    assert reject(c.approver, batch)[0] == 200 and lines(w, "rejected") == [batch]
    assert {p["id"]: p["status"] for p in c.ledger().plans()} == {one: "invalidated", two: "unresolved", **dict.fromkeys(rest, "rejected")}
    assert reject(c.approver, batch) == (409, "closed")


def test_to_put_a_batch_away_asks_once_what_it_is_listed_for(w, monkeypatch):
    """Each question reads every plan of the execution. Asked for each plan again, a batch of 400 leads took 24 seconds instead of one, and a batch can have 1,000."""
    c = w.ready()
    c.gtm.batch(4, fails=(1, 2, 3, 4))
    target = c.planned()
    assert c.admin.call("POST", "/v1/policies", {"text": other(c)}).status_code == 201
    asked, rows = [], Store._rows
    monkeypatch.setattr(Store, "_rows", lambda self, sql, args=(): (asked.append(1) if "from recovery_plans" in sql else None, rows(self, sql, args))[1])
    assert reject(c.approver, target)[0] == 200 and len(asked) == 1
    monkeypatch.undo()
    noted = [json.loads(x) for x, in w.pg.sql("select detail from recovery_events where event = 'plan_rejected'")]
    assert sorted(map(sorted, (d["listed"] for d in noted))) == sorted(sorted(a["key"] for a in p["body"]["actions"]) for p in c.ledger().plans()) and len(noted) == 4


@pytest.mark.parametrize("status", ["invalidated", "unresolved", "failed", "recovered", "expired"])
def test_what_was_approved_or_is_uncertain_cannot_be_put_away(w, status):
    c = w.ready()
    c.gtm.batch(1, fails=(1,))
    first = c.planned()
    assert c.approver.approve(first).status_code == 200
    w.pg.sql("update recovery_plans set status=%s", (status,))
    assert reject(c.approver, first) == (409, "closed") and [p["status"] for p in c.ledger().plans()] == [status] and lines(w, "rejected") == []
    w.pg.sql("update recovery_plans set approval=null")     # as after a restore
    if status != "invalidated":
        assert reject(c.approver, first) == (409, "closed") and [p["status"] for p in c.ledger().plans()] == [status]


@pytest.mark.parametrize("why, hours, status", [("a newer plan replaced it", 1, 409), ("its policy was changed", 25, 409), ("its policy was changed", 1, 200)])
def test_a_proposal_that_lapsed_or_was_replaced_cannot_be_put_away(w, why, hours, status):
    """It is over already, and to put it away took an older plan off the overview that somebody had approved."""
    c = w.ready()
    c.gtm.batch(2, fails=(1, 2))
    target = c.planned()
    made = c.ledger().plans()[0]["created_at"]
    w.pg.sql("update recovery_plans set status='invalidated', result=%s, updated_at=%s", (why, (parse_ts(made) + timedelta(hours=hours)).isoformat()))
    shown = c.operator.call("GET", f"/v1/recovery/batches/{target}").json()["plans"]
    assert {p["can_be_put_away"] for p in shown} == {status == 200}
    for t in (shown[0]["id"], target):
        assert reject(c.approver, t)[0] == status
    assert {p["status"] for p in c.ledger().plans()} == {"rejected" if status == 200 else "invalidated"} and len(lines(w, "rejected")) == (2 if status == 200 else 0)


def listed(c):
    """What ended and still needs a person, as the console asks for it."""
    said = [p for x in ("approved", "failed", "unresolved", "expired", "invalidated") for p in c.operator.call("GET", f"/v1/recovery/plans?status={x}").json()["plans"]]
    return {p["id"]: p["status"] for p in said if not p["settled"] and (p["status"] != "approved" or p["expired"])}


def asked(c, name):
    done = c.job(c.operator, "/v1/recovery/plans", {"policy": name, "execution": "7001"})
    return done["result"]["approve_with"]


@pytest.mark.parametrize("said", ["before", "since"])
@pytest.mark.parametrize("twice, end", [(t, e) for t in ("another name", "another spelling", "another name, a batch") for e in ("uncertain", "ran out", "closed") if (t, e) != ("another spelling", "closed")])
def test_a_no_to_the_second_plan_says_nothing_about_what_became_of_the_first_one_later(w, twice, end, said):
    """The policy got another name while the old one was still on, or the address of n8n is written in another way. So there are two plans for the same change. One is approved, the other one is refused because of that,
    and only then the first one is lost: nobody has heard of it. Who refuses the second one afterwards could see it."""
    c = w.ready()
    leads = 2 if "batch" in twice else 1
    c.gtm.batch(leads, fails=tuple(range(1, leads + 1)), wrote=[])
    first, engine, second = asked(c, c.policy), c.gtm.engine, c.policy
    def spelled(*a, **more):
        out = engine(*a, **more)
        out.source.instance = "n8n.example.com:443"
        return out
    if "name" in twice:
        second = "renamed"
        assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text().replace(c.policy, second, 1)}).status_code == 201
    else:
        c.gtm.engine = spelled
    double = asked(c, second)
    c.gtm.engine = engine
    plans = sorted(c.ledger().plans(), key=lambda p: p["id"])
    assert len(plans) == 2 * leads and not {a["key"] for p in plans[:leads] for a in p["body"]["actions"]} & {a["key"] for p in plans[leads:] for a in p["body"]["actions"]}
    assert c.approver.approve(first).status_code == 200
    if said == "before":
        assert reject(c.approver, double)[0] == 200
    if end == "uncertain":
        c.gtm.hubspot.faults.append(Fault("POST", "objects/tasks", BEFORE))
        assert "unresolved" in {x["status"] for x in c.apply(first)["leads"]}
        c.gtm.hubspot.faults.clear()
    elif end == "ran out":
        c.gtm.now += timedelta(hours=1)
    else:
        assert c.admin.call("POST", "/v1/policies", {"text": other(c)}).status_code == 201
    if said == "since":
        assert reject(c.approver, double)[0] == 200
    status = {"uncertain": "unresolved", "ran out": "approved", "closed": "invalidated"}[end]
    lost = {f"RP-{p['id']}": status for p in c.ledger().plans() if p["id"] <= plans[leads - 1]["id"] and p["status"] == status}
    assert lost and listed(c) == (lost if said == "before" else {})


def test_an_approval_that_runs_out_while_a_worker_is_at_it_ends_when_the_worker_stops(w, monkeypatch):
    """HubSpot is out of reach, so the worker stops before the first request, and by then the approval is over. A no to the second plan from the minutes before was no word about that: the plan was still being applied."""
    c = w.ready()
    c.gtm.batch(1, fails=(1,), wrote=[])
    first = asked(c, c.policy)
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text().replace(c.policy, "renamed", 1)}).status_code == 201
    double = asked(c, "renamed")
    assert c.approver.approve(first).status_code == 200
    n, answer, said = int(first[3:]), c.gtm.hubspot.request, []
    c.gtm.now = parse_ts(c.ledger().plan(n)["approval"]["expires_at"]) - timedelta(minutes=1)
    def request(method, url, **more):
        if c.ledger().plan(n)["status"] != "applying":
            return answer(method, url, **more)
        if not said:
            c.gtm.now += timedelta(minutes=3)
            said.append(reject(c.approver, double)[0])
            c.gtm.now += timedelta(minutes=1)
        raise requests.ConnectionError("made up: out of reach")
    monkeypatch.setattr(c.gtm.hubspot, "request", request)
    c.apply(first)
    assert said == [200] and not c.gtm.hubspot.writes and "apply_stopped" in {e["event"] for e in c.ledger().events(n)}
    assert listed(c) == {first: "approved"}


def test_to_put_a_closed_proposal_away_hides_nothing_that_somebody_had_approved(w):
    c = w.ready()
    c.gtm.batch(1, fails=(1,))
    first = c.planned()
    assert c.approver.approve(first).status_code == 200
    c.gtm.now += timedelta(hours=1)
    second = c.planned()
    closed(c)
    assert listed(c) == {second: "invalidated"}              # in place of the first one
    assert reject(c.approver, second)[0] == 200
    assert listed(c) == {first: "invalidated"}


def test_a_policy_that_is_switched_off_is_a_decision_about_its_plans(w):
    c = w.ready()
    c.gtm.batch(1, fails=(1,))
    c.planned()
    assert c.admin.call("POST", f"/v1/policies/{c.policy}/disable").status_code == 200
    assert [p["status"] for p in c.ledger().plans()] == ["cancelled"]
    assert c.admin.call("POST", "/v1/policies", {"text": other(c)}).status_code == 201
    w.work()
    assert len(c.ledger().plans()) == 1 and looked(c)[1]["left"][0]["why"] == "decided"


@pytest.mark.parametrize("act", ["ask for a job", "approve", "reject", "stop a job", "connect"])
def test_the_same_request_again_has_its_line_in_the_audit_log(w, fails, act):
    """The line failed after the rest was done. The next try found that done, and nobody ever wrote the line."""
    c = w.ready()
    c.gtm.batch(1, fails=(1,))
    target = c.planned()
    code = c.operator.call("GET", f"/v1/recovery/plans/{target}").json()["code"]
    job = c.operator.call("POST", "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"}).json()["id"]
    who, path, body, what, about = {
        "ask for a job": (c.operator, "/v1/recovery/plans", {"policy": c.policy, "execution": "7009"}, "job_plan", f"job {job + 1}"),
        "approve": (c.approver, f"/v1/recovery/plans/{target}/approve", c.approver.signed(target, code), "approved", target),
        "reject": (c.approver, f"/v1/recovery/plans/{target}/reject", {}, "rejected", target),
        "stop a job": (c.operator, f"/v1/jobs/{job}/cancel", None, "job_cancelled", f"job {job}"),
        "connect": (c.admin, "/v1/connections", {"service": "hubspot", "address": "4242001", "key": "made-up-hubspot-key-1"}, "connected", "hubspot")}[act]
    before = lines(w, what).count(about)
    left = fails("insert into audit_log")
    assert who.call("POST", path, body, idempotency_key="the-same-one").status_code == 503 and not left
    for _ in range(3):
        assert who.call("POST", path, body, idempotency_key="the-same-one").status_code < 300
    assert lines(w, what).count(about) == before + (3 if act == "connect" else 1)                    # each time it is connected anew


@pytest.mark.parametrize("leads", [1, 2])
def test_an_approval_that_was_taken_back_has_its_line_also_when_the_worker_closed_the_plan(w, fails, leads):
    """The journal had it and the line failed. Then the worker closed the plan because of the journal, and the next try found it over: nobody wrote the line."""
    c = w.ready()
    c.gtm.batch(leads, fails=range(1, leads + 1))
    target = c.planned()
    assert c.approver.approve(target).status_code == 200
    path = f"/v1/recovery/{'plans' if leads == 1 else 'batches'}/{target}/reject"
    left = fails("insert into audit_log")
    assert c.approver.call("POST", path, {}).status_code == 503 and not left and lines(w, "rejected") == []
    c.apply(target)
    assert {p["status"] for p in c.ledger().plans()} == {"invalidated"} and not c.gtm.hubspot.writes
    for _ in range(2):
        assert c.approver.call("POST", path, {}).json()["reason"] == "closed" and lines(w, "rejected") == [target]


@pytest.mark.parametrize("leads", [1, 2])
def test_a_plan_that_is_over_is_not_noted_as_rejected(w, leads):
    """Every try is in the journal. The second one took the first for a cancellation that had counted, and said that a plan was rejected whose lead was written."""
    c = w.ready()
    c.gtm.batch(leads, fails=range(1, leads + 1))
    target = c.planned()
    assert c.approver.approve(target).status_code == 200 and {x["status"] for x in c.apply(target)["leads"]} == {"recovered"}
    for key in ("the-same-one", "the-same-one", "another-one", "a-third-one"):
        c.gtm.now += timedelta(seconds=5)
        assert reject(c.approver, target, idempotency_key=key) == (409, "closed") and lines(w, "rejected") == []


def test_only_who_took_an_approval_back_is_noted_when_the_worker_closed_the_plan(w, fails):
    c = w.ready()
    other = Person(w, c.tenant, "Jo Example", ("viewer", "approver"))
    c.gtm.batch(1, fails=(1,))
    target = c.planned()
    assert c.approver.approve(target).status_code == 200
    fails("insert into audit_log")
    assert reject(c.approver, target)[0] == 503
    c.apply(target)
    assert [p["status"] for p in c.ledger().plans()] == ["invalidated"]
    for who, there in ((other, []), (other, []), (c.approver, [(f"{c.approver.name} [p{c.approver.id}]", target)])):
        c.gtm.now += timedelta(seconds=5)
        assert reject(who, target) == (409, "closed") and w.pg.sql("select who, about from audit_log where what='rejected'") == there


@pytest.mark.parametrize("closed_by", ["the API", "the worker"])
def test_a_plan_of_a_rejected_batch_gets_no_line_of_its_own(w, fails, closed_by):
    c = w.ready()
    c.gtm.batch(2, fails=(1, 2))
    target = c.planned()
    assert c.approver.approve(target).status_code == 200
    if closed_by == "the worker":
        fails("update recovery_plans set status")
    assert reject(c.approver, target)[0] == (503 if closed_by == "the worker" else 200) and lines(w, "rejected") == [target]
    if closed_by == "the worker":
        c.apply(target)
    assert {p["status"] for p in c.ledger().plans()} == {"invalidated" if closed_by == "the worker" else "cancelled"}
    for _ in range(2):
        assert reject(c.approver, "RP-1001") == (409, "closed") and lines(w, "rejected") == [target]


def test_a_cancellation_that_stopped_the_worker_has_its_line_too(w, fails):
    """It came while the plan was being applied, and its line failed. The plan then ends as failed, and not as one that does not fit any more."""
    c = w.ready()
    c.gtm.batch(1, fails=(1,))
    target, ask, said = c.planned(), c.gtm.hubspot.answer, []
    assert c.approver.approve(target).status_code == 200

    def answer(*a):
        if not said and c.ledger().plans()[0]["status"] == "applying":
            fails("insert into audit_log")
            said.append(reject(c.approver, target, idempotency_key="while-it-runs"))
        return ask(*a)
    c.gtm.hubspot.answer = answer
    c.apply(target)
    assert said[0][0] == 503 and [p["status"] for p in c.ledger().plans()] == ["failed"] and not c.gtm.hubspot.writes and lines(w, "rejected") == []
    for _ in range(2):
        c.gtm.now += timedelta(seconds=5)
        assert reject(c.approver, target) == (409, "closed") and lines(w, "rejected") == [target]
