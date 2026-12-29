"""One contact that asks under two of its addresses gets one reminder, not one per address."""
from datetime import timedelta

import pytest

from dexraflow.crm.base import CRMError

from conftest import NOW, ago


@pytest.fixture
def two(world):
    """Two requests, 70 and 65 minutes old, under two addresses of one contact that Riley owns."""
    world.rules["actions"]["escalate"] = "off"
    cid = world.lead("work@example.com", 70, owner="11")
    world.source.add("home@example.com", ago(65))
    by_primary = world.crm.contact_by_email
    world.crm.contact_by_email = lambda email: by_primary("work@example.com" if email == "home@example.com" else email)
    world.cid = cid
    return world


def reminders(world):
    return [r for r in world.storage.list_actions() if r["action"] == "remind_owner"]


def test_two_addresses_of_one_contact_get_one_reminder(two):
    report = two.run()
    assert {lead["contact_id"] for lead in report["leads"]} == {two.cid} and len(report["leads"]) == 2
    (row,) = reminders(two)
    assert row["status"] == "applied" and len(two.crm.tasks) == 1
    assert len([s for s in two.said if s.startswith("Reminder sent")]) == 1
    (other,) = [w for w in report["waiting"] if w["action"] == "remind_owner"]      # still shown as stuck, with the reminder's id
    assert other["id"] == row["id"] and {other["email"], row["email"]} == {"work@example.com", "home@example.com"}
    two.run(NOW + timedelta(hours=1))
    assert len(two.crm.tasks) == 1 and len(reminders(two)) == 1


def test_the_second_address_due_in_a_later_run_gets_no_reminder(two):
    two.run(ago(8))                                    # only the first request is past 60 minutes
    assert [r["email"] for r in reminders(two)] == ["work@example.com"]
    two.run()
    assert len(two.crm.tasks) == 1 and len(reminders(two)) == 1


def test_one_approval_for_two_addresses(two):
    two.rules["actions"]["remind_owner"] = "suggest"
    two.run()
    (row,) = reminders(two)
    assert row["status"] == "suggested" and two.crm.tasks == {}
    two.engine().apply(row["id"])
    two.run()
    assert len(two.crm.tasks) == 1 and len(reminders(two)) == 1


def test_an_undone_reminder_is_not_sent_again_for_the_other_address(two):
    two.run(ago(8))
    two.engine().undo(reminders(two)[0]["id"])
    two.run()
    assert two.crm.tasks == {} and len(reminders(two)) == 1


def test_a_new_request_after_the_first_was_answered_gets_its_own_reminder(two):
    two.run()
    two.crm.add_reply(two.cid, "email", NOW + timedelta(minutes=5))
    two.source.add("other@example.com", NOW + timedelta(hours=3))
    lookup = two.crm.contact_by_email
    two.crm.contact_by_email = lambda email: lookup("work@example.com" if email == "other@example.com" else email)
    two.run(NOW + timedelta(hours=5))
    assert len(two.crm.tasks) == 2 and reminders(two)[0]["email"] == "other@example.com"


def test_two_contacts_still_get_a_reminder_each(world):
    world.rules["actions"]["escalate"] = "off"
    world.lead("ada@example.com", 70, owner="11")
    world.lead("bo@example.com", 65, owner="11")
    world.run()
    assert len(world.crm.tasks) == 2


def test_a_failed_reminder_is_tried_again_once_not_per_address(two):
    create = two.crm.create_task

    def down(*args, **kwargs):
        raise CRMError("the CRM is down")
    two.crm.create_task = down
    two.run()
    assert [r["status"] for r in reminders(two)] == ["failed"]
    two.crm.create_task = create
    two.run()
    assert [r["status"] for r in reminders(two)] == ["applied"] and len(two.crm.tasks) == 1


def test_a_contact_with_the_same_id_in_another_account_is_not_the_same_contact(two):
    two.run(ago(8))
    two.storage.update_action(reminders(two)[0]["id"], account_id="another-account")
    two.run()
    assert len(two.crm.tasks) == 2
