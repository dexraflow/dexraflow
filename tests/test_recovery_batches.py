"""An execution that handled several leads: each is looked at, decided and corrected by itself."""
import argparse
import json
import os
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from batch_world import STEPS, BatchWorld, lead
from recovery_world import ERROR_401, ERROR_503, T0, TIMEOUT

from dexraflow.errors import DexraflowError
from dexraflow.recovery import alerts, cli
from dexraflow.recovery import classify as c
from dexraflow.recovery import ledger as L
from dexraflow.recovery import policy as policies
from dexraflow.recovery.batch import BAD_DATA, CONFLICT, FINE, TO_RECOVER, UNSURE, counts, state_of
from dexraflow.recovery.engine import Refused
from dexraflow.recovery.items import split
from dexraflow.recovery.model import COMPLETE, CONFLICTED, ENROLL, FAILED, INCOMPLETE, MESSAGE, NOT_EXECUTED, REPORTED_SUCCESS, TASK, UNKNOWN, UPDATE, operation_key
from dexraflow.recovery.n8n import normalize
from dexraflow.testing.fake_http import FakeResponse
from dexraflow.testing.recovery_sim import AFTER, BEFORE, CRASH, Crash, Fault

DATA = Path(__file__).parent / "data" / "n8n"
UPD, OWN, TSK = STEPS[1:]
RAN, NOT, BAD, WHO = REPORTED_SUCCESS, NOT_EXECUTED, FAILED, UNKNOWN


@pytest.fixture
def w(tmp_path):
    return BatchWorld(tmp_path)


def recorded(name):
    return normalize(json.loads((DATA / f"{name}.json").read_text(encoding="utf-8")), "n8n.example.com")


def taken_apart(name, step="Split leads", path=("email",)):
    out = split(recorded(name), step, path)
    assert not out.problem and not out.unclear
    return {x.address[0]: x for x in out.leads}


def run(w, *words, say="RB-1"):
    p = argparse.ArgumentParser()
    cli.add_arguments(p)
    lines = []
    code = cli.run(p.parse_args([str(x) for x in words]), lines.append, lambda q: say, w.engine())
    return code, "\n".join(lines)


def look(w, *words):
    return run(w, *words, "--execution-id", "7001", "--policy", w.path)


# ---------------------------------------------------------------- what a real n8n 2.50.21 recorded, lead by lead
@pytest.mark.parametrize("name, states", [
    ("batch_one_refused", {"a": (RAN, WHO, NOT, NOT), "b": (RAN, BAD, NOT, NOT), "c": (RAN, WHO, NOT, NOT), "d": (RAN, WHO, NOT, NOT)}),
    ("batch_goes_on", {"a": (RAN, RAN, RAN, RAN), "b": (RAN, BAD, RAN, RAN), "c": (RAN, RAN, RAN, RAN), "d": (RAN, RAN, RAN, RAN)}),
    ("batch_error_output", {"a": (RAN, RAN, RAN, RAN), "b": (RAN, BAD, NOT, NOT), "c": (RAN, RAN, RAN, RAN), "d": (RAN, RAN, RAN, RAN)}),
    ("batch_loop", {"a": (RAN, RAN, RAN, RAN), "b": (RAN, BAD, NOT, NOT), "c": (NOT, NOT, NOT, NOT), "d": (NOT, NOT, NOT, NOT)}),
    ("batch_loop_goes_on", {"a": (RAN, RAN, RAN, RAN), "b": (RAN, BAD, RAN, RAN), "c": (RAN, RAN, RAN, RAN), "d": (RAN, RAN, RAN, RAN)}),
    ("batch_code_reorders", {"a": (RAN, WHO, NOT, NOT), "b": (RAN, BAD, NOT, NOT), "c": (RAN, WHO, NOT, NOT), "d": (RAN, WHO, NOT, NOT)}),
    ("batch_code_drops", {"a": (NOT, NOT, NOT, NOT), "b": (RAN, BAD, NOT, NOT), "c": (RAN, WHO, NOT, NOT), "d": (RAN, WHO, NOT, NOT)}),
    ("batch_code_forgets", {x: (WHO, WHO, WHO, WHO) for x in "abcd"}),
    ("batch_filter", {"a": (RAN, WHO, NOT, NOT), "b": (RAN, BAD, NOT, NOT), "c": (NOT, NOT, NOT, NOT), "d": (RAN, WHO, NOT, NOT)}),
])
def test_each_lead_of_a_real_batch_shows_what_happened_to_it(name, states):
    leads = taken_apart(name)
    assert {who: tuple(x.step(s).state for s in STEPS) for who, x in leads.items()} == states
    for who, x in leads.items():
        if x.step("Create contact").items:                       # n8n's answer about this very lead, not a neighbour's
            assert x.step("Create contact").items[0]["id"] == f"c-{who}" and not x.step("Create contact").batch
        if x.step(UPD).state == FAILED:
            assert x.step(UPD).error.http_status == 429


def test_after_a_code_step_that_reorders_n8ns_own_links_are_wrong_and_not_followed():
    raw = json.loads((DATA / "batch_code_reorders.json").read_text(encoding="utf-8"))
    first = raw["data"]["resultData"]["runData"]["Score lead"][0]["data"]["main"][0][0]
    assert first["json"]["email"].startswith("d@") and first["pairedItem"] == {"item": 0}          # n8n says it came from a@
    assert taken_apart("batch_code_reorders")["d"].step("Score lead").items[0]["email"].startswith("d@")


