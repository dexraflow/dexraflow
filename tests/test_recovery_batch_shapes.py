"""Batches that are easy to get wrong: other shapes of workflow, one contact behind two leads, and what goes wrong while a batch is applied."""
import json
import threading
import time
from datetime import timedelta

import pytest
from batch_world import REFUSED, STEPS, BatchWorld, Flow, lead
from recovery_world import ERROR_401, T0, TIMEOUT
from test_recovery_batches import look, run

from dexraflow.recovery import alerts, cli
from dexraflow.recovery import ledger as L
from dexraflow.recovery.batch import FINE, TO_RECOVER, UNSURE, state_of
from dexraflow.recovery.items import addresses, split
from dexraflow.recovery.model import COMPLETE, CONFLICTED, MESSAGE, REPORTED_SUCCESS, TASK, UNKNOWN, UPDATE
from dexraflow.recovery.n8n import normalize
from dexraflow.testing.recovery_sim import AFTER, BEFORE, CRASH, Crash, FakeResponse, Fault

NEW, UPD, OWN, TSK = STEPS
FOUR = [lead(i) for i in range(1, 5)]
IDS = [{"id": str(1000 + i)} for i in range(1, 5)]
M = lambda n: timedelta(minutes=n)     # noqa: E731


@pytest.fixture
def w(tmp_path):
    return BatchWorld(tmp_path)


def tasks(rows):
    return {r.execution.position: f for r in rows for f in r.findings if f.kind == TASK}


def heal(w):
    batch = w.proposed()
    if batch:
        w.approved_batch()
        w.batches().apply(batch["id"])
    return batch


def values(w, field="lead_score", n=4):
    return [w.hubspot.value(str(1000 + i), field) for i in range(1, n + 1)]


def rename(w, eid, old, new):
    w.n8n.executions[eid] = json.loads(json.dumps(w.n8n.executions[eid]).replace(old, new))


