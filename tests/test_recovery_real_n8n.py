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
from recovery_world import ERROR_401, ERROR_429, ERROR_503, NODES, T0, World, sqlite_only, stored

from dexraflow import cli as main_cli
from dexraflow.recovery import classify as c
from dexraflow.recovery import cli
from dexraflow.recovery import ledger as L
from dexraflow.recovery.engine import Refused
from dexraflow.recovery.model import COMPLETE, CONFLICTED, FAILED, INCOMPLETE, TASK, UNKNOWN, Execution, Step, StepError, digest
from dexraflow.recovery.n8n import normalize
from dexraflow.recovery.service import RecoveryService
from dexraflow.recovery.sources import EvidenceUnavailable
from dexraflow.testing.fake_http import FakeResponse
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


def test_after_a_fan_out_what_stood_next_in_line_was_wanted():
    e = recorded("fan_out_failed")
    assert e.step("Update qualification").state == FAILED and not e.due
    raw = json.loads((DATA / "fan_out_failed.json").read_text(encoding="utf-8"))
    for name in ("Assign owner", "Create follow-up task"):                      # n8n goes from top to bottom: had the failure come first
        del raw["data"]["resultData"]["runData"][name]
    assert normalize(raw, "n8n.example.com").due == {"Assign owner", "Create follow-up task"}


def test_a_retry_that_copied_the_steps_that_worked_knows_where_they_come_from():
    first, second = recorded("retry_first"), recorded("retry_second")
    assert second.retry_of == first.id and second.step("Create contact").started_at == first.step("Create contact").started_at
    assert second.reuses_old_steps
    second.earlier.append(first)
    assert not second.reuses_old_steps


def test_an_approval_that_was_never_given_is_not_jumped():
    e = recorded("approval_canceled")
    raw = json.loads((DATA / "approval_canceled.json").read_text(encoding="utf-8"))
    assert raw["data"]["resultData"]["runData"]["Approval"][0]["data"]["main"][0]                         # n8n shows an item there all the same
    assert not e.due and e.blocked == {"Update qualification": "Approval"}


def test_an_execution_that_was_stopped_on_purpose_wanted_nothing_more():
    raw = json.loads((DATA / "stopped_on_purpose.json").read_text(encoding="utf-8"))
    del raw["data"]["resultData"]["runData"]["Update qualification"]            # had the check been drawn above it, n8n would have stopped before it
    e = normalize(raw, "n8n.example.com")
    assert not e.due and not e.likely and e.blocked == {"Update qualification": "Stop: spam lead"} and e.ended_by == "Stop: spam lead"


@pytest.mark.parametrize("name", ["editor_partial", "editor_partial_retry"])
def test_a_run_of_a_part_of_the_workflow_is_no_evidence(name):
    e = recorded(name)                                                           # a retry of one keeps to the same part
    assert not e.readable and "only a part of the workflow" in e.why_unreadable


@pytest.mark.parametrize("version, output", [(3, 1), (2, 0), (None, 1)])
def test_a_loop_whose_work_does_not_lead_back_is_a_batch_too(version, output):
    raw = json.loads((DATA / "loop_first_round.json").read_text(encoding="utf-8"))
    flow = raw["workflowData"]
    links, loop = flow["connections"], next(n for n in flow["nodes"] if n["name"] == "Loop")
    to = lambda *names: [{"node": n, "type": "main", "index": 0} for n in names]     # noqa: E731
    del links["Assign owner"]                                                   # the work ends there, and a pause goes on with the loop
    links["Pause"], links["Loop"] = {"main": [to("Loop")]}, {"main": [[], []]}
    links["Loop"]["main"][output] = to("Create contact", "Pause")
    flow["nodes"].append({"name": "Pause", "type": "n8n-nodes-base.wait", "parameters": {}})
    loop["typeVersion"] = version
    assert {"Create contact", "Update qualification", "Assign owner"} <= normalize(raw, "n8n.example.com").several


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