def test_what_came_after_the_failure_was_wanted_and_what_a_filter_or_code_dropped_was_not():
    assert {OWN, TSK} <= taken_apart("batch_one_refused")["d"].due
    loop = taken_apart("batch_loop")
    assert {"Create contact", UPD, OWN, TSK} <= loop["d"].due and {OWN, TSK} <= loop["b"].due        # the loop had not come to d yet
    assert not taken_apart("batch_filter")["c"].due and taken_apart("batch_filter")["c"].blocked[UPD] == "Is EU"
    assert not taken_apart("batch_code_drops")["a"].due and taken_apart("batch_code_drops")["a"].blocked[UPD] == "Score lead"


def test_a_list_of_leads_inside_a_loop_is_refused_because_some_would_be_missing():
    assert "in a loop" in split(recorded("batch_loop_goes_on"), "Score lead", ("email",)).problem


def test_without_a_link_an_item_has_to_name_exactly_one_lead():
    raw = json.loads((DATA / "batch_code_drops.json").read_text(encoding="utf-8"))
    items = raw["data"]["resultData"]["runData"]["Score lead"][0]["data"]["main"][0]
    items[0]["json"]["cc"] = "c@example.com"
    leads = {x.address[0]: x for x in split(normalize(raw, "x"), "Split leads", ("email",)).leads}
    assert leads["b"].step("Score lead").state == UNKNOWN and leads["d"].step("Score lead").state == RAN


def test_a_link_to_a_lead_the_item_does_not_name_is_not_believed():
    raw = json.loads((DATA / "batch_goes_on.json").read_text(encoding="utf-8"))
    raw["data"]["resultData"]["runData"]["Create contact"][0]["data"]["main"][0][0]["json"]["owner_email"] = "d@example.com"
    leads = {x.address[0]: x for x in split(normalize(raw, "x"), "Split leads", ("email",)).leads}
    raw["data"]["resultData"]["runData"]["Create contact"][0]["data"]["main"][0][0]["json"]["properties"] = {"email": "d@example.com"}
    raw["data"]["resultData"]["runData"]["Create contact"][0]["data"]["main"][0][0]["json"].pop("owner_email")
    wrong = {x.address[0]: x for x in split(normalize(raw, "x"), "Split leads", ("email",)).leads}
    assert leads["a"].step("Create contact").state == RAN and wrong["a"].step("Create contact").state == UNKNOWN


# ---------------------------------------------------------------- looking
def test_what_worked_is_seen_in_hubspot_whatever_n8n_says_and_each_lead_has_its_own_plan(w):
    w.batch(5, fails=(2,), wrote=[1, 3])                         # n8n named lead 2. What became of 4 and 5 it did not say
    rows = w.survey()
    assert [(r.execution.position, r.object_id) for r in rows] == [(i, str(1000 + i)) for i in range(1, 6)]
    assert [r.findings[0].verification for r in rows] == [COMPLETE, INCOMPLETE, COMPLETE, INCOMPLETE, INCOMPLETE]
    assert "another lead of the batch" in rows[3].findings[0].evidence[0] and "429" in rows[1].findings[0].evidence[0]
    plans = [w.ledger.plan(n)["body"] for n in w.proposed()["plans"]]
    assert [p["record"]["id"] for p in plans] == ["1001", "1002", "1003", "1004", "1005"]
    assert [x["after"] for x in plans[3]["actions"][0]["changes"]] == ["54", "qualified"]
    assert len({a["key"] for p in plans for a in p["actions"]}) == sum(len(p["actions"]) for p in plans)


def test_five_kinds_of_leads_in_one_batch(w):
    leads = [lead(1), lead(2), lead(3, qualification_score=150), lead(4), lead(5)]
    w.batch(leads=leads, fails=(2,), at=UPD, wrote=[1], goes_on=True)
    w.hubspot.change("1004", "lead_score", "99", at=T0 + timedelta(minutes=5))       # a person was faster
    w.hubspot.contacts["1005"]["email"][0]["value"] = "someone.else@example.com"
    rows = w.survey()
    assert [state_of(r) for r in rows] == [FINE, TO_RECOVER, BAD_DATA, CONFLICT, UNSURE] and set(counts(rows).values()) == {1}


def test_a_contact_with_another_address_is_not_this_lead(w):
    w.batch(3, fails=(2,), wrote=[1, 3])
    created = w.n8n.executions["7001"]["data"]["resultData"]["runData"]["Create contact"][0]["data"]["main"][0]
    created[1]["json"]["id"], created[2]["json"]["id"] = created[2]["json"]["id"], created[1]["json"]["id"]        # as a wrong link would show it
    rows = w.survey()
    assert [r.findings[0].verification for r in rows] == [COMPLETE, UNKNOWN, UNKNOWN]
    assert all("another email address" in r.findings[0].reason and r.object_id is None for r in rows[1:])
    assert not {"1002", "1003"} & {w.ledger.plan(n)["body"]["record"]["id"] for n in (w.proposed() or {"plans": []})["plans"]}


