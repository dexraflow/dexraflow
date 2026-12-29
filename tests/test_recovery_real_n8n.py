"""What a real n8n 2.50.21 does, and what follows from it.

tests/data/n8n holds answers of its public API, recorded on 2026-12-29 from made-up workflows with
made-up leads, without stack traces and request headers. docs/recovery/validation.md says how they came about.
"""
import json
import os
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
import requests
from recovery_world import ERROR_401, ERROR_429, ERROR_503, NODES, T0, World

from dexraflow import cli as main_cli
from dexraflow.recovery import classify as c
from dexraflow.recovery import cli
from dexraflow.recovery import ledger as L
from dexraflow.recovery.engine import Refused
from dexraflow.recovery.model import COMPLETE, CONFLICTED, FAILED, INCOMPLETE, UNKNOWN, Execution, Step, StepError, digest
from dexraflow.recovery.n8n import normalize
from dexraflow.recovery.sources import EvidenceUnavailable
from dexraflow.testing.recovery_sim import AFTER, BEFORE, Fault

DATA = Path(__file__).parent / "data" / "n8n"
MIN = timedelta(minutes=1)


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


@pytest.fixture
def full(tmp_path):
    return World(tmp_path, "full-handoff.yaml")


def recorded(name) -> Execution:
    return normalize(json.loads((DATA / f"{name}.json").read_text(encoding="utf-8")), "n8n.example.com")


def node(execution, name):
    return next(n for n in execution["workflowData"]["nodes"] if n["name"] == name)


def tasks(w):
    return [t for t in w.hubspot.tasks.values() if t["contact"] == "555"]


# ---------------------------------------------------------------- recorded answers
def test_after_a_crash_the_placeholders_are_not_taken_for_data():
    e = recorded("crash_without_progress")
    assert e.status == "crashed" and not e.readable and "placeholders" in e.why_unreadable
    assert c.classify_step(e.step("Update qualification"))[1]                  # the interrupted write may have arrived
    assert e.step("Assign owner").state == UNKNOWN


@pytest.mark.parametrize("name", ["crash_without_progress", "crash_with_progress"])
def test_the_step_a_crash_interrupted_counts_as_a_lost_answer(name):
    assert c.classify_step(recorded(name).step("Update qualification")) == (c.AMBIGUOUS, True)


@pytest.mark.parametrize("name", ["crash_without_progress", "crash_with_progress"])
def test_after_a_crash_a_start_in_seconds_is_not_read_as_1970(name):
    e = recorded(name)
    assert e.baseline.year == 2026 and abs(e.baseline - e.started_at) < MIN
    assert all(s.started_at.year == 2026 for s in e.steps.values())


def test_after_a_crash_with_saved_progress_the_real_outputs_are_kept():
    e = recorded("crash_with_progress")
    assert e.readable and e.steps["Webhook"].items[0]["body"]["email"] == "crash-true@example.com"


def test_the_first_round_of_a_loop_is_not_taken_for_a_single_record():
    e = recorded("loop_first_round")
    assert len(e.steps["Create contact"].items) == 1 and e.steps["Create contact"].runs == 1      # all that its own output shows
    assert all(e.step(n).batch for n in ("Loop", "Create contact", "Update qualification", "Assign owner"))
    assert not e.step("Webhook").batch


def test_a_failed_step_that_was_handed_several_items_is_a_batch():
    e = recorded("batch_failed")
    failed = next(s for s in e.steps.values() if s.state == FAILED)
    assert failed.items == [] and failed.batch


def test_a_batch_is_seen_when_a_crash_hides_where_the_items_came_from():
    raw = json.loads((DATA / "batch_failed.json").read_text(encoding="utf-8"))
    for run in raw["data"]["resultData"]["runData"]["Update qualification"]:
        run.update(source=[None], executionStatus="crashed")                     # as in crash_with_progress.json
    assert normalize(raw, "n8n.example.com").steps["Update qualification"].batch


