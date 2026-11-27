"""The scorecard, from stored history."""
from datetime import timedelta

from dexraflow.scorecard import render, weekly
from tests.conftest import NOW, ago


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
