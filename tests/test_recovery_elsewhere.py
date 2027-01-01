"""Steps that the policy does not cover: what failed there is said, and nobody is told about a record that was never written."""
import json

import pytest
from batch_world import STEPS, BatchWorld, Flow
from n8n_flow import ON
from recovery_world import ERROR_429, NODES, T0, World
from test_recovery_batches import run

from dexraflow.recovery import classify
from dexraflow.recovery import policy as policies
from dexraflow.recovery.cli import EXIT_FOUND, EXIT_UNSURE
from dexraflow.recovery.n8n import _makes, normalize
from dexraflow.recovery.policy import PolicyError

HUBSPOT = {"authentication": "appToken"}
SHEET = "Log to sheet"
FULL = {"message": "The sheet has no more rows, says ada@example.com", "httpCode": "400"}


# ---------------------------------------------------------------- what n8n leaves out of a HubSpot node
@pytest.mark.parametrize("parameters, goes_on", [({}, True), ({"resource": "deal"}, True), ({"resource": "company"}, True), ({"resource": "contactList"}, True), ({"resource": "form"}, False),
                                                 ({"resource": "deal", "operation": "search"}, False), ({"resource": "form", "operation": "submit"}, False)])
def test_a_hubspot_operation_that_n8n_left_out_is_the_default_of_its_record(parameters, goes_on):
    f = Flow(("Webhook", "webhook"), ("Enrich", "httpRequest"), ("Save", "hubspot"), ("Tell", "slack"), Save={"typeVersion": 2.1, "parameters": {**HUBSPOT, **parameters}})
    f.link("Webhook", "Enrich", "Save", "Tell").ran("Webhook", [{"email": "ada@example.com"}]).fails("Enrich", "Webhook", 0)
    e = normalize(f.raw(), "n8n.example.com")
    assert ("Tell" in e.due, "Tell" in e.blocked) == (goes_on, not goes_on)


# ---------------------------------------------------------------- a step that no rule covers failed
def sheet(tmp_path, error=FULL, saved=True, status="error"):
    """The contact is right, or not, and the step that writes a row of a sheet failed."""
    w = World(tmp_path)
    e = w.ran(failing={"id": "555"} if saved else ERROR_429, nodes=[*NODES[:5], SHEET], status=status)
    runs = e["data"]["resultData"]["runData"]
    if saved:
        runs[SHEET] = [{**runs["Webhook"][0], "startTime": runs["Webhook"][0]["startTime"] + 6000, "executionStatus": "error", "error": error, "data": None}]
        for name, value in (("lead_score", "87"), ("qualification_status", "qualified")):
            w.hubspot.change("555", name, value, "INTEGRATION", T0)
    return w


def on(w, action, *more):
    return run(w, action, "--policy", w.path, *(() if action == "detect" else ("--execution-id", "7001")), *more)


@pytest.mark.parametrize("action", ["inspect", "detect", "plan"])
def test_a_failed_step_that_no_rule_covers_is_named_and_the_run_is_not_called_complete(tmp_path, action):
    w = sheet(tmp_path)
    code, said = on(w, action)
    assert code == EXIT_UNSURE and f"n8n step {SHEET}: failed, and the policy does not cover it. n8n says: The sheet has no more rows, says" in said, said
    assert "(HTTP 400)." in said and "ada@example.com" not in said and "Nothing to recover" not in said and "0 not confirmed complete" not in said
    code, said = on(w, action, "--json")
    body = json.loads(said)
    assert code == EXIT_UNSURE and (body["executions"][0] if action == "detect" else body)["failed_elsewhere"][0]["step"] == SHEET


def test_it_is_left_out_when_the_policy_accepts_it(tmp_path):
    w = sheet(tmp_path)
    w.edit("  connector: n8n\n", f"  connector: n8n\n  accept_failures_of: [{SHEET}]\n")
    for action in ("inspect", "detect", "plan"):
        code, said = on(w, action)
        assert code == 0 and "does not cover it. n8n says" not in said, said


