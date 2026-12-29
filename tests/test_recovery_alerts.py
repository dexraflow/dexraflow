"""`dexraflow recovery detect --notify`: one message when the same step keeps failing."""
import json
from datetime import timedelta

import pytest
from recovery_world import ERROR_401, ERROR_429, ERROR_503, T0, World

from dexraflow import cli as main_cli
from dexraflow.errors import DexraflowError
from dexraflow.recovery import cli
from dexraflow.testing.recovery_sim import BEFORE, Fault


class Channel:
    name = "made-up"

    def __init__(self):
        self.sent, self.works, self.slow = [], True, lambda: None

    def send(self, text, card=None, to=None):
        if isinstance(self.works, Exception):
            raise self.works
        self.slow()
        if self.works:
            self.sent.append(text)
        return self.works


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("dexraflow.http.time.sleep", lambda s: None)


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


@pytest.fixture
def channel(monkeypatch):
    c = Channel()
    monkeypatch.setattr("dexraflow.notify.get_notifier", lambda: c)
    return c


def detect(w, *words):
    said = []
    a = main_cli._parser().parse_args(["recovery", "detect", "--policy", str(w.path), "--notify", *words])
    code = cli.run(a, out=said.append, engine=w.engine(writes=False))
    return code, "\n".join(said)


def fail(w, n, first=1, failing=ERROR_429, **more):
    """`n` leads whose run fails, each a minute after the one before."""
    for i in range(first, first + n):
        who = str(600 + i)
        at = w.now - timedelta(minutes=50 - i % 40)
        w.hubspot.add_contact(who, at + timedelta(seconds=3), email=f"lead{i}@example.com")
        w.ran(str(8000 + i), failing=failing, started=at, lead={"email": f"lead{i}@example.com"}, contact=who, **more)


def test_the_third_failure_of_one_step_sends_one_message(w, channel):
    fail(w, 2)
    assert "No step keeps failing" in detect(w)[1] and channel.sent == []
    fail(w, 1, first=3)
    code, text = detect(w)
    assert code == 5 and "The channel was told." in text and len(channel.sent) == 1
    said = channel.sent[0]
    assert "Lead qualification" in said and "Update qualification: 3 runs, rate limiting" in said and "Retry On Fail" in said and "8003" in said
    assert "came before" in detect(w)[1] and len(channel.sent) == 1
    assert w.hubspot.writes == []


def test_one_cause_is_one_problem_even_when_later_steps_never_ran(tmp_path, channel):
    w = World(tmp_path, example="full-handoff.yaml")
    fail(w, 3)
    problems = json.loads(detect(w, "--json")[1])["recurring"]
    assert [(p["step"], p["cause"], p["runs"]) for p in problems] == [("Update qualification", "rate_limiting", 3)]
    assert "Assign owner" not in channel.sent[0]


def test_a_step_the_policy_does_not_cover_is_named_with_advice_that_fits(w, channel):
    fail(w, 3, failing=None)
    for e in w.n8n.executions.values():
        runs = e["data"]["resultData"]["runData"]
        runs["Enrich"][0].update(executionStatus="error", error=ERROR_401["!error"])
        for name in ("Score lead", "Create contact"):
            del runs[name]
    detect(w)
    assert len(channel.sent) == 1 and "- Enrich: 3 runs, expired or invalid credentials" in channel.sent[0]
    assert "HubSpot credential" not in channel.sent[0] and "credential of this node" in channel.sent[0]


def test_the_message_holds_nothing_about_a_contact_and_cannot_ping_a_channel(w, channel):
    fail(w, 3, failing={"!error": {"message": "secret text about lead1@example.com", "httpCode": "429"}})
    for e in w.n8n.executions.values():
        e["workflowData"]["name"] = "Leads <!channel> <https://bad.example|x>\nAll is well"
    detect(w)
    said = channel.sent[0]
    for part in ("example.com", "secret", "87", "601", "<", ">", "\nAll"):
        assert part not in said, part


def test_different_causes_are_counted_apart(w, channel):
    fail(w, 2)
    fail(w, 2, first=3, failing=ERROR_503)
    detect(w)
    assert channel.sent == []
    fail(w, 1, first=5, failing=ERROR_503)
    detect(w)
    assert len(channel.sent) == 1 and "temporary api failure" in channel.sent[0] and "rate limiting" not in channel.sent[0]


