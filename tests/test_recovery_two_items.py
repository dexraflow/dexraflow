"""One lead with two items in a step, a value from a list that is for all leads, and a lead that was refused in front of the list."""
import pytest
from batch_world import REFUSED, STEPS, BatchWorld, Flow, lead
from recovery_world import T0
from test_recovery_batches import run

from dexraflow.recovery.items import split
from dexraflow.recovery.model import COMPLETE, FAILED, UNKNOWN
from dexraflow.recovery.n8n import normalize

NEW, UPD, OWN, TSK = STEPS
IDS = [{"id": str(1000 + i)} for i in range(1, 5)]
FOUR = [lead(i) for i in range(1, 5)]


def both(w, step, answers, *more, after=()):
    """HubSpot's answer, which has no address, and the lead itself meet in a Merge: two items for each lead."""
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), (NEW, "httpRequest"), ("Both", "merge"), (step, more[0] if more else "httpRequest"), *((s, "httpRequest") for s in after))
    f.link("Webhook", "Split leads", NEW, "Both", step, *after).link("Split leads", "Both")
    f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads")
    f.ran("Both", [*IDS, *FOUR], NEW, pairs=[*({"item": i} for i in range(4)), *({"item": i, "input": 1} for i in range(4))])
    f.data["Both"][0]["source"].append({"previousNode": "Split leads", "previousNodeRun": 0, "previousNodeOutput": 0})
    return f.ran(step, answers, "Both")


def test_a_message_about_something_else_does_not_stand_for_the_one_that_was_refused(tmp_path):
    w = BatchWorld(tmp_path, "slack-message.yaml")
    w.edit("source: Score lead", "source: Split leads")
    sent = [w.slack.add("C0123456789", f"Contract sent to lead{i}@example.com", at=T0)["ts"] for i in range(1, 5)]
    both(w, "Tell the sales channel", [{"error": REFUSED}] * 4 + [{"ok": True, "ts": ts, "channel": "C0123456789"} for ts in sent]).into(w)
    assert not any(r.findings[-1].verification == COMPLETE or r.findings[-1].recoverable for r in w.survey())


def test_one_of_two_values_is_not_chosen_because_it_stands_next_to_the_address(tmp_path):
    w = BatchWorld(tmp_path)
    other = [{"qualification_score": 90, "status": "unqualified", "region": "amer"}] * 4
    both(w, "Score lead", other + FOUR, "set", after=STEPS[1:]).fails(UPD, "Score lead", 4).into(w)
    assert not any(f.recoverable for r in w.survey() for f in r.findings)


def test_a_lead_without_an_address_behind_a_code_step_does_not_hold_up_the_others(tmp_path):
    w = BatchWorld(tmp_path)
    leads = [FOUR[0], {**FOUR[1], "email": ""}, *FOUR[2:]]
    w.batch(leads=leads, fails=(1,), wrote=[])
    e = w.n8n.executions["7001"]
    next(n for n in e["workflowData"]["nodes"] if n["name"] == "Score lead")["type"] = "n8n-nodes-base.code"
    rows = e["data"]["resultData"]["runData"]["Score lead"][0]["data"]["main"][0]
    rows[:] = [{"json": x["json"], "pairedItem": {"item": i}} for i, x in enumerate(rows[::-1])]
    e["data"]["resultData"]["runData"][NEW][0]["data"]["main"][0][:] = [{"json": {"id": i["id"]}, "pairedItem": {"item": k}} for k, i in enumerate(IDS[::-1])]
    assert [any(f.recoverable for f in r.findings) for r in w.survey()] == [True, False, True, True]


@pytest.mark.parametrize("n", [1, 3])
def test_a_place_in_the_list_of_all_leads_is_not_the_value_of_each(tmp_path, n):
    w = BatchWorld(tmp_path)
    w.edit("source: Score lead", "source: Webhook")
    for a in ("qualification_score", "status", "region"):
        w.edit("source." + a, "source.body.leads.0." + a)
    w.batch(leads=FOUR[:n], fails=(1,), wrote=[])
    assert [any(f.recoverable for f in r.findings) for r in w.survey()] == ([True] if n == 1 else [False] * n)


@pytest.mark.parametrize("kind, told", [("httpRequest", True), ("filter", False)])
def test_a_lead_that_was_refused_in_front_of_the_list_is_told(tmp_path, kind, told):
    w = BatchWorld(tmp_path)
    w.edit("source: Score lead", "source: Split leads")
    f = Flow(("Webhook", "webhook"), ("Get leads", "splitOut"), ("Check", kind), ("Split leads", "set"), *((s, "httpRequest") for s in STEPS), Check={"onError": "continueErrorOutput"}).link("Webhook", "Get leads", "Check", "Split leads", *STEPS)
    keep = [0, 2, 3]
    f.ran("Webhook", [{}]).ran("Get leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Check", [FOUR[i] for i in keep], "Get leads", pairs=[{"item": i} for i in keep])
    if told:
        f.data["Check"][0]["data"]["main"].append([{"json": {**FOUR[1], "error": REFUSED}, "pairedItem": {"item": 1}}])
    f.ran("Split leads", [FOUR[i] for i in keep], "Check").ran(NEW, [IDS[i] for i in keep], "Split leads").fails(UPD, NEW, 0).into(w)
    said = run(w, "inspect", "--execution-id", "7001", "--policy", w.path)[1]
    assert ("refused at 'Check'" in said) is told and "example.com" not in said and "3 can be recovered" in said


