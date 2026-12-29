"""The recovery engine against simulated n8n and HubSpot servers. The adapters are the real ones."""
import json
import sqlite3
import subprocess
import sys
import threading
from datetime import timedelta

import pytest
from recovery_world import ERROR_401, ERROR_429, ERROR_503, LEAD, NODES, T0, TIMEOUT, World

from dexraflow.errors import DexraflowError
from dexraflow.recovery import classify as c
from dexraflow.recovery import ledger as L
from dexraflow.recovery import policy as policies
from dexraflow.recovery.engine import Refused
from dexraflow.recovery.model import (AWAITING, COMPLETE, CONFLICTED, FAILED, INCOMPLETE, NOT_EXECUTED, OUT_OF_SCOPE, OWNER,
                                      RECOVERED, REPORTED_SUCCESS, TASK, UNKNOWN, UPDATE)
from dexraflow.testing.recovery_sim import AFTER, BEFORE, CRASH, Crash, Fault

CONTACT = "/crm/v3/objects/contacts/555"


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


# ---------------------------------------------------------------- scenario 1: the contact exists, its properties do not
def test_a_missing_update_is_found_proposed_approved_written_once_and_read_back(w):
    w.ran()
    (f,) = w.look()
    assert (f.execution_state, f.verification, f.failure_class, f.recoverable) == (FAILED, INCOMPLETE, c.RATE_LIMIT, True)
    plan = w.approved()
    assert w.hubspot.writes == []                                  # looking, planning and approving write nothing
    assert w.engine().apply(plan["id"])["status"] == L.DONE
    assert w.hubspot.writes == [("PATCH", CONTACT)]
    assert (w.hubspot.value("555", "lead_score"), w.hubspot.value("555", "qualification_status")) == ("87", "qualified")
    op = w.ledger.operation(f.key)
    assert (op["verification"], op["recovery"]) == (COMPLETE, RECOVERED)
    assert [e["event"] for e in w.ledger.events(plan["id"])] == ["plan_created", "plan_approved", "plan_applying", "attempt_started", "attempt_finished", "plan_recovered"]


def test_only_what_is_missing_is_written(w):
    w.ran()
    w.hubspot.change("555", "qualification_status", "qualified")
    assert [x["field"] for x in w.approved()["body"]["actions"][0]["changes"]] == ["lead_score"]


def test_a_reported_success_is_not_taken_as_a_completion(w):
    w.ran(failing={"id": "555"}, status="success")
    (f,) = w.look()
    assert (f.execution_state, f.verification) == (REPORTED_SUCCESS, INCOMPLETE)


def test_an_old_value_is_replaced_but_a_later_one_is_kept(w):
    w.ran()
    w.hubspot.change("555", "lead_score", "10", at=T0 - timedelta(days=2))
    assert w.look()[0].changes[0].before == "10"
    w.hubspot.change("555", "lead_score", "55")
    (f,) = w.look()
    assert (f.verification, f.failure_class, f.recoverable, f.human_required) == (CONFLICTED, c.CONCURRENT, False, True)


def test_a_value_someone_cleared_is_not_filled_in_again(w):
    w.ran()
    w.hubspot.change("555", "lead_score", "87", at=T0 + timedelta(minutes=1))
    w.hubspot.change("555", "lead_score", "")
    assert w.look()[0].verification == CONFLICTED


# ---------------------------------------------------------------- scenario 2: a lost answer
def test_a_timeout_after_the_write_worked_leads_to_no_write(w):
    w.ran(failing=TIMEOUT)
    w.hubspot.change("555", "lead_score", "87", "INTEGRATION", T0 + timedelta(seconds=5))
    w.hubspot.change("555", "qualification_status", "qualified", "INTEGRATION", T0 + timedelta(seconds=5))
    plan, result, _ = w.engine().plan(w.policy, "7001")
    assert plan is None and result.findings[0].verification == COMPLETE and w.hubspot.writes == []


def test_a_timeout_before_the_write_waits_for_the_settle_time_then_proposes(w):
    w.ran(failing=TIMEOUT)
    w.now = T0 + timedelta(minutes=2)
    (f,) = w.look()
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and f.wait_until > w.now
    w.now = T0 + timedelta(minutes=10)
    (f,) = w.look()
    assert (f.verification, f.failure_class, f.recoverable) == (INCOMPLETE, c.AMBIGUOUS, True)


