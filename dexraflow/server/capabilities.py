"""What the server can read and write at each service, for a program that asks. Slack is only for a server on one's own computer:
whether its terms allow a hosted service to read a customer's channels is not confirmed."""
from __future__ import annotations

from urllib.parse import urlsplit

HOSTED = ("n8n", "hubspot", "lemlist")
LOCAL = (*HOSTED, "slack")

RECOVERY = [
    {"service": "n8n", "reads": ["executions"], "writes": [], "hosted": True},
    {"service": "hubspot", "reads": ["contacts", "owners", "tasks"], "writes": ["update_contact", "assign_owner", "create_task"], "hosted": True},
    {"service": "lemlist", "reads": ["campaigns", "leads", "unsubscribes"], "writes": ["enroll_lead"], "hosted": True},
    {"service": "slack", "reads": ["channel_messages"], "writes": ["post_message"], "hosted": False},
]


def permitted(only: frozenset[str] | None, service: str, address: str) -> bool:
    """`only` is the list of a test server, such as {"hubspot:12345678", "n8n:n8n.example.com"}. None: no list, so a server for customers."""
    return only is None or f"{service}:{(urlsplit(address).hostname or '').rstrip('.') if service == 'n8n' else address}" in only
