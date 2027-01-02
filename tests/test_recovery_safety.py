"""What a safety review of the recovery engine found, one test for each case, so it stays fixed."""
import time
from datetime import timedelta

import pytest
import requests
from recovery_world import ERROR_429, NODES, T0, TIMEOUT, World, sqlite_only, stored

from dexraflow import cli as main_cli
from dexraflow.errors import DexraflowError, mask, render
from dexraflow.recovery import cli
from dexraflow.recovery import ledger as L
from dexraflow.recovery.engine import Refused
from dexraflow.recovery.model import COMPLETE, CONFLICTED, INCOMPLETE, OWNER, TASK, UNKNOWN, UPDATE, when
from dexraflow.recovery.n8n import N8nEvidence
from dexraflow.recovery.policy import PolicyError
from dexraflow.recovery.sources import EvidenceUnavailable
from dexraflow.testing.fake_http import FakeResponse
from dexraflow.testing.recovery_sim import AFTER, CRASH, Crash, Fault

MIN = timedelta(minutes=1)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("dexraflow.http.time.sleep", lambda s: None)


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


@pytest.fixture
def full(tmp_path):
    return World(tmp_path, "full-handoff.yaml")


def by_kind(findings):
    return {f.kind: f for f in findings}


def answers(server, path, response, method=None):
    """From now on the simulated server gives `response` for `path`."""
    real = server.answer

    def answer(m, p, kw):
        if path in p and method in (None, m):
            return response() if callable(response) else response
        return real(m, p, kw)
    server.answer = answer


# ---------------------------------------------------------------- 1. a retry starts later, but carries the old data
def test_a_change_between_an_execution_and_its_retry_is_kept(w):
    w.ran("7001")
    w.hubspot.change("555", "lead_score", "12", at=T0 + 20 * MIN)
    w.ran("7002", started=T0 + 40 * MIN, retryOf="7001")
    assert [w.look(e)[0].verification for e in ("7001", "7002")] == [CONFLICTED, CONFLICTED]


def test_an_execution_between_an_execution_and_its_retry_wins(w):
    w.ran("7001")
    w.ran("7002", started=T0 + 10 * MIN, lead={"qualification_score": 20})
    w.ran("7003", started=T0 + 40 * MIN, retryOf="7001")
    (f,) = w.look("7003")
    assert f.verification == CONFLICTED and "7002" in f.reason


def test_a_task_made_before_the_retry_is_not_made_again(full):
    full.ran("7001")
    full.hubspot.add_task("555", full.policy.task.subject, at=T0 + timedelta(seconds=6))
    full.ran("7002", started=T0 + 40 * MIN, retryOf="7001")
    assert by_kind(full.look("7002"))[TASK].verification == COMPLETE


def test_a_retry_inherits_the_doubt_about_a_task(full):
    done = {"Webhook": {"email": "ada@example.com"}, "Enrich": {}, "Score lead": {"email": "ada@example.com", "qualification_score": 87, "status": "qualified", "region": "emea"},
            "Create contact": {"id": "555"}, "Update qualification": {"id": "555"}, "Assign owner": {"id": "555"}, "Create follow-up task": TIMEOUT}
    full.n8n.add("7001", "lead_qualification", NODES, done, started=T0)
    full.ran("7002", started=T0 + 30 * MIN, retryOf="7001")
    f = by_kind(full.look("7002"))[TASK]
    assert f.verification == UNKNOWN and not f.recoverable
    full.ran("7003", started=T0 + 40 * MIN, retryOf="7002")
    assert by_kind(full.look("7003"))[TASK].verification == UNKNOWN


def test_a_sibling_retry_counts_too(full):
    full.ran("7001")
    done = {"Create contact": {"id": "555"}, "Create follow-up task": TIMEOUT}
    full.n8n.add("7002", "lead_qualification", NODES, done, started=T0 + 10 * MIN, retryOf="7001")
    full.ran("7003", started=T0 + 40 * MIN, retryOf="7001")
    assert by_kind(full.look("7003"))[TASK].verification == UNKNOWN


# ---------------------------------------------------------------- 2. and 11. answers in another shape
@pytest.mark.parametrize("answer", [{}, [], {"results": None}, {"results": ["x"]}, {"results": [{}]}, {"results": [], "paging": "x"}, {"results": [], "paging": {"next": {"after": "1"}}}])
def test_a_task_list_that_cannot_be_read_is_not_an_empty_one(full, answer):
    full.ran()
    answers(full.hubspot, "/associations/tasks", FakeResponse(200, answer))
    f = by_kind(full.look())[TASK]
    assert (f.verification, f.recoverable) == (UNKNOWN, False)


@pytest.mark.parametrize("answer", [
    [], {}, {"id": "555"}, {"id": "555", "properties": []}, {"id": "555", "properties": {"lead_score": None}, "propertiesWithHistory": {"lead_score": [7]}},
    {"id": "555", "properties": {"lead_score": "1"}, "propertiesWithHistory": {"lead_score": [{"value": "1", "timestamp": "soon"}]}}])
def test_a_contact_that_cannot_be_read_is_unknown(w, answer):
    w.ran()
    answers(w.hubspot, "/contacts/555", FakeResponse(200, answer))
    assert w.look()[0].verification == UNKNOWN


@pytest.mark.parametrize("spoil", [
    lambda e: e.update(startedAt="soon"), lambda e: e["workflowData"].update(nodes=5), lambda e: e["workflowData"].update(connections={"Update qualification": 7}),
    lambda e: e["data"]["resultData"]["runData"]["Score lead"][0].update(startTime="soon"),
    lambda e: e["data"]["resultData"]["runData"]["Score lead"][0].update(executionTime="long"),
    lambda e: e["data"]["resultData"]["runData"]["Score lead"][0]["data"].update(main=[7]),
    lambda e: e["data"]["resultData"]["runData"].update({"Score lead": [7]}), lambda e: e["data"].update(resultData=[1]), lambda e: e.update(data="x")])
def test_an_execution_in_another_shape_is_unknown(w, spoil):
    spoil(w.ran("7001"))
    (f,) = w.look("7001")
    assert (f.verification, f.recoverable) == (UNKNOWN, False)


def test_one_unreadable_execution_does_not_hide_the_others(w):
    w.ran("7001")["workflowData"].update(nodes=5)
    w.hubspot.add_contact("556", T0, email="bob@example.com")
    w.ran("7002", started=T0 + MIN, contact="556", lead={"email": "bob@example.com"})
    found = {r.execution.id: r.findings[0].verification for r in w.engine(writes=False).detect(w.policy, 24, 50)[0]}
    assert found == {"7001": UNKNOWN, "7002": INCOMPLETE}


def test_an_endless_list_ends(w):
    w.ran()
    answers(w.n8n, "/api/v1/executions", lambda: FakeResponse(200, {"data": [], "nextCursor": "again"}))
    with pytest.raises(EvidenceUnavailable, match="repeated"):
        w.engine(writes=False).detect(w.policy, 24, 50)


