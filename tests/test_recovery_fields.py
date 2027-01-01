"""Each field of a policy by itself: one that may be empty, one that somebody else may have set, and a fixed value."""
import json
from datetime import timedelta

import pytest
from batch_world import BatchWorld, lead
from n8n_flow import ON
from recovery_world import NODES, T0, World
from test_recovery_batches import run

from dexraflow.recovery import ledger as L
from dexraflow.recovery import policy as policies
from dexraflow.recovery.cli import EXIT_UNSURE
from dexraflow.recovery.engine import Refused
from dexraflow.recovery.model import COMPLETE, CONFLICTED, ENROLL, INCOMPLETE, MESSAGE, RECOVERED, UNKNOWN, UPDATE, digest
from dexraflow.recovery.policy import PolicyError
from dexraflow.testing.recovery_sim import AFTER, CRASH, Crash, Fault

SCORE, STATUS = "lead_score: {expected_from: source.qualification_score", "qualification_status: {expected_from: source.status"
LATER = T0 + timedelta(minutes=5)                 # after the execution started, and before anybody looked
NOTICE, CAMPAIGN = "Tell the sales channel", "Add to campaign"


def fields(tmp_path, score="", status="", **more):
    """One lead whose two fields were never written. `score` and `status` are the words to add to each."""
    w = World(tmp_path)
    for field, words in ((SCORE, score), (STATUS, status)):
        w.edit(field, field + (f", {words}" if words else ""))
    w.ran(**more)
    return w


def output(w, step="Score lead"):
    return w.n8n.executions["7001"]["data"]["resultData"]["runData"][step][0]["data"]["main"][0][0]["json"]


def left(w):
    return [(x["field"], x["because"]) for f in w.look() for x in f.left_out]


def applied(w, n, **kw):
    w.engine().apply(n, **kw)
    return w.ledger.plan(n)


def after_write(w, change):
    """Somebody changes the contact one second after HubSpot took our write, before we read it back."""
    answer = w.hubspot.answer

    def then(method, path, kw):
        r = answer(method, path, kw)
        if method == "PATCH":
            change(w.now + timedelta(seconds=1))
        return r
    w.hubspot.answer = then


def show(w, n, *more):
    return run(w, "show", f"RP-{n}", *more)[1]


# ---------------------------------------------------------------- when_empty
@pytest.mark.parametrize("nothing, because, words", [(None, "empty", "source.status is empty."), ("", "empty", "source.status is empty."), ("  ", "empty", "source.status is empty."),
                                                     ("gone", "missing", "source.status is not in the output of 'Score lead'. That is not the same as empty: the value can have another name now.")])
def test_a_field_that_the_source_left_empty_is_left_out_and_the_others_are_written(tmp_path, nothing, because, words):
    w = fields(tmp_path, status="when_empty: leave_out")
    if nothing == "gone":
        del output(w)["status"]
    else:
        output(w)["status"] = nothing
    plan = w.approved()
    assert [(x["kind"], x["field"], x["because"]) for x in plan["body"]["left_out"]] == [(UPDATE, "qualification_status", because)]
    assert [x["field"] for x in plan["body"]["actions"][0]["changes"]] == ["lead_score"]
    said = show(w, plan["id"])
    assert f"qualification_status is left as it is: {words}" in said.split("Not fixed by this plan")[1] and "this execution counts as finished" in said
    assert applied(w, plan["id"])["status"] == L.DONE and w.hubspot.value("555", "lead_score") == "87" and w.hubspot.value("555", "qualification_status") is None
    assert [(f.verification, f.recovery) for f in w.look()] == [(COMPLETE, RECOVERED)]


def test_without_the_word_an_empty_field_still_stops_all_of_them(tmp_path):
    w = fields(tmp_path)
    output(w)["status"] = None
    assert [(f.verification, f.reason) for f in w.look()] == [(UNKNOWN, "what should be there is not known: source.status is empty")]


@pytest.mark.parametrize("value", [{"a": 1}, ["qualified"], "maybe"])
def test_a_value_that_is_there_and_wrong_is_not_empty(tmp_path, value):
    w = fields(tmp_path, status="when_empty: leave_out")
    output(w)["status"] = value
    assert [(f.verification, f.left_out) for f in w.look()] == [(UNKNOWN, [])]


