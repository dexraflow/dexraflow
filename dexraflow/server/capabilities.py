"""What the server can read and write at each service, for a program that asks. Slack is only for a server on one's own computer:
whether its terms allow a hosted service to read a customer's channels is not confirmed."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from .egress import public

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


def account_of(service: str, address: str) -> str:
    """What can belong to one customer only: for n8n its server, whatever the rest of the address says, and for the others the number of the account. "" when it is no address of that service."""
    if service != "n8n":
        return address if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", address) else ""
    try:
        parts = urlsplit(address)
        host, port = (parts.hostname or "").rstrip("."), parts.port
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or "@" in parts.netloc or not re.fullmatch(r"[a-z0-9.-]{1,253}|[0-9a-f:]{2,45}", host) or re.search(r"[^!-~]|[%\\#]|/\.", address):
        return ""
    return host if port in (None, 443) else f"{host}:{port}"


def for_others(service: str, address: str) -> bool:
    """May a server for others talk to it? n8n only over https, at the usual port, and not on this computer or in its own network. Not with an IPv6
    number either: the way out does not read those. Where the name leads to is looked at when the connection is made (`egress.py`)."""
    account = account_of(service, address)
    if service != "n8n" or not account:
        return bool(account)
    host = (urlsplit(address).hostname or "").rstrip(".")
    if urlsplit(address).scheme != "https" or account != host or ":" in host or host.rsplit(".", 1)[-1] in ("localhost", "local", "internal"):
        return False
    return public(host) if re.fullmatch(r"[0-9.]+|0x.*", host) else True
