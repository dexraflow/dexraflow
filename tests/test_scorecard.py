"""The scorecard, from stored history."""
from datetime import timedelta

import pytest

from dexraflow import audit
from dexraflow.capabilities import ConnectorError
from dexraflow.scorecard import render, weekly, write_html
from dexraflow.sources.hubspot_forms import HubSpotForms
from dexraflow.storage import SqliteStorage
from tests.conftest import NOW, ago


@pytest.mark.parametrize("second_name, expected", [
    ("Pricing", ("Demo request", "Pricing")),
    ("Demo request", ("Demo request (f1)", "Demo request (f2)")),
    (None, ("Demo request", "HubSpot form f2")),
])
def test_run_and_audit_store_the_same_hubspot_form_names(world, tmp_path, second_name, expected):
    def form_name(form_id):
        if form_id == "f1":
            return "Demo request"
        if second_name is None:
            raise ConnectorError("Cannot read the form name")
        return second_name

    world.rules["hubspot_form_ids"] = ["f1", "f2"]
    world.crm.form_name = form_name
    world.crm.form_submissions = lambda form_id, since, until: [
        {"email": f"{form_id}@example.com", "submitted_at": ago(5), "source": "HubSpot form", "values": {}}
    ]
    world.source = HubSpotForms()
    world.run()
    audit_storage = SqliteStorage(tmp_path / "audit.db")
    audit.run_audit(world.crm, [HubSpotForms()], audit_storage, world.rules, now=NOW)

    for storage in (world.storage, audit_storage):
        assert {r["email"]: r["source"] for r in storage.list_leads()} == {
            "f1@example.com": expected[0], "f2@example.com": expected[1]}
        groups = weekly(storage, world.rules, NOW)["by_form"]
        assert {g["name"]: g["requests"] for g in groups} == {name: 1 for name in expected}


def test_scorecard_numbers_and_text(world):
    a = world.lead("fast@example.com", 300, owner="11")
    world.crm.add_reply(a, "call", ago(280))
    world.lead("quiet@example.com", 200, owner="11")
    world.lead("caught@example.com", 45)
    world.lead("pending@example.com", 5, contact=False)
    world.rules["actions"]["escalate"] = "suggest"
    engine = world.engine()
    engine.run(NOW)
    c = weekly(world.storage, world.rules, NOW, describe=engine.describe)
    assert (c["received"], c["reached_crm"], c["reached_share"], c["answered_inside_n"], c["waiting_total"]) == (4, 3, "75%", 1, 3)
    assert c["median_reply"] == "20 min" and c["caught"] == 2 and dict(c["did"]) == {"assign_owner": 1, "remind_owner": 1}
    assert [p["email"] for p in c["pending"]] == ["quiet@example.com"]
    text = render(c)
    assert "Demo requests received        4" in text and "Waiting for your approval" in text and f"dexraflow apply {c['pending'][0]['id']}" in text
    assert "Riley Example" in text and "quiet@example.com" in text
    empty = weekly(world.storage, world.rules, NOW - timedelta(days=30))
    assert empty["received"] == 0 and "n/a" in render(empty)


def test_reached_the_crm_says_how_many_only_because_dexraflow_created_the_contact(world):
    world.lead("had.contact@example.com", 300, owner="11")
    world.lead("no.contact@example.com", 300, contact=False)
    world.lead("too.new@example.com", 5, contact=False)                    # not stuck yet: still has no contact
    world.run()
    c = weekly(world.storage, world.rules, NOW)
    assert (c["received"], c["reached_crm"], c["created_by_dexraflow"]) == (3, 2, 1)
    assert "Reached the CRM               2 (67%; 1 created by Dexraflow)" in render(c)
    world.rules["actions"] = {k: "off" for k in world.rules["actions"]}
    assert "0 created by Dexraflow" in render(weekly(world.storage, world.rules, NOW - timedelta(days=30)))