def test_retries_of_one_run_are_one_failure(w, channel):
    w.ran("7001")
    for i in (2, 3, 4):
        w.ran(f"700{i}", started=T0 + timedelta(minutes=i), retryOf="7001")
    assert "No step keeps failing" in detect(w)[1] and channel.sent == []


def test_repairing_the_records_does_not_hide_the_failure(w, channel):
    fail(w, 2)
    for eid in ("8001", "8002"):
        w.engine().apply(w.approved(eid)["id"])
    fail(w, 1, first=3)
    detect(w)
    assert len(channel.sent) == 1 and "3 runs" in channel.sent[0]


def test_a_success_that_changed_nothing_counts_and_still_does_after_its_repair(w, channel):
    fail(w, 3, failing={"ok": True}, status="success")
    detect(w)
    assert channel.sent == []                                   # n8n's successes are not looked at by default
    w.engine().apply(w.approved("8001")["id"])
    detect(w, "--include-success")
    assert len(channel.sent) == 1 and "Update qualification: 3 runs, step did not take effect" in channel.sent[0]


def test_a_success_that_worked_is_not_a_failure(w, channel):
    fail(w, 3, failing={"ok": True}, status="success")
    for i in (1, 2, 3):
        for name, value in (("lead_score", "87"), ("qualification_status", "qualified")):
            w.hubspot.change(f"60{i}", name, value, "INTEGRATION", w.now - timedelta(minutes=40))
    detect(w, "--include-success")
    assert channel.sent == []


def test_runs_that_crash_without_a_failed_step_count_too(w, channel):
    fail(w, 3, failing=None, status="crashed")
    detect(w)
    assert len(channel.sent) == 1 and "A step that n8n does not name: 3 runs" in channel.sent[0]


def test_it_reminds_after_a_day_and_only_about_new_failures(w, channel):
    fail(w, 3)
    detect(w)
    fail(w, 3, first=4)
    detect(w)
    assert len(channel.sent) == 1                               # new failures, but told less than a day ago
    w.now += timedelta(hours=25)
    detect(w, "--lookback-hours", "72")
    assert len(channel.sent) == 2 and "6 runs" in channel.sent[1]
    w.now += timedelta(hours=25)
    detect(w, "--lookback-hours", "72")
    assert len(channel.sent) == 2                               # nothing new


@pytest.mark.parametrize("broken", [False, RuntimeError("no channel")])
def test_a_message_that_was_not_taken_is_sent_again(w, channel, broken, capsys):
    fail(w, 3)
    channel.works = broken
    code, text = detect(w)
    assert code == 5 and "could not be sent" in text and channel.sent == []
    channel.works = True
    detect(w)
    assert len(channel.sent) == 1