def test_a_batch_is_seen_when_the_step_after_it_left_no_record():
    raw = json.loads((DATA / "batch_failed.json").read_text(encoding="utf-8"))
    del raw["data"]["resultData"]["runData"]["Update qualification"]
    raw["status"] = "canceled"
    e = normalize(raw, "n8n.example.com")
    assert e.step("Update qualification").batch and e.step("Assign owner").batch


def test_what_comes_after_a_code_node_is_not_known_to_have_been_wanted():
    e = recorded("code_node")
    assert "Create follow-up task" not in e.due and "Only outside EMEA" in e.due


def test_the_workflow_says_when_successes_are_not_saved():
    assert recorded("success_not_saved").unsaved == "successful" and recorded("code_node").unsaved == ""


# ---------------------------------------------------------------- the evidence
def test_a_later_execution_that_is_still_running_is_found(w):
    w.ran()
    w.ran("7002", failing=None, started=T0 + 5 * MIN, status="running")
    assert not any(e["status"] == "running" for e in w.n8n.request("GET", "https://x/api/v1/executions", params={
        "workflowId": "lead_qualification", "startedAfter": "2020-01-01T00:00:00Z", "limit": 9}).json()["data"])      # as on a real n8n
    (f,) = w.look()
    assert f.verification in (UNKNOWN, CONFLICTED) and "7002" in f.reason and not f.recoverable


def test_an_execution_that_starts_after_the_approval_stops_the_write(w):
    w.ran()
    plan = w.approved()
    w.ran("7002", failing=None, started=T0 + 50 * MIN, status="running")
    with pytest.raises(Refused):
        w.engine().apply(plan["id"])
    assert w.hubspot.writes == []


def test_a_queued_execution_without_a_start_is_not_ignored(w):
    w.ran()
    w.n8n.executions["7002"] = {**w.ran("7002", status="new"), "startedAt": None, "stoppedAt": None, "data": None}
    (f,) = w.look()
    assert f.verification == UNKNOWN and "7002" in f.reason


@pytest.mark.parametrize("setting, word", [("saveDataSuccessExecution", "successful"), ("saveDataErrorExecution", "failed")])
def test_executions_n8n_does_not_save_are_not_counted_as_none(w, setting, word):
    w.ran()["workflowData"]["settings"] = {setting: "none"}
    (f,) = w.look()
    assert f.verification == UNKNOWN and f"not to save the {word}" in f.reason


def test_a_test_run_with_pinned_data_is_no_evidence(w):
    e = w.ran(mode="manual")
    assert w.look()[0].verification == INCOMPLETE                 # a manual run with real outputs still is
    e["workflowData"]["pinData"] = {"Score lead": [{"json": {"qualification_score": 99}}]}
    assert w.look()[0].verification == UNKNOWN


def test_an_error_without_any_record_of_steps_says_so(w):
    w.ran()["data"]["resultData"]["runData"] = {}
    e = w.engine(writes=False).evidence("7001")
    assert not e.readable and e.step("Enrich").state == UNKNOWN


@pytest.mark.parametrize("type_, parameters, wanted", [
    ("n8n-nodes-base.httpRequest", {"method": "POST"}, True), ("n8n-nodes-base.set", {}, True),
    ("n8n-nodes-base.hubspot", {"operation": "upsert"}, True), ("n8n-nodes-base.hubspot", {"operation": "search"}, False),
    ("n8n-nodes-base.httpRequest", {}, False), ("n8n-nodes-base.code", {}, False), ("n8n-nodes-community.hubspot", {}, False),
    ("n8n-nodes-base.salesforce", {"resource": "search", "operation": "query"}, False), ("n8n-nodes-base.salesforce", {"resource": "search"}, False),
    ("n8n-nodes-base.slack", {"resource": "channel", "operation": "history"}, False), ("n8n-nodes-base.slack", {}, True),
    ("n8n-nodes-base.googleSheets", {"operation": "append"}, True), ("n8n-nodes-base.googleSheets", {}, False),
    ("n8n-nodes-base.renameKeys", {}, True), ("n8n-nodes-base.merge", {"mode": "append"}, True), ("n8n-nodes-base.merge", {"mode": "combine"}, False)])
