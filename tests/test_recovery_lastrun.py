"""`workflow.expect_run_every_hours`: did the workflow run at all? And an id of a workflow that n8n does not know. Simulated services only."""
import json
from datetime import timedelta

import pytest
from recovery_world import EXAMPLES, LEAD, NODES, T0, World

from dexraflow import cli as main_cli
from dexraflow.recovery import cli, lastrun
from dexraflow.recovery import policy as policies
from dexraflow.recovery.lastrun import CANNOT_TELL, NOT_RUN, RAN
from dexraflow.recovery.service import RecoveryService
from dexraflow.recovery.sources import EvidenceUnavailable
from dexraflow.testing.recovery_sim import BEFORE, Fault

HOUR = timedelta(hours=1)
LINE = "  expect_run_every_hours: 24\n"
BEFORE_THE_LINE = {"batch-handoff.yaml": "1363c025664c929c", "full-handoff.yaml": "64283e954a446294", "lemlist-enrollment.yaml": "2696cba6cd680604",
                   "qualification.yaml": "b30ab8a861ca778b", "slack-message.yaml": "5672ed9be8f30e09"}


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.setattr("dexraflow.http.time.sleep", lambda s: None)
    w = World(tmp_path)
    w.edit("  connector: n8n\n", "  connector: n8n\n" + LINE)
    return w


def ended(w, eid, hours_ago, status="success", **more):
    return w.n8n.add(eid, "lead_qualification", NODES, {"Webhook": {"email": LEAD["email"]}}, status=status, started=w.now - hours_ago * HOUR, **more)


def look(w):
    return RecoveryService(lambda use: w.engine(writes=False)).detect(w.policy).last_run


def detect(w, *words):
    said = []
    a = main_cli._parser().parse_args(["recovery", "detect", "--policy", str(w.path), *words])
    return cli.run(a, out=said.append, engine=w.engine(writes=False)), "\n".join(said)


def test_a_run_in_time_is_well_and_the_last_one_is_named(w):
    ended(w, "7001", 60)
    ended(w, "7002", 23)
    seen = look(w)
    assert (seen.state, seen.execution) == (RAN, "7002")
    code, text = detect(w)
    assert code == 0 and "The workflow runs. The last one is execution 7002" in text


@pytest.mark.parametrize("status", ["error", "running", "waiting"])
def test_a_run_that_failed_or_is_not_over_ran_too(w, status):
    ended(w, "7001", 2, status)
    assert look(w).state == RAN


def test_a_workflow_that_stopped_running_is_found(w):
    ended(w, "7001", 60)
    ended(w, "7002", 30, "error")
    code, text = detect(w)
    assert code == 5 and look(w).state == NOT_RUN
    assert "No run started in the last 24 hours" in text and "execution 7002" in text and "switched off on purpose" in text
    assert json.loads(detect(w, "--json")[1])["last_run"]["state"] == NOT_RUN


def test_runs_that_a_person_started_do_not_count(w):
    ended(w, "7001", 60)
    for i, mode in enumerate(("manual", "retry", "evaluation")):
        ended(w, f"710{i}", 2, mode=mode)
    seen = look(w)
    assert (seen.state, seen.execution) == (NOT_RUN, "7001")
    del w.n8n.executions["7001"]
    assert look(w).state == CANNOT_TELL


@pytest.mark.parametrize("setting,word", [("saveDataSuccessExecution", "successful"), ("saveDataErrorExecution", "failed")])
def test_what_n8n_does_not_save_cannot_be_told(w, setting, word):
    ended(w, "7001", 60)
    e = ended(w, "7002", 30, "error")
    e["workflowData"]["settings"] = {setting: "none"}
    code, text = detect(w)
    assert code == 4 and "cannot be told" in text and f"not to save the {word} runs" in text and "No run started" not in text


def test_without_one_successful_run_nobody_knows_whether_n8n_keeps_them(w):
    """The setting of the whole n8n is not in any answer."""
    for i in range(3):
        ended(w, f"700{i}", 30 + i, "error")
    assert look(w).state == CANNOT_TELL and "may not save those" in look(w).why


def test_an_empty_list_a_queued_run_and_an_outage_are_no_proof(w):
    assert look(w).state == CANNOT_TELL
    ended(w, "7001", 60)
    ended(w, "7002", 0, "new")["startedAt"] = None
    assert look(w).state == CANNOT_TELL and "queued" in look(w).why
    del w.n8n.executions["7002"]
    assert look(w).state == NOT_RUN
    w.n8n.faults.append(Fault("GET", "/executions/7001", BEFORE, times=99))
    assert look(w).state == CANNOT_TELL and "could not be read" in look(w).why


def test_many_runs_by_hand_hide_the_others(w):
    ended(w, "7001", 60)
    for i in range(lastrun.READ):
        ended(w, f"71{i:02}", 1, mode="manual")
    assert look(w).state == CANNOT_TELL


def test_a_busy_workflow_costs_one_opened_run(w):
    for i in range(70):
        ended(w, f"7{i:03}", 1)
    engine = w.engine(writes=False)
    w.n8n.calls.clear()
    assert lastrun.check(engine.source, w.policy, w.now).state == RAN
    assert sum(p.count("/executions/") for _, p in w.n8n.calls) == 1 and len(w.n8n.calls) == 5