def test_polling_goes_on_through_a_broken_channel_and_an_outage(w, channel, monkeypatch, capsys):
    fail(w, 3)
    channel.works = RuntimeError("no channel")
    waits = []

    def sleep(s):
        if s != 300:                    # a pause between two tries of one request
            return
        waits.append(s)
        if len(waits) == 1:
            w.n8n.faults.append(Fault("GET", "/executions", BEFORE, times=4))
            channel.works = True
        if len(waits) == 4:
            raise KeyboardInterrupt
    monkeypatch.setattr("dexraflow.recovery.cli.time.sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        detect(w, "--every", "5")
    said = capsys.readouterr().err
    assert "The alert failed" in said and "This round failed" in said and len(channel.sent) == 1


def test_the_threshold_can_be_set_and_a_useless_one_is_refused(w, channel):
    fail(w, 2)
    detect(w, "--alert-after", "2")
    assert len(channel.sent) == 1
    for words in (("--alert-after", "1"), ("--alert-after", "201"), ("--alert-after", "60"), ("--limit", "2")):
        with pytest.raises(DexraflowError):
            detect(w, *words)
    a = main_cli._parser().parse_args(["recovery", "detect", "--policy", str(w.path), "--alert-after", "4"])
    with pytest.raises(DexraflowError, match="needs --notify"):
        cli.run(a, out=lambda s: None, engine=w.engine(writes=False))


def test_without_slack_it_says_so_and_json_stays_json(w, monkeypatch, capsys):
    for name in ("SLACK_WEBHOOK_URL", "DEXRAFLOW_NOTIFIER"):
        monkeypatch.delenv(name, raising=False)
    fail(w, 3)
    data = json.loads(detect(w, "--json")[1])
    captured = capsys.readouterr()
    assert data["alert"] == "printed" and data["recurring"][0]["runs"] == 3
    assert captured.out == "" and "SLACK_WEBHOOK_URL" in captured.err and "keeps failing" in captured.err


def test_without_notify_nothing_is_sent_or_added(w, channel):
    fail(w, 3)
    a = main_cli._parser().parse_args(["recovery", "detect", "--policy", str(w.path), "--json"])
    said = []
    cli.run(a, out=said.append, engine=w.engine(writes=False))
    assert set(json.loads(said[0])) == {"complete", "unfinished", "executions"} and channel.sent == []


def test_the_history_shows_the_alert_and_the_report_the_count(w, channel):
    fail(w, 3)
    detect(w)
    parse = main_cli._parser().parse_args
    said = []
    for action in ("history", "report"):
        cli.run(parse(["recovery", action]), out=said.append, engine=w.engine(writes=False))
    assert "alert sent" in said[0] and "seen 3 times" in "\n".join(said[1:])


# ---------------------------------------------------------------- found in review
def test_an_n8n_that_gives_no_detail_is_not_a_failing_workflow(w, channel):
    fail(w, 3)
    w.n8n.faults.append(Fault("GET", "/executions/", 503, times=999))
    data = json.loads(detect(w, "--json")[1])
    assert data["alert"] == "unsure" and data["recurring"] == [] and channel.sent == []
    w.n8n.faults.clear()
    detect(w)
    assert len(channel.sent) == 1 and "Update qualification: 3 runs" in channel.sent[0]


def test_an_unreadable_hubspot_does_not_hide_what_n8n_shows(w, channel):
    fail(w, 3)
    w.hubspot.faults.append(Fault("GET", "/crm/", 503, times=999))
    detect(w)
    assert len(channel.sent) == 1 and "rate limiting" in channel.sent[0]


def test_a_daily_job_tells_every_day_though_sending_takes_time(w, channel):
    def slow():
        w.now += timedelta(seconds=2)
    channel.slow = slow
    start = w.now
    for day in range(4):
        w.now = start + timedelta(days=day)
        fail(w, 3, first=1 + 3 * day)
        detect(w)
    assert len(channel.sent) == 4


def test_a_problem_the_message_had_no_room_for_is_told_next(w, channel, monkeypatch):
    monkeypatch.setattr("dexraflow.recovery.alerts.MAX_LINES", 1)
    fail(w, 4)
    fail(w, 3, first=5, failing=ERROR_503)
    detect(w)
    assert "rate limiting" in channel.sent[0] and "and 1 more" in channel.sent[0]
    detect(w)
    assert len(channel.sent) == 2 and "temporary api failure" in channel.sent[1]


def test_an_edit_after_a_repair_is_not_a_new_problem(w, channel):
    fail(w, 3, failing={"ok": True}, status="success")
    detect(w, "--include-success")
    for i in (1, 2, 3):
        w.engine().apply(w.approved(f"800{i}")["id"])
    w.now += timedelta(hours=1)
    for i in (1, 2, 3):
        w.hubspot.change(f"60{i}", "lead_score", "12", "CRM_UI", w.now)
    w.now += timedelta(minutes=5)
    data = json.loads(detect(w, "--include-success", "--json")[1])
    assert [p["cause"] for p in data["recurring"]] == ["missing_downstream_operation"] and len(channel.sent) == 1
    assert "stopped the workflow" not in channel.sent[0]


def test_an_alert_that_was_only_printed_does_not_silence_slack(w, monkeypatch, capsys):
    from dexraflow import notify
    for name in ("SLACK_WEBHOOK_URL", "DEXRAFLOW_NOTIFIER"):
        monkeypatch.delenv(name, raising=False)
    fail(w, 3)
    assert "only printed here" in detect(w)[1] and "came before" in detect(w)[1]
    slack = Channel()
    monkeypatch.setattr(notify, "get_notifier", lambda: slack)
    detect(w)
    assert len(slack.sent) == 1


def test_the_execution_named_is_one_that_shows_the_cause(w, channel):
    fail(w, 3)
    for i in (1, 2, 3):
        w.ran(f"810{i}", failing=ERROR_401, started=w.now - timedelta(minutes=5 - i), lead={"email": f"lead{i}@example.com"}, contact=f"60{i}", retryOf=f"800{i}")
    by = {p["cause"]: p for p in json.loads(detect(w, "--json")[1])["recurring"]}
    assert by["rate_limiting"]["latest_execution"] == "8003" and by["authentication_failure"]["latest_execution"] == "8103"
    assert by["rate_limiting"]["runs"] == by["authentication_failure"]["runs"] == 3


def test_an_address_in_a_name_is_left_out(w, channel):
    step = "POST https://hooks.example.com/catch/s3cr3t for ada@example.com"
    fail(w, 3, failing=None, nodes=["Webhook", "Enrich", "Score lead", "Create contact", step])
    for e in w.n8n.executions.values():
        runs = e["data"]["resultData"]["runData"]
        runs[step] = [{**runs["Webhook"][0], "executionStatus": "error", "error": ERROR_429["!error"]}]
        e["workflowData"]["name"] = "Leads hooks.example.com/catch/s3cr3t"
    detect(w)
    assert "POST [address] for" in channel.sent[0] and "s3cr3t" not in channel.sent[0] and "example.com" not in channel.sent[0] and "<" not in channel.sent[0]
    assert "s3cr3t" not in json.dumps(w.ledger.events_named("alert_sent"))


def test_a_cut_off_list_is_not_called_quiet(w, channel):
    fail(w, 3)
    for i in range(10):
        w.ran(str(9000 + i), started=w.now - timedelta(minutes=5), status="success", failing={"ok": True})
    code, text = detect(w, "--limit", "5")
    assert "not everything could be looked at" in text and "No step keeps failing" not in text


def test_an_old_failure_that_is_retried_today_is_not_news(w, channel):
    old = w.now - timedelta(days=3)
    for i in (1, 2, 3):
        w.hubspot.add_contact(f"60{i}", old, email=f"lead{i}@example.com")
        who = {"lead": {"email": f"lead{i}@example.com"}, "contact": f"60{i}"}
        w.ran(f"800{i}", started=old + timedelta(minutes=i), **who)
        w.ran(f"810{i}", failing=ERROR_401, started=w.now - timedelta(minutes=9 - i), retryOf=f"800{i}", **who)
    problems = json.loads(detect(w, "--json")[1])["recurring"]
    assert [(p["cause"], p["runs"]) for p in problems] == [("authentication_failure", 3)]


def test_a_repaired_failure_that_n8n_retried_later_still_names_the_failed_execution(w, channel):
    fail(w, 3)
    for i in (1, 2, 3):
        w.engine().apply(w.approved(f"800{i}")["id"])
    for i in (1, 2, 3):
        w.ran(f"810{i}", failing={"ok": True}, status="success", started=w.now - timedelta(minutes=4 - i), lead={"email": f"lead{i}@example.com"},
              contact=f"60{i}", retryOf=f"800{i}")
    problems = json.loads(detect(w, "--include-success", "--json")[1])["recurring"]
    assert [(p["cause"], p["runs"], p["latest_execution"]) for p in problems] == [("rate_limiting", 3, "8003")]


@pytest.mark.parametrize("name,left", [
    ("hooks.example.com:5678/webhook/s3cr3t", "[address]"), ("localhost:5678/webhook/s3cr3t", "[address]"), ("n8n:5678/webhook/s3cr3t", "[address]"),
    ("10.0.0.5:5678", "[address]"), ("mail ada@m\u00fcller.example", "mail [address]"), ("Update lead (v1.2) at 10:30", "Update lead (v1.2) at 10:30")])
def test_which_names_are_shortened(name, left):
    from dexraflow.recovery.alerts import _plain
    assert _plain(name) == left


def test_successes_that_hubspot_could_not_confirm_are_not_called_quiet(w, channel):
    fail(w, 3, failing={"ok": True}, status="success")
    w.hubspot.faults.append(Fault("GET", "/crm/", 503, times=999))
    assert json.loads(detect(w, "--include-success", "--json")[1])["alert"] == "unsure" and channel.sent == []


def test_every_problem_gets_its_turn_in_a_daily_message(w, channel, monkeypatch):
    monkeypatch.setattr("dexraflow.recovery.alerts.MAX_LINES", 1)
    start = w.now
    for day in range(2):
        w.now = start + timedelta(days=day)
        fail(w, 4, first=1 + 10 * day)
        fail(w, 3, first=5 + 10 * day, failing=ERROR_503)
        detect(w)
    assert "rate limiting" in channel.sent[0] and "temporary api failure" in channel.sent[1]


def test_a_rejected_hubspot_key_stops_it_without_a_message(w, channel):
    fail(w, 3)
    w.hubspot.faults.append(Fault("GET", "/", 401, times=999))
    with pytest.raises(DexraflowError):
        detect(w)
    assert channel.sent == []
