"""The four checks and the engine that runs them, on an in-memory CRM."""
from datetime import timedelta

import pytest

from dexraflow import checks
from dexraflow.checks.base import Check
from dexraflow.config import load_rules
from dexraflow.engine import BLOCKED, ActionError
from tests.conftest import NOW, ROOT, ago


# ---------------------------------------------------------------- safe by default
def test_every_write_is_off_by_default(world):
    world.rules = load_rules(world.rules_path)                     # the shipped rules.yaml, untouched
    cid = world.lead("stuck@example.com", 45)
    world.lead("lost@example.com", 20, contact=False)
    report = world.run()
    assert report["acted"] == [] and world.crm.writes == [] and world.said == [] and world.storage.list_actions() == []
    assert [(w["action"], w["email"], w["mode"]) for w in report["would"]] == [
        ("create_contact", "lost@example.com", "off"), ("assign_owner", "stuck@example.com", "off")]
    assert world.crm.contacts[cid]["owner_id"] is None
    assert set(load_rules(ROOT / "rules.yaml")["actions"].values()) == {"off"}
    assert set(load_rules(ROOT / "does-not-exist.yaml")["actions"].values()) == {"off"}


def test_dry_run_changes_logs_and_posts_nothing(world):
    world.lead("stuck@example.com", 45)
    report = world.run(dry_run=True)
    assert [w["action"] for w in report["would"]] == ["assign_owner"] and report["would"][0]["mode"] == "auto"
    assert world.crm.writes == [] and world.said == [] and world.storage.list_actions() == [] and world.storage.list_leads() == []


# ---------------------------------------------------------------- no owner
def test_no_owner_inside_grace_is_left_alone(world):
    world.lead("new@example.com", 10)
    assert world.run()["acted"] == [] and world.crm.writes == []


def test_no_owner_is_assigned_logged_and_announced(world):
    cid = world.lead("stuck@example.com", 45)
    (row,) = world.run()["acted"]
    assert world.crm.contacts[cid]["owner_id"] == "11" and row["status"] == "applied" and row["check_name"] == "no_owner"
    assert row["before_value"] == {"owner_id": None} and row["after_value"]["owner_name"] == "Riley Example"
    assert "Owner assigned" in world.said[0] and "no owner after 30 minutes" in world.said[0] and f"dexraflow undo {row['id']}" in world.said[0]
    card = world.cards[0]
    assert card["colour"] == "fixed" and ("Owner", "Nobody → Riley Example") in card["facts"] and card["footer"].endswith("auto mode")
    assert world.storage.get_lead(row["lead_key"])["owner_id"] == "11"


def test_never_acts_twice_and_rotation_moves_on(world):
    ids = [world.lead(f"l{i}@example.com", 40 + i) for i in range(3)]
    world.run()
    assert sorted(world.crm.contacts[c]["owner_id"] for c in ids) == ["11", "11", "22"]
    assert world.run()["acted"] == [] and len(world.storage.list_actions()) == 3 and len(world.crm.writes) == 3


def test_suggest_waits_then_apply_and_undo(world):
    world.rules["actions"]["assign_owner"] = "suggest"
    cid = world.lead("stuck@example.com", 45)
    (row,) = world.run()["acted"]
    assert row["status"] == "suggested" and world.crm.writes == [] and f"dexraflow apply {row['id']}" in world.said[0]
    engine = world.engine()
    assert engine.apply(row["id"])["status"] == "applied" and world.crm.contacts[cid]["owner_id"] == "11"
    engine.apply(row["id"])                                        # applying again changes nothing
    assert len(world.crm.writes) == 1
    assert engine.undo(row["id"])["status"] == "undone" and world.crm.contacts[cid]["owner_id"] is None
    assert world.run()["acted"] == []                              # undone still counts: never act twice
    with pytest.raises(ActionError):
        engine.undo(row["id"])


def test_skipped_when_someone_set_an_owner_meanwhile_or_nobody_to_assign(world):
    world.rules["actions"]["assign_owner"] = "suggest"
    cid = world.lead("stuck@example.com", 45)
    (row,) = world.run()["acted"]
    world.crm.contacts[cid]["owner_id"] = "22"
    assert world.engine().apply(row["id"])["status"] == "skipped" and world.crm.contacts[cid]["owner_id"] == "22"
    world.rules.update(rotation_owner_ids=[], fallback_owner_id=None)
    world.lead("other@example.com", 45)
    row = world.run()["acted"][0]
    assert row["status"] == "skipped" and "no rotation_owner_ids" in row["note"]


def test_weekend_and_after_hours_owners(world):
    world.rules.update(weekend_owner_id="33", after_hours_owner_id="22")
    saturday = NOW + timedelta(days=4)
    world.source.add("weekend@example.com", saturday - timedelta(minutes=45))
    we = world.crm.add_contact("weekend@example.com", saturday - timedelta(minutes=45))
    world.source.add("night@example.com", NOW - timedelta(hours=9))
    night = world.crm.add_contact("night@example.com", NOW - timedelta(hours=9))
    world.run(saturday)
    assert world.crm.contacts[we]["owner_id"] == "33" and world.crm.contacts[night]["owner_id"] == "22"


# ---------------------------------------------------------------- no reply
def test_reply_is_detected_and_stops_everything(world):
    cid = world.lead("answered@example.com", 200, owner="11")
    world.crm.add_reply(cid, "call", ago(150))
    assert world.run()["acted"] == []
    assert world.storage.list_leads()[0]["reply_kind"] == "call"


