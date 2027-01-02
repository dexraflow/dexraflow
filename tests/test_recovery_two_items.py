"""One lead with two items in a step, a value from a list that is for all leads, and a lead that was refused in front of the list."""
import json

import pytest
from batch_world import REFUSED, STEPS, BatchWorld, Flow, lead
from recovery_world import T0
from test_recovery_batches import run

from dexraflow.recovery.batch import state_of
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


def refused_before(tmp_path, keep, done, size=50):
    """Of four leads those in `keep` are on the list. The step in front of it refused the others."""
    w = BatchWorld(tmp_path, size=size)
    w.edit("source: Score lead", "source: Split leads")
    f = Flow(("Webhook", "webhook"), ("Get leads", "splitOut"), ("Check", "httpRequest"), ("Split leads", "set"), *((s, "httpRequest") for s in STEPS), Check={"onError": "continueErrorOutput"}).link("Webhook", "Get leads", "Check", "Split leads", *STEPS)
    f.ran("Webhook", [{}]).ran("Get leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Check", [FOUR[i] for i in keep], "Get leads", pairs=[{"item": i} for i in keep])
    f.data["Check"][0]["data"]["main"].append([{"json": {**FOUR[i], "error": REFUSED}, "pairedItem": {"item": i}} for i in range(4) if i not in keep])
    f.ran("Split leads", [FOUR[i] for i in keep], "Check").ran(NEW, [IDS[i] for i in keep], "Split leads")
    for step, source in zip(STEPS[1:], STEPS) if done else ():
        f.ran(step, [IDS[i] for i in keep], source)
    (f if done else f.fails(UPD, NEW, 0)).into(w)
    if done:
        w.n8n.executions["7001"].update(status="success", finished=True)
        for i in keep:
            w.write(i + 1, FOUR[i], STEPS[1:])
    return w


@pytest.mark.parametrize("done", [True, False])
@pytest.mark.parametrize("keep", [[0], [0, 2, 3]])
def test_every_command_tells_of_leads_that_were_refused_in_front_of_the_list(tmp_path, keep, done):
    w, words = refused_before(tmp_path, keep, done), f"{4 - len(keep)} item"
    said = {c: run(w, c, "--execution-id", "7001", "--policy", w.path)[1] for c in ("inspect", "plan")}
    said["detect"] = run(w, "detect", "--policy", w.path, "--include-success")[1]
    if not done:
        name = "RB-1" if len(keep) > 1 else "RP-1001"
        said |= {"show": run(w, "show", name)[1], "approve": run(w, "approve", name, say=name)[1]}
    for command, text in said.items():
        assert words in text and "refused at 'Check'" in text and "example.com" not in text.split("refused at")[1].split("\n")[0], command
    assert "shows every outcome." not in said["plan"]
    for c in ("inspect", "plan"):
        assert json.loads(run(w, c, "--execution-id", "7001", "--policy", w.path, "--json")[1])["refused_before_the_list"] == {"Check": 4 - len(keep)}
    assert json.loads(run(w, "detect", "--policy", w.path, "--include-success", "--json")[1])["refused_before_the_list"] == {"7001": {"Check": 4 - len(keep)}}


@pytest.mark.parametrize("keep, size", [([0], 1), ([0, 1, 2, 3], 50)])
def test_nothing_is_said_of_refused_leads_with_a_policy_for_one_or_when_there_were_none(tmp_path, keep, size):
    w = refused_before(tmp_path, keep, True, size)
    code, said = run(w, "plan", "--execution-id", "7001", "--policy", w.path)
    assert (code, "Nothing to recover" in said, "n8n step Check: failed" in said) == ((0, True, False) if len(keep) == 4 else (4, False, True))      # what failed there is named, without saying for whom
    assert not any("refused at" in run(w, *c, "--policy", w.path)[1] for c in (("inspect", "--execution-id", "7001"), ("plan", "--execution-id", "7001"), ("detect", "--include-success")))
    assert "refused_before_the_list" not in run(w, "detect", "--policy", w.path, "--include-success", "--json")[1]


def test_one_lead_whose_lookup_failed_on_its_way_to_the_list_is_not_called_missing(tmp_path):
    """The usual flow for one lead: a lookup is refused, and both of its outputs lead on to the list."""
    w = BatchWorld(tmp_path)
    w.edit("source: Score lead", "source: Split leads")
    f = Flow(("Webhook", "webhook"), ("Check", "httpRequest"), ("Split leads", "set"), *((s, "httpRequest") for s in STEPS), Check={"onError": "continueErrorOutput"})
    f.link("Webhook", "Check", "Split leads", *STEPS).link("Check", "Split leads", output=1)
    f.ran("Webhook", [FOUR[0]]).ran("Check", [{"error": REFUSED}], "Webhook", on=1).ran("Split leads", [FOUR[0]], "Check", output=1).ran(NEW, IDS[:1], "Split leads").fails(UPD, NEW, 0).into(w, 1)
    said = run(w, "plan", "--execution-id", "7001", "--policy", w.path)[1]
    assert "RP-1001" in said and "refused at" not in said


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
    assert not found.leads and [why for _, why in found.unclear][-4:] == ["the batch may have this lead a second time, without its address"] * 4


