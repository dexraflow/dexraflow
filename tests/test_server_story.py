"""One recovery, seen from every side. A program asks for it with the SDK, a person approves it at the terminal, the worker applies it. After each step the
rows in PostgreSQL, the ledger that the worker reads, the SDK, the console and the command line say the same, and the audit log and the history name it."""
import re
from datetime import timedelta

import pytest

pytest.importorskip("test_server_contract")
from batch_world import lead  # noqa: E402
from playwright.sync_api import expect  # noqa: E402
from test_server_contract import Listening, browser, everybody, pytestmark, ready, terminal, w  # noqa: E402, F401
from test_server_journey import Elsewhere, Tab  # noqa: E402

from dexraflow import client as sdk  # noqa: E402
from dexraflow.recovery import cli  # noqa: E402
from dexraflow.recovery.model import digest  # noqa: E402
from dexraflow.testing.recovery_sim import BEFORE, Fault  # noqa: E402


class All:
    """Somebody who looks everywhere."""

    def __init__(self, w, browser):
        self.w, self.c = w, ready(w)
        self.kim = everybody(w, self.c)
        Elsewhere.people = [("Kim Placeholder", self.kim.subject)]
        self.key = w.admin.add_key(self.c.tenant, self.c.operator.id, "a program", ["viewer", "operator"])
        self.t = Tab(browser, w)
        self.t.open()
        self.t.sign_in("Kim Placeholder")
        self.words = self.t.page.evaluate("Object.fromEntries(Object.entries(STANDS).map(([k, v]) => [v[0], k]))")

    def dx(self, who=None):
        return sdk.Dexraflow(self.w.here, token=who.token() if who else self.key, session=Listening(self.w))

    def same(self, target, *stands):
        """How each plan stands, in the order of the leads, the same in all of them. Gives the digests."""
        w, c, batch = self.w, self.c, target.startswith("RB")
        rows = w.pg.sql("select id, status, digest from recovery_plans where tenant = %s order by id", (c.tenant,))
        led = {f"RP-{p['id']}": (p["status"], p["digest"]) for p in c.ledger().plans()}
        assert led == {f"RP-{n}": (status, code) for n, status, code in rows}
        dx = self.dx()
        said = dx.recovery.batch(target) if batch else dx.recovery.get(target)
        plans = said.plans if batch else [said]
        assert [x.status for x in plans] == list(stands) and {x.id: (x.status, x.code) for x in plans} == {x.id: led[x.id] for x in plans}
        waiting = [[int(x.id[3:]), x.code] for x in plans if x.status == "awaiting_approval"]
        code = digest([int(target[3:]), waiting]) if batch else plans[0].code

        main = self.t.go("recovery/" + target)
        shown = {x.get_attribute("id"): x.locator("h3 .badge").first.inner_text() for x in main.locator("article[id^=RP-]").all()} if batch else {target: main.locator(".badge").first.inner_text()}
        assert {k: self.words[v] for k, v in shown.items()} == {x.id: x.status for x in plans}
        page = main.inner_text()

        end, text = terminal(w, self.kim, target, "no")
        typed = {f"RP-{n}": state for n, state in re.findall(r"^RP-(\d+)  .*: (.*)$", text, re.M)} if batch else {}
        assert typed == ({x.id: cli.STANDS_AT[x.status] for x in plans} if batch else {})
        if waiting:
            assert end == 1 and "Not approved. Nothing changed." in text and code[:12] in text and code[:12] in page and (not batch or said.code == code)
            assert {x.id for x in plans if x.status == "awaiting_approval"} == set(re.findall(r"^  (RP-\d+)  HubSpot contact", text, re.M))
            for before, after in re.findall(r"^  \w+: (.*) -> (\".*\")$", text, re.M):            # the very values
                assert after.strip('"') in page
        else:
            assert end.reason == "not_waiting" and code[:12] not in page
        return {x.id: x.code for x in plans}

    def noted(self, target):
        """(who, what) about it in the audit log, oldest first, the same in the database, by the SDK and on the screen."""
        rows = [(who, what) for who, what in self.w.pg.sql("select who, what from audit_log where tenant = %s and about = %s order by id", (self.c.tenant, target))]
        assert [(x["who"], x["what"]) for x in self.dx(self.c.admin).audit() if x["about"] == target][::-1] == rows
        seen = [[td.inner_text() for td in tr.locator("td").all()] for tr in self.t.go("audit").locator("tbody tr").all()]
        assert [(x[1], x[2].replace(" ", "_")) for x in seen if x[3] == target][::-1] == rows
        return rows

    def happened(self, target):
        """What the history of recovery says, the same in the database and by the SDK."""
        plans = [x["id"] for x in self.dx().recovery.batch(target).raw["plans"]] if target.startswith("RB") else [target]
        said = list(self.dx().recovery.history(target))
        rows = self.w.pg.sql("select event, plan_id from recovery_events where tenant = %s and plan_id = any(%s)", (self.c.tenant, [int(x[3:]) for x in plans]))
        assert sorted((x["event"], x["plan"]) for x in said if x.get("plan")) == sorted(rows)
        return {x["event"] for x in said}


