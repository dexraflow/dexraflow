"""The Pipedrive connector beyond the contract: who counts as nobody, what counts as a reply,
several persons with one address, and what it does with a refusal. Made-up data only."""
import time
from datetime import datetime, timezone

import pytest

from dexraflow.crm import CRMError, get_crm
from dexraflow.crm.pipedrive import PipedriveCRM
from dexraflow.errors import code_of
from dexraflow.testing import FakeHTTP

AFTER = datetime(2026, 11, 24, 10, 0, 0, 500000, tzinfo=timezone.utc)
TOKEN = "made-up-token"


def answer(data, status=200, headers=None, **additional):
    return {"response": {"status": status, "headers": headers,
                         "json": {"success": status < 400, "data": data, "additional_data": additional}}}


def crm(*exchanges, **settings):
    http = FakeHTTP(list(exchanges))
    return PipedriveCRM(TOKEN, settings.pop("domain", "example-company"), session=http, **settings), http


def at(clock):
    return f"2026-11-24T{clock}Z"


def activity(kind, done_at, **more):
    return {"type": kind, "done": True, "marked_as_done_time": done_at, "add_time": at("08:00:00"), **more}


def mail(clock, sent=1, person=None, **more):
    return {"object": "mailMessage", "data": {"from": [{"linked_person_id": person}], "sent_flag": sent, "draft_flag": 0,
                                              "message_time": at(clock), **more}}


def mails(*rows, more=False):
    return answer(list(rows), pagination={"more_items_in_collection": more})


def reply(activities, *mail_pages):
    c, http = crm(answer(activities), *(mail_pages or [mails()]))
    found = c.first_reply("201", AFTER)
    http.assert_done()
    return found and (found["kind"], found["at"].strftime("%H:%M")), c, http


def test_a_person_owned_by_a_user_who_stands_for_nobody_has_no_owner():
    person = {"id": 201, "add_time": at("10:00:00"), "owner_id": 900}
    assert crm(answer(person))[0].contact_by_id("201")["owner_id"] == "900"
    assert crm(answer(person), unassigned=["900"])[0].contact_by_id("201")["owner_id"] is None


@pytest.mark.parametrize("activities, expected", [
    ([activity("meeting", at("10:30:00")), activity("email", at("10:20:00"))], ("email", "10:20")),
    ([activity("call", None, add_time=at("10:10:00"))], ("call", "10:10")),     # done, without the time it was
    ([activity("call", at("09:59:00"))], None),                                 # done before the request, edited later
    ([activity("lunch", at("10:20:00")), activity("task", at("10:20:00"))], None),
    ([activity("call", None, done=False, add_time=at("10:10:00"))], None),
    ([activity("call", at("10:20:00"), is_deleted=True)], None),
])
def test_which_activities_are_a_reply(activities, expected):
    assert reply(activities)[0] == expected


def test_which_emails_are_a_reply():
    assert reply([], mails(mail("10:05:00", sent=0), mail("10:06:00", person=201), mail("10:07:00", draft_flag=1), mail("09:00:00"),
                           mail("10:30:00", person=555)))[0] == ("email", "10:30")


def test_emails_are_read_page_by_page_and_the_earliest_wins():
    found, _, http = reply([], mails(mail("12:00:00"), mail("11:00:00"), more=True), mails(mail("10:30:00")))
    assert found == ("email", "10:30") and [c["params"].get("start") for c in http.calls[1:]] == [0, 2]


def test_without_permission_to_read_emails_activities_still_count_and_the_gap_is_named():
    found, c, _ = reply([activity("call", at("10:20:00"))], answer(None, status=403))
    assert found == ("call", "10:20") and c.scope_gaps == {"mail:read"}


def test_another_failure_to_read_emails_is_an_error_and_not_a_missing_reply():
    c, _ = crm(answer([]), answer(None, status=404))
    with pytest.raises(CRMError):
        c.first_reply("201", AFTER)


def search(*persons):
    return answer({"items": [{"item": {"id": i, "emails": list(emails)}} for i, *emails in persons]})


def test_of_several_persons_with_one_address_the_oldest_is_taken():
    person = {"id": 201, "add_time": at("10:00:00"), "emails": [{"value": "private@example.com", "primary": False},
                                                               {"value": "Work@example.com", "primary": True}]}
    c, http = crm(search((305, "private@example.com"), (201, "Work@example.com", "private@example.com"), (100, "other@example.com")),
                  answer(person))
    found = c.contact_by_email(" Private@Example.com ")
    assert found["id"] == "201" and found["email"] == "work@example.com" and http.calls[-1]["url"].endswith("/persons/201")


def test_an_address_longer_than_a_search_term_is_still_found():
    email = "a" * 60 + "@" + "b" * 50 + ".example.com"
    c, http = crm(search((7, email[:100] + ".example.org"), (9, email)), answer({"id": 9, "add_time": at("10:00:00")}))
    assert c.contact_by_email(email)["id"] == "9"
    assert http.calls[0]["params"]["term"] == email[:100] and http.calls[0]["params"]["exact_match"] == "false"


def test_a_deleted_person_does_not_exist():
    assert crm(answer({"id": 201, "is_deleted": True}))[0].contact_by_id("201") is None
    assert crm(answer(None, status=404))[0].contact_by_id("201") is None


@pytest.mark.parametrize("status, code", [(401, "DX201"), (403, "DX301"), (302, "DX102"), (400, "DX601"), (429, "DX401"), (503, "DX501")])
def test_a_refusal_is_an_error_that_names_neither_the_token_nor_the_address(status, code, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    c, _ = crm(*[answer(None, status=status)] * 4)
    with pytest.raises(CRMError) as e:
        c.contact_by_email("ada.example@example.com")
    assert code_of(e.value) == code and TOKEN not in str(e.value) and "ada.example" not in str(e.value)


def test_it_waits_as_long_as_pipedrive_asks(monkeypatch):
    waits = []
    monkeypatch.setattr(time, "sleep", waits.append)
    c, _ = crm(answer(None, status=429, headers={"x-ratelimit-reset": "2"}), answer([]))
    assert c.owners() == {} and waits == [2.0]


def test_the_settings(monkeypatch):
    for name, value in (("API_TOKEN", TOKEN), ("COMPANY_DOMAIN", "https://Example-Company.pipedrive.com/"), ("UNASSIGNED_USER_IDS", "900, 901")):
        monkeypatch.setenv(f"PIPEDRIVE_{name}", value)
    c = get_crm("pipedrive")
    assert c.account_id == "example-company" and c.record_url("201") == "https://example-company.pipedrive.com/person/201"
    assert c._unassigned == {"900", "901"}


@pytest.mark.parametrize("name, value", [("API_TOKEN", ""), ("COMPANY_DOMAIN", ""), ("COMPANY_DOMAIN", "example.com/#"),
                                         ("COMPANY_DOMAIN", "https://example.com"), ("UNASSIGNED_USER_IDS", "Riley")])
def test_a_wrong_setting_is_refused_before_any_request(monkeypatch, name, value):
    monkeypatch.setenv("PIPEDRIVE_API_TOKEN", TOKEN)
    monkeypatch.setenv("PIPEDRIVE_COMPANY_DOMAIN", "example-company")
    monkeypatch.setenv(f"PIPEDRIVE_{name}", value)
    with pytest.raises(CRMError) as e:
        get_crm("pipedrive")
    assert code_of(e.value) == "DX102" and f"PIPEDRIVE_{name}" in str(e.value)
