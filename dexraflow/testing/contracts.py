"""One reusable test suite per connector type. Any connector must pass its suite.

Use a suite by subclassing it in a test file, pointing it at a folder of fixtures and
telling it how to build your connector on the fake HTTP layer:

    from dexraflow.testing import CRMContract

    class TestMyCRM(CRMContract):
        fixtures = Path(__file__).parent / "fixtures" / "mycrm"

        def make_connector(self, http, writes_on):
            return MyCRM(token=self.CREDENTIAL, account_id="12345", session=http,
                         allowed_writes={"12345"} if writes_on else set())

`dexraflow connector new` writes this file for you. The fixtures are yours to write, from the
vendor's API reference, with made-up data. The suites cover paging, rate limits and retries,
wrong or expired credentials, empty results, missing fields, time zones, and that every
write is refused unless writes are switched on.

Passing these tests shows a connector keeps Dexraflow's contract against the fixtures. It
does not prove the connector is correct against the real service.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from ..capabilities import (ASSIGN_OWNER, CHOOSE_RECIPIENT, CREATE_CONTACT, CREATE_TASK, CRM_ALL, CRM_READS, READ_REPLIES,
                            READ_SUBMISSIONS, RICH_MESSAGES, SEND_MESSAGE, STATUSES, ConnectorError, NotSupported)
from ..crm.base import CRM, WriteRefused
from ..notify.base import Notifier
from ..sources.base import LeadSource
from .fake_http import FakeHTTP

CONTACT_KEYS = {"id", "email", "created_at", "owner_id", "owner_assigned_at", "first_name", "last_name"}
CARD = {"title": "Owner assigned", "sentence": "A lead had no owner after 30 minutes.", "facts": [("Lead", "ada.example@example.com")],
        "next_step": "To undo: dexraflow undo 1", "footer": "Dexraflow action 1", "colour": "fixed"}


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _utc(d: datetime) -> str:
    return d.astimezone(timezone.utc).isoformat()


class _Contract:
    fixtures: Path
    CREDENTIAL = "contract-test-credential-do-not-log"     # a fake secret: it must never show up in output

    @pytest.fixture(autouse=True)
    def _offline_and_fast(self, monkeypatch, caplog):
        """No waiting on retries, and a real network call fails the test."""
        import requests
        monkeypatch.setattr(time, "sleep", lambda seconds: None)

        def blocked(*a: Any, **k: Any) -> None:
            raise AssertionError("a contract test tried to make a real network call; use the `http` it was given")
        monkeypatch.setattr(requests.Session, "request", blocked)
        for verb in ("get", "post", "put", "patch", "delete", "request"):
            monkeypatch.setattr(requests, verb, blocked)
        caplog.set_level(logging.DEBUG)
        self._caplog = caplog

    def play(self, name: str) -> tuple[FakeHTTP, dict]:
        return FakeHTTP.from_fixture(self.fixtures, name)

    def no_secret_in(self, *texts: str) -> None:
        for text in (*texts, self._caplog.text):
            assert self.CREDENTIAL not in text, "the credential was printed or logged"

    def check_declaration(self, obj: Any, known: frozenset) -> None:
        assert obj.name and obj.name == obj.name.lower() and " " not in obj.name, "name must be a short lower-case word"
        assert obj.status in STATUSES, f"status must be one of {STATUSES}"
        unknown = set(obj.capabilities) - set(known)
        assert not unknown, f"unknown capabilities: {sorted(unknown)}"
        assert isinstance(obj.env_vars, tuple), "env_vars must be a tuple of environment variable names"


class CRMContract(_Contract):
    """The contract every CRM connector must keep."""

    def make_connector(self, http: FakeHTTP, writes_on: bool) -> CRM:
        raise NotImplementedError("return your connector, built on `http`, with writes on or off")

    # fixtures: owners, contacts_paged, contacts_empty, contacts_missing_fields, contact_by_email,
    # contact_not_found, contact_by_id, rate_limited, bad_credentials; with read_replies: replies,
    # replies_none; per declared write: set_owner, create_contact, create_task

    def test_declares_name_status_and_capabilities(self):
        """It declares its name, status, capabilities and environment variables."""
        c = self.make_connector(FakeHTTP(), writes_on=False)
        self.check_declaration(c, CRM_ALL)
        assert CRM_READS <= set(c.capabilities), "a CRM connector must read contacts and owners"
        assert isinstance(c, CRM) and c.account_id, "account_id must be set"

    def test_reads_owners(self):
        """It lists the sales reps as {id: display name}."""
        http, expect = self.play("owners")
        owners = self.make_connector(http, writes_on=False).owners()
        http.assert_done()
        assert owners == expect["owners"] and all(isinstance(k, str) and isinstance(v, str) for k, v in owners.items())

    def test_reads_every_page_of_contacts(self):
        """Paging: it follows every page of contacts, not only the first one."""
        http, expect = self.play("contacts_paged")
        contacts = self.make_connector(http, writes_on=False).contacts_created_between(_ts(expect["since"]), _ts(expect["until"]))
        http.assert_done()
        assert len(http.calls) >= 2, "the fixture must have at least two pages"
        assert [c["email"] for c in contacts] == expect["emails"]
        assert all(CONTACT_KEYS <= set(c) for c in contacts), f"every contact needs the keys {sorted(CONTACT_KEYS)}"

    def test_time_zones(self):
        """Time zones: every time it returns is timezone-aware and is the right instant."""
        http, expect = self.play("contacts_paged")
        contacts = self.make_connector(http, writes_on=False).contacts_created_between(_ts(expect["since"]), _ts(expect["until"]))
        assert all(c["created_at"].tzinfo is not None for c in contacts), "created_at must be timezone-aware"
        assert _utc(contacts[0]["created_at"]) == _utc(_ts(expect["first_created_at"]))

    def test_empty_result(self):
        """Empty results: no contacts is an empty list, not an error."""
        http, expect = self.play("contacts_empty")
        assert self.make_connector(http, writes_on=False).contacts_created_between(_ts(expect["since"]), _ts(expect["until"])) == []
        http.assert_done()

    def test_missing_fields(self):
        """Missing fields: a contact with no email or owner is returned with blanks, not dropped or raised on."""
        http, expect = self.play("contacts_missing_fields")
        contacts = self.make_connector(http, writes_on=False).contacts_created_between(_ts(expect["since"]), _ts(expect["until"]))
        assert [{"id": c["id"], "email": c["email"], "owner_id": c["owner_id"]} for c in contacts] == expect["contacts"]

    def test_finds_a_contact_by_email_and_by_id(self):
        """It finds one contact by email and by id, and returns None when there is none."""
        http, expect = self.play("contact_by_email")
        found = self.make_connector(http, writes_on=False).contact_by_email(expect["email"])
        assert found and found["id"] == expect["id"] and found["email"] == expect["email"].lower()
        http, expect = self.play("contact_by_id")
        assert self.make_connector(http, writes_on=False).contact_by_id(expect["id"])["email"] == expect["email"]
        http, _ = self.play("contact_not_found")
        assert self.make_connector(http, writes_on=False).contact_by_email("nobody@example.com") is None

    def test_reads_the_first_logged_reply(self):
        """Logged replies: it returns the first outbound email, call or meeting, or None."""
        if READ_REPLIES not in self.make_connector(FakeHTTP(), False).capabilities:
            with pytest.raises(NotSupported):
                self.make_connector(FakeHTTP(), False).first_reply("1", datetime.now(timezone.utc))
            return
        http, expect = self.play("replies")
        reply = self.make_connector(http, writes_on=False).first_reply(expect["contact_id"], _ts(expect["after"]))
        http.assert_done()
        assert reply and reply["kind"] == expect["kind"] and reply["at"].tzinfo is not None and _utc(reply["at"]) == _utc(_ts(expect["at"]))
        http, expect = self.play("replies_none")
        assert self.make_connector(http, writes_on=False).first_reply(expect["contact_id"], _ts(expect["after"])) is None

    def test_retries_when_rate_limited(self):
        """Rate limits: it retries after an HTTP 429 instead of failing at once."""
        http, expect = self.play("rate_limited")
        assert self.make_connector(http, writes_on=False).owners() == expect["owners"]
        http.assert_done()
        assert len(http.calls) >= 2, "the fixture must answer 429 first, then succeed"

    def test_wrong_or_expired_credentials(self):
        """Credentials: a rejected credential raises a clear error and is never printed."""
        http, _ = self.play("bad_credentials")
        with pytest.raises(ConnectorError) as e:
            self.make_connector(http, writes_on=False).owners()
        self.no_secret_in(str(e.value))

    @pytest.mark.parametrize("capability, scenario", [(ASSIGN_OWNER, "set_owner"), (CREATE_CONTACT, "create_contact"), (CREATE_TASK, "create_task")])
    def test_writes_are_refused_unless_switched_on(self, capability, scenario):
        """Writes: each write works when writes are on, and is refused, with no request made, when they are off."""
        def call(connector: CRM, args: dict) -> Any:
            if scenario == "set_owner":
                return connector.set_owner(args["contact_id"], args["owner_id"])
            if scenario == "create_contact":
                return connector.create_contact(args["properties"])
            return connector.create_task(args["contact_id"], args["owner_id"], args["subject"], args.get("body", ""))

        if capability not in self.make_connector(FakeHTTP(), False).capabilities:
            with pytest.raises(NotSupported):
                call(self.make_connector(FakeHTTP(), True), {"contact_id": "1", "owner_id": "2", "properties": {"email": "a@example.com"}, "subject": "x"})
            return
        http, expect = self.play(scenario)
        off = FakeHTTP(where=f"{scenario} with writes off")
        with pytest.raises(WriteRefused):
            call(self.make_connector(off, writes_on=False), expect["call"])
        assert off.calls == [], "with writes off, no request may be made at all"
        result = call(self.make_connector(http, writes_on=True), expect["call"])
        http.assert_done()
        if scenario == "create_contact":
            assert result["id"] == expect["id"] and result["email"] == expect["call"]["properties"]["email"].lower()
        elif scenario == "create_task":
            assert result == expect["id"]
        self.no_secret_in()


class LeadSourceContract(_Contract):
    """The contract every lead source must keep."""

    def make_source(self, http: FakeHTTP) -> tuple[LeadSource, Any]:
        raise NotImplementedError("return (your source, a ctx object it can use), built on `http`")

    # fixtures: submissions_paged, submissions_empty, submissions_missing_fields, rate_limited, bad_credentials

    def fetch(self, name: str) -> tuple[list[dict], FakeHTTP, dict]:
        http, expect = self.play(name)
        source, ctx = self.make_source(http)
        return source.fetch(_ts(expect["since"]), _ts(expect["until"]), ctx), http, expect

    def test_declares_name_status_and_capabilities(self):
        """It declares its name, status, capabilities and environment variables."""
        source, _ = self.make_source(FakeHTTP())
        self.check_declaration(source, frozenset({READ_SUBMISSIONS}))
        assert isinstance(source, LeadSource) and READ_SUBMISSIONS in source.capabilities

    def test_reads_every_page_inside_the_window(self):
        """Paging: it follows every page and returns only the submissions inside the time window."""
        subs, http, expect = self.fetch("submissions_paged")
        http.assert_done()
        assert len(http.calls) >= 2, "the fixture must have at least two pages"
        assert sorted(s["email"] for s in subs) == sorted(expect["emails"])
        assert all({"email", "submitted_at", "source", "values"} <= set(s) for s in subs)
        assert all(s["email"] == s["email"].lower() for s in subs), "emails must be lower case"

    def test_time_zones(self):
        """Time zones: every submission time is timezone-aware and is the right instant."""
        subs, _, expect = self.fetch("submissions_paged")
        assert all(s["submitted_at"].tzinfo is not None for s in subs), "submitted_at must be timezone-aware"
        by_email = {s["email"]: s for s in subs}
        assert _utc(by_email[expect["check_email"]]["submitted_at"]) == _utc(_ts(expect["check_submitted_at"]))

    def test_empty_result(self):
        """Empty results: no submissions is an empty list, not an error."""
        subs, http, _ = self.fetch("submissions_empty")
        http.assert_done()
        assert subs == []

    def test_missing_fields(self):
        """Missing fields: a row with no email is skipped, and the rest are still returned."""
        subs, _, expect = self.fetch("submissions_missing_fields")
        assert [s["email"] for s in subs] == expect["emails"]

    def test_retries_when_rate_limited(self):
        """Rate limits: it retries after an HTTP 429 instead of failing at once."""
        subs, http, expect = self.fetch("rate_limited")
        http.assert_done()
        assert len(http.calls) >= 2 and [s["email"] for s in subs] == expect["emails"]

    def test_wrong_or_expired_credentials(self):
        """Credentials: a rejected credential raises a clear error and is never printed."""
        http, expect = self.play("bad_credentials")
        source, ctx = self.make_source(http)
        with pytest.raises(ConnectorError) as e:
            source.fetch(_ts(expect["since"]), _ts(expect["until"]), ctx)
        self.no_secret_in(str(e.value))

    def test_never_writes(self):
        """Writes: a source only reads. Every request it makes is a read."""
        _, http, expect = self.fetch("submissions_paged")
        allowed = set(expect.get("read_methods", ["GET"]))
        assert {c["method"] for c in http.calls} <= allowed, f"a source may only use {sorted(allowed)}"


class NotifierContract(_Contract):
    """The contract every notifier must keep."""

    def make_notifier(self, http: FakeHTTP, configured: bool) -> Notifier:
        raise NotImplementedError("return your notifier built on `http`; with configured=False, as if no credential were set")

    # fixtures: send, rate_limited, bad_credentials, server_error; with rich_messages: send_card

    def test_declares_name_status_and_capabilities(self):
        """It declares its name, status, capabilities and environment variables."""
        n = self.make_notifier(FakeHTTP(), configured=True)
        self.check_declaration(n, frozenset({SEND_MESSAGE, RICH_MESSAGES, CHOOSE_RECIPIENT}))
        assert isinstance(n, Notifier) and SEND_MESSAGE in n.capabilities

    def test_sends_a_text_message(self):
        """It sends a plain text message and reports that it was accepted."""
        http, expect = self.play("send")
        assert self.make_notifier(http, configured=True).send(expect["text"]) is True
        http.assert_done()
        self.no_secret_in()

    def test_sends_a_structured_message(self):
        """Structured messages: with rich_messages it sends the card; without, the text alone still goes out."""
        n = self.make_notifier(FakeHTTP(), configured=True)
        http, expect = self.play("send_card" if RICH_MESSAGES in n.capabilities else "send")
        assert self.make_notifier(http, configured=True).send(expect["text"], CARD) is True
        http.assert_done()

    def test_not_configured_sends_nothing(self):
        """Empty settings: with no credential it returns False and makes no request."""
        http = FakeHTTP(where="not configured")
        assert self.make_notifier(http, configured=False).send("hello") is False
        assert http.calls == []

    @pytest.mark.parametrize("scenario", ["rate_limited", "bad_credentials", "server_error"])
    def test_failures_never_raise(self, scenario):
        """Rate limits, rejected credentials and outages: it returns True or False and never raises or prints the credential."""
        http, expect = self.play(scenario)
        result = self.make_notifier(http, configured=True).send(expect["text"])
        assert result is expect["returns"]
        self.no_secret_in()