# ---------------------------------------------------------------- one item in front of the list for several leads, such as a page
NAMELESS = [FOUR[0], {**FOUR[1], "email": ""}, *FOUR[2:]]


def paged(pages, *between, keep=None, steps=STEPS, before="splitOut"):
    """Each page holds a list of leads, and `between` are steps that work on each lead before "Split leads" lists those in `keep`."""
    rows = [x for p in pages for x in p]
    keep, last = range(len(rows)) if keep is None else keep, "Get pages"
    f = Flow(("Webhook", "webhook"), ("Get pages", "httpRequest"), *((b, "splitOut" if not i else "httpRequest") for i, b in enumerate(between)), ("Split leads", "filter" if between else before), *((s, "httpRequest") for s in STEPS))
    f.link("Webhook", "Get pages", *between, "Split leads", *steps).ran("Webhook", [{}]).ran("Get pages", [{"leads": p} for p in pages], "Webhook", pairs=[{"item": 0}] * len(pages))
    of = [{"item": k} for k, p in enumerate(pages) for _ in p]
    for i, b in enumerate(between):
        f.ran(b, rows, last, pairs=None if i else of)
        last = b
    f.ran("Split leads", [rows[i] for i in keep], last, pairs=[{"item": i} for i in keep] if between else of)
    return f.ran(NEW, [{"id": "100" + (rows[i]["email"] or "lead9")[4]} for i in keep], "Split leads").fails(UPD, NEW, 0)


def from_code():
    f = Flow(("Webhook", "webhook"), ("Get rows", "googleSheets"), ("Split leads", "code"), *((s, "httpRequest") for s in STEPS)).link("Webhook", "Get rows", "Split leads", *STEPS)
    f.ran("Webhook", [{}]).ran("Get rows", [{"row": i} for i in range(4)], "Webhook", pairs=[{"item": 0}] * 4).ran("Split leads", NAMELESS, "Get rows", pairs="none")
    return f.ran(NEW, IDS, "Split leads").fails(UPD, NEW, 0)


