"""A follow-up task that is there and belongs to nobody: n8n's own HubSpot node drops an owner id that comes as text, without an error."""
from datetime import timedelta

import pytest
from batch_world import Flow
from recovery_world import NODES, T0, World
from test_recovery_batches import look, run
from test_recovery_only_when import ADA, HOT, WRITES, text_of
from test_recovery_tasks import DAY, STEP, only, reported, task, world

from dexraflow.recovery import classify as c
from dexraflow.recovery import ledger as L
from dexraflow.recovery.engine import Refused
from dexraflow.recovery.model import COMPLETE, CONFLICTED, INCOMPLETE, NOT_DUE, OWNER, TASK, UNKNOWN
from dexraflow.testing.fake_http import FakeResponse

TITLE = "Follow up with the new lead"
NATIVE = {"type": "n8n-nodes-base.hubspot", "typeVersion": 2.2}


def handoff(tmp_path, rule=True, contact="101", **task_):
    """n8n says that the owner and the task were written. HubSpot has the task as `task_` says. `rule`: the policy has an owner."""
    w = world(tmp_path)
    if not rule:
        text = w.path.read_text(encoding="utf-8")
        start, end = text.index("  owner:"), text.index("  task:")
        w.path.write_text((text[:start] + text[end:]).replace("assign_contact_owner, ", ""), encoding="utf-8")
    if contact:
        w.hubspot.change("555", "hubspot_owner_id", contact, "INTEGRATION", T0 + timedelta(seconds=5))
    reported(w, {"id": w.hubspot.add_task("555", TITLE, at=T0 + timedelta(seconds=6), owner=task_.get("owner"))})
    only(w).update({k: v for k, v in task_.items() if k != "owner"})
    return w


def native(w, **of):
    """The task's step is n8n's own HubSpot node, with these associations."""
    node = next(n for n in w.n8n.executions["7001"]["workflowData"]["nodes"] if n["name"] == STEP)
    node.update(NATIVE, parameters={"resource": "engagement", "type": "task", "metadata": {"subject": TITLE}, **({"additionalFields": {"associations": {"contactIds": "555", **of}}} if of else {})})
    return w


def unowned(f):
    return (f.verification, f.human_required, f.recoverable, f.changes) == (CONFLICTED, True, False, [])


# ---------------------------------------------------------------- what is not done
@pytest.mark.parametrize("owner", [None, ""])
def test_a_task_without_an_owner_is_not_done_when_the_policy_has_one(tmp_path, owner):
    w = handoff(tmp_path, owner=owner)
    f = task(w)
    assert unowned(f) and f.failure_class == c.INVALID_MAPPING
    assert f.reason == ("the contact has the task, but it has no owner, so it is in nobody's own list. Give it one in HubSpot. "
                        "Look at the owner that 'Create follow-up task' sends in n8n")
    code, text = look(w, "inspect")
    assert code == 5 and "CONFLICT  Create the follow-up task" in text and "A person has to look at this" in text
    only(w)["hubspot_owner_id"] = "101"                           # somebody gave it one
    assert task(w).verification == COMPLETE


EMPTY = "That node leaves it out without an error when the id is "


@pytest.mark.parametrize("contact", ["101", None])
@pytest.mark.parametrize("version, field, given, how", [
    (2.2, "ownerId", "={{ $json.owner }}", EMPTY + "text or empty. Put Number(...) around the id"), (2.2, "ownerId", "101", EMPTY + "text or empty. Put Number(...) around the id"),
    (2.2, "ownerId", "={{ Number($json.owner) }}", EMPTY + "empty. Look where the id comes from"),
    (2.1, "ownerIds", "101", "A node older than version 2.2 does not send it as the owner of the task. Use a newer one")])
def test_a_node_that_names_an_owner_is_enough_and_the_sentence_says_how_it_is_lost(tmp_path, contact, version, field, given, how):
    """Not "put Number(...) around it" where it is there already, and the contact just has no owner."""
    w = native(handoff(tmp_path, rule=False, contact=contact), **{field: given})
    next(n for n in w.n8n.executions["7001"]["workflowData"]["nodes"] if n["name"] == STEP)["typeVersion"] = version
    f = task(w)
    if contact is None and "{{" in given:
        assert (f.verification, f.human_required, f.recoverable) == (UNKNOWN, True, False) and f.reason.endswith("give it one in HubSpot. " + how)
    else:
        assert unowned(f) and f.reason.endswith("The HubSpot node 'Create follow-up task' in n8n names an owner. " + how)


