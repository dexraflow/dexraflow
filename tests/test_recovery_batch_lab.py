"""The lab for batches has to count what it says it counts, and to see a value that went to another lead. No n8n is needed here."""
import argparse
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

LAB = Path(__file__).resolve().parent.parent / "examples" / "recovery-lab"


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(LAB))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    for k in ("N8N_API_URL", "N8N_API_KEY", "N8N_ADMIN_KEY"):
        monkeypatch.setenv(k, "http://127.0.0.1:9/api/v1" if k == "N8N_API_URL" else "made-up")
    import batch_lab
    monkeypatch.setattr(batch_lab, "FRONT", 0)              # any free port
    made = []

    def one(size=10):
        lab = batch_lab.BatchLab(argparse.Namespace(size=size, find=False, out=Path("results.json"), hubspot="simulated", slack="simulated", lemlist="simulated", account="", owner="",
                                                    channel="C0123456789", campaign="cam_A1B2C3D4E5F6G7H8I", contacts=None, earlier=[], real=False))
        lab.began = datetime.now(timezone.utc)
        made.append(lab)
        return batch_lab, lab
    yield one
    for lab in made:
        lab.front.server.shutdown()
        lab.front.server.server_close()


def test_requests_are_noted_where_the_lab_looks_for_them_with_a_relative_out(make):
    _, lab = make()
    lab.command("status")
    assert lab.log.exists() and lab.log.parent == Path.cwd()


def test_a_write_that_never_comes_does_not_hold_the_lab_up(make, tmp_path, monkeypatch):
    batch_lab, lab = make()
    (tmp_path / "counted.py").write_text("import os, time\nopen(os.environ['DXLAB_LOG'], 'a').close()\ntime.sleep(20)\n", encoding="utf-8")
    monkeypatch.setattr(batch_lab, "HERE", tmp_path)
    monkeypatch.setattr(batch_lab, "LONGEST", 1, raising=False)
    with pytest.raises(AssertionError, match="was to be killed at message:1:after, and ended with -9"):
        lab.command("apply", "RB-1", hold="message:1:after")


@pytest.mark.parametrize("size", [10, 25, 100])
def test_the_check_sees_a_value_of_another_lead(make, size):
    _, lab = make(size)
    import batch_check
    m = {"company": "Dexraflow test data", "by hand": "x", "owner": "1", "campaign": "c", "text": "t", "subject": "s"}
    for one, other in zip(lab.batch, lab.batch[1:]):
        def seen(x, lead=one):
            return batch_check.look(m | {"title": lead["title"]}, lead, {"title": x["title"], "company": m["company"], "owner": "1", "tasks": []}, [{"campaign": {"id": "c"}, "variables": {"region": x["region"], "dexraflowRecovery": "r"}}],
                                    [{"text": f"t\nLead: {lead['email']}\nRegion: {x['region']}", "metadata": {"event_type": "dexraflow_recovery"}}])
        assert (seen(one)["fields"], seen(one)["lead"], seen(one)["message"]) == ("right", "Dexraflow", "Dexraflow")
        assert {seen(other)[k] for k in ("fields", "lead", "message")} == {"wrong content"}


def test_what_dexraflow_made_is_in_the_lists_of_the_lab(make):
    """Dexraflow's process reaches the services without the lab's sessions."""
    _, lab = make()
    email = lab.batch[0]["email"]
    lab.lemlist.base.request("POST", f"https://api.lemlist.com/api/campaigns/{lab.campaign}/leads/", json={"email": email}, auth=("", lab.key), params={"deduplicate": "true"})
    sent = [lab.slack.base.request("POST", "https://slack.com/api/chat.postMessage", json={"channel": lab.channel, "text": x}, headers={"Authorization": f"Bearer {lab.bot}"}).json()["ts"] for x in (f"Lead: {email}", "of somebody else")]
    lab.adopt()
    leads, messages = (json.loads(Path(x.note).read_text(encoding="utf-8")) for x in (lab.lemlist, lab.slack))
    assert leads["emails"] == [email] and list(leads["leads"].values()) == [email] and messages["messages"] == sent[:1]


