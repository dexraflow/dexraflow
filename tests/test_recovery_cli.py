"""`dexraflow recovery ...`: the commands, the offline demo, policies and the n8n adapter."""
import json
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from recovery_world import EXAMPLES, T0, World

from dexraflow import cli as main_cli
from dexraflow.errors import DexraflowError
from dexraflow.recovery import cli
from dexraflow.recovery import policy as policies
from dexraflow.recovery.demo import POLICY, run_demo
from dexraflow.recovery.n8n import N8nEvidence
from dexraflow.recovery.sources import EvidenceUnavailable
from dexraflow.testing.recovery_sim import BEFORE, Fault, SimHubSpot, SimN8n

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("dexraflow.http.time.sleep", lambda s: None)


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def run(w, *words, answer=None):
    said = []
    a = main_cli._parser().parse_args(["recovery", *words])
    kw = {"ask": lambda q: answer} if answer is not None else {}
    code = cli.run(a, out=said.append, engine=w.engine(writes=a.action == "apply" and not a.dry_run), **kw)
    return code, "\n".join(said)


def test_the_journey_from_detection_to_a_verified_repair(w):
    w.ran()
    look = ("--execution-id", "7001", "--policy", str(w.path))
    assert run(w, "validate", str(w.path))[0] == 0
    code, text = run(w, "inspect", *look)
    assert code == 5 and "MISSING" in text and "Read-only" in text
    assert run(w, "detect", "--policy", str(w.path))[0] == 5
    code, text = run(w, "plan", *look)
    assert code == 0 and 'lead_score: empty -> "87"' in text and "Nothing was written" in text and "does not resume" in text
    for part in ("What already worked", "Why it is needed", "Side effects", "Reversible", "Why this is considered safe", "To fix in n8n"):
        assert part in text
    assert run(w, "approve", "RP-1001", answer="yes")[0] == 1                # only the plan's own name approves it
    code, text = run(w, "approve", "RP-1001", answer="RP-1001")
    assert code == 0 and "Nothing has been written yet" in text
    code, text = run(w, "apply", "RP-1001", "--dry-run")
    assert code == 0 and "Nothing was written" in text and w.hubspot.writes == []
    code, text = run(w, "apply", "RP-1001")
    assert code == 0 and "RECOVERED" in text and len(w.hubspot.writes) == 1
    assert run(w, "inspect", *look)[0] == 0
    code, text = run(w, "status")
    assert re.search(r"Recovered by Dexraflow\s+1", text) and re.search(r"Writes attempted\s+1", text)
    assert "attempt finished" in run(w, "history", "RP-1001")[1]
    report = json.loads(run(w, "report", "--json")[1])
    assert len(report["records_repaired"]) == 1 and report["still_open"] == [] and report["workflow_defects"][0]["step"] == "Update qualification"


def test_without_a_terminal_an_approval_needs_the_code(w, monkeypatch):
    w.ran()
    plan = w.planned()
    monkeypatch.setattr("sys.stdin", open("/dev/null") if Path("/dev/null").exists() else open("NUL"))
    with pytest.raises(DexraflowError) as e:
        run(w, "approve", "RP-1001")
    assert e.value.code == "DX303"
    assert run(w, "approve", "RP-1001", "--confirm", plan["digest"][:12], "--by", "Sam Sample")[0] == 0
    assert run(w, "cancel", "RP-1001")[0] == 0


def test_json_output_is_json(w):
    w.ran()
    look = ("--execution-id", "7001", "--policy", str(w.path), "--json")
    assert json.loads(run(w, "inspect", *look)[1])["operations"][0]["verification"] == "VERIFIED_INCOMPLETE"
    plan = json.loads(run(w, "plan", *look)[1])["plan"]
    assert json.loads(run(w, "approve", "RP-1001", "--confirm", plan["digest"][:12], "--json")[1])["status"] == "approved"
    assert json.loads(run(w, "apply", "RP-1001", "--json")[1])["status"] == "recovered"
    for action in ("status", "history", "report"):
        json.loads(run(w, action, "--json")[1])