# ---------------------------------------------------------------- which item is whose
def beside(*more):
    """Get leads -> Split leads -> ..., with room for a second branch that starts at Get leads."""
    f = Flow(("Webhook", "webhook"), ("Get leads", "splitOut"), ("Split leads", "set"), *more, *((s, "httpRequest") for s in STEPS))
    f.link("Webhook", "Get leads", "Split leads", NEW)
    return f.ran("Webhook", [{}]).ran("Get leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4)


def test_what_a_branch_beside_the_list_found_for_one_lead_is_not_given_to_the_others(w):
    f = beside(("Needs score", "filter"), ("Score lead", "httpRequest")).link("Get leads", "Needs score", "Score lead").link(NEW, UPD, OWN, TSK)
    f.ran("Needs score", [FOUR[1]], "Get leads", pairs=[{"item": 1}]).ran("Score lead", [{"qualification_score": 99, "status": "qualified", "region": "amer"}], "Needs score")
    f.ran("Split leads", FOUR, "Get leads").ran(NEW, IDS, "Split leads").fails(UPD, NEW, 0).into(w)
    assert {f.verification for r in w.survey() for f in r.findings if f.kind == UPDATE} == {UNKNOWN}
    heal(w)
    assert not any(values(w)) and not any(values(w, "hubspot_owner_id"))        # not even for lead 2: n8n does not link the two branches


def test_an_error_beside_the_list_counts_only_for_the_lead_it_is_about(w):
    w.edit("source: Score lead", "source: Split leads")
    f = beside().link("Get leads", TSK).link(NEW, UPD, OWN)
    f.ran("Split leads", FOUR, "Get leads").ran(NEW, IDS, "Split leads").ran(UPD, IDS, NEW).ran(OWN, IDS, UPD).fails(TSK, "Get leads", 2).into(w)
    assert not any(t.recoverable for t in tasks(w.survey()).values())          # the requests of the other three were sent


def test_a_step_that_already_ran_for_a_lead_on_another_way_is_not_done_again(w):
    w.edit("source: Score lead", "source: Split leads")
    f = beside(("VIP", "filter")).link("Get leads", "VIP", TSK).link(NEW, UPD, OWN, TSK)
    f.ran("VIP", [FOUR[1]], "Get leads", pairs=[{"item": 1}]).ran(TSK, [{"id": "t9"}], "VIP")
    f.ran("Split leads", FOUR, "Get leads").ran(NEW, IDS, "Split leads").fails(UPD, NEW, 0).into(w)
    assert not tasks(w.survey())[2].recoverable
    heal(w)
    assert not w.tasks_of(1002) and values(w)[1] == "52"


def line(kinds=(), after=None, **settings):
    """Webhook -> Split leads -> Create contact -> Score lead -> Update -> Assign owner -> (after) -> task"""
    names = [("Webhook", "webhook"), ("Split leads", "splitOut"), (NEW, "httpRequest"), ("Score lead", "set"), (UPD, "httpRequest"), (OWN, "httpRequest"), *(after or ()), (TSK, "httpRequest")]
    f = Flow(*((n, dict(kinds).get(n, k)) for n, k in names), **settings).link(*(n for n, _ in names))
    return f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads")


@pytest.mark.parametrize("named, own", [({0: 2}, False), ({0: 2, 1: 1}, False), ({0: 2}, True)])
def test_after_a_code_step_another_persons_address_does_not_place_an_item(w, named, own):
    """The score of lead 1 with `referred_by: lead2` is not lead 2's score."""
    out = [{"qualification_score": 51 + i, "status": "qualified", "region": "emea", **({"email": f"lead{i + 1}@example.com"} if own else {}),
            **({"referred_by": f"lead{named[i]}@example.com"} if i in named else {})} for i in range(4)]
    line({"Score lead": "code"}).ran("Score lead", out, NEW).fails(UPD, "Score lead", 3).into(w)
    heal(w)
    assert all(v in (None, "", str(51 + i)) for i, v in enumerate(values(w))) and not values(w)[0]


def loop(rounds, size, body="set", said=None, stop=True, n=4):
    f = Flow(("Webhook", "webhook"), ("Get leads", "splitOut"), ("Loop", "splitInBatches"), ("Split leads", "set"), ("Tell", body), (NEW, "httpRequest"), (UPD, "httpRequest"))
    f.link("Webhook", "Get leads", "Loop").link("Loop", "Split leads", output=1).link("Split leads", "Tell", NEW, UPD, "Loop")
    leads = [lead(i) for i in range(1, n + 1)]
    f.ran("Webhook", [{}]).ran("Get leads", leads, "Webhook", pairs=[{"item": 0}] * n)
    for r in range(rounds):
        mine = range(r * size, min(n, (r + 1) * size))
        f.ran("Loop", [leads[i] for i in mine], "Get leads" if r == 0 else UPD, run=max(0, r - 1), on=1, pairs=[{"item": i, "sourceOverwrite": {"previousNode": "Get leads"}} for i in mine])
        f.ran("Split leads", [leads[i] for i in mine], "Loop", r, 1)
        f.ran("Tell", [said or leads[i] for i in mine], "Split leads", r, pairs="none" if said else None)
        f.ran(NEW, [{"id": str(1001 + i)} for i in mine], "Tell", r)
        if stop and r == rounds - 1:
            f.fails(UPD, NEW, 0, r)
        else:
            f.ran(UPD, [{"id": str(1001 + i)} for i in mine], NEW, r)
    return f


@pytest.mark.parametrize("rounds", [1, 2])
def test_a_list_of_leads_in_a_loop_is_refused_in_the_first_round_too(rounds):
    e = normalize(loop(rounds, 2).raw(), "n8n.example.com")
    out = split(e, "Split leads", ("email",))
    assert "is in a loop" in out.problem and not out.leads and addresses(e, "Split leads", ("email",)) is None
    assert addresses(e, "Get leads", ("email",)) == [x["email"] for x in FOUR] and len(split(e, "Get leads", ("email",)).leads) == 4


def test_a_step_that_was_given_one_lead_can_only_be_about_that_one():
    """A Gmail or Sheets step answers without the address. That stays quick with many leads."""
    n, began = 300, time.perf_counter()
    out = split(normalize(loop(n, 1, "gmail", {"sent": True}, n=n).raw(), "n8n.example.com"), "Get leads", ("email",))
    assert [x.step("Tell").state for x in out.leads] == [REPORTED_SUCCESS] * n and time.perf_counter() - began < 5


@pytest.mark.parametrize("after, settings", [((), {"Create_follow_up_task": {"executeOnce": True}}), ((("All", "aggregate"),), {}), ((("All", "summarize"),), {})])
def test_what_the_workflow_does_once_for_all_leads_is_not_done_for_each(w, after, settings):
    line(after=after, **settings).ran("Score lead", FOUR, NEW).fails(UPD, "Score lead", 3).into(w)
    found = tasks(w.survey())
    assert all(f.verification == UNKNOWN and "once for all leads" in f.reason for f in found.values()) and len(found) == 4
    heal(w)
    assert not w.hubspot.tasks and values(w) == ["51", "52", "53", "54"]


def test_an_execute_once_step_that_ran_says_nothing_about_the_leads_it_did_not_take(w):
    f = line(Create_follow_up_task={"executeOnce": True}).ran("Score lead", FOUR, NEW).ran(UPD, IDS, "Score lead").ran(OWN, IDS, UPD).ran(TSK, [{"id": "t1"}], OWN)
    out = split(normalize(f.raw(), "n8n.example.com"), "Split leads", ("email",))
    assert [x.step(TSK).state for x in out.leads] == [UNKNOWN] * 4


def test_always_output_data_does_not_promise_a_result_for_each_lead(w):
    f = line(after=(("Find company", "httpRequest"),), Find_company={"alwaysOutputData": True, "parameters": {"method": "GET"}})
    f.ran("Score lead", FOUR, NEW).ran(UPD, IDS, "Score lead").ran(OWN, IDS, UPD).fails("Find company", OWN, 0).into(w)
    assert not any(f.recoverable for f in tasks(w.survey()).values())


def test_a_step_that_ended_the_execution_on_purpose_ended_it_for_every_lead(w):
    f = line(after=(("Stop", "stopAndError"),)).ran("Score lead", FOUR, NEW).ran(UPD, IDS, "Score lead").ran(OWN, IDS, UPD).fails("Stop", OWN, 0, error={"message": "enough"}).into(w)
    found = tasks(w.survey())
    assert len(found) == 4 and all(not x.recoverable and "'Stop' ended the execution" in x.reason for x in found.values()) and f


def test_one_lead_and_a_loop_that_failed_are_judged_as_before_when_the_policy_is_for_one(w):
    """max_batch_size 1: what is behind a loop node that itself failed stays a person's."""
    w.edit("max_batch_size: 50", "max_batch_size: 1")
    w.edit("lead: Split leads", "lead: Webhook")
    order = [("Webhook", "webhook"), ("Score lead", "set"), (NEW, "httpRequest"), ("Loop", "splitInBatches"), *((s, "httpRequest") for s in STEPS[1:])]
    f = Flow(*order).link("Webhook", "Score lead", NEW, "Loop").link("Loop", UPD, output=1).link(UPD, OWN, TSK, "Loop")
    f.ran("Webhook", [FOUR[0]]).ran("Score lead", [FOUR[0]], "Webhook").ran(NEW, [IDS[0]], "Score lead").ran("Loop", None, NEW, executionStatus="error", error={"message": "boom"}).into(w)
    rows = w.survey()
    assert len(rows) == 1 and [x.verification for x in rows[0].findings] == [UNKNOWN] * 3 and not w.proposed()


# ---------------------------------------------------------------- the same contact, or the same words, twice
@pytest.mark.parametrize("others", [[], [lead(7)]])
def test_a_later_run_about_the_contact_under_another_address_wins(w, others):
    w.batch(2, fails=(1,), wrote=[])
    w.batch(leads=[lead(2, qualification_score=99), *others], eid="7002", fails=(1,), started=T0 + M(5), wrote=[])
    rename(w, "7002", "lead2@example.com", "second@example.com")
    one, two = (r.findings[0] for r in w.survey())
    assert one.recoverable and two.verification == CONFLICTED and "7002" in two.reason
    heal(w)
    assert values(w, n=2)[0] == "51" and values(w, n=2)[1] in (None, "")


def test_two_leads_of_one_batch_that_lead_to_one_contact_are_a_persons(w):
    e = w.batch(3, wrote=[])
    e["data"]["resultData"]["runData"][NEW][0]["data"]["main"][0][1]["json"]["id"] = "1001"
    rows = w.survey()
    assert [state_of(r) for r in rows] == [UNSURE, UNSURE, TO_RECOVER] and "same contact" in rows[0].findings[0].reason
    heal(w)
    assert values(w, n=3)[0] in (None, "") and w.whole(3)


def test_a_message_that_fits_two_leads_is_not_counted_for_either(tmp_path):
    w = BatchWorld(tmp_path, "slack-message.yaml")
    w.edit("about: lead.email", "about: lead.company")
    w.batch(leads=[lead(1, company="Acme"), lead(2, company=" ACME"), lead(3, company="Other")], wrote=[])
    rename(w, "7001", TSK, w.policy.message.step)
    found = {r.execution.position: f for r in w.survey() for f in r.findings if f.kind == MESSAGE}
    assert [found[i].recoverable for i in (1, 2, 3)] == [False, False, True] and "message.about" in found[1].reason
    heal(w)
    assert len(w.slack.writes) == 1 and values(w, n=3) == ["51", "52", "53"]


@pytest.mark.parametrize("size", [50, 1])
def test_a_retry_with_one_lead_does_not_forget_what_the_batch_may_have_created(w, size):
    w.edit("max_batch_size: 50", f"max_batch_size: {size}")
    w.batch(3, fails=(2,), at=TSK, wrote=[1])
    w.batch(leads=[lead(3)], eid="7005", fails=(1,), at=TSK, started=T0 + M(2), retryOf="7001", wrote=[])
    assert not tasks(w.survey("7005"))[0 if 0 in tasks(w.survey("7005")) else 1].recoverable


@pytest.mark.parametrize("error", [REFUSED, TIMEOUT["!error"]])
def test_an_earlier_batch_that_may_have_added_the_lead_is_named(tmp_path, error):
    w = BatchWorld(tmp_path, "lemlist-enrollment.yaml")
    step = w.policy.enrollment.step
    w.batch(3, eid="6001", fails=(1,), at=TSK, error=error, wrote=[2, 3], started=T0 - timedelta(days=2))
    w.batch(leads=[lead(3), lead(4)], fails=(1,), wrote=[])
    for eid in ("6001", "7001"):
        rename(w, eid, TSK, step)
    assert any("execution 6001 may have added this lead" in x for x in w.survey()[0].findings[-1].evidence)


def test_a_run_with_one_lead_is_told_from_a_later_batch(w):
    w.batch(leads=[lead(1)], fails=(1,), wrote=[])
    w.batch(leads=[lead(8), lead(9)], eid="7002", fails=(1,), started=T0 + M(5), wrote=[])
    assert w.survey()[0].findings[0].recoverable
    w.batch(leads=[lead(8), lead(1)], eid="7003", fails=(1,), at=NEW, started=T0 + M(6), wrote=[])            # it did not get as far as the contact
    assert w.survey()[0].findings[0].verification == CONFLICTED


# ---------------------------------------------------------------- while it is applied
def approved(w, n, **more):
    w.batch(n, wrote=[], **more)
    return w.approved_batch(more.get("eid", "7001"))


def standing(w, batch):
    return [p["status"] for p in w.batches().plans(batch)]


def test_a_lead_that_n8n_shows_no_more_stops_none_of_the_others(w):
    batch = approved(w, 3)
    w.batch(leads=[lead(1), lead(3)], fails=(1,), wrote=[])
    r = w.batches().apply(batch["id"])
    assert standing(w, batch) == [L.DONE, L.APPROVED, L.DONE] and "does not show this lead any more" in r["rows"][1]["why"]


def test_n8n_is_asked_again_for_the_next_lead_when_it_did_not_answer(w):
    w.batch(6, wrote=[])
    batch = approved(w, 6, eid="7005", started=T0 + M(2), retryOf="7001")
    real, left = w.n8n.request, [2]

    def request(method, url, **more):
        if url.endswith("/executions") and left[0]:
            left[0] -= 1
            return FakeResponse(400, {"message": "x"})
        return real(method, url, **more)
    w.n8n.request = request
    r = w.batches().apply(batch["id"])
    assert not r["stopped"].startswith("3 leads") and standing(w, batch).count(L.DONE) >= 4
    w.batches().apply(batch["id"])
    assert standing(w, batch) == [L.DONE] * 6


def test_cancelling_while_a_worker_goes_on_cancels_every_lead_not_started(w):
    batch = approved(w, 6)
    worker, person = w.batches(ledger=L.Ledger(w.db, lambda: w.now)), w.batches(ledger=L.Ledger(w.db, lambda: w.now))
    there, go, real, read = threading.Event(), threading.Event(), w.hubspot.request, person.plans

    def request(method, url, **more):
        if method == "PATCH" and "1003" in url and not go.is_set():
            there.set()
            go.wait(10)
        return real(method, url, **more)
    w.hubspot.request = request
    t = threading.Thread(target=lambda: worker.apply(batch["id"]))

    def plans(b):                   # leads 1 to 3 are started after their state was read and before they are closed
        rows = read(b)
        if not there.is_set():
            t.start()
            assert there.wait(10)
        return rows
    person.plans = plans
    closed = person.close(batch["id"], "Sam Sample", cancel=True)
    go.set()
    t.join()
    assert closed == batch["plans"][3:] and standing(w, batch) == [L.DONE] * 3 + [L.CANCELLED] * 3 and not w.tasks_of(1004)


def test_a_lead_that_was_interrupted_is_not_closed_with_the_batch(w):
    batch = approved(w, 3)
    w.hubspot.faults.append(Fault("POST", "objects/tasks", CRASH))
    with pytest.raises(Crash):
        w.batches().apply(batch["id"])
    code, said = run(w, "cancel", "RB-1")
    assert code == 0 and "2 plans cancelled" in said and "1 plan was started before" in said and standing(w, batch) == [L.APPLYING, L.CANCELLED, L.CANCELLED]


def test_leads_that_cannot_be_confirmed_do_not_keep_the_others_from_their_turn(w):
    batch = approved(w, 8)
    for i in (1001, 1002, 1003):
        del w.hubspot.contacts[str(i)]
    assert w.batches().apply(batch["id"])["left"] == 8                      # three in a row: it may be HubSpot
    w.batches().apply(batch["id"])
    assert standing(w, batch) == [L.APPROVED] * 3 + [L.DONE] * 5


def test_a_lead_that_could_not_be_started_does_not_use_up_the_limit(w):
    batch = approved(w, 4)
    del w.hubspot.contacts["1001"]
    w.batches().apply(batch["id"], limit=1)
    assert standing(w, batch) == [L.APPROVED, L.DONE, L.APPROVED, L.APPROVED]


def test_leads_that_needed_nothing_do_not_hide_that_every_write_is_refused(w):
    batch = approved(w, 12)
    for i in (3, 6, 9, 12):
        w.write(i, lead(i), STEPS[1:])
    w.hubspot.faults.append(Fault("PATCH", "contacts", 400, times=999))
    r = w.batches().apply(batch["id"])
    assert "in a row" in r["stopped"] and standing(w, batch).count(L.FAILED) == 3 and r["left"] == 8


def test_a_lead_lemlist_refuses_does_not_stop_the_others(tmp_path):
    w = BatchWorld(tmp_path, "lemlist-enrollment.yaml")
    w.batch(5, wrote=[])
    rename(w, "7001", TSK, w.policy.enrollment.step)
    batch, real = w.approved_batch(), w.lemlist.request
    w.lemlist.request = lambda method, url, **more: (FakeResponse(409, text="Lead already in other campaign") if method == "POST" and (more.get("json") or {}).get("email") == "lead2@example.com"
                                                     else real(method, url, **more))
    w.batches().apply(batch["id"])
    assert standing(w, batch) == [L.DONE, L.FAILED, L.DONE, L.DONE, L.DONE]


# ---------------------------------------------------------------- what is said about it
@pytest.mark.parametrize("change", ["", "no item", "code"])
def test_a_step_that_fails_in_every_batch_is_told_also_when_n8n_does_not_name_the_lead(w, change):
    for k in range(4):
        e = w.batch(4, eid=str(7001 + k), leads=[lead(i + 10 * k) for i in range(1, 5)], error=ERROR_401["!error"], started=T0 + M(k), wrote=[])
        if change == "no item":
            del e["data"]["resultData"]["runData"][UPD][0]["error"]["context"]
        if change == "code":
            next(n for n in e["workflowData"]["nodes"] if n["name"] == UPD)["type"] = "n8n-nodes-base.code"
    found, _ = w.engine(writes=False).detect(w.policy, 24, 50)
    assert [(p.step, len(p.runs)) for p in alerts.recurring(found, w.ledger, set(), 3, T0 - timedelta(hours=1))] == [(UPD, 4)]


def test_rejecting_an_approved_batch_says_that_it_is_still_approved(w):
    batch = approved(w, 3)
    code, said = run(w, "reject", "RB-1")
    assert code == 1 and "3 plans are approved and can still be applied" in said and "cancel RB-1" in said and standing(w, batch) == [L.APPROVED] * 3
    assert json.loads(run(w, "reject", "RB-1", "--json")[1])["approved"] == 3


def test_applying_a_batch_with_nothing_left_to_do_still_says_how_it_ended(w):
    approved(w, 2)
    w.hubspot.faults.append(Fault("PATCH", "contacts", 400, times=99))
    assert [run(w, "apply", "RB-1")[0] for _ in range(2)] == [1, 1]


def test_approvals_that_ran_out_are_not_offered_for_applying(w):
    approved(w, 2)
    w.now += timedelta(hours=1)
    said = run(w, "status")[1]
    assert "the approval expired" in said and "show RB-1" in said
    assert [run(w, "apply", "RB-1")[0] for _ in range(2)] == [1, 1] and not w.hubspot.writes


def test_a_dry_run_with_a_limit_looks_at_the_leads_that_would_be_started(w):
    w.batch(3, wrote=[])
    batch = w.proposed()
    p = w.ledger.plan(batch["plans"][2])
    w.engine(writes=False).approve(p["id"], "Sam Sample", p["digest"])
    assert [r["plan"] for r in w.batches().check(batch["id"], 1)] == [batch["plans"][2]]
    w.batches().apply(batch["id"], limit=1)
    assert [state_of(r) for r in w.survey()] == [TO_RECOVER, TO_RECOVER, FINE] and w.survey()[0].findings[0].kind == UPDATE and cli


# ---------------------------------------------------------------- leads that did not get to the list, and steps beside it
def moved(raw, eid, by, score=None):
    """The same execution at another time, with another score for every lead."""
    raw = json.loads(json.dumps(raw))
    raw["id"], raw["startedAt"], raw["stoppedAt"] = eid, (T0 + by).isoformat(), (T0 + by + timedelta(seconds=8)).isoformat()
    for rows in raw["data"]["resultData"]["runData"].values():
        for r in rows:
            r["startTime"] += int(by.total_seconds() * 1000)
            for x in (i["json"] for out in r.get("data", {}).get("main", []) for i in out if score and "qualification_score" in i["json"]):
                x["qualification_score"] = score
    return raw


def two_ways(first, second=()):
    """An If in front of the list: leads `first` go straight to it, `second` through one more step. n8n ends the first way before it starts the second."""
    f = Flow(("Webhook", "webhook"), ("Get leads", "splitOut"), ("Has region", "if"), ("Add region", "set"), ("Split leads", "set"), *((s, "httpRequest") for s in STEPS))
    f.link("Webhook", "Get leads", "Has region", "Split leads", *STEPS).link("Has region", "Add region", output=1).link("Add region", "Split leads")
    both = [FOUR[i] for i in sorted([*first, *second])]
    f.ran("Webhook", [{}]).ran("Get leads", both, "Webhook", pairs=[{"item": 0}] * len(both)).ran("Has region", [FOUR[i] for i in first], "Get leads")
    f.data["Has region"][0]["data"]["main"].append([{"json": FOUR[i], "pairedItem": {"item": 0}} for i in second])
    return f.ran("Split leads", [FOUR[i] for i in first], "Has region").ran(NEW, [IDS[i] for i in first], "Split leads").fails(UPD, NEW, 0)


@pytest.mark.parametrize("first, second", [([0, 2], [1, 3]), ([0], [1, 2, 3])])
def test_leads_that_did_not_get_to_the_list_are_not_left_out_in_silence(w, first, second):
    w.edit("source: Score lead", "source: Split leads")
    two_ways(first, second).into(w)
    rows = w.survey()
    assert len(rows) == 1 and not any(f.recoverable for f in rows[0].findings) and "before all leads got to" in rows[0].findings[0].reason
    e = normalize(w.n8n.executions["7001"], "n8n.example.com")
    assert addresses(e, "Split leads", ("email",)) is None and len(split(e, "Get leads", ("email",)).leads) == 4


@pytest.mark.parametrize("later", [two_ways([0, 1, 2, 3]), two_ways([0, 2], [1, 3]), two_ways([0], [1, 2, 3])])
def test_a_later_run_that_stopped_before_the_list_was_full_can_be_about_the_lead(w, later):
    w.edit("source: Score lead", "source: Split leads")
    two_ways([1, 3]).into(w)
    w.n8n.executions["7002"] = moved(later.raw(), "7002", M(5), 99)
    assert not any(f.recoverable for r in w.survey() for f in r.findings)
    heal(w)
    assert not any(values(w))


def test_an_execution_that_names_no_sources_still_has_its_list(w):
    raw = w.batch(4)
    for rows in raw["data"]["resultData"]["runData"].values():
        rows[0]["source"] = []
    e = normalize({**raw, "status": "crashed"}, "n8n.example.com")
    assert "Split leads" not in e.cut and len(addresses(e, "Split leads", ("email",))) == 4


def around(start, *between, **settings):
    """The task hangs on a way of its own, beside the list of leads."""
    f = Flow(("Webhook", "webhook"), ("Get leads", "splitOut"), ("Split leads", "set"), *((s, "httpRequest") for s in STEPS[:3]), *between, (TSK, "httpRequest"), **settings)
    f.link("Webhook", "Get leads", "Split leads", NEW, UPD, OWN).link(start, *(b[0] for b in between), TSK)
    return f.ran("Webhook", [{}]).ran("Get leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Split leads", FOUR, "Get leads").ran(NEW, IDS, "Split leads")


@pytest.mark.parametrize("flow, each", [
    (around("Webhook").fails(UPD, NEW, 0), False),
    (around("Webhook").ran(UPD, IDS, NEW).ran(OWN, IDS, UPD).fails(TSK, "Webhook", 0), False),
    (around("Get leads", ("All", "aggregate")).fails(UPD, NEW, 0), False),
    (around("Get leads", Create_follow_up_task={"executeOnce": True}).fails(UPD, NEW, 0), False),
    (around("Get leads").fails(UPD, NEW, 0), True),
    (around("Get leads", ("Go", "noOp")).ran("Go", FOUR, "Get leads").fails(UPD, NEW, 0), True)])
def test_a_step_beside_the_list_is_done_for_each_lead_only_when_the_workflow_does_so(w, flow, each):
    w.edit("source: Score lead", "source: Split leads")
    flow.into(w)
    assert {t.recoverable for t in tasks(w.survey()).values()} == {each}
    heal(w)
    assert [len(w.tasks_of(1000 + i)) for i in range(1, 5)] == [int(each)] * 4


def test_a_refused_create_is_not_a_leads_own_when_another_request_may_be_its_too(w):
    w.edit("source: Score lead", "source: Split leads")
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), *((s, "httpRequest") for s in STEPS[:3]), ("Two", "code"), (TSK, "httpRequest")).link("Webhook", "Split leads", *STEPS[:3], "Two", TSK)
    f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads").ran(UPD, IDS, NEW).ran(OWN, IDS, UPD)
    f.ran("Two", [y for i in range(4) for y in ({"email": FOUR[i]["email"]}, {"contactId": IDS[i]["id"]})], OWN, pairs="none").fails(TSK, "Two", 2).into(w)
    assert {(t.verification, t.recoverable) for t in tasks(w.survey()).values()} == {(UNKNOWN, False)}