def test_reminder_creates_a_task_once(world):
    cid = world.lead("waiting@example.com", 90, owner="22")
    (row,) = world.run()["acted"]
    assert row["action"] == "remind_owner" and row["after_value"]["task_id"] in world.crm.tasks
    assert world.crm.tasks[row["after_value"]["task_id"]] == {"contact_id": cid, "owner_id": "22", "subject": "Reply to this demo request",
                                                              "body": "Dexraflow: no logged reply after 60 minutes. Reply and log it on the contact."}
    assert "Reminder sent" in world.said[0] and "*Sam Sample*" in world.said[0]
    assert world.run()["acted"] == [] and len(world.crm.tasks) == 1


def test_escalation_reassigns_in_auto_and_waits_in_suggest(world):
    cid = world.lead("ignored@example.com", 130, owner="11")
    rows = world.run()["acted"]
    assert [r["action"] for r in rows] == ["remind_owner", "escalate"] and world.crm.contacts[cid]["owner_id"] == "22"
    assert world.said[1].startswith("Escalated and reassigned. <@MGR>") and world.cards[1]["colour"] == "alert"
    world.engine().undo(rows[1]["id"])
    assert world.crm.contacts[cid]["owner_id"] == "11"


def test_escalation_suggest_and_nobody_to_reassign_to(world):
    world.rules["actions"]["escalate"] = "suggest"
    cid = world.lead("ignored@example.com", 130, owner="11")
    esc = world.run()["acted"][1]
    assert esc["status"] == "suggested" and world.crm.contacts[cid]["owner_id"] == "11" and world.cards[1]["colour"] == "approval"
    world.rules.update(rotation_owner_ids=["11"], fallback_owner_id="11")
    world.lead("alone@example.com", 130, owner="11")
    alone = [r for r in world.run()["acted"] if r["action"] == "escalate"][0]
    assert alone["status"] == "applied" and "no other rep in the rotation" in world.said[-1]
    with pytest.raises(ActionError, match="only told the manager"):
        world.engine().undo(alone["id"])


# ---------------------------------------------------------------- form fill with no contact
def test_missing_contact_is_created_then_owned_on_the_next_run(world):
    world.lead("lost@example.com", 40, contact=False, firstname="Lo", lastname="St", company="Example Co", message="not copied")
    (row,) = world.run()["acted"]
    assert row["action"] == "create_contact" and row["after_value"]["properties"] == {
        "email": "lost@example.com", "firstname": "Lo", "lastname": "St", "company": "Example Co"}
    assert world.crm.contact_by_email("lost@example.com")["id"] == row["contact_id"]
    assert [r["action"] for r in world.run()["acted"]] == ["assign_owner"]
    world.lead("pending@example.com", 10, contact=False)
    assert world.run()["acted"] == []


# ---------------------------------------------------------------- failures never crash
def test_missing_scope_blocks_names_the_scope_and_recovers(world, caplog):
    world.crm.missing_scopes = {"set_owner"}
    cid = world.lead("stuck@example.com", 45)
    (row,) = world.run()["acted"]
    assert row["status"] == BLOCKED and "crm.objects.contacts.write" in row["note"] and "crm.objects.contacts.write" in world.said[0]
    assert "crm.objects.contacts.write" in caplog.text and world.cards[0]["colour"] == "alert"
    assert world.run()["acted"] == [] and len(world.said) == 1          # retried quietly
    world.crm.missing_scopes = set()
    assert world.run()["acted"][0]["status"] == "applied" and world.crm.contacts[cid]["owner_id"] == "11"


def test_write_guard_refusal_is_logged_not_raised(world):
    world.crm.writes_allowed = False
    cid = world.lead("stuck@example.com", 45)
    (row,) = world.run()["acted"]
    assert row["status"] == "refused" and "ALLOWED_WRITE_PORTALS" in row["note"] and world.crm.contacts[cid]["owner_id"] is None


# ---------------------------------------------------------------- one new file is enough
def test_a_new_check_needs_no_change_to_the_engine_or_other_checks(world):
    class StaleLead(Check):
        name, action, order = "stale_lead", "flag_stale", 50
        meaning = "A lead with no reply after a day: flag it."

        def due(self, lead, rules, now):
            return "no reply after a day" if lead.get("owner_id") and not lead.get("replied_at") and lead["started_at"] <= now - timedelta(days=1) else None

        def plan(self, ctx, lead):
            return {}, {"flag": True}, None

        def apply(self, ctx, row):
            return {}

        def wording(self, row, lead_link, ctx):
            return "Stale lead flagged", f"{lead_link} has {row['reason']}."

    checks.register(StaleLead())
    try:
        assert [c.name for c in checks.all_checks()][-1] == "stale_lead"
        assert load_rules(world.rules_path)["actions"]["flag_stale"] == "off"          # a new action starts off
        from dexraflow import rules_schema
        assert "actions.flag_stale" in rules_schema.paths()
        world.rules["actions"].update(flag_stale="auto", remind_owner="off", escalate="off")
        world.lead("old@example.com", 60 * 30, owner="11")
        (row,) = world.run()["acted"]
        assert row["check_name"] == "stale_lead" and row["status"] == "applied" and world.said == ["Stale lead flagged. old@example.com has no reply after a day."]
    finally:
        checks._extra.clear()
    assert "stale_lead" not in [c.name for c in checks.all_checks()]