@pytest.mark.parametrize("type_, parameters, wanted", [
    ("wait", {"resume": "webhook"}, False), ("wait", {"resume": "form"}, False), ("wait", {"resume": "specificTime"}, False),
    ("wait", {"amount": 30, "unit": "days"}, False), ("wait", {"amount": "={{ $json.x }}", "unit": "minutes"}, False), ("wait", {"amount": 5, "unit": "minutes"}, True),
    ("slack", {"operation": "sendAndWait"}, False), ("emailSend", {"operation": "sendAndWait"}, False), ("emailSend", {}, True)])
def test_a_gate_before_the_task_is_not_jumped(full, type_, parameters, wanted):
    gate = node(full.ran(nodes=[*NODES[:-1], "Gate", NODES[-1]]), "Gate")
    gate["type"], gate["parameters"] = f"n8n-nodes-base.{type_}", parameters
    task = full.look()[2]
    assert task.recoverable is wanted and (wanted or "'Gate' comes before it" in task.reason)


@pytest.mark.parametrize("status", ["error", "canceled", "crashed"])
@pytest.mark.parametrize("type_", ["n8n-nodes-base.if", "@n8n/n8n-nodes-langchain.textClassifier", "n8n-nodes-base.httpRequest"])
@pytest.mark.parametrize("taken", [0, 1])
def test_the_output_an_item_left_on_tells_what_was_wanted(full, status, type_, taken):
    """The other output leads nowhere, so the drawing of the workflow alone would not show it."""
    e = full.ran(nodes=[*NODES[:4], "Router", *NODES[4:]], failing=None, status=status)
    router = node(e, "Router")
    router.update(type=type_, onError="continueErrorOutput")
    e["data"]["resultData"]["runData"]["Router"] = [{"startTime": int((T0 + timedelta(seconds=9)).timestamp() * 1000), "executionTime": 1, "executionStatus": "success",
                                                    "source": [{"previousNode": "Create contact"}], "data": {"main": [[{"json": {"id": "555"}}] if i == taken else [] for i in (0, 1)]}}]
    update, owner, task = full.look()
    assert update.recoverable is owner.recoverable is (taken == 0)
    assert task.recoverable is (taken == 0 and status == "error")                  # a cut-off execution may have made it


@pytest.mark.parametrize("type_, blocks", [("n8n-nodes-base.stopAndError", True), ("n8n-nodes-base.code", True), ("n8n-nodes-base.aiTransform", True), ("n8n-nodes-base.executeWorkflow", True),
                                           ("n8n-nodes-community.checkLead", True), ("n8n-nodes-base.httpRequest", False)])
def test_a_deliberate_stop_on_one_branch_counts_for_the_others(full, type_, blocks):
    e = full.ran(nodes=[*NODES[:4], "Stop: spam lead", *NODES[4:]], failing=None, status="error")
    node(e, "Stop: spam lead")["type"] = type_
    e["workflowData"]["connections"]["Create contact"]["main"] = [[{"node": n, "type": "main", "index": 0} for n in ("Stop: spam lead", "Update qualification")]]
    e["workflowData"]["connections"].pop("Stop: spam lead")
    e["data"]["resultData"]["runData"]["Stop: spam lead"] = [{"startTime": int((T0 + timedelta(seconds=9)).timestamp() * 1000), "executionTime": 1, "executionStatus": "error",
                                                              "source": [{"previousNode": "Create contact"}], "error": {"message": "spam lead"}}]
    found = full.look()
    assert [f.recoverable for f in found] == [not blocks] * 3
    if blocks:
        assert "'Stop: spam lead' ended the execution, and may have been meant to" in found[0].reason


