"""Reading faster: the questions of one look are sent together, and none twice. What is decided, and when, stays the same."""
import re
import threading
import time
from datetime import timedelta

import pytest
from batch_world import REFUSED, BatchWorld, Flow, lead

from dexraflow import http
from dexraflow.recovery import engine as E
from dexraflow.recovery.model import ENROLL, OWNER, TASK, UPDATE
from dexraflow.recovery.service import from_env
from dexraflow.recovery.together import Look, at_once, in_turn
from dexraflow.testing.recovery_sim import CRASH, Crash, Fault

CHANNEL, CAMPAIGN = "C0123456789", "cam_A1B2C3D4E5F6G7H8I"
FIVE = ["Update qualification", "Assign owner", "Create follow-up task", "Add to campaign", "Tell the sales channel"]
MORE = f"""  enrollment: {{destination: lemlist, step: Add to campaign, campaign: {CAMPAIGN}, email: lead.email, include: {{region: source.region}}}}
  message: {{destination: slack, step: Tell the sales channel, channel: {CHANNEL}, text: New qualified lead, about: lead.email, include: {{Region: source.region}}}}

recovery:
"""


@pytest.fixture(params=[None, in_turn, at_once], ids=["one by one", "in turn", "together"])
def w(tmp_path, request):
    """A batch in which n8n did nothing but create the contacts: five corrections for each lead."""
    w = BatchWorld(tmp_path)
    w.together = request.param
    w.edit("\nrecovery:\n", "\n" + MORE)
    w.path.write_text(re.sub(r"allowed_actions: .*", "allowed_actions: [update_contact_properties, assign_contact_owner, create_follow_up_task, enroll_in_campaign, send_channel_message]",
                             w.path.read_text(encoding="utf-8")), encoding="utf-8")
    return w


def batch(w, n=2):
    leads, ids = [lead(i) for i in range(1, n + 1)], [{"id": str(1000 + i)} for i in range(1, n + 1)]
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), ("Create contact", "httpRequest"), *((s, "httpRequest") for s in FIVE))
    f.link("Webhook", "Split leads", "Score lead", "Create contact", *FIVE)
    f.ran("Webhook", [{"body": {"leads": leads}}]).ran("Split leads", leads, "Webhook", pairs=[{"item": 0}] * n).ran("Score lead", leads, "Split leads").ran("Create contact", ids, "Score lead")
    before = "Create contact"
    for s in FIVE:
        f.ran(s, [{"error": REFUSED}] * n, before)
        before = s
    f.into(w, n)
    return w


def asked(w):
    """Every request to the three services, in order, as (service, method, path)."""
    return [(name, *c) for name in ("hubspot", "lemlist", "slack") for c in getattr(w, name).calls]


def end(w):
    hub = w.hubspot
    return ({c: {k: v[-1]["value"] for k, v in p.items()} for c, p in hub.contacts.items()}, sorted((t["contact"], t["properties"]["hs_task_subject"], t["properties"].get("hubspot_owner_id")) for t in hub.tasks.values()),
            sorted(x["variables"]["email"] for x in w.lemlist.leads), [m["text"].split("Dexraflow recovery")[0] for m in w.slack.channels[CHANNEL]])


def on_write(server, piece, then, method="POST"):
    """Something else happens right after this write took effect."""
    server.faults.append(Fault(method, piece, None, then=then))


# ---------------------------------------------------------------- the same outcome, with fewer questions
def test_five_corrections_for_each_lead_end_the_same_however_they_are_read(w):
    batch(w)
    done = w.approved_batch()
    out = w.batches().apply(done["id"])
    contacts, tasks, leads, messages = end(w)
    assert out["stopped"] == "" and [w.ledger.plan(n)["status"] for n in done["plans"]] == ["recovered"] * 2
    assert [(contacts[c]["lead_score"], contacts[c]["hubspot_owner_id"]) for c in ("1001", "1002")] == [("51", "101"), ("52", "101")]
    assert tasks == [(c, "Follow up with the new lead", "101") for c in ("1001", "1002")] and leads == ["lead1@example.com", "lead2@example.com"] and len(messages) == 2


def test_no_question_is_sent_twice_in_one_look_and_every_look_asks_anew(w):
    batch(w, 2)
    engine = w.engine(writes=False)
    engine.together = w.together or in_turn
    x = engine.split(w.policy, engine.evidence("7001")).leads[0]
    for service in (w.hubspot, w.lemlist, w.slack):
        original = service.request
        service.asked = []

        def request(method, url, original=original, service=service, **kw):
            service.asked.append((method, url, str(kw.get("params")), str(kw.get("json"))))
            return original(method, url, **kw)
        service.request = request
    engine.examine(w.policy, x)
    seen = [[q for q in s.asked if "account-info" not in q[1] and "auth.test" not in q[1] and not q[1].endswith("/team")] for s in (w.hubspot, w.lemlist, w.slack)]
    for questions in seen:
        assert questions and len(questions) == len(set(questions))
    for s in (w.hubspot, w.lemlist, w.slack):
        s.asked.clear()
    engine._reconcile(w.policy, x)
    assert [sorted(q[1] for q in s.asked) for s in (w.hubspot, w.lemlist, w.slack)] == [sorted(q[1] for q in questions) for questions in seen]