def test_text_from_outside_cannot_change_the_terminal_or_leak_a_key(w):
    token = "pat-" + "na1-" + "0" * 8 + "-1111-2222-3333-" + "4" * 12
    w.ran(failing={"!error": {"message": f"\x1b[2Jbad\u202e {token}\nApproved: yes", "httpCode": "429"}})
    text = run(w, "plan", "--execution-id", "7001", "--policy", str(w.path))[1]
    assert "\x1b" not in text and "\u202e" not in text and token not in text and "\nApproved" not in text
    assert token.encode() not in w.db.read_bytes()


def test_nothing_is_created_by_looking_at_an_empty_folder(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for action in ("status", "history", "report", "purge"):
        assert main_cli.run_args(["recovery", action]) == 0
    assert main_cli.run_args(["recovery", "plan", "--execution-id", "1", "--policy", "x.yaml"]) == 1
    assert "N8N_API_URL" in capsys.readouterr().out and list(tmp_path.iterdir()) == []


def test_the_commands_that_look_get_a_destination_that_cannot_write(monkeypatch):
    from dexraflow.recovery.hubspot import HubSpotDestination
    for name, value in (("HUBSPOT_ACCESS_TOKEN", "a"), ("HUBSPOT_PORTAL_ID", "4242"), ("ALLOWED_WRITE_PORTALS", "4242"), ("HUBSPOT_WRITE_TOKEN", "b")):
        monkeypatch.setenv(name, value)
    look, write = HubSpotDestination.from_env(), HubSpotDestination.from_env(for_apply=True)
    look._crm._s = write._crm._s = SimHubSpot(lambda: T0)                    # never the network
    with pytest.raises(Exception, match="only reads"):
        look.check_writable("update_contact_properties")
    write.check_writable("update_contact_properties")
    assert look._crm is not write._crm


# ---------------------------------------------------------------- the demo and the benchmark
def test_the_demo_runs_offline_and_ends_with_no_repeated_write(monkeypatch):
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("the demo used the network"))
    said = []
    assert run_demo(out=said.append, pace=False) == 0
    text = "\n".join(said)
    assert "Writes to HubSpot so far: 0" in text and "Writes to HubSpot so far: 3" in text and text.count("Additional writes: 0") == 3
    assert "made-up data" in text and "No plan" in text and "policy.yaml" in text and "/dexraflow-recovery-demo-" not in text


