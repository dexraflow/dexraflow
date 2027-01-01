"""A Slack message that a workflow did not send, against simulated n8n, HubSpot and Slack servers."""
import json
import re
import time
from datetime import timedelta

import pytest
from recovery_world import ERROR_401, ERROR_429, ERROR_503, EXAMPLES, LEAD, NODES, T0, TIMEOUT, World, stored

from dexraflow.cli import _parser
from dexraflow.errors import DexraflowError
from dexraflow.recovery import classify as c
from dexraflow.recovery import cli
from dexraflow.recovery import ledger as L
from dexraflow.recovery import n8n
from dexraflow.recovery import policy as policies
from dexraflow.recovery.engine import Refused
from dexraflow.recovery.model import COMPLETE, CONFLICTED, INCOMPLETE, MESSAGE, RECOVERED, REPORTED_SUCCESS, UNKNOWN, UPDATE
from dexraflow.recovery.slack import SlackChannels
from dexraflow.testing.recovery_sim import AFTER, BEFORE, CRASH, Crash, Fault

CHANNEL, TELL = "C0123456789", "Tell the sales channel"
STEPS = [*NODES[:5], TELL]
POST, HISTORY = "chat.postMessage", "conversations.history"
SENT_BY_N8N = "New qualified lead: ada@example.com, score 87"


def slack_error(code):
    return {"!error": {"message": f'Slack error response: "{code}"'}}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("dexraflow.http.time.sleep", lambda s: None)


@pytest.fixture
def w(tmp_path):
    return World(tmp_path, "slack-message.yaml")


def ran(w, message=None, eid="7001", **more):
    """The record is right. `message` is how the Slack step ended; None: it never ran, because the update failed."""
    e = w.ran(eid, nodes=STEPS, failing=ERROR_429 if message is None else {"id": "555"}, **more)
    if message is not None:
        w.hubspot.change("555", "lead_score", "87", "INTEGRATION", T0 + timedelta(seconds=5))
        extra = w.n8n.add("tmp", "x", STEPS, {TELL: message}, started=T0 + timedelta(seconds=6))
        e["data"]["resultData"]["runData"][TELL] = extra["data"]["resultData"]["runData"][TELL]
        e["data"]["resultData"]["lastNodeExecuted"] = TELL
        del w.n8n.executions["tmp"]
    return e


def look(w, eid="7001"):
    return next(f for f in w.look(eid) if f.kind == MESSAGE)


def in_channel(w):
    return w.slack.channels[CHANNEL]


# ---------------------------------------------------------------- it works
def test_the_record_is_repaired_first_then_one_message_is_sent_and_read_back(w):
    ran(w)
    plan = w.approved()
    assert [a["kind"] for a in plan["body"]["actions"]] == [UPDATE, MESSAGE] and w.slack.writes == []
    assert plan["body"]["channel"] == {"destination": "slack", "account": "T0SIMULATED", "id": CHANNEL}
    out = w.engine().apply(plan["id"])
    assert out["status"] == L.DONE and out["results"][1]["why"] == "read back from Slack"
    (m,) = in_channel(w)
    assert m["text"].startswith("New qualified lead\nLead: <mailto:ada@example.com|ada@example.com>\nScore: 87\nRegion: emea\nSent by Dexraflow")
    assert m["metadata"] == {"event_type": "dexraflow_recovery", "event_payload": {"key": look(w).key}}
    op = w.ledger.operation(look(w).key)
    assert (op["recovery"], op["verification"], op["destination"]) == (RECOVERED, COMPLETE, "slack")


def test_a_second_apply_and_a_second_plan_send_nothing(w):
    ran(w)
    plan = w.approved()
    w.engine().apply(plan["id"])
    assert w.engine().apply(plan["id"])["status"] == L.DONE
    again, result, _ = w.engine().plan(w.policy, "7001")
    assert again is None and {f.verification for f in result.findings} == {COMPLETE} and len(w.slack.writes) == 1


def test_a_policy_with_only_a_message_works(w):
    w.edit("  step: Update qualification\n  required_fields:\n    lead_score: {expected_from: source.qualification_score, type: number, min: 0, max: 100}\n", "")
    w.edit("[update_contact_properties, send_channel_message]\n  allowed_fields: [lead_score]", "[send_channel_message]")
    ran(w)
    plan = w.approved()
    assert w.engine().apply(plan["id"])["status"] == L.DONE and w.hubspot.writes == [] and len(in_channel(w)) == 1


def test_the_id_in_the_text_is_enough_when_slack_drops_the_metadata(w):
    ran(w)
    plan = w.approved()
    w.slack.faults.append(Fault("POST", POST, AFTER, then=lambda: in_channel(w)[0].pop("metadata")))
    assert w.engine().apply(plan["id"])["status"] == L.DONE and len(in_channel(w)) == 1


# ---------------------------------------------------------------- was it sent already?
@pytest.mark.parametrize("said", [{"ok": True, "channel": CHANNEL, "message_timestamp": "?"}, {"ok": True, "channel": CHANNEL, "ts": "?"}])
def test_the_message_slack_named_to_n8n_is_found_whatever_its_words(w, said):
    m = w.slack.add(CHANNEL, "Hooray, a lead", T0 + timedelta(seconds=7))
    ran(w, {k: m["ts"] if v == "?" else v for k, v in said.items()}, status="success")
    f = look(w)
    assert (f.execution_state, f.verification) == (REPORTED_SUCCESS, COMPLETE)
    in_channel(w).clear()
    f = look(w)
    assert (f.verification, f.recoverable, f.human_required) == (UNKNOWN, False, True)