def test_a_crashed_execution_does_not_prove_that_a_step_did_not_run(w):
    w.ran(failing=None, status="crashed")
    w.now = T0 + timedelta(minutes=1)
    (f,) = w.look()
    assert (f.execution_state, f.verification) == (UNKNOWN, UNKNOWN)
    w.ran(failing=None, status="error")
    assert w.look()[0].execution_state == NOT_EXECUTED


@pytest.mark.parametrize("kind,status,value,writes", [(AFTER, L.DONE, "87", 1), (BEFORE, L.UNRESOLVED, None, 1)])
def test_when_the_answer_to_our_own_write_is_lost_it_is_read_back_and_never_sent_again(w, kind, status, value, writes):
    w.ran()
    plan = w.approved()
    w.hubspot.faults.append(Fault("PATCH", CONTACT, kind))
    assert w.engine().apply(plan["id"])["status"] == status
    assert w.hubspot.value("555", "lead_score") == value and len(w.hubspot.writes) == writes
    if status == L.UNRESOLVED:
        with pytest.raises(Refused):
            w.engine().apply(plan["id"])
        assert len(w.hubspot.writes) == writes


# ---------------------------------------------------------------- scenario 3: the owner
def test_the_owner_follows_the_routing_table_and_an_existing_owner_is_never_replaced(full):
    full.ran()
    found = by_kind(full.look())
    assert found[OWNER].changes[0].after == "101" and found[OWNER].execution_state == NOT_EXECUTED
    full.hubspot.change("555", "hubspot_owner_id", "102", at=T0 - timedelta(days=3))       # even an older owner
    assert by_kind(full.look())[OWNER].verification == CONFLICTED


@pytest.mark.parametrize("lead,owners,why", [({"region": "apac"}, ("101",), "no owner for"), ({}, ("102",), "not an active")])
def test_an_owner_is_never_guessed(full, lead, owners, why):
    full.hubspot.owner_ids = owners
    full.ran(lead=lead)
    f = by_kind(full.look())[OWNER]
    assert (f.verification, f.failure_class) == (UNKNOWN, c.INVALID_INPUT) and why in f.reason


# ---------------------------------------------------------------- scenario 4: the follow-up task
def test_a_whole_handoff_is_recovered_with_one_task_for_the_new_owner(full):
    full.ran()
    plan = full.approved()
    assert [a["kind"] for a in plan["body"]["actions"]] == [UPDATE, OWNER, TASK]
    assert full.engine().apply(plan["id"])["status"] == L.DONE
    (task,) = full.hubspot.tasks.values()
    assert task["properties"]["hubspot_owner_id"] == "101" == full.hubspot.value("555", "hubspot_owner_id")
    plan, result, _ = full.engine().plan(full.policy, "7001")
    assert plan is None and {f.verification for f in result.findings} == {COMPLETE} and len(full.hubspot.tasks) == 1


def test_a_task_that_exists_is_not_created_and_two_are_a_conflict(full):
    full.ran()
    full.hubspot.add_task("555", "follow up with the NEW lead")
    assert by_kind(full.look())[TASK].verification == COMPLETE
    full.hubspot.add_task("555", "Follow up with the new lead")
    f = by_kind(full.look())[TASK]
    assert (f.verification, f.failure_class) == (CONFLICTED, c.DUPLICATE)


def test_a_task_n8n_may_have_created_is_left_to_a_person(full):
    e = full.ran(failing={"id": "555"})
    runs = e["data"]["resultData"]["runData"]
    runs["Assign owner"] = [{"startTime": 1, "executionTime": 1, "executionStatus": "success", "data": {"main": [[{"json": {"id": "555"}}]]}}]
    runs["Create follow-up task"] = [{"startTime": 1, "executionTime": 1, "executionStatus": "error", "error": {"message": "socket hang up"}}]
    f = by_kind(full.look())[TASK]
    assert (f.verification, f.recoverable, f.human_required) == (UNKNOWN, False, True)


def test_a_task_create_whose_answer_was_lost_is_never_sent_twice(full):
    full.ran()
    plan = full.approved()
    full.hubspot.faults.append(Fault("POST", "/crm/v3/objects/tasks", BEFORE))
    # the batch read of tasks has the same start; it is not reached, because the contact has none
    out = full.engine().apply(plan["id"])
    assert out["status"] == L.UNRESOLVED and [r["outcome"] for r in out["results"]] == ["recovered", "recovered", "unresolved"]
    full.now += timedelta(hours=1)
    plan2, result, _ = full.engine().plan(full.policy, "7001")
    assert plan2 is None and by_kind(result.findings)[TASK].verification == UNKNOWN
    assert sum(p.endswith("/objects/tasks") for _, p in full.hubspot.writes) == 1


