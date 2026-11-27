"""What every connector declares about itself.

A connector is a class that talks to one outside tool. There are three kinds: a CRM
connector, a lead source and a notifier. Each declares:

  name          how it is selected, e.g. "hubspot"
  status        "official" (maintained here), "community" (contributed and reviewed) or
                "experimental" (not yet confirmed against the real service)
  capabilities  what it can do, from the constants below
  env_vars      the environment variables it reads, for the docs

The engine reads `capabilities` and skips any check or action a connector cannot support,
and says so, instead of failing half way.
"""
from __future__ import annotations

# CRM
READ_CONTACTS = "read_contacts"      # find contacts by time window, email and id
READ_OWNERS = "read_owners"          # list the sales reps
READ_REPLIES = "read_replies"        # find the first logged email, call or meeting on a contact
CREATE_CONTACT = "create_contact"    # write
ASSIGN_OWNER = "assign_owner"        # write
CREATE_TASK = "create_task"          # write
CRM_READS = frozenset({READ_CONTACTS, READ_OWNERS})          # every CRM connector must have these
CRM_WRITES = frozenset({CREATE_CONTACT, ASSIGN_OWNER, CREATE_TASK})
CRM_ALL = CRM_READS | {READ_REPLIES} | CRM_WRITES

# lead source
READ_SUBMISSIONS = "read_submissions"

# notifier
SEND_MESSAGE = "send_message"
RICH_MESSAGES = "rich_messages"          # can show a structured card, not only text
CHOOSE_RECIPIENT = "choose_recipient"    # can send to a named person or channel

STATUSES = ("official", "community", "experimental")
IN_WORDS = {READ_CONTACTS: "read contacts", READ_OWNERS: "read owners", READ_REPLIES: "read logged replies",
            CREATE_CONTACT: "create contacts", ASSIGN_OWNER: "assign owners", CREATE_TASK: "create tasks",
            READ_SUBMISSIONS: "read submissions", SEND_MESSAGE: "send messages", RICH_MESSAGES: "send structured messages",
            CHOOSE_RECIPIENT: "choose who gets a message"}


class ConnectorError(RuntimeError):
    """Something went wrong talking to the outside tool (network, credentials, bad answer)."""


class NotSupported(ConnectorError):
    """The connector does not have this capability. The engine checks `supports()` first,
    so this is only raised when a method is called directly."""


class Connector:
    name = ""
    status = "experimental"
    capabilities: frozenset[str] = frozenset()
    env_vars: tuple[str, ...] = ()

    @classmethod
    def supports(cls, *capabilities: str) -> bool:
        return all(c in cls.capabilities for c in capabilities)

    @classmethod
    def missing(cls, *capabilities: str) -> list[str]:
        return [c for c in capabilities if c not in cls.capabilities]