def test_a_contact_that_is_gone_or_answers_with_another_id_is_told_the_same_way(w):
    batch(w)
    del w.hubspot.contacts["1001"]
    gone = w.survey()[0]
    assert "HubSpot has no such contact" in str([gone.subject_problem, *(f.reason for f in gone.findings)]) and not any(f.recoverable for f in gone.findings)


# ---------------------------------------------------------------- the four mistakes that faster variants made in the benchmark
def test_an_owner_who_left_during_the_batch_gets_no_further_lead(w):
    """Keeping the list of owners for the whole batch gave the second contact to somebody who was no longer there."""
    batch(w)
    done = w.approved_batch()
    on_write(w.slack, "chat.postMessage", lambda: setattr(w.hubspot, "owner_ids", ("102",)))       # after the first lead
    w.batches().apply(done["id"])
    assert w.hubspot.value("1001", "hubspot_owner_id") == "101" and w.hubspot.value("1002", "hubspot_owner_id") is None
    assert [t["contact"] for t in w.hubspot.tasks.values()] == ["1001"] and len(w.lemlist.leads) == 1 and len(w.slack.channels[CHANNEL]) == 1


@pytest.mark.parametrize("change", [lambda s: s.campaigns[CAMPAIGN].update(status="paused"), lambda s: s.launches.update({CAMPAIGN: True})], ids=["paused", "starts by itself"])
def test_a_campaign_that_changed_during_the_batch_gets_no_further_lead(w, change):
    """Keeping a campaign's settings for the whole batch added the second lead to one that had been stopped, or that now emails at once."""
    batch(w)
    done = w.approved_batch()
    on_write(w.slack, "chat.postMessage", lambda: change(w.lemlist))
    w.batches().apply(done["id"])
    assert [x["variables"]["email"] for x in w.lemlist.leads] == ["lead1@example.com"] and len(w.slack.channels[CHANNEL]) == 1


def test_a_task_that_somebody_deleted_while_the_lead_was_corrected_is_not_made_again(w):
    """It came after the batch began, and was gone before its own turn. Not reading the tasks around the first two writes would not notice it."""
    batch(w)
    done = w.approved_batch()
    made = []

    def a_person_makes_it_and_another_deletes_it():
        made.append(w.hubspot.add_task("1001", "Follow up with the new lead"))
        on_write(w.hubspot, "/contacts/1001", lambda: w.hubspot.tasks.pop(made[0]), "PATCH")       # the next write, of the owner
    on_write(w.hubspot, "/contacts/1001", a_person_makes_it_and_another_deletes_it, "PATCH")
    w.batches().apply(done["id"])
    assert made and not w.tasks_of("1001") and len(w.tasks_of("1002")) == 1


def test_a_message_that_a_person_just_posted_is_not_sent_a_second_time(w):
    """Right before a message the channel is read last, not together with the slower questions. Somebody posts it here while those are answered."""
    batch(w, 1)
    done = w.approved_batch()
    order, looks = [], []

    def watch(name, original):
        def request(method, url, **kw):
            answer = original(method, url, **kw)
            order.append((name, method, url))
            if name == "lemlist" and method == "GET" and "/leads/" in url and w.lemlist.leads:
                looks.append(url)
                if len(looks) == 2:                         # the first is the look that checks the enrollment
                    w.slack.add(CHANNEL, "New qualified lead: lead1@example.com")
            return answer
        return request
    for name in ("hubspot", "lemlist", "slack"):
        service = getattr(w, name)
        service.request = watch(name, service.request)
    w.batches().apply(done["id"])
    assert len(looks) == 2 and len(w.slack.channels[CHANNEL]) == 1 and w.ledger.plan(done["plans"][0])["status"] == "recovered"
    assert order[-1][0] == "slack" and order[-1][1] == "GET"


@pytest.mark.parametrize("key", ["hubspot_contact_id", "email"])
def test_what_decides_about_a_write_is_read_right_before_it(w, key):
    """Somebody can unsubscribe, or make the task, while the slower questions are answered. So those come first, however they are sent."""
    if key == "email":                      # then HubSpot's questions cannot be asked ahead at all
        w.path.write_text(re.sub(r"  key: hubspot_contact_id.*\n  from: contact.id", "  key: email\n  from: lead.email", w.path.read_text(encoding="utf-8")), encoding="utf-8")
    batch(w)
    done, order = w.approved_batch(), []

    def watch(name, original):
        def request(method, url, **kw):
            answer = original(method, url, **kw)
            order.append((name, method, url))
            return answer
        return request
    for name in ("hubspot", "lemlist", "slack"):
        service = getattr(w, name)
        service.request = watch(name, service.request)
    w.batches().apply(done["id"])
    decides = {"objects/tasks": lambda x: x[0] == "hubspot" and ("task" in x[2] or "owners" in x[2]), "leads": lambda x: x[0] == "lemlist", "chat.postMessage": lambda x: x[0] == "slack"}
    for piece, about in decides.items():
        writes = [i for i, x in enumerate(order) if x[1] == "POST" and piece in x[2] and not x[2].endswith(("/search", "/read"))]
        assert len(writes) == 2, piece
        for i in writes:
            assert about(order[i - 1]), (piece, order[i - 3:i + 1])