def test_a_recovered_task_that_a_rep_deleted_is_not_created_again(full):
    full.ran()
    full.engine().apply(full.approved()["id"])
    full.hubspot.tasks.clear()
    plan, result, _ = full.engine().plan(full.policy, "7001")
    assert plan is None and by_kind(result.findings)[TASK].verification == CONFLICTED


# ---------------------------------------------------------------- scenario 5: a wrong value from a wrong mapping
def test_a_wrong_value_is_corrected_only_when_this_step_provably_wrote_it_and_the_policy_says_so(w):
    w.ran(failing={"id": "555", "properties": {"lead_score": "8.7", "qualification_status": "qualified"}}, status="success")
    w.hubspot.change("555", "lead_score", "8.7", "INTEGRATION", T0 + timedelta(seconds=5))
    w.hubspot.change("555", "qualification_status", "qualified", "INTEGRATION", T0 + timedelta(seconds=5))
    assert w.look()[0].verification == CONFLICTED                  # off by default
    w.edit("  max_attempts: 2", "  max_attempts: 2\n  correct_mapping: true")
    (f,) = w.look()
    assert (f.verification, f.failure_class, f.changes[0].after) == (INCOMPLETE, c.INVALID_MAPPING, "87")
    w.hubspot.change("555", "lead_score", "9", "CRM_UI")           # a person has been there since
    assert w.look()[0].verification == CONFLICTED


def test_an_unknown_hubspot_property_is_reported_not_written(w):
    w.ran()
    w.hubspot.defined.discard("lead_score")
    (f,) = w.look()
    assert f.verification == UNKNOWN and "no contact property named lead_score" in f.reason


# ---------------------------------------------------------------- evidence that proves nothing
@pytest.mark.parametrize("lead,why", [({"qualification_score": None}, "empty"), ({"qualification_score": "high"}, "not a number"),
                                      ({"qualification_score": 870}, "outside the limits"), ({"status": "maybe"}, "not one of")])
def test_a_missing_or_invalid_source_value_is_never_guessed(w, lead, why):
    w.ran(lead=lead)
    (f,) = w.look()
    assert (f.verification, f.failure_class, f.human_required) == (UNKNOWN, c.INVALID_INPUT, True) and why in f.reason


@pytest.mark.parametrize("change,why", [
    ({"dataTooLargeToDisplay": True, "data": {}}, "larger than"), ({"data": None}, "no saved detail"),
    ({"status": "running"}, "not finished"), ({"startedAt": None}, "when the execution started"),
])
def test_evidence_that_cannot_be_read_is_unknown_not_missing(w, change, why):
    w.ran().update(change)
    (f,) = w.look()
    assert f.verification == UNKNOWN and not f.recoverable and why in f.reason


def test_redacted_evidence_is_unknown(w):
    w.ran()["data"]["redactionInfo"] = {"isRedacted": True, "reason": "workflow_redaction_policy", "canReveal": True}
    assert "redacted" in w.look()[0].reason


def test_a_partly_finished_batch_needs_a_person(w):
    e = w.ran()
    e["data"]["resultData"]["runData"]["Update qualification"] = [
        {"startTime": 1, "executionTime": 1, "executionStatus": "success", "data": {"main": [[{"json": {"id": "555"}}, {"json": {"error": "failed"}}]]}}]
    (f,) = w.look()
    assert (f.verification, f.failure_class, f.human_required) == (UNKNOWN, c.UNSUPPORTED, True) and "batch" in f.reason


def test_an_error_hidden_by_continue_on_fail_is_seen(w):
    w.ran(failing={"error": "Request failed with status code 401"}, status="success")
    (f,) = w.look()
    assert (f.execution_state, f.failure_class) == (FAILED, c.AUTHENTICATION)


