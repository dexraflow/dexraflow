"""Inbound webhook: secret, size limit, validation, and the same checks as a form lead."""
import io
import json
from datetime import timedelta

import pytest

from dexraflow import webhook
from dexraflow.engine import Context, Engine
from dexraflow.notify import ConsoleNotifier
from dexraflow.sources import get_sources
from tests.conftest import NOW

SECRET = "s3cret-for-tests-only"
GOOD = {"email": "Ada.Example@example.com", "name": "Ada Example", "source": "Typeform: demo",
        "submitted_at": "2026-11-24T11:40:00Z", "fields": {"company": "Example Co", "seats": 40}}


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv(webhook.SECRET_ENV, SECRET)


def post(storage, body=GOOD, secret_header=SECRET, now=NOW):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return webhook.accept(secret_header, raw, storage, "acct", now=now)


def test_rejected_without_the_shared_secret(world, monkeypatch):
    assert post(world.storage, secret_header=None)[0] == 401 and post(world.storage, secret_header="wrong")[0] == 401
    monkeypatch.delenv(webhook.SECRET_ENV)
    status, payload = post(world.storage)
    assert status == 503 and webhook.SECRET_ENV in payload["error"] and world.storage.list_leads() == []


def test_body_size_and_shape_are_checked(world):
    assert post(world.storage, b"x" * (webhook.MAX_BODY_BYTES + 1))[0] == 413
    assert post(world.storage, b"not json")[0] == 400 and post(world.storage, b"[1, 2]")[0] == 400


@pytest.mark.parametrize("change, expect", [
    ({"email": "not-an-email"}, "email"), ({"email": None}, "email"), ({"name": "x" * 201}, "name"), ({"source": ""}, "source"),
    ({"submitted_at": "yesterday"}, "submitted_at"), ({"submitted_at": "2026-11-25T12:00:00Z"}, "future"),
    ({"submitted_at": "2026-09-01T12:00:00Z"}, "30 days"), ({"fields": ["a"]}, "fields"), ({"fields": {"bad key!": "x"}}, "keys"),
    ({"fields": {"k": {"nested": 1}}}, "fields.k"), ({"fields": {"k": "x" * 501}}, "fields.k"),
    ({"fields": {f"k{i}": "v" for i in range(21)}}, "fields"), ({"owner_id": "7"}, "unknown field"),
])
def test_invalid_fields_are_rejected_with_a_reason(world, change, expect):
    status, payload = post(world.storage, {**GOOD, **change})
    assert status == 400 and expect in payload["error"] and world.storage.list_leads() == []


def test_valid_lead_is_stored_once_and_never_echoed(world):
    assert post(world.storage) == (202, {"status": "accepted"})
    lead = world.storage.get_lead("acct:ada.example@example.com")
    assert lead["origin"] == "webhook" and lead["source"] == "Typeform: demo" and lead["account_id"] == "acct"
    assert lead["fields"] == {"company": "Example Co", "seats": "40", "firstname": "Ada", "lastname": "Example"}
    assert post(world.storage)[0] == 200 and len(world.storage.list_leads()) == 1


def test_webhook_lead_goes_through_the_same_checks(world):
    post(world.storage, {**GOOD, "submitted_at": (NOW - timedelta(minutes=10)).isoformat()})
    engine = lambda: Engine(Context(world.crm, world.storage, ConsoleNotifier(world.said.append, prefix=""), world.rules),   # noqa: E731
                            get_sources(["webhook"]))
    assert engine().run(NOW)["acted"] == []                                   # inside 15 minutes: pending
    (row,) = engine().run(NOW + timedelta(minutes=6))["acted"]
    assert row["check_name"] == "form_no_contact" and row["after_value"]["properties"] == {
        "email": "ada.example@example.com", "firstname": "Ada", "lastname": "Example", "company": "Example Co"}
    assert [r["check_name"] for r in engine().run(NOW + timedelta(minutes=25))["acted"]] == ["no_owner"]
    later = engine().run(NOW + timedelta(minutes=125))["acted"]
    assert [r["check_name"] for r in later] == ["no_reply_remind", "no_reply_escalate"]
    kept = world.storage.get_lead(row["lead_key"])
    assert kept["origin"] == "webhook" and kept["fields"]["company"] == "Example Co"


def test_wsgi_app(world):
    app = webhook.make_wsgi_app(lambda: world.storage, "acct")

    def call(method="POST", path="/hooks/lead", body=b"", headers=None):
        seen = {}
        environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body), **(headers or {})}
        out = b"".join(app(environ, lambda status, hdrs: seen.update(status=status)))
        return int(seen["status"].split()[0]), json.loads(out)
    raw = json.dumps({"email": "cy@example.com"}).encode()
    auth = {"HTTP_X_DEXRAFLOW_SECRET": SECRET}
    assert call(path="/other")[0] == 404 and call(method="GET")[0] == 405 and call(body=raw)[0] == 401
    assert call(body=b"x" * 20000, headers=auth)[0] == 413 and call(body=raw, headers=auth) == (202, {"status": "accepted"})