def test_only_the_last_name_can_be_missing(tmp_path):
    """Without the part before it, nobody knows whether the source had a value."""
    w = fields(tmp_path, status="when_empty: leave_out")
    w.edit("source.status", "source.company.status")
    assert "is not in the output of" in w.look()[0].reason
    output(w)["company"] = {"name": "Example"}
    assert left(w) == [("qualification_status", "missing")]


def test_when_nothing_is_there_for_any_field_it_is_not_known_and_never_complete(tmp_path):
    w = fields(tmp_path, *["when_empty: leave_out"] * 2)
    output(w).update(qualification_score=None)
    del output(w)["status"]
    f, = w.look()
    assert f.verification == UNKNOWN and f.reason.endswith("there is no value for any of the fields: source.qualification_score is empty, source.status is not in the output of 'Score lead'")
    assert run(w, "plan", "--execution-id", "7001", "--policy", w.path)[0] == EXIT_UNSURE


@pytest.mark.parametrize("how", ["the step itself", "the step before it", "before it, and nobody knows"])
def test_after_a_failure_an_empty_value_is_not_known_and_never_empty(tmp_path, how):
    """An enrichment that fails and lets the workflow go on leaves the field empty in every step behind it."""
    w = fields(tmp_path, status="when_empty: leave_out")
    output(w)["status"] = None
    at = "Score lead" if how == "the step itself" else "Enrich"
    next(n for n in w.n8n.executions["7001"]["workflowData"]["nodes"] if n["name"] == at)["onError"] = ON
    if how.endswith("knows"):
        w.n8n.executions["7001"]["data"]["resultData"]["runData"]["Enrich"][0]["executionStatus"] = "unknown"
    else:
        output(w, at)["error"] = {"message": "No such company", "httpCode": "404"}
    f, = w.look()
    assert f.verification == UNKNOWN and not f.left_out and not f.recoverable
    assert ("did not finish" if at == "Score lead" else "the step 'Enrich' before it failed or may have failed") in f.reason


def test_an_item_that_can_be_this_leads_and_has_the_value_makes_it_not_known(tmp_path):
    w = BatchWorld(tmp_path)
    w.edit(STATUS, STATUS + ", when_empty: leave_out")
    w.batch(2, fails=(1, 2), leads=[lead(1, status=""), lead(2)])
    e = w.n8n.executions["7001"]
    next(n for n in e["workflowData"]["nodes"] if n["name"] == "Score lead")["type"] = "n8n-nodes-base.code"
    more = {"total": 4}
    e["data"]["resultData"]["runData"]["Score lead"][0]["data"]["main"][0].append({"json": more})
    assert [[x["field"] for x in r.findings[0].left_out] for r in w.survey()] == [["qualification_status"], []]
    more["status"] = "qualified"
    f = w.survey()[0].findings[0]
    assert (f.verification, f.left_out, f.recoverable) == (UNKNOWN, [], False) and "another value" in f.reason


def test_a_failure_behind_the_source_does_not_matter(tmp_path):
    """The write that failed is such a step. Here both began in the same millisecond, as quick steps do."""
    w = fields(tmp_path, status="when_empty: leave_out")
    output(w)["status"] = None
    runs = w.n8n.executions["7001"]["data"]["resultData"]["runData"]
    runs["Update qualification"][0]["startTime"] = runs["Create contact"][0]["startTime"] = runs["Score lead"][0]["startTime"]
    assert left(w) == [("qualification_status", "empty")]


def test_an_empty_value_in_hubspot_or_an_old_one_is_not_cleared(tmp_path):
    w = fields(tmp_path, status="when_empty: leave_out")
    output(w)["status"] = None
    w.hubspot.change("555", "qualification_status", "unqualified", "CRM_UI", T0 - timedelta(days=3))
    assert applied(w, w.approved()["id"])["status"] == L.DONE and w.hubspot.value("555", "qualification_status") == "unqualified"


# ---------------------------------------------------------------- when_changed and when_filled
@pytest.mark.parametrize("words, at, value, because", [
    ("when_changed: keep_theirs", LATER, "unqualified", "changed"), ("when_changed: keep_theirs", LATER, "", "changed"), ("when_changed: keep_theirs", T0 - timedelta(days=3), "unqualified", None),
    ("when_filled: keep_theirs", LATER, "unqualified", "filled"), ("when_filled: keep_theirs", T0 - timedelta(days=3), "unqualified", "filled"), ("when_filled: keep_theirs", LATER, "qualified", None),
    ("when_changed: keep_theirs, when_filled: keep_theirs", LATER, "unqualified", "filled"), ("when_changed: keep_theirs, when_filled: keep_theirs", LATER, "", "changed")])