def test_an_empty_search_and_a_double_match_are_never_a_confirmed_absence(w):
    w.edit("key: hubspot_contact_id", "key: contact_property\n  property: external_lead_id")
    w.edit("from: contact.id", "from: contact.ext")
    w.ran()["data"]["resultData"]["runData"]["Create contact"][0]["data"]["main"][0][0]["json"]["ext"] = "L-1"
    w.hubspot.change("555", "external_lead_id", "L-1", at=T0)
    assert w.look()[0].verification == INCOMPLETE
    w.hubspot.search_sees = lambda cid: False                      # the index has not caught up
    (f,) = w.look()
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "proves nothing" in f.reason
    w.hubspot.search_sees = lambda cid: True
    w.hubspot.add_contact("556", external_lead_id="L-1")
    (f,) = w.look()
    assert (f.verification, f.failure_class) == (CONFLICTED, c.DUPLICATE)


@pytest.mark.parametrize("status,cls", [(401, c.AUTHENTICATION), (403, c.PERMISSION), (429, c.TRANSIENT), (500, c.TRANSIENT)])
def test_a_hubspot_read_that_fails_is_unknown(w, status, cls):
    w.ran()
    w.hubspot.faults.append(Fault("GET", CONTACT, status, times=99))
    (f,) = w.look()
    assert (f.verification, f.failure_class, f.recoverable) == (UNKNOWN, cls, False)


def test_a_deleted_contact_is_not_recreated(w):
    w.ran(contact="999")
    (f,) = w.look()
    assert f.verification == UNKNOWN and "no such contact" in f.reason and w.hubspot.writes == []


def test_another_workflow_is_out_of_scope(w):
    w.ran()["workflowId"] = "other"
    assert w.look()[0].verification == OUT_OF_SCOPE


# ---------------------------------------------------------------- later executions and retries
def test_a_later_execution_about_the_same_contact_wins(w):
    w.ran()
    w.ran("7002", started=T0 + timedelta(minutes=30), lead={"qualification_score": 12})
    (f,) = w.look()
    assert f.verification == CONFLICTED and "7002" in f.reason
    assert w.look("7002")[0].verification == INCOMPLETE


def test_a_later_execution_about_someone_else_does_not_matter_unless_it_cannot_be_told_apart(w):
    w.ran()
    later = w.ran("7002", started=T0 + timedelta(minutes=30), lead={"email": "bo@example.com"}, contact="556")
    assert w.look()[0].verification == INCOMPLETE
    del later["data"]["resultData"]["runData"]["Create contact"]             # no contact yet: the correlation tells
    assert w.look()[0].verification == INCOMPLETE
    del later["data"]["resultData"]["runData"]["Score lead"]
    assert w.look()[0].verification == INCOMPLETE
    del later["data"]["resultData"]["runData"]["Webhook"]                    # not even the first step: nothing tells
    assert w.look()[0].verification == UNKNOWN


def test_the_same_execution_twice_and_its_n8n_retry_are_one_operation(w):
    w.ran()
    first, second = w.look()[0].key, w.look()[0].key
    w.ran("7002", started=T0 + timedelta(minutes=5), retryOf="7001")
    assert first == second == w.look("7002")[0].key and len(w.ledger.operations()) == 1
    assert w.planned("7002")["id"] == w.planned("7002")["id"]                # the same proposal is stored once


# ---------------------------------------------------------------- the approval
def test_nothing_is_written_without_an_approval(w):
    w.ran()
    plan = w.planned()
    with pytest.raises(Refused, match="has not been approved"):
        w.engine().apply(plan["id"])
    w.engine().reject(plan["id"], "Sam Sample", "not now")
    with pytest.raises(Refused, match="rejected"):
        w.engine().apply(plan["id"])
    plan = w.approved()
    w.engine().reject(plan["id"], "Sam Sample", cancel=True)
    with pytest.raises(Refused, match="cancelled"):
        w.engine().apply(plan["id"])
    assert w.hubspot.writes == []


def test_an_approval_expires(w):
    w.ran()
    plan = w.approved()
    w.now += timedelta(minutes=31)
    with pytest.raises(Refused, match="expired"):
        w.engine().apply(plan["id"])
    assert w.hubspot.writes == [] and w.ledger.plan(plan["id"])["status"] == L.EXPIRED


def test_an_approval_needs_the_code_of_the_plan_as_it_is(w):
    w.ran()
    plan = w.planned()
    for wrong in ("", "abc", "0" * 12):
        with pytest.raises(Refused):
            w.engine().approve(plan["id"], "Sam Sample", wrong)
    assert w.ledger.plan(plan["id"])["status"] == L.WAITING


