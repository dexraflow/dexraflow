"""Batches that are easy to get wrong: other shapes of workflow, one contact behind two leads, and what goes wrong while a batch is applied."""
import json
import threading
import time
from datetime import timedelta

import pytest
from batch_world import REFUSED, STEPS, BatchWorld, Flow, lead
from recovery_world import ERROR_401, T0, TIMEOUT
from test_recovery_batches import run

from dexraflow.recovery import alerts, cli
from dexraflow.recovery import ledger as L
from dexraflow.recovery.batch import FINE, TO_RECOVER, UNSURE, state_of
from dexraflow.recovery.items import addresses, split
from dexraflow.recovery.model import CONFLICTED, MESSAGE, REPORTED_SUCCESS, TASK, UNKNOWN, UPDATE
from dexraflow.recovery.n8n import normalize
from dexraflow.testing.recovery_sim import CRASH, Crash, FakeResponse, Fault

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
    assert [x.step(TSK).state for x in out.leads] == [REPORTED_SUCCESS, UNKNOWN, UNKNOWN, UNKNOWN]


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
