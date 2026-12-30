"""A lead that a workflow did not add to a lemlist campaign, against simulated n8n, HubSpot, lemlist and Slack servers."""
import json
from datetime import timedelta

import pytest
from recovery_world import ERROR_401, ERROR_429, ERROR_503, NODES, T0, TIMEOUT, World

from dexraflow.cli import _parser
from dexraflow.errors import DexraflowError
from dexraflow.recovery import classify as c
from dexraflow.recovery import cli
from dexraflow.recovery import ledger as L
from dexraflow.recovery import policy as policies
from dexraflow.recovery.destinations import DestinationError
from dexraflow.recovery.engine import Refused
from dexraflow.recovery.lemlist import LemlistCampaigns
from dexraflow.recovery.model import COMPLETE, CONFLICTED, ENROLL, INCOMPLETE, MESSAGE, RECOVERED, UNKNOWN, UPDATE
from dexraflow.testing.recovery_sim import AFTER, BEFORE, CRASH, Crash, Fault

CAMPAIGN, OTHER, ADD, TELL = "cam_A1B2C3D4E5F6G7H8I", "cam_Z9Y8X7W6V5U4T3S2R", "Add to campaign", "Tell the sales channel"
STEPS, ADA = [*NODES[:5], ADD], "ada@example.com"
LEADS = f"/campaigns/{CAMPAIGN}/leads/"
WITH_MESSAGE = """  message:
    destination: slack
    step: Tell the sales channel
    channel: C0123456789
    text: New qualified lead
    about: lead.email

recovery:"""


def refused(status, message):
    return {"!error": {"message": message, "httpCode": str(status)}}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("dexraflow.http.time.sleep", lambda s: None)


@pytest.fixture
def w(tmp_path):
    return World(tmp_path, "lemlist-enrollment.yaml")


@pytest.fixture
def both(w):
    """The same policy, with a Slack message after the enrollment."""
    w.edit("\nrecovery:", WITH_MESSAGE)
    w.edit("enroll_in_campaign]", "enroll_in_campaign, send_channel_message]")
    return w


def ran(w, added=None, eid="7001", nodes=None, **more):
    """`added` is how the lemlist step ended. None: it never ran, because the update before it failed."""
    nodes = nodes or STEPS
    e = w.ran(eid, nodes=nodes, failing=ERROR_429 if added is None else {"id": "555"}, **more)
    if added is not None:
        at = more.get("started", T0)
        w.hubspot.change("555", "lead_score", "87", "INTEGRATION", at + timedelta(seconds=5))
        extra = w.n8n.add("tmp", "x", nodes, {ADD: added}, started=at + timedelta(seconds=6))
        e["data"]["resultData"]["runData"][ADD] = extra["data"]["resultData"]["runData"][ADD]
        e["data"]["resultData"]["lastNodeExecuted"] = ADD
        del w.n8n.executions["tmp"]
    return e


def look(w, eid="7001", kind=ENROLL):
    return next(f for f in w.look(eid) if f.kind == kind)


def left_alone(w, *words, state=UNKNOWN, eid="7001"):
    f = look(w, eid)
    assert (f.verification, f.recoverable) == (state, False), f.reason
    for x in words:
        assert x in f.reason, f.reason
    return f


# ---------------------------------------------------------------- it works
def test_the_record_is_repaired_first_then_the_lead_is_added_once_and_read_back(w):
    ran(w)
    plan = w.approved()
    assert [a["kind"] for a in plan["body"]["actions"]] == [UPDATE, ENROLL] and w.lemlist.writes == []
    assert plan["body"]["outreach"] == {"destination": "lemlist", "account": "tea_simulated", "id": CAMPAIGN}
    out = w.engine().apply(plan["id"])
    assert out["status"] == L.DONE and out["results"][1]["why"] == "read back from lemlist"
    (lead,) = w.lemlist.leads
    assert lead["campaign"] == CAMPAIGN and lead["variables"] == {"email": ADA, "region": "emea", "dexraflowRecovery": look(w).key}
    op = w.ledger.operation(look(w).key)
    assert (op["recovery"], op["verification"], op["destination"]) == (RECOVERED, COMPLETE, "lemlist")


def test_the_request_asks_lemlist_to_refuse_doubles_and_to_keep_what_it_knows(w, monkeypatch):
    sent, real = [], w.lemlist.request
    monkeypatch.setattr(w.lemlist, "request", lambda method, url, **kw: sent.append((method, url, kw)) or real(method, url, **kw))
    ran(w, ERROR_503)
    w.engine().apply(w.approved()["id"])
    ((_, url, kw),) = [x for x in sent if x[0] != "GET"]
    assert url == f"https://api.lemlist.com/api{LEADS}" and kw["params"] == {"deduplicate": "true", "updateStrategy": "fillEmptyOnly"}
    assert set(kw["json"]) == {"email", "region", "dexraflowRecovery"}                  # no enrichment, no CRM id, no launch
    assert all(k["allow_redirects"] is False and k["auth"] == ("", "made-up-key") for _, _, k in sent)
    assert not any("review" in u or "launch" in u for _, u, _ in sent)


def test_a_second_apply_and_a_second_plan_add_nobody(w):
    ran(w)
    plan = w.approved()
    w.engine().apply(plan["id"])
    assert w.engine().apply(plan["id"])["status"] == L.DONE
    again, result, _ = w.engine().plan(w.policy, "7001")
    assert again is None and {f.verification for f in result.findings} == {COMPLETE} and len(w.lemlist.writes) == 1


def test_a_policy_with_only_an_enrollment_works(w):
    w.edit("  step: Update qualification\n  required_fields:\n    lead_score: {expected_from: source.qualification_score, type: number, min: 0, max: 100}\n", "")
    w.edit("[update_contact_properties, enroll_in_campaign]\n  allowed_fields: [lead_score]", "[enroll_in_campaign]")
    ran(w)
    assert w.engine().apply(w.approved()["id"])["status"] == L.DONE and w.hubspot.writes == [] and len(w.lemlist.leads) == 1


def test_people_are_told_last_and_only_once_the_lead_is_in(both):
    ran(both, nodes=[*STEPS, TELL])
    plan = both.approved()
    assert [a["kind"] for a in plan["body"]["actions"]] == [UPDATE, ENROLL, MESSAGE]
    both.lemlist.faults.append(Fault("POST", LEADS, 403, times=9))
    out = both.engine().apply(plan["id"])
    assert [r["outcome"] for r in out["results"]] == ["recovered", "failed", "not_attempted"] and both.slack.writes == []


def test_all_three_services_in_one_plan(both):
    ran(both, nodes=[*STEPS, TELL])
    out = both.engine().apply(both.approved()["id"])
    assert out["status"] == L.DONE and len(both.lemlist.leads) == len(both.slack.channels["C0123456789"]) == 1


@pytest.mark.parametrize("parameters,wanted", [({"resource": "lead"}, True), ({"resource": "lead", "operation": "create"}, True),
                                               ({"resource": "lead", "operation": "delete"}, False), ({"resource": "lead", "operation": "get"}, False), ({}, False)])