def test_a_plan_for_the_contact_names_it_too_and_that_is_approved(tmp_path):
    w = World(tmp_path)
    w.ran()
    before = w.planned()
    assert "failed_elsewhere" not in before["body"] and "Create follow-up task" in before["body"]["not_covered"]
    w.n8n.executions["7001"]["data"]["resultData"]["runData"]["Enrich"][0]["data"]["main"][0][0]["json"]["error"] = {"message": "No such company", "httpCode": "404"}
    w.n8n.executions["7001"]["workflowData"]["nodes"][1]["onError"] = ON
    after = w.planned()
    assert after["body"]["failed_elsewhere"] == [{"step": "Enrich", "error": "No such company (HTTP 404)"}] and after["digest"] != before["digest"]
    said = run(w, "show", f"RP-{after['id']}")[1]
    assert "n8n step Enrich: failed, and the policy does not cover it. n8n says: No such company (HTTP 404)." in said
    assert "n8n step Create follow-up task: did not run, or not to its end, and the policy does not cover it." in said


def test_a_branch_that_was_not_taken_did_not_fail(tmp_path):
    w = sheet(tmp_path, status="success")
    e = w.n8n.executions["7001"]
    del e["data"]["resultData"]["runData"][SHEET]
    code, said = on(w, "detect", "--include-success")
    assert code == 0 and "1 execution looked at" in said and "0 not confirmed complete" in said
    assert "failed" not in on(w, "inspect")[1]


@pytest.mark.parametrize("kind, more, failed", [("set", {}, False), ("set", {"onError": ON}, True), ("code", {}, False), ("httpRequest", {}, True), ("webhook", {}, False), ("formTrigger", {}, False), ("n8n-nodes-x.y", {}, True)])
def test_an_error_in_the_data_is_not_a_failure_of_a_step_that_hands_it_on(kind, more, failed):
    """A field `error` of the lead, or one that an earlier step left in the item."""
    f = Flow(("Start", "webhook"), ("Step", kind), Step=more).link("Start", "Step").ran("Start", [{"a": 1}]).ran("Step", [{"error": "no phone"}], "Start")
    assert normalize(f.raw(status="success"), "n8n.example.com").step("Step").handed is not failed


@pytest.mark.parametrize("kind, handed", [("set", True), ("merge", True), ("httpRequest", False), ("hubspot", False), ("executeWorkflow", False)])
def test_the_same_error_in_the_next_step_is_its_own_only_where_it_can_fail_by_itself(kind, handed):
    f = Flow(("Start", "webhook"), ("Save", "httpRequest"), ("Next", kind), Save={"onError": ON}, Next={"onError": ON}).link("Start", "Save", "Next")
    f.ran("Start", [{"a": 1}]).ran("Save", [{"error": "Too many requests"}], "Start").ran("Next", [{"error": "Too many requests"}], "Save")
    e = normalize(f.raw(status="success"), "n8n.example.com")
    assert not e.step("Save").handed and e.step("Next").handed is handed


def with_sheet(w, **run_of_it):
    """The batch of `w`, with one more step behind the last one."""
    e = w.n8n.executions["7001"]
    e["workflowData"]["nodes"].append({"name": SHEET, "type": "n8n-nodes-base.httpRequest", "typeVersion": 4, "onError": run_of_it.pop("on_error", None), "parameters": {"method": "POST"}})
    e["workflowData"]["connections"][STEPS[-1]] = {"main": [[{"node": SHEET, "type": "main", "index": 0}]]}
    runs = e["data"]["resultData"]["runData"]
    runs[SHEET] = [{**runs[STEPS[-1]][0], "startTime": runs[STEPS[-1]][0]["startTime"] + 1000, "source": [{"previousNode": STEPS[-1]}], **run_of_it}]
    return e


def test_a_batch_names_it_once_with_its_leads_and_calls_none_of_them_complete(tmp_path):
    w = BatchWorld(tmp_path)
    w.batch(3, fails=(), goes_on=True)
    assert on(w, "inspect")[0] == 0
    with_sheet(w, executionStatus="error", error={**FULL, "context": {"itemIndex": 1}}, data=None).update(status="error", finished=False)
    for action in ("inspect", "plan"):
        code, said = on(w, action)
        assert code == EXIT_UNSURE and "3 not known" in said and "Lead 1" not in said and "Nothing to recover" not in said, said
        assert f"n8n step {SHEET}: failed, and the policy does not cover it (lead 2). n8n says:" in said and "(leads 1, 3)" in said and "n8n does not say for which leads" in said


def test_a_lead_without_a_plan_says_which_step_failed(tmp_path):
    w = BatchWorld(tmp_path)
    w.batch(3, fails=(2,), goes_on=True)
    with_sheet(w, on_error=ON, data={"main": [[{"json": {"error": "No more rows"} if i == 0 else {"row": i}, "pairedItem": {"item": i}} for i in range(3)]]})
    b = w.proposed()
    assert [(x["lead"], x["state"], x["why"]) for x in b["others"]] == [(1, "unknown", f"the step '{SHEET}', which the policy does not cover, failed: No more rows")]
    assert [x["lead"] for x in b["complete"]] == [3] and len(b["plans"]) == 1
    assert f"{SHEET}: failed" not in run(w, "show", "RB-1")[1].split("Not recovered, and why")[0]