def test_a_refused_create_is_not_a_leads_own_when_an_empty_run_hides_its_second_item(w):
    w.edit("source: Score lead", "source: Split leads")
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), (NEW, "httpRequest"), ("Contacts", "splitOut"), ("Has phone", "filter"), *((s, "httpRequest") for s in (TSK, UPD, OWN)))
    f.link("Webhook", "Split leads", NEW, UPD, OWN).link("Split leads", "Has phone", TSK).link("Split leads", "Contacts", "Has phone")
    f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads").ran(UPD, IDS, NEW).ran(OWN, IDS, UPD)
    f.ran("Has phone", [], "Split leads").ran("Contacts", [{"phone": n} for n in range(8)], "Split leads", pairs=[{"item": n // 2} for n in range(8)])
    f.ran("Has phone", [{"phone": n} for n in range(8)], "Contacts").fails(TSK, "Has phone", 2, run=1).into(w)
    assert not any(t.recoverable for t in tasks(w.survey()).values())


def test_an_item_for_all_leads_on_its_way_to_a_step_does_not_mean_that_each_lead_was(w):
    """An If sends lead 2 elsewhere. The task step also gets the webhook's own item, once."""
    w.edit("source: Score lead", "source: Split leads")
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), *((s, "httpRequest") for s in STEPS[:3]), ("Wants call", "if"), (TSK, "httpRequest"))
    f.link("Webhook", "Split leads", *STEPS[:3], "Wants call", TSK).link("Webhook", TSK)
    f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads").ran(UPD, IDS, NEW).fails(OWN, UPD, 0).into(w)
    assert {t.recoverable for t in tasks(w.survey()).values()} == {False}
    keep = [0, 2, 3]
    f.data[OWN] = []
    f.ran(OWN, IDS, UPD).ran("Wants call", [IDS[i] for i in keep], OWN, pairs=[{"item": i} for i in keep])
    w.n8n.executions["7001"] = f.raw()
    assert [t.recoverable for t in tasks(w.survey()).values()] == [True, False, True, True]


def test_a_step_behind_one_that_may_not_have_had_the_lead_is_a_persons(w):
    """A Code step drops leads 1 and 3 and keeps no address. The next step has a second way in, with one item."""
    w.edit("source: Score lead", "source: Split leads")
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), (NEW, "httpRequest"), ("Pick", "code"), *((s, "httpRequest") for s in STEPS[1:])).link("Webhook", "Split leads", NEW, "Pick", *STEPS[1:]).link("Webhook", UPD)
    f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads")
    f.ran("Pick", [{"contactId": "1002"}, {"contactId": "1004"}], NEW, pairs="none").fails(UPD, "Pick", 0).into(w)
    assert not any(x.recoverable for r in w.survey() for x in r.findings)


def test_a_step_whose_answer_names_somebody_else_is_still_only_about_the_leads_it_was_given(w):
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Big", "if"), ("Tell", "httpRequest"), *((s, "httpRequest") for s in STEPS)).link("Webhook", "Split leads", "Big", "Tell", *STEPS)
    f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Big", FOUR[:2], "Split leads")
    f.ran("Tell", [{"referrer": FOUR[3]["email"]}, {"ok": True}], "Big").fails(NEW, "Tell", 0)
    out = split(normalize(f.raw(), "n8n.example.com"), "Split leads", ("email",))
    assert ["Tell" in x.steps for x in out.leads] == [True, True, False, False] and all(out.leads[3].step(s).batch for s in out.leads[3].due)


def test_a_refused_item_is_not_a_leads_only_one_when_others_cannot_be_placed(w):
    """The task step goes on when it fails. Two items for each lead, and a Merge keeps the address of only one."""
    w.edit("source: Score lead", "source: Split leads")
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), *((s, "httpRequest") for s in STEPS[:3]), ("Both", "merge"), (TSK, "httpRequest"), Create_follow_up_task={"onError": "continueRegularOutput"})
    f.link("Webhook", "Split leads", *STEPS[:3], "Both", TSK).link("Split leads", "Both")
    f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads").ran(UPD, IDS, NEW).ran(OWN, IDS, UPD)
    f.ran("Both", [*IDS, *FOUR], OWN, pairs=[*({"item": i} for i in range(4)), *({"item": i, "input": 1} for i in range(4))])
    f.data["Both"][0]["source"].append({"previousNode": "Split leads", "previousNodeRun": 0, "previousNodeOutput": 0})
    f.ran(TSK, [{"id": "t1"}] * 5 + [{"error": REFUSED}] + [{"id": "t1"}] * 2, "Both").into(w)
    assert not any(t.recoverable for t in tasks(w.survey()).values())


# ---------------------------------------------------------------- what is known of a lead is not given up
def rounds(size, last, n=8, refused=(3,), stop=0, crash=0):
    """Get leads -> Split leads -> Loop -> the four steps -> Last -> Loop. In round `stop` n8n stopped, in round `crash` it crashed, both at the update."""
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Loop", "splitInBatches"), *((s, "httpRequest") for s in STEPS), ("Last", last))
    f.link("Webhook", "Split leads", "Loop").link("Loop", NEW, output=1).link(*STEPS, "Last", "Loop")
    leads, done = [lead(i) for i in range(1, n + 1)], []
    f.ran("Webhook", [{}]).ran("Split leads", leads, "Webhook", pairs=[{"item": 0}] * n)
    for r, first in enumerate(range(0, n, size)):
        mine = range(first, min(n, first + size))
        ids = [{"id": str(1001 + i)} for i in mine]
        f.ran("Loop", [leads[i] for i in mine], "Last" if r else "Split leads", max(0, r - 1), on=1, pairs=[{"item": i, "sourceOverwrite": {"previousNode": "Split leads"}} for i in mine])
        f.ran(NEW, ids, "Loop", r, 1)
        if r + 1 == stop:
            return f.fails(UPD, NEW, 0, r), done
        if r + 1 == crash:
            return crashed(f, UPD), done
        f.ran(UPD, [{"error": REFUSED} if i + 1 in refused else {"id": str(1001 + i)} for i in mine], NEW, r).ran(OWN, ids, UPD, r).ran(TSK, [{"id": "t"}] * len(ids), OWN, r)
        f.ran("Last", [{"ok": 1}] * len(ids), TSK, r)
        done += [i + 1 for i in mine]
    return f.ran("Loop", [{"ok": 1}] * n, "Last", r, pairs="none"), done