def test_what_follows_n8ns_own_lemlist_node_was_wanted_only_when_that_adds_a_lead(both, parameters, wanted):
    e = ran(both, ERROR_401, nodes=[*STEPS, TELL])
    next(n for n in e["workflowData"]["nodes"] if n["name"] == ADD).update(type="n8n-nodes-base.lemlist", parameters=parameters)
    assert look(both, kind=MESSAGE).recoverable == wanted


def test_the_message_waits_while_the_enrollment_is_open(both):
    ran(both, nodes=[*STEPS, TELL])
    both.lemlist.unsubscribed.add(ADA)
    f = look(both, kind=MESSAGE)
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "nobody is told yet" in f.reason


def test_the_lead_waits_while_the_contact_is_not_right(w):
    ran(w)
    w.hubspot.change("555", "lead_score", "12", "CRM_UI")
    left_alone(w, "the lead is not added yet")
    assert w.engine().plan(w.policy, "7001")[0] is None


def test_the_lead_waits_when_the_contact_could_not_be_repaired(w):
    ran(w)
    for _ in range(2):
        w.hubspot.faults.append(Fault("PATCH", "/contacts/555", 403))
        out = w.engine().apply(w.approved()["id"])
        assert [r["outcome"] for r in out["results"]] == ["failed", "not_attempted"]
    left_alone(w, "the lead is not added yet")
    assert w.engine().plan(w.policy, "7001")[0] is None and w.lemlist.writes == []


def test_a_contact_that_a_person_changed_between_the_two_writes_gets_no_lead(w):
    ran(w)
    plan = w.approved()
    engine = w.engine()
    real = engine._perform

    def perform(action, *rest):             # right after the repair was read back, before the lead is added
        if action["kind"] == ENROLL:
            w.hubspot.change("555", "lead_score", "12", "CRM_UI")
        return real(action, *rest)
    engine._perform = perform
    out = engine.apply(plan["id"])
    assert out["results"][-1]["outcome"] == "failed" and "not right any more" in out["results"][-1]["why"] and w.lemlist.writes == []


# ---------------------------------------------------------------- what n8n's step said
@pytest.mark.parametrize("failed", [ERROR_401, ERROR_429, ERROR_503, TIMEOUT, refused(403, "User is blocked")])
def test_a_failed_step_is_proposed_when_lemlist_shows_nobody(w, failed):
    ran(w, failed)
    f = look(w)
    assert (f.verification, f.recoverable) == (INCOMPLETE, True)
    assert ("no clear answer when it tried" in f.reason) == (failed in (ERROR_503, TIMEOUT))
    assert f.failure_class == c.classify_step(w.engine().source.execution("7001").step(ADD), ENROLL)[0]


def test_a_lost_answer_is_only_judged_after_the_settle_time(w):
    ran(w, TIMEOUT)
    w.now = T0 + timedelta(minutes=2)
    assert left_alone(w, "may still be on its way").wait_until


@pytest.mark.parametrize("failed", [TIMEOUT, ERROR_503, refused(409, "Lead already in the campaign"), refused(400, "Lead already in the campaign")])
def test_an_enrollment_that_worked_after_all_is_not_repeated(w, failed):
    ran(w, failed)
    w.lemlist.add(CAMPAIGN, ADA)
    assert look(w).verification == COMPLETE and w.engine().plan(w.policy, "7001")[0] is None


@pytest.mark.parametrize("ended", [{"_id": "lea_1", "campaignId": CAMPAIGN, "email": ADA}, {"ok": True}, refused(409, "Lead already in the campaign"),
                                   refused(400, "Lead already in the campaign"), {"error": "Lead already in the campaign"}])
def test_a_lead_that_was_in_and_is_gone_is_not_put_back(w, ended):
    ran(w, ended)
    left_alone(w, "Someone may have removed it")


@pytest.mark.parametrize("said", ["Lead already in other campaign", "An identifier of this lead already belongs to another contact"])
def test_an_address_that_was_in_use_elsewhere_is_left_to_a_person(w, said):
    ran(w, refused(409, said))
    f = left_alone(w, "in use there already")
    assert f.failure_class == c.DUPLICATE and "removed" not in f.reason and "campaign or contact" in c.defect(c.DUPLICATE, ENROLL)


@pytest.mark.parametrize("said,cls", [("Authorization failed - please check your credentials", c.AUTHENTICATION), ("Forbidden - perhaps check your credentials?", c.PERMISSION),
                                      ("The service is receiving too many requests from you", c.RATE_LIMIT)])
def test_what_n8n_says_when_a_step_continues_on_fail_is_understood(w, said, cls):
    ran(w, {"error": said})
    f = look(w)
    assert (f.failure_class, f.recoverable) == (cls, True), f.reason


def test_a_lead_n8n_added_to_another_campaign_is_reported(w):
    ran(w, {"_id": "lea_1", "campaignId": OTHER})
    left_alone(w, OTHER, "not the one in the policy")


@pytest.mark.parametrize("status,said", [(400, "Invalid email address"), (400, "Email address is in the graveyard"), (404, "Campaign not found")])
def test_what_lemlist_refused_for_its_content_is_not_tried_again(w, status, said):
    ran(w, refused(status, said))
    f = look(w)
    assert not f.recoverable and f.human_required and f.failure_class == c.INVALID_INPUT


def test_a_retry_whose_first_run_added_the_lead_does_not_put_it_back(w):
    ran(w, {"_id": "lea_1", "campaignId": CAMPAIGN}, eid="7001")
    ran(w, TIMEOUT, eid="7002", retryOf="7001")
    f = look(w, "7002")
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "Someone may have removed it" in f.reason


def test_a_run_whose_retry_worked_does_not_put_the_lead_back(w):
    ran(w, TIMEOUT, retrySuccessId="7002")
    left_alone(w, "Someone may have removed it")


IN = {"_id": "lea_1", "campaignId": CAMPAIGN, "email": "Ada@example.com"}


@pytest.mark.parametrize("answer", [IN, {"ok": True}, refused(409, "Lead already in the campaign")])
def test_a_lead_that_another_run_added_and_someone_removed_is_not_put_back(w, answer):
    ran(w, answer, eid="6001", started=T0 - timedelta(days=9), status="success")
    ran(w, ERROR_401)
    left_alone(w, "execution 6001 added this lead", "Someone may have removed it")


@pytest.mark.parametrize("answer,lead", [(ERROR_401, {}), (IN, {"email": "grace@example.com"}), ({"ok": True}, {"email": "grace@example.com"}), ({**IN, "campaignId": OTHER}, {})])
def test_another_run_that_did_not_add_this_lead_is_no_obstacle(w, answer, lead):
    if answer is IN:
        answer = {**IN, "email": lead["email"]}
    ran(w, answer, eid="6001", started=T0 - timedelta(days=9), lead=lead, status="success")
    ran(w, ERROR_401)
    f = look(w)
    assert f.recoverable and "please check" not in " ".join(f.evidence), (f.reason, f.evidence)


def test_a_run_that_cannot_be_read_is_told_to_the_approver(w):
    e = ran(w, IN, eid="6001", started=T0 - timedelta(days=9), status="success")
    e["data"] = None
    ran(w, ERROR_401)
    assert look(w).recoverable and "execution 6001 may have added this lead before, n8n's record does not say" in "\n".join(cli.proposal(w.planned()))


