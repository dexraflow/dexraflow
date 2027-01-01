"""`dexraflow recovery validate policy.yaml --execution-id ID`: does a policy fit one real run? It reads, and nothing else."""
import json
import os

import pytest
from batch_world import BatchWorld
from recovery_world import EXAMPLES, NODES, World

from dexraflow import cli as main_cli
from dexraflow import http
from dexraflow.errors import DexraflowError
from dexraflow.recovery import cli, fit
from dexraflow.recovery import policy as policies
from dexraflow.testing.recovery_sim import Fault

KEYS = ("N8N_API_URL", "N8N_API_KEY", "HUBSPOT_ACCESS_TOKEN", "HUBSPOT_PORTAL_ID", "HUBSPOT_WRITE_TOKEN", "SLACK_BOT_TOKEN", "LEMLIST_API_KEY")


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path, "full-handoff.yaml")
    return world


def command(*words):
    return main_cli._parser().parse_args(["recovery", *words])


def told(w, *more, eid="7001"):
    lines = []
    code = cli.run(command("validate", str(w.path), "--execution-id", eid, *more), lines.append, engine=w.engine(writes=False))
    return code, "\n".join(lines)


def checks(w, eid="7001"):
    return fit.check(w.policy, eid, fit.engine_for(w.engine(writes=False)))


def said(w, state, eid="7001"):
    return [c.said for c in checks(w, eid) if c.state == state]


def requests(world):
    return [c for sim in (world.hubspot, world.slack, world.lemlist) for c in sim.writes]


# ------------------------------------------------------------ the whole
def test_a_policy_that_fits(w):
    w.ran()
    code, text = told(w)
    assert code == 0, text
    assert "The policy recover_lead_handoff (version 1) is valid." in text and "Execution 7001: the policy fits this run." in text
    for line in ("'Score lead' is in the workflow", "source.qualification_score is there: a number", "lead.email is there: an email address", "source.status is there: text",
                 "lead_score is a contact property in HubSpot", "101 is an active HubSpot owner", "102 is an active HubSpot owner", "One run that fits does not prove"):
        assert line in text, text
    assert "is right" not in text and "ada@" not in text and " 87" not in text and "qualified" not in text.replace("qualification", "")


def test_without_an_execution_nothing_changes(w):
    lines = []
    assert cli.run(command("validate", str(w.path)), lines.append) == 0
    assert lines[0].startswith("The policy recover_lead_handoff") and len(lines) == 3 and not w.n8n.calls and not w.hubspot.calls
    assert cli.run(command("validate", str(w.path), "--json"), lines.append) == 0
    assert set(json.loads(lines[-1])) == {"valid", "policy", "version", "digest", "allowed_actions", "allowed_fields"}


@pytest.mark.parametrize("example", sorted(p.name for p in EXAMPLES.glob("*.yaml") if "policy:" in p.read_text()))
def test_it_writes_nothing_and_stores_nothing(tmp_path, monkeypatch, example):
    monkeypatch.chdir(tmp_path)
    w = World(tmp_path, example)
    w.ran()
    before, files = "\n".join(w.ledger._c.iterdump()) if hasattr(w.ledger._c, "iterdump") else "", sorted(os.listdir(tmp_path))
    told(w)
    assert requests(w) == []
    assert ("\n".join(w.ledger._c.iterdump()) if before else "") == before and sorted(os.listdir(tmp_path)) == files


def test_the_engine_it_uses_has_its_ledger_in_memory(w):
    assert fit.engine_for(w.engine()).ledger.path == ":memory:"


def test_json_has_the_same(w):
    w.ran()
    w.edit("step: Assign owner", "step: Assign the owner")
    code, text = told(w, "--json")
    run = json.loads(text)["run"]
    assert code == 1 and run["execution"] == "7001" and run["result"] == "wrong"
    assert {"result": "wrong", "about": "step", "said": "the workflow has no step named 'Assign the owner'. Did you mean 'Assign owner'?"} in run["checks"]


def test_an_empty_id_is_not_the_same_as_none(w):
    with pytest.raises(DexraflowError):
        told(w, eid="")                                       # an unset variable of a shell


def test_a_policy_that_is_not_valid_is_not_compared(w):
    w.ran()
    w.edit("version: 1", "version: one")
    code, text = told(w)
    assert code == 1 and "not valid" in text and not w.n8n.calls


# ------------------------------------------------------------ the workflow and its steps
def test_a_run_of_another_workflow(w):
    w.ran()
    w.n8n.executions["7001"]["workflowId"] = "another"
    code, text = told(w)
    assert code == 1 and "with the id another, and the policy is for lead_qualification" in text and not w.hubspot.calls


def test_a_run_that_n8n_does_not_have(w):
    code, text = told(w, eid="9")
    assert code == 4 and "not checked" in text and "fits this run" not in text


def test_names_of_steps_are_compared_as_n8n_has_them(w):
    w.ran()
    w.edit("source: Score lead", "source: score  lead")
    assert said(w, fit.WRONG) == ["the workflow has no step named 'score  lead'. Did you mean 'Score lead'?"]