def test_times_with_any_number_of_digits_are_read_the_same_on_every_python():
    assert when("2026-12-01T09:00:00.5Z") == when("2026-12-01T09:00:00.500+00:00") == when("2026-12-01T09:00:00.500000000Z") == T0 + timedelta(milliseconds=500)
    assert when(None) is None
    for bad in ("soon", True, [], 10 ** 30):
        with pytest.raises(ValueError):
            when(bad)


def test_policy_names_must_be_text(w):
    w.edit('version: ', '1: x\nversion: ')
    with pytest.raises(PolicyError, match="quotes"):
        w.policy


# ---------------------------------------------------------------- 3. the search is behind
def test_a_contact_that_the_search_names_wrongly_is_not_touched(w):
    w.edit("key: hubspot_contact_id", "key: contact_property\n  property: external_lead_id")
    w.edit("from: contact.id", "from: source.lead_id")
    w.ran(lead={"lead_id": "L1"})
    w.hubspot.add_contact("777", T0 - timedelta(days=9), external_lead_id="L2")
    answers(w.hubspot, "/contacts/search", FakeResponse(200, {"total": 1, "results": [{"id": "777", "properties": {"external_lead_id": "L1"}}]}))
    (f,) = w.look()
    assert f.verification == UNKNOWN and "no longer has" in f.reason
    w.hubspot.change("777", "external_lead_id", "L1", at=T0 - timedelta(days=8))
    assert w.look()[0].verification == INCOMPLETE


# ---------------------------------------------------------------- 4. 408 may have arrived
def test_a_408_on_a_create_is_not_sent_again(full):
    full.ran()
    plan = full.approved()
    answers(full.hubspot, "/objects/tasks", FakeResponse(408, {"message": "Request Timeout"}), "POST")
    real = full.hubspot.answer
    full.hubspot.answer = lambda m, p, kw: FakeResponse(200, {"results": []}) if p.endswith("/batch/read") else real(m, p, kw)
    assert full.engine().apply(plan["id"])["status"] == L.UNRESOLVED
    assert [p for _, p in full.hubspot.writes].count("/crm/v3/objects/tasks") == 1


def test_an_answer_that_breaks_off_is_a_lost_answer(w):
    w.ran()
    plan = w.approved()

    def broken():
        raise requests.exceptions.ChunkedEncodingError("broken off")
    answers(w.hubspot, "/contacts/555", broken, "PATCH")
    assert w.engine().apply(plan["id"])["status"] == L.UNRESOLVED
    assert len(w.hubspot.writes) == 1


# ---------------------------------------------------------------- 5. a dry run only looks
def test_a_dry_run_leaves_an_interrupted_plan_alone(w):
    w.ran()
    plan = w.approved()
    w.hubspot.faults = [Fault("PATCH", "/contacts/555", CRASH)]
    with pytest.raises(Crash):
        w.engine().apply(plan["id"])
    before = w.path.read_text()
    w.path.write_text(before.replace("max_attempts: 2", "max_attempts: 3"))
    assert w.engine(writes=False).check_apply(plan["id"])[2]
    assert w.ledger.plan(plan["id"])["status"] == L.APPLYING
    w.path.write_text(before)
    assert w.engine().apply(plan["id"])["status"] == L.DONE


def test_a_dry_run_says_when_there_is_no_valid_approval(w):
    w.ran()
    plan = w.planned()
    check = lambda: w.engine(writes=False).check_apply(plan["id"])[2]      # noqa: E731
    assert "not been approved" in check()
    w.engine(writes=False).approve(plan["id"], "Sam Sample", plan["digest"][:12])
    assert check() == ""
    w.now += timedelta(days=2)
    assert "expired" in check()
    assert w.ledger.plan(plan["id"])["status"] == L.APPROVED


# ---------------------------------------------------------------- 6. our own lost write also gets time to arrive
def test_after_our_own_lost_write_nothing_new_is_proposed_before_the_settle_time(w):
    w.ran()
    plan = w.approved()
    w.hubspot.faults = [Fault("PATCH", "/contacts/555", "lost before")]
    assert w.engine().apply(plan["id"])["status"] == L.UNRESOLVED
    (f,) = w.look()
    assert f.verification == UNKNOWN and f.wait_until
    w.now += timedelta(minutes=w.policy.settle_minutes + 1)
    assert w.look()[0].verification == INCOMPLETE


# ---------------------------------------------------------------- 7. the owner changes after the approval
def test_a_task_is_not_made_for_an_owner_who_left_the_contact(full):
    full.ran()
    full.hubspot.change("555", "hubspot_owner_id", "102", at=T0 - timedelta(days=3))
    plan = full.approved()
    assert {a["kind"] for a in plan["body"]["actions"]} == {UPDATE, TASK}
    full.hubspot.change("555", "hubspot_owner_id", "103")
    with pytest.raises(Refused):
        full.engine().apply(plan["id"])
    assert full.hubspot.writes == []


# ---------------------------------------------------------------- 8. what is approved is what is written
def test_the_approver_sees_every_character():
    long = "a" * 990
    said = cli.shown(long + "\x1b[2J\u202e")
    assert long in said and "\x1b" not in said and "\\u001b[2J\\u202e" in said


@pytest.mark.parametrize("value, why", [("x" * 1001, "too long to review"), ("Bearer " + "abcdefgh" * 5, "looks like a password or key")])
def test_a_value_that_cannot_be_shown_whole_is_not_proposed(w, value, why):
    w.edit("{expected_from: source.status, one_of: [qualified, unqualified]}", "{expected_from: source.status}")
    w.ran(lead={"status": value})
    (f,) = w.look()
    assert f.verification == UNKNOWN and why in f.reason and value not in f.reason


# ---------------------------------------------------------------- 9. skipped on purpose
def test_a_step_skipped_on_purpose_is_not_called_missing(full):
    lead = {"email": "ada@example.com", "qualification_score": 5, "status": "unqualified", "region": "emea"}
    e = full.n8n.add("7001", "lead_qualification", NODES, {"Webhook": {}, "Enrich": {}, "Score lead": lead, "Create contact": {"id": "555"}}, status="success", started=T0)
    assert e["status"] == "success"
    assert all((f.verification, f.recoverable) == (UNKNOWN, False) for f in full.look())


def test_a_step_behind_a_branch_after_the_failure_is_not_called_missing(full):
    e = full.ran()
    for n in e["workflowData"]["nodes"]:
        if n["name"] == "Assign owner":
            n["type"] = "n8n-nodes-base.if"
    f = by_kind(full.look())
    assert (f[UPDATE].verification, f[OWNER].verification, f[TASK].verification) == (INCOMPLETE, INCOMPLETE, UNKNOWN)


