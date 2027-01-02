"""Steps that the policy does not cover: what failed there is said, and nobody is told about a record that was never written."""
import json
from datetime import timedelta

import pytest
from batch_world import STEPS, BatchWorld, Flow
from n8n_flow import ON
from recovery_world import ERROR_429, NODES, T0, World
from test_recovery_batches import run
from test_recovery_service import service

from dexraflow.recovery import classify, reconcile
from dexraflow.recovery import ledger as L
from dexraflow.recovery import policy as policies
from dexraflow.recovery.cli import EXIT_FOUND, EXIT_UNSURE
from dexraflow.recovery.engine import Refused
from dexraflow.recovery.model import COMPLETE, ENROLL, INCOMPLETE, MESSAGE, UNCOVERED, UNKNOWN, UPDATE
from dexraflow.recovery.n8n import _makes, _saves_contact, normalize
from dexraflow.recovery.policy import PolicyError

HUBSPOT = {"authentication": "appToken"}
SHEET, MINUTE = "Log to sheet", timedelta(minutes=1)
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


# ---------------------------------------------------------------- nobody is told about a record that was not written
CHANNEL = "C0123456789"
SAVE, DEAL, TELL = "Save the contact", "Create a deal", "Announce the deal"
LIMIT = {"message": "The service is receiving too many requests from you", "httpCode": "429"}
NOT_IN = {"message": 'Slack error response: "not_in_channel"'}


def rules(w, about="lead.deal", more=""):
    """The policy covers the contact and the message, and says nothing of the deal."""
    w.path.write_text(f"""policy: new_deal
version: 1
mode: approval_required
workflow: {{connector: n8n, id: lead_qualification{more}}}
sources: {{lead: Prepare}}
subject: {{key: email, from: lead.email, correlation: lead.email}}
outcome:
  destination: hubspot
  object: contact
  step: {SAVE}
  required_fields:
    qualification_status: {{expected_from: lead.status}}
  message: {{destination: slack, step: {TELL}, channel: {CHANNEL}, text: New deal, about: {about}}}
recovery: {{allowed_actions: [update_contact_properties, send_channel_message], allowed_fields: [qualification_status], max_attempts: 2, max_batch_size: 1,
  approval_expiry_minutes: 60, settle_minutes: 5, on_conflict: escalate, on_unknown: abstain, verification_required: true}}
""")
    return w


def inquiry(tmp_path, ran, direct=False, other_way=False, known=True, company="Acme", email="ada@example.com", eid="7001", w=None, deal=None, **settings):
    """An inquiry becomes a contact, a deal and a message. `ran`: the steps after the first two, each with its error or None. `direct`: nothing looks for an older deal."""
    first = w is None
    w = w or rules(World(tmp_path))
    find, ask = ("Find the deal", "hubspot"), ("No deal yet?", "if")
    f = Flow(("Webhook", "webhook"), ("Prepare", "code"), (SAVE, "hubspot"), *(() if direct else (find, ask)), (DEAL, (deal or {}).pop("kind", "hubspot")), (TELL, "slack"),
             Save_the_contact={"typeVersion": 2.1, "parameters": HUBSPOT}, Find_the_deal={"parameters": {**HUBSPOT, "resource": "deal", "operation": "search"}},
             Create_a_deal={"typeVersion": 2.1, "parameters": {**HUBSPOT, "resource": "deal"}, **(deal or {})}, **settings)
    f.link("Webhook", "Prepare", SAVE, *(() if direct else (find[0], ask[0])), DEAL, TELL)
    if other_way:
        f.link(ask[0], TELL, output=1)
    lead = {"email": email, "status": "qualified", "deal": f"{company} - inquiry"}
    f.ran("Webhook", [lead]).ran("Prepare", [lead], "Webhook")
    before = "Prepare"
    for name, error in ran:
        if error:
            f.fails(name, before, 0, error=error, output=int(other_way and name == TELL))
        else:
            f.ran(name, [{"vid": 555, "dealId": 5001}], before, on=int(other_way and name == ask[0]))
        before = name
    if first:
        del w.hubspot.contacts["555"]
    if known:
        w.hubspot.add_contact("555" if first else eid, T0 - MINUTE, email=email, **({"qualification_status": "qualified"} if (SAVE, None) in ran else {}))
    w.n8n.executions[eid] = f.raw(eid)
    return w