def test_a_task_is_only_created_when_nothing_before_it_could_have_skipped_it(full, type_, parameters, wanted):
    node(full.ran(), "Assign owner").update(type=type_, parameters=parameters)
    task = full.look()[2]
    assert task.verification == (INCOMPLETE if wanted else UNKNOWN), task.reason


def test_a_disabled_node_hands_everything_through(full):
    nodes = [*NODES[:-1], "Switched off", NODES[-1]]
    off = node(full.ran(nodes=nodes), "Switched off")
    off["type"] = "n8n-nodes-base.code"
    assert full.look()[2].verification == UNKNOWN
    off["disabled"] = True
    assert full.look()[2].verification == INCOMPLETE


def test_a_failed_lookup_allows_an_update_with_a_note_but_never_a_task(full):
    e = full.ran(failing=ERROR_503)
    node(e, "Update qualification")["parameters"] = {}                          # a GET: it could have returned nothing
    full.edit("step: Update qualification", "step: Assign owner")
    update, owner, task = full.look()
    assert update.recoverable and owner.recoverable and "please check: 'Update qualification' failed" in owner.evidence[-1]
    assert task.verification == UNKNOWN and "'Update qualification' comes before it" in task.reason


def test_the_retry_of_a_pinned_test_run_is_no_evidence(w):
    w.ran(mode="manual")["workflowData"]["pinData"] = {"Score lead": [{"json": {"qualification_score": 99}}]}
    w.ran("7002", started=T0 + MIN, mode="retry", retryOf="7001")
    assert "pinned" in w.look("7002")[0].reason


@pytest.mark.parametrize("before", ["new", "waiting"])
def test_an_execution_that_starts_to_run_between_two_requests_is_found(w, before):
    w.ran()
    later, answer, seen = w.ran("7002", started=T0 + 5 * MIN, status=before), w.n8n.answer, []

    def moving(method, path, kw):
        r = answer(method, path, kw)
        seen.append((kw.get("params") or {}).get("status"))
        if seen[-1] == before:
            later["status"] = "running"
        return r
    w.n8n.answer = moving
    (f,) = w.look()
    assert "7002" in f.reason and not f.recoverable


def test_an_old_execution_stuck_in_the_queue_is_named_as_such(w):
    w.ran()
    w.n8n.executions["6000"] = {**w.ran("6000", status="new"), "createdAt": (T0 - timedelta(days=6)).isoformat(), "startedAt": None, "stoppedAt": None, "data": None}
    (f,) = w.look()
    assert f.verification == UNKNOWN and "queued in n8n since 2026-11-25" in f.reason and "Delete it" in f.reason


def test_a_script_or_sub_workflow_that_failed_may_have_done_its_work_before():
    failed = Step("Sub", FAILED, error=StepError("status code 401", 401))
    assert c.classify_step(failed) == (c.AUTHENTICATION, False)
    failed.opaque = True
    assert c.classify_step(failed) == (c.AUTHENTICATION, True)


def test_an_n8n_without_the_filter_is_named_as_the_cause(w):
    w.ran()
    w.n8n.faults.append(Fault("GET", "/executions", 400, times=9))
    with pytest.raises(EvidenceUnavailable, match="start time") as e:
        w.engine(writes=False).detect(w.policy, 24, 50)
    assert "Update n8n" in e.value.fix


# ---------------------------------------------------------------- what detect and the proposal say
def said(w, *more):
    out = []
    code = cli.run(main_cli._parser().parse_args(["recovery", "detect", "--policy", str(w.path), *more]), out=out.append, engine=w.engine(writes=False))
    return code, "\n".join(out)