def crashed(f, step):
    """As a real n8n records it with "Save execution progress": without the step before."""
    f.ran(step, None, executionStatus="crashed", error={"message": "Execution stopped at this node", "name": "NodeCrashedError"})
    f.data[step][-1]["source"] = [None]
    return f


def looped(w, flow, done, n, status, refused=()):
    w.edit("source: Score lead", "source: Split leads")
    flow.into(w, n)
    w.n8n.executions["7001"] = flow.raw(status=status)
    for i in done:
        w.write(i, lead(i), [s for s in STEPS if s != UPD or i not in refused])


@pytest.mark.parametrize("said", [{"payload": {"properties": {"firstname": "x"}}}, None])
@pytest.mark.parametrize("then", ["wait", "set"])
def test_a_lead_the_next_step_names_again_is_known_from_there_on(w, said, then):
    """A Code step builds the body of the request, and what follows cannot be placed until HubSpot answers with the address."""
    w.edit("source: Score lead", "source: Split leads")
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Build body", "code"), ("Then", then), *((s, "httpRequest") for s in STEPS)).link("Webhook", "Split leads", "Build body", "Then", *STEPS)
    out = [said or {"payload": {"properties": {"email": x["email"]}}} for x in FOUR]
    f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Build body", out, "Split leads").ran("Then", out, "Build body")
    f.ran(NEW, [{**i, "properties": {"email": x["email"]}} for i, x in zip(IDS, FOUR)], "Then").fails(UPD, NEW, 0).into(w)
    heal(w)
    assert [w.whole(i) for i in range(1, 5)] == [True] * 4


@pytest.mark.parametrize("last", ["code", "googleSheets", "set"])
def test_a_loop_whose_last_step_says_nothing_about_the_leads_does_not_hide_them(w, last):
    looped(w, *rounds(2, last), 8, "success", (3,))
    assert [state_of(r) for r in w.survey()] == [FINE] * 2 + [TO_RECOVER] + [FINE] * 5
    heal(w)
    assert [w.whole(i) for i in range(1, 9)] == [True] * 8


def test_the_leads_of_a_finished_round_stay_complete_when_a_later_round_stops(w):
    looped(w, *rounds(2, "code", 6, (), stop=2), 6, "error")
    assert [state_of(r) for r in w.survey()][:2] == [FINE] * 2


@pytest.mark.parametrize("at", [UPD, OWN])
def test_after_a_crash_each_lead_is_recovered_although_n8n_does_not_name_the_step_before(w, at):
    w.edit("source: Score lead", "source: Split leads")
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), *((s, "httpRequest") for s in STEPS)).link("Webhook", "Split leads", *STEPS)
    f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads")
    crashed(f.ran(UPD, IDS, NEW) if at == OWN else f, at).into(w)
    w.n8n.executions["7001"] = f.raw(status="crashed")
    heal(w)
    assert values(w, "hubspot_owner_id") == ["101"] * 4 and not w.hubspot.tasks          # a task may have been made before the crash was saved


def test_after_a_crash_in_a_later_round_its_leads_are_recovered(w):
    looped(w, *rounds(2, "set", 6, (), crash=2), 6, "crashed")
    assert [state_of(r) for r in w.survey()][:2] == [FINE] * 2 and [r.findings[0].recoverable for r in w.survey()] == [False, False, True, True, False, False]


@pytest.mark.parametrize("n, found", [(1, True), (3, False)])
def test_a_list_step_in_a_loop_over_one_lead_is_a_list_of_one(w, n, found):
    w.edit("lead: Split leads", "lead: Score lead")
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Loop", "splitInBatches"), ("Score lead", "set"), *((s, "httpRequest") for s in STEPS))
    f.link("Webhook", "Split leads", "Loop").link("Loop", "Score lead", output=1).link("Score lead", *STEPS, "Loop")
    f.ran("Webhook", [{}]).ran("Split leads", FOUR[:n], "Webhook", pairs=[{"item": 0}] * n).ran("Loop", FOUR[:1], "Split leads", on=1).ran("Score lead", FOUR[:1], "Loop", output=1)
    f.ran(NEW, IDS[:1], "Score lead").fails(UPD, NEW, 0).into(w)
    assert any(x.recoverable for r in w.survey() for x in r.findings) is found


def test_a_first_page_with_one_lead_is_not_the_whole_list(w):
    """The same loop, made with an If: here n8n's record does not say that no other page comes."""
    w.edit("lead: Split leads", "lead: Score lead")
    f = Flow(("Webhook", "webhook"), ("Get page", "set"), ("Score lead", "splitOut"), *((s, "httpRequest") for s in STEPS), ("More", "if")).link("Webhook", "Get page", "Score lead", *STEPS, "More", "Get page")
    f.ran("Webhook", [{}]).ran("Get page", [{"next": 2}], "Webhook").ran("Score lead", FOUR[:1], "Get page").ran(NEW, IDS[:1], "Score lead").fails(UPD, NEW, 0).into(w)
    assert not any(x.recoverable for r in w.survey() for x in r.findings)


@pytest.mark.parametrize("n", [4, 1])
def test_a_retry_with_a_step_that_was_added_since_has_its_list(w, n):
    """The runs before the failed step are from before the change, and name another way than the workflow has now."""
    w.edit("source: Score lead", "source: Split leads")
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Check input", "set"), *((s, "httpRequest") for s in STEPS)).link("Webhook", "Check input", "Split leads", *STEPS)
    f.ran("Webhook", [{}]).ran("Split leads", FOUR[:n], "Webhook", pairs=[{"item": 0}] * n).ran(NEW, IDS[:n], "Split leads").fails(UPD, NEW, 0).into(w)
    heal(w)
    assert [w.whole(i) for i in range(1, n + 1)] == [True] * n


# ---------------------------------------------------------------- other runs, and other leads of the same run
def known_or_new(leads, new):
    """New leads go to 'Create contact', known ones to 'Known contact'. It stops at the update of the first way."""
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), ("New?", "if"), (NEW, "httpRequest"), ("Known contact", "httpRequest"), *((s, "httpRequest") for s in STEPS[1:]))
    f.link("Webhook", "Split leads", "Score lead", "New?", *STEPS).link("New?", "Known contact", output=1).link("Known contact", UPD)
    f.ran("Webhook", [{}]).ran("Split leads", leads, "Webhook", pairs=[{"item": 0}] * len(leads)).ran("Score lead", leads, "Split leads").ran("New?", None, "Score lead")
    ways = [[i for i in range(len(leads)) if (i in new) == way] for way in (True, False)]
    f.data["New?"][0]["data"] = {"main": [[{"json": leads[i], "pairedItem": {"item": i}} for i in way] for way in ways]}
    return f.ran(NEW, [{"id": "10" + leads[i]["email"][4:].split("@")[0].zfill(2)} for i in ways[0]], "New?").fails(UPD, NEW, 0)


@pytest.mark.parametrize("others, conflict", [([lead(1, qualification_score=99), lead(8)], True), ([lead(3), lead(8)], False)])
def test_a_later_batch_is_seen_when_the_contact_step_shows_only_another_lead(w, others, conflict):
    known_or_new([lead(1)], {0}).into(w)
    w.n8n.executions["7002"] = moved(known_or_new(others, {1}).raw(), "7002", M(5))
    assert (w.survey()[0].findings[0].verification == CONFLICTED) is conflict
    heal(w)
    assert w.hubspot.value("1001", "lead_score") == (None if conflict else "51")


@pytest.mark.parametrize("one, two, told", [("O'Brien Ltd", "O\u2019Brien Ltd", False), ("Acme, Inc.", "Acme", False), ("Zoe", "Ann", True)])
def test_a_message_that_names_another_lead_nearly_the_same_is_not_counted_for_this_one(tmp_path, one, two, told):
    w = BatchWorld(tmp_path, "slack-message.yaml")
    w.edit("about: lead.email", "about: lead.company")
    w.batch(leads=[lead(1, company=one), lead(2, company=two)], wrote=[])
    rename(w, "7001", TSK, w.policy.message.step)
    assert [f.recoverable for r in w.survey() for f in r.findings if f.kind == MESSAGE][1] is told
    heal(w)
    after = [f for r in w.survey() for f in r.findings if f.kind == MESSAGE][1]
    assert (after.verification == COMPLETE) is told and (len(w.slack.writes) == 2) is told


def test_dexraflows_message_about_one_lead_does_not_stop_the_plan_of_the_next(tmp_path):
    w = BatchWorld(tmp_path, "slack-message.yaml")
    w.edit("about: lead.email", "about: lead.company")
    w.batch(leads=[lead(1, company="Acme Labs"), lead(2, company="Acme")], wrote=[])
    rename(w, "7001", TSK, w.policy.message.step)
    batch = heal(w)
    assert standing(w, batch) == [L.DONE] * 2 and len(w.slack.writes) == 2


@pytest.mark.parametrize("ours, said", [({"body": {"_id": "lea_3", "campaignId": "cam_A1B2C3D4E5F6G7H8I", "email": "lead3@example.com"}, "headers": {}, "statusCode": 200}, "execution 6001 added this lead"),
                                        ({"error": {"message": "500", "name": "AxiosError", "status": 500}}, "execution 6001 may have added this lead")])
def test_the_refusal_of_one_lead_does_not_hide_what_an_older_batch_did_for_another(tmp_path, ours, said):
    w = BatchWorld(tmp_path, "lemlist-enrollment.yaml")
    old = w.batch(3, eid="6001", fails=(1,), at=TSK, goes_on=True, wrote=[], started=T0 - timedelta(days=2))
    answers = [{"error": {"message": "400", "name": "AxiosError", "status": 400}}, {"body": {}}, ours]
    old["data"]["resultData"]["runData"][TSK][0]["data"]["main"][0] = [{"json": x, "pairedItem": {"item": i}} for i, x in enumerate(answers)]
    w.batch(leads=[lead(3), lead(4)], fails=(1,), wrote=[])
    for eid in ("6001", "7001"):
        rename(w, eid, TSK, w.policy.enrollment.step)
    found = w.survey()[0].findings[-1]
    assert said in " ".join([found.reason, *found.evidence]) and found.recoverable is ("may have" in said)


def test_a_retried_batch_from_before_the_window_is_not_read_again_for_every_lead(w):
    reads = []
    for n in (3, 12):
        w.n8n.executions.clear()
        w.batch(n, wrote=[])
        w.batch(n, eid="7105", wrote=[], started=T0 + timedelta(hours=30), retryOf="7001")
        w.now, asked, real = T0 + timedelta(hours=31), [], w.n8n.request
        w.n8n.request = lambda m, u, real=real, asked=asked, **k: (asked.append(u), real(m, u, **k))[1]
        assert len(w.engine(writes=False).detect(w.policy, 24, 50)[0]) == n
        w.n8n.request = real
        reads.append(sum(u.endswith("executions") for u in asked))
    assert reads[0] == reads[1]