def repaired(w, eid="7001"):
    """Everything that is proposed is approved and done. What was written to HubSpot and to Slack."""
    plan, result, _ = w.engine(writes=False).plan(w.policy, eid)
    if plan:
        w.engine(writes=False).approve(plan["id"], "Sam Sample", plan["digest"][:12])
        w.engine().apply(plan["id"])
    return result.findings[-1], len(w.hubspot.writes), len(w.slack.writes)


FOUND = [(SAVE, None), ("Find the deal", None), ("No deal yet?", None)]


def test_a_refused_deal_is_not_announced(tmp_path):
    w = inquiry(tmp_path, [*FOUND, (DEAL, FULL)])
    f, crm, slack = repaired(w)
    assert (f.kind, f.verification, f.held, f.human_required, crm, slack) == (MESSAGE, UNKNOWN, True, True, 0, 0)
    assert f.reason.startswith(f"nobody is told yet, because the step '{DEAL}' before it failed, and the policy does not cover it.") and "workflow.accept_failures_of" in f.reason
    code, said = on(w, "plan")
    assert code == EXIT_UNSURE and f"n8n step {DEAL}: failed" in said and "nobody is told yet" in said, said


def test_a_deal_that_never_ran_because_the_contact_was_refused_is_not_announced(tmp_path):
    w = inquiry(tmp_path, [(SAVE, LIMIT)], direct=True)
    f, crm, slack = repaired(w)
    assert (f.held, slack) == (True, 0) and f"the step '{DEAL}' before it never ran" in f.reason
    assert crm == 1 and w.hubspot.value("555", "qualification_status") == "qualified"              # the contact is put right all the same


def test_a_deal_that_the_workflow_did_not_want_holds_nothing_back(tmp_path):
    w = inquiry(tmp_path, [*FOUND, (TELL, NOT_IN)], other_way=True)
    f, crm, slack = repaired(w)
    assert (f.verification, crm, slack) == (INCOMPLETE, 0, 1)


def test_a_deal_that_was_made_is_announced(tmp_path):
    f, crm, slack = repaired(inquiry(tmp_path, [*FOUND, (DEAL, None), (TELL, NOT_IN)]))
    assert (f.verification, crm, slack) == (INCOMPLETE, 0, 1)


def test_a_team_that_does_not_care_about_the_deal_says_so(tmp_path):
    w = rules(inquiry(tmp_path, [*FOUND, (DEAL, FULL)]), more=f", accept_failures_of: [{DEAL}]")
    assert repaired(w)[2] == 1


def test_a_plan_approved_before_waits_as_a_whole(tmp_path, monkeypatch):
    w = inquiry(tmp_path, [(SAVE, LIMIT)], direct=True)
    with monkeypatch.context() as m:
        m.setattr(reconcile, "_not_done", lambda *a: False)                       # as the version before read it
        plan = w.approved()
    assert [a["kind"] for a in plan["body"]["actions"]] == [UPDATE, MESSAGE]
    with pytest.raises(Refused, match="nobody is told yet"):
        w.engine().apply(plan["id"])
    assert (w.ledger.plan(plan["id"])["status"], w.hubspot.writes, w.slack.writes) == (L.APPROVED, [], [])


REQUEST = {"kind": "httpRequest"}


@pytest.mark.parametrize("deal, held", [
    ({**REQUEST, "parameters": {"method": "POST", "url": "https://api.hubapi.com/crm/v3/objects/deals"}}, True),
    ({**REQUEST, "parameters": {"method": "POST", "url": "https://example-company.pipedrive.com/api/v2/deals"}}, True),
    ({"kind": "pipedrive", "parameters": {"resource": "deal", "operation": "create"}}, True), ({"kind": "salesforce", "parameters": {}}, True),
    ({**REQUEST, "parameters": {"method": "POST", "url": "https://api.hubapi.com/crm/v3/objects/deals/search"}}, False),
    ({**REQUEST, "parameters": {"method": "POST", "url": "https://api.hubapi.com/crm/v3/objects/deals/batch/read"}}, False),
    ({**REQUEST, "parameters": {"method": "GET", "url": "https://api.hubapi.com/crm/v3/objects/deals"}}, False),
    ({"kind": "pipedrive", "parameters": {"resource": "deal", "operation": "getAll"}}, False)])