@pytest.mark.parametrize("request_", ['patch("https://api.hubapi.com/crm/v3/objects/contacts/77777", json={"properties": {"jobtitle": "x"}})',
                                      'delete("https://api.hubapi.com/crm/v3/objects/contacts/77777")', 'post("http://127.0.0.1:9/api/v1/workflows", json={})'])
def test_a_write_that_the_lab_stopped_ends_the_lab(make, request_):
    """The process that tried it only ends with an error, which can have many reasons."""
    _, lab = make()
    fake = lab.path.parent / "dexraflow"            # counted.py starts what is in this folder
    fake.mkdir()
    (fake / "__init__.py").touch()
    (fake / "__main__.py").write_text(f"import requests\nrequests.{request_}\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="tried to send what it may not send") as e:
        lab.command("apply", "RB-1")
    assert "77777" not in str(e.value) and [x["event"] for x in lab.noted()] == ["refused by the lab"]


@pytest.mark.parametrize("change", [lambda r: r[:-1], lambda r: [*r[:-1], r[0]], lambda r: []])
def test_a_lead_that_the_answer_leaves_out_ends_the_lab(make, monkeypatch, change):
    batch_lab, lab = make()
    lab.execution = 1
    every = [{"lead": x["lead"], "state": "complete", "operations": []} for x in lab.batch]
    answer = {"batch": None, "counts": {}, "records": every}
    monkeypatch.setattr(lab, "command", lambda *words, **kw: (0, answer))
    assert batch_lab.rounds(lab)["rounds"] == 0
    answer["records"] = change(every)
    with pytest.raises(AssertionError, match="not about each of the 10 once"):
        batch_lab.rounds(lab)


@pytest.mark.parametrize("planned, wrote, fits", [([{"execution": 1, "id": "RB-1", "new": True}], False, True), ([], False, False), ([{"execution": 1, "id": "RB-1", "new": True}] * 2, False, False),
                                                  ([{"execution": 2, "id": "RB-1", "new": True}], False, False), ([{"execution": 1, "id": "RB-1", "new": True}], True, False)])
def test_the_lab_sees_whether_dexraflow_found_the_run_by_itself(make, monkeypatch, planned, wrote, fits):
    batch_lab, lab = make()
    lab.execution = 1
    monkeypatch.setattr(lab, "command", lambda *words, **kw: (5, {"planned": planned}) if words[0] == "detect" and "--execution-id" not in words else pytest.fail("another command"))
    monkeypatch.setattr(lab, "ended", lambda *a, **kw: {"batch": [{"id": 1, "status": "success"}]})
    monkeypatch.setattr(lab, "noted", lambda: [])
    monkeypatch.setattr(batch_lab, "measured", lambda rows: {"writes accepted": {"hubspot": 1} if wrote else {}})
    if fits:
        assert batch_lab.find(lab) == {"n8n called the execution": "success", "proposed": "RB-1", "exit code": 5}
    else:
        with pytest.raises(AssertionError):
            batch_lab.find(lab)


def test_the_check_sees_a_lead_that_dexraflow_says_nothing_about(make, monkeypatch):
    batch_lab, lab = make()
    import batch_check
    for k in ("HUBSPOT_ACCESS_TOKEN", "SLACK_BOT_TOKEN", "LEMLIST_API_KEY"):
        monkeypatch.setenv(k, "xoxb-made-up")
    x = next(x for x in lab.batch if x["kind"] == "changed by a person")
    m = {"run": lab.run, "shape": lab.shape, "since": f"{lab.began.timestamp() - 120:.6f}", "campaign": lab.campaign, "channel": lab.channel, "owner": lab.owner, "company": batch_lab.COMPANY,
         "by hand": batch_lab.BY_HAND, "subject": batch_lab.SUBJECT, "text": batch_lab.TEXT, "stopped": {}, "leads": [{**x, "contact": lab.contact(x["email"])}]}

    def problems(said):
        return batch_check.check(m | {"said": said}, f"http://127.0.0.1:{lab.front.server.server_address[1]}")["wrong"][0]["problems"]
    assert set(problems({})) - set(problems({str(x["lead"]): "conflict"})) == {"Dexraflow says nothing about this lead"}