def older_batch(w, answers):
    """Two days ago leads 1 to 3 were on the list, and this is what lemlist answered. Now leads 3 and 4 did not get that far."""
    old = w.batch(3, eid="6001", fails=(1,), at=TSK, goes_on=True, wrote=[], started=T0 - timedelta(days=2))
    old["data"]["resultData"]["runData"][TSK][0]["data"]["main"][0] = [{"json": x, "pairedItem": {"item": i}} for i, x in enumerate(answers)]
    w.batch(leads=[lead(3), lead(4)], fails=(1,), wrote=[])
    for eid in ("6001", "7001"):
        rename(w, eid, TSK, w.policy.enrollment.step)
    return w.survey()[0].findings[-1]


def added(i, campaign="cam_A1B2C3D4E5F6G7H8I"):
    return {"_id": f"lea_{i}", "campaignId": campaign, "email": f"lead{i}@example.com"}


@pytest.mark.parametrize("nested", [False, True])
def test_an_older_batch_that_added_others_did_not_add_this_lead(tmp_path, nested):
    for n, answers in enumerate(([added(1), added(2)], [added(i, "cam_OTHER") for i in (1, 2, 3)])):
        (tmp_path / str(n)).mkdir()
        f = older_batch(BatchWorld(tmp_path / str(n), "lemlist-enrollment.yaml"), [{"body": x, "headers": {}, "statusCode": 200} if nested else x for x in answers])
        assert f.recoverable and "added this lead" not in f.reason


def said_no(status, message="refused"):
    return {"error": {"message": f"{status} - {message}", "name": "AxiosError", "status": status}}


@pytest.mark.parametrize("answers, named", [
    ([said_no(400)] * 3, False), ([said_no(429)] * 3, False), ([added(1), said_no(400), said_no(400)], False),
    ([said_no(400), said_no(400), said_no(500)], True), ([said_no(400), said_no(400), said_no(408)], True), ([said_no(400), {"ok": 1}, {"ok": 1}], True),
    ([said_no(400), said_no(400), said_no(409, "Lead already in the campaign")], True)])
def test_an_older_batch_is_named_only_when_it_may_have_added_the_lead(tmp_path, answers, named):
    f = older_batch(BatchWorld(tmp_path, "lemlist-enrollment.yaml"), answers)
    assert any("may have added this lead" in x for x in f.evidence) is named and f.recoverable


@pytest.mark.parametrize("size", [1, 50])
def test_a_policy_for_one_lead_says_what_it_said_before_there_were_batches(tmp_path, size):
    w = BatchWorld(tmp_path, "lemlist-enrollment.yaml", size)
    w.batch(3, fails=(1,), at=TSK, wrote=[], started=T0 - M(60))
    w.batch(leads=[lead(3)], eid="7002", fails=(1,), wrote=[])
    for eid in ("7001", "7002"):
        rename(w, eid, TSK, w.policy.enrollment.step)
    f = w.engine(writes=False).inspect(w.policy, "7002").findings[-1]
    assert f.recoverable and any("may have added this lead" in x for x in f.evidence) is (size > 1)


@pytest.mark.parametrize("mine", [[1, 3], [1]])
def test_a_later_run_with_an_incomplete_list_is_named_for_that(w, mine):
    w.edit("source: Score lead", "source: Split leads")
    two_ways(mine).into(w)
    w.n8n.executions["7002"] = moved(two_ways([0], [2]).raw(), "7002", M(5))
    assert all("it stopped before all leads got to the step 'Split leads'" in r.findings[0].reason for r in w.survey())


@pytest.mark.parametrize("about, text, warned", [
    ("lead.company", "Lead: lead1@example.com\nCompany: Acme", True), ("lead.email", "Lead: Acme\nEmail: lead1@example.com", True),
    ("lead.company", "Lead: Acme Labs\nRegion: emea", False), ("lead.company", "Lead: lead2@example.com\nCompany: Acme Labs", False)])
def test_dexraflows_message_about_the_same_lead_by_another_name_is_told_to_the_approver(tmp_path, about, text, warned):
    w = BatchWorld(tmp_path, "slack-message.yaml")
    w.edit("about: lead.email", f"about: {about}")
    w.batch(leads=[lead(1, company="Acme"), lead(2, company="Acme Labs")], wrote=[])
    rename(w, "7001", TSK, w.policy.message.step)
    w.slack.add("C0123456789", f"New qualified lead\n{text}\nSent by Dexraflow, because the workflow did not send it. Dexraflow recovery abcdef0123", at=T0 + M(10))
    assert ("Please check: 1 other message" in w.survey()[0].findings[-1].reason) is warned


# ---------------------------------------------------------------- what is said, and the exit codes
def test_running_apply_again_does_not_end_well_while_a_lead_is_uncertain(w):
    w.batch(3, wrote=[])
    w.approved_batch()
    w.hubspot.faults.append(Fault("POST", "objects/tasks", BEFORE))
    code, said = run(w, "apply", "RB-1")
    assert code == 1 and "UNCERTAIN  RP-1001" in said and "Written before that: " in said
    assert [run(w, "apply", "RB-1")[0] for _ in range(2)] == [cli.EXIT_UNSURE] * 2


def test_applying_what_is_approved_says_that_other_leads_still_wait(w):
    w.batch(3, wrote=[])
    w.proposed()
    one = w.engine(writes=False).ledger.plan(1001)
    w.engine(writes=False).approve(1001, "Sam Sample", one["digest"][:12])
    assert [run(w, "apply", "RB-1")[0] for _ in range(2)] == [cli.EXIT_FOUND] * 2


def test_a_lead_that_was_partly_written_is_not_called_not_done(w):
    w.batch(2, wrote=[])
    w.approved_batch()
    w.hubspot.faults.append(Fault("POST", "objects/tasks", 400))
    said = run(w, "apply", "RB-1")[1]
    assert "PARTLY DONE  RP-1001" in said and "Written before that: " in said and w.hubspot.value("1001", "lead_score") == "51"
    assert "Written all the same: " in run(w, "show", "RB-1")[1]


def test_a_lead_nothing_was_written_for_is_called_not_done(w):
    w.batch(2, wrote=[])
    w.approved_batch()
    w.hubspot.faults.append(Fault("PATCH", "contacts/1001", 400))
    code, said = run(w, "apply", "RB-1")
    assert code == 1 and "NOT DONE  RP-1001" in said and "Written" not in said.split("RP-1002")[0]


def test_plan_names_the_interrupted_plan_that_is_in_the_way(w):
    w.batch(2, wrote=[])
    w.approved_batch()
    w.hubspot.faults.append(Fault("PATCH", "contacts/1002", CRASH))
    with pytest.raises(Crash):
        w.batches().apply(1)
    w.now += M(10)
    code, said = look(w, "plan")
    assert code == cli.EXIT_UNSURE and "dexraflow recovery apply RP-1002" in said and "No new plan." in said
    assert "RP-1002" in json.loads(look(w, "plan", "--json")[1])["held"][0]


def test_a_dry_run_starts_with_the_leads_apply_would_start_with(w):
    w.batch(3, wrote=[])
    w.approved_batch()
    w.hubspot.change("1001", "email", "other@example.com")
    names = [run(w, "apply", "RB-1", "--dry-run", "--max-leads", "1")[1]]
    run(w, "apply", "RB-1", "--max-leads", "1")
    names.append(run(w, "apply", "RB-1", "--dry-run", "--max-leads", "1")[1])
    assert "1 of 2 open plans would be applied" in names[0] and "1 of 1 open plan would be applied" in names[1] and "RP-1001" not in names[1]
    assert [w.whole(i) for i in (1, 2, 3)] == [False, True, False]


def owner_refused(w, cid):
    real = w.hubspot.request
    w.hubspot.request = lambda m, u, **k: FakeResponse(400, {"message": "Owner is deactivated"}) if m == "PATCH" and cid in u and "hubspot_owner_id" in (k.get("json") or {}).get("properties", {}) else real(m, u, **k)


def test_a_write_whose_answer_was_lost_is_shown_as_written_once_it_was_found(w):
    w.batch(2, wrote=[])
    w.approved_batch()
    owner_refused(w, "1001")
    w.hubspot.faults.append(Fault("PATCH", "contacts/1001", AFTER))
    assert "PARTLY DONE  RP-1001" in run(w, "apply", "RB-1")[1] and w.hubspot.value("1001", "lead_score") == "51"
    assert "Written all the same: " in run(w, "show", "RB-1")[1]


def test_what_a_later_plan_wrote_is_not_shown_for_the_earlier_one(w):
    w.batch(2, wrote=[])
    w.approved_batch()
    real, lost = w.hubspot.request, []
    w.hubspot.request = lambda m, u, **k: (lost.append(u), FakeResponse(200, {"id": "1001"}))[1] if m == "PATCH" and "1001" in u and not lost else real(m, u, **k)
    run(w, "apply", "RB-1")
    w.now += M(10)
    batch = w.approved_batch()
    assert run(w, "apply", f"RB-{batch['id']}")[0] == 0 and w.hubspot.value("1001", "lead_score") == "51"
    assert "Written all the same: " not in run(w, "show", "RB-1")[1]


@pytest.mark.parametrize("fault, code", [(None, 0), (Fault("POST", "objects/tasks", BEFORE), cli.EXIT_UNSURE), (Fault("PATCH", "contacts/1001", 400), 1)])
def test_a_dry_run_with_nothing_left_to_do_says_how_the_batch_stands(w, fault, code):
    w.batch(2, wrote=[])
    w.approved_batch()
    w.hubspot.faults += [fault] if fault else []
    run(w, "apply", "RB-1")
    assert [run(w, "apply", "RB-1", *more)[0] for more in ((), ("--dry-run",), ("--dry-run", "--json"))] == [code] * 3
    assert "nothing is open" in run(w, "apply", "RB-1", "--dry-run")[1] and json.loads(run(w, "apply", "RB-1", "--dry-run", "--json")[1])["progress"]


# ---------------------------------------------------------------- what the code did right, and no test would have noticed
def test_an_approval_code_is_for_the_content_of_the_plans(w, tmp_path):
    w.batch(2, wrote=[])
    w.proposed()
    code = json.loads(run(w, "show", "RB-1", "--json")[1])["code"][:12]
    (tmp_path / "b").mkdir()
    other = BatchWorld(tmp_path / "b")
    other.batch(leads=[lead(7), lead(8)], wrote=[])
    batch = other.proposed()
    with pytest.raises(Exception, match="does not belong"):
        other.batches().approve(batch["id"], "Sam Sample", code)


def test_after_a_crash_the_lead_is_looked_at_and_not_the_whole_execution(w):
    w.batch(3, wrote=[])
    w.approved_batch()
    w.hubspot.faults.append(Fault("PATCH", "contacts/1001", CRASH))
    with pytest.raises(Crash):
        w.batches().apply(1)
    w.now += M(6)
    assert w.batches(ledger=L.Ledger(w.db, lambda: w.now)).apply(1, limit=1)["rows"][0]["results"][0]["outcome"] == "recovered"


def test_the_proposal_names_the_leads_it_does_not_recover(w):
    w.batch(4, at=TSK, wrote=[1, 3])
    said = look(w, "plan")[1]
    assert "Not recovered, and why" in said and "lead 4, contact 1004" in said


def test_a_refusal_one_lead_got_over_is_not_held_against_the_next(w):
    w.batch(5, wrote=[])
    w.approved_batch()
    w.hubspot.faults.append(Fault("PATCH", "contacts/1001", 429))
    w.hubspot.change("1002", "lead_score", "7")
    r = w.batches().apply(1)
    assert [x["status"] for x in r["rows"]] == [L.DONE, L.INVALIDATED, L.DONE, L.DONE, L.DONE] and not r["left"]