@pytest.mark.parametrize("leads, unclear, why", [
    ([lead(1), lead(2), lead(1)], [1, 3], "more than once"), ([lead(1), lead(2), lead(3, email="LEAD1@example.com ")], [1, 3], "more than once"),
    ([lead(1), lead(2), lead(3, email="")], [3], "no email address"), ([lead(1), lead(2), {"region": "emea"}], [3], "no email address"),
])
def test_leads_that_cannot_be_told_apart_are_reported_and_left_alone(w, leads, unclear, why):
    w.batch(leads=leads, fails=(2,), wrote=[])
    rows = w.survey()
    assert [r.execution.position for r in rows if why in r.findings[0].reason] == unclear and len(rows) == 3
    batch = w.proposed()
    assert not {w.ledger.plan(n)["body"]["workflow"]["lead"] for n in batch["plans"]} & set(unclear)
    assert [x["lead"] for x in batch["others"]] == unclear
    assert not any("more than once" in o["reason"] or "no email address" in o["reason"] for o in w.ledger.operations())


def test_a_batch_larger_than_the_policy_allows_is_left_alone(w):
    w.edit("max_batch_size: 50", "max_batch_size: 3")
    w.batch(4)
    (r,) = w.survey()
    assert "4 leads" in r.findings[0].reason and "allows 3" in r.findings[0].reason and state_of(r) == UNSURE
    assert look(w, "plan")[0] == cli.EXIT_UNSURE and not w.ledger.plans()


def test_a_policy_for_one_lead_still_leaves_a_batch_to_a_person(w):
    w.edit("max_batch_size: 50", "max_batch_size: 1")
    w.batch(4)
    (r,) = w.survey()
    assert "handled several items" in r.findings[0].reason and not any(f.recoverable for f in r.findings)
    assert "max_batch_size: 1" in r.findings[0].reason                                          # which line of the policy to change


def test_one_lead_under_a_policy_for_batches_keeps_the_key_it_always_had(w):
    w.batch(1, fails=(1,))
    (r,) = w.survey()
    assert not r.execution.item and r.findings[0].recoverable
    assert r.findings[0].key == operation_key("4242", r.execution, "recover_lead_handoff", UPDATE)
    assert w.planned()["body"]["workflow"].get("item") is None


@pytest.mark.parametrize("change, bad", [("  correlation: lead.email ", "subject.correlation"), ("max_batch_size: 50", "recovery.max_batch_size")])
def test_a_policy_for_batches_names_the_address_and_a_size(w, change, bad):
    w.edit(change, "  # " if "correlation" in change else "max_batch_size: 5000")
    with pytest.raises(policies.PolicyError) as e:
        w.policy                    # noqa: B018
    assert bad in str(e.value)


# ---------------------------------------------------------------- creates: what may have happened is not done again
def test_when_the_create_failed_only_the_lead_n8n_names_gets_it_the_others_are_a_persons(w):
    w.batch(4, fails=(2,), at=TSK, wrote=[1, 3])                 # of 4 nothing is known, and HubSpot shows no task
    rows = {r.execution.position: {f.kind: f for f in r.findings}[TASK] for r in w.survey()}
    assert [rows[i].verification for i in (1, 2, 3, 4)] == [COMPLETE, INCOMPLETE, COMPLETE, UNKNOWN]
    assert "may have created" in rows[4].reason and rows[4].human_required
    batch = w.approved_batch()
    assert [w.ledger.plan(n)["body"]["record"]["id"] for n in batch["plans"]] == ["1002"] and [x["lead"] for x in batch["others"]] == [4]
    w.batches().apply(batch["id"])
    assert len(w.tasks_of(1002)) == 1 and not w.tasks_of(1004)


@pytest.mark.parametrize("error", [TIMEOUT["!error"], ERROR_503["!error"]])
def test_the_named_lead_too_is_left_alone_when_its_own_answer_was_lost(w, error):
    w.batch(3, fails=(2,), at=TSK, error=error, wrote=[1, 3])
    task = {f.kind: f for f in w.survey()[1].findings}[TASK]
    assert task.verification == UNKNOWN and not task.recoverable


def test_the_same_task_for_two_leads_of_one_execution_is_two_tasks(w):
    w.batch(3, fails=(1,), wrote=[])
    first = w.approved_batch()
    assert w.batches().apply(first["id"], limit=1)["rows"][0]["status"] == L.DONE
    w.edit("policy: recover_lead_handoff", "policy: renamed")                    # a new name, so new keys
    rows = {r.execution.position: {f.kind: f for f in r.findings}[TASK] for r in w.survey()}
    assert rows[1].verification == COMPLETE and rows[2].recoverable and rows[3].recoverable
    w.hubspot.tasks.clear()                                                     # someone deletes the first one
    rows = {r.execution.position: {f.kind: f for f in r.findings}[TASK] for r in w.survey()}
    assert not rows[1].recoverable and rows[2].recoverable