# ---------------------------------------------------------------- 10. nothing is stuck for ever
def test_an_interrupted_plan_that_cannot_be_checked_can_be_closed_by_hand(w):
    w.ran()
    plan = w.approved()
    w.hubspot.faults = [Fault("PATCH", "/contacts/555", CRASH)]
    with pytest.raises(Crash):
        w.engine().apply(plan["id"])
    w.n8n.executions.clear()                     # n8n removed it
    with pytest.raises(DexraflowError) as e:
        w.engine().apply(plan["id"])
    assert "cancel RP-" in e.value.fix
    said = []
    a = main_cli._parser().parse_args(["recovery", "cancel", f"RP-{plan['id']}", "--by", "Sam Sample"])
    cli.run(a, out=said.append, engine=w.engine(writes=False))
    assert w.ledger.plan(plan["id"])["status"] == L.UNRESOLVED
    assert "not known" in "\n".join(said) and "Nothing was written" not in "\n".join(said)
    assert len(w.hubspot.writes) == 1


# ---------------------------------------------------------------- 12. what stays in the ledger
def test_a_routing_value_is_not_kept_and_old_proposals_are_purged(full):
    full.edit("source.region", "source.email")
    full.ran()
    full.look()
    assert "ada@example.com" not in stored(full)


def test_purge_also_clears_a_proposal_nobody_approved(w):
    w.ran()
    plan = w.planned()
    w.now += timedelta(days=100)
    w.ledger.purge(90)
    kept = w.ledger.plan(plan["id"])
    assert kept["status"] == L.EXPIRED and kept["body"]["purged"] and "changes" not in kept["body"]["actions"][0]
    op = w.ledger.operations()[0]
    assert not op.get("reason") and not op.get("expected")


# ================================================================ the second review
def by_hand(w, eid, runs, status, nodes=NODES, started=T0, **more):
    return w.n8n.add(eid, "lead_qualification", nodes, runs, status=status, started=started, **more)


LEAD = {"email": "ada@example.com", "qualification_score": 87, "status": "qualified", "region": "emea"}
BEGUN = {"Webhook": {"email": "ada@example.com"}, "Enrich": {"email": "ada@example.com"}, "Score lead": LEAD, "Create contact": {"id": "555"}}


# ---------------------------------------------------------------- evidence
@pytest.mark.parametrize("status", ["error", "crashed", "canceled"])
def test_a_branch_that_was_not_taken_is_not_missing_however_the_execution_ended(full, status):
    e = by_hand(full, "7001", {**BEGUN, "Qualified?": LEAD}, status, [*NODES[:4], "Qualified?", *NODES[4:], "Send rejection"])
    next(n for n in e["workflowData"]["nodes"] if n["name"] == "Qualified?")["type"] = "n8n-nodes-base.if"
    e["data"]["resultData"]["runData"]["Qualified?"][0]["data"]["main"] = [[], [{"json": LEAD}]]       # it left on the other output
    full.now += timedelta(hours=2)
    assert all((f.verification, f.recoverable) == (UNKNOWN, False) for f in full.look())


def test_a_crash_in_a_straight_line_is_still_recoverable_except_for_the_task(full):
    by_hand(full, "7001", BEGUN, "crashed")
    f = by_kind(full.look())
    assert (f[UPDATE].recoverable, f[OWNER].recoverable, f[TASK].verification) == (True, True, UNKNOWN)


@pytest.mark.parametrize("kind", ["textClassifier", "sentimentAnalysis"])
def test_an_ai_router_is_a_branch(full, kind):
    e = full.ran()
    next(n for n in e["workflowData"]["nodes"] if n["name"] == "Assign owner")["type"] = f"@n8n/n8n-nodes-langchain.{kind}"
    assert by_kind(full.look())[TASK].verification == UNKNOWN


def test_with_retry_on_fail_an_earlier_try_may_have_made_the_task(full):
    runs = {**BEGUN, "Update qualification": {"id": "555"}, "Assign owner": {"id": "555"}, "Create follow-up task": ERROR_429}
    e = by_hand(full, "7001", runs, "error")
    assert by_kind(full.look())[TASK].verification == INCOMPLETE
    next(n for n in e["workflowData"]["nodes"] if n["name"] == "Create follow-up task")["retryOnFail"] = True
    assert by_kind(full.look())[TASK].verification == UNKNOWN


def test_a_run_that_reuses_old_output_counts_from_that_output(full):
    e = full.ran("7002", started=T0 + 40 * MIN)
    for name, runs in e["data"]["resultData"]["runData"].items():
        if name != "Update qualification":
            runs[0]["startTime"] -= 40 * 60 * 1000
    assert by_kind(full.look("7002"))[TASK].verification == UNKNOWN                 # the run that lent the output is not named
    by_hand(full, "7001", BEGUN, "error", started=T0)                               # the lender is not a "later execution"
    assert by_kind(full.look("7002"))[UPDATE].verification == INCOMPLETE
    full.hubspot.change("555", "lead_score", "12", at=T0 + 20 * MIN)
    assert by_kind(full.look("7002"))[UPDATE].verification == CONFLICTED


def test_a_later_lead_that_stopped_early_does_not_block_or_end_an_approval(w):
    w.ran()
    plan = w.approved()
    by_hand(w, "7002", {"Webhook": {"email": "bob@example.com"}, "Enrich": ERROR_429}, "error", started=T0 + 5 * MIN)
    assert w.look()[0].verification == INCOMPLETE
    by_hand(w, "7003", {"Webhook": ERROR_429}, "error", started=T0 + 6 * MIN)        # this one cannot be told apart
    (f,) = w.look()
    assert f.verification == UNKNOWN and "7003" in f.reason and "Webhook" in f.reason
    with pytest.raises(Refused, match="could not be confirmed"):
        w.engine().apply(plan["id"])
    assert w.ledger.plan(plan["id"])["status"] == L.APPROVED and w.hubspot.writes == []


def test_a_busy_workflow_is_checked_up_to_a_limit(w, monkeypatch):
    w.ran()
    for i in range(30):
        by_hand(w, str(7100 + i), {"Webhook": {"email": f"p{i}@example.com"}}, "success", started=T0 + (i + 1) * MIN)
    assert w.look()[0].verification == INCOMPLETE
    monkeypatch.setattr("dexraflow.recovery.engine.NEWER_LIMIT", 25)
    (f,) = w.look()
    assert f.verification == UNKNOWN and "too many" in f.reason
    (found,) = [r.findings[0] for r in w.engine(writes=False).detect(w.policy, 24, 50)[0]]
    assert found.verification == UNKNOWN


def test_detect_reads_the_later_executions_once_and_finds_the_same(w):
    for i in range(12):
        w.hubspot.add_contact(str(600 + i), T0, email=f"p{i}@example.com")
        w.ran(str(7001 + i), started=T0 + i * MIN, contact=str(600 + i), lead={"email": f"p{i}@example.com"})
    w.ran("7050", started=T0 + 20 * MIN, contact="600", lead={"email": "p0@example.com"})
    w.n8n.calls.clear()
    found = {r.execution.id: r.findings[0].verification for r in w.engine(writes=False).detect(w.policy, 24, 50)[0]}
    assert found.pop("7001") == CONFLICTED and set(found.values()) == {INCOMPLETE}
    assert sum(p.endswith("/executions") for _, p in w.n8n.calls) == 2 * 4      # two lists, each: waiting, queued, running, and the rest
    monkey = w.engine(writes=False)
    monkey._read_ahead = lambda *a: None                                             # without the shortcut: the same answer
    assert {r.execution.id: r.findings[0].verification for r in monkey.detect(w.policy, 24, 50)[0]} == {**found, "7001": CONFLICTED}