def test_caught_adds_up_with_the_list_of_what_was_done_and_undone_still_counts(world):
    world.rules["actions"]["escalate"] = "suggest"
    world.lead("no.owner@example.com", 45)                                 # 1 action: assign owner
    world.lead("no.reply@example.com", 300, owner="11")                    # 2 actions: remind (done), escalate (waiting)
    engine = world.engine()
    acted = engine.run(NOW)["acted"]
    assigned = next(r for r in acted if r["action"] == "assign_owner")
    c = weekly(world.storage, world.rules, NOW, describe=engine.describe)
    assert (c["caught"], c["actions_done"], c["actions_undone"], c["actions_waiting"]) == (2, 2, 0, 1)
    assert sum(n for _, n in c["did"]) == c["actions_done"]                # the list adds up to the total
    assert "Caught by Dexraflow           2 requests: 2 actions done and 1 waiting for approval (a request can have more than one)" in render(c)
    engine.undo(assigned["id"])
    c = weekly(world.storage, world.rules, NOW, describe=engine.describe)
    assert (c["caught"], c["actions_done"], c["actions_undone"]) == (2, 2, 1)       # undone: still caught, still counted as done
    assert dict(c["did"]) == {"assign_owner": 1, "remind_owner": 1}
    text = render(c)
    assert "What Dexraflow did (actions; an undone action still counts as done)" in text
    assert "  total                        2 (of these, 1 undone afterwards)" in text
    engine.apply(c["pending"][0]["id"])                                    # the waiting one is approved: now three done, none waiting
    c = weekly(world.storage, world.rules, NOW)
    assert (c["caught"], c["actions_done"], c["actions_waiting"]) == (2, 3, 0) and sum(n for _, n in c["did"]) == 3
    assert "Caught by Dexraflow           2 requests: 3 actions done (a request can have more than one)" in render(c)
    earlier = weekly(world.storage, world.rules, NOW - timedelta(days=30))            # a period with none of these requests in it
    text = render(earlier)
    assert (earlier["received"], earlier["caught"], earlier["actions_done"], earlier["did"]) == (0, 0, 0, [])
    assert "Caught by Dexraflow           0 requests" in text and "What Dexraflow did" not in text
    assert "Not counted above: actions in this period on 2 older requests, received before the last 7 days." in text


def test_scorecard_html_matches_numbers_and_escapes_crm_text(world, tmp_path):
    bad = "<script>alert(1)</script>"
    world.crm._owners["99"] = bad
    a = world.lead("fast@example.com", 300, owner="99", source=f"demo-{bad}")
    world.crm.add_reply(a, "call", ago(280))
    world.lead(f"{bad}@example.com", 200, owner="99", source="web")
    world.rules["actions"]["escalate"] = "suggest"
    engine = world.engine()
    engine.run(NOW)
    c = weekly(world.storage, world.rules, NOW, describe=engine.describe)
    out = tmp_path / "scorecard.html"
    write_html(c, out)
    page = out.read_text(encoding="utf-8")
    assert f"Dexraflow scorecard, last {c['days']} days" in page
    assert f">{c['received']}<" in page
    assert f">{c['reached_crm']} ({c['reached_share']}; {c['created_by_dexraflow']} created by Dexraflow)<" in page
    assert f">{c['median_reply']}<" in page
    assert f">{c['answered_inside_n']} ({c['answered_inside']})<" in page
    assert f">{c['waiting_total']}<" in page
    assert "This file contains contact data" in page
    assert "<script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "http://" not in page and "https://" not in page


def test_scorecard_html_empty_period(world, tmp_path):
    c = weekly(world.storage, world.rules, NOW - timedelta(days=30))
    out = tmp_path / "empty.html"
    write_html(c, out)
    page = out.read_text(encoding="utf-8")
    assert "No demo requests arrived" in page
    assert "n/a" in page


def test_cli_scorecard_html_writes_file(world, tmp_path, monkeypatch, capsys):
    from dexraflow import cli
    (tmp_path / "rules.yaml").write_text(world.rules_path.read_text(encoding="utf-8"), encoding="utf-8")
    out = tmp_path / "scorecard.html"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEXRAFLOW_DB", str(tmp_path / "dexraflow.db"))
    code = cli.main(["scorecard", "--html", str(out)])
    assert code == 0
    assert out.exists()
    assert "<!doctype html>" in out.read_text(encoding="utf-8")
    assert f"Wrote {out}. It contains contact data" in capsys.readouterr().out
