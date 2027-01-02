"""The follow-up task: known by the id in n8n's record, with a title made of the lead's values, a due date, and other tasks on the contact."""
import json
from datetime import datetime, timedelta

import pytest
from batch_world import BatchWorld
from recovery_world import NODES, T0, World
from test_recovery_batches import run

from dexraflow.recovery import ledger as L
from dexraflow.recovery import policy as policies
from dexraflow.recovery.engine import Refused
from dexraflow.recovery.model import COMPLETE, CONFLICTED, INCOMPLETE, OWNER, TASK, UNKNOWN, digest
from dexraflow.recovery.policy import PolicyError
from dexraflow.testing.recovery_sim import AFTER, BEFORE, CRASH, Crash, Fault

FIXED = "subject: Follow up with the new lead    # the same text the n8n node uses"
PARTS = "subject_parts: [{text: Follow up with}, {from: source.name}]"
STEP = "Create follow-up task"
DAY = timedelta(days=1)


def world(tmp_path, words=FIXED, **lead):
    """One lead. The properties, the owner and the task were never written."""
    w = World(tmp_path, "full-handoff.yaml")
    w.edit(FIXED, words)
    w.ran(lead=lead)
    return w


def task(w, eid="7001"):
    return next(f for f in w.look(eid) if f.kind == TASK)


def only(w):
    (row,) = w.hubspot.tasks.values()
    return row["properties"]


def reported(w, *answers, eid="7001", step=STEP):
    """n8n's record says that the steps after the failed one worked, and the task's step gave these answers."""
    data = w.n8n.executions[eid]["data"]["resultData"]["runData"]
    for name, items in ((NODES[4], [{"id": "555"}]), (NODES[5], [{"id": "555"}]), (step, answers)):
        data[name] = [{"startTime": 1, "executionTime": 1, "executionStatus": "success", "data": {"main": [[{"json": x} for x in items]]}}]


def shapes(tid, title):
    return [{"id": tid, "properties": {"hs_task_subject": title}}, {"body": {"id": tid, "properties": {"hs_task_subject": title}}}, {"id": tid},
            {"engagement": {"id": int(tid)}, "metadata": {"subject": title}}, {"body": {"engagement": {"id": int(tid)}, "metadata": {"subject": title}}}]


# ---------------------------------------------------------------- the id in n8n's record
@pytest.mark.parametrize("shape", range(5))
def test_a_task_under_another_title_is_known_by_the_id_in_n8ns_record(tmp_path, shape):
    w = world(tmp_path)
    tid = w.hubspot.add_task("555", "Call Zoë O’Neil today", at=T0 + timedelta(seconds=6))
    reported(w, shapes(tid, "Call Zoë O’Neil today")[shape])
    f = task(w)
    assert f.verification == COMPLETE and "by the id in n8n's record" in f.reason


def test_an_id_that_is_not_on_the_contact_is_never_done_and_never_made_again(tmp_path):
    w = world(tmp_path)
    tid = w.hubspot.add_task("777", "Call them", at=T0 + timedelta(seconds=6))          # on another contact
    reported(w, shapes(tid, "Call them")[0])
    f = task(w)
    assert (f.verification, f.recoverable, f.human_required) == (UNKNOWN, False, True) and "the contact has no such task now" in f.reason


def test_without_an_id_another_title_stays_a_question_and_the_other_task_is_named(tmp_path):
    w = world(tmp_path)
    w.hubspot.add_task("555", "Call them today", at=T0 + timedelta(seconds=6))
    reported(w, {"ok": True})
    f = task(w)
    assert f.verification == UNKNOWN and "1 other task" in f.reason


def test_the_id_from_the_run_before_a_retry_counts(tmp_path):
    w = world(tmp_path)
    tid = w.hubspot.add_task("555", "Call them", at=T0 + timedelta(seconds=6))
    reported(w, shapes(tid, "Call them")[0])
    w.ran("7002", started=T0 + timedelta(minutes=1), retryOf="7001", mode="retry")
    assert task(w, "7002").verification == COMPLETE


def test_an_id_of_a_task_and_our_own_one_are_two(tmp_path):
    w = world(tmp_path)
    tid = w.hubspot.add_task("555", "Call them", at=T0 + timedelta(seconds=6))
    w.hubspot.add_task("555", "Follow up with the new lead", at=T0 + timedelta(seconds=7))
    reported(w, shapes(tid, "Call them")[0])
    assert task(w).verification == CONFLICTED