BOB, KEY = {**IN, "_id": "lea_2", "email": "bob@example.com"}, {"error": "Authorization failed - please check your credentials"}
SURE = "may have added this lead before"


@pytest.mark.parametrize("answer", [[IN, KEY], [KEY, IN], [BOB, IN], [{**IN, "campaignId": CAMPAIGN}, {"error": "timeout of 10000ms exceeded"}]])
def test_a_batch_that_added_this_lead_counts_whatever_else_failed_in_it(w, answer):
    ran(w, answer, eid="6001", started=T0 - timedelta(days=9), status="success")
    ran(w, ERROR_401)
    left_alone(w, "execution 6001 added this lead")


def test_a_retry_whose_first_run_added_the_lead_in_a_batch_does_not_put_it_back(w):
    ran(w, [IN, KEY], eid="7001")
    ran(w, ERROR_401, eid="7002", retryOf="7001")
    left_alone(w, "Someone may have removed it", eid="7002")


def test_a_run_from_before_the_step_was_renamed_counts(w):
    ran(w, IN, eid="6001", nodes=[*NODES[:5], ADD], started=T0 - timedelta(days=9), status="success")
    e = w.n8n.executions["6001"]
    e["data"]["resultData"]["runData"]["Add lead"] = e["data"]["resultData"]["runData"].pop(ADD)
    next(n for n in e["workflowData"]["nodes"] if n["name"] == ADD)["name"] = "Add lead"
    ran(w, ERROR_401)
    left_alone(w, "execution 6001 added this lead")
    e["data"]["resultData"]["runData"]["Add lead"][0]["data"]["main"][0][0]["json"] = {"ok": True}         # nothing says who
    f = look(w)
    assert f.recoverable and SURE in " ".join(f.evidence)


@pytest.mark.parametrize("answer,noted", [(TIMEOUT, True), (ERROR_503, True), ([BOB, {"error": "Lead already in the campaign"}], True),
                                          (ERROR_429, False), ([BOB, KEY], False), ([BOB, BOB], False), (refused(400, "Invalid email address"), False)])
def test_an_earlier_run_that_may_have_added_the_lead_is_told_and_a_clear_no_is_not(w, answer, noted):
    ran(w, answer, eid="6001", started=T0 - timedelta(days=9))
    ran(w, ERROR_401)
    f = look(w)
    assert f.recoverable and (SURE in " ".join(f.evidence)) == noted, f.evidence


def test_an_earlier_lost_answer_about_someone_else_is_not_mentioned(w):
    ran(w, TIMEOUT, eid="6001", started=T0 - timedelta(days=9), lead={"email": "bob@example.com"})
    ran(w, ERROR_401)
    assert SURE not in " ".join(look(w).evidence)


def test_data_that_only_names_the_campaign_and_the_address_is_no_answer_of_lemlist(w):
    e = ran(w, ERROR_401, eid="6001", started=T0 - timedelta(days=9))
    e["data"]["resultData"]["runData"]["Webhook"][0]["data"]["main"][0][0]["json"].update(campaignId=CAMPAIGN, _id="row_1")
    ran(w, ERROR_401)
    assert look(w).recoverable


def test_a_run_in_which_the_step_was_switched_off_added_nobody(w):
    e = ran(w, {"id": "555"}, eid="6001", started=T0 - timedelta(days=9), status="success")
    next(n for n in e["workflowData"]["nodes"] if n["name"] == ADD)["disabled"] = True
    ran(w, ERROR_401)
    f = look(w)
    assert f.recoverable and SURE not in " ".join(f.evidence)


PINNED = lambda e: e["workflowData"].update(pinData={"Webhook": [{"json": {}}]}) or e.update(mode="manual")                    # noqa: E731
PARTLY = lambda e: e["data"].update(startData={"destinationNode": ADD})                                                      # noqa: E731


@pytest.mark.parametrize("from_the_editor", [PINNED, PARTLY])
def test_a_run_from_the_editor_that_added_the_lead_counts(w, from_the_editor):
    from_the_editor(ran(w, IN, eid="6001", started=T0 - timedelta(days=5), status="success"))
    ran(w, ERROR_401)
    left_alone(w, "execution 6001 added this lead")


@pytest.mark.parametrize("kind", ["partly", "pinned", "canceled", "without region", "ended before"])
def test_a_run_that_cannot_have_added_this_lead_is_not_mentioned(w, kind):
    bob = {"email": "bob@example.com"}
    more = {"eid": "6001", "started": T0 - timedelta(days=5)}
    if kind == "pinned":
        PINNED(ran(w, BOB, lead=bob, **more))
    elif kind == "without region":
        ran(w, ERROR_503, lead={**bob, "region": ""}, **more)
    elif kind == "canceled":
        ran(w, TIMEOUT, lead=bob, **more)["status"] = "canceled"
    else:
        e = ran(w, None, lead=bob if kind == "partly" else {}, **more)
        e["data"]["startData"] = {"destinationNode": "Webhook"}
        for name in list(e["data"]["resultData"]["runData"]):
            if name != "Webhook":
                del e["data"]["resultData"]["runData"][name]
    ran(w, ERROR_401)
    f = look(w)
    assert f.recoverable and SURE not in " ".join(f.evidence), f.evidence


def test_the_runs_in_doubt_are_named(w):
    for n in range(7):
        ran(w, IN, eid=str(6001 + n), started=T0 - timedelta(days=5), status="success")["data"] = None
    ran(w, ERROR_401)
    text = " ".join(look(w).evidence)
    assert "executions " in text and "and 2 more may have added this lead before" in text


@pytest.mark.parametrize("service", ["slack", "lemlist"])
def test_an_outage_and_an_edited_contact_do_not_close_a_plan_that_worked(both, service):
    ran(both, nodes=[*STEPS, TELL])
    plan = both.approved()
    server, write, read = (both.slack, "chat.postMessage", "conversations.history") if service == "slack" else (both.lemlist, LEADS, "/leads/")
    down = Fault("GET", read, 503, times=9999)
    server.faults.append(Fault("POST", write, AFTER, then=lambda: server.faults.append(down)))
    assert both.engine().apply(plan["id"])["status"] == L.APPLYING
    both.now += timedelta(minutes=30)
    both.hubspot.change("555", "lead_score", "12", "CRM_UI")
    assert both.engine().apply(plan["id"])["status"] == L.APPLYING
    down.times = 0
    out = both.engine().apply(plan["id"])
    assert next(r for r in out["results"] if service in r["why"].lower())["outcome"] == "recovered" and len(server.writes) == 1


def test_the_warning_is_whole_also_after_a_long_error(w):
    e = ran(w, IN, eid="6001", started=T0 - timedelta(days=9), status="success")
    e["data"] = None
    ran(w, refused(502, "<html><body>" + "Bad gateway " * 60))
    assert "execution 6001 may have added this lead before, n8n's record does not say" in "\n".join(cli.proposal(w.planned()))