@pytest.fixture
def a(w, browser):  # noqa: F811
    seen = All(w, browser)
    yield seen
    seen.t.good()
    seen.t.context.close()


def test_one_plan_from_the_sdk_to_the_ledger(a):
    w, c = a.w, a.c
    c.gtm.batch(1, fails=(1,), leads=[lead(1)])
    job = a.dx().recovery.plan(c.policy, "7001")
    w.work()
    target = job.wait(10).approve_with
    before = a.same(target, "awaiting_approval")
    assert target.startswith("RP-") and terminal(w, a.kim, target)[0] == 0
    assert a.same(target, "approved") == before and not c.gtm.hubspot.tasks
    job = a.dx().recovery.apply(target)
    w.work()
    done = job.wait(10)
    assert done.all_good and [x.plan for x in done.leads] == [target] and a.same(target, "recovered") == before and len(c.gtm.hubspot.tasks) == 1
    assert a.noted(target) == [(f"Kim Placeholder [p{a.kim.id}]", "approved")] and a.noted(f"job {job.id}") == [(f"a program [p{c.operator.id}, key 1]", "job_apply")]
    assert a.happened(target) == {"plan_created", "plan_approved", "plan_applying", "attempt_started", "attempt_finished", "plan_recovered"}


def test_a_batch_with_a_lead_that_stays_uncertain(a):
    w, c = a.w, a.c
    c.gtm.batch(3, fails=(1, 2, 3))
    job = a.dx().recovery.plan(c.policy, "7001")
    w.work()
    target = job.wait(10).approve_with
    before = a.same(target, *["awaiting_approval"] * 3)
    assert terminal(w, a.kim, target)[0] == 0 and a.same(target, *["approved"] * 3) == before
    c.gtm.hubspot.faults.append(Fault("POST", "objects/tasks", BEFORE))         # nobody knows whether HubSpot got it
    stands = ["unresolved", "approved", "approved"]                             # and the others wait until somebody has seen that
    for _ in range(2):
        job = a.dx().recovery.apply(target)
        w.work()
        done = job.wait(10)
        assert [x.status for x in done.leads] == stands and "does not send it again" in done.leads[0].why and not done.all_good
        assert [x.outcome for x in done.leads[0].actions] == ["recovered", "recovered", "unresolved"] and bool(done.stopped) == (stands[1] == "approved")
        assert a.same(target, *stands) == before and "Uncertain" in a.t.page.locator("main").inner_text().title()
        assert "plan_unresolved" in a.happened(target)
        stands = ["unresolved", "recovered", "recovered"]
    assert len(c.gtm.hubspot.tasks) == 2 and sum(m == "POST" for m, _ in c.gtm.hubspot.writes) == 3       # one for each lead, and never a second one
    assert [what for _, what in a.noted(target)] == ["approved"]


def test_a_batch_whose_approval_is_cancelled(a):
    w, c = a.w, a.c
    c.gtm.batch(3, fails=(1, 2, 3))
    job = a.dx().recovery.plan(c.policy, "7001")
    w.work()
    target = job.wait(10).approve_with
    before = a.same(target, *["awaiting_approval"] * 3)
    assert terminal(w, a.kim, target)[0] == 0
    a.t.go("recovery/" + target)
    a.t.press("Cancel the approval")
    a.t.yes("Cancel it", "a made-up reason")
    expect(a.t.page.locator("main")).to_contain_text("a made-up reason")
    assert a.same(target, *["cancelled"] * 3) == before
    with pytest.raises(sdk.Conflict, match=f"Nothing of {target} is approved") as e:
        a.dx().recovery.apply(target)
    w.work()
    assert e.value.reason == "not_approved" and not c.gtm.hubspot.writes and a.same(target, *["cancelled"] * 3) == before
    kim = f"Kim Placeholder [p{a.kim.id}]"
    assert a.noted(target) == [(kim, "approved"), (kim, "rejected")] and {"plan_approved", "plan_cancelled"} <= a.happened(target)


def test_a_batch_that_waited_too_long_is_not_called_approved(a):
    """The server answers with the plans that it refused. The command line said "approved" all the same, and so did the audit log."""
    w, c = a.w, a.c
    c.gtm.batch(3, fails=(1, 2, 3))
    job = a.dx().recovery.plan(c.policy, "7001")
    w.work()
    target = job.wait(10).approve_with
    c.gtm.now += timedelta(hours=25)
    end, text = terminal(w, a.kim, target)
    assert end == 1 and f"{target}: 0 plans approved by Kim Placeholder." in text and "is approved" not in text and "Nothing has been written yet" not in text
    assert len(re.findall(r"^  RP-\d+ was not approved: .*24 hours old", text, re.M)) == 3
    a.same(target, *["expired"] * 3)
    assert not [what for _, what in a.noted(target) if what == "approved"]