def test_a_deliberate_stop_counts_when_the_same_node_had_let_an_earlier_run_through(full):
    e = full.ran(nodes=[*NODES[:4], "Check", *NODES[4:]], failing=None, status="error")
    node(e, "Check")["type"] = "n8n-nodes-base.code"
    links, start = e["workflowData"]["connections"], int((T0 + timedelta(seconds=9)).timestamp() * 1000)
    links["Score lead"]["main"] = [[{"node": n, "type": "main", "index": 0} for n in ("Check", "Create contact")]]
    links["Create contact"]["main"] = [[{"node": n, "type": "main", "index": 0} for n in ("Check", "Update qualification")]]
    links.pop("Check")
    e["data"]["resultData"]["runData"]["Check"] = [
        {"startTime": start, "executionTime": 1, "executionStatus": "success", "source": [{"previousNode": "Score lead"}], "data": {"main": [[{"json": {}}]]}},
        {"startTime": start + 5, "executionTime": 1, "executionStatus": "error", "source": [{"previousNode": "Create contact"}], "error": {"message": "spam lead"}}]
    assert not any(f.recoverable for f in full.look())


def test_a_code_node_that_crashed_did_not_stop_it_on_purpose(full):
    """It leads to the update as well, but the contact step had handed the lead to the update itself."""
    e = full.ran(nodes=[*NODES[:4], "Notes", *NODES[4:]], failing=None, status="crashed")
    node(e, "Notes")["type"] = "n8n-nodes-base.code"
    e["workflowData"]["connections"]["Create contact"]["main"] = [[{"node": n, "type": "main", "index": 0} for n in ("Notes", "Update qualification")]]
    e["data"]["resultData"]["runData"]["Notes"] = [{"startTime": int((T0 + timedelta(seconds=9)).timestamp() * 1000), "executionTime": 1, "executionStatus": "crashed",
                                                    "source": [], "error": {"name": "NodeCrashedError", "message": "Node crashed, possible out-of-memory issue"}}]
    full.now += timedelta(hours=2)
    assert full.look()[0].recoverable, full.look()[0].reason


def test_a_fan_out_is_recovered_whole(full):
    e = full.ran()
    links = e["workflowData"]["connections"]
    links["Create contact"]["main"] = [[{"node": n, "type": "main", "index": 0} for n in NODES[4:]]]
    del links["Update qualification"], links["Assign owner"]
    assert all(f.recoverable for f in full.look())
    assert full.engine().apply(full.approved()["id"])["status"] == L.DONE and len(tasks(full)) == 1


def test_the_task_is_recovered_after_a_retry_that_failed_too(full):
    first = full.ran()
    second = full.ran("7002", started=T0 + 5 * MIN, retryOf="7001", mode="retry")
    rows, old = (x["data"]["resultData"]["runData"] for x in (second, first))
    for name in NODES[:4]:
        rows[name][0]["startTime"] = old[name][0]["startTime"]                     # as a real n8n does: retry_second.json
    assert all(f.recoverable for f in full.look("7002"))
    first["data"]["resultData"]["runData"]["Create follow-up task"] = [{"startTime": 1, "executionTime": 1, "executionStatus": "error", "error": {"code": "ECONNRESET"}}]
    assert not full.look("7002")[2].recoverable                                     # a doubt of the first one still counts


def test_a_retry_does_not_explain_steps_that_the_first_one_borrowed(full):
    """7000 lost the answer to its task. Someone ran the rest again from the editor (7001), then retried that (7002)."""
    first = full.ran("7000", started=T0 - 20 * MIN)
    lost = {"startTime": 1, "executionTime": 1, "executionStatus": "error", "error": {"code": "ECONNRESET"}}
    first["data"]["resultData"]["runData"]["Create follow-up task"] = [lost]
    again, retry = full.ran("7001"), full.ran("7002", started=T0 + 5 * MIN, retryOf="7001", mode="retry")
    for x in (again, retry):
        for name in NODES[:4]:
            x["data"]["resultData"]["runData"][name][0]["startTime"] = first["data"]["resultData"]["runData"][name][0]["startTime"]
    full.n8n.executions.pop("7000")                                              # n8n deletes old executions
    for eid in ("7001", "7002"):
        assert "may have created" in full.look(eid)[2].reason and not full.look(eid)[2].recoverable