@pytest.mark.parametrize("status", ["unknown", None, "paused"])
def test_an_execution_in_an_unknown_state_is_shown_not_dropped(w, status):
    w.ran()["status"] = status
    (r,) = w.engine(writes=False).detect(w.policy, 24, 50)[0]
    assert r.findings[0].verification == UNKNOWN


def test_when_the_later_executions_cannot_be_read_nothing_is_proposed(w):
    w.ran()
    real = w.n8n.answer
    w.n8n.answer = lambda m, p, kw: FakeResponse(500, {}) if p.endswith("/executions") else real(m, p, kw)
    assert w.look()[0].verification == UNKNOWN


def test_a_batch_in_the_step_that_holds_the_value_is_not_guessed(w):
    e = w.ran()
    main = e["data"]["resultData"]["runData"]["Score lead"][0]["data"]["main"][0]
    main.insert(0, {"json": {**LEAD, "qualification_score": 3}})
    (f,) = w.look()
    assert (f.verification, f.changes) == (UNKNOWN, [])


def test_a_precondition_and_a_fingerprint_stop_a_proposal(w):
    w.ran()
    w.hubspot.change("555", "lifecyclestage", "customer", at=T0 - MIN)
    before = w.path.read_text()
    w.edit("recovery:\n", "preconditions: {lifecyclestage: lead}\n\nrecovery:\n")
    assert w.look()[0].recoverable is False
    w.path.write_text(before.replace("  connector: n8n\n", "  connector: n8n\n  fingerprint: abc\n"))
    assert w.look()[0].verification == "OUT_OF_SCOPE"


@pytest.mark.parametrize("example, fine", [("qualification.yaml", True), ("full-handoff.yaml", False)])
def test_a_precondition_the_plan_itself_breaks_is_refused(tmp_path, example, fine):
    x = World(tmp_path, example)
    x.edit("recovery:\n", "preconditions: {qualification_status: unqualified}\n\nrecovery:\n")
    if fine:
        assert x.policy.preconditions
    else:
        with pytest.raises(PolicyError, match="would then stop itself"):
            x.policy


# ---------------------------------------------------------------- answers
@pytest.mark.parametrize("spoil", [lambda r: r.pop("properties"), lambda r: r.update(properties={}), lambda r: r.update(properties=None),
                                   lambda r: r["properties"].pop("hs_task_subject"), lambda r: r["properties"].pop("hs_task_body")])
def test_a_task_without_its_text_is_not_another_task(full, spoil):
    full.ran()
    full.hubspot.add_task("555", full.policy.task.subject)
    real = full.hubspot.answer

    def answer(m, p, kw):
        r = real(m, p, kw)
        if p.endswith("/tasks/batch/read"):
            rows = [{"id": x["id"], "properties": dict(x["properties"])} for x in r.json()["results"]]
            for x in rows:
                spoil(x)
            return FakeResponse(200, {"results": rows})
        return r
    full.hubspot.answer = answer
    assert by_kind(full.look())[TASK].verification == UNKNOWN


def test_a_task_list_with_a_task_missing_is_not_complete(full):
    full.ran()
    full.hubspot.add_task("555", "Another task")
    answers(full.hubspot, "/tasks/batch/read", FakeResponse(200, {"results": []}))
    assert by_kind(full.look())[TASK].verification == UNKNOWN


def test_a_merged_contact_and_a_missing_history_are_not_a_plain_absence(w):
    w.ran()
    w.hubspot.change("555", "lead_score", "10", at=T0 - MIN * 60)
    answers(w.hubspot, "/contacts/555", FakeResponse(200, {"id": "555", "properties": {"email": "ada@example.com", "lead_score": "10", "qualification_status": None}}))
    assert w.look()[0].verification == UNKNOWN
    answers(w.hubspot, "/contacts/555", FakeResponse(200, {"id": "999", "properties": {}}))
    assert w.look()[0].verification == CONFLICTED


@pytest.mark.parametrize("path, body", [("/crm/v3/owners", {"results": []}), ("/associations/tasks", {"results": []})])
def test_hubspot_pages_without_end_stop(full, path, body):
    full.ran()
    marks = iter("ABABABABAB")
    answers(full.hubspot, path, lambda: FakeResponse(200, {**body, "paging": {"next": {"after": next(marks)}}}))
    assert by_kind(full.look())[OWNER if "owners" in path else TASK].verification == UNKNOWN


def test_n8n_pages_without_end_stop(w):
    marks = iter("ABABABABAB")
    answers(w.n8n, "/api/v1/executions", lambda: FakeResponse(200, {"data": [], "nextCursor": next(marks)}))
    with pytest.raises(EvidenceUnavailable):
        w.engine(writes=False).detect(w.policy, 24, 50)


def test_another_execution_than_the_one_asked_for_is_refused(w):
    w.ran("7002")
    answers(w.n8n, "/executions/7001", FakeResponse(200, w.n8n.executions["7002"]))
    with pytest.raises(EvidenceUnavailable, match="another execution"):
        w.look("7001")


@pytest.mark.parametrize("value", ["1e999999999999", "1e-99999999", "0e99999999", "9" * 60])
def test_a_huge_number_is_refused_at_once(w, value):
    w.ran(lead={"qualification_score": value})
    assert w.look()[0].verification == UNKNOWN


def test_masking_a_long_text_does_not_take_minutes():
    start = time.monotonic()
    out = mask("a" * 300_000 + " ada@example.com", emails=True, paths=True)
    assert "ada@example.com" not in out and time.monotonic() - start < 10


@pytest.mark.parametrize("url", ["https://:secret-word@n8n.example.com/api/v1", "https://[::1", "https://me@n8n.example.com"])
def test_an_address_with_a_password_or_that_is_broken_is_refused_without_repeating_it(url):
    with pytest.raises(DexraflowError) as e:
        N8nEvidence(url, "made-up")
    assert e.value.code == "DX102" and "secret-word" not in str(e.value)


@pytest.mark.parametrize("text", ["a: " + "[" * 3000 + "]" * 3000, "version: 0x" + "f" * 6000, "a: &x [1]\nb: *x\n"])
def test_a_hostile_policy_is_a_policy_error(w, text):
    w.path.write_text(text)
    with pytest.raises(PolicyError):
        w.policy


def test_a_name_from_a_policy_cannot_reach_the_terminal_raw(w):
    w.path.write_text('"a\\e[2Jb": 1\n')
    with pytest.raises(PolicyError) as e:
        w.policy
    assert "\x1b" not in render(e.value) and "\x1b" not in render(e.value, debug=True)