# ---------------------------------------------------------------- deciding
def test_one_yes_covers_exactly_the_plans_that_were_shown(w):
    w.batch(3, wrote=[])
    many, batch = w.batches(), w.proposed()
    code = many.code(batch)[0]
    many.engine.reject(batch["plans"][1], "Sam Sample")
    with pytest.raises(Refused, match="does not belong"):
        many.approve(batch["id"], "Sam Sample", code[:12])
    assert {p["status"] for p in many.plans(batch)} == {L.WAITING, L.REJECTED}
    assert many.approve(batch["id"], "Sam Sample", many.code(batch)[0][:12])["approved"] == [batch["plans"][0], batch["plans"][2]]
    many.apply(batch["id"])
    assert [w.whole(i) for i in (1, 2, 3)] == [True, False, True] and not [p for m, p in w.hubspot.writes if "1002" in p]


def test_nothing_is_written_for_a_batch_nobody_approved(w):
    w.batch(3, wrote=[])
    batch = w.proposed()
    assert w.batches().apply(batch["id"])["rows"] == [] and not w.hubspot.writes
    many = w.batches()
    for seen in ("", many.code(batch)[0][:1], many.code(batch)[0][:11], "0" * 12):
        with pytest.raises(Refused):
            many.approve(batch["id"], "Sam Sample", seen)
    assert {p["status"] for p in many.plans(batch)} == {L.WAITING}


def test_the_same_look_gives_the_same_batch(w):
    w.batch(3, wrote=[])
    assert w.proposed()["id"] == w.proposed()["id"] == 1 and len(w.ledger.plans()) == 3


# ---------------------------------------------------------------- applying
def test_only_what_is_missing_is_written_once_for_each_lead(w):
    w.batch(4, fails=(2, 4), wrote=[1, 3])
    before = {i: len(w.hubspot.contacts[str(i)]["lead_score"]) for i in (1001, 1003)}
    r = w.batches().apply(w.approved_batch()["id"])
    assert [x["status"] for x in r["rows"]] == [L.DONE] * 4 and not r["left"] and all(w.whole(i) for i in range(1, 5))
    assert {i: len(w.hubspot.contacts[str(i)]["lead_score"]) for i in (1001, 1003)} == before        # what had worked was not written again
    sent = len(w.hubspot.writes)
    assert w.batches().apply(1)["rows"] == [] and len(w.hubspot.writes) == sent
    assert all(state_of(x) == FINE for x in w.survey())


def test_what_a_person_changed_stops_that_lead_and_no_other(w):
    w.batch(4, wrote=[])
    batch = w.approved_batch()
    w.hubspot.change("1002", "lead_score", "7")
    r = w.batches().apply(batch["id"])
    assert [x["status"] for x in r["rows"]] == [L.DONE, L.INVALIDATED, L.DONE, L.DONE] and not r["stopped"]
    assert w.hubspot.value("1002", "lead_score") == "7" and not w.tasks_of(1002) and [w.whole(i) for i in (1, 3, 4)] == [True] * 3


@pytest.mark.parametrize("path", ["contacts/1002", "objects/tasks"])
def test_a_batch_that_was_killed_goes_on_with_the_leads_that_are_left(w, path):
    w.batch(4, wrote=[])
    batch = w.approved_batch()
    w.hubspot.faults.append(Fault("PATCH" if "contacts" in path else "POST", path, CRASH))
    with pytest.raises(Crash):
        w.batches().apply(batch["id"])
    stuck = 1002 if "contacts" in path else 1001
    states = [p["status"] for p in w.batches().plans(batch)]
    assert states.count(L.APPLYING) == 1
    later = L.Ledger(w.db, lambda: w.now)                       # a new process
    w.now += timedelta(minutes=6)
    r = w.batches(ledger=later).apply(batch["id"])
    first = next(x for x in r["rows"] if x["contact"] == str(stuck))
    assert first["results"][0]["wrote"] is False                 # only read: what was sent is not sent again
    assert [w.whole(i) for i in range(1, 5) if 1000 + i != stuck] == [True] * 3
    assert all(len(w.tasks_of(1000 + i)) <= 1 for i in range(1, 5))
    many = w.batches(ledger=later)                              # the lead it was at needs a new plan for the rest
    again = many.propose(w.policy, many.engine.survey(w.policy, "7001"))[0]
    if again:
        many.approve(again["id"], "Sam Sample", many.code(again)[0][:12])
        many.apply(again["id"])
    assert all(w.whole(i) for i in range(1, 5))


def test_a_task_whose_answer_was_lost_is_found_by_its_marker(w):
    w.batch(4, wrote=[])
    batch = w.approved_batch()
    w.hubspot.faults.append(Fault("POST", "objects/tasks", AFTER))
    r = w.batches().apply(batch["id"])
    assert r["rows"][0]["status"] == L.DONE and all(w.whole(i) for i in range(1, 5))        # found by its marker
    assert len(w.hubspot.tasks) == 4


def test_a_create_that_got_no_answer_and_is_not_found_is_never_sent_again_and_the_others_go_on(w):
    w.batch(4, wrote=[])
    batch = w.approved_batch()
    w.hubspot.faults.append(Fault("POST", "objects/tasks", BEFORE))
    r = w.batches().apply(batch["id"])
    assert [x["status"] for x in r["rows"]] == [L.UNRESOLVED] and r["left"] == 3 and r["stopped"]
    r = w.batches().apply(batch["id"])
    assert [(x["lead"], x["status"]) for x in r["rows"]] == [(2, L.DONE), (3, L.DONE), (4, L.DONE)]
    assert [len(w.tasks_of(1000 + i)) for i in range(1, 5)] == [0, 1, 1, 1] and sum(m == "POST" for m, _ in w.hubspot.writes) == 4
    assert not {f.kind: f for f in w.survey()[0].findings}[TASK].recoverable