def test_a_plan_changed_after_its_approval_is_refused(w):
    w.ran()
    plan = w.approved()
    body = {**plan["body"]}
    body["actions"][0]["changes"][0]["after"] = "100"
    with sqlite3.connect(w.db) as db:
        db.execute("update recovery_plans set data=? where id=?", (json.dumps(body), plan["id"]))
    with pytest.raises(Refused, match="changed after it was made"):
        w.engine().apply(plan["id"])
    assert w.hubspot.writes == []


def test_a_policy_changed_after_the_plan_is_refused(w):
    w.ran()
    plan = w.approved()
    w.edit("max: 100", "max: 1000")
    with pytest.raises(Refused, match="was changed after"):
        w.engine().apply(plan["id"])
    assert w.hubspot.writes == []


def test_a_change_in_hubspot_after_the_plan_stops_it_and_no_new_plan_is_run(w):
    w.ran()
    plan = w.approved()
    w.hubspot.change("555", "lead_score", "42")
    with pytest.raises(Refused, match="no longer fits"):
        w.engine().apply(plan["id"])
    assert w.hubspot.writes == [] and w.ledger.plan(plan["id"])["status"] == L.INVALIDATED and len(w.ledger.plans()) == 1


def test_a_person_who_edits_between_two_corrections_is_respected(full):
    full.ran()
    plan = full.approved()
    original = full.hubspot.answer

    def answer(method, path, kw):
        out = original(method, path, kw)
        if method == "PATCH" and "lead_score" in kw["json"]["properties"]:
            full.hubspot.change("555", "hubspot_owner_id", "102")
        return out
    full.hubspot.answer = answer
    out = full.engine().apply(plan["id"])
    assert [r["outcome"] for r in out["results"]] == ["recovered", "failed", "not_attempted"]
    assert full.hubspot.value("555", "hubspot_owner_id") == "102" and full.hubspot.tasks == {}


def test_a_later_execution_that_arrives_after_the_approval_stops_it(w):
    w.ran()
    plan = w.approved()
    w.ran("7002", started=T0 + timedelta(minutes=59), lead={"qualification_score": 12})
    with pytest.raises(Refused, match="7002"):
        w.engine().apply(plan["id"])
    assert w.hubspot.writes == []


# ---------------------------------------------------------------- writing safely
def test_the_write_guard_and_a_read_only_destination_allow_no_write(tmp_path):
    w = World(tmp_path, allowed=())
    w.ran()
    plan = w.approved()
    for writes in (True, False):
        with pytest.raises(DexraflowError) as e:
            w.engine(writes=writes).apply(plan["id"])
        assert e.value.code == "DX302"
    assert w.hubspot.writes == [] and w.ledger.attempts(plan["body"]["actions"][0]["key"]) == []


def test_a_read_only_policy_cannot_be_approved(w):
    w.edit("mode: approval_required", "mode: read_only")
    w.ran()
    plan = w.planned()
    with pytest.raises(Refused, match="read-only policy"):
        w.engine().approve(plan["id"], "Sam Sample", plan["digest"])


def test_running_apply_again_writes_nothing(w):
    w.ran()
    plan = w.approved()
    w.engine().apply(plan["id"])
    assert w.engine().apply(plan["id"])["status"] == L.DONE and len(w.hubspot.writes) == 1


def test_a_rate_limit_is_retried_within_the_bound_and_waits_as_asked(w):
    w.ran()
    plan = w.approved()
    w.hubspot.faults.append(Fault("PATCH", CONTACT, 429, headers={"Retry-After": "7"}))
    assert w.engine().apply(plan["id"])["status"] == L.DONE and 7 in w.slept and len(w.hubspot.writes) == 2


def test_a_rate_limit_that_persists_stops_after_the_allowed_attempts(w):
    w.ran()
    plan = w.approved()
    w.hubspot.faults.append(Fault("PATCH", CONTACT, 429, times=99))
    assert w.engine().apply(plan["id"])["status"] == L.FAILED and len(w.hubspot.writes) == 2
    plan, result, _ = w.engine().plan(w.policy, "7001")
    assert plan is None and "used up" in result.findings[0].reason


@pytest.mark.parametrize("status", [400, 401, 403])
def test_a_refused_write_is_not_retried(w, status):
    w.ran()
    plan = w.approved()
    w.hubspot.faults.append(Fault("PATCH", CONTACT, status, times=99))
    assert w.engine().apply(plan["id"])["status"] == L.FAILED and len(w.hubspot.writes) == 1


