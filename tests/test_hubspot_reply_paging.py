"""first_reply on a contact with a long history: every page is read, up to a limit that is never read as "no reply"."""
from datetime import datetime, timezone

import pytest

from dexraflow.crm import hubspot
from dexraflow.crm.base import CRMError
from tests.conftest import NOW, ago
from tests.test_hubspot import AFTER, Response, crm

OLD, REPLY = "2026-01-05T09:00:00Z", "2026-11-24T10:30:00Z"


class LongHistory:
    """A made-up contact with `count` activities of one kind; the ones in `replies` came after the request."""

    def __init__(self, kind: str, count: int, replies: tuple[int, ...] = ()):
        self.headers, self.kind, self.count, self.replies, self.pages = {}, kind, count, replies, 0

    def request(self, method, url, **kw):
        if "/associations/" in url:
            if not url.endswith(self.kind):
                return Response(200, {"results": []})
            self.pages += 1
            size = min(kw["params"]["limit"], 500)                         # HubSpot: at most 500 a call
            start = int(kw["params"].get("after") or 0)
            end = min(start + size, self.count)
            more = {"paging": {"next": {"after": str(end)}}} if end < self.count else {}
            return Response(200, {"results": [{"toObjectId": i} for i in range(start, end)], **more})
        ids = [int(i["id"]) for i in kw["json"]["inputs"]]
        assert url.endswith(f"/objects/{self.kind}/batch/read") and len(ids) <= 100      # HubSpot: at most 100 a call
        return Response(200, {"results": [{"id": str(i), "properties": {
            "hs_timestamp": REPLY if i in self.replies else OLD, "hs_email_direction": "EMAIL"}} for i in ids]})


def connector(history):
    c, _ = crm()
    c._s = history
    return c


@pytest.mark.parametrize("kind", ["emails", "calls", "meetings"])
@pytest.mark.parametrize("position", [150, 1200])                   # past the first 100, and past the first page of 500
def test_a_reply_after_the_first_hundred_activities_is_found(kind, position):
    c = connector(LongHistory(kind, 1300, replies=(position,)))
    assert c.first_reply("55", AFTER) == {"at": datetime(2026, 11, 24, 10, 30, tzinfo=timezone.utc), "kind": kind[:-1]}


def test_no_reply_is_only_said_when_everything_was_read():
    assert connector(LongHistory("emails", 1300)).first_reply("55", AFTER) is None


def test_the_limit_is_an_error_and_not_no_reply():
    history = LongHistory("emails", 10**9)
    with pytest.raises(CRMError, match="more than 2,000 emails.*cannot tell whether anyone replied") as e:
        connector(history).first_reply("55", AFTER)
    assert history.pages == hubspot.ACTIVITY_PAGES and "55" not in str(e.value)       # bounded, and no record id in the message


def test_a_reply_found_before_the_limit_still_counts():
    assert connector(LongHistory("emails", 10**9, replies=(150,))).first_reply("55", AFTER)["kind"] == "email"


def test_a_run_skips_the_lead_instead_of_reminding_or_escalating(world):
    world.lead("busy@example.com", 200, owner="11")
    world.crm.first_reply = lambda contact_id, after: connector(LongHistory("emails", 10**9)).first_reply(contact_id, ago(200))
    report = world.run(NOW)
    assert report["acted"] == [] and world.crm.tasks == {} and world.crm.writes == []
    assert [i["name"] for i in report["skipped_items"]] == ["busy@example.com"]
    assert "cannot tell whether anyone replied" in report["skipped_items"][0]["reason"]