@pytest.mark.parametrize("status, times", [(403, 1), (401, 1), (429, 9)])
def test_a_refusal_that_is_not_about_the_lead_stops_the_batch_at_once(w, status, times):
    w.batch(6, wrote=[])
    batch = w.approved_batch()
    w.hubspot.faults.append(Fault("PATCH", "contacts", status, times=times))
    r = w.batches().apply(batch["id"])
    assert len(r["rows"]) == 1 and r["stopped"] and r["left"] == 5 and not w.hubspot.tasks
    w.hubspot.faults.clear()
    r = w.batches().apply(batch["id"])                          # the key was repaired: on with the others, still under the same yes
    assert [x["status"] for x in r["rows"]] == [L.DONE] * 5 and not r["stopped"]


def test_three_leads_in_a_row_that_fail_stop_the_batch(w):
    w.batch(6, wrote=[])
    batch = w.approved_batch()
    w.hubspot.faults.append(Fault("PATCH", "contacts", 400, times=99))
    r = w.batches().apply(batch["id"])
    assert len(r["rows"]) == 3 and "in a row" in r["stopped"] and r["left"] == 3


def test_a_limit_starts_that_many_leads_and_the_next_run_goes_on(w):
    w.batch(5, wrote=[])
    batch = w.approved_batch()
    assert [x["lead"] for x in w.batches().apply(batch["id"], limit=2)["rows"]] == [1, 2]
    r = w.batches().apply(batch["id"])
    assert [x["lead"] for x in r["rows"]] == [3, 4, 5] and all(w.whole(i) for i in range(1, 6))


def test_an_approval_that_ends_half_way_ends_for_the_leads_that_are_left(w):
    w.batch(3, wrote=[])
    batch = w.approved_batch()
    w.batches().apply(batch["id"], limit=1)
    w.now += timedelta(minutes=31)
    r = w.batches().apply(batch["id"])
    assert [x["status"] for x in r["rows"]] == [L.EXPIRED] * 2 and len(w.hubspot.tasks) == 1
    assert state_of(w.survey()[1]) == TO_RECOVER                 # and can be planned again