# ---------------------------------------------------------------- one result for several leads
ANSWER = {"contact_id": "1003", "qualification_score": 53, "status": "qualified", "region": "emea"}      # what lead 3 got, without its address


@pytest.mark.parametrize("kind, settings", [("httpRequest", {"executeOnce": True}), ("limit", {}), ("wait", {"parameters": {"resume": "webhook"}}), ("slack", {"parameters": {"operation": "sendAndWait"}})])
@pytest.mark.parametrize("then", ["code", "httpRequest"])
@pytest.mark.parametrize("address", [False, True])
def test_what_one_result_for_all_leads_says_is_not_the_first_leads(w, kind, settings, then, address):
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), (NEW, "httpRequest"), ("Once", kind), ("Score lead", then), *((s, "httpRequest") for s in STEPS[1:]), Once=settings)
    f.link("Webhook", "Split leads", NEW, "Once", "Score lead", *STEPS[1:]).ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads")
    f.ran("Once", [IDS[0]], NEW).ran("Score lead", [{**ANSWER, **({"email": "lead3@example.com"} if address else {})}], "Once").fails(UPD, "Score lead", 0).into(w)
    heal(w)
    assert values(w) == [None, None, "53" if address else None, None]


def test_the_answer_of_an_execute_once_step_is_not_the_first_leads(w):
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), (NEW, "httpRequest"), ("Score lead", "httpRequest"), *((s, "httpRequest") for s in STEPS[1:]), Score_lead={"executeOnce": True})
    f.link("Webhook", "Split leads", NEW, "Score lead", *STEPS[1:]).ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads")
    f.ran("Score lead", [ANSWER], NEW).fails(UPD, "Score lead", 0).into(w)
    assert heal(w) is None and values(w) == [None] * 4


def test_a_wait_whose_time_ran_out_hands_on_every_lead(w):
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), (NEW, "httpRequest"), ("Ask", "wait"), *((s, "httpRequest") for s in STEPS[1:]), Ask={"parameters": {"resume": "webhook"}})
    f.link("Webhook", "Split leads", "Score lead", NEW, "Ask", *STEPS[1:]).ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Score lead", FOUR, "Split leads")
    f.ran(NEW, IDS, "Score lead").ran("Ask", IDS, NEW).fails(UPD, "Ask", 2).into(w)
    heal(w)
    assert values(w) == ["51", "52", "53", "54"]


@pytest.mark.parametrize("kind, settings", [("httpRequest", {"executeOnce": True}), ("limit", {})])
def test_a_step_before_the_list_is_not_linked_through_one_result_for_all(w, kind, settings):
    w.edit("lead: Split leads", "lead: Build list")
    f = Flow(("Webhook", "webhook"), ("Get leads", "splitOut"), ("Score lead", "set"), ("Once", kind), ("Build list", "code"), *((s, "httpRequest") for s in STEPS), Once=settings)
    f.link("Webhook", "Get leads", "Score lead", "Once", "Build list", *STEPS).ran("Webhook", [{}]).ran("Get leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Score lead", FOUR, "Get leads")
    f.ran("Once", [FOUR[0]], "Score lead").ran("Build list", [{"email": x["email"]} for x in FOUR], "Once", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Build list").fails(UPD, NEW, 2).into(w)
    assert heal(w) is None and values(w) == [None] * 4


@pytest.mark.parametrize("more", [{"error": "budget unclear"}, {"isArtificialRecoveredEventItem": True}])
def test_a_lead_with_a_field_that_n8n_uses_too_does_not_stop_the_others(w, more):
    w.batch(4, goes_on=True, leads=[*FOUR[:3], lead(4, **more)])
    w.batch(2, eid="7002", fails=(), leads=[lead(8), lead(9, **more)], started=T0 + M(5), goes_on=True)
    assert [state_of(r) for r in w.survey()][:3] == ["complete", "recoverable", "complete"]
    heal(w)
    assert w.whole(2)


@pytest.mark.parametrize("source", ["Read rows", None])
def test_a_crash_in_a_step_done_once_for_all_is_not_a_failure_of_each_lead(tmp_path, source):
    """After a crash, n8n 2.50.21 can leave out where the step got its items from."""
    w, leads, ids = BatchWorld(tmp_path), [lead(i) for i in range(1, 5)], [{"id": str(1000 + i)} for i in range(1, 5)]
    f = Flow(("Webhook", "webhook"), ("Read rows", "splitOut"), ("Update qualification", "httpRequest"), ("Split leads", "set"), ("Score lead", "set"), ("Create contact", "httpRequest"),
             ("Assign owner", "httpRequest"), ("Create follow-up task", "httpRequest"), Update_qualification={"executeOnce": True, "parameters": {"method": "PATCH"}})
    f.link("Webhook", "Read rows", "Split leads", "Score lead", "Create contact", "Assign owner", "Create follow-up task")
    f.link("Read rows", "Update qualification")
    f.ran("Webhook", [{"body": {"leads": leads}}])
    f.ran("Read rows", leads, "Webhook", pairs=[{"item": 0}] * 4)
    for step, out, before in (("Split leads", leads, "Read rows"), ("Score lead", leads, "Split leads"), ("Create contact", ids, "Score lead"),
                              ("Assign owner", ids, "Create contact"), ("Create follow-up task", ids, "Assign owner")):
        f.ran(step, out, before)
    f.ran("Update qualification", None, "Read rows", executionStatus="crashed", error={"message": "Execution stopped at this node", "name": "NodeCrashedError"})
    if source is None:
        f.data["Update qualification"][0]["source"] = [None]
    f.into(w)
    w.n8n.executions["7001"] = f.raw(status="crashed")
    for i, x in enumerate(leads, 1):
        w.write(i, x, ["Assign owner", "Create follow-up task"])
    update = [next(x for x in r.findings if x.kind == "update_contact_properties") for r in w.survey()]
    assert len(update) == 4 and all(x.verification == "UNKNOWN" and not x.recoverable and "once for all leads together" in x.reason for x in update)
    assert w.proposed() is None


def test_a_switched_off_node_hands_each_item_on_as_it_is(tmp_path):
    """n8n 2.50.21 returns the input of a switched-off node, with the links between the items."""
    w, leads, ids = BatchWorld(tmp_path), [lead(i) for i in range(1, 5)], [{"id": str(1000 + i)} for i in range(1, 5)]
    leads[0]["referred_by"] = leads[1]["email"]
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), (NEW, "httpRequest"), ("Old step", "httpRequest"), *((s, "httpRequest") for s in STEPS[1:]), Old_step={"disabled": True})
    f.link("Webhook", "Split leads", "Score lead", NEW, "Old step", *STEPS[1:])
    f.ran("Webhook", [{"body": {"leads": leads}}]).ran("Split leads", leads, "Webhook", pairs=[{"item": 0}] * 4).ran("Score lead", leads, "Split leads")
    f.ran(NEW, ids, "Score lead").ran("Old step", ids, NEW).fails(UPD, "Old step", 0).into(w)
    w.n8n.executions["7001"] = f.raw()
    assert all(x.recoverable for r in w.survey() for x in r.findings) and len(w.survey()) == 4


def retried_after_a_change(w, change, rank=None, fails_at=UPD, eid="7002", **settings):
    """Run 7001 fails at the update, or already at the step after "Rank". Then somebody changes the step "Rank", and 7001 is retried with the workflow as it is now: 7002."""
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), (NEW, "httpRequest"), ("Rank", "code"), ("Score lead", "httpRequest"), *((s, "httpRequest") for s in STEPS[1:]), **settings)
    f.link("Webhook", "Split leads", NEW, "Rank", "Score lead", *STEPS[1:])
    f.ran("Webhook", [{"body": {"leads": FOUR}}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads")
    (rank or (lambda f: f.ran("Rank", [{"contact": x["id"]} for x in reversed(IDS)], NEW)))(f)        # new items in another order, which n8n links by their place
    scored = [{k: v for k, v in x.items() if k != "email"} for x in reversed(FOUR)]
    if fails_at == UPD:
        f.ran("Score lead", scored, "Rank").fails(UPD, "Score lead", 0).into(w)
        first, second = json.loads(json.dumps(f.raw())), json.loads(json.dumps(f.raw()))
        second["data"]["resultData"]["runData"][UPD][0]["startTime"] = int((T0 + M(5) + timedelta(seconds=1)).timestamp() * 1000)
    else:
        f.fails("Score lead", "Rank", 0).into(w)
        first = json.loads(json.dumps(f.raw()))
        del f.data["Score lead"]
        f.k += 30000                                    # five minutes later
        second = json.loads(json.dumps(f.ran("Score lead", scored, "Rank").fails(UPD, "Score lead", 0).raw()))
    second.update(id=eid, retryOf="7001", mode="retry", startedAt=(T0 + M(5)).isoformat(), stoppedAt=(T0 + M(5) + timedelta(seconds=5)).isoformat())
    change(second["workflowData"])
    w.n8n.executions.update({"7001": first, eid: second})


def goes_to(*names):
    return [{"node": x, "type": "main", "index": 0} for x in names]


def new_step(workflow, after, output, name, before=None, instead=False):
    """`name` is put behind `after`, beside what was there or `instead` of it, and leads to `before`."""
    workflow["nodes"].append({"name": name, "type": "n8n-nodes-base.set", "typeVersion": 3, "parameters": {}})
    ways = workflow["connections"][after]["main"][output]
    ways[:] = ([] if instead else ways) + goes_to(name)
    if before:
        workflow["connections"][name] = {"main": [goes_to(before)]}


def rank_is(**new):
    return lambda workflow: next(n for n in workflow["nodes"] if n["name"] == "Rank").update(new)


def nothing_written(w, eid="7002"):
    batch = w.proposed(eid)
    if batch:
        w.approved_batch(eid)
        w.batches().apply(batch["id"])
    return values(w) == [None] * 4


@pytest.mark.parametrize("fails_at", [UPD, "Score lead"])
@pytest.mark.parametrize("change", [
    rank_is(disabled=True), rank_is(type="n8n-nodes-base.set"), rank_is(type="n8n-nodes-base.httpRequest"), rank_is(name="Order"),
    rank_is(executeOnce=True), rank_is(parameters={"operation": "limit"}), rank_is(parameters={"resume": "webhook"}), rank_is(parameters={"options": {"reset": True}}),
    lambda workflow: workflow["connections"].update({NEW: {"main": [[{"node": "Score lead", "type": "main", "index": 0}]]}})])
def test_a_step_that_was_changed_before_a_retry_does_not_mix_up_the_leads(w, change, fails_at):
    """Neither in that step nor in the ones behind it, whether they ran before the retry or in it."""
    retried_after_a_change(w, change, fails_at=fails_at)
    seen = [x for r in w.survey("7002") for x in r.findings if x.kind == UPDATE]
    assert seen and all(x.verification == UNKNOWN and "the step 'Rank', or what leads into it, was changed after it ran" in x.reason for x in seen)
    assert nothing_written(w)


@pytest.mark.parametrize("fails_at", [UPD, "Score lead"])
def test_without_a_change_a_script_that_reorders_the_leads_is_still_not_trusted(w, fails_at):
    retried_after_a_change(w, rank_is(notes="nothing that matters"), fails_at=fails_at)
    assert [x.verification for eid in ("7001", "7002") for r in w.survey(eid) for x in r.findings if x.kind == UPDATE] == [UNKNOWN] * 8
    assert nothing_written(w)


def test_a_change_that_was_taken_back_later_is_not_forgotten(w):
    """7002 ran with "Rank" replaced. 7003 has the first workflow again, but what 7002 did for each lead cannot be told."""
    retried_after_a_change(w, rank_is(type="n8n-nodes-base.set"), fails_at="Score lead")
    third = json.loads(json.dumps(w.n8n.executions["7002"]))
    third.update(id="7003", retryOf="7002", startedAt=(T0 + M(10)).isoformat(), stoppedAt=(T0 + M(10) + timedelta(seconds=5)).isoformat())
    rank_is(type="n8n-nodes-base.code")(third["workflowData"])
    third["data"]["resultData"]["runData"][UPD][0]["startTime"] = int((T0 + M(10) + timedelta(seconds=1)).timestamp() * 1000)
    w.n8n.executions["7003"] = third
    assert not [x for r in w.survey("7003") for x in r.findings if x.recoverable] and nothing_written(w, "7003")


def sent_two_ways(w, change, nurtured=False):
    """"Route" sends leads 1 to 3 to the update, which fails, and lead 4 to "Nurture". With `nurtured` there is only one lead, and it goes to "Nurture", which fails.
    Then somebody changes the workflow, and it is retried."""
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), (NEW, "httpRequest"), ("Route", "switch"), ("Nurture", "httpRequest"), ("VIP", "httpRequest"), *((s, "httpRequest") for s in STEPS[1:]))
    f.link("Webhook", "Split leads", "Score lead", NEW, "Route", *STEPS[1:]).link("Route", "Nurture", output=1)
    n = 1 if nurtured else 4
    f.ran("Webhook", [{"body": {"leads": FOUR[:n]}}]).ran("Split leads", FOUR[:n], "Webhook", pairs=[{"item": 0}] * n).ran("Score lead", FOUR[:n], "Split leads").ran(NEW, IDS[:n], "Score lead")
    f.ran("Route", [] if nurtured else IDS[:3], NEW)
    f.data["Route"][0]["data"]["main"].append([{"json": IDS[n - 1], "pairedItem": {"item": n - 1}}])
    failed = "Nurture" if nurtured else UPD
    f.fails(failed, "Route", 0, output=1 if nurtured else 0).into(w)
    first, second = json.loads(json.dumps(f.raw())), json.loads(json.dumps(f.raw()))
    second["data"]["resultData"]["runData"][failed][0]["startTime"] = int((T0 + M(5) + timedelta(seconds=1)).timestamp() * 1000)
    second.update(id="7002", retryOf="7001", mode="retry", startedAt=(T0 + M(5)).isoformat(), stoppedAt=(T0 + M(5) + timedelta(seconds=5)).isoformat())
    change(second["workflowData"])
    w.n8n.executions.update({"7001": first, "7002": second})