def test_a_lead_that_we_added_is_not_put_back_when_its_contact_was_made_again(w):
    ran(w)
    w.engine().apply(w.approved()["id"])
    w.lemlist.remove(ADA)
    del w.hubspot.contacts["555"]
    w.now += timedelta(days=2)
    w.hubspot.add_contact("777", w.now - timedelta(minutes=59), email=ADA, lead_score="87")
    w.ran("7009", failing={"id": "777"}, contact="777", nodes=STEPS, started=w.now - timedelta(hours=1))
    f = look(w, "7009")
    assert not f.recoverable and "may have added it" in f.reason, f.reason


@pytest.mark.parametrize("campaign,free", [(CAMPAIGN, False), (OTHER, True)])
def test_a_purge_forgets_the_person_but_not_the_campaign(w, campaign, free):
    ran(w)
    w.engine().apply(w.approved()["id"])
    w.lemlist.remove(ADA)
    w.now += timedelta(days=100)
    assert w.ledger.purge(90) and ADA.encode() not in b"".join(str(r).encode() for r in w.ledger._c.execute("select data, result from recovery_plans"))
    w.lemlist.campaigns[OTHER], w.lemlist.launches[OTHER] = {"_id": OTHER, "name": "Second", "status": "running"}, False
    w.edit(f"campaign: {CAMPAIGN}", f"campaign: {campaign}")
    ran(w, ERROR_401, eid="7009", started=w.now - timedelta(hours=1))
    assert look(w, "7009").recoverable == free, look(w, "7009").reason


def test_a_purge_removes_the_name_of_a_campaign_from_the_history(w):
    w.lemlist.campaigns[OTHER] = {"_id": OTHER, "name": "Churned Customers", "status": "running"}
    ran(w)
    plan = w.approved()
    w.lemlist.add(OTHER, ADA)
    with pytest.raises(Refused, match="Churned Customers"):
        w.engine().apply(plan["id"])
    w.now += timedelta(days=200)
    w.ledger.purge(90)
    left = [str(r) for table in ("recovery_plans", "recovery_events", "recovery_operations") for r in w.ledger._c.execute(f"select * from {table}")]
    assert left and not any("Churned" in x for x in left)


def test_when_the_other_runs_cannot_be_listed_nobody_is_added(w):
    from dexraflow.recovery.sources import EvidenceUnavailable
    ran(w, ERROR_401)
    e = w.engine(writes=False)
    real = e.source.executions

    def executions(workflow, since, *a, **kw):
        if since < T0 - timedelta(days=5):
            raise EvidenceUnavailable("n8n is away")
        return real(workflow, since, *a, **kw)
    e.source.executions = executions
    f = next(x for x in e.inspect(w.policy, "7001").findings if x.kind == ENROLL)
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "earlier executions could not be checked" in f.reason


def test_a_lead_that_we_added_for_another_run_and_someone_removed_is_not_put_back(w):
    ran(w)
    w.engine().apply(w.approved()["id"])
    w.lemlist.remove(ADA)
    w.now += timedelta(days=40)             # the first run is too old for the search in n8n
    ran(w, ERROR_401, eid="7009", started=w.now - timedelta(hours=1))
    left_alone(w, "Dexraflow saw this lead in the campaign before, or may have added it", eid="7009")


def test_a_lead_seen_for_another_run_and_removed_is_not_put_back(w):
    ran(w, TIMEOUT)
    w.lemlist.add(CAMPAIGN, ADA)
    assert look(w).verification == COMPLETE
    w.lemlist.remove(ADA)
    w.now += timedelta(days=40)
    ran(w, ERROR_401, eid="7009", started=w.now - timedelta(hours=1))
    left_alone(w, "Dexraflow saw this lead in the campaign before, or may have added it", eid="7009")


def test_the_approver_hears_that_lemlist_knows_the_person(w):
    w.lemlist.add(CAMPAIGN, ADA)
    w.lemlist.remove(ADA)
    ran(w)
    assert "please check that nobody removed them from the campaign on purpose" in "\n".join(cli.proposal(w.planned()))


# ---------------------------------------------------------------- capitals in the address
TYPED = "Ada@Example.com"


def test_an_address_typed_with_capitals_is_found_as_lemlist_has_it(w):
    ran(w, TIMEOUT, lead={"email": TYPED})
    w.lemlist.add(CAMPAIGN, ADA)
    assert look(w).verification == COMPLETE


def test_an_answer_in_small_letters_is_the_same_person(w):
    """What a real lemlist does: it finds the person under any spelling, and answers in its own."""
    w.lemlist.ignores_capitals = True
    ran(w, lead={"email": TYPED})
    assert w.engine().apply(w.approved()["id"])["status"] == L.DONE
    assert look(w).verification == COMPLETE and len(w.lemlist.writes) == 1


@pytest.mark.parametrize("where", ["example.com", ADA, "contact"])
def test_an_opt_out_is_found_whatever_the_capitals(w, where):
    ran(w, lead={"email": TYPED})
    if where == "contact":
        w.lemlist.add(CAMPAIGN, ADA)
        w.lemlist.remove(ADA)
        w.lemlist.contacts[ADA]["unsubscribed"] = True
    else:
        w.lemlist.unsubscribed.add(where)
    left_alone(w, "so the lead is not added", state=CONFLICTED)


def test_a_lead_typed_with_capitals_is_added_once_and_found_again(w):
    ran(w, lead={"email": TYPED})
    assert w.engine().apply(w.approved()["id"])["status"] == L.DONE
    assert [x["variables"]["email"] for x in w.lemlist.leads] == [TYPED] and look(w).verification == COMPLETE


# ---------------------------------------------------------------- when nobody may be written to
def test_an_address_that_opted_out_is_never_added(w):
    ran(w)
    w.hubspot.change("555", "hs_email_optout", "true")
    left_alone(w, "opted out of email in HubSpot", state=CONFLICTED)
    w.hubspot.change("555", "hs_email_optout", "false")
    assert look(w).recoverable
    w.lemlist.unsubscribed.add("example.com")
    left_alone(w, "the address's domain is on lemlist's unsubscribe list", state=CONFLICTED)
    w.lemlist.unsubscribed.clear()
    w.lemlist.unsubscribed.add(ADA)
    left_alone(w, "the address is on lemlist's unsubscribe list", state=CONFLICTED)
    w.lemlist.unsubscribed.clear()
    w.lemlist.add(CAMPAIGN, ADA)
    w.lemlist.remove(ADA)
    w.lemlist.contacts[ADA]["unsubscribed"] = True
    left_alone(w, "unsubscribed in lemlist", state=CONFLICTED)


def test_an_opt_out_from_email_only_is_an_opt_out(w):
    """A real lemlist leaves `unsubscribed` false then, and says it in the contact's fields."""
    ran(w)
    w.lemlist.add(CAMPAIGN, ADA)
    w.lemlist.remove(ADA)
    w.lemlist.contacts[ADA]["fields"]["unsubEmail"] = True
    left_alone(w, "unsubscribed in lemlist", state=CONFLICTED)


