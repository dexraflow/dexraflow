"""A connector says what it can do, and the engine skips what it cannot, saying so."""
from dexraflow.capabilities import ASSIGN_OWNER, CREATE_TASK, CRM_ALL, CRM_READS, READ_REPLIES, Connector, NotSupported
from dexraflow.crm.memory import MemoryCRM
from tests.conftest import OWNERS

import pytest


class ReadOnlyCRM(MemoryCRM):
    name = "read_only"
    capabilities = frozenset(CRM_READS) - {READ_REPLIES}

    def first_reply(self, contact_id, after):
        raise AssertionError("the engine asked for replies from a connector that cannot read them")


def test_a_connector_declares_what_it_can_do():
    assert MemoryCRM.supports(ASSIGN_OWNER, CREATE_TASK) and MemoryCRM.capabilities == CRM_ALL
    assert not ReadOnlyCRM.supports(ASSIGN_OWNER) and ReadOnlyCRM.missing(ASSIGN_OWNER, READ_REPLIES) == [ASSIGN_OWNER, READ_REPLIES]
    assert Connector.status == "experimental"            # nothing is trusted until someone says so


def test_checks_a_connector_cannot_support_are_skipped_and_named(world):
    world.crm = ReadOnlyCRM(OWNERS, account_id="acct")
    world.lead("ada.example@example.com", 300)                       # no owner, no reply
    report = world.run()
    skipped = {s["check"]: s for s in report["skipped"]}
    assert len(skipped) == 4                                         # every check needs something it lacks
    assert all("read_only connector cannot" in s["reason"] for s in skipped.values())
    assert world.storage.list_actions() == [] and world.crm.writes == []


def test_a_full_connector_skips_nothing(world):
    world.lead("ada.example@example.com", 300)
    assert world.run()["skipped"] == []
    assert world.storage.list_actions()


def test_an_optional_write_that_is_not_implemented_says_so():
    from dexraflow.crm.base import CRM

    class Bare(CRM):
        name = "bare"
        def owners(self): return {}
        def contacts_created_between(self, since, until): return []
        def contact_by_email(self, email): return None
        def contact_by_id(self, contact_id): return None

    for call in (lambda c: c.set_owner("1", "2"), lambda c: c.create_contact({}), lambda c: c.create_task("1", "2", "s"),
                 lambda c: c.first_reply("1", None)):
        with pytest.raises(NotSupported):
            call(Bare())