def test_detect_counts_what_has_not_ended(w):
    w.ran(status="running")
    w.ran("7002", status="waiting")
    code, text = said(w)
    assert code == 0 and "2 executions still running, queued or waiting" in text
    assert json.loads(said(w, "--json")[1])["unfinished"] == 2


def test_an_empty_detect_says_that_n8n_lists_only_what_it_saves(w):
    assert "lists only what it saves" in said(w)[1]


def test_the_approver_is_told_that_the_execution_was_stopped(w):
    w.ran(status="canceled")
    assert "stopped by hand before it ended" in "\n".join(cli.proposal(w.planned()))


# ---------------------------------------------------------------- the write
def test_an_edit_made_while_hubspot_was_slow_is_not_overwritten(full):
    full.ran()
    plan = full.approved()

    def a_person_edits():
        full.hubspot.change("555", "lead_score", "42", "CRM_UI")
    original = full.hubspot.request
    seen = []

    def request(method, url, **kw):
        if "/owners" in url:
            seen.append(1)
            if len(seen) == 2:                          # after the contact was read for the last look
                a_person_edits()
                full.now += 3 * MIN
        return original(method, url, **kw)
    full.hubspot.request = request
    engine = full.engine()
    with_result = engine.apply(plan["id"])
    assert len(seen) > 1 and with_result["status"] == L.FAILED
    assert full.hubspot.value("555", "lead_score") == "42" and full.hubspot.writes == []


def test_a_newer_execution_that_starts_during_a_wait_stops_the_write(w):
    w.ran()
    plan = w.approved()
    w.hubspot.faults.append(Fault("PATCH", "/contacts/555", 429, headers={"Retry-After": "25"},
                                  then=lambda: w.ran("7002", failing=None, started=w.now, status="success")))
    result = w.engine().apply(plan["id"])
    assert result["status"] == L.FAILED and "7002" in result["results"][0]["why"]
    assert w.hubspot.value("555", "lead_score") is None


def test_a_task_that_hubspot_lists_late_is_not_called_failed_and_never_made_twice(full):
    full.ran()
    plan, listing = full.approved(), full.hubspot.answer
    full.hubspot.answer = lambda m, p, kw: listing(m, p, kw) if "associations/tasks" not in p else type(listing("GET", "/account-info/v3/details", {}))(200, {"results": []})
    first = full.engine().apply(plan["id"])
    assert first["status"] == L.APPLYING and first["results"][-1]["outcome"] == "unverified"
    full.hubspot.answer = listing
    full.now += 6 * MIN
    assert full.engine().apply(plan["id"])["status"] == L.DONE and len(tasks(full)) == 1


def test_renaming_the_policy_does_not_allow_a_second_task(full):
    full.ran()
    plan = full.approved()
    full.engine().apply(plan["id"])
    full.hubspot.tasks.clear()                                   # someone deleted it: that is a decision, not a gap
    full.edit("policy: recover_lead_handoff", "policy: another_name")
    task = full.look()[2]
    assert task.verification == UNKNOWN and not task.recoverable and "second one" in task.reason


def test_a_lost_task_answer_holds_under_another_policy_name_too(full):
    full.ran()
    plan = full.approved()
    full.hubspot.faults.append(Fault("POST", "/objects/tasks", AFTER))
    full.engine().apply(plan["id"])
    full.hubspot.tasks.clear()
    full.edit("policy: recover_lead_handoff", "policy: another_name")
    assert not full.look()[2].recoverable