def test_two_workers_on_one_batch_write_every_lead_once(w):
    w.batch(8, wrote=[])
    batch, out = w.approved_batch(), []
    ledgers = [L.Ledger(w.db, lambda: w.now) for _ in range(3)]
    start = threading.Barrier(3)

    def work(ledger):
        many = w.batches(ledger=ledger)
        start.wait()
        for _ in range(3):                                      # one that met the other goes round again
            out.append(many.apply(batch["id"]))
    threads = [threading.Thread(target=work, args=(x,)) for x in ledgers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert all(w.whole(i) for i in range(1, 9)) and len(w.hubspot.tasks) == 8
    attempts = w.ledger._c.execute("select op_key, count(*) from recovery_attempts group by op_key").fetchall()
    assert len(attempts) == 24 and {n for _, n in attempts} == {1}


def test_a_lead_another_worker_holds_is_passed_over(w):
    w.batch(3, wrote=[])
    batch = w.approved_batch()
    with w.ledger.claim("hubspot/4242/contact/1002", 9999):
        r = w.batches().apply(batch["id"])
    assert [x["status"] for x in r["rows"]] == [L.DONE, L.APPROVED, L.DONE] and r["left"] == 1 and not r["stopped"]
    assert [x["lead"] for x in w.batches().apply(batch["id"])["rows"]] == [2]


def test_a_new_run_about_one_lead_stops_only_that_one_also_while_the_batch_is_applied(w):
    w.batch(4, wrote=[])
    batch = w.approved_batch()

    def later():
        w.batch(leads=[lead(3, qualification_score=99), lead(9)], eid="7002", fails=(1, 2), started=w.now + timedelta(seconds=1), wrote=[])
        w.now += timedelta(seconds=11)                          # the list of runs is read again after ten seconds
    many = w.batches()
    engine = many.engine
    real = engine.apply
    engine.apply = lambda n: (later() if n == batch["plans"][1] else None, real(n))[1]
    r = many.apply(batch["id"])
    assert [x["status"] for x in r["rows"]] == [L.DONE, L.DONE, L.INVALIDATED, L.DONE] and "7002" in r["rows"][2]["why"]


def test_a_later_batch_whose_leads_are_not_all_known_stops_every_lead(w):
    w.batch(3, wrote=[])
    w.batch(leads=[lead(9), {"region": "emea"}], eid="7002", fails=(), started=T0 + timedelta(minutes=1), wrote=[])
    assert not any(f.recoverable for r in w.survey() for f in r.findings)
    assert "not every item" in w.survey()[0].findings[0].reason


# ---------------------------------------------------------------- n8n's own retry
def test_a_retry_of_a_batch_is_the_same_operation_for_each_lead(w):
    w.batch(4, wrote=[1])
    first = {r.execution.item: r.findings[0].key for r in w.survey()}
    w.batch(4, eid="7005", started=T0 + timedelta(minutes=2), retryOf="7001", wrote=[])
    second = w.survey("7005")
    assert {r.execution.item: r.findings[0].key for r in second} == first and all(r.execution.earlier[0].item == r.execution.item for r in second)
    assert "later and about the same contact" in w.survey()[1].findings[0].reason
    many = w.batches()
    batch = many.propose(w.policy, second)[0]
    many.approve(batch["id"], "Sam Sample", many.code(batch)[0][:12])
    many.apply(batch["id"])
    assert all(w.whole(i) for i in range(1, 5))


@pytest.mark.parametrize("change", ["", "no detail", "no address"])
def test_a_retry_that_fails_earlier_does_not_forget_what_the_first_run_may_have_created(w, change):
    first = w.batch(leads=[lead(1), lead(2), {**lead(3), **({"email": ""} if change == "no address" else {})}], fails=(2,), at=TSK, wrote=[1])
    if change == "no detail":
        first["data"] = None
    w.batch(3, eid="7005", fails=(2,), at=UPD, started=T0 + timedelta(minutes=2), retryOf="7001", wrote=[])
    tasks = {r.execution.position: f for r in w.survey("7005") for f in r.findings if f.kind == TASK}
    assert not tasks[3].recoverable and tasks[3].verification == UNKNOWN
    assert not change or not tasks[3].changes


def test_another_retry_of_the_same_run_counts_too(w):
    """It comes from the list of executions, whose records are otherwise not kept."""
    later = lambda n: {"started": T0 + timedelta(minutes=n), "retryOf": "7001"}     # noqa: E731
    w.batch(3, fails=(1,), at=UPD, wrote=[])
    w.batch(3, eid="7004", fails=(2,), at=TSK, wrote=[1], **later(1))
    w.batch(3, eid="7005", fails=(2,), at=UPD, wrote=[], **later(2))
    tasks = {r.execution.position: f for r in w.survey("7005") for f in r.findings if f.kind == TASK}
    assert tasks[3].verification == UNKNOWN and not tasks[3].recoverable
    listed = w.engine(writes=False).source.executions("lead_qualification", T0 - timedelta(hours=1), 50).executions
    assert {e.id: bool(e.raw) for e in listed} == {"7001": False, "7004": True, "7005": True}


def test_a_retry_inherits_what_the_first_run_may_have_created_lead_by_lead(w):
    w.batch(3, fails=(2,), at=TSK, wrote=[1])                    # lead 3's task may be on its way
    w.batch(3, eid="7005", fails=(2,), at=TSK, started=T0 + timedelta(minutes=2), retryOf="7001", wrote=[])
    rows = {r.execution.position: {f.kind: f for f in r.findings}[TASK] for r in w.survey("7005")}
    assert (rows[2].recoverable, rows[3].recoverable, rows[1].verification) == (True, False, COMPLETE)


# ---------------------------------------------------------------- lemlist and Slack
@pytest.fixture
def slack(tmp_path):
    w = BatchWorld(tmp_path, "slack-message.yaml")
    return w


def test_a_batch_tells_people_about_each_lead_once(slack):
    w = slack
    step = w.policy.message.step
    e = w.batch(3, wrote=[])
    rename = json.loads(json.dumps(e).replace(TSK, step)) if step not in str(e) else e
    w.n8n.executions["7001"] = rename
    rows = w.survey()
    todo = [r for r in rows if any(f.kind == MESSAGE and f.recoverable for f in r.findings)]
    assert len(todo) == 3
    w.batches().apply(w.approved_batch()["id"])
    texts = [m["text"] for m in w.slack.channels["C0123456789"]] if isinstance(w.slack.channels, dict) else []
    assert len(w.slack.writes) == 3 and all(sum(f"lead{i}@example.com" in t for t in texts) == 1 for i in (1, 2, 3))


def test_a_batch_adds_each_lead_to_the_campaign_once(tmp_path):
    w = BatchWorld(tmp_path, "lemlist-enrollment.yaml")
    step = w.policy.enrollment.step
    e = w.batch(3, wrote=[])
    w.n8n.executions["7001"] = json.loads(json.dumps(e).replace(TSK, step))
    assert sum(any(f.kind == ENROLL and f.recoverable for f in r.findings) for r in w.survey()) == 3
    r = w.batches().apply(w.approved_batch()["id"])
    assert [x["status"] for x in r["rows"]] == [L.DONE] * 3 and len(w.lemlist.writes) == 3
    assert w.batches().apply(1)["rows"] == []


# ---------------------------------------------------------------- many leads. Simulated, so this says nothing about a real service
def test_a_large_batch_keeps_its_leads_apart(w):
    """70 in 100 complete, 20 not, 8 with bad data, 2 uncertain. DEXRAFLOW_LOAD_LEADS=1000 runs it with a thousand."""
    n = int(os.environ.get("DEXRAFLOW_LOAD_LEADS", "100"))
    w.edit("max_batch_size: 50", "max_batch_size: 1000")
    kind = {i: "todo" if i % 10 in (3, 7) else "bad" if i % 25 in (1, 6) else "lost" if i % 50 == 9 else "fine" for i in range(1, n + 1)}
    w.batch(leads=[lead(i, **({"qualification_score": 150} if kind[i] == "bad" else {})) for i in kind], goes_on=True,
            fails=tuple(i for i in kind if kind[i] in ("todo", "bad")), wrote=[i for i in kind if kind[i] in ("fine", "lost")])
    for i in kind:
        if kind[i] == "lost":
            w.hubspot.contacts[str(1000 + i)]["email"][0]["value"] = "someone.else@example.com"
    expected = {FINE: "fine", TO_RECOVER: "todo", BAD_DATA: "bad", CONFLICT: "", UNSURE: "lost"}
    rows = w.survey()
    assert counts(rows) == {s: list(kind.values()).count(k) for s, k in expected.items()} and counts(rows)[FINE] == n * 7 // 10
    before, written = json.dumps(w.hubspot.contacts, default=str), len(w.hubspot.writes)
    batch = w.approved_batch()
    assert json.dumps(w.hubspot.contacts, default=str) == before
    r = w.batches().apply(batch["id"])
    todo = [str(1000 + i) for i in kind if kind[i] == "todo"]
    assert [x["contact"] for x in r["rows"]] == todo and {x["status"] for x in r["rows"]} == {L.DONE}
    assert [p.rsplit("/", 1)[1] for _, p in w.hubspot.writes[written:]] == todo          # one write for each, and none for the others
    assert all(w.whole(i) for i in kind if kind[i] in ("todo", "fine"))
    assert counts(w.survey())[FINE] == n * 9 // 10


# ---------------------------------------------------------------- the command line
def test_the_whole_way_on_the_command_line(w):
    w.batch(4, wrote=[1, 3], goes_on=True)
    code, said = look(w, "inspect")
    assert code == cli.EXIT_FOUND and "handled 4 leads: 2 complete, 2 can be recovered" in said and "Lead 2, contact 1002" in said and "Lead 1," not in said
    code, said = look(w, "plan")
    assert code == 0 and "RB-1: plans for 2 of 4 leads" in said and 'lead_score: empty -> "52"' in said and "approve RB-1" in said
    assert run(w, "approve", "RB-1", say="no")[0] == 1 and not w.hubspot.writes
    assert run(w, "apply", "RB-1")[0] == cli.EXIT_FOUND and not w.hubspot.writes         # they wait for a decision
    assert "2 plans approved" in run(w, "approve", "RB-1")[1]
    code, said = run(w, "apply", "RB-1", "--dry-run")
    assert code == 0 and "2 of 2 open plans would be applied" in said and "looked at" not in said and not w.hubspot.writes
    code, said = run(w, "apply", "RB-1", "--dry-run", "--max-leads", "1")
    assert code == 0 and "1 of 1 open plan would be applied, and 1 more was not looked at, because of --max-leads 1" in said
    assert [json.loads(run(w, "apply", "RB-1", "--dry-run", "--json", *more)[1])["not_looked_at"] for more in ((), ("--max-leads", "1"))] == [0, 1]
    code, said = run(w, "apply", "RB-1", "--max-leads", "1")
    assert code == cli.EXIT_FOUND and "the limit of 1" in said and "go on with the 1 lead left" in said
    assert "RB-1  1 approved" in run(w, "status")[1]
    code, said = run(w, "apply", "rb-1")
    assert code == 0 and "RB-1: 2 recovered." in said and w.whole(2) and w.whole(4)
    assert look(w, "plan")[0] == 0 and "Nothing to recover" in look(w, "plan")[1]


def test_the_batch_as_json(w):
    w.batch(3, wrote=[])
    found = json.loads(look(w, "inspect", "--json")[1])
    assert found["leads"] == 3 and found["counts"]["recoverable"] == 3 and [x["lead"] for x in found["records"]] == [1, 2, 3]
    made = json.loads(look(w, "plan", "--json")[1])
    assert made["batch"]["id"] == 1 and len(made["plans"]) == 3 and "@example.com" not in json.dumps(made["batch"])
    assert json.loads(run(w, "approve", "RB-1", "--confirm", made["batch"]["code"][:12], "--json")[1])["approved"] == ["RP-1001", "RP-1002", "RP-1003"]
    assert json.loads(run(w, "apply", "RB-1", "--json", "--max-leads", "2")[1])["progress"] == {"approved": 1, "recovered": 2}
    assert json.loads(run(w, "cancel", "RB-1", "--json")[1])["cancelled"] == ["RP-1003"]
    assert json.loads(run(w, "show", "RB-1", "--json")[1])["progress"] == {"recovered": 2, "cancelled": 1}


@pytest.mark.parametrize("words, why", [(("show", "RB-9"), "no batch RB-9"), (("apply", "RP-1001", "--max-leads", "2"), "for `apply` with a batch"), (("apply", "RB-1", "--max-leads", "0"), "at least 1")])
def test_a_wrong_batch_or_limit_is_said(w, words, why):
    with pytest.raises(DexraflowError, match=why):
        run(w, *words)


def test_a_batch_that_stops_says_so_and_ends_with_an_error(w):
    w.batch(5, wrote=[])
    w.approved_batch()
    w.hubspot.faults.append(Fault("PATCH", "contacts", 403))
    code, said = run(w, "apply", "RB-1")
    assert code == 1 and "Stopped early" in said and "4 leads left" in said


def test_detect_counts_a_batch_as_one_execution_and_one_failure(w):
    for k in range(3):
        w.batch(4, eid=str(7001 + k), leads=[lead(i + 10 * k) for i in range(1, 5)], error=ERROR_401["!error"], started=T0 + timedelta(minutes=k), wrote=[])
    code, said = run(w, "detect", "--policy", w.path)
    assert "3 executions looked at" in said and "3 not confirmed complete" in said and "Execution 7001, lead 2 of 4, contact" in said
    found, _ = w.engine(writes=False).detect(w.policy, 24, 50)
    problems = alerts.recurring(found, w.ledger, set(), 3, T0 - timedelta(hours=1))
    assert [(p.step, p.cause, len(p.runs)) for p in problems] == [(UPD, c.AUTHENTICATION, 3)]


def test_no_address_is_kept_and_a_purge_takes_the_reasons_too(w):
    w.batch(leads=[lead(1), lead(2), lead(3), {"region": "emea"}], wrote=[])
    w.batches().apply(w.approved_batch()["id"])
    dump = lambda: "\n".join(str(r) for t in ("operations", "plans", "events", "batches", "attempts") for r in w.ledger._c.execute(f"select * from recovery_{t}"))     # noqa: E731
    assert "@example.com" not in dump() and "no email address" in dump()
    w.now += timedelta(days=100)
    w.ledger.purge(90)
    assert "no email address" not in dump()
    code, said = run(w, "show", "RB-1")
    assert code == 0 and "removed by `recovery purge`" in said
    assert not any(f.verification == CONFLICTED for r in w.survey()[:3] for f in r.findings) and not w.proposed()


# ---------------------------------------------------------------- what the person who approves has to be told
def test_the_steps_that_stay_undone_are_named_for_a_batch_as_for_one_lead(tmp_path):
    w = BatchWorld(tmp_path, "qualification.yaml")
    w.batch(3, fails=(2, 3), wrote=[1])
    owner, task = "n8n step Assign owner: did not run, or not to its end, and the policy does not cover it", "n8n step Create follow-up task: did not run"
    said = look(w, "plan")[1]
    assert "Not fixed by these plans" in said and f"{owner} (leads 2, 3)." in said and task in said
    said = run(w, "approve", "RB-1")[1]
    assert f"{owner} (leads 2, 3)." in said and task in said
    assert f"{owner} (leads 1, 2, 3)." in look(w, "inspect")[1]
    assert run(w, "apply", "RB-1")[0] == 0
    code, said = look(w, "inspect")
    assert code == 0 and "3 complete" in said and owner in said and task in said        # what the policy covers is done, these are not


def test_a_batch_without_undone_steps_says_nothing_about_them(w):
    w.batch(3, wrote=[])
    assert "does not cover it" not in look(w, "plan")[1] + look(w, "inspect")[1]


@pytest.mark.parametrize("status, words", [("canceled", "stopped by hand before it ended"), ("crashed", "cut off by a crash of n8n"), ("error", None)])
def test_the_approver_is_told_how_the_execution_of_a_batch_ended(w, status, words):
    w.batch(3, wrote=[], status=status)
    for said in (look(w, "plan")[1], run(w, "approve", "RB-1")[1], run(w, "show", "RB-1")[1]):
        assert f"n8n execution 7001, which was {words}" in said if words else "which was" not in said


def test_leads_whose_data_is_fine_are_not_called_invalid_when_a_step_failed(w):
    w.batch(3, at="Create contact", wrote=[])
    assert counts(w.survey()) == {"complete": 0, "recoverable": 0, "invalid_data": 0, "conflict": 0, "unknown": 3}
    said = look(w, "inspect")[1]
    assert "3 not known" in said and "'Create contact', which holds contact.id, did not finish" in said and "invalid" not in said


def test_a_conflict_without_a_contact_is_called_one_and_says_its_cause(tmp_path):
    w = BatchWorld(tmp_path)
    w.batch(3, wrote=[])
    w.hubspot.answer, real = (lambda method, path, kw: FakeResponse(403, {"category": "MISSING_SCOPES"}) if "/contacts/" in path else real(method, path, kw)), w.hubspot.answer
    assert "cause: insufficient permissions" in look(w, "inspect")[1]
    results = w.survey()
    for f in results[1].findings:
        f.verification, f.reason, f.failure_class = CONFLICTED, "more than one contact has this id", c.DUPLICATE
    results[1].object_id = None
    lines = []
    cli._batch_found(results, lines.append)
    said = "\n".join(lines)
    assert "CONFLICT  more than one contact has this id." in said and "1 in conflict" in said


def test_the_hint_to_leave_a_lead_out_names_a_plan_that_can_be_rejected(w):
    w.batch(3, wrote=[])
    look(w, "plan")
    run(w, "reject", "RP-1002")
    assert run(w, "approve", "RB-1")[0] == 0
    said = look(w, "plan")[1]
    assert "reject RP-1004)" in said
    assert run(w, "reject", "RP-1004")[0] == 0