def test_in_a_batch_each_contact_counts_only_its_own_task(tmp_path):
    """The ids of the whole batch are known. HubSpot says whose task it is, and the lead without one is not called done."""
    w = BatchWorld(tmp_path)
    w.edit("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    w.batch(3, fails=(), goes_on=True)
    items = w.n8n.executions["7001"]["data"]["resultData"]["runData"][STEP][0]["data"]["main"][0]
    for item, (tid, row) in zip(items, w.hubspot.tasks.items()):
        row["properties"]["hs_task_subject"] = f"Call lead {tid}"
        item["json"] = {"id": tid, "properties": {}}
    lost = list(w.hubspot.tasks)[1]
    del w.hubspot.tasks[lost]
    found = [next(f for f in r.findings if f.kind == TASK) for r in w.survey()]
    assert [f.verification for f in found] == [COMPLETE, UNKNOWN, COMPLETE] and "has the id" not in found[1].reason


# ---------------------------------------------------------------- a title made of values
@pytest.mark.parametrize("name", ["Ada Example", "Zoë O’Neil-Łuć", "D'Arcy & Sons <x>", "李 小龙", "Ada  Mary\tExample"])
def test_the_title_has_the_leads_name_and_is_what_is_approved_and_written(tmp_path, name):
    w = world(tmp_path, PARTS, name=name)
    title = "Follow up with " + " ".join(name.split())
    plan = w.approved()
    assert plan["body"]["actions"][2]["expected"] == {"subject": title, "body": "Qualified lead. Reply within one business day.", "subject_parts": "Follow up with + source.name"}
    assert json.dumps(title, ensure_ascii=False)[1:-1] in run(w, "show", f"RP-{plan['id']}")[1]
    assert w.engine().apply(plan["id"])["status"] == L.DONE and only(w)["hs_task_subject"] == title
    assert task(w).verification == COMPLETE


@pytest.mark.parametrize("parts, title", [
    ('[{from: source.name}, {text: ": new lead"}]', "Ada: new lead"), ('[{text: "New lead ("}, {from: source.name}, {text: ")"}]', "New lead (Ada)"),
    ('[{text: "Call"}, {from: source.name}, {text: "in"}, {from: source.region}]', "Call Ada in emea"), ('[{text: "Call"}]', "Call")])
def test_parts_are_joined_as_a_person_would_write_it(tmp_path, parts, title):
    w = world(tmp_path, f"subject_parts: {parts}", name="Ada")
    assert task(w).expected["subject"] == title


def test_a_name_that_begins_with_a_dot_keeps_its_space(tmp_path):
    assert task(world(tmp_path, PARTS, name=".NET Example")).expected["subject"] == "Follow up with .NET Example"


@pytest.mark.parametrize("name", ["zoe\u0308  o'neil", "ZOË O’NEIL"])
def test_the_same_title_in_another_spelling_is_the_same_task(tmp_path, name):
    w = world(tmp_path, PARTS, name="Zoë O’Neil")
    w.hubspot.add_task("555", f"Follow up with {name}", at=T0 + timedelta(seconds=6))
    assert task(w).verification == COMPLETE


def test_words_that_only_look_alike_without_their_spaces_are_two_titles(tmp_path):
    w = world(tmp_path, 'subject: Re sign the contract')
    w.hubspot.add_task("555", "Resign the contract", at=T0 + timedelta(seconds=6))
    assert task(w).verification == INCOMPLETE


@pytest.mark.parametrize("lead", [{}, {"name": ""}, {"name": None}, {"name": " "}, {"name": "\t"}, {"name": "\u00a0"}, {"name": "\u200b"}, {"name": "\u3164"}, {"name": "\u2800 \ufe0f"}, {"name": ["Ada"]}])
def test_a_title_without_its_value_is_not_known(tmp_path, lead):
    f = task(world(tmp_path, PARTS, **lead))
    assert f.verification == UNKNOWN and not f.recoverable


@pytest.mark.parametrize("name", ["", " ", "\u200b", "\u3164", "\u2800"])
def test_a_part_that_may_be_empty_is_left_out_and_the_plan_says_so(tmp_path, name):
    w = world(tmp_path, PARTS.replace("source.name}", "source.name, when_empty: leave_out}"), name=name)
    plan = w.planned()
    assert plan["body"]["actions"][2]["expected"]["subject"] == "Follow up with"
    assert [(x["kind"], x["field"], x["because"]) for x in plan["body"]["left_out"]] == [(TASK, "source.name", "empty")]
    assert "source.name is left out: source.name is empty" in run(w, "show", f"RP-{plan['id']}")[1]


def test_a_title_of_nothing_is_not_known(tmp_path):
    f = task(world(tmp_path, "subject_parts: [{from: source.name, when_empty: leave_out}]", name=""))
    assert f.verification == UNKNOWN and "no part of the task's subject has a value" in f.reason


def test_a_name_that_was_corrected_for_a_retry_does_not_lead_to_a_second_task(tmp_path):
    w = world(tmp_path, PARTS, name="Ada Exmaple")
    w.engine().apply(w.approved()["id"])                          # the task has the old name, and Dexraflow's mark
    w.ran("7002", started=T0 + timedelta(minutes=1), retryOf="7001", mode="retry", lead={"name": "Ada Example"})
    assert task(w, "7002").verification == COMPLETE
    w.hubspot.tasks.clear()                                       # and somebody deletes it: a decision, under either name
    f = task(w, "7002")
    assert not f.recoverable and f.verification in (UNKNOWN, CONFLICTED)


def test_a_task_that_was_only_seen_is_remembered_under_a_corrected_name(tmp_path):
    """Somebody made it, and deleted it. Dexraflow never wrote anything here."""
    w = world(tmp_path, PARTS, name="Ada Exmaple")
    w.hubspot.add_task("555", "Follow up with Ada Exmaple", at=T0 + timedelta(seconds=6))
    assert task(w).verification == COMPLETE
    w.hubspot.tasks.clear()
    w.ran("7002", started=T0 + timedelta(minutes=1), retryOf="7001", mode="retry", lead={"name": "Ada Example"})
    assert not task(w, "7002").recoverable


def test_a_name_that_was_corrected_in_hubspot_is_found_by_its_id_or_shown(tmp_path):
    """n8n made the task with the old name, and a person put the name right in the title."""
    w = world(tmp_path, PARTS, name="Ada Exmaple")
    tid = w.hubspot.add_task("555", "Follow up with Ada Example", at=T0 + timedelta(seconds=6))
    f = task(w)
    assert f.verification == INCOMPLETE and any("please check: the contact has 1 other task" in e for e in f.evidence)
    reported(w, {"id": tid, "properties": {}})
    assert task(w).verification == COMPLETE


TITLE = "subject_parts: [{text: Follow up with the new lead}, {from: source.nope, when_empty: leave_out}]"
OTHER_VALUE = PARTS.replace("source.name", "lead.name")


@pytest.mark.parametrize("renamed", [False, True])
@pytest.mark.parametrize("old, new", [(FIXED, TITLE), (TITLE, FIXED), (PARTS, OTHER_VALUE)])
def test_a_task_that_was_seen_is_remembered_when_the_policy_makes_the_same_title_another_way(tmp_path, old, new, renamed):
    """Somebody made it, and deleted it. That the policy is written in new words makes no second one."""
    w = world(tmp_path, old, name="Ada")
    w.hubspot.add_task("555", "Follow up with Ada" if old == PARTS else "Follow up with the new lead", at=T0 + timedelta(seconds=6))
    w.n8n.executions["7001"]["data"]["resultData"]["runData"][NODES[0]][0]["data"]["main"][0][0]["json"]["name"] = "Ada"
    assert task(w).verification == COMPLETE
    w.hubspot.tasks.clear()
    w.edit(old, new)
    if renamed:
        w.edit("policy: ", "policy: renamed_")
    f = task(w)
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "at an earlier look, and is not listed now" in f.reason


def test_both_names_of_a_task_are_noted_when_it_is_there(tmp_path):
    """First the policy has a fixed title, then one of parts, then the lead's name is corrected."""
    w = world(tmp_path, FIXED.replace("the new lead ", "Ada Exmaple "), name="Ada Exmaple")
    w.hubspot.add_task("555", "Follow up with Ada Exmaple", at=T0 + timedelta(seconds=6))
    assert task(w).verification == COMPLETE
    w.edit(FIXED.replace("the new lead ", "Ada Exmaple "), PARTS)
    assert task(w).verification == COMPLETE
    w.hubspot.tasks.clear()
    w.ran("7002", started=T0 + timedelta(minutes=1), retryOf="7001", mode="retry", lead={"name": "Ada Example"})
    assert not task(w, "7002").recoverable


# ---------------------------------------------------------------- another task
def test_a_task_by_hand_with_another_title_is_shown_to_whoever_approves(tmp_path):
    w = world(tmp_path)
    w.hubspot.add_task("555", "Rang her, all good", at=T0 + timedelta(minutes=20))
    w.hubspot.add_task("555", "From last year", at=T0 - 300 * DAY)
    plan = w.planned()
    for text in (run(w, "show", f"RP-{plan['id']}")[1], json.dumps(plan)):
        assert "please check: the contact has 1 other task from after this execution began, with another title" in text
    assert "Rang her" not in json.dumps(plan)                     # a title can hold anything. That there is one is enough


def test_the_server_shows_the_title_the_due_date_and_the_other_task_too(tmp_path):
    pytest.importorskip("psycopg2")
    pytest.importorskip("fastapi")
    from dexraflow.server import views
    w = world(tmp_path, PARTS + "\n    due_in_days: 1", name="Ada")
    w.hubspot.add_task("555", "Rang her", at=T0 + timedelta(minutes=20))
    change = views.review(w.planned())["changes"][2]
    assert change["writes"][0] == 'create the task "Follow up with Ada" for owner 101' and "due 24 hours (1 day) after it is made" in change["writes"]
    assert any("please check: the contact has 1 other task" in x for x in change["evidence"])


def test_another_task_that_comes_after_the_plan_stops_it_before_anything_is_written(tmp_path):
    w = world(tmp_path)
    w.hubspot.add_task("555", "An older one", at=T0 + timedelta(minutes=5))
    plan = w.approved()
    w.now += timedelta(minutes=2)
    w.hubspot.add_task("555", "Call her", at=w.now)
    w.now += timedelta(minutes=2)
    with pytest.raises(Refused, match="another task was made on the contact after the plan"):
        w.engine().apply(plan["id"])
    assert not w.hubspot.writes
    again = w.approved()
    assert "2 other tasks" in json.dumps(again) and w.engine().apply(again["id"])["status"] == L.DONE


def test_a_task_that_hubspot_itself_makes_when_the_owner_is_set_does_not_stop_the_plan(tmp_path):
    w = world(tmp_path)
    plan, answer = w.approved(), w.hubspot.answer
    w.now += timedelta(minutes=2)

    def then(method, path, kw):
        r = answer(method, path, kw)
        if method == "PATCH" and "hubspot_owner_id" in kw["json"]["properties"]:
            w.hubspot.add_task("555", "Welcome your new lead")
        return r
    w.hubspot.answer = then
    assert w.engine().apply(plan["id"])["status"] == L.DONE and len(w.hubspot.tasks) == 2


# ---------------------------------------------------------------- the due date
@pytest.mark.parametrize("words, days, line", [("", 0, None), ("\n    due_in_days: 0", 0, "due at once"), ("\n    due_in_days: 1", 1, "due 24 hours (1 day) after it is made"), ("\n    due_in_days: 3", 3, "due 72 hours (3 days) after it is made")])
def test_a_task_is_due_as_long_after_it_is_made_as_the_policy_says(tmp_path, words, days, line):
    w = world(tmp_path, FIXED + words)
    plan = w.approved()
    shown = run(w, "show", f"RP-{plan['id']}")[1]
    assert line in shown if line else "due " not in shown and "due_in_days" not in json.dumps(plan)
    assert w.engine().apply(plan["id"])["status"] == L.DONE
    made, due = (datetime.fromisoformat(only(w)[k]) for k in ("hs_createdate", "hs_timestamp"))
    assert not words or timedelta(0) <= made - (due - days * DAY) < timedelta(minutes=1)


def test_a_plan_that_is_applied_on_the_next_day_counts_from_then_and_the_task_is_known_on_the_day_after(tmp_path):
    w = world(tmp_path, FIXED + "\n    due_in_days: 2")
    w.edit("approval_expiry_minutes: 30", "approval_expiry_minutes: 1440")
    w.now = T0.replace(hour=23, minute=50)
    plan = w.approved()
    w.now += timedelta(minutes=40)                                # past midnight
    assert w.engine().apply(plan["id"])["status"] == L.DONE
    assert abs(datetime.fromisoformat(only(w)["hs_timestamp"]) - (w.now + 2 * DAY)) < timedelta(minutes=1)
    w.now += 3 * DAY
    assert task(w).verification == COMPLETE and len(w.hubspot.tasks) == 1


@pytest.mark.parametrize("what", [AFTER, CRASH])
def test_after_a_lost_answer_or_a_crash_the_same_task_is_found_and_not_made_twice(tmp_path, what):
    w = world(tmp_path, PARTS + "\n    due_in_days: 1", name="Zoë O’Neil")
    plan = w.approved()
    w.hubspot.faults.append(Fault("POST", "/objects/tasks", what))
    try:
        w.engine().apply(plan["id"])
    except Crash:
        pass
    w.now += timedelta(minutes=10)
    w.hubspot.tasks[next(iter(w.hubspot.tasks))]["properties"]["hs_task_subject"] = "Zoë: call"       # and somebody gave it another title
    if w.ledger.plan(plan["id"])["status"] == L.APPLYING:
        w.engine().apply(plan["id"])
    w.now += DAY
    assert task(w).verification == COMPLETE and len(w.hubspot.tasks) == 1 and w.ledger.plan(plan["id"])["status"] == L.DONE


def test_a_create_that_never_arrived_is_not_sent_again(tmp_path):
    w = world(tmp_path, PARTS + "\n    due_in_days: 1", name="Ada")
    plan = w.approved()
    w.hubspot.faults.append(Fault("POST", "/objects/tasks", BEFORE))
    assert w.engine().apply(plan["id"])["status"] == L.UNRESOLVED
    w.now += DAY
    assert task(w).verification == UNKNOWN and not w.hubspot.tasks


# ---------------------------------------------------------------- an owner for the other values
ROUTES = 'routes: {emea: "101", amer: "102"}'


def routed(tmp_path, region, otherwise='"102"'):
    w = World(tmp_path, "full-handoff.yaml")
    w.edit(ROUTES, f"{ROUTES}\n    otherwise: {otherwise}")
    w.ran(lead={"region": region})
    return w


def owner(w):
    return next(f for f in w.look() if f.kind == OWNER)


def test_a_region_that_no_route_names_gets_the_owner_of_otherwise_and_the_plan_says_so(tmp_path):
    w = routed(tmp_path, "apac")
    plan = w.approved()
    assert plan["body"]["actions"][1]["changes"][0]["after"] == "102" == plan["body"]["actions"][2]["task_owner"]
    assert "no route in the policy names 'apac', so this is the owner for all other values" in run(w, "show", f"RP-{plan['id']}")[1]
    assert w.engine().apply(plan["id"])["status"] == L.DONE and w.hubspot.value("555", "hubspot_owner_id") == "102"


def test_a_region_with_a_route_keeps_it_and_nothing_is_said(tmp_path):
    f = owner(routed(tmp_path, "emea"))
    assert f.changes[0].after == "101" and not any("no route" in e for e in f.evidence)


@pytest.mark.parametrize("region", ["", None, " ", "\t", "\u00a0", "\u200b", "\u3164", "\u2800", "EMEA", "e mea", ["emea"]])
def test_a_region_that_is_empty_or_almost_a_known_one_gets_nobody(tmp_path, region):
    f = owner(routed(tmp_path, region))
    assert f.verification == UNKNOWN and not f.recoverable


def test_the_owner_of_otherwise_has_to_be_active(tmp_path):
    f = owner(routed(tmp_path, "apac", '"999"'))
    assert f.verification == UNKNOWN and "not an active" in f.reason


def test_a_route_that_is_called_default_is_only_a_region_with_that_name(tmp_path):
    w = World(tmp_path, "full-handoff.yaml")
    w.edit(ROUTES, 'routes: {emea: "101", default: "102"}')
    w.ran(lead={"region": "apac"})
    assert owner(w).verification == UNKNOWN


# ---------------------------------------------------------------- names with spaces, and mistakes
def test_a_field_name_with_single_spaces_works_wherever_a_path_stands(tmp_path):
    w = World(tmp_path, "full-handoff.yaml")
    for old, new in (("source.qualification_score", "source.Lead score"), ("source.region", "source.Sales region"), ("correlation: lead.email", "correlation: lead.Work email"),
                     (FIXED, "subject_parts: [{text: Call}, {from: source.First name}]\n    only_when: {decided_at: [Score lead], all: [{value: source.Lead score, at_least: 80}]}")):
        w.edit(old, new)
    w.ran(lead={"Lead score": 87, "Sales region": "emea", "First name": "Ada"})
    data = w.n8n.executions["7001"]["data"]["resultData"]["runData"]
    data["Webhook"][0]["data"]["main"][0][0]["json"]["Work email"] = "ada@example.com"
    assert [a["expected"] for a in w.planned()["body"]["actions"]][0]["lead_score"] == "87" and task(w).expected["subject"] == "Call Ada"


@pytest.mark.parametrize("path", ["source.a  b", "source. a", "source.a ", "source.score - 5", "source.a + b", "source.mobile or source.phone", "source.a b.c or lead.d", "source.a\\tb", "source.$json a"])
def test_what_is_not_one_name_is_still_refused(path):
    with pytest.raises(PolicyError):
        policies.parse(text_of('correlation: lead.email', f'correlation: "{path}"'))


def text_of(old, new):
    text = (policies.Path(__file__).parent.parent / "examples/recovery/full-handoff.yaml").read_text(encoding="utf-8")
    assert old in text
    return text.replace(old, new)


@pytest.mark.parametrize("words, says", [
    (FIXED + "\n    subject_parts: [{text: a}]", "not both"), ("subject_parts: []", "a list of 1 to 10"), ("subject_parts:", "a list of 1 to 10"), ("subject_parts: Hello", "a list of 1 to 10"),
    (f"subject_parts: [{', '.join(['{text: a}'] * 11)}]", "a list of 1 to 10"), ("subject_parts: [source.name]", "subject_parts.1"), ("subject_parts: [{text: 'Hi {{ $json.name }}'}]", "templates"), ("subject_parts: [{text: 7}]", "in quotes"),
    ("subject_parts: [{text: a, from: source.name}]", "from"), ("subject_parts: [{from: source.name, when_empty: blank}]", "when_empty"), ("subject_parts: [{from: nobody.name}]", "not listed under `sources`"),
    ("subject_parts: [{when_empty: leave_out}]", "from"), ("subject: 'Hi {{ $json.name }}'", "subject_parts"), ("body: only", "subject"),
    (FIXED + "\n    due_in_days: 1.5", "whole number"), (FIXED + "\n    due_in_days: true", "whole number"), (FIXED + "\n    due_in_days: -1", "from 0 to 365"), (FIXED + "\n    due_in_days: 366", "from 0 to 365"), (FIXED + "\n    due_in_days: '{{ 1 }}'", "whole number")])
def test_a_mistake_in_the_task_is_refused(words, says):
    text = text_of(FIXED, words)
    text = text.replace("    body: Qualified lead. Reply within one business day.\n", "") if words == "body: only" else text
    found = [p.text("policy.yaml") for p in policies.problems(text)]
    assert any(says in x for x in found), found
    with pytest.raises(PolicyError):
        policies.parse(text)


@pytest.mark.parametrize("old, new", [(ROUTES, f"{ROUTES}\n    otherwise: nobody"), (ROUTES, f"{ROUTES}\n    otherwise:"), (f"route_by: source.region\n    {ROUTES}", 'expected_from: source.owner\n    otherwise: "101"')])
def test_a_mistake_in_otherwise_is_refused(old, new):
    with pytest.raises(PolicyError):
        policies.parse(text_of(old, new))


# ---------------------------------------------------------------- what was there before
def test_the_new_words_are_part_of_the_policys_digest_and_an_old_plan_has_none_of_them(tmp_path):
    texts = [text_of(FIXED, FIXED), text_of(FIXED, PARTS), text_of(FIXED, FIXED + "\n    due_in_days: 1"), text_of(FIXED, FIXED + "\n    due_in_days: 2"), text_of(ROUTES, f'{ROUTES}\n    otherwise: "101"')]
    assert len({policies.parse(x).digest for x in texts}) == len(texts)
    w = world(tmp_path)
    body = w.planned()["body"]                                    # the values of 4fc1654, as in test_recovery_fields
    assert (w.policy.digest[:16], digest({**body, "policy": {**body["policy"], "path": ""}})[:16]) == ("64283e954a446294", "089cf7f70ec921e9")
    assert {*body["actions"][2]["expected"]} == {"subject", "body"}


def test_a_lead_with_another_name_is_another_plan_and_another_code(tmp_path):
    plans = []
    for n, name in enumerate(("Ada", "Ida")):
        (tmp_path / str(n)).mkdir()
        plans.append(world(tmp_path / str(n), PARTS, name=name).planned())
    assert plans[0]["digest"] != plans[1]["digest"]