def test_what_counts_as_a_write_to_a_crm(tmp_path, deal, held):
    f, _, slack = repaired(inquiry(tmp_path, [(SAVE, None), (DEAL, FULL)], direct=True, deal=dict(deal)))
    assert f.held == held and not (held and slack) and not any("comes before it and failed" in x for x in f.evidence), f.reason


@pytest.mark.parametrize("deal", [{"kind": "googleSheets", "parameters": {"operation": "append"}}, {"kind": "gmail", "parameters": {"operation": "send"}},
                                  {**REQUEST, "parameters": {"method": "POST", "url": "https://crm.example.com/deals"}}, {**REQUEST, "parameters": {"method": "POST", "url": "={{ $json.url }}"}}])
def test_another_write_is_named_and_holds_nothing_back(tmp_path, deal):
    w = inquiry(tmp_path, [(SAVE, None), (DEAL, FULL)], direct=True, deal=dict(deal))
    plan = w.planned()
    assert any(x.startswith(f"please check: '{DEAL}' comes before it and failed") for x in plan["body"]["actions"][0]["evidence"])
    assert repaired(w)[2] == 1


def as_written_before(w, monkeypatch, make=lambda w: w.planned()):
    """A plan of the version before, which said nothing of a failed step that the policy does not cover."""
    real = type(w.ledger).add_plan

    def add(self, body, **kw):
        actions = [{**a, "evidence": [x for x in a["evidence"] if not x.endswith(UNCOVERED)]} for a in body["actions"]]
        return real(self, {**{k: v for k, v in body.items() if k != "failed_elsewhere"}, "actions": actions}, **kw)
    with monkeypatch.context() as m:
        m.setattr(type(w.ledger), "add_plan", add)
        return make(w)


MAIL = {"kind": "gmail", "parameters": {"operation": "send"}}
CHECK = f"please check: '{DEAL}' comes before it and failed, did not run, or is not known to have worked"


@pytest.mark.parametrize("ran", [[(SAVE, None), (DEAL, FULL)], [(SAVE, LIMIT)]], ids=["failed", "skipped"])
def test_an_approval_that_did_not_name_the_step_before_its_message_is_asked_for_again(tmp_path, monkeypatch, ran):
    w = inquiry(tmp_path, ran, direct=True, deal=dict(MAIL))
    old = as_written_before(w, monkeypatch, lambda w: w.approved())
    assert CHECK not in run(w, "show", f"RP-{old['id']}")[1]
    code, said = on(w, "plan")
    new = w.ledger.plans()[0]
    assert code == 0 and CHECK in said and (w.ledger.plan(old["id"])["status"], new["status"]) == (L.INVALIDATED, L.WAITING)
    assert CHECK in run(w, "show", f"RP-{new['id']}")[1]
    w.engine(writes=False).approve(new["id"], "Sam Sample", new["digest"][:12])
    assert w.planned()["id"] == new["id"] and w.engine().apply(new["id"])["status"] == L.DONE and len(w.slack.writes) == 1


@pytest.mark.parametrize("ran", [[(SAVE, None), (DEAL, FULL)], [(SAVE, LIMIT)]], ids=["failed", "skipped"])
def test_apply_does_not_send_a_message_whose_approval_did_not_name_the_step(tmp_path, monkeypatch, ran):
    w = inquiry(tmp_path, ran, direct=True, deal=dict(MAIL))
    old = as_written_before(w, monkeypatch, lambda w: w.approved())
    assert f"the plan does not say that '{DEAL}' comes before it and failed" in run(w, "apply", f"RP-{old['id']}", "--dry-run")[1]
    with pytest.raises(Refused, match=f"no longer fits: the plan does not say that '{DEAL}' comes before it"):
        w.engine().apply(old["id"])
    assert (w.ledger.plan(old["id"])["status"], w.hubspot.writes, w.slack.writes) == (L.INVALIDATED, [], [])