def test_what_is_there_already_is_kept_and_the_other_field_is_written(tmp_path, words, at, value, because):
    w = fields(tmp_path, status=words)
    w.hubspot.change("555", "qualification_status", value, "CRM_UI", at)
    plan = w.approved()
    assert [(x["field"], x["because"]) for x in plan["body"].get("left_out", [])] == ([("qualification_status", because)] if because else [])
    assert [x["field"] for x in plan["body"]["actions"][0]["changes"]] == (["lead_score"] if because or value == "qualified" else ["lead_score", "qualification_status"])
    assert applied(w, plan["id"])["status"] == L.DONE and w.hubspot.value("555", "lead_score") == "87"
    assert w.hubspot.value("555", "qualification_status") == ((value or None) if because else "qualified")
    said = show(w, plan["id"])
    assert ("qualification_status is left as it is" in said) is bool(because) and not (because and value and value in said)           # the value is not copied


def test_without_the_word_a_newer_value_still_stops_all_of_them(tmp_path):
    w = fields(tmp_path)
    w.hubspot.change("555", "qualification_status", "unqualified", "CRM_UI", LATER)
    assert [(f.verification, f.left_out) for f in w.look()] == [(CONFLICTED, [])]


def test_when_only_an_empty_field_may_be_filled_a_person_who_cleared_it_is_still_a_conflict(tmp_path):
    w = fields(tmp_path, status="when_filled: keep_theirs")
    w.hubspot.change("555", "qualification_status", "", "CRM_UI", LATER)
    assert [f.verification for f in w.look()] == [CONFLICTED]


def test_a_contact_whose_every_field_is_kept_is_complete_and_says_what_was_kept(tmp_path):
    w = fields(tmp_path, *["when_filled: keep_theirs"] * 2)
    w.hubspot.change("555", "qualification_status", "unqualified", "CRM_UI", LATER)
    w.hubspot.change("555", "lead_score", "12", "CRM_UI", LATER)
    code, said = run(w, "inspect", "--execution-id", "7001", "--policy", w.path)
    assert code == 0 and "apart from what the policy leaves as it is" in said and "lead_score is left as it is: HubSpot has a value already" in said and "12" not in said.split("What HubSpot shows")[1]


@pytest.mark.parametrize("word, kept", [("when_changed", True), ("when_filled", True), ("", False)])
def test_to_keep_wins_over_correct_mapping(tmp_path, word, kept):
    """This very step wrote the wrong value. `correct_mapping` may put it right, but not where the policy says to keep what is there."""
    w = fields(tmp_path, score=word and f"{word}: keep_theirs", failing={"id": "555", "properties": {"lead_score": "78"}})
    w.edit("  max_attempts: 2\n", "  max_attempts: 2\n  correct_mapping: true\n")
    w.hubspot.change("555", "lead_score", "78", "INTEGRATION", T0 + timedelta(seconds=4))
    w.hubspot.change("555", "qualification_status", "qualified", "INTEGRATION", T0 + timedelta(seconds=4))
    f, = w.look()
    assert (f.verification, [x["field"] for x in f.left_out]) == ((COMPLETE, ["lead_score"]) if kept else (INCOMPLETE, []))


# ---------------------------------------------------------------- after the approval
@pytest.mark.parametrize("word", ["when_changed: keep_theirs", "when_filled: keep_theirs", "when_changed: keep_theirs, when_filled: keep_theirs"])
@pytest.mark.parametrize("both", [False, True])
def test_a_person_who_edits_an_approved_field_stops_the_plan(tmp_path, word, both):
    """To keep their value is right, but it is not what was approved. Also when nothing would be left to write."""
    w = fields(tmp_path, *[word] * 2)
    plan = w.approved()
    w.now += timedelta(minutes=1)
    for name in ("lead_score", "qualification_status")[:1 + both]:
        w.hubspot.change("555", name, "1", "CRM_UI", w.now)
    with pytest.raises(Refused, match="is not what it was when the plan was made|lead_score: "):
        w.engine().apply(plan["id"])
    assert w.ledger.plan(plan["id"])["status"] == L.INVALIDATED and not w.hubspot.writes