class Channel:
    name = "slack"

    def __init__(self):
        self.sent, self.works = [], True

    def send(self, text, card=None, to=None):
        self.sent += [text] if self.works else []
        return self.works


def test_the_channel_is_told_once_a_day_and_never_of_what_is_not_known(w, monkeypatch):
    channel = Channel()
    monkeypatch.setattr("dexraflow.notify.get_notifier", lambda: channel)
    assert detect(w, "--notify")[0] == 4 and not channel.sent
    ended(w, "7001", 60)
    channel.works = False
    assert "could not be sent" in detect(w, "--notify")[1]
    channel.works = True
    assert "The channel was told that the workflow did not run" in detect(w, "--notify")[1]
    assert "Lead qualification did not run" in channel.sent[0] and "switched off on purpose" in channel.sent[0] and LEAD["email"] not in channel.sent[0]
    w.now += 22 * HOUR
    assert json.loads(detect(w, "--notify", "--json")[1])["last_run"]["alert"] == "already_sent" and len(channel.sent) == 1
    w.now += 2 * HOUR
    detect(w, "--notify")
    assert len(channel.sent) == 2


@pytest.mark.parametrize("value", ["0", "337", "-1", "1.5", "true", "daily", "", '"24"'])
def test_the_line_takes_hours_only(w, value):
    w.edit("expect_run_every_hours: 24", f"expect_run_every_hours: {value}")
    with pytest.raises(policies.PolicyError, match="expect_run_every_hours"):
        w.policy    # noqa: B018


def test_without_the_line_nothing_is_asked_and_every_digest_is_as_before(tmp_path):
    """The digests of the examples at 0.4.0 and before this line. A policy keeps its approvals."""
    assert {p.name: policies.load(p).digest[:16] for p in sorted(EXAMPLES.glob("*.yaml"))} == BEFORE_THE_LINE
    w = World(tmp_path)
    ended(w, "7001", 30)
    ended(w, "7002", 2)
    w.n8n.calls.clear()
    assert look(w) is None and "last_run" not in json.loads(detect(w, "--json")[1])
    assert all(p == "/api/v1/executions" for _, p in w.n8n.calls) and len(w.n8n.calls) == 8      # two looks, each with its four lists


# ---------------------------------------------------------------- a workflow id that n8n does not know
def test_a_workflow_that_n8n_does_not_know_is_not_healthy(tmp_path):
    w = World(tmp_path)
    w.ran()
    w.edit("id: lead_qualification", "id: lead_qualfication")
    code, text = detect(w)
    assert code == 0 and "no execution of a workflow with the id lead_qualfication" in text and "workflow.id" in text and "✓" not in text
    assert json.loads(detect(w, "--json")[1])["workflow_not_known"] is True
    w.edit("  connector: n8n\n", "  connector: n8n\n" + LINE)            # a team that says how often it runs is told with the exit code too
    code, text = detect(w)
    assert code == 4 and "no execution of a workflow with the id lead_qualfication" in text
    assert detect(w, "--json")[0] == 4


def test_a_look_at_successful_runs_that_finds_no_run_at_all_is_not_fine(tmp_path):
    """A workflow that never failed shows its successful runs. So with check_successful no execution at all is a wrong id, or runs that nobody can check."""
    w = World(tmp_path)
    w.ran(failing=None, status="success")
    w.edit("id: lead_qualification", "id: lead_qualfication")
    assert detect(w)[0] == 0 and detect(w, "--include-success")[0] == detect(w, "--include-success", "--json")[0] == 4
    w.edit("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    code, text = detect(w)
    assert code == detect(w, "--notify")[0] == 4 and "So nothing was checked" in text
    w.edit("id: lead_qualfication", "id: lead_qualification")
    w.now += 48 * HOUR                                            # the right id, and a quiet day
    code, text = detect(w)
    assert code == 0 and "So nothing was checked" not in text


def test_no_answer_does_not_prove_that_n8n_does_not_know_the_workflow(tmp_path, monkeypatch):
    def no_answer(*a):
        raise EvidenceUnavailable("n8n did not answer")
    w = World(tmp_path)
    w.ran(started=T0 - 48 * HOUR)
    monkeypatch.setattr(lastrun, "listed_ever", no_answer)
    code, text = detect(w)
    assert code == 0 and "listed nothing to look at" in text and "no execution of a workflow" not in text
    assert "workflow_not_known" not in json.loads(detect(w, "--json")[1])


def test_only_the_newest_runs_by_hand_are_opened(w):
    """One run more than is opened, and the one by itself would be the next."""
    ended(w, "7001", 30)
    for i in range(lastrun.READ - 1):
        ended(w, f"71{i:02}", 1, mode="manual")
    assert (look(w).state, look(w).execution) == (NOT_RUN, "7001")
    ended(w, "7199", 1, mode="manual")
    w.n8n.calls.clear()
    assert lastrun.check(w.engine(writes=False).source, w.policy, w.now).state == CANNOT_TELL
    assert sum(p.count("/executions/") for _, p in w.n8n.calls) == lastrun.READ


def test_a_known_workflow_with_a_quiet_day_is_as_before(tmp_path):
    w = World(tmp_path)
    w.ran(started=T0 - 48 * HOUR)
    code, text = detect(w)
    assert code == 0 and "listed nothing to look at" in text and "no execution of a workflow" not in text
    assert "workflow_not_known" not in json.loads(detect(w, "--json")[1])