@pytest.mark.parametrize("email", ["ada+news@example.com", "ada#1@example.com", "ada%1@example.com", "ada&b=c@example.com"])
def test_an_address_with_a_special_character_is_asked_for_as_it_is(w, email):
    """Encoded in the address of the page, lemlist would look for another one and say that nobody is there."""
    from dexraflow.recovery.lemlist import LemlistCampaigns
    w.lemlist.add(CAMPAIGN, email)
    w.lemlist.contacts[email]["fields"]["unsubEmail"] = True
    asked = LemlistCampaigns("made-up", session=w.lemlist)
    assert asked.standing(email) == ("the contact is unsubscribed in lemlist", True) and len(asked.enrollments(email)) == 1


def test_hubspot_without_the_opt_out_property_is_not_taken_as_consent(w):
    ran(w)
    w.hubspot.defined.discard("hs_email_optout")
    left_alone(w, "does not show whether the contact opted out")


def test_a_lead_in_another_campaign_is_left_to_a_person(w):
    w.lemlist.campaigns[OTHER] = {"_id": OTHER, "name": "Customers", "status": "running"}
    w.lemlist.add(OTHER, ADA)
    ran(w)
    left_alone(w, "already in another lemlist campaign: Customers", state=CONFLICTED)


def test_another_address_in_hubspot_is_left_to_a_person(w):
    w.hubspot.change("555", "email", "grace@example.com")
    ran(w)
    left_alone(w, "another email address in HubSpot", state=CONFLICTED)


@pytest.mark.parametrize("status", ["ended", "archived", "errors", "something new"])
def test_a_campaign_that_is_over_takes_nobody(w, status):
    w.lemlist.campaigns[CAMPAIGN]["status"] = status
    ran(w)
    left_alone(w, status, state=CONFLICTED)


def test_an_old_execution_starts_no_emails(w):
    ran(w)
    w.now = T0 + timedelta(days=31)
    left_alone(w, "more than 30 days old")


@pytest.mark.parametrize("lead", [{"region": ""}, {"region": None}, {"region": "{{firstName}}"}, {"region": "{% if x %}"}])
def test_a_value_that_is_missing_or_a_template_is_not_sent(w, lead):
    ran(w, lead=lead)
    assert left_alone(w).failure_class == c.INVALID_INPUT


@pytest.mark.parametrize("email", ["ada", "ada@example", "a@example.com,b@example.com", "../campaigns@example.com/x", ""])
def test_something_that_is_no_address_never_reaches_lemlist(w, email):
    w.edit("email: lead.email ", "email: source.region ")
    w.edit("include: {region: source.region}", "include: {}")
    ran(w, lead={"region": email})
    left_alone(w)
    assert all(p in ("/api/team",) for _, p in w.lemlist.calls)


# ---------------------------------------------------------------- the approver knows whether emails start
@pytest.mark.parametrize("launches,words", [(True, "emails to this person can start at once"), (False, "keeps a new lead for review"), (None, "lemlist did not say")])
def test_the_plan_says_whether_the_campaign_launches_by_itself(w, launches, words):
    w.lemlist.launches[CAMPAIGN] = launches
    ran(w)
    text = "\n".join(cli.proposal(w.planned()))
    for piece in (words, "'New leads' has the status running", f'add "{ADA}" to the lemlist campaign {CAMPAIGN}', 'region: "emea"', "An email that was sent stays sent",
                  "Dexraflow repairs the HubSpot record and adds the missing lead to the lemlist campaign. It does not resume"):
        assert piece in text, piece


@pytest.mark.parametrize("statuses,said", [(["deliverable", "risky"], "when their email status is deliverable or risky"), (["deliverable", "unverified"], ""), ([], ""), (None, "")])
def test_a_campaign_that_only_launches_verified_addresses_is_described_so(w, monkeypatch, statuses, said):
    from dexraflow import doctor
    from dexraflow.testing.fake_http import FakeResponse
    real = w.lemlist.answer
    page = {"automation": {"autoReview": True, "autoReviewConditions": statuses}}
    w.lemlist.answer = lambda method, path, kw: FakeResponse(200, page) if path.endswith("/settings") else real(method, path, kw)
    ran(w)
    text = "\n".join(cli.proposal(w.planned()))
    assert "launches new leads by itself" in text and "to this person can start at once" in text and (said in text if said else "email status" not in text)
    monkeypatch.setenv("LEMLIST_API_KEY", "k")
    monkeypatch.setenv("ALLOWED_WRITE_CAMPAIGNS", CAMPAIGN)
    f = doctor.Facts()
    doctor.check_lemlist(f, w.lemlist)
    assert said in str([vars(x) for x in f.lines])


@pytest.mark.parametrize("change", [lambda s: s.launches.update({CAMPAIGN: True}), lambda s: s.campaigns[CAMPAIGN].update(status="paused"), lambda s: s.campaigns[CAMPAIGN].update(name="Other")])
def test_a_campaign_that_changed_after_the_approval_stops_the_plan(w, change):
    ran(w)
    plan = w.approved()
    change(w.lemlist)
    with pytest.raises(Refused, match="the campaign is not as it was"):
        w.engine().apply(plan["id"])
    assert w.lemlist.writes == w.hubspot.writes == []


def test_someone_who_opts_out_after_the_approval_is_not_added(w):
    ran(w)
    plan = w.approved()
    w.lemlist.unsubscribed.add(ADA)
    with pytest.raises(Refused, match="unsubscribe list"):
        w.engine().apply(plan["id"])
    w.lemlist.unsubscribed.clear()
    with pytest.raises(Refused):                            # the approval ended there
        w.engine().apply(plan["id"])
    assert w.lemlist.writes == w.hubspot.writes == []


def test_someone_who_opts_out_between_the_two_writes_is_not_added(w):
    ran(w)
    plan = w.approved()
    w.hubspot.faults.append(Fault("PATCH", "/contacts/555", {}, late=True, then=lambda: w.lemlist.unsubscribed.add(ADA)))
    out = w.engine().apply(plan["id"])
    assert [r["outcome"] for r in out["results"]] == ["recovered", "failed"] and w.lemlist.writes == []


# ---------------------------------------------------------------- never twice
def test_a_lost_answer_to_our_own_request_is_looked_up_not_repeated(w):
    ran(w)
    plan = w.approved()
    w.lemlist.faults.append(Fault("POST", LEADS, AFTER))
    out = w.engine().apply(plan["id"])
    assert out["status"] == L.DONE and len(w.lemlist.writes) == len(w.lemlist.leads) == 1


@pytest.mark.parametrize("fault", [BEFORE, 500, 503])
def test_a_request_that_may_have_arrived_is_never_sent_again(w, fault):
    ran(w)
    plan = w.approved()
    w.lemlist.faults.append(Fault("POST", LEADS, fault))
    out = w.engine().apply(plan["id"])
    assert (out["status"], out["results"][1]["outcome"]) == (L.UNRESOLVED, "unresolved") and len(w.lemlist.writes) == 1
    w.now += timedelta(hours=1)
    left_alone(w, "an earlier attempt may have added the lead")
    assert len(w.lemlist.writes) == 1


def test_a_renamed_policy_does_not_add_the_lead_again(w):
    ran(w)
    w.lemlist.faults.append(Fault("POST", LEADS, BEFORE))
    w.engine().apply(w.approved()["id"])
    w.now += timedelta(hours=1)
    w.edit("policy: recover_lead_enrollment", "policy: another_name")
    left_alone(w, "an earlier attempt may have added the lead")