def test_values_that_were_approved_are_written_and_a_new_plan_names_what_failed_beside_them(tmp_path, monkeypatch):
    """The plan of the version before had the step as one that did not run to its end, so what was approved is still what is done."""
    w = World(tmp_path)
    e = w.ran()
    e["data"]["resultData"]["runData"]["Enrich"] = [{"startTime": 1, "executionTime": 1, "executionStatus": "error", "error": {"message": "No such company", "httpCode": "404"}}]
    e["workflowData"]["nodes"][1]["onError"] = ON
    old = as_written_before(w, monkeypatch, lambda w: w.approved())
    assert "n8n step Enrich: did not run, or not to its end, and the policy does not cover it" in run(w, "show", f"RP-{old['id']}")[1]
    assert "would not be written" not in run(w, "apply", f"RP-{old['id']}", "--dry-run")[1]
    plan = w.planned()
    assert (plan["id"], plan["status"], w.ledger.plan(old["id"])["status"]) == (old["id"] + 1, L.WAITING, L.INVALIDATED)
    assert "n8n step Enrich: failed, and the policy does not cover it. n8n says: No such company (HTTP 404)." in run(w, "show", f"RP-{plan['id']}")[1]


def test_an_approved_batch_is_asked_for_again_with_the_step_in_it(tmp_path, monkeypatch):
    w = BatchWorld(tmp_path)
    w.batch(2, fails=(1, 2), goes_on=True)
    with_sheet(w, executionStatus="error", error={**FULL, "context": {"itemIndex": 0}}, data=None).update(status="error", finished=False)
    old = as_written_before(w, monkeypatch, lambda w: w.approved_batch())
    code, said = on(w, "plan")
    new = w.ledger.batches()[0]
    named = f"n8n step {SHEET}: failed, and the policy does not cover it"
    assert code == 0 and new["id"] != old["id"] and named in said and named in run(w, "show", f"RB-{new['id']}")[1]
    assert {w.ledger.plan(n)["status"] for n in new["plans"]} == {L.WAITING} and {w.ledger.plan(n)["status"] for n in old["plans"]} == {L.INVALIDATED}


def test_the_daily_look_replaces_a_waiting_plan_that_does_not_name_the_step_once(tmp_path, monkeypatch):
    w = inquiry(tmp_path, [(SAVE, None), (DEAL, FULL)], direct=True, deal=dict(MAIL))
    s = service(w)

    def look():
        w.now += MINUTE
        return [(p.id, p.new) for p in s.propose_found(w.policy, s.detect(w.policy), "watcher")]
    old = as_written_before(w, monkeypatch)["id"]
    assert [look(), look()] == [[(f"RP-{old + 1}", True)], [(f"RP-{old + 1}", False)]] and w.ledger.plan(old)["status"] == L.INVALIDATED


def test_an_approval_stays_when_there_is_nothing_new_to_say(tmp_path, monkeypatch):
    w = inquiry(tmp_path, [*FOUND, (DEAL, None), (TELL, NOT_IN)])
    old = as_written_before(w, monkeypatch, lambda w: w.approved())
    plan, _, new = w.engine(writes=False).plan(w.policy, "7001")
    assert (plan["id"], plan["status"], new) == (old["id"], L.APPROVED, False)


def test_what_a_step_leads_to_only_after_its_error_does_not_wait_for_it(tmp_path):
    f = Flow(("Webhook", "webhook"), (DEAL, "hubspot"), (TELL, "slack"), ("Warn", "slack"), Create_a_deal={"parameters": {"resource": "deal"}, "onError": "continueErrorOutput"})
    f.link("Webhook", DEAL, TELL).link(DEAL, "Warn", output=1).ran("Webhook", [{}])
    e = normalize(f.raw(), "n8n.example.com")
    assert e.before == {TELL: {DEAL: True}}


@pytest.mark.parametrize("version, rounds", [(3, 1), (2, 0)])
def test_in_a_loop_only_the_rest_of_the_round_waits(version, rounds):
    """The deal of this round stands before what comes after it and after the loop, not before the message at the start of the next round."""
    f = Flow(("Webhook", "webhook"), ("Loop", "splitInBatches"), ("Early", "slack"), (DEAL, "hubspot"), (TELL, "slack"), ("At the end", "slack"), Loop={"typeVersion": version}, Create_a_deal={"parameters": {"resource": "deal"}})
    f.link("Webhook", "Loop").link("Loop", "Early", output=rounds).link("Early", DEAL, TELL, "Loop").link("Loop", "At the end", output=1 - rounds).ran("Webhook", [{}])
    before = normalize(f.raw(), "n8n.example.com").before
    assert all(DEAL in before[x] for x in (TELL, "At the end")) and DEAL not in before.get("Early", {})