@pytest.mark.parametrize("given", ["={{ Number($json.properties.hubspot_owner_id) }}", "={{ $json.owner }}"])
def test_a_node_that_hands_on_the_owner_of_a_contact_without_one_is_not_known(tmp_path, given):
    """Some teams leave such a task to everybody. That is no conflict, but nobody can tell it from a lost owner either, so a person looks and no message goes out."""
    w = native(handoff(tmp_path, rule=False, contact=None), ownerId=given)
    w.edit("\nrecovery:", '\n  message: {destination: slack, step: Tell sales, channel: C0123456789, text: "New qualified lead", about: lead.email}\n\nrecovery:')
    w.edit("create_follow_up_task]", "create_follow_up_task, send_channel_message]")
    e = w.n8n.executions["7001"]
    e["workflowData"]["nodes"].append({"name": "Tell sales", "type": "n8n-nodes-base.slack", "typeVersion": 2, "parameters": {}})
    e["workflowData"]["connections"][STEP] = {"main": [[{"node": "Tell sales", "type": "main", "index": 0}]]}
    e["data"]["resultData"]["runData"]["Tell sales"] = [{"startTime": 2, "executionTime": 1, "executionStatus": "error", "source": [{"previousNode": STEP}], "error": {"message": "Not in channel"}}]
    for name, value in {"lead_score": "87", "qualification_status": "qualified"}.items():
        w.hubspot.change("555", name, value, "INTEGRATION", T0 + timedelta(seconds=5))
    f = task(w)
    assert (f.verification, f.human_required, f.recoverable, f.failure_class) == (UNKNOWN, True, False, c.UNSUPPORTED)
    assert "it is not known that it should have one. The HubSpot node 'Create follow-up task' in n8n takes the owner from the data of the run, and the contact has no owner either" in f.reason
    assert look(w, "inspect")[0] == 4 and w.look()[-1].verification == UNKNOWN and not w.slack.writes
    w.hubspot.change("555", "hubspot_owner_id", "101", "INTEGRATION", T0 + timedelta(seconds=5))
    assert unowned(task(w))                                       # the contact has one, so it was lost on the way
    only(w)["hubspot_owner_id"] = "102"
    assert task(w).verification == COMPLETE


@pytest.mark.parametrize("of", [{"ownerId": "="}, {"ownerId": " "}, {"ownerId": "={{ }}"}, {"ownerId": "0"}, {"ownerIds": []}])
def test_a_field_with_nothing_in_it_names_no_owner(tmp_path, of):
    f = task(native(handoff(tmp_path, rule=False, contact=None), **of))
    assert (f.verification, f.reason) == (COMPLETE, "the contact already has the task. It has no owner, and the policy names none for this lead")


def test_a_node_that_names_no_owner_is_said_when_the_policy_has_one(tmp_path):
    f = task(native(handoff(tmp_path), companyIds="9"))
    assert unowned(f) and f.reason.endswith("The HubSpot node 'Create follow-up task' in n8n names no owner")


def test_another_owner_of_the_contact_is_no_excuse(tmp_path):
    """The contact has another owner than the policy says, which is left alone. The task should have one all the same."""
    assert unowned(task(handoff(tmp_path, contact="102")))


def test_what_hubspot_does_not_say_is_not_known(tmp_path):
    for i, rule in enumerate((True, False)):
        (tmp_path / str(i)).mkdir()
        w = handoff(tmp_path / str(i), rule=rule)
        answer = w.hubspot.answer

        def without(method, path, kw):
            r = answer(method, path, kw)
            if not path.endswith("/tasks/batch/read"):
                return r
            return FakeResponse(200, {"results": [{**x, "properties": {k: v for k, v in x["properties"].items() if k != "hubspot_owner_id"}} for x in r.json()["results"]]})
        w.hubspot.answer = without
        f = task(w)
        assert (f.verification, f.human_required) == ((UNKNOWN, True) if rule else (COMPLETE, False)) and ("HubSpot did not say whether it has an owner" in f.reason) == rule


def test_when_it_is_not_known_whether_the_owner_was_due_the_task_is_not_known_either(tmp_path):
    w = handoff(tmp_path, contact=None)
    w.edit("    step: Assign owner\n", '    step: Assign owner\n    only_when: {decided_at: ["Update qualification"], all: [{value: source.tier, is: hot}]}\n')
    f = task(w)
    assert (f.verification, f.human_required) == (UNKNOWN, True) and "it has no owner, and it is not known that it should have one. Whether this was due for this lead is not known" in f.reason