def test_a_step_behind_a_finished_reducer_has_one_item(full):
    nodes = [*NODES[:4], "Notes", "Summarise", *NODES[4:]]
    e = full.ran(nodes=nodes, failing=None, status="canceled")
    rows = e["data"]["resultData"]["runData"]
    rows["Notes"] = [{**rows["Create contact"][0], "data": {"main": [[{"json": {"n": i}} for i in range(4)]]}, "source": [{"previousNode": "Create contact"}]}]
    rows["Summarise"] = [{**rows["Create contact"][0], "source": [{"previousNode": "Notes"}]}]
    assert full.look()[0].recoverable, full.look()[0].reason
    rows["Summarise"][0].update(executionStatus="error", data=None, error={"message": "x"})
    assert "handled several items" in full.look()[0].reason


def test_many_old_waiting_executions_do_not_get_in_the_way(w, monkeypatch):
    monkeypatch.setattr("dexraflow.recovery.engine.NEWER_LIMIT", 5)
    for i in range(8):
        w.ran(str(6000 + i), started=T0 - timedelta(days=3), status="waiting")
    w.ran()
    assert w.look()[0].recoverable


def test_a_lookup_that_never_ran_is_not_said_to_have_failed(full):
    node(full.ran(nodes=[*NODES[:5], "Fetch rep", *NODES[5:]]), "Fetch rep")["parameters"] = {}
    assert "'Fetch rep' comes before it and did not run" in full.look()[1].evidence[-1]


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
    for key, data in full.ledger._c.execute("select key, data from recovery_operations").fetchall():       # as 0.4 stored it
        full.ledger._c.execute("update recovery_operations set data=? where key=?", (json.dumps({k: v for k, v in json.loads(data).items() if k != "root_id"}), key))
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


def test_a_task_seen_at_the_start_is_not_made_when_a_later_read_misses_it(full):
    full.ran()
    plan, answer = full.approved(), full.hubspot.answer
    full.hubspot.add_task("555", "Follow up with the new lead")
    writes = []

    def lagging(method, path, kw):
        if method == "PATCH":
            writes.append(path)
        if len(writes) == 2 and "associations/tasks" in path:
            return type(answer("GET", "/account-info/v3/details", {}))(200, {"results": []})
        return answer(method, path, kw)
    full.hubspot.answer = lagging
    result = full.engine().apply(plan["id"])
    assert len(tasks(full)) == 1 and result["status"] == L.FAILED and "not listed now" in result["results"][2]["why"]


@pytest.mark.parametrize("look", ["dry run", "inspect", "plan"])
def test_a_task_seen_at_any_earlier_look_is_not_made(full, look):
    full.ran()
    plan = full.approved()
    full.hubspot.add_task("555", "Follow up with the new lead")
    {"dry run": lambda: full.engine().check_apply(plan["id"]), "inspect": full.look, "plan": lambda: full.engine().inspect(full.policy, "7001")}[look]()
    full.hubspot.tasks.clear()                                                   # deleted, or missing from a list that lags
    with pytest.raises(Refused, match="at an earlier look"):
        full.engine().apply(plan["id"])
    task = full.look()[2]
    assert not tasks(full) and task.verification == "UNKNOWN" and task.human_required
    full.now += timedelta(days=100)
    full.ledger.purge(30)
    assert not full.look()[2].recoverable                                        # nor does a purge make it forget


def test_two_tasks_that_were_there_and_are_gone_are_not_made_again(full):
    full.ran()
    plan = full.approved()
    for _ in range(2):
        full.hubspot.add_task("555", "Follow up with the new lead")
    assert full.look()[2].verification == CONFLICTED
    full.hubspot.tasks.clear()
    with pytest.raises(Refused, match="at an earlier look"):
        full.engine().apply(plan["id"])
    assert not tasks(full)