def test_a_rate_limit_is_waited_out_and_the_lead_is_added_once(w):
    ran(w)
    plan = w.approved()
    w.lemlist.faults.append(Fault("POST", LEADS, 429, headers={"Retry-After": "2"}))
    assert w.engine().apply(plan["id"])["status"] == L.DONE
    assert 2.0 in w.slept and len(w.lemlist.leads) == 1


def test_n8ns_late_request_wins_the_race_and_ours_changes_nothing(w):
    ran(w, TIMEOUT)
    plan = w.approved()
    real = w.lemlist.answer

    def first_theirs(method, path, kw):
        if method == "POST":
            w.lemlist.add(CAMPAIGN, ADA)
        return real(method, path, kw)
    w.lemlist.answer = first_theirs
    out = w.engine().apply(plan["id"])
    assert out["status"] == L.NOT_NEEDED and "already in the campaign" in out["results"][0]["why"] and len(w.lemlist.leads) == 1
    assert w.ledger.operation(look(w).key)["recovery"] != RECOVERED
    w.lemlist.remove(ADA)                                   # someone takes them out: also a renamed policy leaves it so
    w.edit("policy: recover_lead_enrollment", "policy: another_name")
    assert not look(w).recoverable
    w.now += timedelta(days=20)
    assert "Dexraflow saw or added" in look(w).reason or "earlier look" in look(w).reason


def test_what_lemlist_said_about_a_lead_is_remembered(w):
    """The only sign that the lead was there is lemlist's 409 to our own request."""
    ran(w, TIMEOUT)
    plan = w.approved()
    real = w.lemlist.answer
    w.lemlist.answer = lambda method, path, kw: (method == "POST" and w.lemlist.add(CAMPAIGN, ADA), real(method, path, kw))[1]
    w.engine().apply(plan["id"])
    w.lemlist.answer = real
    w.lemlist.remove(ADA)
    w.edit("policy: recover_lead_enrollment", "policy: another_name")
    left_alone(w, "earlier look")


def test_a_broken_answer_to_our_request_is_never_followed_by_a_second_one(w):
    from requests.exceptions import ChunkedEncodingError

    from dexraflow.testing.fake_http import FakeResponse
    for n, broken in enumerate((ChunkedEncodingError("cut"), FakeResponse(200, text="<html>"), FakeResponse(200, None))):
        eid = str(7001 + n)
        email = f"ada{n}@example.com"
        w.hubspot.add_contact(f"60{n}", T0 + timedelta(seconds=3), email=email)
        w.ran(eid, lead={"email": email}, contact=f"60{n}", nodes=STEPS)
        plan = w.approved(eid)
        real, before = type(w.lemlist).answer.__get__(w.lemlist), len(w.lemlist.writes)

        def answer(method, path, kw, real=real, broken=broken):
            if method != "POST":
                return real(method, path, kw)
            if isinstance(broken, Exception):
                raise broken
            return broken
        w.lemlist.answer = answer
        assert w.engine().apply(plan["id"])["status"] == L.UNRESOLVED
        w.lemlist.answer = real
        with pytest.raises(Refused, match="unresolved"):
            w.engine().apply(plan["id"])
        assert len(w.lemlist.writes) == before + 1
        left_alone(w, "an earlier attempt may have added the lead", eid=eid)


def test_a_mark_that_the_contact_kept_from_before_never_leads_to_a_second_request(w):
    """fillEmptyOnly keeps the contact's old value, so our own lead can carry an older mark."""
    w.lemlist.add(OTHER, ADA, dexraflowRecovery="an-older-key")
    w.lemlist.remove(ADA)
    ran(w)
    plan = w.approved()
    w.lemlist.faults.append(Fault("POST", LEADS, AFTER))
    out = w.engine().apply(plan["id"])
    assert out["results"][1]["outcome"] == "unverified" and len(w.lemlist.writes) == len(w.lemlist.leads) == 1
    assert "nothing shows that Dexraflow made it" in out["results"][1]["why"]
    w.now += timedelta(hours=1)
    w.engine().apply(plan["id"])
    assert len(w.lemlist.writes) == 1 and look(w).verification == COMPLETE


def test_a_lead_someone_else_added_after_our_lost_request_is_not_called_ours(w):
    ran(w)
    plan = w.approved()
    w.lemlist.faults.append(Fault("POST", LEADS, 503, then=lambda: w.lemlist.add(CAMPAIGN, ADA)))
    out = w.engine().apply(plan["id"])
    assert out["results"][1]["outcome"] == "unverified" and len(w.lemlist.writes) == len(w.lemlist.leads) == 1


def test_a_lead_that_got_into_another_campaign_meanwhile_is_refused_by_lemlist(w):
    w.lemlist.campaigns[OTHER] = {"_id": OTHER, "name": "Customers", "status": "running"}
    ran(w, TIMEOUT)
    plan = w.approved()
    real = w.lemlist.answer
    w.lemlist.answer = lambda method, path, kw: (method == "POST" and w.lemlist.add(OTHER, ADA), real(method, path, kw))[1]
    out = w.engine().apply(plan["id"])
    assert out["status"] == L.FAILED and "another campaign" in out["results"][0]["why"] and [x["campaign"] for x in w.lemlist.leads] == [OTHER]


@pytest.mark.parametrize("kind,leads", [(CRASH, 1), (BEFORE, 0)])
def test_after_a_crash_the_next_run_only_reads(w, kind, leads):
    ran(w)
    plan = w.approved()
    w.lemlist.faults.append(Fault("POST", LEADS, kind))
    if kind == CRASH:
        with pytest.raises(Crash):
            w.engine().apply(plan["id"])
        w.now += timedelta(hours=3)
        assert w.engine().apply(plan["id"])["status"] == L.DONE
    else:
        assert w.engine().apply(plan["id"])["status"] == L.UNRESOLVED
    assert len(w.lemlist.writes) == 1 and len(w.lemlist.leads) == leads


def test_a_lead_that_is_not_listed_yet_is_not_added_again(w):
    ran(w)
    plan = w.approved()
    w.lemlist.shows = lambda lead: False
    out = w.engine().apply(plan["id"])
    assert out["status"] == L.APPLYING and out["results"][1]["outcome"] == "unverified"
    w.lemlist.shows = lambda lead: True
    w.now += timedelta(hours=1)
    assert w.engine().apply(plan["id"])["status"] == L.DONE and len(w.lemlist.writes) == 1


@pytest.mark.parametrize("fault", [None, AFTER])
@pytest.mark.parametrize("contact_lags", [True, False])
def test_a_lead_that_is_listed_a_second_later_is_recognised(both, fault, contact_lags):
    """lemlist can show the new contact before it lists the lead. That is our own doing, not a change."""
    ran(both, nodes=[*STEPS, TELL])
    plan = both.approved()
    real, sent = both.lemlist.answer, []

    def answer(method, path, kw):
        r = real(method, path, kw)
        if method == "POST":
            sent.append(both.now)
        elif sent and both.now < sent[0] + timedelta(seconds=1):
            if "/leads/" in path:
                r = type(r)(404, text="Lead not found")
            elif path.endswith("/contacts") and contact_lags and r.status_code == 200:
                r = type(r)(200, [{**r.json()[0], "campaigns": []}])
        return r
    both.lemlist.answer = answer
    if fault:
        both.lemlist.faults.append(Fault("POST", LEADS, fault))
    out = both.engine().apply(plan["id"])
    assert [x["outcome"] for x in out["results"]] == ["recovered"] * 3 and len(both.lemlist.writes) == len(both.slack.writes) == 1


