"""The Calendly source beyond the contract: when the clock starts, cancelled and rescheduled
bookings, how many requests it makes, and how long it waits. Fixtures and made-up data only."""
import time
from datetime import datetime, timezone

import pytest

from dexraflow.errors import code_of
from dexraflow.sources import SourceError
from dexraflow.sources.calendly import API, Calendly
from dexraflow.testing import FakeHTTP

SINCE, UNTIL = datetime(2026, 11, 24, tzinfo=timezone.utc), datetime(2026, 11, 25, tzinfo=timezone.utc)
BEFORE, INSIDE, LATER, AFTER = (f"2026-11-{t}.000000Z" for t in ("20T09:00:00", "24T09:00:00", "24T18:00:00", "25T09:00:00"))


def answer(body, status=200, headers=None):
    return {"response": {"status": status, "json": body, "headers": headers}}


def rows(*items):
    return answer({"collection": list(items), "pagination": {"next_page_token": None}})


ME = answer({"resource": {"uri": f"{API}/users/USER1", "current_organization": f"{API}/organizations/ORG1"}})


def event(uuid, created_at, limit=1, total=1, **more):
    return {"uri": f"{API}/scheduled_events/{uuid}", "name": "Demo call", "created_at": created_at,
            "invitees_counter": {"limit": limit, "total": total}, **more}


def invitee(uuid, created_at, email="ada.example@example.com", **more):
    return {"uri": f"{API}/{uuid}", "email": email, "created_at": created_at, "old_invitee": None, "new_invitee": None, **more}


def fetch(*exchanges, **settings):
    http = FakeHTTP(list(exchanges))
    found = Calendly(token="made-up-token", session=http, **settings).fetch(SINCE, UNTIL, None)
    http.assert_done()
    return found, http


def test_a_rescheduled_booking_counts_once_from_the_first_booking():
    old = invitee("OLD", INSIDE, status="canceled", rescheduled=True, new_invitee=f"{API}/NEW")
    new = invitee("NEW", LATER, old_invitee=f"{API}/OLD")
    found, _ = fetch(ME, rows(event("EV1", INSIDE, status="canceled"), event("EV2", LATER)), rows(old), rows(new))
    assert [s["submitted_at"] for s in found] == [datetime(2026, 11, 24, 9, tzinfo=timezone.utc)]


def test_moving_an_older_booking_does_not_make_a_new_request():
    found, _ = fetch(ME, rows(event("EV2", LATER)), rows(invitee("NEW", LATER, old_invitee=f"{API}/OLD")))
    assert found == []


def test_a_cancelled_booking_is_still_a_request():
    found, _ = fetch(ME, rows(event("EV1", INSIDE, status="canceled")), rows(invitee("IN1", INSIDE, status="canceled", rescheduled=False)))
    assert [s["email"] for s in found] == ["ada.example@example.com"]


def test_only_events_that_can_hold_a_booking_of_the_period_are_opened():
    late = invitee("IN2", INSIDE, "blake.sample@example.com")
    found, http = fetch(ME, rows(event("ONE", BEFORE), event("GROUP", BEFORE, limit=5, total=2), event("NEXT", AFTER)), rows(late))
    assert [s["email"] for s in found] == ["blake.sample@example.com"]
    assert [c["url"] for c in http.calls[2:]] == [f"{API}/scheduled_events/GROUP/invitees"]


def test_it_waits_as_long_as_calendly_says(monkeypatch):
    slept = []
    monkeypatch.setattr(time, "sleep", slept.append)
    fetch(answer({}, 429, {"X-RateLimit-Reset": "42"}), ME, rows())
    assert slept == [42.0]


@pytest.mark.parametrize("scope, uri", [(None, "users/USER1"), ("organization", "organizations/ORG1")])
def test_the_scope_says_whose_bookings_are_read(monkeypatch, scope, uri):
    monkeypatch.delenv("CALENDLY_SCOPE", raising=False)
    _, http = fetch(ME, rows(), scope=scope)
    params = http.calls[1]["params"]
    assert params[scope or "user"] == f"{API}/{uri}" and len({"user", "organization"} & set(params)) == 1


def test_the_answers_and_the_name_are_kept_for_a_missing_contact():
    booked = invitee("IN1", INSIDE, name="Ada van Example", questions_and_answers=[{"question": "company", "answer": "Example Co", "position": 0},
                                                                                {"question": "email", "answer": "someone else"}])
    found, _ = fetch(ME, rows(event("EV1", INSIDE)), rows(booked))
    assert found[0]["source"] == "Calendly: Demo call"
    assert found[0]["values"] == {"company": "Example Co", "name": "Ada van Example", "firstname": "Ada", "lastname": "van Example",
                                  "email": "ada.example@example.com"}


@pytest.mark.parametrize("settings, code", [({"token": ""}, "DX102"), ({"scope": "team"}, "DX102")])
def test_a_wrong_setting_stops_before_any_request(settings, code):
    http = FakeHTTP()
    with pytest.raises(SourceError) as e:
        Calendly(**{"token": "made-up-token", "session": http, **settings}).fetch(SINCE, UNTIL, None)
    assert code_of(e.value) == code and http.calls == []


def test_a_missing_permission_names_the_scopes():
    with pytest.raises(SourceError, match="scheduled_events:read and users:read") as e:
        fetch(ME, answer({"title": "Insufficient scope"}, 403))
    assert code_of(e.value) == "DX301"


def test_a_paging_that_never_ends_is_stopped(monkeypatch):
    monkeypatch.setattr("dexraflow.sources.calendly.MAX_PAGES", 2)
    more = answer({"collection": [], "pagination": {"next_page_token": "again"}})
    with pytest.raises(SourceError, match="paging does not end"):
        fetch(ME, more, more)
