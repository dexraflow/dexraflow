"""Executions that n8n calls successful, and that did not do what the policy's `outcome` says. Simulated services only."""
from datetime import timedelta

import pytest
from batch_world import REFUSED, BatchWorld, Flow, lead, refused_in_front
from recovery_world import ERROR_429, LEAD, NODES, T0, World

from dexraflow.recovery import ledger as L
from dexraflow.recovery import policy as policies
from dexraflow.recovery.model import CREATES, FAILED, INCOMPLETE, NOT_EXECUTED, TASK, UNKNOWN, UPDATE
from dexraflow.recovery.service import RecoveryService

MIN = timedelta(minutes=1)


@pytest.fixture
def w(tmp_path):
    w = World(tmp_path)
    w.edit("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    return w


def ended_well(w, eid="7001", update=None, started=T0, **more):
    """n8n's word is "success". `update`: what the step gave back, None when it never ran."""
    runs = {"Webhook": {"email": LEAD["email"]}, "Enrich": {"email": LEAD["email"]}, "Score lead": LEAD, "Create contact": {"id": "555"}}
    if update is not None:
        runs["Update qualification"] = update
    return w.n8n.add(eid, "lead_qualification", NODES, runs, started=started, status="success", **more)


def updated(w, at=T0 + timedelta(seconds=5)):
    for name, value in (("lead_score", "87"), ("qualification_status", "qualified")):
        w.hubspot.change("555", name, value, "INTEGRATION", at)


def service(w):
    return RecoveryService(lambda use: w.engine(writes=use not in ("stored", "look")))


def asked(w, session):
    """How many requests a service gets while Dexraflow looks once more."""
    seen, ask = [], session.request

    def count(method, url, **kw):
        seen.append(url)
        return ask(method, url, **kw)
    session.request = count
    return seen


def test_only_a_policy_that_says_so_has_successful_executions_checked(tmp_path):
    w = World(tmp_path)
    ended_well(w)
    assert not w.policy.check_successful and service(w).detect(w.policy).results == []
    assert service(w).detect(w.policy, include_success=True).results


def test_a_step_that_was_skipped_is_shown_and_not_planned(w):
    """An IF node may have left it out on purpose. n8n does not say, so a person looks."""
    ended_well(w)
    s = service(w)
    found = s.detect(w.policy)
    (f,) = found.results[0].findings
    assert (f.execution_state, f.verification, f.recoverable) == (NOT_EXECUTED, UNKNOWN, False) and "on purpose" in f.reason
    assert s.propose_found(w.policy, found, "Dexraflow") == [] and not found.confirmed


def test_a_successful_execution_that_left_the_contact_unchanged_is_found_planned_and_repaired(w):
    ended_well(w, update=ERROR_429)                                                                  # "On Error: Continue"
    s = service(w)
    found = s.detect(w.policy)
    (f,) = found.results[0].findings
    assert (f.kind, f.execution_state, f.verification, f.recoverable) == (UPDATE, FAILED, INCOMPLETE, True) and not found.confirmed
    (p,) = s.propose_found(w.policy, found, "Dexraflow")
    assert w.hubspot.writes == [] and w.ledger.plan(p.plan["id"])["status"] == L.WAITING                 # a person decides, as always
    s.approve(p.id, "Sam Sample", p.plan["digest"][:12])
    assert s.apply(p.plan["id"], "Sam Sample")["status"] == L.DONE and w.hubspot.value("555", "lead_score") == "87"
    assert s.detect(w.policy).confirmed == {"7001"}


def test_a_step_that_says_it_worked_is_not_believed(w):
    ended_well(w, update={"id": "555"})
    found = service(w).detect(w.policy)
    assert found.results[0].findings[0].verification == INCOMPLETE and not found.confirmed


def test_a_record_that_says_it_was_made_is_never_made_again(tmp_path):
    w = World(tmp_path, "full-handoff.yaml")
    w.edit("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    ended_well(w, update={"id": "555"})
    run = w.n8n.executions["7001"]["data"]["resultData"]["runData"]
    for name in ("Assign owner", "Create follow-up task"):
        run[name] = [{**run["Update qualification"][0], "data": {"main": [[{"json": {"id": "900"}}]]}}]
    updated(w)
    (task,) = [f for f in service(w).detect(w.policy).results[0].findings if f.kind == TASK]
    assert task.kind in CREATES and not task.recoverable, task


def test_what_was_confirmed_is_not_read_again(w):
    ended_well(w, update={"id": "555"})
    updated(w)
    first = service(w).detect(w.policy)
    assert first.confirmed == {"7001"}
    crm = asked(w, w.hubspot)
    again = service(w).detect(w.policy, confirmed=first.confirmed)
    assert again.results == [] and again.confirmed == {"7001"} and crm == []
    del w.n8n.executions["7001"]
    assert service(w).detect(w.policy, confirmed=first.confirmed).confirmed == set()                   # the note does not grow for ever


def test_a_failed_execution_is_read_again_whatever_was_noted(w):
    w.ran("7001")
    assert service(w).detect(w.policy, confirmed={"7001"}).results


def test_one_missed_lead_of_a_successful_batch_is_found(tmp_path):
    w = BatchWorld(tmp_path)
    w.edit("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    w.batch(4, fails=(3,), goes_on=True)                                                             # "continue on fail": n8n says success
    s = service(w)
    found = s.detect(w.policy)
    assert found.results[0].execution.status == "success" and not found.confirmed
    s.propose_found(w.policy, found, "Dexraflow")
    assert {p["body"]["record"]["id"] for p in w.ledger.plans()} == {"1003"} and w.hubspot.writes == []


@pytest.mark.parametrize("wrong", ["yes please", "1", "[]"])
def test_the_switch_is_true_or_false(tmp_path, wrong):
    w = World(tmp_path)
    w.edit("  connector: n8n\n", f"  connector: n8n\n  check_successful: {wrong}\n")
    with pytest.raises(policies.PolicyError, match="check_successful"):
        w.policy


def test_a_policy_without_the_switch_keeps_its_digest(tmp_path):
    """Plans that were approved before the switch existed stay valid."""
    w = World(tmp_path)
    before = w.policy.digest
    w.edit("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    assert w.policy.digest != before


def test_a_run_with_a_lead_that_never_got_to_the_list_is_not_confirmed(tmp_path):
    w = BatchWorld(tmp_path)
    w.edit("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    w.edit("lead: Split leads", "lead: Score lead")
    refused_in_front(w, "success")
    found = service(w).detect(w.policy)
    assert all(f.verification == "VERIFIED_COMPLETE" for r in found.results for f in r.findings) and len(found.results) == 3
    assert found.confirmed == set() and found.refused == {"7001": {"Enrich": 1}}


# ------------------------------------------------------------ the workflow handled the failure itself
LINE = ("Create contact", "Update qualification", "Assign owner", TASK_STEP := "Create follow-up task")
HTTP = "httpRequest"


def handled(tmp_path, kind=HTTP, parameters=None, way="error output", subject="Call this new lead today", there=False, fails=TASK_STEP):
    """Two leads. A step refuses the second one, and the workflow goes on to another step for it. n8n calls the run successful."""
    w = BatchWorld(tmp_path)
    w.edit("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    leads, ids, before = [lead(1), lead(2)], [{"id": "1001"}, {"id": "1002"}], "Score lead"
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), *((s, HTTP) for s in LINE), ("Failed?", "if"), ("Fallback", kind),
             Fallback={"parameters": parameters or {"method": "POST", "url": "https://api.hubapi.com/crm/v3/objects/tasks"}},
             **{fails.replace(" ", "_").replace("-", "_"): {"onError": "continueErrorOutput" if way == "error output" else "continueRegularOutput"}})
    f.link("Webhook", "Split leads", "Score lead", *LINE)
    f.ran("Webhook", [{"body": {"leads": leads}}]).ran("Split leads", leads, "Webhook", pairs=[{"item": 0}] * 2).ran("Score lead", leads, "Split leads")
    ok = 2
    for s in LINE:
        if s == fails and way == "error output":
            f.ran(s, ids[:1], before)
            f.data[s][0]["data"]["main"].append([{"json": {"error": REFUSED}, "pairedItem": {"item": 1}}])
            f.link(s, "Fallback", output=1)
            ok = 1
        elif s == fails:
            f.ran(s, [ids[0], {"error": REFUSED}], before)
        else:
            f.ran(s, ids[:ok], before)
        before = s
    if way == "error output":
        f.ran("Fallback", [{"id": "77001"}], fails, output=1, pairs=[{"item": 0}])
    else:
        f.link(TASK_STEP, "Failed?", "Fallback")
        f.ran("Failed?", [{"error": REFUSED}], TASK_STEP, pairs=[{"item": 1}])
        f.ran("Fallback", [{"id": "77001"}], "Failed?")
    f.into(w, 2)
    w.n8n.executions["7001"] = f.raw(status="success")
    w.write(1, leads[0], list(LINE[1:]))
    w.write(2, leads[1], list(LINE[1:LINE.index(fails)]))
    if there:
        w.hubspot.add_task("1002", subject, at=T0 + timedelta(seconds=6))
    return w


def second(w):
    """What is said about the task of the second lead."""
    return next(f for r in service(w).detect(w.policy).results for f in r.findings if f.kind == TASK and r.execution.position == 2)


@pytest.mark.parametrize("there", [True, False])
@pytest.mark.parametrize("way", ["error output", "a later IF"])
def test_a_task_that_the_workflow_made_in_another_way_is_not_made_again(tmp_path, way, there):
    """In other words than the policy has. Also when it is gone by now: somebody can have removed it."""
    w = handled(tmp_path, way=way, there=there)
    f = second(w)
    assert f.verification == UNKNOWN and f.human_required and not f.recoverable and "'Fallback'" in f.reason
    s = service(w)
    assert not s.propose_found(w.policy, s.detect(w.policy), "Dexraflow")


def test_the_same_task_that_the_workflow_made_in_another_way_counts(tmp_path):
    assert second(handled(tmp_path, subject="Follow up with the new lead", there=True)).verification == "VERIFIED_COMPLETE"


@pytest.mark.parametrize("kind, parameters", [
    ("hubspot", {"resource": "engagement", "type": "task"}), ("hubspot", {"resource": "={{ $json.what }}"}), ("executeWorkflow", {"workflowId": "9"}), (HTTP, {"method": "POST"}),
    (HTTP, {"method": "POST", "url": "={{ $json.url }}"}), (HTTP, {"method": "POST", "url": "=https://api.hubapi.com/{{ $json.path }}"}), (HTTP, {"method": "POST", "url": "https://api.hubapi.com/engagements/v1/engagements"})])
def test_a_way_that_can_have_made_the_task_leaves_it_to_a_person(tmp_path, kind, parameters):
    f = second(handled(tmp_path, kind, parameters))
    assert f.verification == UNKNOWN and not f.recoverable


@pytest.mark.parametrize("kind, parameters", [
    ("slack", {"operation": "post"}), ("googleSheets", {"operation": "append"}), ("hubspot", {"resource": "contact"}), (HTTP, {"method": "GET", "url": "https://api.hubapi.com/crm/v3/objects/tasks"}),
    (HTTP, {"method": "POST", "url": "https://api.hubapi.com/crm/v3/objects/contacts/search"}), (HTTP, {"method": "POST", "url": "https://hooks.example.com/tasks"}), (HTTP, {"method": "POST", "url": "https://hubapi.com.example.com/tasks"})])
def test_a_way_that_only_tells_somebody_does_not_stop_the_recovery_and_is_shown(tmp_path, kind, parameters):
    f = second(handled(tmp_path, kind, parameters))
    assert f.verification == INCOMPLETE and f.recoverable
    assert any("another way after a failure" in e and "'Fallback'" in e for e in f.evidence)


def test_a_failure_before_the_step_can_lead_to_another_way_too(tmp_path):
    """The owner could not be assigned, and what comes after an error output did all the rest."""
    f = second(handled(tmp_path, fails="Assign owner"))
    assert f.verification == UNKNOWN and not f.recoverable


@pytest.mark.parametrize("answer", [{"id": "77001", "properties": {"hs_task_subject": "Follow up with the new lead"}}, {"body": {"id": "77001", "properties": {"hs_task_subject": "follow up with the new lead "}}},
                                    {"engagement": {"id": 77001}, "metadata": {"subject": "Follow up with the new lead"}}])
@pytest.mark.parametrize("says_so", [True, False])
def test_a_task_that_any_step_says_it_made_is_not_made_again(tmp_path, answer, says_so):
    """The step stands on the main line, so nothing about its place says that it is another way. Its answer does."""
    w = BatchWorld(tmp_path)
    leads, ids, before = [lead(1), lead(2)], [{"id": "1001"}, {"id": "1002"}], "Score lead"
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), *((s, HTTP) for s in LINE), ("Also", HTTP), Also={"parameters": {"method": "POST", "url": "https://api.hubapi.com/crm/v3/objects/tasks"}},
             **{TASK_STEP.replace(" ", "_").replace("-", "_"): {"onError": "continueRegularOutput"}})
    f.link("Webhook", "Split leads", "Score lead", *LINE, "Also")
    f.ran("Webhook", [{"body": {"leads": leads}}]).ran("Split leads", leads, "Webhook", pairs=[{"item": 0}] * 2).ran("Score lead", leads, "Split leads")
    for s in LINE:
        f.ran(s, [ids[0], {"error": REFUSED}] if s == TASK_STEP else ids, before)
        before = s
    f.ran("Also", [{"id": "1"}, answer if says_so else {"id": "77001", "properties": {"hs_task_subject": "Call them today"}}], TASK_STEP)
    f.into(w, 2)
    w.edit("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    w.n8n.executions["7001"] = f.raw(status="success")
    w.write(1, leads[0], list(LINE[1:]))
    w.write(2, leads[1], list(LINE[1:-1]))
    found = second(w)
    assert found.recoverable is not says_so
    assert not says_so or found.verification == UNKNOWN and "another step, 'Also'" in found.reason