# ---------------------------------------------------------------- what is done
def test_a_team_whose_tasks_have_no_owner_on_purpose_is_not_alarmed(tmp_path):
    """Neither the policy nor the node names one. The answer stays "done", and says what it saw."""
    for i, (contact, of) in enumerate((("101", None), ("101", {"ownerId": 0}), ("101", {"ownerId": ""}), (None, {"companyIds": "9"}), (None, None))):
        (tmp_path / str(i)).mkdir()
        w = handoff(tmp_path / str(i), rule=False, contact=contact)
        if of:
            native(w, **of)
        f = task(w)
        assert (f.verification, f.human_required, f.reason) == (COMPLETE, False, "the contact already has the task. It has no owner, and the policy names none for this lead")


@pytest.mark.parametrize("tier, done", [("hot", False), ("cold", True)])
def test_the_rule_of_the_owner_tells_which_tasks_should_have_one(tmp_path, tier, done):
    """Every lead gets a task, and only a hot one an owner."""
    w, item = World(tmp_path), {**ADA, "tier": tier}
    w.path.write_text(text_of(OWNER, TASK).replace(f"task: {{step: Do it, only_when: {HOT}", "task: {step: Add task"), encoding="utf-8")
    f = Flow(("Webhook", "webhook"), ("Score lead", "set"), ("Add task", "httpRequest"), ("Hot?", "if"), ("Do it", "hubspot"), ("Log", "noOp"), Add_task={"parameters": WRITES[TASK]}, Do_it={"parameters": WRITES[OWNER]})
    f.link("Webhook", "Score lead", "Add task", "Hot?", "Do it").link("Hot?", "Log", output=1)
    f.ran("Webhook", [item]).ran("Score lead", [item], "Webhook").ran("Add task", [{}], "Score lead").ran("Hot?", [{}], "Add task", on=int(done))
    f.ran("Log", [{}], "Hot?", output=1) if done else f.ran("Do it", [{}], "Hot?")
    w.n8n.executions["7001"] = f.raw(status="success")
    w.hubspot.add_task("555", "Call this lead", at=T0 + timedelta(seconds=6), owner=None)
    if not done:
        w.hubspot.change("555", "hubspot_owner_id", "101", "INTEGRATION", T0 + timedelta(seconds=5))
    found = {x.kind: x for x in w.look()}
    assert found[OWNER].verification == (NOT_DUE if done else COMPLETE), found[OWNER].reason
    assert found[TASK].reason.endswith("It has no owner, and the policy names none for this lead") and found[TASK].verification == COMPLETE if done else unowned(found[TASK])


@pytest.mark.parametrize("given", [{"owner": "102"}, {"owner": "999"}, {"hs_task_status": "COMPLETED"}])
def test_a_task_that_a_colleague_took_or_finished_is_done_and_never_touched(tmp_path, given):
    w = native(handoff(tmp_path, **given), ownerId="101")
    assert (task(w).verification, task(w).reason) == (COMPLETE, "the contact already has the task") and look(w, "inspect")[0] in (0, 5)
    assert not w.hubspot.writes


# ---------------------------------------------------------------- what follows from it
def test_the_rest_is_still_repaired_and_the_task_stays_open(tmp_path):
    w = handoff(tmp_path, contact=None)
    w.n8n.executions["7001"]["data"]["resultData"]["runData"].pop("Assign owner")
    plan = w.approved()
    assert TASK not in [a["kind"] for a in plan["body"]["actions"]] and "it has no owner" in str(plan["body"]["remaining"])
    assert w.engine().apply(plan["id"])["status"] == L.DONE
    assert unowned(task(w)) and len(w.hubspot.tasks) == 1 and not only(w)["hubspot_owner_id"]


def test_a_task_without_an_owner_that_is_gone_is_not_made_again(tmp_path):
    w = world(tmp_path)                                           # n8n's step never ran: a second task could be proposed
    w.hubspot.add_task("555", TITLE, at=T0 + timedelta(seconds=6), owner=None)
    f = task(w)
    assert unowned(f) and f.reason.endswith("Give it one in HubSpot") and f.failure_class == c.UNSUPPORTED
    w.hubspot.tasks.clear()
    f = task(w)
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "was in HubSpot at an earlier look" in f.reason