WAYS = {"the links change places": lambda workflow: workflow["connections"]["Route"]["main"].reverse(),
        "a new first rule": lambda workflow: workflow["connections"]["Route"]["main"].insert(0, goes_to("VIP")),
        "a link past the switch": lambda workflow: workflow["connections"][NEW]["main"][0].extend(goes_to(UPD)),
        "a new step past the switch": lambda workflow: new_step(workflow, NEW, 0, "Enrich", UPD),
        "a new step after the other way": lambda workflow: new_step(workflow, "Route", 1, "Enrich", UPD)}


@pytest.mark.parametrize("change", WAYS.values(), ids=WAYS)
def test_a_lead_that_was_sent_elsewhere_stays_there_when_the_ways_are_changed_before_a_retry(w, change):
    """n8n does not run "Route" again, so lead 4 never gets to the update. With the workflow of today it looks as if it was on its way there."""
    sent_two_ways(w, change)
    assert not [x for r in w.survey("7002") for x in r.findings if x.recoverable] and nothing_written(w)
    assert all("what comes after the step" in x.reason for r in w.survey("7002") for x in r.findings)


def test_without_such_a_change_only_the_leads_that_were_on_their_way_are_repaired(w):
    sent_two_ways(w, lambda workflow: None)
    batch = w.proposed("7002")
    w.approved_batch("7002")
    w.batches().apply(batch["id"])
    assert values(w) == [str(x["qualification_score"]) for x in FOUR[:3]] + [None]


@pytest.mark.parametrize("change", [WAYS["the links change places"], WAYS["a new first rule"]])
@pytest.mark.parametrize("size", [1, 50])
def test_the_same_with_one_lead(w, change, size):
    sent_two_ways(w, change, nurtured=True)
    w.edit("max_batch_size: 50", f"max_batch_size: {size}")
    seen = [x for r in w.survey("7002") for x in r.findings]
    assert seen and all(x.verification == UNKNOWN and not x.recoverable for x in seen) and w.proposed("7002") is None
    assert any("what comes after the step 'Route' was changed after it ran" in x.reason for x in seen)


def without(name, instead=None, before=UPD):
    """Take a step out of the workflow, and lead the one before it straight on, or through a new step `instead` of it."""
    def change(workflow):
        workflow["nodes"] = [n for n in workflow["nodes"] if n["name"] != name]
        workflow["connections"].pop(name)
        ways = workflow["connections"][NEW]["main"][0]
        ways[:] = [x for x in ways if x["node"] != name]
        new_step(workflow, NEW, 0, instead, before) if instead else ways.extend(goes_to(before))
    return change


@pytest.mark.parametrize("instead", [None, "Tidy up"], ids=["taken out", "another step in its place"])
@pytest.mark.parametrize("size", [1, 50])
def test_one_lead_stays_where_a_switch_sent_it_when_the_switch_is_taken_out(w, instead, size):
    """Its own old result still shows that the lead never went to the update."""
    sent_two_ways(w, without("Route", instead), nurtured=True)
    w.edit("max_batch_size: 50", f"max_batch_size: {size}")
    seen = [x for r in w.survey("7002") for x in r.findings]
    assert seen and not any(x.recoverable for x in seen) and w.proposed("7002") is None and not w.hubspot.writes


@pytest.mark.parametrize("type", ["filter", "httpRequest"], ids=["a filter that let nothing through", "a search that found nothing"])
@pytest.mark.parametrize("change", [without("Known?"), without("Known?", "Known now?")], ids=["taken out", "renamed"])
def test_one_lead_that_a_step_dropped_stays_dropped_when_that_step_is_gone(w, change, type):
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), (NEW, "httpRequest"), ("Known?", type), ("Log", "httpRequest"), *((s, "httpRequest") for s in STEPS[1:]), **{"Known?": {"parameters": {"method": "GET"}}})
    f.link("Webhook", "Split leads", "Score lead", NEW, "Known?", *STEPS[1:]).link(NEW, "Log")
    f.ran("Webhook", [{"body": {"leads": FOUR[:1]}}]).ran("Split leads", FOUR[:1], "Webhook", pairs=[{"item": 0}]).ran("Score lead", FOUR[:1], "Split leads").ran(NEW, IDS[:1], "Score lead")
    f.ran("Known?", [], NEW).fails("Log", NEW, 0).into(w)
    first, second = json.loads(json.dumps(f.raw())), json.loads(json.dumps(f.raw()))
    second["data"]["resultData"]["runData"]["Log"][0]["startTime"] = int((T0 + M(5) + timedelta(seconds=1)).timestamp() * 1000)
    second.update(id="7002", retryOf="7001", mode="retry", startedAt=(T0 + M(5)).isoformat(), stoppedAt=(T0 + M(5) + timedelta(seconds=5)).isoformat())
    change(second["workflowData"])
    w.n8n.executions.update({"7001": first, "7002": second})
    assert not [x for r in w.survey("7002") for x in r.findings if x.recoverable] and w.proposed("7002") is None and not w.hubspot.writes


def test_one_lead_is_repaired_when_a_step_that_had_handed_it_on_is_taken_out(w):
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), (NEW, "httpRequest"), ("Known?", "filter"), *((s, "httpRequest") for s in STEPS[1:]))
    f.link("Webhook", "Split leads", "Score lead", NEW, "Known?", *STEPS[1:])
    f.ran("Webhook", [{"body": {"leads": FOUR[:1]}}]).ran("Split leads", FOUR[:1], "Webhook", pairs=[{"item": 0}]).ran("Score lead", FOUR[:1], "Split leads").ran(NEW, IDS[:1], "Score lead")
    f.ran("Known?", IDS[:1], NEW).fails(UPD, "Known?", 0).into(w)
    first, second = json.loads(json.dumps(f.raw())), json.loads(json.dumps(f.raw()))
    second["data"]["resultData"]["runData"][UPD][0]["startTime"] = int((T0 + M(5) + timedelta(seconds=1)).timestamp() * 1000)
    second.update(id="7002", retryOf="7001", mode="retry", startedAt=(T0 + M(5)).isoformat(), stoppedAt=(T0 + M(5) + timedelta(seconds=5)).isoformat())
    without("Known?")(second["workflowData"])
    w.n8n.executions.update({"7001": first, "7002": second})
    assert [x for r in w.survey("7002") for x in r.findings if x.recoverable]


def straight(w, **more):
    """Nothing was changed, and every lead can be repaired."""
    retried_after_a_change(w, lambda workflow: None, lambda f: f.ran("Rank", list(reversed(IDS)), NEW, pairs=[{"item": i} for i in (3, 2, 1, 0)]), Rank={"type": "n8n-nodes-base.sort"}, **more)


@pytest.mark.parametrize("hidden", [False, True])
def test_a_step_may_begin_a_moment_before_its_execution_unless_one_shows_nothing(w, hidden):
    """n8n notes the two times one after the other. But when it shows nothing of another retry, the step could be from that one."""
    straight(w)
    w.n8n.executions["7002"]["startedAt"] = (T0 + M(5) + timedelta(seconds=1.5)).isoformat()             # the update began half a second before
    if hidden:
        w.n8n.executions["7003"] = {**w.n8n.executions["7002"], "id": "7003", "startedAt": (T0 + M(4)).isoformat(), "stoppedAt": (T0 + M(4)).isoformat(), "data": None}
    assert nothing_written(w) is hidden
    assert not hidden or all("from another execution, which n8n does not name or shows nothing of" in x.reason for r in w.survey("7002") for x in r.findings)


def test_a_step_that_failed_and_was_repaired_before_the_retry_is_no_obstacle(w):
    """The usual reason for a retry: the step that failed was changed. It has no old result, so nothing can be read wrongly."""
    rank = lambda f: f.ran("Rank", list(reversed(IDS)), NEW, pairs=[{"item": i} for i in (3, 2, 1, 0)])     # noqa: E731
    repaired = lambda workflow: next(n for n in workflow["nodes"] if n["name"] == UPD).update(retryOnFail=True, onError="continueRegularOutput")     # noqa: E731
    retried_after_a_change(w, repaired, rank, Rank={"type": "n8n-nodes-base.sort"})
    assert w.proposed("7002") and not nothing_written(w) and values(w) == [str(x["qualification_score"]) for x in FOUR]