def test_another_list_of_fields_that_are_left_out_stops_the_plan(tmp_path):
    w = fields(tmp_path, status="when_changed: keep_theirs")
    w.hubspot.change("555", "qualification_status", "unqualified", "CRM_UI", LATER)
    plan = w.approved()
    w.hubspot.change("555", "qualification_status", "qualified", "CRM_UI", w.now)
    with pytest.raises(Refused, match="what the policy leaves out is not the same"):
        w.engine().apply(plan["id"])
    assert not w.hubspot.writes


def test_somebody_who_changes_a_field_that_is_kept_once_more_stops_nothing(tmp_path):
    w = fields(tmp_path, status="when_changed: keep_theirs")
    w.hubspot.change("555", "qualification_status", "unqualified", "CRM_UI", LATER)
    plan = w.approved()
    w.hubspot.change("555", "qualification_status", "new", "AUTOMATION_PLATFORM", w.now)
    assert applied(w, plan["id"])["status"] == L.DONE and w.hubspot.value("555", "qualification_status") == "new"


def kept_status(tmp_path):
    """Both fields keep what others set. A person changed the one, so 87 for the other is approved."""
    w = fields(tmp_path, *["when_changed: keep_theirs"] * 2)
    w.hubspot.change("555", "qualification_status", "unqualified", "CRM_UI", LATER)
    plan = w.approved()
    assert [x["field"] for x in plan["body"]["actions"][0]["changes"]] == ["lead_score"]
    return w, plan["id"]


@pytest.mark.parametrize("by", ["CRM_UI", "AUTOMATION_PLATFORM", "INTEGRATION"])
def test_a_value_that_is_written_over_right_after_ours_is_not_recovered(tmp_path, by):
    """Approved 87, written 87, and then something sets 12. To keep a changed value is no reason to call that done."""
    w, n = kept_status(tmp_path)
    after_write(w, lambda at: w.hubspot.change("555", "lead_score", "12", by, at))
    p = applied(w, n)
    assert p["status"] == L.FAILED and "accepted the write, but shows something else now: lead_score was changed" in p["result"] and w.hubspot.value("555", "lead_score") == "12"


def test_a_good_write_beside_a_field_that_is_kept_is_recovered(tmp_path):
    w, n = kept_status(tmp_path)
    assert applied(w, n)["status"] == L.DONE and w.hubspot.value("555", "qualification_status") == "unqualified"


def test_a_field_that_is_kept_and_changes_after_our_write_does_not_make_it_a_failure(tmp_path):
    w, n = kept_status(tmp_path)
    after_write(w, lambda at: w.hubspot.change("555", "qualification_status", "qualified", "CRM_UI", at))
    assert applied(w, n)["status"] == L.DONE


@pytest.mark.parametrize("over", [False, True])
def test_after_a_lost_answer_only_the_fields_we_wrote_say_whether_it_was_us(tmp_path, over):
    w, n = kept_status(tmp_path)
    if over:
        after_write(w, lambda at: w.hubspot.change("555", "lead_score", "12", "CRM_UI", at))
    w.hubspot.faults.append(Fault("PATCH", "", AFTER))
    p = applied(w, n)
    assert (p["status"], "no answer came back" in (p["result"] or "")) == ((L.UNRESOLVED, True) if over else (L.DONE, False)), p["result"]


@pytest.mark.parametrize("over", [False, True])
def test_after_a_crash_only_the_fields_we_wrote_count(tmp_path, over):
    w, n = kept_status(tmp_path)
    w.hubspot.faults.append(Fault("PATCH", "", CRASH))
    with pytest.raises(Crash):
        w.engine().apply(n)
    w.now += timedelta(minutes=10)
    if over:
        w.hubspot.change("555", "lead_score", "12", "CRM_UI", w.now)
    p = applied(w, n)
    assert p["status"] == (L.FAILED if over else L.DONE) and len(w.hubspot.writes) == 1, p["result"]


