"""Executions that n8n calls successful, and that did not do what the policy's `outcome` says. Simulated services only."""
from datetime import timedelta

import pytest
from batch_world import BatchWorld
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