def test_a_task_that_only_the_last_look_before_the_write_saw_is_not_made_later(full):
    full.ran()
    plan, answer, writes = full.approved(), full.hubspot.answer, []

    def busy(method, path, kw):
        out = answer(method, path, kw)
        writes.extend([path] if method == "PATCH" else [])
        if method == "PATCH" and len(writes) == 2:
            full.hubspot.add_task("555", "Follow up with the new lead")          # a colleague was faster
        return out
    full.hubspot.answer = busy
    assert full.engine().apply(plan["id"])["results"][2]["outcome"] == "not_needed"
    full.hubspot.tasks.clear()
    assert not full.look()[2].recoverable


@sqlite_only
def test_a_ledger_of_an_older_version_remembers_a_task_too(full):
    full.ran()
    full.hubspot.add_task("555", "Follow up with the new lead")
    full.look()
    full.ledger._c.execute("delete from recovery_events where event='task_seen'")
    full.hubspot.tasks.clear()
    assert not full.look()[2].recoverable and not full.look()[2].recoverable      # the second look must not forget it


def test_another_task_is_not_blocked_by_the_one_that_was_seen(full):
    full.ran()
    full.hubspot.add_task("555", "Follow up with the new lead")
    full.look()
    full.hubspot.tasks.clear()
    full.edit("subject: Follow up with the new lead", "subject: Call the new lead")
    assert full.look()[2].recoverable


def test_a_task_that_went_missing_is_reported_as_open(full):
    full.ran()
    plan, answer, writes = full.approved(), full.hubspot.answer, []
    full.hubspot.add_task("555", "Follow up with the new lead")

    def gone(method, path, kw):
        writes.extend([path] if method == "PATCH" else [])
        if len(writes) == 2:
            full.hubspot.tasks.clear()
        return answer(method, path, kw)
    full.hubspot.answer = gone
    assert full.engine().apply(plan["id"])["status"] == L.FAILED
    assert next(o for o in full.ledger.operations() if o["kind"] == TASK)["verification"] == "UNKNOWN"


def test_an_edited_policy_does_not_hide_what_was_attempted(full):
    full.ran()
    full.engine().apply(full.approved()["id"])
    full.hubspot.tasks.clear()                                                   # a rep deleted it
    before = full.path.read_text(encoding="utf-8")
    full.edit("step: Create follow-up task", "step: Assign owner")
    full.edit("subject: Follow up with the new lead", "subject: Something else")
    full.look()                                                                 # the operation now describes another task
    full.path.write_text(before.replace("policy: recover_lead_handoff", "policy: another_name"), encoding="utf-8")
    assert not full.look()[2].recoverable
    full.now += timedelta(days=100)
    full.ledger.purge(30)
    assert not full.look()[2].recoverable                                        # nor does a purge


def test_a_task_in_another_account_does_not_count(full):
    full.ran()
    full.engine().apply(full.approved()["id"])
    mine = {"workflow_id": full.policy.workflow_id, "family": {"7001"}, "step": "Create follow-up task", "subject": "Follow up with the new lead"}
    assert full.ledger.task_attempts("4242", **mine) and not full.ledger.task_attempts("9999", **mine)


def test_the_words_of_a_failed_read_are_shown_and_not_stored(w):
    w.ran()
    w.hubspot.answer = lambda *_: FakeResponse(400, {"message": "Ada Example is not a valid id"})
    e = w.engine(writes=False)
    e._account_ok = True
    (f,) = e.inspect(w.policy, "7001").findings
    assert "Ada Example" in f.detail and "Ada Example" not in stored(w)


def test_the_words_of_a_failed_read_are_in_every_output(w):
    w.ran()
    plan, answer = w.approved(), w.hubspot.answer
    w.hubspot.answer = lambda method, path, kw: FakeResponse(400, {"message": "Property lead_score was archived"}) if "/contacts/" in path else answer(method, path, kw)
    e, out = w.engine(), []
    assert "lead_score was archived" in cli._as_json(e.inspect(w.policy, "7001"))["operations"][0]["detail"]
    with pytest.raises(Refused, match="lead_score was archived"):
        w.engine().apply(plan["id"])
    cli.cmd_apply(RecoveryService(lambda use: w.engine()), plan["id"], True, False, out.append)
    assert "lead_score was archived" in "\n".join(out)
    assert "was archived" not in stored(w)