def test_nobody_is_told_when_the_value_was_written_over_before_the_message(tmp_path):
    """For the contact alone the policy would keep the new value. The message was approved for the other one."""
    w = World(tmp_path, "slack-message.yaml")
    w.edit(SCORE, SCORE + ", when_changed: keep_theirs")
    w.ran(nodes=[*NODES[:5], NOTICE])
    plan = w.approved()
    answer, reads = w.hubspot.answer, []

    def then(method, path, kw):
        r = answer(method, path, kw)
        if w.hubspot.writes and method == "GET" and "/contacts/" in path and not reads:         # the read-back saw 87, and now somebody comes
            reads.append(path)
            w.hubspot.change("555", "lead_score", "12", "CRM_UI", w.now + timedelta(seconds=1))
        return r
    w.hubspot.answer = then
    w.engine().apply(plan["id"])
    assert reads
    assert not w.slack.writes and w.ledger.plan(plan["id"])["status"] == L.FAILED, w.ledger.plan(plan["id"])


def test_a_plan_for_the_message_alone_stops_when_another_field_of_the_contact_is_kept(tmp_path):
    w = World(tmp_path, "slack-message.yaml")
    w.edit(SCORE, SCORE + ", when_changed: keep_theirs")
    w.ran(nodes=[*NODES[:5], NOTICE])
    w.hubspot.change("555", "lead_score", "87", "INTEGRATION", T0 + timedelta(seconds=4))
    plan = w.approved()
    assert [a["kind"] for a in plan["body"]["actions"]] == [MESSAGE] and "left_out" not in plan["body"]
    w.hubspot.change("555", "lead_score", "12", "CRM_UI", w.now)
    with pytest.raises(Refused, match="what the policy leaves out is not the same"):
        w.engine().apply(plan["id"])
    assert not w.slack.writes


def test_a_field_that_was_left_out_is_not_written_later_and_the_reason_says_so(tmp_path):
    w = fields(tmp_path, status="when_empty: leave_out")
    output(w)["status"] = None
    assert applied(w, w.approved()["id"])["status"] == L.DONE
    output(w)["status"] = "qualified"
    f, = w.look()
    assert f.verification == UNKNOWN and not f.recoverable and "already recovered this once, and left out qualification_status" in f.reason


# ---------------------------------------------------------------- a fixed value, and what goes into a message or a campaign
def test_a_fixed_value_is_written_as_the_policy_has_it(tmp_path):
    w = fields(tmp_path)
    w.edit("expected_from: source.status", 'value: "qualified"')
    output(w)["status"] = None
    assert applied(w, w.approved()["id"])["status"] == L.DONE and w.hubspot.value("555", "qualification_status") == "qualified"


@pytest.mark.parametrize("value, kind, text", [("87", "number", "87"), ("87.50", "number", "87.5"), ("true", "boolean", "true"), ('"007"', "string", "007")])
def test_a_fixed_value_of_each_type(tmp_path, value, kind, text):
    w = fields(tmp_path)
    w.edit("{expected_from: source.status, one_of: [qualified, unqualified]}", f"{{value: {value}, type: {kind}}}")
    assert w.planned()["body"]["actions"][0]["expected"]["qualification_status"] == text


@pytest.mark.parametrize("gone", [False, True])
def test_a_line_of_the_message_is_left_out_and_a_fixed_one_is_there(tmp_path, gone):
    w = World(tmp_path, "slack-message.yaml")
    w.edit("Region: source.region", 'Region: {from: source.region, when_empty: leave_out}, Source: {value: "Website  form"}')
    w.ran(nodes=[*NODES[:5], NOTICE], lead={"region": None})
    if gone:
        del output(w)["region"]
    plan = w.approved()
    assert plan["body"]["actions"][1]["expected"]["message"] == "New qualified lead\nLead: ada@example.com\nScore: 87\nSource: Website form"
    assert [(x["kind"], x["field"], x["because"]) for x in plan["body"]["left_out"]] == [(MESSAGE, "Region", "missing" if gone else "empty")]
    assert "Send the Slack message: Region is left out: source.region is" in show(w, plan["id"])
    assert applied(w, plan["id"])["status"] == L.DONE and "Region" not in w.slack.channels["C0123456789"][0]["text"]