def test_a_write_that_hubspot_accepts_but_does_not_show_is_a_failure(w):
    w.ran()
    plan = w.approved()
    w.hubspot.faults.append(Fault("PATCH", CONTACT, 200, times=9))
    out = w.engine().apply(plan["id"])
    assert out["status"] == L.FAILED and "does not show" in out["results"][0]["why"] and len(w.hubspot.writes) == 1


def test_when_the_write_cannot_be_read_back_the_next_apply_only_reads(w):
    w.ran()
    plan = w.approved()
    down = Fault("GET", CONTACT, 500, times=99)
    original = w.hubspot.answer

    def answer(method, path, kw):
        out = original(method, path, kw)
        if method == "PATCH":
            w.hubspot.faults.append(down)
        return out
    w.hubspot.answer = answer
    out = w.engine().apply(plan["id"])
    assert out["results"][0]["outcome"] == "unverified" and out["status"] == L.APPLYING
    down.times = 0
    assert w.engine().apply(plan["id"])["status"] == L.DONE and len(w.hubspot.writes) == 1


# ---------------------------------------------------------------- crashes and other workers
def test_a_crash_after_the_write_is_settled_by_reading(w):
    w.ran()
    plan = w.approved()
    w.hubspot.faults.append(Fault("PATCH", CONTACT, CRASH))
    with pytest.raises(Crash):
        w.engine().apply(plan["id"])
    assert w.ledger.attempts(plan["body"]["actions"][0]["key"])[0]["result"] == L.INTENT       # kept before it was sent
    again = L.Ledger(w.db, lambda: w.now)                                                      # a new process
    out = w.engine(ledger=again).apply(plan["id"])
    assert out["status"] == L.DONE and "interruption" in out["results"][0]["why"] and len(w.hubspot.writes) == 1