def test_one_failed_read_does_not_make_dexraflow_forget_a_task(full):
    full.ran()
    plan, listing = full.approved(), full.hubspot.answer
    full.hubspot.faults.append(Fault("POST", "/objects/tasks", AFTER))
    full.engine().apply(plan["id"])
    full.hubspot.tasks.clear()                                   # it does not show
    full.hubspot.faults.append(Fault("GET", "/contacts/555", 401, times=9))
    full.look()                                                  # the contact cannot be read once
    full.hubspot.faults.clear()
    full.edit("policy: recover_lead_handoff", "policy: another_name")
    assert not full.look()[2].recoverable and listing


def test_a_task_from_before_the_upgrade_is_found_for_a_retry(full):
    full.ran()
    full.ran("7002", started=T0 + MIN, retryOf="7001", mode="retry")
    plan = full.approved("7002")
    full.engine().apply(plan["id"])
    full.hubspot.tasks.clear()
    full.ledger._c.execute("update recovery_operations set data=json_remove(data, '$.root_id')")       # as 0.4 stored it
    full.edit("policy: recover_lead_handoff", "policy: another_name")
    assert not full.look("7002")[2].recoverable


def test_another_task_of_the_same_execution_is_not_held_back(full):
    full.ran(nodes=None)
    full.engine().apply(full.approved()["id"])
    full.edit("policy: recover_lead_handoff", "policy: another_name")
    full.edit("step: Create follow-up task", "step: Book a call")
    full.edit("subject: Follow up with the new lead", "subject: Book a call")
    e = full.n8n.executions["7001"]["workflowData"]
    e["nodes"].append({"name": "Book a call", "type": "n8n-nodes-base.hubspot", "parameters": {}})
    e["connections"]["Create follow-up task"] = {"main": [[{"node": "Book a call", "type": "main", "index": 0}]]}
    assert full.look()[2].recoverable


def test_no_task_for_nobody_while_the_owner_is_still_on_its_way(full):
    full.ran()
    plan = full.approved()
    full.hubspot.faults.append(Fault("PATCH", "/contacts/555", BEFORE))
    full.hubspot.faults.append(Fault("PATCH", "/contacts/555", BEFORE))
    full.engine().apply(plan["id"])
    full.now += 10 * MIN
    plan = full.approved()                                       # the properties again; now the owner's answer is lost
    full.hubspot.faults.clear()
    answer = full.hubspot.answer

    def lose_owner(method, path, kw):
        if method == "PATCH" and "hubspot_owner_id" in kw["json"]["properties"]:
            raise requests.ReadTimeout("lost")
        return answer(method, path, kw)
    full.hubspot.answer = lose_owner
    full.engine().apply(plan["id"])
    full.hubspot.answer = answer
    _, owner, task = full.look()
    assert owner.verification == UNKNOWN and not task.recoverable and "who should own the task" in task.reason and task.wait_until == owner.wait_until


def test_an_accepted_task_stays_open_when_the_owner_changes_at_that_moment(full):
    full.ran()
    plan, listing = full.approved(), full.hubspot.answer

    def late(method, path, kw):
        if "associations/tasks" in path:
            return type(listing("GET", "/account-info/v3/details", {}))(200, {"results": []})
        r = listing(method, path, kw)
        if method == "POST" and path.endswith("/tasks"):
            full.hubspot.change("555", "hubspot_owner_id", "102", "AUTOMATION_PLATFORM")
        return r
    full.hubspot.answer = late
    assert full.engine().apply(plan["id"])["status"] == L.APPLYING
    full.hubspot.answer = listing
    assert full.engine().apply(plan["id"])["status"] == L.DONE and len(tasks(full)) == 1


def test_a_short_outage_at_the_last_look_leaves_the_approval_standing(full):
    full.ran()
    plan, request, lists = full.approved(), full.n8n.request, []

    def slow(method, url, **kw):
        if url.endswith("/executions"):
            lists.append(1)
            if len(lists) == 4:
                full.now += timedelta(seconds=20)
            if len(lists) > 4:
                raise requests.ConnectionError("down")
        return request(method, url, **kw)
    full.n8n.request = slow
    with pytest.raises(Refused, match="could not be confirmed") as e:
        full.engine().apply(plan["id"])
    assert "still stands" in e.value.fix and full.hubspot.writes == [] and full.ledger.plan(plan["id"])["status"] == L.APPROVED
    full.n8n.request = request
    assert full.engine().apply(plan["id"])["status"] == L.DONE