def test_an_owner_value_cannot_reach_the_terminal_raw(full):
    full.ran()
    full.hubspot.change("555", "hubspot_owner_id", "102\x1b[2J", at=T0 - MIN * 60)
    assert "\x1b" not in "\n".join(cli.proposal(full.planned()))


def test_the_guard_that_cannot_read_the_account_ends_in_a_clear_error(w):
    w.ran()
    plan = w.approved()
    engine = w.engine()
    engine._account_ok = True
    answers(w.hubspot, "/account-info/", FakeResponse(200, [1]))
    with pytest.raises(DexraflowError) as e:
        engine.apply(plan["id"])
    assert e.value.code == "DX501" and w.hubspot.writes == [] and w.ledger.plan(plan["id"])["status"] == L.APPROVED


def test_with_a_key_that_never_changes_the_account_is_asked_only_before_any_look(full):
    """The command line: once whether the address is right, once for the guard. Nothing is asked between the last look and a write."""
    full.ran()
    plan = full.approved()
    full.hubspot.calls.clear()
    assert full.engine().apply(plan["id"])["status"] == L.DONE
    paths = [p for _, p in full.hubspot.calls]
    assert len(full.hubspot.writes) == 3 and [n for n, p in enumerate(paths) if "account-info" in p] == [0, 1], paths


def test_each_write_to_hubspot_holds_the_guard_and_asks_nothing(w):
    from dexraflow.crm.hubspot import HubSpotCRM
    from dexraflow.recovery.destinations import NOT_SENT, REFUSED, DestinationError
    from dexraflow.recovery.hubspot import HubSpotDestination
    writes = (lambda d: d.set_fields("555", {"lead_score": "5"}), lambda d: d.set_fields("555", {"hubspot_owner_id": "102"}), lambda d: d.create_task("555", "102", "Call", "body"))

    def to(allowed, read_only=False):
        w.hubspot.calls.clear()
        return HubSpotDestination(HubSpotCRM("made-up", "4242", allowed_writes=allowed, session=w.hubspot), read_only=read_only)

    def refused(d, kind):
        w.hubspot.calls.clear()
        for write in writes:
            with pytest.raises(DestinationError) as e:
                write(d)
            assert e.value.kind == kind and not w.hubspot.calls, (e.value, w.hubspot.calls)
    refused(to(set()), REFUSED)                         # not in ALLOWED_WRITE_PORTALS
    refused(to({"4711"}), REFUSED)
    refused(to({"4242"}, read_only=True), REFUSED)
    allowed = to({"4242"})
    refused(allowed, NOT_SENT)                          # nobody asked yet whose the key is
    assert allowed.prepare() and not allowed.prepare() and len(w.hubspot.calls) == 1
    w.hubspot.add_contact("555", T0)
    for write in writes:
        write(allowed)
    assert len(w.hubspot.writes) == 3 and len(w.hubspot.calls) == 4
    w.hubspot.portal = "4711"                           # a key of another account
    other = to({"4242"})
    assert other.prepare()
    refused(other, REFUSED)
    assert not to(set()).prepare() and not to({"4242"}, read_only=True).prepare() and not w.hubspot.calls


# ---------------------------------------------------------------- applying
def crash_on_the_task(full):
    full.ran()
    plan = full.approved()
    full.hubspot.faults = [Fault("POST", "/crm/v3/objects/tasks", CRASH)]
    real = full.hubspot.request

    def request(m, url, **kw):                   # the batch read is a POST too: no fault there
        if url.endswith("/batch/read"):
            kept, full.hubspot.faults = full.hubspot.faults, []
            try:
                return real(m, url, **kw)
            finally:
                full.hubspot.faults = kept
        return real(m, url, **kw)
    full.hubspot.request = request
    with pytest.raises(Crash):
        full.engine().apply(plan["id"])
    return plan


def tasks_made(full):
    return [p for m, p in full.hubspot.writes].count("/crm/v3/objects/tasks")


def test_after_a_crash_a_task_that_does_not_show_is_never_made_again(full):
    plan = crash_on_the_task(full)
    answers(full.hubspot, "/associations/tasks", FakeResponse(200, {"results": []}))
    assert full.engine().apply(plan["id"])["status"] == L.APPLYING                   # it may still show up
    assert full.engine(writes=False).plan(full.policy, "7001")[0] is None
    full.now += timedelta(hours=1)
    assert full.engine().apply(plan["id"])["status"] == L.UNRESOLVED
    f = by_kind(full.look())[TASK]
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and tasks_made(full) == 1


def test_no_second_plan_while_an_interrupted_one_is_open(w):
    w.ran()
    plan = w.approved()
    real = w.hubspot.answer

    def answer(m, p, kw):
        if m == "PATCH":
            raise Crash()                        # before it took effect
        return real(m, p, kw)
    w.hubspot.answer = answer
    with pytest.raises(Crash):
        w.engine().apply(plan["id"])
    w.now += timedelta(hours=1)
    with pytest.raises(DexraflowError) as e:
        w.planned()
    assert e.value.code == "DX503"


def test_an_interruption_does_not_undo_what_was_already_verified(full):
    plan = crash_on_the_task(full)
    full.hubspot.change("555", "lead_score", "12")
    result = full.engine().apply(plan["id"])
    assert result["status"] == L.DONE and {r["outcome"] for r in result["results"]} == {"recovered"} and tasks_made(full) == 1


def test_an_interrupted_plan_whose_evidence_is_gone_stays_open(w):
    w.ran("7001")
    w.ran("7002", started=T0 + 10 * MIN, retryOf="7001")
    plan = w.approved("7002")
    w.hubspot.faults = [Fault("PATCH", "/contacts/555", CRASH)]
    with pytest.raises(Crash):
        w.engine().apply(plan["id"])
    w.now += timedelta(hours=1)
    first = w.n8n.executions.pop("7001")
    with pytest.raises(DexraflowError, match="cannot be checked now"):
        w.engine().apply(plan["id"])
    assert w.ledger.plan(plan["id"])["status"] == L.APPLYING
    w.n8n.executions["7001"] = first
    assert w.engine().apply(plan["id"])["status"] == L.DONE


def test_a_short_n8n_outage_does_not_use_up_an_approval(w):
    w.ran("7001")
    w.ran("7002", started=T0 + 10 * MIN, retryOf="7001")
    plan = w.approved("7002")
    first = w.n8n.executions.pop("7001")
    with pytest.raises(Refused):
        w.engine().apply(plan["id"])
    w.n8n.executions["7001"] = first
    assert w.engine().apply(plan["id"])["status"] == L.DONE


def test_a_hubspot_outage_before_the_write_does_not_use_up_an_approval(w):
    w.ran()
    plan = w.approved()
    real = w.hubspot.answer
    w.hubspot.answer = lambda m, p, kw: FakeResponse(500, {}) if "/contacts/" in p else real(m, p, kw)
    with pytest.raises(Refused, match="could not be confirmed"):
        w.engine().apply(plan["id"])
    w.hubspot.answer = real
    assert w.engine().apply(plan["id"])["status"] == L.DONE


