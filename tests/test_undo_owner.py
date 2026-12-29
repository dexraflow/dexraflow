"""Undo for owner changes: only while the owner is still the one Dexraflow set."""
import pytest

from dexraflow.engine import ActionError


def assigned(world):
    """One request with no owner: a run gives it to Riley (11)."""
    cid = world.lead("stuck@example.com", 45)
    (row,) = world.run()["acted"]
    assert row["action"] == "assign_owner" and world.crm.contacts[cid]["owner_id"] == "11"
    return row, cid


def escalated(world):
    """One request Riley (11) left without a reply: a run reassigns it to Sam (22)."""
    cid = world.lead("ignored@example.com", 130, owner="11")
    row = world.run()["acted"][1]
    assert row["action"] == "escalate" and world.crm.contacts[cid]["owner_id"] == "22"
    return row, cid


@pytest.mark.parametrize("acted", [assigned, escalated])
@pytest.mark.parametrize("now, name", [("33", "Jo Placeholder"), (None, "nobody")])
def test_undo_keeps_an_owner_a_person_chose_since(world, acted, now, name):
    row, cid = acted(world)
    world.crm.contacts[cid]["owner_id"] = now                      # a person changed (or cleared) the owner in the CRM
    writes, said = list(world.crm.writes), len(world.said)
    with pytest.raises(ActionError, match=f"the owner was changed since.*now belongs to {name}.*left as it is"):
        world.engine().undo(row["id"])
    assert world.crm.contacts[cid]["owner_id"] == now and world.crm.writes == writes
    assert world.storage.get_action(row["id"])["status"] == "applied" and len(world.said) == said


@pytest.mark.parametrize("acted, before", [(assigned, None), (escalated, "11")])
def test_undo_still_puts_the_earlier_owner_back_when_nobody_changed_it(world, acted, before):
    row, cid = acted(world)
    assert world.engine().undo(row["id"])["status"] == "undone" and world.crm.contacts[cid]["owner_id"] == before


@pytest.mark.parametrize("acted", [assigned, escalated])
def test_undo_says_so_when_the_contact_is_gone(world, acted):
    row, cid = acted(world)
    del world.crm.contacts[cid]
    with pytest.raises(ActionError, match="the contact no longer exists"):
        world.engine().undo(row["id"])
    assert world.storage.get_action(row["id"])["status"] == "applied"