def test_an_old_list_from_a_slow_n8n_is_not_used_for_a_write(w):
    w.ran()
    plan, answer, lists = w.approved(), w.n8n.answer, []

    def slow(method, path, kw):
        r = answer(method, path, kw)
        if path.endswith("/executions"):
            lists.append(1)
            w.now += timedelta(seconds={4: 20, 8: 300}.get(len(lists), 0))
            if len(lists) == 8:                                   # added right after n8n made its list
                w.ran("7002", failing=ERROR_429, started=T0 + 50 * MIN)
        return r
    w.n8n.answer = slow
    result = w.engine().apply(plan["id"])
    assert w.hubspot.writes == [] and "7002" in result["results"][0]["why"]


def test_an_approval_from_before_the_upgrade_still_counts(w):
    w.ran()
    plan = w.approved()
    body = w.ledger.plan(plan["id"])["body"]
    del body["workflow"]["status"]
    w.ledger._c.execute("update recovery_plans set data=?, digest=? where id=?", (json.dumps(body), digest(body), plan["id"]))
    again, _, new = w.engine(writes=False).plan(w.policy, "7001")
    assert again["id"] == plan["id"] and not new


def test_no_task_for_an_owner_who_left(full):
    full.ran()
    full.hubspot.change("555", "hubspot_owner_id", "999", "CRM_UI", T0 + timedelta(seconds=4))
    task = full.look()[2]
    assert task.verification == UNKNOWN and "not an active HubSpot owner" in task.reason and task.human_required


def test_no_task_for_nobody_when_the_owner_cannot_be_decided(full):
    full.ran(lead={"region": "apac"})
    task = full.look()[2]
    assert task.verification == UNKNOWN and "who should own the task" in task.reason


def test_a_missing_owners_permission_is_not_called_temporary(full):
    full.ran()
    full.hubspot.faults.append(Fault("GET", "/owners", 403, times=99))
    assert full.look()[1].failure_class == c.PERMISSION


def test_the_reason_hubspot_gives_is_shown_without_addresses(w):
    w.ran()
    plan = w.approved()
    answer = w.hubspot.answer

    def refuse(method, path, kw):
        if method != "PATCH":
            return answer(method, path, kw)
        r = answer("GET", "/nothing", {})
        r.status_code, r._body = 400, None
        return type(r)(400, {"message": "ada@example.com: 87 was not one of the allowed options"})
    w.hubspot.answer = refuse
    out = []
    cli.run(main_cli._parser().parse_args(["recovery", "apply", f"RP-{plan['id']}"]), out=out.append, engine=w.engine())
    text = "\n".join(out)
    assert "not one of the allowed options" in text and "ada@example.com" not in text
    stored = "\n".join(sqlite3.connect(w.db).iterdump())                      # it can name a contact's values: shown, never stored
    assert "allowed options" not in stored and "HTTP 400" in stored


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such file modes")
def test_a_new_ledger_can_only_be_read_by_its_user(tmp_path):
    L.Ledger(tmp_path / "new.db").close()
    assert (tmp_path / "new.db").stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("failing, cls", [(ERROR_429, c.RATE_LIMIT), (ERROR_503, c.TRANSIENT), (ERROR_401, c.AUTHENTICATION)])
def test_an_ordinary_failure_is_still_recovered(w, failing, cls):
    w.ran(failing=failing)
    plan = w.approved()
    assert plan["body"]["actions"][0]["failure_class"] == cls and w.engine().apply(plan["id"])["status"] == L.DONE
    assert w.look()[0].verification == COMPLETE