def test_a_read_back_in_the_middle_of_a_change_is_read_again(w):
    w.ran()
    plan = w.approved()
    real, left = w.hubspot.answer, [1]

    def answer(m, p, kw):
        r = real(m, p, kw)
        if m == "GET" and p.endswith("/contacts/555") and w.hubspot.writes and left and "lead_score" in str(kw):
            left.pop()
            body = r.json()
            return FakeResponse(200, {**body, "properties": {**body["properties"], "lead_score": None}})
        return r
    w.hubspot.answer = answer
    assert w.engine().apply(plan["id"])["status"] == L.DONE and not left


def test_a_value_someone_else_set_during_a_wait_is_not_our_recovery(w):
    w.ran()
    plan = w.approved()

    def someone():
        w.hubspot.change("555", "lead_score", "87")
        w.hubspot.change("555", "qualification_status", "qualified")
    w.hubspot.faults = [Fault("PATCH", "/contacts/555", 429, then=someone)]
    assert w.engine().apply(plan["id"])["status"] == L.NOT_NEEDED
    assert w.ledger.operations()[0]["recovery"] != "RECOVERED"


def test_one_field_filled_in_after_the_approval_needs_a_new_plan(w):
    w.ran()
    plan = w.approved()
    w.hubspot.change("555", "lead_score", "87")
    with pytest.raises(Refused):
        w.engine().apply(plan["id"])
    assert w.hubspot.writes == []


def test_a_task_is_not_made_when_the_owner_is_cleared_in_between(full):
    full.ran()
    plan = full.approved()
    real = full.hubspot.answer

    def answer(m, p, kw):
        r = real(m, p, kw)
        if m == "PATCH" and "hubspot_owner_id" in kw["json"]["properties"]:
            full.owner_set = True
        elif getattr(full, "owner_set", False) and m == "GET" and p.endswith("/contacts/555"):
            full.owner_set = False                       # the read-back saw the owner; then someone clears it
            full.hubspot.change("555", "hubspot_owner_id", "")
        return r
    full.hubspot.answer = answer
    assert full.engine().apply(plan["id"])["status"] == L.FAILED and tasks_made(full) == 0


@sqlite_only
def test_a_worker_that_slept_through_a_cancel_writes_nothing_more(full):
    full.edit("approval_expiry_minutes: 30", "approval_expiry_minutes: 1000")
    full.ran()
    plan = full.approved()

    def someone():
        full.now += timedelta(hours=3)
        full.engine(writes=False, ledger=L.Ledger(full.db, lambda: full.now)).reject(plan["id"], "Sam Sample", cancel=True)
    full.hubspot.faults = [Fault("PATCH", "/contacts/555", 429, then=someone)]
    with pytest.raises(Refused, match="taken over"):
        full.engine().apply(plan["id"])
    assert len(full.hubspot.writes) == 1 and full.ledger.plan(plan["id"])["status"] == L.UNRESOLVED


def test_a_cancel_during_the_last_reads_stops_the_write_and_one_during_the_write_is_refused(w):
    w.ran()
    plan = w.approved()
    other = lambda: w.engine(writes=False, ledger=L.Ledger(w.db, lambda: w.now)).reject(plan["id"], "Sam Sample", cancel=True)      # noqa: E731
    real, once = w.hubspot.answer, [1]

    def answer(m, p, kw):
        if once and m == "GET" and p.endswith("/contacts/555"):
            once.pop()
            other()
        return real(m, p, kw)
    w.hubspot.answer = answer
    with pytest.raises(Refused):
        w.engine().apply(plan["id"])
    assert w.hubspot.writes == [] and w.ledger.plan(plan["id"])["status"] == L.CANCELLED
    w.hubspot.answer = real
    plan, said = w.approved(), []

    def during():
        with pytest.raises(DexraflowError) as e:
            other()
        said.append(e.value.code)
    w.hubspot.faults = [Fault("PATCH", "/contacts/555", AFTER, then=during)]
    assert w.engine().apply(plan["id"])["status"] == L.DONE and said == ["DX503"]


@sqlite_only
def test_claims_of_another_computer_are_respected_until_they_are_old(w):
    row = "insert or replace into recovery_claims values ('r', 1, 'theirs', 999999, 'another-computer', ?)"
    w.ledger._c.execute(row, (w.now.isoformat(),))
    with pytest.raises(DexraflowError):
        with w.ledger.claim("r", 2):
            pass
    w.now += timedelta(hours=3)
    with w.ledger.claim("r", 2):
        w.ledger._c.execute(row, (w.now.isoformat(),))          # taken over in turn: leaving must not remove the new claim
    assert w.ledger._c.execute("select token from recovery_claims").fetchall() == [("theirs",)]


def test_an_approval_that_expires_during_a_wait_ends_it(w):
    w.ran()
    plan = w.approved()
    w.now += timedelta(minutes=29, seconds=50)
    w.hubspot.faults = [Fault("PATCH", "/contacts/555", 429, headers={"Retry-After": "20"})]
    assert w.engine().apply(plan["id"])["status"] == L.FAILED
    assert w.hubspot.value("555", "lead_score") is None


def test_old_proposals_and_expired_approvals_are_not_reused(w):
    w.ran()
    plan = w.approved()
    w.now += timedelta(hours=1)
    fresh = w.planned()
    assert fresh["id"] != plan["id"] and fresh["status"] == L.WAITING
    w.now += timedelta(hours=25)
    with pytest.raises(Refused, match="hours old"):
        w.engine(writes=False).approve(fresh["id"], "Sam Sample", fresh["digest"][:12])


def test_an_operation_dropped_from_a_new_plan_no_longer_waits(full):
    full.ran()
    full.planned()
    full.hubspot.change("555", "hubspot_owner_id", "102")
    full.planned()
    states = {o["kind"]: o["recovery"] for o in full.ledger.operations()}
    assert states[OWNER] == "NONE" and states[UPDATE] == "AWAITING_APPROVAL"


# ---------------------------------------------------------------- the commands
def test_polling_survives_an_outage_but_not_a_wrong_start(w, monkeypatch, capsys):
    rounds = []

    class Engine:
        unfinished, listed = 0, {"7001"}
        clock = staticmethod(lambda: T0)

        def detect(self, *a):
            rounds.append(1)
            if len(rounds) == 2:
                raise EvidenceUnavailable("n8n answered HTTP 503", "DX501")
            if len(rounds) == 4:
                raise KeyboardInterrupt
            return [], True
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    a = main_cli._parser().parse_args(["recovery", "detect", "--policy", str(w.path), "--every", "5"])
    with pytest.raises(KeyboardInterrupt):
        cli.run(a, out=lambda s: None, engine=Engine())
    assert len(rounds) == 4 and "next is in 5 minutes" in capsys.readouterr().err
    rounds[:] = [1]
    with pytest.raises(EvidenceUnavailable):
        cli.run(a, out=lambda s: None, engine=Engine())