def test_a_contact_that_a_person_changed_ends_a_plan_with_only_the_enrollment(w):
    ran(w, ERROR_401)
    plan = w.approved()
    assert [a["kind"] for a in plan["body"]["actions"]] == [ENROLL]
    w.hubspot.change("555", "lead_score", "12", "CRM_UI")
    with pytest.raises(Refused, match="no longer fits"):
        w.engine().apply(plan["id"])
    w.hubspot.change("555", "lead_score", "87", "INTEGRATION")
    with pytest.raises(Refused):
        w.engine().apply(plan["id"])
    assert w.lemlist.writes == []


def test_a_lead_removed_after_a_look_is_not_put_back(w):
    ran(w, TIMEOUT)
    w.lemlist.add(CAMPAIGN, ADA)
    assert look(w).verification == COMPLETE
    w.lemlist.remove(ADA)
    left_alone(w, "was in the campaign at an earlier look")


def test_a_lead_removed_after_our_recovery_is_not_put_back(w):
    ran(w)
    w.engine().apply(w.approved()["id"])
    w.lemlist.remove(ADA)
    f = look(w)
    assert not f.recoverable and "already recovered this once" in f.reason


# ---------------------------------------------------------------- the guards
def test_a_campaign_that_is_not_allowed_gets_nobody_and_nothing_else_is_written(w):
    ran(w)
    plan = w.approved()
    w.campaigns.clear()
    with pytest.raises(DexraflowError, match="not in ALLOWED_WRITE_CAMPAIGNS") as e:
        w.engine().apply(plan["id"])
    assert e.value.code == "DX302" and w.lemlist.writes == w.hubspot.writes == []


def test_the_connector_itself_refuses_too(w):
    for lemlist in (LemlistCampaigns("k", {CAMPAIGN}, session=w.lemlist), LemlistCampaigns("k", {OTHER}, read_only=False, session=w.lemlist)):
        with pytest.raises(DestinationError, match="write refused"):
            lemlist.enroll(CAMPAIGN, ADA, {}, "key")
    assert w.lemlist.calls == []


def test_looking_can_never_write_whatever_the_settings_say(monkeypatch):
    monkeypatch.setenv("LEMLIST_API_KEY", "k")
    monkeypatch.setenv("ALLOWED_WRITE_CAMPAIGNS", f"{CAMPAIGN}, {OTHER}")
    with pytest.raises(DestinationError, match="only reads"):
        LemlistCampaigns.from_env().check_writable(ENROLL, CAMPAIGN)
    LemlistCampaigns.from_env(for_apply=True).check_writable(ENROLL, OTHER)
    monkeypatch.delenv("ALLOWED_WRITE_CAMPAIGNS")
    with pytest.raises(DestinationError, match="ALLOWED_WRITE_CAMPAIGNS"):
        LemlistCampaigns.from_env(for_apply=True).check_writable(ENROLL, CAMPAIGN)


def test_a_plan_for_another_team_is_refused(w):
    ran(w)
    plan = w.approved()
    w.lemlist.team = "tea_other"
    with pytest.raises(Refused, match="another lemlist team"):
        w.engine().apply(plan["id"])
    assert w.lemlist.writes == []


def test_a_dry_run_and_every_look_only_read(w):
    ran(w)
    plan = w.approved()
    _, rows, problem = w.engine().check_apply(plan["id"])
    assert problem == "" and [r["state"] for r in rows] == ["ready", "ready"] and w.lemlist.writes == []


# ---------------------------------------------------------------- answers that cannot be used
ONE = {"_id": "ctc_1", "email": ADA, "unsubscribed": False, "campaigns": [], "fields": {}}


def test_the_contact_used_in_these_tests_is_a_good_one(w):
    ran(w)
    w.lemlist.faults.append(Fault("GET", "/contacts", [ONE], times=99))
    assert look(w).recoverable


@pytest.mark.parametrize("path,answer", [
    ("/leads/", 500), ("/leads/", {}), ("/leads/", {"error": "x"}), ("/contacts", 500), ("/contacts", {"error": "x"}), ("/contacts", []), ("/contacts", ["x"]),
    ("/contacts", [{**ONE, "unsubscribed": None}]), ("/contacts", [{**ONE, "campaigns": None}]), ("/contacts", [{**ONE, "fields": "x"}]), ("/contacts", [{**ONE, "fields": None}]), ("/contacts", [{k: v for k, v in ONE.items() if k != "fields"}]), ("/contacts", [{**ONE, "_id": ""}]),
    ("/contacts", [{**ONE, "email": "bob@example.com"}]), ("/contacts", [{k: v for k, v in ONE.items() if k != "email"}]), ("/contacts", [{k: v for k, v in ONE.items() if k != "unsubscribed"}]),
    ("/contacts", [{k: v for k, v in ONE.items() if k != "campaigns"}]), ("/unsubscribes/", 503), (f"/campaigns/{CAMPAIGN}", 404),
    (f"/campaigns/{CAMPAIGN}", {"_id": "cam_other", "status": "running"}), (f"/campaigns/{CAMPAIGN}", {"_id": CAMPAIGN}), ("/settings", 500), ("/leads/", 404), ("/contacts", 404), ("/unsubscribes/", 404)])
def test_an_answer_that_is_not_the_documented_one_never_counts_as_nobody(w, path, answer):
    ran(w)
    w.lemlist.faults.append(Fault("GET", path, answer, times=99))
    left_alone(w, "lemlist could not be read")
    assert [a["kind"] for a in w.planned()["body"]["actions"]] == [UPDATE]                 # the record can still be repaired


@pytest.mark.parametrize("path", ["/leads/", "/contacts", "/unsubscribes/", f"/campaigns/{CAMPAIGN}", "/settings"])
def test_an_empty_answer_never_counts_as_nobody(w, path):
    from dexraflow.testing.fake_http import FakeResponse
    ran(w)
    real, null = w.lemlist.answer, type("Null", (FakeResponse,), {"json": lambda self: None})
    w.lemlist.answer = lambda method, p, kw: null(200) if path in p else real(method, p, kw)
    left_alone(w, "lemlist could not be read")


def test_a_campaign_id_that_lemlist_does_not_know_is_told_as_such(w):
    ran(w)
    del w.lemlist.campaigns[CAMPAIGN]
    f = left_alone(w, "lemlist has no campaign with this id", CAMPAIGN)
    assert f.failure_class == c.INVALID_INPUT


def test_an_address_in_the_name_of_a_campaign_is_not_shown(w):
    w.lemlist.campaigns[CAMPAIGN]["name"] = "For colleague@example.org"
    ran(w)
    assert "colleague@" not in "\n".join(cli.proposal(w.planned()))