def test_a_variable_of_the_campaign_is_left_out_and_a_fixed_one_is_there(tmp_path):
    w = World(tmp_path, "lemlist-enrollment.yaml")
    w.edit("{region: source.region}", "{region: {from: source.region, when_empty: leave_out}, origin: {value: Website}}")
    w.ran(nodes=[*NODES[:5], CAMPAIGN], lead={"region": ""})
    plan = w.approved()
    enroll = next(a for a in plan["body"]["actions"] if a["kind"] == ENROLL)
    assert enroll["expected"] == {"campaign": "cam_A1B2C3D4E5F6G7H8I", "email": "ada@example.com", "origin": "Website"} and plan["body"]["left_out"][0]["field"] == "region"
    assert applied(w, plan["id"])["status"] == L.DONE


# ---------------------------------------------------------------- what makes two plans the same, and what is approved
def test_what_is_left_out_is_a_part_of_what_is_approved_and_of_what_makes_two_plans_the_same(tmp_path):
    w = fields(tmp_path, status="when_changed: keep_theirs, when_filled: keep_theirs")
    w.hubspot.change("555", "qualification_status", "unqualified", "CRM_UI", LATER)
    service = w.engine(writes=False)

    def look():
        """As a look that no person asked for, which keeps a plan that would write the same."""
        r = service.inspect(w.policy, "7001")
        return service.propose(w.policy, r, looked_at=w.now)
    first, _, new = look()
    w.now += timedelta(minutes=1)
    assert new and look()[0]["id"] == first["id"]
    w.hubspot.change("555", "qualification_status", "", "CRM_UI", w.now)          # still left out, and now for another reason
    w.now += timedelta(minutes=1)
    second, _, new = look()
    assert new and second["digest"] != first["digest"] and [x["changes"] for x in second["body"]["actions"]] == [x["changes"] for x in first["body"]["actions"]]
    assert w.ledger.plan(first["id"])["status"] == L.INVALIDATED
    body = {k: v for k, v in second["body"].items() if k != "left_out"}
    assert L._writes(body) != L._writes(second["body"]) and digest(body) != digest(second["body"])


@pytest.mark.parametrize("example, step, policy, plan", [("qualification.yaml", None, "b30ab8a861ca778b", "be644c30ecbe2e15"), ("slack-message.yaml", NOTICE, "5672ed9be8f30e09", "fd8c05b2182e8198"),
                                                         ("lemlist-enrollment.yaml", CAMPAIGN, "2696cba6cd680604", "8af2d9a1a2e34082"), ("full-handoff.yaml", None, "64283e954a446294", "089cf7f70ec921e9")])
def test_a_policy_and_a_plan_without_the_new_words_have_the_digest_they_had(tmp_path, example, step, policy, plan):
    """Written down with the code of 4fc1654. The path of the policy is left out."""
    w = World(tmp_path, example)
    w.ran(nodes=[*NODES[:5], step] if step else None)
    body = w.planned()["body"]
    assert not {"left_out", "not_due"} & {*body} and not any("only_when" in a for a in body["actions"]) and (w.policy.digest[:16], digest({**body, "policy": {**body["policy"], "path": ""}})[:16]) == (policy, plan)


# ---------------------------------------------------------------- what a person and a program see
def test_detect_shows_a_missing_field_of_a_run_that_is_otherwise_complete(tmp_path):
    w = fields(tmp_path, status="when_empty: leave_out", failing={"id": "555"})
    del output(w)["status"]
    w.hubspot.change("555", "lead_score", "87", "INTEGRATION", T0 + timedelta(seconds=4))
    code, said = run(w, "detect", "--policy", w.path)
    assert code == 0 and "0 not confirmed complete" in said
    assert "qualification_status is left as it is: source.status is not in the output of 'Score lead'. That is not the same as empty: the value can have another name now. Seen in 1 execution: 7001." in said
    found = json.loads(run(w, "detect", "--policy", w.path, "--json")[1])
    assert found["executions"][0]["operations"][0]["left_out"][0]["because"] == "missing"
    output(w)["status"] = None
    assert "qualification_status" not in run(w, "detect", "--policy", w.path)[1]


def test_each_lead_of_a_batch_says_what_is_left_out_for_it(tmp_path):
    w = BatchWorld(tmp_path)
    w.edit(STATUS, STATUS + ", when_empty: leave_out")
    w.batch(3, fails=(1, 2, 3), leads=[lead(1), lead(2, status=""), lead(3)])
    b = w.proposed()
    plans = [w.ledger.plan(n)["body"] for n in b["plans"]]
    assert [[x["field"] for x in p.get("left_out", [])] for p in plans] == [[], ["qualification_status"], []]
    code, said = run(w, "show", "RB-1")
    assert said.count("not fixed: Update contact properties: qualification_status is left as it is: source.status is empty.") == 1 and said.count("counts as finished") == 1
    assert "qualification_status is left as it is" in said.split("lead 2,")[1].split("lead 3,")[0]