def test_a_lead_is_not_added_to_a_campaign_when_its_deal_failed(tmp_path):
    w = World(tmp_path, "lemlist-enrollment.yaml")
    add = "Add to campaign"
    e = w.ran(nodes=[*NODES[:5], DEAL, add])                                     # the update was refused, so neither of the two behind it ran
    assert [a["kind"] for a in w.planned()["body"]["actions"]] == [UPDATE, ENROLL]
    next(n for n in e["workflowData"]["nodes"] if n["name"] == DEAL).update(type="n8n-nodes-base.hubspot", parameters={"resource": "deal"})
    f = w.look()[-1]
    assert (f.kind, f.held, f.recoverable) == (ENROLL, True, False) and f"the lead is not added yet, because the step '{DEAL}' before it never ran" in f.reason


def test_in_a_batch_only_the_lead_whose_deal_failed_waits(tmp_path):
    w = rules(World(tmp_path))
    w.edit("max_batch_size: 1", "max_batch_size: 10")
    leads = [{"email": f"lead{i}@example.com", "status": "qualified", "deal": f"lead{i}@example.com"} for i in (1, 2, 3)]
    f = Flow(("Webhook", "webhook"), ("Prepare", "splitOut"), (SAVE, "hubspot"), (DEAL, "hubspot"), (TELL, "slack"), Save_the_contact={"parameters": HUBSPOT},
             Create_a_deal={"parameters": {**HUBSPOT, "resource": "deal"}, "onError": ON}, Announce_the_deal={"onError": ON})
    f.link("Webhook", "Prepare", SAVE, DEAL, TELL).ran("Webhook", [{"leads": leads}]).ran("Prepare", leads, "Webhook", pairs=[{"item": 0}] * 3).ran(SAVE, [{"vid": 1000 + i} for i in (1, 2, 3)], "Prepare")
    f.ran(DEAL, [{"dealId": 1}, {"error": FULL}, {"dealId": 3}], SAVE).ran(TELL, [{"error": NOT_IN}] * 3, DEAL).into(w, 3)
    for i in (1, 2, 3):
        w.hubspot.change(str(1000 + i), "qualification_status", "qualified", "INTEGRATION", T0 + MINUTE)
    found = w.engine(writes=False).survey(w.policy, "7001")
    assert [(r.findings[-1].held, r.findings[-1].recoverable) for r in found] == [(False, True), (True, False), (False, True)], [r.findings[-1].reason for r in found]


# ---------------------------------------------------------------- a contact that was never saved
def missing(w, eid="7001"):
    return w.look(eid)[0].reason


def test_a_contact_that_was_never_saved_is_not_said_to_be_deleted(tmp_path):
    w = inquiry(tmp_path, [(SAVE, LIMIT)], known=False)
    said = missing(w)
    assert f"This execution did not save it: the step '{SAVE}' failed. n8n says: The service is receiving too many requests" in said and "deleted" not in said
    assert "You can retry this execution in n8n (https://docs.n8n.io/workflows/executions/all-executions/), because " in said
    assert repaired(w)[1:] == (0, 0)


def test_the_reason_for_a_contact_that_is_not_there_is_said_once_with_its_cause(tmp_path):
    w = inquiry(tmp_path, [(SAVE, LIMIT)], known=False)
    for action in ("inspect", "detect", "plan"):
        code, said = on(w, action)
        assert code == EXIT_UNSURE and said.count("This execution did not save it") == 1 and "cause: rate limiting. A person has to look at this" in said, said
        assert "/." not in said and "Update contact properties" not in said
    for f in w.look():
        assert (f.verification, f.failure_class, f.recoverable, f.human_required) == (UNKNOWN, classify.RATE_LIMIT, False, True)
    w.hubspot.add_contact("555", T0 - MINUTE, email="ada@example.com")
    assert "Update contact properties: " in on(w, "inspect")[1]