@pytest.mark.parametrize("before", [True, False])
def test_a_second_value_is_seen_also_when_other_leads_went_another_way(tmp_path, before):
    """The second item of a lead comes through a Code step, and an If in front of it, or behind the Merge, sends the others elsewhere."""
    w, twins = BatchWorld(tmp_path), [{"qualification_score": 90, "status": "unqualified", "region": "amer"}] * 4
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), (NEW, "httpRequest"), ("Which", "if"), ("Rate", "code"), ("Both", "merge"), ("Score lead", "set"), *((s, "httpRequest") for s in STEPS[1:]))
    way = ["Which", "Rate", "Both", "Score lead"] if before else ["Rate", "Both", "Which", "Score lead"]
    f.link("Webhook", "Split leads", NEW).link("Split leads", *way, *STEPS[1:]).link("Which" if before else "Split leads", "Both")
    f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads")
    n, source = (2, "Which") if before else (4, "Split leads")
    if before:
        f.ran("Which", FOUR[:2], "Split leads")
    f.ran("Rate", twins[:n], source)
    f.ran("Both", [*FOUR[:n], *twins[:n]], source, pairs=[*({"item": i} for i in range(n)), *({"item": i, "input": 1} for i in range(n))])
    f.data["Both"][0]["source"].append({"previousNode": "Rate", "previousNodeRun": 0, "previousNodeOutput": 0})
    if not before:
        f.ran("Which", [FOUR[0], twins[0]], "Both", pairs=[{"item": 0}, {"item": 4}])
    f.ran("Score lead", [*FOUR[:2], *twins[:2]] if before else [FOUR[0], twins[0]], "Both" if before else "Which").fails(UPD, "Score lead", 0).into(w)
    assert not any(f.recoverable for r in w.survey() for f in r.findings)


def test_an_item_without_an_address_and_without_the_value_is_no_obstacle(tmp_path):
    w = BatchWorld(tmp_path)
    w.batch(fails=(1,), wrote=[])
    e = w.n8n.executions["7001"]
    next(n for n in e["workflowData"]["nodes"] if n["name"] == "Score lead")["type"] = "n8n-nodes-base.code"
    e["data"]["resultData"]["runData"]["Score lead"][0]["data"]["main"][0].append({"json": {"total": 4}})
    assert [r.findings[0].recoverable for r in w.survey()] == [True] * 4


def test_two_ways_back_to_one_item_are_not_a_circle(tmp_path):
    """The lead and HubSpot's answer meet in a Merge. Whose the answer is must not depend on which step is looked at first."""
    from dexraflow.recovery.items import _Splitter
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), (NEW, "httpRequest"), ("Both", "merge")).link("Webhook", "Split leads", NEW, "Both").link("Split leads", "Both")
    f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(NEW, IDS, "Split leads")
    f.ran("Both", [{**a, **b} for a, b in zip(FOUR, IDS)], "Split leads", pairs=[[{"item": i}, {"item": i, "input": 1}] for i in range(4)])
    f.data["Both"][0]["source"].append({"previousNode": NEW, "previousNodeRun": 0, "previousNodeOutput": 0})
    for first in ("Both", NEW):
        x = _Splitter(f.raw(), "Split leads", ("email",))
        x.known = {a["email"]: {i} for i, a in enumerate(FOUR)}
        x.place((first, 0, 0, 1))
        assert [x.place((NEW, 0, 0, i)) for i in range(4)] == [{i} for i in range(4)]



def leads_of(flow, root):
    return split(normalize(flow.raw(), "x"), root, ("email",))


def test_a_refused_request_of_a_lead_does_not_hide_the_one_that_worked():
    """Two requests for lead 1: the first is refused, the second makes the contact. Only the refused one comes to the list."""
    f = Flow(("Webhook", "webhook"), ("Get leads", "splitOut"), ("Get parts", "splitOut"), (NEW, "httpRequest"), ("Split leads", "set"), (UPD, "httpRequest"), **{NEW: {"onError": "continueErrorOutput"}})
    f.link("Webhook", "Get leads", "Get parts", NEW).link(NEW, "Split leads", output=1).link("Split leads", UPD)
    f.ran("Webhook", [{}]).ran("Get leads", FOUR[:2], "Webhook", pairs=[{"item": 0}] * 2)
    f.ran("Get parts", [FOUR[0], FOUR[0], FOUR[1]], "Get leads", pairs=[{"item": 0}, {"item": 0}, {"item": 1}])
    f.ran(NEW, [IDS[0]], "Get parts", pairs=[{"item": 1}])
    no = [{**FOUR[i], "error": REFUSED} for i in (0, 1)]
    f.data[NEW][0]["data"]["main"].append([{"json": x, "pairedItem": {"item": k}} for x, k in zip(no, (0, 2))])
    f.ran("Split leads", no, NEW, output=1).fails(UPD, "Split leads", 0)
    assert [x.step(NEW).state for x in leads_of(f, "Split leads").leads] == [UNKNOWN, FAILED]


def test_a_lead_that_is_in_the_list_again_without_its_address_is_left_to_a_person():
    """The list is behind a Merge: HubSpot's answer about a lead and the lead itself. Only the second has the address."""
    f = both(None, UPD, None).fails(UPD, "Both", 6)
    del f.data[UPD][0]
    found = leads_of(f, "Both")
    assert not found.leads and [why for _, why in found.unclear][-4:] == ["the batch has this lead more than once"] * 4