def test_a_purge_takes_what_was_left_out_with_it(tmp_path):
    w, n = kept_status(tmp_path)
    applied(w, n)
    w.now += timedelta(days=40)
    w.ledger.purge(30)
    assert "left_out" not in w.ledger.plan(n)["body"] and "qualification_status" not in show(w, n)


# ---------------------------------------------------------------- the policy
@pytest.mark.parametrize("old, new, words", [
    ("one_of: [qualified", "when_empty: skip, one_of: [qualified", "can only be leave_out"), ("one_of: [qualified", "when_changed: overwrite, one_of: [qualified", "can only be keep_theirs"),
    ("one_of: [qualified", "when_filled: true, one_of: [qualified", "can only be keep_theirs"), ("one_of: [qualified", "value: qualified, one_of: [qualified", "not both"),
    ("expected_from: source.status", "value: new", "is not one of the values the policy allows"), ("expected_from: source.status", "value: qualified, when_empty: leave_out", "a fixed value is never empty"),
    ("expected_from: source.status", 'value: "{{ $json.status }}"', "templates and expressions are not supported"), ("expected_from: source.status", "value:", "must be text in quotes"),
    ("expected_from: source.status, one_of: [qualified, unqualified]", "value: 007", "must be text in quotes"), ("expected_from: source.status, one_of: [qualified, unqualified]", "value: yes", "must be text in quotes"),
    ("expected_from: source.status, one_of: [qualified, unqualified]", "value: [a]", "must be text in quotes"), ("expected_from: source.status, one_of: [qualified, unqualified]", "value: 2026-12-01", "must be text in quotes"),
    ("expected_from: source.status, one_of: [qualified, unqualified]", "value: true, type: number", "must be a number"), ("expected_from: source.qualification_score", "value: 101", "outside the limits"),
    ("expected_from: source.status", "when_empty: leave_out", "expected_from`: is required"), ("expected_from: source.status, one_of: [qualified, unqualified]", f"value: {'x' * 201}", "at most 200"),
    ("one_of: [qualified", "when_emtpy: leave_out, one_of: [qualified", "Did you mean `when_empty`?")])
def test_a_wrong_word_for_a_field_is_refused(tmp_path, old, new, words):
    w = World(tmp_path)
    w.edit(old, new)
    with pytest.raises(PolicyError) as e:
        policies.load(w.path)
    assert words in str([x.text() for x in e.value.problems])


@pytest.mark.parametrize("entry, words", [("{from: source.region, when_changed: keep_theirs}", "not a policy setting"), ("{from: source.region, value: emea}", "is not used together with `value`"),
                                          ("{value: emea, when_empty: leave_out}", "is not used together with `value`"), ("{when_empty: leave_out}", "is required"), ("{value: 5}", "must be text in quotes"),
                                          ("{from: nowhere.region}", "is not listed under `sources`"), ('{value: "{% if %}"}', "templates and expressions"), ("{from: source.region, when_empty: no}", "can only be leave_out")])
@pytest.mark.parametrize("example, name", [("slack-message.yaml", "Region"), ("lemlist-enrollment.yaml", "region")])
def test_a_wrong_entry_of_include_is_refused(tmp_path, example, name, entry, words):
    w = World(tmp_path, example)
    w.edit(f"{name}: source.region", f"{name}: {entry}")
    with pytest.raises(PolicyError) as e:
        policies.load(w.path)
    assert words in str([x.text() for x in e.value.problems])


@pytest.mark.parametrize("field", ["email", "lifecyclestage", "hubspot_owner_id"])
def test_a_field_that_is_never_set_stays_so_with_a_fixed_value(tmp_path, field):
    w = World(tmp_path)
    w.edit("qualification_status: {expected_from: source.status, one_of: [qualified, unqualified]}", f"{field}: {{value: customer}}")
    w.edit("allowed_fields: [lead_score, qualification_status]", f"allowed_fields: [lead_score, {field}]")
    with pytest.raises(PolicyError, match="may not be set by a recovery"):
        policies.load(w.path)