def test_a_message_sent_to_another_channel_is_reported_and_not_sent_again(w):
    ran(w, {"ok": True, "channel": "C0999999999", "ts": "1.1"}, status="success")
    f = look(w)
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "C0999999999" in f.reason


@pytest.mark.parametrize("message", [
    {"text": SENT_BY_N8N},
    {"text": "", "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "new  qualified lead"}}, {"type": "context", "elements": [{"type": "mrkdwn", "text": "ada@example.com"}]}]},
    {"text": "", "attachments": [{"title": "New qualified lead", "fields": [{"title": "Email", "value": "ada@example.com"}]}]}])
def test_the_workflows_own_message_is_recognised_by_its_words_and_the_lead(w, message):
    text = message.pop("text")
    w.slack.add(CHANNEL, text, T0 + timedelta(seconds=7), **message)
    ran(w, TIMEOUT)
    assert look(w).verification == COMPLETE


@pytest.mark.parametrize("text", ["New qualified lead: grace@example.com", "New qualified lead: ada@example.com.au", "New qualified lead: x.ada@example.com",
                                  "Has anyone called ada@example.com?"])
def test_a_message_about_another_lead_or_another_thing_is_not_it(w, text):
    w.slack.add(CHANNEL, text, T0 + timedelta(seconds=7))
    ran(w)
    f = look(w)
    assert (f.verification, f.recoverable) == (INCOMPLETE, True)
    assert ("Please check: 1 other message there mentions this lead" in f.reason) == text.startswith("Has anyone")


def test_a_message_from_before_the_execution_does_not_count(w):
    w.slack.add(CHANNEL, SENT_BY_N8N, T0 - timedelta(days=1))
    ran(w)
    assert look(w).verification == INCOMPLETE


def test_two_messages_are_a_conflict(w):
    for _ in range(2):
        w.slack.add(CHANNEL, SENT_BY_N8N, T0 + timedelta(seconds=7))
    ran(w, TIMEOUT)
    f = look(w)
    assert (f.verification, f.failure_class) == (CONFLICTED, c.DUPLICATE)


def test_every_page_of_the_channel_is_read(w):
    w.slack.add(CHANNEL, SENT_BY_N8N, T0 + timedelta(seconds=7))
    for i in range(5):
        w.slack.add(CHANNEL, f"chat {i}", T0 + timedelta(seconds=20 + i))
    w.slack.page = 2
    ran(w, TIMEOUT)
    assert look(w).verification == COMPLETE and sum(p.endswith(HISTORY) for _, p in w.slack.calls) == 3


def by_name(w, name):
    w.edit("about: lead.email", "about: source.name")
    w.lead = {"name": name}


@pytest.mark.parametrize("name,said", [
    ("Ann Lee", "New qualified lead: _Ann Lee_, score 87"), ("Ann Lee", "New *qualified* lead: *Ann Lee*"), ("Anna Weiß", "New qualified lead: Anna Weiß, score 87"),
    ("İpek Kaya", "New qualified lead: İpek Kaya"), ("José Núñez", "New qualified lead: Jose\u0301 Nu\u0301n\u0303ez"), ("Ann Lee", "Ann Lee\nNew qualified lead\nScore: 87"),
    ("+1 555 010", "New qualified lead\n+1 555 010\nada"), ("https://acme.example", "New qualified lead: https://acme.example"), ("R&D <Lab>", "New qualified lead: R&amp;D &lt;Lab&gt;"),
    ("Foo * Bar", "New qualified lead: Foo * Bar"), ("Pat O'Brien", "New qualified lead: Pat O\u2019Brien"), ("अनिल", "New qualified lead: अनिल, score 87")])
def test_a_name_is_recognised_however_slack_shows_it(w, name, said):
    """It is no proof: another lead can have the same name. So nobody is told twice, and nobody calls it done."""
    by_name(w, name)
    ran(w, lead=w.lead)
    plan = w.approved()
    w.slack.add(CHANNEL, said)
    f = look(w)
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "has these words" in f.reason
    with pytest.raises(Refused, match="can be about another lead"):
        w.engine().apply(plan["id"])
    assert w.slack.writes == []


@pytest.mark.parametrize("name,said", [
    ("Ann Lee", "New qualified lead: Ann Lee Smith"), ("Ann Lee", "New qualified lead: Mary Ann Lee"), ("+1 555 010", "New qualified lead: +1 555 010 0100"),
    ("https://acme.example", "New qualified lead: https://acme.example/careers"), ("李小娜", "New qualified lead: 李小娜女士"), ("Ann Lee", "Disqualified leads and new qualified leads: Ann Lee"),
    ("Smith", "New qualified lead: Smith &amp; Sons"), ("Johnson", "New qualified lead: Johnson &amp; Johnson"), ("Smith", "New qualified lead: Sons &amp; Smith"),
    ("राम कुमार", "New qualified lead: राम कुमारी"), ("अनिल", "New qualified lead: अनिला")])
def test_a_message_that_may_be_about_another_lead_is_left_to_a_person(w, name, said):
    by_name(w, name)
    w.slack.add(CHANNEL, said, T0 + timedelta(seconds=7))
    ran(w, lead=w.lead)
    f = look(w)
    assert (f.verification, f.recoverable, f.human_required) == (UNKNOWN, False, True) and "A person has to look" in f.reason


def test_the_opposite_news_and_a_persons_own_words_are_not_taken_for_the_message(w):
    w.edit("text: New qualified lead", "text: Qualified lead")
    m = w.slack.add(CHANNEL, "Disqualified lead: ada@example.com", T0 + timedelta(seconds=7))
    ran(w)
    assert (look(w).verification, look(w).human_required) == (UNKNOWN, True)
    in_channel(w).remove(m)
    w.slack.add(CHANNEL, "Why is there no 'Qualified lead' for ada@example.com?", T0 + timedelta(seconds=8), bot_id=None, user="U1")
    assert (look(w).verification, look(w).human_required) == (UNKNOWN, True)


@pytest.mark.parametrize("said,verdict", [("New qualified lead: Ada/<mailto:ada@example.com|ada@example.com>/score 87", COMPLETE),
                                          ("New qualified lead: https://crm.example.com/leads/ada@example.com", UNKNOWN)])
def test_an_address_inside_a_path_is_seen(w, said, verdict):
    w.slack.add(CHANNEL, "x", T0 + timedelta(seconds=7))["text"] = said
    ran(w)
    assert look(w).verification == verdict


@pytest.mark.parametrize("field", ["author_name", "footer"])
def test_the_lead_can_stand_anywhere_in_an_attachment(w, field):
    w.slack.add(CHANNEL, "New qualified lead", T0 + timedelta(seconds=7), attachments=[{field: "ada@example.com"}])
    ran(w)
    assert look(w).verification == COMPLETE


def test_messages_as_a_real_slack_returned_them(w):
    """Recorded in a test channel on 2026-12-29, with other ids: the text is there twice, and addresses are links."""
    def real(lines, address, **more):
        return {"user": "U0000000001", "type": "message", "ts": f"{int(T0.timestamp()) + 7}.330569", "bot_id": "B0000000001", "app_id": "A0000000001", "team": "T0SIMULATED",
                "text": f"{lines}<mailto:{address}|{address}>", "bot_profile": {"id": "B0000000001", "name": "Dexraflow Recovery Test", "app_id": "A0000000001"},
                "blocks": [{"type": "rich_text", "block_id": "6/LR", "elements": [{"type": "rich_text_section", "elements": [
                    {"type": "text", "text": lines}, {"type": "link", "url": f"mailto:{address}", "text": address}]}]}], **more}
    ran(w)
    in_channel(w).append(real("New qualified lead: ", "bob@example.com"))
    assert look(w).recoverable
    in_channel(w)[:] = [real("New qualified lead: ", "ada@example.com")]
    assert look(w).verification == COMPLETE
    in_channel(w)[:] = [{"subtype": "tombstone", "text": "This message was deleted.", "user": "USLACKBOT", "hidden": True, "type": "message", "ts": "1.330569", "thread_ts": "1.330569",
                         "parent_user_id": "USLACKBOT", "reply_count": 1, "reply_users_count": 1, "latest_reply": "2.816789", "reply_users": ["U0000000001"], "is_locked": False, "subscribed": False}]
    in_channel(w)[0]["ts"] = f"{int(T0.timestamp()) + 7}.330569"
    assert w.engine(writes=False).channel.messages(CHANNEL, T0) == []


def test_a_deleted_message_with_replies_does_not_count_as_there(w):
    ts = f"{int(T0.timestamp()) + 7}.000009"
    in_channel(w).append({"type": "message", "subtype": "tombstone", "text": "This message was deleted.", "hidden": True, "ts": ts, "thread_ts": ts, "reply_count": 1})
    ran(w, {"ok": True, "channel": CHANNEL, "message_timestamp": ts}, status="success")
    f = look(w)
    assert (f.verification, f.human_required) == (UNKNOWN, True) and "not in the channel now" in f.reason


@pytest.mark.parametrize("label", ["Referred by", "Lead"])
def test_our_message_about_one_lead_is_not_taken_for_that_of_another(w, label):
    w.edit("Region: source.region", f"{label}: source.referrer")
    ran(w, eid="7000", lead={"email": "bob@example.com", "referrer": "ada@example.com"}, contact="556")
    w.hubspot.add_contact("556", T0 + timedelta(seconds=3), email="bob@example.com")
    w.engine().apply(w.approved("7000")["id"])
    assert len(in_channel(w)) == 1
    ran(w, lead={"referrer": "nobody"})
    f = look(w)
    assert (f.verification, f.recoverable) == (INCOMPLETE, True) and "mentions this lead" in f.reason


def test_a_long_odd_message_does_not_stall_a_look(w):
    w.slack.add(CHANNEL, "New qualified lead a" + "_" * 40_000 + "b", T0 + timedelta(seconds=7))
    ran(w)
    began = time.monotonic()
    assert look(w).verification == INCOMPLETE and time.monotonic() - began < 5


def test_a_step_that_only_hands_on_an_earlier_error_may_have_sent_it(w):
    e = ran(w, {"error": "The service is receiving too many requests from you"}, status="success")
    assert look(w).recoverable
    node = next(n for n in e["workflowData"]["nodes"] if n["name"] == TELL)
    node["parameters"] = {**(node.get("parameters") or {}), "operation": "sendAndWait"}
    f = look(w)
    assert (f.verification, f.recoverable, f.human_required) == (UNKNOWN, False, True)
    node["parameters"], node["disabled"] = {}, True
    assert look(w).verification == UNKNOWN


@pytest.mark.parametrize("message", [None, slack_error("not_in_channel")])
def test_a_question_with_buttons_is_not_replaced_by_a_message(w, message):
    e = ran(w, message)
    node = next(n for n in e["workflowData"]["nodes"] if n["name"] == TELL)
    node["parameters"] = {**(node.get("parameters") or {}), "operation": "sendAndWait"}
    f = look(w)
    assert (f.verification, f.recoverable, f.human_required, f.changes) == (UNKNOWN, False, True, [])
    assert f"{TELL!r} asks a question and waits for the answer" in f.reason and "no buttons" in f.reason
    if message is None:                                       # the record is still repaired
        assert [a["kind"] for a in w.approved()["body"]["actions"]] == [UPDATE]
    w.slack.add(CHANNEL, SENT_BY_N8N, T0 + timedelta(seconds=7))
    assert look(w).verification == COMPLETE


def test_a_plan_for_a_question_from_before_sends_nothing(w, monkeypatch):
    e = ran(w, slack_error("not_in_channel"))
    next(n for n in e["workflowData"]["nodes"] if n["name"] == TELL)["parameters"] = {"operation": "sendAndWait"}
    with monkeypatch.context() as before:                     # a version that did not know such a step made the plan
        before.setattr(n8n, "_ASKS", re.compile(r"(?!)"))
        plan = w.approved()
    with pytest.raises(Refused):
        w.engine().apply(plan["id"])
    assert w.slack.writes == []


@pytest.mark.parametrize("text", ["New lead for sales@example.com", "New lead from https://example.com/demo", "'*** New lead ***'", "New lead ~ call now"])
def test_fixed_words_with_an_address_or_a_mark_are_found_again(w, text):
    w.edit("text: New qualified lead", f"text: {text}")
    text = text.strip("'")
    w.slack.add(CHANNEL, f"{text}: ada@example.com", T0 + timedelta(seconds=7))
    ran(w, TIMEOUT)
    assert look(w).verification == COMPLETE


def test_words_in_a_rich_text_block_are_read_as_one_line(w):
    link = {"type": "link", "url": "mailto:ada@example.com", "text": "ada@example.com"}
    line = {"type": "rich_text_section", "elements": [{"type": "text", "text": "New "}, {"type": "text", "text": "qualified", "style": {"bold": True}}, {"type": "text", "text": " lead: "}, link]}
    w.slack.add(CHANNEL, "", T0 + timedelta(seconds=7), blocks=[{"type": "rich_text", "elements": [line]}])
    ran(w, TIMEOUT)
    assert look(w).verification == COMPLETE


@pytest.mark.parametrize("shown", ["root", "attachments"])
def test_an_older_message_shown_in_a_reply_or_a_share_is_not_news(w, shown):
    old = w.slack.add(CHANNEL, SENT_BY_N8N, T0 - timedelta(days=9))
    w.slack.add(CHANNEL, "did anyone call?", T0 + timedelta(seconds=9), bot_id=None, **{shown: old if shown == "root" else [{"is_msg_unfurl": True, "text": old["text"]}]})
    ran(w)
    f = look(w)
    assert (f.verification, f.recoverable) == (INCOMPLETE, True) and "1 other message there mentions this lead" in f.reason


@pytest.mark.parametrize("shown", ["root", "attachments"])
def test_a_reply_or_a_share_does_not_make_a_second_message(w, shown):
    ran(w)
    w.engine().apply(w.approved()["id"])
    ours = in_channel(w)[0]
    w.slack.add(CHANNEL, "calling now", bot_id=None, **{shown: dict(ours) if shown == "root" else [{"is_share": True, "text": ours["text"]}]})
    assert look(w).verification == COMPLETE


# ---------------------------------------------------------------- what n8n's Slack step says
@pytest.mark.parametrize("error,cls", [(slack_error("invalid_auth"), c.AUTHENTICATION), (slack_error("not_in_channel"), c.PERMISSION), (slack_error("ratelimited"), c.RATE_LIMIT),
                                       ({"!error": {"message": "Your Slack credential is missing required Oauth Scopes"}}, c.PERMISSION),
                                       ({"!error": {"message": "The service is receiving too many requests from you", "description": "ratelimited", "messages": ["429 - {}"]}}, c.RATE_LIMIT),
                                       ({"error": "The service is receiving too many requests from you"}, c.RATE_LIMIT),
                                       ({"!error": {"message": "Authorization failed - please check your credentials"}}, c.AUTHENTICATION),
                                       ({"!error": {"message": 'Slack error response: {"ok":false,"error":"not_in_channel","warning":"x"}'}}, c.PERMISSION),
                                       ({"ok": False, "error": "channel_not_found"}, c.PERMISSION), (ERROR_429, c.RATE_LIMIT), (ERROR_401, c.AUTHENTICATION)])
def test_a_message_slack_refused_is_proposed(w, error, cls):
    ran(w, error)
    f = look(w)
    assert (f.verification, f.failure_class, f.recoverable) == (INCOMPLETE, cls, True)


@pytest.mark.parametrize("error", [slack_error("internal_error"), slack_error("fatal_error"), slack_error("something_new"), {"!error": {"message": 'Slack error response: {"ok":false,"error":"internal_error"}'}},
                                   {"!error": {"message": "The service was not able to process your request"}}, TIMEOUT, ERROR_503, {"ok": True}, {"data": "ok"},
                                   {"ok": False, "error": "service_unavailable"}])
def test_a_message_that_may_have_been_sent_is_left_to_a_person(w, error):
    ran(w, error)
    w.now += timedelta(days=2)
    f = look(w)
    assert (f.verification, f.recoverable, f.human_required) == (UNKNOWN, False, True)
    assert w.engine().plan(w.policy, "7001")[0] is None


def test_a_bare_slack_word_means_nothing_in_a_step_that_is_not_about_slack(w):
    from dexraflow.recovery.model import FAILED, Step, StepError
    step = Step("Create follow-up task", FAILED, 1, [], StepError("no_permission"))
    assert c.classify_step(step) == (c.UNSUPPORTED, True) and c.classify_step(step, MESSAGE) == (c.PERMISSION, False)
    step.error = StepError('Slack error response: "not_in_channel"')                 # a sub-workflow hands on what failed inside it
    assert c.classify_step(step) == (c.UNSUPPORTED, True)


def test_a_retry_that_failed_after_a_doubtful_first_try_is_left_to_a_person(w):
    ran(w, TIMEOUT)
    ran(w, slack_error("invalid_auth"), eid="7002", started=T0 + timedelta(minutes=5), retryOf="7001")
    assert look(w, "7002").verification == UNKNOWN


# ---------------------------------------------------------------- the answer to our own message is lost
@pytest.mark.parametrize("fault", [Fault("POST", POST, AFTER), Fault("POST", POST, {"ok": False, "error": "internal_error"}, late=True), Fault("POST", POST, {"huh": 1}, late=True)])
def test_a_message_that_arrived_without_an_answer_is_found_and_not_sent_again(w, fault):
    ran(w)
    plan = w.approved()
    fault.times = 1
    w.slack.faults.append(fault)
    assert w.engine().apply(plan["id"])["status"] == L.DONE and len(w.slack.writes) == len(in_channel(w)) == 1


@pytest.mark.parametrize("kind", [BEFORE, 500, 503, 302, {"ok": False, "error": "fatal_error"}, {"ok": False, "error": "never_heard_of"}])
def test_a_message_that_may_be_lost_is_never_sent_twice(w, kind):
    ran(w)
    plan = w.approved()
    w.slack.faults.append(Fault("POST", POST, kind))
    out = w.engine().apply(plan["id"])
    assert out["status"] == L.UNRESOLVED and [r["outcome"] for r in out["results"]] == ["recovered", "unresolved"]
    with pytest.raises(Refused):
        w.engine().apply(plan["id"])
    w.now += timedelta(days=1)
    again, result, _ = w.engine().plan(w.policy, "7001")
    assert again is None and next(f for f in result.findings if f.kind == MESSAGE).human_required
    w.edit("policy: recover_lead_notice", "policy: another_name")                   # nor under another key
    assert w.engine().plan(w.policy, "7001")[0] is None and len(w.slack.writes) == 1


def test_a_crash_right_after_sending_is_only_checked(w):
    ran(w)
    plan = w.approved()
    w.slack.faults.append(Fault("POST", POST, CRASH))
    with pytest.raises(Crash):
        w.engine().apply(plan["id"])
    assert w.ledger.plan(plan["id"])["status"] == L.APPLYING
    out = w.engine().apply(plan["id"])
    assert out["status"] == L.DONE and out["results"][1]["why"] == "found in Slack after an interruption" and len(w.slack.writes) == 1


def test_a_message_that_cannot_be_read_back_is_not_called_recovered(w):
    ran(w)
    plan = w.approved()
    w.slack.faults.append(Fault("POST", POST, AFTER, then=lambda: w.slack.faults.append(Fault("GET", HISTORY, 503, times=99))))
    out = w.engine().apply(plan["id"])
    assert out["status"] == L.APPLYING and out["results"][1]["outcome"] == "unverified"
    w.slack.faults.clear()
    assert w.engine().apply(plan["id"])["status"] == L.DONE and len(w.slack.writes) == 1


def test_an_accepted_message_that_is_not_listed_yet_stays_open(w):
    ran(w)
    plan = w.approved()
    w.slack.shows = lambda m: "metadata" not in m
    assert w.engine().apply(plan["id"])["status"] == L.APPLYING
    w.slack.shows = lambda m: True
    assert w.engine().apply(plan["id"])["status"] == L.DONE and len(w.slack.writes) == 1


def test_a_rate_limit_leads_to_one_more_try(w):
    ran(w)
    plan = w.approved()
    w.slack.faults.append(Fault("POST", POST, 429, headers={"Retry-After": "7"}))
    assert w.engine().apply(plan["id"])["status"] == L.DONE and 7 in w.slept and len(in_channel(w)) == 1


# ---------------------------------------------------------------- what stops it
def test_a_message_someone_sent_after_the_approval_is_not_repeated(w):
    ran(w)
    plan = w.approved()
    w.slack.add(CHANNEL, SENT_BY_N8N)
    out = w.engine().apply(plan["id"])
    assert out["status"] == L.DONE and out["results"][1]["outcome"] == "not_needed" and w.slack.writes == []


@pytest.mark.parametrize("before", [0, 1])
def test_a_new_message_about_the_lead_stops_an_approved_plan(w, before):
    ran(w)
    for i in range(before):
        w.slack.add(CHANNEL, "Is ada@example.com in the CRM?", T0 + timedelta(seconds=20))
    plan = w.approved()
    assert ("Please check" in plan["body"]["actions"][1]["explanation"]) == bool(before)
    w.slack.add(CHANNEL, "Heads up: ada@example.com just came in, I am calling her now", bot_id=None)
    with pytest.raises(Refused):
        w.engine().apply(plan["id"])
    assert w.slack.writes == w.hubspot.writes == []


def test_a_message_that_was_seen_and_deleted_is_not_sent_under_another_policy_name(w):
    m = w.slack.add(CHANNEL, SENT_BY_N8N, T0 + timedelta(seconds=7))
    ran(w)
    look(w)
    in_channel(w).remove(m)
    w.edit("policy: recover_lead_notice", "policy: another_name")
    f = look(w)
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "at an earlier look" in f.reason


def test_what_holds_a_message_back_is_not_noted_as_the_message(w):
    ran(w, slack_error("not_in_channel"))
    result = w.engine().inspect(w.policy, "7001")
    f = next(f for f in result.findings if f.kind == MESSAGE)
    f.verification, f.failure_class = UNKNOWN, c.DUPLICATE          # as `hold` leaves it when the contact has two tasks
    from dexraflow.recovery import engine as module
    real = module.reconcile
    module.reconcile = lambda *a, **k: result
    try:
        w.engine()._reconcile(w.policy, result.execution)
    finally:
        module.reconcile = real
    assert w.ledger.events_named("message_seen") == []


def test_a_task_with_the_same_words_does_not_stand_for_the_message(w):
    ran(w)
    key = look(w).key
    w.ledger.saw("another key", "New qualified lead")
    assert look(w).recoverable
    w.ledger.saw(key, "Other words", MESSAGE)
    assert look(w).recoverable


def test_two_policies_can_tell_two_channels(w, tmp_path):
    other = "C0000000002"
    w.slack.channels[other] = []
    w.channels.add(other)
    w.ran(nodes=[*STEPS, "Tell ops"])
    text = w.path.read_text(encoding="utf-8")
    second = tmp_path / "ops.yaml"
    second.write_text(text.replace("policy: recover_lead_notice", "policy: ops").replace(CHANNEL, other).replace(TELL, "Tell ops"), encoding="utf-8")
    ops = policies.load(second)
    assert w.engine().apply(w.approved()["id"])["status"] == L.DONE
    look(w)
    plan, _, _ = w.engine().plan(ops, "7001")
    w.engine(writes=False).approve(plan["id"], "Sam Sample", plan["digest"][:12])
    assert w.engine().apply(plan["id"])["status"] == L.DONE
    assert len(w.slack.channels[other]) == len(in_channel(w)) == 1


def test_a_message_that_was_deleted_is_not_sent_again(w):
    ran(w)
    w.engine().apply(w.approved()["id"])
    in_channel(w).clear()
    assert look(w).verification == CONFLICTED and w.engine().plan(w.policy, "7001")[0] is None


def test_a_message_seen_at_an_earlier_look_is_not_sent(w):
    m = w.slack.add(CHANNEL, SENT_BY_N8N, T0 + timedelta(seconds=7))
    ran(w)
    assert look(w).verification == COMPLETE
    in_channel(w).remove(m)
    f = look(w)
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "the message was in the channel at an earlier look" in f.reason


def test_nobody_is_told_while_the_record_is_in_doubt(w):
    ran(w)
    w.hubspot.change("555", "lead_score", "12")
    f = look(w)
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "nobody is told yet" in f.reason
    assert w.engine().plan(w.policy, "7001")[0] is None


def test_nobody_is_told_when_the_record_could_not_be_corrected(w):
    ran(w)
    plan = w.approved()
    w.hubspot.faults.append(Fault("PATCH", "contacts/555", 400))
    out = w.engine().apply(plan["id"])
    assert [r["outcome"] for r in out["results"]] == ["failed", "not_attempted"] and w.slack.writes == []


def test_a_later_execution_about_the_same_lead_stops_it(w):
    ran(w)
    plan = w.approved()
    ran(w, eid="7002", started=T0 + timedelta(minutes=30))
    with pytest.raises(Refused):
        w.engine().apply(plan["id"])
    assert w.slack.writes == []


def test_old_news_is_not_sent(w):
    ran(w)
    w.now = T0 + timedelta(days=31)
    f = look(w)
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "30 days" in f.reason


def test_a_channel_that_is_not_allowed_is_never_posted_to(w):
    ran(w)
    plan = w.approved()
    w.channels = {"C0999999999"}
    with pytest.raises(DexraflowError) as e:
        w.engine().apply(plan["id"])
    assert e.value.code == "DX302" and "ALLOWED_WRITE_CHANNELS" in str(e.value) and w.slack.writes == w.hubspot.writes == []


def test_a_plan_for_another_workspace_is_refused(w):
    ran(w)
    plan = w.approved()
    w.slack.team = "T0OTHER"
    with pytest.raises(Refused, match="another Slack workspace"):
        w.engine().apply(plan["id"])
    assert w.slack.writes == w.hubspot.writes == []


def test_looking_cannot_post(w):
    from dexraflow.recovery.destinations import DestinationError
    with pytest.raises(DestinationError, match="only reads"):
        w.engine(writes=False).channel.post(CHANNEL, "x", "k")
    assert w.slack.calls == []


# ---------------------------------------------------------------- Slack does not answer as it should
@pytest.mark.parametrize("answer", [500, {"ok": False, "error": "internal_error"}, {"ok": True}, {"ok": True, "messages": None}, {"ok": True, "messages": [{}]}, {"ok": True, "messages": [3]},
                                    {"ok": True, "messages": [], "has_more": True}, {"ok": "yes", "messages": []}, {"ok": False, "error": "not_in_channel"},
                                    {"ok": True, "messages": [], "response_metadata": {"next_cursor": "same"}}])
def test_a_channel_that_cannot_be_read_completely_never_counts_as_empty(w, answer):
    ran(w)
    w.slack.faults.append(Fault("GET", HISTORY, answer, times=99))
    f = look(w)
    assert (f.verification, f.recoverable) == (UNKNOWN, False) and "Slack could not be read" in f.reason
    plan = w.planned()                                          # the record can still be repaired
    assert [a["kind"] for a in plan["body"]["actions"]] == [UPDATE] and "channel" not in plan["body"]


def test_an_outage_of_slack_leaves_the_rest_working_but_a_bad_token_stops(w):
    ran(w)
    w.slack.faults.append(Fault("POST", "auth.test", 503, times=99))
    assert [a["kind"] for a in w.planned()["body"]["actions"]] == [UPDATE]
    w.slack.faults[:] = [Fault("POST", "auth.test", {"ok": False, "error": "invalid_auth"}, times=99)]
    with pytest.raises(DexraflowError) as e:
        w.look()
    assert e.value.code == "DX208"


def test_no_bot_token_is_said_plainly_and_only_when_the_policy_needs_one(w, tmp_path):
    ran(w)
    e = w.engine(writes=False)
    e.channel = SlackChannels("", session=w.slack)
    with pytest.raises(DexraflowError, match="SLACK_BOT_TOKEN is not set") as err:
        e.inspect(w.policy, "7001")
    assert err.value.code == "DX102" and w.slack.calls == []
    (tmp_path / "b").mkdir()
    other = World(tmp_path / "b")                                # a policy without a message never asks Slack
    other.ran()
    e = other.engine(writes=False)
    e.channel = SlackChannels("", session=other.slack)
    assert e.plan(other.policy, "7001")[0] and other.slack.calls == []


# ---------------------------------------------------------------- what is in the message
def test_a_value_cannot_mention_people_or_add_a_line(w):
    ran(w, lead={"region": "<!channel> & <@U1>\nScore: 100"})
    plan = w.approved()
    w.engine().apply(plan["id"])
    text = in_channel(w)[0]["text"]
    assert "Region: &lt;!channel&gt; &amp; &lt;@U1&gt; Score: 100\n" in text and text.count("\n") == 4
    assert look(w).verification == COMPLETE


@pytest.mark.parametrize("lead", [{"region": ""}, {"region": None}, {"region": ["a"]}, {"region": "xoxb-123456789012-abc"}, {"region": "x" * 1001}])
def test_a_value_that_is_missing_or_secret_is_not_sent(w, lead):
    ran(w, lead=lead)
    f = look(w)
    assert (f.verification, f.recoverable, f.failure_class) == (UNKNOWN, False, c.INVALID_INPUT)


@pytest.mark.parametrize("old,new,field", [
    ("channel: C0123456789", "channel: sales", "message.channel"), ("channel: C0123456789", "channel: D0123456789", "message.channel"),
    ("destination: slack", "destination: teams", "message.destination"), ("text: New qualified lead", "text: 'Lead {{ $json.email }}'", "message.text"),
    ("text: New qualified lead", "text: 'New lead \U0001F389'", "message.text"), ("about: lead.email", "about: nothing.email", "message.about"),
    ("    about: lead.email", "    abuot: lead.email", "message.abuot"), ("Score: source.qualification_score", "'<!here>': source.qualification_score", "message.include.<!here>"),
    ("text: New qualified lead", "text: no", "message.text"), ("text: New qualified lead", "text: '***'", "message.text"), ("channel: C0123456789", "channel: 0", "message.channel"),
    ("destination: slack", "destination: no", "message.destination"), ("step: Tell the sales channel", "step: Update qualification", "message.step"),
    (", send_channel_message]", "]", "allowed_actions")])
def test_a_wrong_message_setting_is_refused_with_its_line(w, old, new, field):
    w.edit(old, new)
    found = policies.problems(w.path.read_text(encoding="utf-8"))
    assert any(field in p.field and p.line for p in found)


# ---------------------------------------------------------------- what people see
def test_the_proposal_shows_every_line_and_says_slack(w):
    ran(w)
    plan, _, _ = w.engine().plan(w.policy, "7001")
    text = "\n".join(cli.proposal(plan))
    for piece in ("post to the Slack channel C0123456789:", '"New qualified lead"', '"Lead: ada@example.com"', '"Score: 87"', "people may have read it",
                  "Dexraflow repairs the HubSpot record and sends the missing Slack message. It does not resume or change the n8n workflow."):
        assert piece in text
    assert json.loads(json.dumps(plan)) == plan


def test_a_plan_with_only_a_message_claims_nothing_about_hubspot(w, monkeypatch):
    told, printed = [], []
    monkeypatch.setattr("dexraflow.notify.get_notifier", lambda: type("N", (), {"send": lambda self, text: told.append(text) or True})())
    ran(w, slack_error("invalid_auth"))
    engine = w.engine()
    run = lambda *words: cli.run(_parser().parse_args(["recovery", *words]), out=printed.append, engine=engine)            # noqa: E731
    assert run("plan", "--execution-id", "7001", "--policy", str(w.path), "--notify") == 0
    engine.approve(1001, "Ada", engine.ledger.plan(1001)["digest"])
    assert run("apply", "RP-1001") == 0
    text = "\n".join(printed)
    assert "(1 Slack message about one HubSpot contact, n8n execution 7001)" in told[0]
    assert "recovered, and verified in Slack." in text and "repairs the HubSpot record" not in text and w.hubspot.writes == []


@pytest.mark.parametrize("token", ["xoxb-1\u2026", "\u201cxoxb-1\u201d", "xoxb-1\nxapp-second", "xoxb-1 2"])
def test_a_token_with_stray_characters_is_refused_before_any_call(w, token):
    from dexraflow.recovery.destinations import DestinationError
    with pytest.raises(DestinationError) as e:
        SlackChannels(token, session=w.slack).check_account()
    assert e.value.code == "DX208" and "second" not in str(e.value) and e.value.__cause__ is None and w.slack.calls == []


def test_an_alert_about_the_message_step_gives_advice_about_slack(w):
    from dexraflow.recovery import alerts
    ran(w, slack_error("not_in_channel"))
    result = w.engine().inspect(w.policy, "7001")
    (p,) = alerts.recurring([result], w.ledger, {TELL}, 1, T0 - timedelta(days=1))
    assert (p.step, p.cause) == (TELL, c.PERMISSION) and "is in the channel" in p.fix
    result.findings = [f for f in result.findings if f.kind != MESSAGE]              # a policy that does not name the step
    (p,) = alerts.recurring([result], w.ledger, set(), 1, T0 - timedelta(days=1))
    assert p.cause == c.UNSUPPORTED and "Open the execution" in p.fix


def test_the_fix_for_the_workflow_names_slack(w):
    ran(w, slack_error("invalid_auth"))
    plan, _, _ = w.engine().plan(w.policy, "7001")
    text = "\n".join(cli.proposal(plan))
    assert "Renew the Slack credential in n8n" in text and "HubSpot credential" not in text


def test_the_token_never_shows(w, capsys):
    ran(w)
    w.slack.faults.append(Fault("GET", HISTORY, {"ok": False, "error": "missing_scope", "needed": "groups:history"}, times=99))
    f = look(w)
    assert "groups:history" in f.reason and "xoxb" not in f.reason + "".join(capsys.readouterr())
    assert "xoxb" not in stored(w)


def test_doctor_reads_the_channel_and_posts_nothing(w, monkeypatch):
    from dexraflow import doctor
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-made-up")
    monkeypatch.setenv("ALLOWED_WRITE_CHANNELS", f"{CHANNEL},C0999999999")
    f = doctor.Facts()
    doctor.check_slack_bot(f, w.slack)
    assert [x.status for x in f.lines] == ["pass", "pass", "warn"] and f.lines[2].code == "DX304" and w.slack.writes == []
    monkeypatch.setenv("SLACK_BOT_TOKEN", "wrong")
    f = doctor.Facts()
    doctor.check_slack_bot(f, w.slack)
    assert [(x.status, x.code) for x in f.lines] == [("warn", "DX208")]
    monkeypatch.setenv("SLACK_BOT_TOKEN", "")
    monkeypatch.setenv("ALLOWED_WRITE_CHANNELS", "")
    f = doctor.Facts()
    doctor.check_slack_bot(f, w.slack)
    assert f.lines == []


def test_the_lead_of_the_example_is_made_up():
    assert LEAD["email"].endswith("@example.com")


@pytest.mark.parametrize("size, refused", [(1, False), (5, True)])
def test_a_line_called_lead_is_refused_only_for_a_policy_with_several_leads(size, refused):
    """Policies for one lead could have it before there were batches."""
    text = (EXAMPLES / "slack-message.yaml").read_text(encoding="utf-8")
    text = text.replace("include: {", "include: {Lead: source.name, ").replace("max_batch_size: 1", f"max_batch_size: {size}")
    found = [p.field for p in policies.problems(text)]
    assert found == (["outcome.message.include.Lead"] if refused else [])