def test_a_step_that_is_switched_off(w):
    w.ran()
    w.n8n.executions["7001"]["workflowData"]["nodes"][5]["disabled"] = True
    assert said(w, fit.WRONG) == ["'Assign owner' is switched off in the workflow"]


@pytest.mark.parametrize("how", [{"onError": "continueRegularOutput"}, {"onError": "continueErrorOutput"}, {"continueOnFail": True}])
def test_a_covered_step_that_goes_on_after_an_error(w, how):
    w.ran()
    w.n8n.executions["7001"]["workflowData"]["nodes"][5].update(how)
    found = [x for x in said(w, fit.LOOK_AT) if "goes on" in x]
    assert found == ["'Assign owner' goes on after an error, and `workflow.check_successful` is off. When it fails, n8n can still call the run successful, and `detect` does not look at it"]
    assert told(w)[0] == 0                                    # the policy fits. This is for a person to decide
    w.edit("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    assert not [x for x in said(w, fit.LOOK_AT) if "goes on" in x]


@pytest.mark.parametrize("node, writes", [
    ({"type": "n8n-nodes-base.hubspot", "parameters": {"resource": "deal"}}, True),
    ({"type": "n8n-nodes-base.hubspot", "parameters": {"resource": "contact", "operation": "get"}}, False),
    ({"type": "n8n-nodes-base.hubspot", "parameters": {"resource": "contact", "operation": "delete"}}, True),
    ({"type": "n8n-nodes-base.googleSheets", "parameters": {"operation": "append"}}, True),
    ({"type": "n8n-nodes-base.googleSheets", "parameters": {}}, False),
    ({"type": "n8n-nodes-base.postgres", "parameters": {"operation": "insert"}}, True),
    ({"type": "n8n-nodes-base.httpRequest", "parameters": {}}, False),
    ({"type": "n8n-nodes-base.httpRequest", "parameters": {"method": "PATCH"}}, True),
    ({"type": "n8n-nodes-base.dateTime", "parameters": {"operation": "addToDate"}}, False),
    ({"type": "n8n-nodes-base.emailSend", "parameters": {}}, True),
    ({"type": "n8n-nodes-base.set", "parameters": {}}, False),
    ({"type": "@n8n/n8n-nodes-langchain.lmChatOpenAi", "parameters": {}}, False),
    ({"type": "@n8n/n8n-nodes-langchain.agent", "parameters": {}}, True),
    ({"type": "n8n-nodes-someone.thing", "parameters": {"operation": "create"}}, True)])
def test_writing_steps_that_the_policy_does_not_cover(w, node, writes):
    w.ran()
    for n in w.n8n.executions["7001"]["workflowData"]["nodes"]:
        n["parameters"] = {"method": "GET"}
    w.n8n.executions["7001"]["workflowData"]["nodes"][1].update(node)
    found = said(w, fit.LOOK_AT)
    assert found == (["not covered by this policy, and can write: 'Enrich'. Dexraflow does not check what they did"] if writes else [])


# ------------------------------------------------------------ the values
def test_a_value_that_is_in_another_place(w):
    w.ran()
    w.n8n.executions["7001"]["data"]["resultData"]["runData"]["Webhook"][0]["data"]["main"][0][0]["json"] = {"headers": {}, "body": {"email": "ada@example.com"}}
    assert said(w, fit.WRONG) == ["lead.email is not in the output of 'Webhook'. It has 'body.email'"]


def test_a_name_that_is_nearly_right(w):
    w.ran()
    w.edit("source.qualification_score", "source.qualificaton_score")
    assert said(w, fit.WRONG) == ["source.qualificaton_score is not in the output of 'Score lead'. Did you mean 'qualification_score'?"]


def test_a_key_that_is_an_address_is_masked(w):
    w.ran()
    w.n8n.executions["7001"]["data"]["resultData"]["runData"]["Webhook"][0]["data"]["main"][0][0]["json"] = {"ada@example.com": {"email": "x"}}
    assert "ada@example.com" not in told(w)[1] and told(w)[0] == 1


def test_a_value_that_is_empty_says_nothing_about_its_type(w):
    w.ran(lead={"region": ""})
    assert said(w, fit.NOT_CHECKED) == ["source.region is there, but empty in this run"] and told(w)[0] == 4


def test_a_value_behind_a_step_that_did_not_finish(w):
    w.n8n.add("7001", "lead_qualification", NODES, {"Webhook": {"email": "ada@example.com"}, "Enrich": {"!error": {"message": "Service unavailable", "httpCode": "503"}}})
    code, text = told(w)
    assert code == 4 and "source.status: the step 'Score lead' did not finish in this run. Choose a run in which it did" in text
    assert "the run does not name its contact" in text and "is a contact property" not in text


@pytest.mark.parametrize("lead, why", [
    ({"qualification_score": "high"}, "source.qualification_score is not a number, so lead_score cannot be set from it"),
    ({"qualification_score": 187}, "source.qualification_score is outside the limits set in the policy, so lead_score cannot be set from it"),
    ({"status": "maybe"}, "source.status is not one of the values the policy allows, so qualification_status cannot be set from it"),
    ({"region": "apac"}, "the routing table has no owner for the value of source.region")])
def test_what_the_policy_asks_of_a_value(w, lead, why):
    w.ran(lead=lead)
    assert said(w, fit.WRONG) == [why]


def test_a_run_whose_detail_n8n_did_not_keep(w):
    w.ran(data=None)
    code, text = told(w)
    assert code == 4 and "Choose another run" in text


def test_a_run_that_is_still_going(w):
    w.ran(status="running", stoppedAt=None)
    code, text = told(w)
    assert code == 4 and "Choose another run" in text


# ------------------------------------------------------------ HubSpot
def test_a_property_that_hubspot_does_not_have(w):
    w.ran()
    w.edit("lead_score", "lead_scor")
    code, text = told(w)
    assert code == 1 and "HubSpot has no contact property lead_scor. Use the internal name" in text and "qualification_status is a contact property" in text


def test_without_the_contact_the_properties_are_not_checked(w):
    w.ran(contact="999")
    w.edit("lead_score", "lead_scor")
    code, text = told(w)
    assert code == 4 and "the HubSpot properties lead_scor, qualification_status, hubspot_owner_id: HubSpot has no such contact" in text and "fits this run" not in text


def test_an_owner_who_is_not_active(w):
    w.ran()
    w.edit('amer: "102"', 'amer: "999"')
    assert said(w, fit.WRONG) == ["999 is not an active HubSpot owner. See `dexraflow owners`"]


def test_hubspot_that_does_not_answer_is_not_checked(w, monkeypatch):
    monkeypatch.setattr(http.time, "sleep", lambda s: None)
    w.ran()
    w.hubspot.faults.append(Fault("GET", "/crm/v3/", 503, 99))
    code, text = told(w)
    assert code == 4 and "is a contact property" not in text and "active HubSpot owner" not in text


def test_the_key_of_another_account_proves_nothing(w):
    w.ran()
    w.hubspot.portal = "777"
    code, text = told(w)
    assert code == 4 and "another account" in text and "is a contact property" not in text and "active HubSpot owner" not in text


# ------------------------------------------------------------ Slack and lemlist
def test_a_channel(tmp_path):
    w = World(tmp_path, "slack-message.yaml")
    w.ran()
    assert any("the Slack channel C0123456789 can be read" == x for x in said(w, fit.FITS))
    w.edit("C0123456789", "C0999999999")
    assert ["the Slack channel C0999999999 cannot be read: Slack does not show this channel to the app. Check the id, and that the app was invited"] == [
        x for x in said(w, fit.WRONG) if "cannot be read" in x]
    assert requests(w) == []


def test_a_campaign(tmp_path):
    w = World(tmp_path, "lemlist-enrollment.yaml")
    w.ran()
    assert [x for x in said(w, fit.FITS) if x.startswith("the lemlist campaign cam_A1B2C3D4E5F6G7H8I can be read (its name is ")]
    w.edit("cam_A1B2C3D4E5F6G7H8I", "cam_Z1B2C3D4E5F6G7H8I")
    assert [x for x in said(w, fit.WRONG) if "lemlist has no campaign with this id" in x] and requests(w) == []


@pytest.mark.parametrize("example, about", [("slack-message.yaml", "channel"), ("lemlist-enrollment.yaml", "campaign")])
def test_without_keys_it_says_not_checked(tmp_path, monkeypatch, example, about):
    monkeypatch.chdir(tmp_path)
    for name in KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("N8N_API_URL", "https://n8n.example.com/api/v1")
    monkeypatch.setenv("N8N_API_KEY", "made-up")
    w = World(tmp_path, example)
    w.ran()
    engine = fit.engine_for()
    engine.source._s = w.n8n
    found = {c.about: c for c in fit.check(w.policy, "7001", engine) if c.state == fit.NOT_CHECKED}
    assert "not set" in found["property"].said and "not set" in found[about].said and fit.verdict(list(found.values())) == fit.NOT_CHECKED


def test_without_the_key_of_n8n_it_is_an_error_as_for_every_command(w, monkeypatch):
    for name in KEYS:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(Exception) as e:
        fit.engine_for()
    assert e.value.code == "DX102"


# ------------------------------------------------------------ several leads in one run
def test_a_batch_is_compared_lead_by_lead(tmp_path):
    w = BatchWorld(tmp_path)
    w.batch(3, fails=(2,))
    code, text = told(w)
    assert code == 0 and "for 3 of 3 leads" in text, text
    assert "example.com" not in text and requests(w) == []


def test_several_leads_and_a_policy_for_one(tmp_path):
    w = BatchWorld(tmp_path)
    w.batch(3, fails=(2,))
    size = policies.load(w.path).max_batch_size
    w.edit(f"max_batch_size: {size}", "max_batch_size: 1")
    code, text = told(w)
    assert code == 1 and "handled several items" in text
    w.edit("max_batch_size: 1", "max_batch_size: 2")
    code, text = told(w)
    assert code == 1 and "it handled 3 leads, and the policy allows 2" in text