# ---------------------------------------------------------------- when something goes wrong
def test_when_no_more_threads_can_be_started_the_rest_is_asked_when_it_is_needed(monkeypatch):
    before, started, asked_ = threading.Thread.start, [], []

    def start(self):
        if len(started) == 2:
            raise RuntimeError("can't start new thread")
        started.append(self)
        before(self)
    monkeypatch.setattr(threading.Thread, "start", start)
    at_once([lambda i=i: asked_.append(i) for i in range(5)])
    assert sorted(asked_) == [0, 1]


def test_a_limited_service_is_asked_one_question_at_a_time_afterwards(w):
    batch(w)
    http.limited_at = time.monotonic()
    threads, original = set(), w.hubspot.request

    def request(method, url, **kw):
        threads.add(threading.current_thread().name)
        return original(method, url, **kw)
    w.hubspot.request = request
    w.survey()
    assert threads == {"MainThread"}


def test_an_answer_429_is_noticed_and_an_old_one_forgotten(monkeypatch):
    class Limited:
        status_code, headers = 429, {"Retry-After": "0"}
    http.limited_at = None
    http.send(Limited, attempts=1)
    assert http.limited_at is not None
    names = []
    at_once([lambda: names.append(threading.current_thread().name)] * 2)
    monkeypatch.setattr(http, "limited_at", time.monotonic() - 61)
    at_once([lambda: names.append(threading.current_thread().name)] * 2)
    assert names == ["MainThread"] * 2 + ["dexraflow-read"] * 2


def test_a_question_that_fails_ahead_tells_whoever_needs_the_answer_and_nobody_else(w):
    batch(w, 1)
    w.lemlist.faults.append(Fault("GET", "/leads/", 403, times=99))
    rows = {f.kind: f for f in w.survey()[0].findings}
    assert rows[ENROLL].verification == "UNKNOWN" and not rows[ENROLL].recoverable
    assert all(rows[k].recoverable for k in (UPDATE, OWNER, TASK))


@pytest.mark.parametrize("ask", [in_turn, at_once])
def test_a_stop_during_the_questions_stops_everything(ask):
    def stop():
        raise KeyboardInterrupt
    http.limited_at = None
    with pytest.raises(KeyboardInterrupt):
        ask([stop, lambda: None])


def test_a_process_that_dies_while_it_asks_leaves_no_look_behind(w):
    batch(w)
    done = w.approved_batch()
    w.hubspot.faults.append(Fault("GET", "/contacts/1001", CRASH))
    many = w.batches()
    with pytest.raises(Crash):
        many.apply(done["id"])
    assert all(s.look is None for s in (many.engine.destination, many.engine.channel, many.engine.outreach)) and not w.hubspot.writes
    w.now += timedelta(minutes=10)
    w.batches().apply(done["id"])
    assert len(w.slack.channels[CHANNEL]) <= 2 and len(w.lemlist.leads) <= 2 and len(w.hubspot.tasks) <= 2


def test_two_who_ask_the_same_get_one_answer_and_each_error_is_kept():
    look, sent, go = Look(), [], threading.Event()

    def slow():
        sent.append(1)
        go.wait(5)
        return "answer"
    got = []
    threads = [threading.Thread(target=lambda: got.append(look.once("q", slow))) for _ in range(3)]
    for t in threads:
        t.start()
    go.set()
    for t in threads:
        t.join()
    assert got == ["answer"] * 3 and sent == [1]

    def broken():
        sent.append(2)
        raise ValueError("no")
    for _ in range(2):
        with pytest.raises(ValueError):
            look.once("other", broken)
    assert sent == [1, 2]


def test_reading_back_lasts_as_long_as_before_when_each_look_is_faster(w):
    """A list that lags was given 4 seconds, and the time of three slow looks. Without the slow looks it gets a longer wait instead."""
    batch(w, 1)
    done = w.approved_batch()
    w.slack.shows = lambda m: w.now.timestamp() - float(m["ts"]) >= 8
    w.batches().apply(done["id"])
    assert w.ledger.plan(done["plans"][0])["status"] == ("recovered" if w.together else "applying")
    assert w.slept == [*E.VERIFY_WAITS, *(E.SLOWER if w.together else ())] and len(w.slack.channels[CHANNEL]) == 1


def test_it_is_off_until_it_is_switched_on(monkeypatch, tmp_path):
    for name, value in {"N8N_API_URL": "https://n8n.example.com/api/v1", "N8N_API_KEY": "made-up", "HUBSPOT_ACCESS_TOKEN": "made-up", "HUBSPOT_PORTAL_ID": "4242",
                        "DEXRAFLOW_DB": str(tmp_path / "x.db")}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("DEXRAFLOW_READ_TOGETHER", raising=False)
    assert from_env("look").together is None
    monkeypatch.setenv("DEXRAFLOW_READ_TOGETHER", "1")
    assert from_env("look").together is at_once