def test_one_that_comes_after_the_approval_stops_the_plan(tmp_path):
    w = world(tmp_path)
    plan = w.approved()
    w.hubspot.add_task("555", TITLE, owner=None)
    with pytest.raises(Refused, match="has no owner"):
        w.engine().apply(plan["id"])
    assert not w.hubspot.writes


def test_nobody_is_told_while_the_task_belongs_to_nobody(tmp_path):
    w = World(tmp_path, "full-handoff.yaml")
    w.edit("\nrecovery:", '\n  message: {destination: slack, step: Tell sales, channel: C0123456789, text: "New qualified lead", about: lead.email}\n\nrecovery:')
    w.edit("create_follow_up_task]", "create_follow_up_task, send_channel_message]")
    w.ran(nodes=[*NODES, "Tell sales"])
    w.hubspot.add_task("555", TITLE, at=T0 + timedelta(seconds=6), owner=None)
    told = w.look()[-1]
    assert told.verification == UNKNOWN and told.held and "nobody is told yet" in told.reason and "it has no owner" in told.reason
    only(w)["hubspot_owner_id"] = "101"
    assert w.look()[-1].verification == INCOMPLETE
    plan = w.approved()                                           # the message and the contact
    only(w)["hubspot_owner_id"] = None
    with pytest.raises(Refused, match="has no owner"):
        w.engine().apply(plan["id"])
    assert not w.hubspot.writes and not w.slack.writes


# ---------------------------------------------------------------- what Dexraflow makes
def test_what_dexraflow_makes_has_the_owner_and_is_asked_for_it(tmp_path):
    w = world(tmp_path)
    assert w.engine().apply(w.approved()["id"])["status"] == L.DONE and only(w)["hubspot_owner_id"] == "101"
    answer, asked = w.hubspot.answer, []

    def answers(method, path, kw):
        asked.extend([kw["json"]["properties"]] if path.endswith("/tasks/batch/read") else [])
        return answer(method, path, kw)
    w.hubspot.answer = answers
    assert task(w).verification == COMPLETE and asked and all("hubspot_owner_id" in x for x in asked)


@pytest.mark.parametrize("rule", [True, False])
@pytest.mark.parametrize("says", [True, False])
def test_an_owner_that_hubspot_did_not_keep_is_said_after_the_write(tmp_path, rule, says):
    """The task is there, so it is never made again. But the plan does not just say "read back"."""
    w = handoff(tmp_path, rule=rule, contact=None if rule else "101")
    w.hubspot.tasks.clear()
    w.n8n.executions.clear()
    w.ran()
    plan, answer = w.approved(), w.hubspot.answer

    def loses(method, path, kw):
        r = answer(method, path, kw)
        for row in w.hubspot.tasks.values():
            row["properties"].update(hubspot_owner_id=None) if says else row["properties"].pop("hubspot_owner_id", None)
        return r
    w.hubspot.answer = loses
    assert [a["task_owner"] for a in plan["body"]["actions"] if a["kind"] == TASK] == ["101"]
    done = w.engine().apply(plan["id"])
    why = done["results"][-1]["why"]
    if says or not rule:
        assert done["status"] == L.DONE and why.startswith("Dexraflow's task is in HubSpot, but please look at the contact") and "owner" in why
        assert w.ledger.operation(plan["body"]["actions"][-1]["key"])["verification"] == CONFLICTED
    else:                                                         # not known, so the plan is not over. A later run only looks
        assert done["status"] == L.APPLYING and "did not say whether it has an owner" in why
        w.now += DAY
        assert w.engine().apply(plan["id"])["status"] == L.DONE
    assert len(w.hubspot.tasks) == 1


def test_an_owner_that_somebody_took_out_of_dexraflows_task_later(tmp_path):
    for i, rule in enumerate((True, False)):
        (tmp_path / str(i)).mkdir()
        w = handoff(tmp_path / str(i), rule=rule)
        w.hubspot.tasks.clear()
        w.n8n.executions.clear()
        w.ran()
        native(w, ownerId="={{ $json.owner }}")
        assert w.engine().apply(w.approved()["id"])["status"] == L.DONE
        only(w)["hubspot_owner_id"] = None
        f = task(w)
        if rule:
            assert unowned(f) and f.reason == "Dexraflow made the task, but it has no owner now, so it is in nobody's own list. Give it one in HubSpot"
        else:
            assert f.verification == COMPLETE                     # its owner was asked for once, when it was made
        assert run(w, "plan", "--execution-id", "7001", "--policy", w.path)[0] == (4 if rule else 0) and len(w.hubspot.tasks) == 1
