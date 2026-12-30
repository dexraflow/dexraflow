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
from dexraflow.recovery.model import COMPLETE, ENROLL, INCOMPLETE, MESSAGE, RECOVERED, UNKNOWN, UPDATE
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
        w.hubspot.change("555", "lead_score", "87", "INTEGRATION", T0 + timedelta(seconds=5))
        extra = w.n8n.add("tmp", "x", nodes, {ADD: added}, started=T0 + timedelta(seconds=6))
        e["data"]["resultData"]["runData"][ADD] = extra["data"]["resultData"]["runData"][ADD]
        e["data"]["resultData"]["lastNodeExecuted"] = ADD
        del w.n8n.executions["tmp"]
    return e


def look(w, eid="7001", kind=ENROLL):
    return next(f for f in w.look(eid) if f.kind == kind)


def left_alone(w, *words):
    f = look(w)
    assert (f.verification, f.recoverable) == (UNKNOWN, False), f.reason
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


def test_the_message_waits_while_the_enrollment_is_open(both):
    ran(both, nodes=[*STEPS, TELL])
    both.lemlist.unsubscribed.add(ADA)
    f = look(both, kind=MESSAGE)
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "nobody is told yet" in f.reason


# ---------------------------------------------------------------- what n8n's step said
@pytest.mark.parametrize("failed", [ERROR_401, ERROR_429, ERROR_503, TIMEOUT, refused(403, "User is blocked")])
def test_a_failed_step_is_proposed_when_lemlist_shows_nobody(w, failed):
    ran(w, failed)
    f = look(w)
    assert (f.verification, f.recoverable) == (INCOMPLETE, True)
    assert ("please check" in f.reason) == (failed in (ERROR_503, TIMEOUT))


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
                                   refused(400, "Lead already in the campaign"), refused(409, "Lead already in other campaign")])
def test_a_lead_that_was_in_and_is_gone_is_not_put_back(w, ended):
    ran(w, ended)
    left_alone(w, "Someone may have removed it")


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


# ---------------------------------------------------------------- when nobody may be written to
def test_an_address_that_opted_out_is_never_added(w):
    ran(w)
    w.hubspot.change("555", "hs_email_optout", "true")
    left_alone(w, "opted out of email in HubSpot")
    w.hubspot.change("555", "hs_email_optout", "false")
    assert look(w).recoverable
    w.lemlist.unsubscribed.add("example.com")
    left_alone(w, "the address's domain is on lemlist's unsubscribe list")
    w.lemlist.unsubscribed.clear()
    w.lemlist.unsubscribed.add(ADA)
    left_alone(w, "the address is on lemlist's unsubscribe list")
    w.lemlist.unsubscribed.clear()
    w.lemlist.add(CAMPAIGN, ADA)
    w.lemlist.remove(ADA)
    w.lemlist.contacts[ADA]["unsubscribed"] = True
    left_alone(w, "unsubscribed in lemlist")


def test_hubspot_without_the_opt_out_property_is_not_taken_as_consent(w):
    ran(w)
    w.hubspot.defined.discard("hs_email_optout")
    left_alone(w, "does not show whether the contact opted out")


def test_a_lead_in_another_campaign_is_left_to_a_person(w):
    w.lemlist.campaigns[OTHER] = {"_id": OTHER, "name": "Customers", "status": "running"}
    w.lemlist.add(OTHER, ADA)
    ran(w)
    left_alone(w, "already in another lemlist campaign: Customers")


def test_another_address_in_hubspot_is_left_to_a_person(w):
    w.hubspot.change("555", "email", "grace@example.com")
    ran(w)
    left_alone(w, "another email address in HubSpot")


@pytest.mark.parametrize("status", ["ended", "archived", "errors", "something new"])
def test_a_campaign_that_is_over_takes_nobody(w, status):
    w.lemlist.campaigns[CAMPAIGN]["status"] = status
    ran(w)
    left_alone(w, status)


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
    assert w.lemlist.writes == []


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
@pytest.mark.parametrize("path,answer", [
    ("/leads/", 500), ("/leads/", {}), ("/leads/", {"error": "x"}), ("/contacts/", 500), ("/contacts/", {"error": "x"}), ("/unsubscribes/", 503), (f"/campaigns/{CAMPAIGN}", 404),
    (f"/campaigns/{CAMPAIGN}", {"_id": "cam_other", "status": "running"}), (f"/campaigns/{CAMPAIGN}", {"_id": CAMPAIGN}), ("/settings", 500), ("/leads/", 404), ("/contacts/", 404), ("/unsubscribes/", 404)])
def test_an_answer_that_is_not_the_documented_one_never_counts_as_nobody(w, path, answer):
    ran(w)
    w.lemlist.faults.append(Fault("GET", path, answer, times=99))
    left_alone(w, "lemlist could not be read")
    assert [a["kind"] for a in w.planned()["body"]["actions"]] == [UPDATE]                 # the record can still be repaired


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
    assert lines("k", f"{CAMPAIGN},{OTHER}") == [("pass", None), ("pass", None), ("warn", "DX601")] and w.lemlist.writes == []
    assert lines("k", "") == [("pass", None)] * 2 and lines("", CAMPAIGN) == [("warn", "DX102")] and lines("", "") == []
    w.lemlist.faults.append(Fault("GET", "/team", 401))
    assert lines("k", "") == [("warn", "DX209")]
