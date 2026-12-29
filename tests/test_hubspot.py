"""The HubSpot connector, with a fake HTTP session: write guard, scopes, reply detection."""
from datetime import datetime, timezone

import pytest

from dexraflow.crm import MissingScope, WriteRefused, connectors, get_crm
from dexraflow.crm.base import CRMError
from dexraflow.crm.hubspot import HubSpotCRM, scopes_from_error
from dexraflow.testing.fake_http import FakeHTTP

from conftest import NOW, ago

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


# -- a lead under one of a contact's additional email addresses ---------------
def person(cid, email, others="", created="2026-11-01T10:00:00Z", owner="11"):
    return {"id": cid, "properties": {"email": email, "hs_additional_emails": others or None, "createdate": created, "hubspot_owner_id": owner}}


class SearchPortal:
    """Contacts HubSpot can search: a contact matches when every filter of one group holds."""

    def __init__(self, *people):
        self.headers, self.people, self.calls = {}, list(people), []

    @staticmethod
    def holds(p, f):
        value = p["properties"].get(f["propertyName"]) or ""
        if f["operator"] == "EQ":
            return f["value"].lower() in value.lower().split(";")
        at = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000
        return at >= int(f["value"]) if f["operator"] == "GTE" else at <= int(f["value"])

    def request(self, method, url, **kw):
        path, body = url.split("api.hubapi.com")[-1], kw.get("json") or {}
        self.calls.append((method, path))
        if path == "/account-info/v3/details":
            return Response(200, {"portalId": 424242})
        if path == "/crm/v3/owners":
            return Response(200, {"results": []})
        if path == "/crm/v3/objects/contacts/search":
            found = [p for p in self.people if any(all(self.holds(p, f) for f in g["filters"]) for g in body["filterGroups"])]
            return Response(200, {"results": sorted(found, key=lambda p: p["properties"]["createdate"])})
        if method == "POST" and path == "/crm/v3/objects/contacts":
            self.people.append(person("999", body["properties"]["email"], created=NOW.isoformat(), owner=None))
            return Response(201, self.people[-1])
        return Response(200, {"results": []})                      # no logged emails, calls or meetings

    def crm(self):
        return HubSpotCRM("token-for-tests", "424242", allowed_writes={"424242"}, session=self)

    @property
    def created(self):
        return ("POST", "/crm/v3/objects/contacts") in self.calls


@pytest.mark.parametrize("dry_run", [True, False])          # `dexraflow check` is a dry run
def test_a_lead_under_an_additional_address_has_a_contact(world, dry_run):
    portal = SearchPortal(person("7", "work@example.com", "old@example.com;home@example.com"))
    world.crm = portal.crm()
    world.source.add("Home@Example.com", ago(30))                  # past the 15 minutes a form fill may take
    world.source.add("missing@example.com", ago(30))
    report = world.run(dry_run=dry_run)
    assert {lead["email"]: lead["contact_id"] for lead in report["leads"]}["home@example.com"] == "7"
    no_contact = [r["email"] for r in report["would"] + report["acted"] if r["action"] == "create_contact"]
    assert no_contact == ["missing@example.com"] and report["skipped_items"] == []       # really missing: still reported
    assert portal.created is not dry_run


def test_an_approved_creation_finds_the_additional_address_first(world):
    portal = SearchPortal()
    world.crm = portal.crm()
    world.rules["actions"]["create_contact"] = "suggest"
    world.source.add("home@example.com", ago(30))
    row = world.run()["acted"][0]
    assert (row["action"], row["status"]) == ("create_contact", "suggested")
    portal.people.append(person("7", "work@example.com", "home@example.com"))       # added while it waited for approval
    row = world.engine().apply(row["id"])
    assert (row["status"], row["contact_id"]) == ("skipped", "7") and not portal.created


def test_a_primary_address_is_preferred_and_one_search_is_enough():
    portal = SearchPortal(person("1", "work@example.com", "ada@example.com"), person("2", "ada@example.com", created="2026-11-20T10:00:00Z"))
    assert portal.crm().contact_by_email(" Ada@Example.com ")["id"] == "2"           # the older one only has it as an additional one
    assert portal.crm().contact_by_email("nobody@example.com") is None
    assert portal.calls == [("POST", "/crm/v3/objects/contacts/search")] * 2         # one each, found or not


def test_a_contact_found_without_the_address_on_it_is_not_taken():
    answer = {"response": {"json": {"results": [person("1", "someone@example.com", "someone-else@example.com")]}}}
    c = HubSpotCRM("token-for-tests", "424242", allowed_writes=set(), session=FakeHTTP([answer]))
    assert c.contact_by_email("else@example.com") is None


def test_connector_registry_and_missing_settings(monkeypatch):
    assert {"hubspot", "memory"} <= set(connectors())
    monkeypatch.delenv("HUBSPOT_ACCESS_TOKEN", raising=False)
    with pytest.raises(CRMError, match="dexraflow demo"):
        get_crm("hubspot")
    with pytest.raises(CRMError, match="unknown CRM"):
        get_crm("made-up-crm")