def test_a_run_that_n8ns_own_retry_finished_is_not_asked_about(tmp_path):
    w = sheet(tmp_path)
    w.n8n.executions["7001"]["retrySuccessId"] = "7002"
    good = json.loads(json.dumps(w.n8n.executions["7001"]))
    good.update(id="7002", status="success", finished=True, retryOf="7001", retrySuccessId=None)
    good["data"]["resultData"]["runData"][SHEET] = [{**good["data"]["resultData"]["runData"]["Create contact"][0]}]
    w.n8n.executions["7002"] = good
    assert not any(r.failed_elsewhere for r in w.engine(writes=False).survey(w.policy, "7001"))


# ---------------------------------------------------------------- the policy
def test_a_policy_without_the_new_word_has_the_digest_it_had(tmp_path):
    """Written down with the code of 4fc1654, and the same for a plan, with the path of its policy left out."""
    from dexraflow.recovery.model import digest
    for example, step, policy, plan in (("qualification.yaml", None, "b30ab8a861ca778b", "be644c30ecbe2e15"), ("slack-message.yaml", "Tell the sales channel", "5672ed9be8f30e09", "fd8c05b2182e8198")):
        (tmp_path / policy).mkdir()
        w = World(tmp_path / policy, example)
        w.ran(nodes=[*NODES[:5], step] if step else None)
        body = w.planned()["body"]
        assert (w.policy.digest[:16], digest({**body, "policy": {**body["policy"], "path": ""}})[:16]) == (policy, plan)


@pytest.mark.parametrize("value, words", [("Log to sheet", "must be a list of names"), ("[Log to sheet, Log to sheet]", "twice"), ("[1]", "must be a list of names"), ("[Update qualification]", "is a step that `outcome` describes")])
def test_what_may_fail_is_a_list_of_steps_that_the_policy_does_not_cover(tmp_path, value, words):
    w = World(tmp_path)
    w.edit("  connector: n8n\n", f"  connector: n8n\n  accept_failures_of: {value}\n")
    with pytest.raises(PolicyError) as e:
        policies.load(w.path)
    assert words in str(e.value)


def test_a_missing_field_still_decides_the_exit_code(tmp_path):
    w = sheet(tmp_path, saved=False)
    assert on(w, "detect")[0] == EXIT_FOUND


# ---------------------------------------------------------------- sentences that were wrong
def test_hubspots_rate_limit_is_understood_without_its_number():
    from dexraflow.recovery.model import FAILED, TASK, Step, StepError
    step = Step("Create contact", FAILED, error=StepError("The service is receiving too many requests from you"))
    assert classify.classify_step(step) == (classify.RATE_LIMIT, False) == classify.classify_step(step, TASK)
    step.retried = True                                                          # an earlier try may have worked
    assert classify.classify_step(step, TASK) == (classify.RATE_LIMIT, True)


def test_what_cannot_be_put_right_is_not_called_none(tmp_path):
    w = World(tmp_path)
    w.ran(failing={"!error": {"message": "Bad request - please check your parameters", "httpCode": "400"}})
    said = on(w, "inspect")[1]
    assert "Invalid or missing input: Dexraflow does not guess a value" in said and "None" not in said, said


@pytest.mark.parametrize("kind, there", [("@n8n/n8n-nodes-langchain.lmChatOpenAi", False), ("@n8n/n8n-nodes-langchain.outputParserStructured", False), ("@n8n/n8n-nodes-langchain.memoryBufferWindow", False),
                                         ("@n8n/n8n-nodes-langchain.agent", True), ("@n8n/n8n-nodes-langchain.toolHttpRequest", True), ("n8n-nodes-langchain-lm.lmAnything", True)])
def test_the_model_and_the_parser_of_an_agent_make_nothing(kind, there):
    assert bool(_makes({"type": kind, "parameters": {}})) == there


def test_two_policies_in_one_command_are_refused(tmp_path, capsys):
    w = World(tmp_path)
    with pytest.raises(SystemExit):
        on(w, "inspect", "--policy", w.path)
    assert "--policy can be given once" in capsys.readouterr().err