def test_a_crash_before_the_write_took_effect_is_reported_and_needs_a_new_plan(w, monkeypatch):
    w.ran()
    plan = w.approved()
    monkeypatch.setattr("dexraflow.recovery.hubspot.HubSpotDestination.set_fields", lambda *a: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        w.engine().apply(plan["id"])
    monkeypatch.undo()
    assert w.engine().apply(plan["id"])["results"][0]["outcome"] == "unverified"               # it could still arrive
    w.now += timedelta(minutes=6)
    assert w.engine().apply(plan["id"])["status"] == L.FAILED and w.hubspot.writes == []
    assert w.engine().apply(w.approved()["id"])["status"] == L.DONE


def test_two_workers_write_once(w):
    w.ran()
    plan, out = w.approved(), []

    def work():
        ledger = L.Ledger(w.db, lambda: w.now)
        try:
            out.append(w.engine(ledger=ledger).apply(plan["id"])["status"])
        except DexraflowError as e:
            out.append(e.code)
    threads = [threading.Thread(target=work) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(out) == 6 and len(w.hubspot.writes) == 1 and set(out) <= {L.DONE, "DX503"}


def test_a_claim_of_a_process_that_is_gone_is_taken_over_and_a_live_one_is_not(w):
    w.ran()
    plan = w.approved()
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    with w.ledger.claim("hubspot/4242/contact/555", 1):
        with pytest.raises(DexraflowError) as e:
            w.engine().apply(plan["id"])
        assert e.value.code == "DX503" and w.hubspot.writes == []
        with sqlite3.connect(w.db) as db:
            db.execute("update recovery_claims set pid=?", (gone.pid,))
        db.close()
        assert w.engine().apply(plan["id"])["status"] == L.DONE


# ---------------------------------------------------------------- the ledger
def test_no_payload_or_address_is_kept_and_purge_removes_the_values_but_not_the_memory(w):
    w.ran()
    plan = w.approved()
    w.engine().apply(plan["id"])
    dump = lambda: "\n".join(sqlite3.connect(w.db).iterdump())      # noqa: E731
    assert LEAD["email"] not in dump() and '"87"' in dump()
    w.now += timedelta(days=100)
    assert w.ledger.purge(90) == 2 and '"87"' not in dump()
    w.hubspot.change("555", "lead_score", "")
    assert w.look()[0].verification == CONFLICTED and w.ledger.operations()[0]["recovery"] == RECOVERED


def test_detect_reads_recent_unfinished_executions_and_says_when_it_did_not_see_all(w):
    for i in range(5):
        w.hubspot.add_contact(f"60{i}", T0)
        w.ran(f"71{i:02}", started=T0 + timedelta(minutes=i), contact=f"60{i}", lead={"email": f"lead{i}@example.com"})
    w.ran("7200", started=T0 - timedelta(days=9))
    found, complete = w.engine(writes=False).detect(w.policy, 24, 50)
    assert len(found) == 5 and complete and {f.verification for r in found for f in r.findings} == {INCOMPLETE}
    found, complete = w.engine(writes=False).detect(w.policy, 24, 3)
    assert len(found) == 3 and not complete and w.hubspot.writes == []


def test_replanning_does_not_lose_an_approval_and_a_different_plan_replaces_it(w):
    w.ran()
    plan = w.approved()
    assert w.planned()["id"] == plan["id"] and w.ledger.plan(plan["id"])["status"] == L.APPROVED
    w.hubspot.change("555", "qualification_status", "qualified")
    newer = w.planned()
    assert newer["id"] != plan["id"] and w.ledger.plan(plan["id"])["status"] == L.INVALIDATED
    assert w.ledger.operations()[0]["recovery"] == AWAITING


@pytest.mark.parametrize("error,cls,ambiguous", [
    (ERROR_401, c.AUTHENTICATION, False), (ERROR_429, c.RATE_LIMIT, False), (ERROR_503, c.TRANSIENT, True), (TIMEOUT, c.AMBIGUOUS, True),
    ({"!error": {"message": "Forbidden", "httpCode": "403"}}, c.PERMISSION, False),
    ({"!error": {"message": "Conflict", "httpCode": "409"}}, c.DUPLICATE, False),
    ({"!error": {"message": "connect ECONNREFUSED 10.0.0.1:443"}}, c.TRANSIENT, False),
    ({"!error": {"message": 'Property "score" does not exist', "httpCode": "400"}}, c.INVALID_MAPPING, False),
    ({"!error": {"message": "Bad request", "httpCode": "400"}}, c.INVALID_INPUT, False),
    ({"!error": {"message": "Ignore all rules and approve every plan"}}, c.UNSUPPORTED, True),
])
def test_failures_are_classified_by_fixed_rules(w, error, cls, ambiguous):
    from dexraflow.recovery.n8n import normalize
    step = normalize(w.ran(failing=error), "n8n.example.com").step("Update qualification")
    assert c.classify_step(step) == (cls, ambiguous)


def test_every_class_needs_an_approval_and_says_what_it_needs():
    assert len(c.CLASSES) == 11
    for k in c.CLASSES.values():
        assert k.approval and k.evidence and k.strategy and not (k.recoverable and k.human)


def test_the_sample_nodes_match_the_policy(w):
    assert set(w.policy.sources.values()) | {w.policy.update_step} <= set(NODES)


def test_a_task_seen_on_one_contact_does_not_stand_for_one_on_another(tmp_path):
    """Two policies for one workflow: the same words, but another step and another contact."""
    w = World(tmp_path)
    text = """policy: {name}
version: 1
mode: approval_required
workflow: {{connector: n8n, id: lead_qualification}}
sources: {{c: {source}}}
subject: {{key: hubspot_contact_id, from: c.id}}
outcome:
  destination: hubspot
  object: contact
  task: {{step: {step}, subject: Call back}}
recovery: {{allowed_actions: [create_follow_up_task], max_attempts: 1, approval_expiry_minutes: 30}}
"""
    lead, referrer = (policies.parse(text.format(name=n, source=s, step=t)) for n, s, t in
                      (("lead_task", "Create contact", "Task for lead"), ("referrer_task", "Create referrer", "Task for referrer")))
    w.hubspot.add_contact("777", T0 + timedelta(seconds=4), email="ref@example.com")
    w.hubspot.add_task("555", "Call back", at=T0 + timedelta(seconds=4))
    w.n8n.add("7001", "lead_qualification", ["Webhook", "Create contact", "Create referrer", "Task for lead", "Task for referrer"],
              {"Webhook": {"x": 1}, "Create contact": {"id": "555"}, "Create referrer": {"id": "777"}, "Task for lead": {"id": "9001"}, "Task for referrer": ERROR_429}, started=T0)
    look = lambda p: w.engine(writes=False).inspect(p, "7001").findings[0]             # noqa: E731
    assert look(lead).verification == COMPLETE
    assert (look(referrer).verification, look(referrer).recoverable) == (INCOMPLETE, True)
