"""Salesforce behaviour the generic CRM contract does not cover. Made-up data only."""
from datetime import datetime, timezone

import pytest

from dexraflow.crm.base import CRMError, MissingScope, WriteRefused
from dexraflow.crm.salesforce import SalesforceCRM, sf_ts, soql_string
from dexraflow.testing.fake_http import FakeHTTP

Q = "/services/data/v62.0/query"
LEAD, USER, QUEUE = "00Q000000000201AAA", "005000000000101AAA", "00G000000000001AAA"
ORG = "00D000000000001AAA"


def crm(exchanges=(), writes_on=False, **kw):
    http = FakeHTTP(list(exchanges))
    return SalesforceCRM("test-token", ORG, allowed_writes={ORG} if writes_on else set(), session=http, **kw), http


def page(*records):
    return {"request": {"method": "GET", "url": Q}, "response": {"json": {"done": True, "totalSize": len(records), "records": list(records)}}}


def test_salesforce_times_with_a_four_digit_offset_are_read_on_python_3_10():
    assert sf_ts("2026-11-24T10:00:01.000+0000") == datetime(2026, 11, 24, 10, 0, 1, tzinfo=timezone.utc)
    assert sf_ts("2026-11-24T12:00:00.000+0200") == datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc)


def test_a_lead_in_a_queue_has_no_owner():
    c, _ = crm([page({"Id": LEAD, "Email": "ada.example@example.com", "LastName": "Example",
                      "CreatedDate": "2026-11-24T10:00:01.000+0000", "OwnerId": QUEUE})])
    assert c.contact_by_email("ada.example@example.com")["owner_id"] is None


def test_quotes_in_an_email_cannot_change_the_query():
    assert soql_string("o'brien@example.com") == "'o\\'brien@example.com'"
    assert soql_string("a\\' OR Id != '") == "'a\\\\\\' OR Id != \\''"
    c, http = crm([page()])
    c.contact_by_email("x' OR Email != 'y@example.com")
    assert "WHERE Email = 'x\\' OR Email != \\'y@example.com'" in http.calls[0]["params"]["q"]


def test_a_record_id_is_checked_before_it_reaches_a_query_or_a_path():
    c, http = crm()
    with pytest.raises(CRMError):
        c.first_reply("00Q' OR WhoId != '", datetime.now(timezone.utc))
    with pytest.raises(CRMError):
        c.contact_by_id("../User/005000000000101")
    assert http.calls == []


def test_contacts_mode_reads_the_contact_object():
    c, http = crm([page()], object_name="Contact")
    c.contacts_created_between(datetime(2026, 11, 24, tzinfo=timezone.utc), datetime(2026, 11, 25, tzinfo=timezone.utc))
    assert " FROM Contact WHERE " in http.calls[0]["params"]["q"]
    with pytest.raises(CRMError):
        SalesforceCRM("t", ORG, object_name="Opportunity", session=FakeHTTP())


def test_the_owner_cannot_be_cleared():
    c, http = crm(writes_on=True)
    with pytest.raises(CRMError, match="always have an owner"):
        c.set_owner(LEAD, None)
    assert http.calls == []


def test_a_token_from_another_org_is_refused_before_any_write():
    c, http = crm([page({"Id": "00D000000000999AAA"})], writes_on=True)
    with pytest.raises(WriteRefused, match="another org"):
        c.set_owner(LEAD, USER)
    assert [x["method"] for x in http.calls] == ["GET"]


def test_the_15_character_org_id_matches_the_18_character_one():
    c, http = crm([page({"Id": ORG}), {"request": {"method": "PATCH", "url": f"/sobjects/Lead/{LEAD}"}, "response": {"status": 204}}],
                  writes_on=True)
    c.account_id = ORG[:15]
    c._allowed = {ORG[:15]}
    c.set_owner(LEAD, USER)
    http.assert_done()


def test_a_missing_permission_on_a_write_names_it():
    denied = {"request": {"method": "PATCH", "url": f"/sobjects/Lead/{LEAD}"},
              "response": {"status": 403, "json": [{"message": "insufficient access rights on object id",
                                                    "errorCode": "INSUFFICIENT_ACCESS_OR_READONLY"}]}}
    c, _ = crm([page({"Id": ORG}), denied], writes_on=True)
    with pytest.raises(MissingScope) as e:
        c.set_owner(LEAD, USER)
    assert "Edit on Lead" in e.value.scopes


def test_a_used_up_api_limit_is_a_rate_limit_error():
    limited = {"request": {"method": "GET", "url": Q},
               "response": {"status": 403, "json": [{"message": "TotalRequests Limit exceeded.", "errorCode": "REQUEST_LIMIT_EXCEEDED"}]}}
    c, _ = crm([limited])
    with pytest.raises(CRMError) as e:
        c.owners()
    assert e.value.code == "DX401"


def test_an_open_reminder_task_is_not_a_reply():
    c, http = crm([page(), page()])
    assert c.first_reply(LEAD, datetime(2026, 11, 24, tzinfo=timezone.utc)) is None
    assert "TaskSubtype IN ('Email', 'Call')" in http.calls[0]["params"]["q"]


def test_record_links_point_at_lightning():
    c, _ = crm(instance_url="https://acme-example.my.salesforce.com")
    assert c.record_url(LEAD) == f"https://acme-example.lightning.force.com/lightning/r/Lead/{LEAD}/view"


def test_settings_are_required(monkeypatch):
    for name in ("SALESFORCE_ACCESS_TOKEN", "SALESFORCE_INSTANCE_URL", "SALESFORCE_ORG_ID"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(CRMError) as e:
        SalesforceCRM.from_env()
    assert e.value.code == "DX102"
    monkeypatch.setenv("SALESFORCE_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("SALESFORCE_ORG_ID", ORG)
    monkeypatch.setenv("SALESFORCE_INSTANCE_URL", "http://acme-example.my.salesforce.com")
    with pytest.raises(CRMError, match="https://"):
        SalesforceCRM.from_env()
