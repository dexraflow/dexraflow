"""The HubSpot connector, with a fake HTTP session: write guard, scopes, reply detection."""
from datetime import datetime, timezone

import pytest

from dexraflow.crm import MissingScope, WriteRefused, connectors, get_crm
from dexraflow.crm.base import CRMError
from dexraflow.crm.hubspot import HubSpotCRM, scopes_from_error

AFTER = datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc)


class Response:
    def __init__(self, status=200, body=None):
        self.status_code, self._body, self.text = status, body if body is not None else {}, "x"

    def json(self):
        return self._body


class Session:
    def __init__(self, routes, portal="424242"):
        self.headers, self.routes, self.portal, self.calls = {}, routes, portal, []

    def request(self, method, url, **kw):
        self.calls.append((method, url.split("api.hubapi.com")[-1]))
        if "account-info" in url:
            return Response(200, {"portalId": int(self.portal)})
        for (m, part), reply in self.routes.items():
            if m == method and part in url:
                return reply
        return Response(404)


def crm(routes=None, allowed=("424242",), portal="424242"):
    s = Session(routes or {}, portal)
    return HubSpotCRM("token-for-tests", "424242", allowed_writes=set(allowed), session=s), s


def test_write_refused_when_the_portal_is_not_allowed():
    c, s = crm(allowed=())
    with pytest.raises(WriteRefused, match="ALLOWED_WRITE_PORTALS"):
        c.set_owner("1", "7")
    assert s.calls == []                                           # nothing was sent


def test_write_refused_when_the_token_belongs_to_another_portal():
    c, s = crm(portal="999")
    with pytest.raises(WriteRefused, match="another portal"):
        c.create_contact({"email": "ada@example.com"})
    assert [m for m, _ in s.calls] == ["GET"]


def test_allowed_write_goes_through_the_guard():
    c, s = crm({("PATCH", "/contacts/1"): Response(200, {"id": "1"})})
    c.set_owner("1", "7")
    assert ("PATCH", "/crm/v3/objects/contacts/1") in s.calls


def test_403_on_a_write_names_the_scope():
    body = {"category": "MISSING_SCOPES", "errors": [{"context": {"requiredGranularScopes": ["crm.objects.contacts.write", "other"]}}]}
    c, _ = crm({("POST", "/objects/tasks"): Response(403, body)})
    with pytest.raises(MissingScope) as e:
        c.create_task("1", "7", "Reply")
    assert e.value.scopes == ["crm.objects.contacts.write"]
    assert scopes_from_error({"message": "no"}, "set_owner") == ["crm.objects.contacts.write"]


def test_first_reply_reads_associations_and_ignores_inbound_email():
    routes = {
        ("GET", "/associations/emails"): Response(200, {"results": [{"toObjectId": 1}, {"toObjectId": 2}]}),
        ("POST", "/objects/emails/batch/read"): Response(200, {"results": [
            {"properties": {"hs_timestamp": "2026-11-24T10:05:00Z", "hs_email_direction": "INCOMING_EMAIL"}},
            {"properties": {"hs_timestamp": "2026-11-24T10:40:00Z", "hs_email_direction": "EMAIL"}}]}),
        ("GET", "/associations/calls"): Response(200, {"results": [{"toObjectId": 3}]}),
        ("POST", "/objects/calls/batch/read"): Response(200, {"results": [{"properties": {"hs_timestamp": "2026-11-24T10:20:00Z"}}]}),
        ("GET", "/associations/meetings"): Response(403, {"errors": [{"context": {"missingScopes": ["crm.objects.contacts.read"]}}]}),
    }
    c, _ = crm(routes)
    reply = c.first_reply("55", AFTER)
    assert reply == {"at": datetime(2026, 11, 24, 10, 20, tzinfo=timezone.utc), "kind": "call"}
    assert c.scope_gaps == {"crm.objects.contacts.read"}          # a missing read scope is noted, never fatal
    assert c.record_url("55") == "https://app.hubspot.com/contacts/424242/record/0-1/55"


def test_form_submissions_and_contacts_are_normalised():
    routes = {("GET", "/submissions/forms/form-1"): Response(200, {"results": [
        {"submittedAt": int(datetime(2026, 11, 25, 9, 0, tzinfo=timezone.utc).timestamp() * 1000), "values": [{"name": "email", "value": "Ada@Example.com"}, {"name": "company", "value": "Example Co"}]},
        {"submittedAt": 1000, "values": [{"name": "email", "value": "old@example.com"}]}]}),
        ("POST", "/contacts/search"): Response(200, {"results": [{"id": 9, "properties": {"email": "Ada@Example.com", "createdate": "2026-11-24T10:00:01Z", "hubspot_owner_id": ""}}]})}
    c, _ = crm(routes)
    subs = c.form_submissions("form-1", AFTER, datetime(2026, 11, 30, tzinfo=timezone.utc))
    assert [(s["email"], s["values"]["company"]) for s in subs] == [("ada@example.com", "Example Co")]
    contact = c.contact_by_email("ada@example.com")
    assert contact["id"] == "9" and contact["owner_id"] is None and contact["created_at"].tzinfo is not None


def test_connector_registry_and_missing_settings(monkeypatch):
    assert {"hubspot", "memory"} <= set(connectors())
    monkeypatch.delenv("HUBSPOT_ACCESS_TOKEN", raising=False)
    with pytest.raises(CRMError, match="dexraflow demo"):
        get_crm("hubspot")
    with pytest.raises(CRMError, match="unknown CRM"):
        get_crm("made-up-crm")