def test_the_benchmark_runs_and_dexraflow_never_damages_a_record():
    r = subprocess.run([sys.executable, "examples/recovery-benchmark/run.py", "--json"], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    rows = json.loads(r.stdout)["D. Dexraflow"]
    assert {x["outcome"] for x in rows.values()} == {"correct", "left to a person"}
    assert all(x["duplicate_tasks"] == 0 and x["values_rewritten"] == 0 for x in rows.values())


# ---------------------------------------------------------------- policies
@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("*.yaml")), ids=lambda p: p.name)
def test_the_example_policies_are_valid(path):
    assert policies.problems(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("old,new,why", [
    ("mode: approval_required", "mode: automatic", "Unattended writing does not exist"), ("connector: n8n", "connector: zapier", "Only n8n"),
    ("source.qualification_score", "\"{{ $json.score }}\"", "Expressions are not supported"), ("source.qualification_score", "other.score", "not listed under"),
    ("max_batch_size: 1", "max_batch_size: 5000", "from 1 to 1000"), ("on_conflict: escalate", "on_conflict: overwrite", "must be escalate"),
    ("verification_required: true", "verification_required: false", "must be true"), ("approval_expiry_minutes: 30", "approval_expiry_minutes: 0", "from 1 to 1440"),
    ("allowed_fields: [lead_score, ", "allowed_fields: [", "exactly the fields"), ("  max_attempts: 2", "  max_attempts: 2\n  max_attempts: 3", "given twice"),
    ("version: 1", "version: !!python/object/apply:os.system [ls]", "cannot be read"), ("    qualification_status:", "    email:", "may not be set"),
    ("    qualification_status:", "    lifecyclestage:", "may not be set"), ("on_unknown: abstain", "on_unkown: abstain", "Did you mean `on_unknown`"),
    ("allowed_actions: [", "allowed_actions: [delete_contact, ", "not an action that exists"), ("object: contact", "object: deal", "Only contact is"),
    ("destination: hubspot", "destination: salesforce", "Only hubspot is"),
])
def test_an_unsafe_or_misspelled_policy_is_refused(old, new, why):
    text = (EXAMPLES / "qualification.yaml").read_text(encoding="utf-8")
    assert old in text
    found = policies.problems(text.replace(old, new, 1))
    assert any(why in p.message for p in found), [p.message for p in found]


def test_validate_names_the_line(tmp_path):
    bad = tmp_path / "p.yaml"
    bad.write_text(POLICY.replace("mode: approval_required", "mode: auto"), encoding="utf-8")
    said = []
    assert cli.cmd_validate(str(bad), False, said.append) == 1 and "line 3" in "\n".join(said)


# ---------------------------------------------------------------- the n8n adapter
def test_n8n_pages_are_followed_up_to_the_limit():
    server = SimN8n(lambda: T0)
    for i in range(130):
        server.add(str(i + 1), "w", ["A"], {"A": {"x": 1}}, started=T0 + timedelta(minutes=i))
    n8n = N8nEvidence("https://n8n.example.com/api/v1", "made-up", session=server)
    got = n8n.executions("w", T0 - timedelta(days=1), 500, detail=True)
    assert len(got.executions) == 130 and got.complete and len(server.calls) > 1
    got = n8n.executions("w", T0 - timedelta(days=1), 60)
    assert len(got.executions) == 60 and not got.complete


@pytest.mark.parametrize("fault,code", [(401, "DX206"), (403, "DX206"), (429, "DX401"), (500, "DX501"), (302, "DX603"), (BEFORE, "DX501")])
def test_an_n8n_that_does_not_answer_is_not_an_absence(fault, code):
    server = SimN8n(lambda: T0)
    server.faults.append(Fault("GET", "/executions", fault, times=99))
    n8n = N8nEvidence("https://n8n.example.com/api/v1", "made-up", session=server)
    for ask in (lambda: n8n.execution("1"), lambda: n8n.executions("w", T0, 10)):
        with pytest.raises(EvidenceUnavailable) as e:
            ask()
        assert e.value.code == code
    assert len(server.calls) <= 8                       # bounded


def test_the_n8n_key_is_not_sent_in_the_open_and_ids_are_checked():
    for url in ("http://n8n.example.com/api/v1", "ftp://x", "https://user:pw@n8n.example.com"):
        with pytest.raises(DexraflowError):
            N8nEvidence(url, "made-up")
    server = SimN8n(lambda: T0)
    with pytest.raises(DexraflowError):
        N8nEvidence("http://localhost:5678/api/v1", "made-up", session=server).execution("../workflows/1")
    assert server.calls == []


def test_polling_repeats_until_stopped_and_validates_its_interval(w, monkeypatch):
    w.ran()
    waits = []

    def sleep(s):
        waits.append(s)
        if len(waits) == 2:
            raise KeyboardInterrupt
    monkeypatch.setattr("dexraflow.recovery.cli.time.sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        run(w, "detect", "--policy", str(w.path), "--every", "5")
    assert waits == [300, 300] and w.hubspot.writes == []
    with pytest.raises(DexraflowError):
        run(w, "detect", "--policy", str(w.path), "--every", "1")


def test_a_waiting_plan_can_be_announced_without_personal_data(w, monkeypatch):
    w.ran()
    sent = []

    class Channel:
        def send(self, text, card=None, to=None):
            sent.append(text)
            return True
    monkeypatch.setattr("dexraflow.notify.get_notifier", Channel)
    for _ in range(2):
        run(w, "plan", "--execution-id", "7001", "--policy", str(w.path), "--notify")
    assert len(sent) == 1 and "RP-1001" in sent[0] and "87" not in sent[0] and "example.com" not in sent[0]