def test_a_contact_that_lists_a_campaign_the_leads_do_not_is_not_nobody(w):
    ran(w)
    w.lemlist.add(CAMPAIGN, ADA)
    w.lemlist.shows = lambda lead: False
    left_alone(w, "do not agree")


def test_a_lead_with_another_address_is_not_an_answer(w):
    from dexraflow.testing.fake_http import FakeResponse
    real = w.lemlist.answer
    row = {"_id": "lea_9", "campaign": {"id": CAMPAIGN}, "variables": {"email": "grace@example.com"}}
    w.lemlist.answer = lambda method, path, kw: FakeResponse(200, [row]) if "/leads/" in path and method == "GET" else real(method, path, kw)
    ran(w)
    left_alone(w, "another address")


def test_an_outage_of_lemlist_leaves_the_rest_working_but_a_bad_key_stops(w):
    ran(w)
    w.lemlist.faults.append(Fault("GET", "/team", 503, times=99))
    look(w)
    w.lemlist.faults[:] = [Fault("GET", "/team", 401, times=99)]
    with pytest.raises(DexraflowError) as e:
        w.look()
    assert e.value.code == "DX209"


def test_no_key_is_said_plainly_and_only_when_the_policy_needs_one(w, tmp_path):
    ran(w)
    e = w.engine(writes=False)
    e.outreach = LemlistCampaigns("", session=w.lemlist)
    with pytest.raises(DexraflowError, match="LEMLIST_API_KEY is not set") as err:
        e.inspect(w.policy, "7001")
    assert err.value.code == "DX102" and w.lemlist.calls == []
    (tmp_path / "b").mkdir()
    other = World(tmp_path / "b")
    other.ran()
    e = other.engine(writes=False)
    e.outreach = LemlistCampaigns("", session=other.lemlist)
    assert e.plan(other.policy, "7001")[0] and other.lemlist.calls == []


@pytest.mark.parametrize("key", ["k\u2026", "k\nsecond", "k 2"])
def test_a_key_with_stray_characters_is_refused_before_any_call(w, key):
    with pytest.raises(DestinationError) as e:
        LemlistCampaigns(key, session=w.lemlist).check_account()
    assert e.value.code == "DX209" and "second" not in str(e.value) and w.lemlist.calls == []


def test_lemlists_words_are_shown_without_addresses_and_never_stored(w):
    from dexraflow.testing.fake_http import FakeResponse
    ran(w)
    plan = w.approved()
    real = w.lemlist.answer
    w.lemlist.answer = lambda method, path, kw: FakeResponse(403, text="colleague@example.org lacks the permission Create contacts") if method == "POST" else real(method, path, kw)
    out = w.engine().apply(plan["id"])
    assert "Create contacts" in out["results"][1]["detail"] and "colleague@" not in json.dumps(out)
    assert b"Create contacts" not in w.db.read_bytes() and b"made-up-key" not in w.db.read_bytes()


# ---------------------------------------------------------------- the policy
@pytest.mark.parametrize("old,new,field", [
    (f"campaign: {CAMPAIGN}", "campaign: New leads", "enrollment.campaign"), ("destination: lemlist", "destination: apollo", "enrollment.destination"),
    ("email: lead.email", "email: nothing.email", "enrollment.email"), ("    email: lead.email", "    emial: lead.email", "enrollment.emial"),
    ("include: {region:", "include: {crmId:", "enrollment.include.crmId"), ("include: {region:", "include: {Email:", "enrollment.include.Email"),
    ("include: {region:", "include: {'a b':", "enrollment.include.a b"), ("include: {region: source.region}", "include: 5", "enrollment.include"),
    ("step: Add to campaign", "step: Update qualification", "enrollment.step"), (", enroll_in_campaign]", "]", "allowed_actions")])
def test_a_wrong_setting_is_refused_with_its_line(w, old, new, field):
    w.edit(old, new)
    found = policies.problems(w.path.read_text(encoding="utf-8"))
    assert any(field in p.field and p.line for p in found), found


def test_the_message_cannot_be_the_step_that_enrolls(both):
    both.edit("step: Tell the sales channel", "step: Add to campaign")
    assert any("message.step" in p.field for p in policies.problems(both.path.read_text(encoding="utf-8")))


# ---------------------------------------------------------------- what people see
def test_the_command_line_names_lemlist(w, monkeypatch):
    told, printed = [], []
    monkeypatch.setattr("dexraflow.notify.get_notifier", lambda: type("N", (), {"send": lambda self, text: told.append(text) or True})())
    ran(w, ERROR_401)
    engine = w.engine()
    run = lambda *words: cli.run(_parser().parse_args(["recovery", *words]), out=printed.append, engine=engine)            # noqa: E731
    assert run("inspect", "--execution-id", "7001", "--policy", str(w.path)) == cli.EXIT_FOUND
    assert "What HubSpot and lemlist show (contact 555)" in printed[-3] + "".join(printed) and "nothing was written to HubSpot, lemlist or n8n" in "\n".join(printed)
    assert run("plan", "--execution-id", "7001", "--policy", str(w.path), "--notify") == 0
    assert "1 lead added to a lemlist campaign, about one HubSpot contact" in told[0] and ADA not in told[0]
    assert "Renew the lemlist credential in n8n" in "\n".join(printed)
    engine.approve(1001, "Ada", engine.ledger.plan(1001)["digest"])
    assert run("apply", "RP-1001") == 0
    text = "\n".join(printed)
    assert "recovered, and verified in lemlist." in text and "repairs the HubSpot record" not in text and w.hubspot.writes == []
    assert run("plan", "--execution-id", "7001", "--policy", str(w.path)) == 0 and "HubSpot and lemlist show every outcome" in "\n".join(printed)


def test_an_alert_about_the_step_gives_advice_about_lemlist(w):
    from dexraflow.recovery import alerts
    ran(w, refused(403, "User is blocked"))
    (p,) = alerts.recurring([w.engine().inspect(w.policy, "7001")], w.ledger, {ADD}, 1, T0 - timedelta(days=1))
    assert (p.step, p.cause) == (ADD, c.PERMISSION) and "lemlist user" in p.fix


def test_doctor_reads_the_campaign_and_adds_nobody(w, monkeypatch):
    from dexraflow import doctor

    def lines(key, campaigns):
        monkeypatch.setenv("LEMLIST_API_KEY", key)
        monkeypatch.setenv("ALLOWED_WRITE_CAMPAIGNS", campaigns)
        f = doctor.Facts()
        doctor.check_lemlist(f, w.lemlist)
        return [(x.status, x.code) for x in f.lines]
    assert lines("k", f"{CAMPAIGN},{OTHER}") == [("pass", None), ("pass", None), ("warn", "DX602")] and w.lemlist.writes == []
    w.lemlist.campaigns[CAMPAIGN]["status"] = "ended"
    assert lines("k", CAMPAIGN)[-1] == ("warn", "DX602")
    assert lines("k", "") == [("pass", None)] * 2 and lines("", CAMPAIGN) == [("warn", "DX102")] and lines("", "") == []
    w.lemlist.faults.append(Fault("GET", "/team", 401))
    assert lines("k", "") == [("warn", "DX209")]