def test_what_a_retry_did_in_a_later_run_of_a_step_is_not_compared_with_the_first_execution(w):
    """Two ways lead to "Score lead", so it runs twice: for leads 1 and 2 before the retry, for 3 and 4 in it."""
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Which", "if"), ("Score lead", "set"), *((s, "httpRequest") for s in STEPS))
    f.link("Webhook", "Split leads", "Which", "Score lead", *STEPS).link("Which", "Score lead", output=1)
    f.ran("Webhook", [{"body": {"leads": FOUR}}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Which", FOUR[:2], "Split leads")
    f.data["Which"][0]["data"]["main"].append([{"json": x, "pairedItem": {"item": i}} for i, x in enumerate(FOUR) if i > 1])
    f.ran("Score lead", FOUR[:2], "Which").ran(NEW, IDS[:2], "Score lead").fails(UPD, NEW, 0).into(w)
    first = json.loads(json.dumps(f.raw()))
    del f.data[UPD]
    f.k += 30000
    f.ran(UPD, IDS[:2], NEW).ran(OWN, IDS[:2], UPD).ran(TSK, IDS[:2], OWN).ran("Score lead", FOUR[2:], "Which", output=1).ran(NEW, IDS[2:], "Score lead", 1).fails(UPD, NEW, 0, 1)
    second = {**json.loads(json.dumps(f.raw("7002"))), "retryOf": "7001", "mode": "retry", "startedAt": (T0 + M(5)).isoformat(), "stoppedAt": (T0 + M(5) + timedelta(seconds=5)).isoformat()}
    w.n8n.executions.update({"7001": first, "7002": second})
    for i in (1, 2):
        w.write(i, FOUR[i - 1], [UPD, OWN, TSK])
    rows = {r.execution.position: [x.recoverable for x in r.findings if x.kind == UPDATE] for r in w.survey("7002")}
    assert rows == {1: [False], 2: [False], 3: [True], 4: [True]}
    batch = w.proposed("7002")
    w.approved_batch("7002")
    w.batches().apply(batch["id"])
    assert values(w) == [str(x["qualification_score"]) for x in FOUR]


def test_a_switched_off_merge_hands_on_what_came_over_its_first_input(w):
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), (NEW, "httpRequest"), ("Which", "if"), ("A", "set"), ("B", "set"), ("Merge", "merge"),
             *((s, "httpRequest") for s in STEPS[1:]), Merge={"disabled": True})
    f.link("Webhook", "Split leads", "Score lead", NEW, "Which", "A", "Merge", *STEPS[1:]).link("Which", "B", output=1).link("B", "Merge")
    f.ran("Webhook", [{"body": {"leads": FOUR}}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Score lead", FOUR, "Split leads").ran(NEW, IDS, "Score lead").ran("Which", IDS[:2], NEW)
    f.data["Which"][0]["data"]["main"].append([{"json": x, "pairedItem": {"item": i}} for i, x in enumerate(IDS) if i > 1])
    f.ran("A", IDS[:2], "Which").ran("B", IDS[2:], "Which", output=1).ran("Merge", IDS[:2], "A")
    f.data["Merge"][0]["source"].append({"previousNode": "B", "previousNodeRun": 0, "previousNodeOutput": 0})
    f.fails(UPD, "Merge", 0).into(w)
    assert {r.execution.position: [x.recoverable for x in r.findings if x.kind == UPDATE] for r in w.survey()} == {1: [True], 2: [True], 3: [False], 4: [False]}


def test_a_step_that_was_switched_off_after_it_ran_is_not_trusted_without_a_retry_either(w):
    """A run from the editor can take over old output too. A switched-off step hands on its input, and this one did not."""
    retried_after_a_change(w, lambda workflow: None)
    only = w.n8n.executions["7001"]
    next(n for n in only["workflowData"]["nodes"] if n["name"] == "Rank")["disabled"] = True
    seen = [x.verification for r in w.survey("7001") for x in r.findings if x.kind == UPDATE]
    assert seen and set(seen) == {UNKNOWN} and nothing_written(w, "7001")


@pytest.mark.parametrize("change", [rank_is(type="n8n-nodes-base.set"), lambda workflow: None])
def test_old_results_that_n8n_does_not_explain_are_not_read(w, change):
    """The steps are five minutes older than the execution, and it names no other. What they ran with is not known, also when "Rank" looks harmless now."""
    retried_after_a_change(w, change)
    only = w.n8n.executions.pop("7002")
    del only["retryOf"]
    w.n8n.executions = {"7001": {**only, "id": "7001", "mode": "trigger"}}
    seen = [x.verification for r in w.survey("7001") for x in r.findings]
    assert seen and set(seen) == {UNKNOWN} and nothing_written(w, "7001")


@pytest.mark.parametrize("gap", [timedelta(0), timedelta(seconds=30)])
def test_every_execution_that_holds_an_old_result_is_compared(w, gap):
    """7003 retries 7002, which retried 7001 after "Rank" was replaced. Neither the order of their start times nor one of them alone decides."""
    retried_after_a_change(w, rank_is(type="n8n-nodes-base.set"))
    third = json.loads(json.dumps(w.n8n.executions["7002"]))
    third.update(id="7003", retryOf="7002", startedAt=(T0 + M(10)).isoformat(), stoppedAt=(T0 + M(10) + timedelta(seconds=5)).isoformat())
    third["data"]["resultData"]["runData"][UPD][0]["startTime"] = int((T0 + M(10) + timedelta(seconds=1)).timestamp() * 1000)
    w.n8n.executions["7003"] = third
    w.n8n.executions["7001"]["startedAt"] = (T0 + M(5) + gap).isoformat()
    assert nothing_written(w, "7003")


def test_a_lead_that_was_refused_before_the_list_is_told_also_after_a_change(w):
    """One lead is on the list, so nothing can be mixed up. But who approves has to know that there was another one."""
    f = Flow(("Webhook", "webhook"), ("List", "splitOut"), ("Enrich", "httpRequest"), ("Rank", "code"), ("Split leads", "filter"), ("Score lead", "set"), *((s, "httpRequest") for s in STEPS))
    f.link("Webhook", "List", "Enrich", "Rank", "Split leads", "Score lead", *STEPS)
    f.ran("Webhook", [{"body": {}}]).ran("List", FOUR[:2], "Webhook", pairs=[{"item": 0}] * 2).ran("Enrich", [FOUR[0], {"error": REFUSED}], "List")
    f.ran("Rank", [{"error": REFUSED}, FOUR[0]], "Enrich").ran("Split leads", FOUR[:1], "Rank", pairs=[{"item": 1}]).ran("Score lead", FOUR[:1], "Split leads")
    f.ran(NEW, IDS[:1], "Score lead").fails(UPD, NEW, 0).into(w)
    first, second = json.loads(json.dumps(f.raw())), json.loads(json.dumps(f.raw()))
    second["data"]["resultData"]["runData"][UPD][0]["startTime"] = int((T0 + M(5) + timedelta(seconds=1)).timestamp() * 1000)
    second.update(id="7002", retryOf="7001", mode="retry", startedAt=(T0 + M(5)).isoformat(), stoppedAt=(T0 + M(5) + timedelta(seconds=5)).isoformat())
    rank_is(type="n8n-nodes-base.set")(second["workflowData"])
    w.n8n.executions.update({"7001": first, "7002": second})
    told = []
    for eid in ("7001", "7002"):
        w.survey(eid)
        ex = w.engine(writes=False).evidence(eid)
        w.engine(writes=False).split(w.policy, ex)
        told.append(ex.refused)
    assert told[0] and told[0] == told[1]
    w.n8n.executions["7001"]["workflowData"] = None                       # this one cannot be read any more. What 7002 shows itself still counts
    rank_is(type="n8n-nodes-base.code")(second["workflowData"])
    ex = w.engine(writes=False).evidence("7002")
    w.engine(writes=False).split(w.policy, ex)
    assert ex.refused == told[0]


ALL_REQUESTS = lambda **new: lambda workflow: [n.update(new) for n in workflow["nodes"] if n["type"].endswith("httpRequest")]      # noqa: E731


@pytest.mark.parametrize("change", [
    ALL_REQUESTS(retryOnFail=True, maxTries=3, waitBetweenTries=5000), ALL_REQUESTS(onError="continueRegularOutput"), ALL_REQUESTS(onError="stopWorkflow"), ALL_REQUESTS(alwaysOutputData=True),
    lambda workflow: (workflow["nodes"].append({"name": "Try it", "type": "n8n-nodes-base.manualTrigger", "parameters": {}}),
                      workflow["connections"].update({"Try it": {"main": [[{"node": "Split leads", "type": "main", "index": 0}]]}})),
    lambda workflow: new_step(workflow, "Score lead", 0, "Wait", UPD, instead=True), lambda workflow: new_step(workflow, "Score lead", 0, "Alert")],
    ids=["Retry On Fail", "go on after an error", "the default written out", "always output", "a manual trigger", "a step put in between", "a new step beside it"])
def test_the_usual_repairs_do_not_stop_a_retry(w, change):
    """Dexraflow itself advises "Retry On Fail" after a 429. It does not decide whose a result is."""
    rank = lambda f: f.ran("Rank", list(reversed(IDS)), NEW, pairs=[{"item": i} for i in (3, 2, 1, 0)])     # noqa: E731
    retried_after_a_change(w, change, rank, Rank={"type": "n8n-nodes-base.sort"})
    batch = w.proposed("7002")
    w.approved_batch("7002")
    w.batches().apply(batch["id"])
    assert values(w) == [str(x["qualification_score"]) for x in FOUR]


def test_a_retry_with_the_same_workflow_or_a_harmless_change_is_still_recovered(w):
    rank = lambda f: f.ran("Rank", list(reversed(IDS)), NEW, pairs=[{"item": i} for i in (3, 2, 1, 0)])     # noqa: E731
    retried_after_a_change(w, rank_is(notes="only a note"), rank, Rank={"type": "n8n-nodes-base.sort"})
    batch = w.proposed("7002")
    w.approved_batch("7002")
    w.batches().apply(batch["id"])
    assert values(w) == [str(x["qualification_score"]) for x in FOUR]


def test_a_step_that_once_worked_for_all_leads_is_not_taken_for_the_first_one_after_a_change(w):
    """With "Execute Once" n8n links the one result to the first lead. Switched off before the retry, nothing in today's workflow says so."""
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), (NEW, "httpRequest"), ("Score lead", "set"), *((s, "httpRequest") for s in STEPS[1:]))
    f.link("Webhook", "Split leads", NEW, "Score lead", *STEPS[1:])
    f.ran("Webhook", [{"body": {"leads": FOUR}}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads")
    f.ran("Score lead", [{"qualification_score": 99, "status": "qualified", "region": "emea"}], NEW, pairs=[{"item": 0}]).fails(UPD, "Score lead", 0).into(w)
    first = json.loads(json.dumps(f.raw()))
    next(n for n in first["workflowData"]["nodes"] if n["name"] == "Score lead")["executeOnce"] = True
    second = json.loads(json.dumps(f.raw()))
    second.update(id="7002", retryOf="7001", mode="retry", startedAt=(T0 + M(5)).isoformat(), stoppedAt=(T0 + M(5) + timedelta(seconds=2)).isoformat())
    second["data"]["resultData"]["runData"][UPD][0]["startTime"] = int((T0 + M(5) + timedelta(seconds=1)).timestamp() * 1000)
    w.n8n.executions.update({"7001": first, "7002": second})
    for eid in ("7001", "7002"):
        assert not [x for r in w.survey(eid) for x in r.findings if x.kind == UPDATE and x.recoverable], eid


def test_a_long_list_of_leads_says_how_many_there_are():
    said = cli._undone([(n, ["Assign owner"], []) for n in range(1, 101)])[0]
    assert "(100 leads: 1, 2, 3," in said and said.endswith("19, 20 and 80 more).")
    assert cli._undone([(3, ["Assign owner"], [])])[0].endswith("(lead 3).") and cli._undone([(3, ["Assign owner"], []), (5, ["Assign owner"], [])])[0].endswith("(leads 3, 5).")