def test_the_proposal_shows_the_whole_old_value(w):
    old = "x" * 400 + "END"
    w.ran()
    w.hubspot.change("555", "qualification_status", old, at=T0 - MIN * 60)
    assert old in "\n".join(cli.proposal(w.planned()))


# ================================================================ the third review
def crash_before_sending(x, path, method):
    real = x.hubspot.answer

    def answer(m, p, kw):
        if m == method and p.endswith(path):
            x.hubspot.answer = real
            raise Crash()
        return real(m, p, kw)
    x.hubspot.answer = answer


def test_a_retry_of_an_older_execution_does_not_block_a_newer_one(w):
    w.ran("7001")
    w.ran("7002", started=T0 + 10 * MIN, lead={"qualification_score": 20})
    w.ran("7003", started=T0 + 40 * MIN, retryOf="7001")
    assert [w.look(e)[0].verification for e in ("7001", "7002", "7003")] == [CONFLICTED, INCOMPLETE, CONFLICTED]
    found = {r.execution.id: r.findings[0].recoverable for r in w.engine(writes=False).detect(w.policy, 24, 50)[0]}
    assert found == {"7001": False, "7002": True, "7003": False}
    w.n8n.executions["7003"].update(status="running", stoppedAt=None)              # it may still write its older data
    assert w.look("7002")[0].verification != INCOMPLETE


def test_a_retry_whose_origin_cannot_be_read_does_not_end_an_approval(w):
    w.ran("7001")
    w.ran("7002", started=T0 + 10 * MIN, lead={"qualification_score": 20})
    plan = w.approved("7002")
    w.ran("7003", started=T0 + 40 * MIN, retryOf="7001")
    first = w.n8n.executions.pop("7001")
    with pytest.raises(Refused, match="could not be confirmed"):
        w.engine().apply(plan["id"])
    w.n8n.executions["7001"] = first
    assert w.engine().apply(plan["id"])["status"] == L.DONE and w.hubspot.value("555", "lead_score") == "20"


def succeeded_on_retry(w):
    w.n8n.add("7001", "lead_qualification", NODES, {"Webhook": {"email": "ada@example.com"}, "Enrich": ERROR_429}, status="error", started=T0)
    w.n8n.add("7002", "lead_qualification", NODES, {**BEGUN, "Update qualification": {"id": "555"}}, status="success", started=T0 + 5 * MIN, retryOf="7001")
    for name, value in (("lead_score", "87"), ("qualification_status", "qualified")):
        w.hubspot.change("555", name, value, "INTEGRATION", T0 + 5 * MIN)


def test_an_older_execution_never_replaces_what_its_retry_showed(w):
    succeeded_on_retry(w)
    results, _ = w.engine(writes=False).detect(w.policy, 24, 50, include_success=True)
    assert {r.execution.id for r in results} == {"7001", "7002"}
    assert [o["verification"] for o in w.ledger.operations()] == [COMPLETE]
    w.look("7001")
    assert [o["verification"] for o in w.ledger.operations()] == [COMPLETE]


def test_detect_follows_a_retry_that_succeeded(w):
    succeeded_on_retry(w)
    w.n8n.executions["7001"]["retrySuccessId"] = "7002"
    for successes in (False, True):
        (r,) = w.engine(writes=False).detect(w.policy, 24, 50, include_success=successes)[0]
        assert (r.execution.id, r.findings[0].verification) == ("7002", COMPLETE)
    del w.n8n.executions["7002"]                                                    # pruned: the original is all there is
    (r,) = w.engine(writes=False).detect(w.policy, 24, 50)[0]
    assert (r.execution.id, r.findings[0].verification) == ("7001", UNKNOWN)


@pytest.mark.parametrize("hours, stored", [(24, 1), (1, 0)])
def test_an_outage_while_a_retry_is_read_leaves_no_second_operation(w, hours, stored):
    w.ran("7001")
    w.ran("7002", started=T0 + 5 * MIN, retryOf="7001")
    if hours == 1:
        w.now = T0 + timedelta(hours=1, minutes=2)                                  # 7001 is no longer in the list
    real = w.n8n.answer
    w.n8n.answer = lambda m, p, kw: FakeResponse(503, {}) if p.endswith("/executions/7002") else real(m, p, kw)
    results = w.engine(writes=False).detect(w.policy, hours, 50)[0]
    assert next(r for r in results if r.execution.id == "7002").findings[0].verification == UNKNOWN
    assert len(w.ledger.operations()) == stored
    w.n8n.answer = real
    assert w.engine().apply(w.approved("7002")["id"])["status"] == L.DONE
    assert [(o["verification"], o["recovery"]) for o in w.ledger.operations()] == [(COMPLETE, "RECOVERED")]


@pytest.mark.parametrize("error, cls", [
    ({"message": "429 - \"slow down\"", "name": "AxiosError", "code": "ERR_BAD_REQUEST", "status": 429}, "rate_limiting"),
    ({"message": "503 - \"\"", "name": "AxiosError", "code": "ERR_BAD_RESPONSE", "statusCode": "503"}, "temporary_api_failure"),
    ({"message": "It broke", "status": "error"}, "unsupported"), ({"message": "It broke", "status": 200}, "unsupported")])
def test_the_status_beside_a_message_counts(w, error, cls):
    e = w.ran()
    e["data"]["resultData"]["runData"]["Update qualification"] = [{"startTime": int((T0 + MIN).timestamp() * 1000), "executionTime": 5, "executionStatus": "success",
                                                                   "data": {"main": [[{"json": {"error": error}}]]}}]
    (f,) = w.look()
    assert (f.failure_class, f.recoverable) == (cls, cls != "unsupported")


def test_the_doubt_about_a_later_execution_names_the_real_reason(w):
    w.ran()
    later = by_hand(w, "7002", {"Webhook": {"email": "bob@example.com"}, "Enrich": ERROR_429}, "error", started=T0 + 5 * MIN)
    main = later["data"]["resultData"]["runData"]["Webhook"][0]["data"]["main"][0]
    main.append({"json": {"email": "cy@example.com"}})
    assert "handled several items" in w.look()[0].reason and "did not get to" not in w.look()[0].reason
    later["data"] = None
    assert "no saved detail" in w.look()[0].reason


def test_the_allowed_values_of_a_number_are_numbers(w):
    before = w.path.read_text()
    w.edit("type: number", "one_of: [87.0, 50.5], type: number")
    w.ran()
    assert w.look()[0].verification == INCOMPLETE
    w.path.write_text(before)
    w.edit("type: number", "one_of: [87, high], type: number")
    with pytest.raises(PolicyError, match="high.*not a number"):
        w.policy