def test_the_retry_in_n8n_is_named_only_when_nothing_was_written_before(tmp_path):
    f = Flow(("Webhook", "webhook"), ("Prepare", "code"), ("Log", "googleSheets"), (SAVE, "hubspot"), (TELL, "slack"), Log={"parameters": {"operation": "append"}}, Save_the_contact={"parameters": HUBSPOT})
    lead = {"email": "ada@example.com", "status": "qualified", "deal": "Acme"}
    f.link("Webhook", "Prepare", "Log", SAVE, TELL).ran("Webhook", [lead]).ran("Prepare", [lead], "Webhook").ran("Log", [{}], "Prepare").fails(SAVE, "Log", 0, error=LIMIT)
    w = rules(World(tmp_path))
    del w.hubspot.contacts["555"]
    w.n8n.executions["7001"] = f.raw()
    assert "did not save it" in missing(w) and "retry" not in missing(w)


def test_a_contact_that_the_execution_saved_may_have_been_deleted(tmp_path):
    assert "HubSpot has no such contact. It was never saved, or it was deleted or merged" == missing(inquiry(tmp_path, [*FOUND, (DEAL, FULL)], known=False))


@pytest.mark.parametrize("method, path, way", [("POST", "/crm/v3/objects/contacts", "create"), ("POST", "/crm/v3/objects/contacts/batch/upsert", "upsert"), ("POST", "/contacts/v1/contact/createOrUpdate/email/{{ $json.email }}/", "upsert"),
                                               ("PATCH", "/crm/v3/objects/contacts/{{ $json.id }}", ""), ("POST", "/crm/v3/objects/contacts/search", ""), ("POST", "/crm/v3/objects/contacts/batch/update", ""), ("GET", "/crm/v3/objects/contacts", "")])
def test_which_requests_can_make_a_contact(method, path, way):
    """An update of a contact that is gone fails too, and does not mean that it was never saved."""
    assert _saves_contact({"type": "n8n-nodes-base.httpRequest", "parameters": {"method": method, "url": f"=https://api.hubapi.com{path}"}}) == way


# ---------------------------------------------------------------- whose message is it
def told(w, text, minutes=1):
    w.slack.add(CHANNEL, text, T0 + minutes * MINUTE)


def test_the_message_about_another_lead_of_the_company_is_no_proof_for_this_one(tmp_path):
    w = inquiry(tmp_path, [*FOUND, (DEAL, None), (TELL, NOT_IN)])
    inquiry(tmp_path, [*FOUND, (DEAL, None), (TELL, NOT_IN)], w=w, eid="7002", email="grace@example.com")
    told(w, "New deal: Acme - inquiry")                                          # n8n sent it for one of the two
    for eid in ("7001", "7002"):
        f = w.look(eid)[-1]
        assert (f.verification, f.recoverable, f.human_required) == (UNKNOWN, False, True) and "can be about another lead" in f.reason
    rules(w, about="lead.email")
    told(w, "New deal: grace@example.com", 2)
    assert [w.look(eid)[-1].verification for eid in ("7001", "7002")] == [INCOMPLETE, COMPLETE]


def test_dexraflows_own_message_for_one_lead_is_no_proof_for_the_other(tmp_path):
    w = inquiry(tmp_path, [*FOUND, (DEAL, None), (TELL, NOT_IN)])
    assert repaired(w)[2] == 1 and w.look()[-1].verification == COMPLETE           # it has the id of this lead's message
    inquiry(tmp_path, [*FOUND, (DEAL, None), (TELL, NOT_IN)], w=w, eid="7002", email="grace@example.com")
    f = w.look("7002")[-1]
    assert f.verification == UNKNOWN and "can be about another lead" in f.reason


def test_slacks_id_in_n8ns_record_is_proof_without_an_address(tmp_path):
    w = inquiry(tmp_path, [*FOUND, (DEAL, None), (TELL, None)])
    m = w.slack.add(CHANNEL, "New deal: Acme - inquiry", T0 + MINUTE)
    assert w.look()[-1].verification == UNKNOWN
    w.n8n.executions["7001"]["data"]["resultData"]["runData"][TELL][0]["data"]["main"][0][0]["json"] = {"ok": True, "channel": CHANNEL, "message_timestamp": m["ts"] if isinstance(m, dict) else m}
    assert w.look()[-1].verification == COMPLETE


def test_the_address_of_somebody_else_is_no_proof(tmp_path):
    """`about` is an address here, but the one of the owner."""
    w = inquiry(tmp_path, [*FOUND, (DEAL, None), (TELL, NOT_IN)], company="sam@example.com")
    told(w, "New deal: sam@example.com - inquiry")
    assert w.look()[-1].verification == UNKNOWN