def test_a_worker_that_was_replaced_does_not_use_up_the_approval(w):
    w.ran()
    plan, answer, asleep = w.approved(), w.hubspot.answer, []

    def sleepy(method, path, kw):
        if not asleep and "/contacts/" in path:                                 # suspended while it looked; another command took the claim, then stopped
            asleep.append(1)
            w.ledger._c.execute("update recovery_claims set token='another'")
        return answer(method, path, kw)
    w.hubspot.answer = sleepy
    with pytest.raises(Refused, match="taken over"):
        w.engine().apply(plan["id"])
    assert w.ledger.plan(plan["id"])["status"] == L.APPROVED and not w.hubspot.writes


@sqlite_only
def test_a_worker_that_was_replaced_changes_nothing_any_more(w):
    w.ran()
    plan, tried, other = w.approved(), [], []
    w.hubspot.faults.append(Fault("PATCH", "/contacts/555", 429))
    sleepy = w.engine()

    def asleep(_):
        if not tried:                                                           # the laptop sleeps for three hours; someone else goes on
            tried.append(1)
            w.now += timedelta(hours=3)
            assert w.engine().apply(plan["id"])["status"] == L.FAILED
            other.append(w.approved()["id"])
            assert w.engine().apply(other[0])["status"] == L.DONE
    sleepy.sleep = asleep
    with pytest.raises(Refused, match="taken over"):
        sleepy.apply(plan["id"])
    assert len(w.hubspot.writes) == 2 and [o["recovery"] for o in w.ledger.operations()] == ["RECOVERED"]


def test_an_outage_after_a_refused_write_keeps_the_approval_and_says_so_in_the_history(w):
    w.ran()
    plan, request = w.approved(), w.n8n.request
    w.hubspot.faults.append(Fault("PATCH", "/contacts/555", 429, headers={"Retry-After": "25"}))

    def down(method, url, **kw):
        if w.slept:
            raise requests.ConnectionError("down")
        return request(method, url, **kw)
    w.n8n.request = down
    with pytest.raises(Refused) as e:
        w.engine().apply(plan["id"])
    assert "still stands" in e.value.fix
    names = [x["event"] for x in w.ledger.events(plan["id"])]
    assert names.count("plan_approved") == 1 and next(x["why"] for x in w.ledger.events(plan["id"]) if x["event"] == "apply_stopped")
    w.n8n.request = request
    assert w.engine().apply(plan["id"])["status"] == L.DONE


def test_a_field_added_to_the_policy_later_gets_the_true_reason(w):
    text = w.path.read_text(encoding="utf-8")
    start = text.index("    qualification_status")
    w.path.write_text((text[:start] + text[text.index("\n", start) + 1:]).replace("[lead_score, qualification_status]", "[lead_score]"), encoding="utf-8")
    w.ran()
    w.engine().apply(w.approved()["id"])
    w.path.write_text(text, encoding="utf-8")
    (f,) = w.look()
    assert not f.recoverable and "before the policy asked for qualification_status" in f.reason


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
    kept = stored(w)                      # it can name a contact's values: shown, never stored
    assert "allowed options" not in kept and "HTTP 400" in kept


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such file modes")
@sqlite_only
def test_a_new_ledger_can_only_be_read_by_its_user(tmp_path):
    L.Ledger(tmp_path / "new.db").close()
    assert (tmp_path / "new.db").stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("failing, cls", [(ERROR_429, c.RATE_LIMIT), (ERROR_503, c.TRANSIENT), (ERROR_401, c.AUTHENTICATION)])
def test_an_ordinary_failure_is_still_recovered(w, failing, cls):
    w.ran(failing=failing)
    plan = w.approved()
    assert plan["body"]["actions"][0]["failure_class"] == cls and w.engine().apply(plan["id"])["status"] == L.DONE
    assert w.look()[0].verification == COMPLETE