def test_values_entered_by_hand_after_an_interruption_are_not_our_recovery(w):
    w.ran()
    plan = w.approved()
    crash_before_sending(w, "/contacts/555", "PATCH")
    with pytest.raises(Crash):
        w.engine().apply(plan["id"])
    w.now += timedelta(hours=1)
    w.hubspot.change("555", "lead_score", "87")
    w.hubspot.change("555", "qualification_status", "qualified")
    real = w.hubspot.answer

    def answer(m, p, kw):                                                           # who wrote it cannot be read: nothing is claimed
        r = real(m, p, kw)
        if p.endswith("/contacts/555") and "lead_score" in str(kw):
            seen.append(1)
            if len(seen) > 1:
                return FakeResponse(500, {})
        return r
    seen = []
    w.hubspot.answer = answer
    assert w.engine().apply(plan["id"])["status"] == L.APPLYING
    w.hubspot.answer = real
    result = w.engine().apply(plan["id"])
    assert result["status"] == L.NOT_NEEDED and "nothing shows that Dexraflow wrote it" in result["results"][0]["why"]
    (o,) = w.ledger.operations()
    assert (o["recovery"], o["verification"]) == ("NONE", COMPLETE) and len(w.hubspot.writes) == 1        # the one that was lost
    assert w.ledger.attempts(o["key"])[0]["result"] != L.ACCEPTED


def test_a_colleagues_task_after_an_interruption_is_not_our_recovery(full):
    full.ran()
    plan = full.approved()
    crash_before_sending(full, "/objects/tasks", "POST")
    with pytest.raises(Crash):
        full.engine().apply(plan["id"])
    full.hubspot.add_task("555", full.policy.task.subject)
    assert full.engine().apply(plan["id"])["status"] == L.APPLYING                   # ours may still be on its way
    full.now += timedelta(hours=1)
    result = full.engine().apply(plan["id"])
    assert result["results"][-1]["outcome"] == "not_needed" and tasks_made(full) == 1        # the one that was lost
    assert by_kind(full.look())[TASK].verification == COMPLETE


def test_a_lost_write_and_someone_elses_value_are_told_apart(w):
    w.ran()
    plan = w.approved()
    real = w.hubspot.answer

    def answer(m, p, kw):
        if m == "PATCH":                                                            # lost on the way, and a person was quicker
            w.hubspot.change("555", "lead_score", "87")
            w.hubspot.change("555", "qualification_status", "qualified")
            raise requests.ReadTimeout()
        return real(m, p, kw)
    w.hubspot.answer = answer
    assert w.engine().apply(plan["id"])["status"] == L.NOT_NEEDED
    assert w.ledger.operations()[0]["recovery"] != "RECOVERED"


def test_a_plan_made_while_the_recovery_finished_is_refused(w):
    w.ran()
    plan = w.approved()
    late = w.engine(writes=False, ledger=L.Ledger(w.db, lambda: w.now))
    real = late.ledger.add_plan

    def add(body):
        assert w.engine().apply(plan["id"])["status"] == L.DONE
        return real(body)
    late.ledger.add_plan = add
    with pytest.raises(DexraflowError) as e:
        late.plan(w.policy, "7001")
    assert e.value.code == "DX503" and w.ledger.operations()[0]["recovery"] == "RECOVERED" and len(w.ledger.plans()) == 1


# ================================================================ the fourth review
@pytest.mark.parametrize("second_retries", ["7002", "7001"])
def test_a_success_on_the_second_retry_settles_the_whole_chain(w, second_retries):
    stopped = {"Webhook": {"email": "ada@example.com"}, "Enrich": ERROR_429}
    by_hand(w, "7001", stopped, "error")
    by_hand(w, "7002", stopped, "error", started=T0 + 5 * MIN, retryOf="7001")
    by_hand(w, "7003", {**BEGUN, "Update qualification": {"id": "555"}}, "success", started=T0 + 9 * MIN, retryOf=second_retries)
    w.n8n.executions[second_retries]["retrySuccessId"] = "7003"
    for name, value in (("lead_score", "87"), ("qualification_status", "qualified")):
        w.hubspot.change("555", name, value, "INTEGRATION", T0 + 9 * MIN)
    for successes in (False, True):
        (r,) = w.engine(writes=False).detect(w.policy, 24, 50, include_success=successes)[0]
        assert (r.execution.id, r.findings[0].verification) == ("7003", COMPLETE)


def test_a_success_that_n8n_no_longer_has_may_have_made_the_task(full):
    full.ran("7001", retrySuccessId="7002")                                         # 7002 is deleted, and its task renamed
    full.hubspot.add_task("555", "Renamed by a rep")
    f = by_kind(full.look())
    assert (f[TASK].verification, f[TASK].recoverable, f[UPDATE].verification) == (UNKNOWN, False, INCOMPLETE)


@pytest.mark.parametrize("status", ["running", "waiting"])
def test_an_unfinished_retry_of_an_older_execution_only_delays(w, status):
    w.ran("7001")
    w.ran("7002", started=T0 + 10 * MIN, lead={"qualification_score": 20})
    plan = w.approved("7002")
    w.ran("7003", started=T0 + 40 * MIN, retryOf="7001")
    w.n8n.executions["7003"]["status"] = status
    with pytest.raises(Refused, match="may still write older data"):
        w.engine().apply(plan["id"])
    w.n8n.executions["7003"]["status"] = "error"
    assert w.engine().apply(plan["id"])["status"] == L.DONE


def report(x):
    out = []
    cli.cmd_report(x.ledger, False, out.append)
    return "\n".join(out)


def test_a_slow_task_beside_a_colleagues_is_waited_for_and_recognised(full):
    full.ran()
    plan = full.approved()
    real, sent = full.hubspot.answer, []

    def answer(m, p, kw):
        if m == "POST" and p.endswith("/objects/tasks"):
            sent.append((m, p, kw))
            full.hubspot.add_task("555", full.policy.task.subject)
            raise requests.ReadTimeout()
        return real(m, p, kw)
    full.hubspot.answer = answer
    first = full.engine().apply(plan["id"])
    assert first["status"] == L.APPLYING and "may still be on its way" in first["results"][-1]["why"]
    full.hubspot.answer = real
    real(*sent[0])                                                                  # now it arrives
    second = full.engine().apply(plan["id"])
    assert second["status"] == L.DONE and "please look at the contact" in second["results"][-1]["why"]
    states = {o["kind"]: (o["recovery"], o["verification"]) for o in full.ledger.operations()}
    assert states[TASK] == ("RECOVERED", CONFLICTED) and "has no such task" not in report(full) and tasks_made(full) == 1


@pytest.mark.parametrize("lost", [True, False])
def test_our_task_is_recognised_when_a_second_one_appears(full, lost):
    full.ran()
    plan = full.approved()
    real = full.hubspot.answer

    def answer(m, p, kw):
        r = real(m, p, kw)
        if m == "POST" and p.endswith("/objects/tasks"):
            full.hubspot.add_task("555", full.policy.task.subject)
            if lost:
                raise requests.ReadTimeout()
        return r
    full.hubspot.answer = answer
    result = full.engine().apply(plan["id"])
    assert result["results"][-1]["outcome"] == "recovered" and "2 such tasks" in result["results"][-1]["why"]
    assert "has no such task" not in report(full) and tasks_made(full) == 1