def from_two_lists():
    f = Flow(("Webhook", "webhook"), ("A", "httpRequest"), ("B", "httpRequest"), ("Split leads", "merge"), *((s, "httpRequest") for s in STEPS)).link("Webhook", "A", "Split leads", *STEPS).link("Webhook", "B", "Split leads")
    f.ran("Webhook", [{}]).ran("A", NAMELESS[:2], "Webhook", pairs=[{"item": 0}] * 2).ran("B", NAMELESS[2:], "Webhook", pairs=[{"item": 0}] * 2)
    f.ran("Split leads", NAMELESS, "A", pairs=[{"item": i % 2, "input": i // 2} for i in range(4)])
    f.data["Split leads"][0]["source"].append({"previousNode": "B", "previousNodeRun": 0, "previousNodeOutput": 0})
    return f.ran(NEW, IDS, "Split leads").fails(UPD, NEW, 0)


def from_aggregate(leads, rows=None):
    rows = rows or leads
    f = Flow(("Webhook", "webhook"), ("Get rows", "httpRequest"), ("All", "aggregate"), ("Split leads", "splitOut"), *((s, "httpRequest") for s in STEPS)).link("Webhook", "Get rows", "All", "Split leads", *STEPS)
    f.ran("Webhook", [{}]).ran("Get rows", rows, "Webhook", pairs=[{"item": 0}] * len(rows)).ran("All", [{"data": leads}], "Get rows", pairs=[[{"item": i} for i in range(len(rows))]])
    return f.ran("Split leads", leads, "All", pairs=[{"item": 0}] * len(leads)).ran(NEW, [{"id": str(1001 + i)} for i in range(len(leads))], "Split leads").fails(UPD, NEW, 0)


@pytest.mark.parametrize("flow", [paged([NAMELESS, []]), paged([NAMELESS[:2], NAMELESS[2:]]), from_code(), from_two_lists(), from_aggregate(NAMELESS)])
def test_a_lead_without_an_address_does_not_stop_those_from_the_same_page(tmp_path, flow):
    w = BatchWorld(tmp_path)
    w.edit("source: Score lead", "source: Split leads")
    flow.into(w)
    assert [state_of(r) for r in w.survey()] == ["recoverable", "unknown", "recoverable", "recoverable"]


@pytest.mark.parametrize("pages, keep, wrong", [([FOUR[:3], FOUR[3:]], None, [1, 2, 3]), ([FOUR[:2], [lead(6), *FOUR[2:]]], [0, 1, 3, 4], [1, 2, 3, 4]), ([FOUR[:3], [lead(6), FOUR[3]]], [0, 1, 2, 4], [1, 2, 3, 4])])
def test_a_place_in_the_list_of_a_page_is_not_the_value_of_each_lead_on_it(tmp_path, pages, keep, wrong):
    w = BatchWorld(tmp_path)
    w.edit("source: Score lead", "source: Get pages")
    for a in ("qualification_score", "status", "region"):
        w.edit("source." + a, "source.leads.0." + a)
    paged(pages, "Rows", keep=keep).into(w)
    assert [r.execution.position for r in w.survey() if not any(f.recoverable for f in r.findings if f.kind == "update_contact_properties")] == wrong


@pytest.mark.parametrize("pages, note, each", [([FOUR[:2], FOUR[2:]], False, False), ([FOUR[:2], FOUR[2:]], True, False), ([[x] for x in FOUR], False, True)])
def test_a_step_that_works_once_for_a_page_is_not_done_for_each_lead_on_it(tmp_path, pages, note, each):
    w = BatchWorld(tmp_path)
    w.edit("source: Score lead", "source: Split leads")
    f = paged(pages, steps=STEPS[:3])
    if note:
        f.nodes.append({"name": "Note", "type": "n8n-nodes-base.set", "typeVersion": 3, "parameters": {}})
        f.link("Get pages", "Note", TSK).ran("Note", [{"n": i} for i in range(len(pages))], "Get pages")
    else:
        f.link("Get pages", TSK)
    f.into(w)
    found = [f for r in w.survey() for f in r.findings if f.kind == "create_follow_up_task"]
    assert [f.recoverable for f in found] == [each] * 4
    assert each or all("once for all leads" in f.reason for f in found)
    assert all(any(f.recoverable for f in r.findings) for r in w.survey())                     # the rest of each lead still is


@pytest.mark.parametrize("pages, keep", [([FOUR[:2], FOUR[2:]], None), ([FOUR[:3], [FOUR[3], lead(6)]], range(4)), ([FOUR[:3], [FOUR[3], {**lead(6), "email": ""}]], range(4))])
def test_a_step_between_the_pages_and_the_list_has_the_value_of_each_lead(tmp_path, pages, keep):
    """In the second and third a filter drops a row that stood on a page next to lead 4. It is another lead, not a second item of that one."""
    w = BatchWorld(tmp_path)
    paged(pages, "Rows", "Score lead", keep=keep).into(w)
    assert [next(f for f in r.findings if f.kind == "update_contact_properties").expected.get("lead_score") for r in w.survey()] == ["51", "52", "53", "54"]
    assert all(r.findings[0].recoverable for r in w.survey())


def test_a_lead_that_a_limit_let_through_keeps_its_own_item(tmp_path):
    w = BatchWorld(tmp_path)
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), ("Only one", "limit"), *((s, "httpRequest") for s in STEPS)).link("Webhook", "Split leads", "Score lead", "Only one", *STEPS)
    f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Score lead", FOUR, "Split leads")
    f.ran("Only one", [FOUR[2]], "Score lead").ran(NEW, [IDS[2]], "Only one").fails(UPD, NEW, 0).into(w)            # the last, and n8n links it to the first
    assert [state_of(r) == "recoverable" for r in w.survey()] == [False, False, True, False]


def test_rows_that_all_leads_were_made_from_are_looked_at_once(monkeypatch):
    from dexraflow.recovery.items import _Splitter
    asked, parents = [], _Splitter.parents
    monkeypatch.setattr(_Splitter, "parents", lambda x, at: asked.append(at) or parents(x, at))
    leads = [lead(i) for i in range(1, 61)]
    assert len(leads_of(from_aggregate(leads), "Split leads").leads) == 60 and len(asked) < 60 * 20


# ---------------------------------------------------------------- what may be done must not be done again, and what is done once not for each
TELL, SAID = "Tell the sales channel", [{"error": REFUSED}] * 4
GOES_ON = {"Tell_the_sales_channel": {"onError": "continueErrorOutput"}}


def tells(tmp_path, flow, sent=0):
    w = BatchWorld(tmp_path, "slack-message.yaml")
    w.edit("source: Score lead", "source: Split leads")
    w.edit("contact: Create contact", "contact: Split leads")
    w.edit("key: hubspot_contact_id", "key: email")
    w.edit("from: contact.id", "from: contact.email")
    for i in range(sent):                                       # what n8n sent. It does not name the lead by its address
        w.slack.add("C0123456789", f"New qualified lead, contact {1001 + i}", at=T0)
    flow.into(w)
    found = w.survey()
    return [f for r in found for f in r.findings if f.kind == "send_channel_message"], found


OK = [{"ok": True, "channel": "C0123456789", "ts": f"17000000{i}.000100"} for i in range(4)]


def import_and_rows(pages, rows="splitOut", last=None):
    """The rows of each page, and HubSpot's answers, which have no address, are put one after the other. The message failed for the rows and worked for the answers."""
    of = [{"item": k} for k, p in enumerate(pages) for _ in p]
    both = "Both" if last else "Split leads"
    f = Flow(("Webhook", "webhook"), ("Get pages", "httpRequest"), ("Rows", rows), ("Import", "httpRequest"), (both, "merge"), *([("Split leads", last)] if last else []), (TELL, "slack"), (UPD, "httpRequest"))
    f.link("Webhook", "Get pages", "Rows", both, *(["Split leads"] if last else []), TELL, UPD).link("Get pages", "Import", both)
    f.ran("Webhook", [{}]).ran("Get pages", [{"leads": p} for p in pages], "Webhook", pairs=[{"item": 0}] * len(pages))
    f.ran("Rows", FOUR, "Get pages", pairs="none" if rows == "code" else of).ran("Import", IDS, "Get pages", pairs=of)
    f.ran(both, [*FOUR, *IDS], "Rows", pairs=[{"item": i, "input": k} for k in (0, 1) for i in range(4)])
    f.data[both][0]["source"].append({"previousNode": "Import", "previousNodeRun": 0, "previousNodeOutput": 0})
    if last:
        f.ran("Split leads", [*FOUR, *IDS], both, pairs="none")
    return f.ran(TELL, SAID + OK, "Split leads").fails(UPD, TELL, 0)


@pytest.mark.parametrize("flow", [import_and_rows([[x] for x in FOUR]), import_and_rows([FOUR[:2], FOUR[2:]]), import_and_rows([FOUR]), import_and_rows([FOUR], "code"),
                                  import_and_rows([[x] for x in FOUR], last="code")])
def test_a_lead_that_is_in_the_list_again_without_its_address_is_not_told_of_twice(tmp_path, flow):
    messages, _ = tells(tmp_path, flow, 4)
    assert not any(f.recoverable for f in messages)


def test_a_row_without_an_address_that_a_merge_enriched_does_not_hold_up_the_others(tmp_path):
    f = Flow(("Webhook", "webhook"), ("Get rows", "splitOut"), ("Lookup", "httpRequest"), ("Split leads", "merge"), (TELL, "slack"), (UPD, "httpRequest"))
    f.link("Webhook", "Get rows", "Split leads", TELL, UPD).link("Get rows", "Lookup", "Split leads")
    f.ran("Webhook", [{}]).ran("Get rows", NAMELESS, "Webhook", pairs=[{"item": 0}] * 4).ran("Lookup", [{"size": 9}] * 4, "Get rows")
    f.ran("Split leads", NAMELESS, "Get rows", pairs=[[{"item": i}, {"item": i, "input": 1}] for i in range(4)])
    f.data["Split leads"][0]["source"].append({"previousNode": "Lookup", "previousNodeRun": 0, "previousNodeOutput": 0})
    messages, _ = tells(tmp_path, f.ran(TELL, SAID, "Split leads").fails(UPD, TELL, 0))
    assert sum(f.recoverable for f in messages) == 3


@pytest.mark.parametrize("kind", ["set", "merge", "code"])
@pytest.mark.parametrize("whose", [FOUR, [lead(i) for i in range(6, 10)]])
def test_a_second_run_in_front_of_the_list_can_have_sent_what_the_first_did_not(tmp_path, kind, whose):
    """`whose`: the second run was about the same leads, or its answers name four others."""
    same = whose is FOUR
    f = Flow(("Webhook", "webhook"), ("Get leads", "splitOut"), ("Again", kind), (TELL, "slack"), ("Split leads", "set"), (UPD, "httpRequest"), **GOES_ON)
    f.link("Webhook", "Get leads", TELL).link(TELL, "Split leads", output=1).link("Get leads", "Again", TELL).link("Split leads", UPD)
    f.ran("Webhook", [{}]).ran("Get leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran(TELL, [{**x, "error": REFUSED} for x in FOUR], "Get leads", on=1)
    f.ran("Split leads", FOUR, TELL, output=1).ran("Again", whose, "Get leads").ran(TELL, OK if same else [{**a, **x} for a, x in zip(OK, whose)], "Again").fails(UPD, "Split leads", 0)
    messages, _ = tells(tmp_path, f, 4 if same else 0)
    assert [f.recoverable for f in messages] == [not same] * 4


@pytest.mark.parametrize("pages, where, each", [([FOUR], "front", False), ([FOUR[:2], FOUR[2:]], "front", False), ([[x] for x in FOUR], "front", True), ([FOUR], "beside", False)])
def test_a_refused_message_for_several_leads_is_not_sent_for_each(tmp_path, pages, where, each):
    f = Flow(("Webhook", "webhook"), ("Get pages", "httpRequest"), (TELL, "slack"), ("Split leads", "splitOut"), (UPD, "httpRequest"), **GOES_ON)
    f.link("Webhook", "Get pages", TELL).link("Split leads", UPD).link(*((TELL, "Split leads") if where == "front" else ("Get pages", "Split leads")), output=int(where == "front"))
    f.ran("Webhook", [{}]).ran("Get pages", [{"leads": p} for p in pages], "Webhook", pairs=[{"item": 0}] * len(pages)).ran(TELL, [{"leads": p, "error": REFUSED} for p in pages], "Get pages", on=1)
    f.ran("Split leads", FOUR, *((TELL, 0, 1) if where == "front" else ("Get pages",)), pairs=[{"item": k} for k, p in enumerate(pages) for _ in p]).fails(UPD, "Split leads", 0)
    messages, found = tells(tmp_path, f)
    assert [f.recoverable for f in messages] == [each] * 4 and (each or all("once for all leads" in f.reason for f in messages))
    assert all(any(f.recoverable for f in r.findings) for r in found)                          # the rest of each lead still is


# ---------------------------------------------------------------- how many were refused in front of the list
def checked(kind, row, keep=(0, 2, 3)):
    """Lead 2 was refused at 'Check'. Its item is `row`. A step hands it on, and a filter drops it."""
    f = Flow(("Webhook", "webhook"), ("Get leads", "splitOut"), ("Check", "httpRequest"), ("Tidy", kind), ("Split leads", "filter"), Check={"onError": "continueRegularOutput"}).link("Webhook", "Get leads", "Check", "Tidy", "Split leads")
    rows = [FOUR[0], {**row, "error": REFUSED}, *FOUR[2:]]
    f.ran("Webhook", [{}]).ran("Get leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Check", rows, "Get leads").ran("Tidy", rows, "Check")
    return f.ran("Split leads", [FOUR[i] for i in keep], "Tidy", pairs=[{"item": i} for i in keep])


@pytest.mark.parametrize("keep", [(0, 2, 3), (0,)])
@pytest.mark.parametrize("row", [{}, FOUR[1], {**FOUR[1], "referred_by": "lead1@example.com"}, {"referred_by": "lead1@example.com"}])
def test_a_refused_lead_is_counted_once_also_when_it_names_another_on_the_list(row, keep):
    assert leads_of(checked("set", row, keep), "Split leads").refused == {"Check": 1}


@pytest.mark.parametrize("n", [1, 4])
def test_a_refused_lookup_beside_the_way_of_a_lead_on_the_list_is_no_missing_lead(n):
    f = Flow(("Webhook", "webhook"), ("Get leads", "splitOut"), ("Lookup", "httpRequest"), ("Split leads", "merge")).link("Webhook", "Get leads", "Split leads").link("Get leads", "Lookup", "Split leads")
    f.ran("Webhook", [{}]).ran("Get leads", FOUR[:n], "Webhook", pairs=[{"item": 0}] * n).ran("Lookup", [{"size": 9}] * (n - 1) + [{"error": REFUSED}], "Get leads")
    f.ran("Split leads", FOUR[:n], "Get leads").data["Split leads"][0]["source"].append({"previousNode": "Lookup", "previousNodeRun": 0, "previousNodeOutput": 0})
    assert leads_of(f, "Split leads").refused == {}


# ---------------------------------------------------------------- one lead in two rows, each with its address
TWICE = [*FOUR[:3], FOUR[0]]


def two_rows(shape):
    """The message was sent for the first row of lead 1 and refused for the second. What was made for the first has no address."""
    no, on = [{"json": {**TWICE[i], "error": REFUSED}, "pairedItem": {"item": i}} for i in (1, 2, 3)], {"onError": "continueErrorOutput"}
    if shape == "front":                                        # only the refused rows come to the list
        f = Flow(("Webhook", "webhook"), ("Get rows", "splitOut"), (TELL, "slack"), ("Split leads", "set"), (UPD, "httpRequest"), **GOES_ON)
        f.link("Webhook", "Get rows", TELL).link(TELL, "Split leads", output=1).link("Split leads", UPD)
        f.ran("Webhook", [{}]).ran("Get rows", TWICE, "Webhook", pairs=[{"item": 0}] * 4).ran(TELL, OK[:1], "Get rows").data[TELL][0]["data"]["main"].append(no)
        return f.ran("Split leads", TWICE[1:], TELL, output=1).fails(UPD, "Split leads", 0)
    if shape == "code":                                         # a Code step puts the refused rows back
        f = Flow(("Webhook", "webhook"), ("Get rows", "splitOut"), ("Check", "httpRequest"), ("Split leads", "code"), (TELL, "slack"), (UPD, "httpRequest"), Check={"onError": "continueRegularOutput"})
        f.link("Webhook", "Get rows", "Check", "Split leads", TELL, UPD).ran("Webhook", [{}]).ran("Get rows", TWICE, "Webhook", pairs=[{"item": 0}] * 4)
        f.ran("Check", [{"id": "1"}, *[{"error": REFUSED}] * 3], "Get rows").ran("Split leads", [{"id": "1"}, *TWICE[1:]], "Check")
    else:                                                       # a Merge puts what was refused behind what worked
        f = Flow(("Webhook", "webhook"), ("Get rows", "splitOut"), ("Check", "httpRequest"), ("Split leads", "merge"), (TELL, "slack"), (UPD, "httpRequest"), Check=on)
        f.link("Webhook", "Get rows", "Check", "Split leads", TELL, UPD).link("Check", "Split leads", output=1)
        f.ran("Webhook", [{}]).ran("Get rows", TWICE, "Webhook", pairs=[{"item": 0}] * 4).ran("Check", [{"id": "1"}], "Get rows").data["Check"][0]["data"]["main"].append(no)
        f.ran("Split leads", [{"id": "1"}, *TWICE[1:]], "Check", pairs=[{"item": 0}, *({"item": i, "input": 1} for i in range(3))])
        f.data["Split leads"][0]["source"].append({"previousNode": "Check", "previousNodeRun": 0, "previousNodeOutput": 1})
    return f.ran(TELL, OK[:1] + SAID[1:], "Split leads").fails(UPD, TELL, 1)


@pytest.mark.parametrize("shape", ["front", "merge", "code"])
def test_what_was_sent_for_one_row_of_a_lead_is_not_sent_for_its_other_row(tmp_path, shape):
    _, found = tells(tmp_path, two_rows(shape), 1)
    assert {r.execution.address: any(f.recoverable for f in r.findings if f.kind == "send_channel_message") for r in found if r.execution.address} == (
        {f"lead{i}@example.com": i > 1 for i in ((2, 3, 1) if shape == "front" else (2, 3))})


def test_a_row_that_was_there_twice_and_was_dropped_is_no_obstacle(tmp_path):
    """Nothing was refused in front of the list, so each lead keeps its own item there, and its value."""
    w = BatchWorld(tmp_path)
    w.edit("source: Score lead", "source: Get rows")
    f = Flow(("Webhook", "webhook"), ("Get rows", "splitOut"), ("Split leads", "removeDuplicates"), *((s, "httpRequest") for s in STEPS)).link("Webhook", "Get rows", "Split leads", *STEPS)
    f.ran("Webhook", [{}]).ran("Get rows", TWICE, "Webhook", pairs=[{"item": 0}] * 4).ran("Split leads", FOUR[:3], "Get rows").ran(NEW, IDS[:3], "Split leads").fails(UPD, NEW, 0).into(w, 3)
    assert [r.findings[0].expected.get("lead_score") for r in w.survey() if r.findings[0].recoverable] == ["51", "52", "53"]


def test_a_page_that_names_one_of_its_leads_does_not_make_that_lead_one_without_an_address():
    f = Flow(("Webhook", "webhook"), ("Get pages", "httpRequest"), ("Split leads", "splitOut"), (UPD, "httpRequest")).link("Webhook", "Get pages", "Split leads", UPD)
    f.ran("Webhook", [{}]).ran("Get pages", [{"email": "lead1@example.com"}, {"email": "lead4@example.com"}], "Webhook", pairs=[{"item": 0}] * 2)
    f.ran("Split leads", NAMELESS, "Get pages", pairs=[{"item": 0}] * 3 + [{"item": 1}]).fails(UPD, "Split leads", 0)
    assert [x.position for x in leads_of(f, "Split leads").leads] == [1, 3, 4]


@pytest.mark.parametrize("second", [True, False])
def test_a_loop_beside_the_list_holds_all_leads_also_when_one_item_started_its_next_round(tmp_path, second):
    """Lead 1 is refused in the loop. A second way into the loop, with one item, starts the round of lead 2, and only that lead is scored."""
    w = BatchWorld(tmp_path)
    rows = [{"email": x["email"]} for x in FOUR[:3]] if second else [{"email": FOUR[1]["email"]}]
    f = Flow(("Webhook", "webhook"), ("Get rows", "splitOut"), ("Loop", "splitInBatches"), ("Check", "httpRequest"), ("Score lead", "set"), ("Split leads", "splitOut"), *((s, "httpRequest") for s in STEPS), Check={"onError": "continueErrorOutput"})
    f.link("Webhook", "Get rows", "Loop").link("Webhook", "Loop").link("Webhook", "Split leads", *STEPS).link("Loop", "Check", output=1).link("Check", "Score lead", "Loop")
    f.ran("Webhook", [{}]).ran("Get rows", rows, "Webhook", pairs=[{"item": 0}] * len(rows)).ran("Loop", rows[:1], "Get rows", on=1)
    if second:
        def over(i):
            return [{"item": i, "sourceOverwrite": {"previousNode": "Get rows", "previousNodeOutput": 0, "previousNodeRun": 0}}]
        f.ran("Check", [{"error": REFUSED}], "Loop", output=1, on=1).ran("Loop", rows[1:2], "Webhook", on=1, pairs=over(1)).ran("Check", [{"id": "9"}], "Loop", run=1, output=1)
        f.ran("Score lead", FOUR[1:2], "Check", run=1).ran("Loop", rows[2:], "Score lead", on=1, pairs=over(2)).ran("Check", [{"error": REFUSED}], "Loop", run=2, output=1, on=1)
    else:                                                       # the control: one item is one for all leads, as before
        f.ran("Check", [{"id": "9"}], "Loop", output=1).ran("Score lead", FOUR[1:2], "Check").ran("Loop", rows, "Score lead", pairs=[{"item": 0}])
    f.ran("Split leads", FOUR[:3], "Webhook", pairs=[{"item": 0}] * 3).ran(NEW, IDS[:3], "Split leads").fails(UPD, NEW, 0).into(w, 3)
    assert [any(x.recoverable and "lead_score" in x.expected for x in r.findings) for r in w.survey()] == [not second] * 3


# ---------------------------------------------------------------- one row without an address must not hold up a batch in which nobody is twice
def test_a_loop_that_brings_no_item_twice_does_not_hold_up_the_others(tmp_path):
    """A Code node before the loop, one row a round, one way back."""
    f = Flow(("Webhook", "webhook"), ("Rows", "code"), ("Loop", "splitInBatches"), ("Enrich", "httpRequest"), ("Split leads", "set"), (TELL, "slack"), (UPD, "httpRequest"))
    f.link("Webhook", "Rows", "Loop", "Split leads", TELL, UPD).link("Loop", "Enrich", output=1).link("Enrich", "Loop")
    f.ran("Webhook", [{}, {}]).ran("Rows", NAMELESS, "Webhook", pairs="none")
    for i, x in enumerate(NAMELESS):
        f.ran("Loop", [x], *(("Enrich", i - 1) if i else ("Rows", 0)), on=1, pairs=[{"item": i, "sourceOverwrite": {"previousNode": "Rows", "previousNodeRun": 0, "previousNodeOutput": 0}}]).ran("Enrich", [x], "Loop", i, 1)
    f.ran("Loop", NAMELESS, "Enrich", 3, pairs=[{"item": 0, "sourceOverwrite": {"previousNode": "Enrich", "previousNodeRun": i, "previousNodeOutput": 0}} for i in range(4)])
    messages, _ = tells(tmp_path, f.ran("Split leads", NAMELESS, "Loop", 4).ran(TELL, SAID, "Split leads").fails(UPD, TELL, 0))
    assert sum(m.recoverable for m in messages) == 3


@pytest.mark.parametrize("through", [False, True])
def test_a_loop_with_two_ways_back_can_have_a_lead_twice(tmp_path, through):
    """The row and HubSpot's answer about it, which has no address, each go back into the loop. `through`: over one last step."""
    ways = ("Enrich", "Import")
    f = Flow(("Webhook", "webhook"), ("Rows", "code"), ("Loop", "splitInBatches"), *((w, "httpRequest") for w in ways), ("Tidy", "set"), ("Split leads", "set"), (TELL, "slack"), (UPD, "httpRequest"))
    f.link("Webhook", "Rows", "Loop", "Split leads", TELL, UPD)
    f.ran("Webhook", [{}, {}]).ran("Rows", FOUR, "Webhook", pairs="none").ran("Loop", FOUR, "Rows", on=1).ran("Enrich", FOUR, "Loop", 0, 1).ran("Import", IDS, "Loop", 0, 1)
    for r, (w, rows) in enumerate(zip(ways, (FOUR, IDS))):
        f.link("Loop", w, output=1).link(w, *(["Tidy"] if through else []), "Loop")
        if through:
            f.ran("Tidy", rows, w)
        back = ("Tidy", r) if through else (w, 0)
        f.ran("Loop", *(([*FOUR, *IDS], *back) if r else ([], *back)), pairs=[{"item": i, "sourceOverwrite": {"previousNode": "Tidy" if through else k, "previousNodeRun": n if through else 0, "previousNodeOutput": 0}} for n, k in enumerate(ways) for i in range(4)])
    f.ran("Split leads", [*FOUR, *IDS], "Loop", 2).ran(TELL, SAID + OK, "Split leads").fails(UPD, TELL, 0)
    messages, _ = tells(tmp_path, f, 4)
    assert not any(m.recoverable for m in messages)


def test_a_merge_in_a_loop_can_have_a_lead_twice(tmp_path):
    """Each round puts HubSpot's answer behind the row it is about."""
    f = Flow(("Webhook", "webhook"), ("Rows", "code"), ("Loop", "splitInBatches"), ("Import", "httpRequest"), ("Both", "merge"), ("Split leads", "set"), (TELL, "slack"), (UPD, "httpRequest"))
    f.link("Webhook", "Rows", "Loop", "Split leads", TELL, UPD).link("Loop", "Import", output=1).link("Import", "Both", "Loop").link("Loop", "Both", output=1)
    f.ran("Webhook", [{}, {}]).ran("Rows", FOUR, "Webhook", pairs="none").ran("Loop", FOUR, "Rows", on=1).ran("Import", IDS, "Loop", 0, 1)
    f.ran("Both", [*FOUR, *IDS], "Loop", 0, 1, pairs=[{"item": i, "input": k} for k in (0, 1) for i in range(4)])
    f.data["Both"][0]["source"].append({"previousNode": "Import", "previousNodeRun": 0, "previousNodeOutput": 0})
    f.ran("Loop", [*FOUR, *IDS], "Both").ran("Split leads", [*FOUR, *IDS], "Loop", 1).ran(TELL, SAID + OK, "Split leads").fails(UPD, TELL, 0)
    messages, _ = tells(tmp_path, f, 4)
    assert not any(m.recoverable for m in messages)


@pytest.mark.parametrize("answers", [[{"region": "emea", "owner": 7}], IDS])
def test_what_is_only_a_doubt_is_not_said_as_a_fact(answers):
    """One lookup for all rows, and a Merge. n8n shows the same for the owner of a region and for answers about each lead, so the row without an address can be any of them."""
    f = Flow(("Webhook", "webhook"), ("Rows", "splitOut"), ("Get owners", "httpRequest"), ("Split leads", "merge"), Get_owners={"executeOnce": True}).link("Webhook", "Rows", "Split leads").link("Rows", "Get owners", "Split leads")
    f.ran("Webhook", [{}]).ran("Rows", NAMELESS, "Webhook", pairs=[{"item": 0}] * 4).ran("Get owners", answers, "Rows", pairs=[{"item": 0}] * len(answers))
    f.ran("Split leads", NAMELESS, "Rows", pairs=[[{"item": i}, {"item": i % len(answers), "input": 1}] for i in range(4)])
    f.data["Split leads"][0]["source"].append({"previousNode": "Get owners", "previousNodeRun": 0, "previousNodeOutput": 0})
    found = leads_of(f, "Split leads")
    assert not found.leads and [n for n, why in found.unclear if why == "the batch may have this lead a second time, without its address"] == [1, 3, 4]


@pytest.mark.parametrize("keeps", [True, False])
@pytest.mark.parametrize("row, each", [({}, True), ({"contacts": [{"email": "lead2@example.com"}]}, False)])
def test_a_message_for_one_lead_stays_its_own_when_a_later_search_found_two(tmp_path, keeps, row, each):
    """The item that was refused has the lead's address, with "continue on fail" only the one before it. With other leads in it, it was a message about them too."""
    rows, hits = [{**FOUR[0], **row}, *FOUR[1:]], [0, 0, 1, 2, 3]
    f = Flow(("Webhook", "webhook"), ("Rows", "splitOut"), (TELL, "slack"), ("Search", "httpRequest"), ("Hits", "splitOut"), ("Split leads", "filter"), (UPD, "httpRequest"), Search={"parameters": {"method": "GET"}}, **GOES_ON)
    f.link("Webhook", "Rows", TELL).link(TELL, "Search", output=1).link("Search", "Hits", "Split leads", UPD)
    f.ran("Webhook", [{}]).ran("Rows", rows, "Webhook", pairs=[{"item": 0}] * 4).ran(TELL, [{**(x if keeps else {}), "error": REFUSED} for x in rows], "Rows", on=1)
    f.ran("Search", [{"results": [{}] * (2 - bool(i))} for i in range(4)], TELL, output=1).ran("Hits", [FOUR[i] for i in hits], "Search", pairs=[{"item": i} for i in hits])
    f.ran("Split leads", FOUR, "Hits", pairs=[{"item": i} for i in (0, 2, 3, 4)]).fails(UPD, "Split leads", 0)
    messages, _ = tells(tmp_path, f)
    assert [m.recoverable for m in messages] == [each, True, True, True]
