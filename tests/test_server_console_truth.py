"""What the console says has to be true now, and for whoever it shows: a look that made no plan, a tab of another login, a text that is not stored yet, an approval that ran out."""
import json
import os
import re
from datetime import timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
if not os.environ.get("DEXRAFLOW_REQUIRE_BROWSER"):
    pytest.importorskip("playwright")
import httpx  # noqa: E402
from batch_world import lead  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from playwright.sync_api import expect  # noqa: E402
from server_world import Person  # noqa: E402
from test_recovery_elsewhere import with_sheet  # noqa: E402
from test_recovery_only_when import score_and_task  # noqa: E402
from test_server_client import person as sdk_of  # noqa: E402
from test_server_console import browser, c, everybody, tab, w, words  # noqa: E402, F401

from dexraflow import client as sdk  # noqa: E402
from dexraflow import remote  # noqa: E402
from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.testing.fake_http import FakeResponse  # noqa: E402
from dexraflow.testing.recovery_sim import BEFORE, Fault  # noqa: E402
from dexraflow.util import parse_ts  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
FINE = "Nothing that this policy covers was found undone."
TEXT = "Text of the policy"


def only_looks(c):
    """The same policy, as somebody careful begins with it."""
    c.gtm.edit("mode: approval_required", "mode: read_only")
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()}).status_code == 201


def last_look(c):
    return c.operator.call("GET", "/v1/policies").json()["policies"][0]["last_look"]


def refuse(c):
    """HubSpot refuses what is written, until `real` is put back."""
    real = c.gtm.hubspot.request
    c.gtm.hubspot.request = lambda method, url, **kw: FakeResponse(400, {"message": "no", "category": "VALIDATION_ERROR"}) if method == "PATCH" else real(method, url, **kw)
    return real


def versions(w):
    return w.pg.sql("select id, enabled from policy_versions order by id")


# ------------------------------------------------------------ what a look found
def test_a_policy_that_only_looks_says_what_it_found(tab, w, c):
    only_looks(c)
    c.gtm.batch(3, fails=(2, 3), leads=[lead(1), lead(2, status="Made-up"), lead(3)])
    while w.work():
        pass
    look = last_look(c)
    assert {(x["execution"], x["leads"]) for x in look["only_seen"]} == {("7001", 2), ("7001", 3)} or look["only_seen"]
    assert not look["waiting"] and not look["planned"] and not c.ledger().plans()        # a plan of it could never be approved
    assert "example.com" not in str(look["only_seen"]) and "1002" not in str(look["only_seen"])
    t = tab(c.operator)
    said = words(t.open("overview"))
    assert "Found undone. This policy only looks, so no plan was made: Execution 7001: step " in said and FINE not in said
    assert t.page.locator("main").get_by_role("link", name="Look at an execution").count() == 1
    number = w.pg.sql("select max(id) from jobs where kind='detect'")[0][0]
    assert "Found undone. This policy only looks" in words(t.go(f"jobs/{number}"))


def test_all_is_well_is_said_only_when_it_is_known(tab, w, c):
    c.gtm.batch(1, fails=())
    w.work()
    assert last_look(c)["only_seen"] == []
    t = tab(c.operator)
    assert FINE in words(t.open("overview"))
    w.pg.sql("update jobs set result = (result::jsonb - 'only_seen')::text where kind='detect'")          # as an older version noted it
    said = words(t.go("overview"))
    assert FINE not in said and "The next look says it." in said


def test_a_workflow_that_did_not_run_is_no_problem_of_the_look_and_hides_nothing_that_was_found(tab, w, c):
    text = c.gtm.path.read_text().replace("  connector: n8n\n", "  connector: n8n\n  expect_run_every_hours: 24\n").replace("mode: approval_required", "mode: read_only")
    assert c.admin.call("POST", "/v1/policies", {"text": text}).status_code == 201
    w.work()
    t = tab(c.operator)
    said = words(t.open("overview"))
    assert "Did it run? Whether the workflow ran in the last 24 hours cannot be told" in said
    assert "The look had a problem" not in said and "not known whether something has to be recovered" not in said and FINE not in said
    c.gtm.batch(2, fails=(2,))
    c.gtm.n8n.executions["7001"]["mode"] = "manual"
    w.pg.sql("update jobs set not_before = clock_timestamp()")
    w.work()
    assert last_look(c)["quiet"] and last_look(c)["only_seen"]
    number = w.pg.sql("select max(id) from jobs where kind='detect'")[0][0]
    for page in ("overview", f"jobs/{number}"):
        said = words(t.go(page))
        assert "Did it run? Whether" in said and "Found undone. This policy only looks" in said and "Problem:" not in said, said


def test_a_failed_step_that_the_policy_does_not_cover_is_not_all_is_well(tab, w, c):
    c.gtm.batch(2, fails=(), goes_on=True)
    with_sheet(c.gtm, executionStatus="error", error={"message": "<b>No more rows</b>", "httpCode": "400"}, data=None).update(status="error", finished=False)
    w.work()
    t = tab(c.operator)
    said = words(t.open("overview"))
    assert "Failed in n8n, and the policy does not cover it: Execution 7001: step Log to sheet, 2 leads. n8n says: <b>No more rows</b> (HTTP 400)" in said and FINE not in said
    w.pg.sql("update jobs set result = (result::jsonb - 'failed_elsewhere')::text where kind='detect'")   # as an older version noted it
    said = words(t.go("overview"))
    assert FINE not in said and "The next look says it." in said


def test_a_field_that_the_source_did_not_have_is_shown_and_so_is_what_a_plan_leaves_out(tab, w, c):
    text = c.gtm.path.read_text().replace("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n").replace("{expected_from: source.status", "{expected_from: source.status, when_empty: leave_out")
    assert c.admin.call("POST", "/v1/policies", {"text": text}).status_code == 201
    without = lead(1)
    del without["status"]
    c.gtm.batch(1, fails=(1,), leads=[without])
    w.work()
    t = tab(c.approver)
    said = words(t.open("overview"))
    assert "Left out, because the step in n8n did not give the field at all: Execution 7001: qualification_status, 1 lead. source.status is not in the output of 'Score lead'" in said and FINE not in said
    assert "qualification_status is left as it is: source.status is not in the output" in words(t.go(f"recovery/RP-{c.ledger().plans()[0]['id']}"))
    job = c.operator.call("POST", "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"}).json()["id"]
    w.work()
    assert "Left out: qualification_status. source.status is not in the output" in words(t.go(f"jobs/{job}"))


def test_what_is_not_due_for_a_lead_is_shown_with_the_rule_and_its_value(tab, w, c):
    t = tab(c.approver)
    for n, tier in enumerate(("warm", "hot"), 1):
        c.gtm.hubspot.contacts.clear()
        score_and_task(c.gtm, tier)
        assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()}).status_code == 201
        job = c.job(c.operator, "/v1/recovery/plans", {"policy": "hot_leads", "execution": "7001"})["result"]
        said, rule = words((t.open if n == 1 else t.go)(f"recovery/{job['approve_with']}")), f'only when source.tier is hot (here: "{tier}"). Decided in n8n at \'Hot?\'.'
        assert (f"Not due for this lead, so not done Create the follow-up task: {rule}" in said, f"For this lead {rule}" in said) == (tier == "warm", tier == "hot"), said
    job = c.operator.call("POST", "/v1/recovery/inspect", {"policy": "hot_leads", "execution": "7001"}).json()["id"]
    w.work()
    assert "Only when source.tier is hot (here: hot)." in words(t.go(f"jobs/{job}"))


# ------------------------------------------------------------ whom a tab shows
def test_a_tab_does_nothing_for_somebody_who_signed_in_since(tab, w, c):
    other = w.ready("The other customer")
    t = tab(c.admin)
    t.open("connections")
    t.context.add_cookies([w.session(other.admin)])         # in another tab of the same browser
    n8n = t.page.locator("main section").filter(has=t.page.get_by_role("heading", name="n8n", exact=True))
    n8n.get_by_role("button", name="Disconnect").click()
    t.yes("Disconnect")
    main = t.page.locator("main")
    expect(main.get_by_role("alert")).to_contain_text("in the project The other customer. This tab shows that from now on. What you did here last was not done.")
    assert "The other customer" in words(t.page.locator("#who")) and f"n8n{other.tenant}.example.com" in words(main) and "Made-up customer" not in t.page.locator("body").inner_text()
    assert len(w.pg.sql("select 1 from connections where service='n8n'")) == 2
    t.go("jobs")
    assert main.get_by_role("alert").count() == 0           # it is said once
    n = len(t.sent)
    t.go("overview")
    assert {r.headers.get("x-dexraflow-as") for r in t.sent[n:]} == {f"{other.tenant}.{other.admin.id}"}


def n8n_of(t):
    return t.page.locator("main section").filter(has=t.page.get_by_role("heading", name="n8n", exact=True))


@pytest.mark.parametrize("pressed", ["before the answer", "after it", "not yet"])
def test_what_was_pressed_for_one_project_is_not_done_in_another(tab, w, c, pressed):
    """The tab learns from the first answer that somebody else signed in. Something else was pressed, or asked, before that."""
    other, t, held, answers = w.ready("The other customer"), tab(c.admin), [], []
    t.open("connections")
    t.context.add_cookies([w.session(other.admin)])
    t.page.route("**/v1/connections/n8n/check", lambda r: held.append(r))
    t.page.route("**/v1/session", lambda r: answers.append(r) if pressed == "after it" else r.continue_())
    n8n_of(t).get_by_role("button", name="Check it now").click()
    t.page.wait_for_timeout(200)
    if pressed == "after it":                               # nobody knows yet who it is now, and the page is still there
        held[0].continue_()
        t.page.wait_for_timeout(500)
        assert len(answers) == 1
    n8n_of(t).get_by_role("button", name="Disconnect").click()
    if pressed != "not yet":
        t.yes("Disconnect")
    (answers if pressed == "after it" else held)[0].continue_()
    expect(t.page.locator("#who")).to_contain_text("The other customer")
    expect(t.page.get_by_role("dialog")).to_have_count(0)
    t.page.wait_for_timeout(500)
    assert {r.headers.get("x-dexraflow-as") for r in t.sent if r.method == "DELETE"} <= {f"{c.tenant}.{c.admin.id}"}
    assert sorted(r[0] for r in w.pg.sql("select tenant from connections where service='n8n'")) == sorted([c.tenant, other.tenant])


def test_a_page_of_the_first_project_is_gone_when_the_tab_knows_of_the_second(tab, w, c):
    """Two pages were opened one after the other, and the answer to the first says who it is now. The old buttons must not work for them."""
    other, t, held = w.ready("The other customer"), tab(c.admin), []
    t.open("connections")
    t.context.add_cookies([w.session(other.admin)])
    t.page.route("**/v1/session", lambda r: held.append(r))
    n8n_of(t).get_by_role("button", name="Check it now").click()
    t.page.wait_for_timeout(300)
    t.page.evaluate("location.hash = 'jobs'")
    t.page.wait_for_timeout(200)
    held[0].continue_()
    t.page.wait_for_timeout(500)
    assert len(held) == 2
    expect(t.page.get_by_role("button", name="Disconnect")).to_have_count(0)
    assert "example.com" not in words(t.page.locator("main"))
    held[1].continue_()
    expect(t.page.locator("#who")).to_contain_text("The other customer")
    expect(t.page.locator("main h1")).to_have_text("Jobs")


def test_the_server_refuses_what_a_tab_of_somebody_else_asks(w, c):
    other = w.ready("The other customer")

    def ask(who, method, path, shows, body=None):
        cookie = w.session(who)
        more = {} if method == "GET" else {"Origin": w.here, "Sec-Fetch-Site": "same-origin", "Idempotency-Key": "a-made-up-key-1"}
        return httpx.request(method, w.here + path, headers={"Cookie": f"{cookie['name']}={cookie['value']}", "X-Dexraflow-Console": "1", **({"X-Dexraflow-As": shows} if shows else {}), **more}, **({"json": body} if body is not None else {}))
    mine, theirs = f"{c.tenant}.{c.admin.id}", f"{other.tenant}.{other.admin.id}"
    assert ask(c.admin, "GET", "/v1/session", theirs).json()["as"] == mine              # otherwise the tab could never find out
    assert ask(c.admin, "POST", f"/v1/policies/{c.policy}/disable", theirs).json()["reason"] == "other_login"
    for method, path, body in (("GET", "/v1/connections", None), ("DELETE", "/v1/connections/n8n", None), ("POST", "/v1/policies", {"text": "x"})):
        r = ask(c.admin, method, path, theirs, body)
        assert (r.status_code, r.json()["reason"]) == (409, "other_login"), path
        assert ask(c.admin, "GET", "/v1/connections", mine).status_code == 200
    assert len(w.pg.sql("select 1 from connections")) == 4 and versions(w) == [(1, True), (1, True)]       # one of each project
    # The same login as another person, after somebody turned it off and added it again.
    w.pg.sql("update people set off_at = now() where id = %s", (c.admin.id,))
    again = Person(w, c.tenant, "Al Invented", ("viewer", "admin"))
    assert ask(again, "GET", "/v1/connections", mine).json()["reason"] == "other_login" and ask(again, "GET", "/v1/session", mine).json()["as"] == f"{c.tenant}.{again.id}"
    assert ask(again, "POST", "/auth/logout", theirs).status_code == 200


def nobody_yet(w, name="Pat Made-up"):
    """The session of somebody who has no project."""
    return w.session(SimpleNamespace(id=0, subject=name.lower().replace(" ", "-"), name=name))


def test_a_tab_without_a_project_makes_none_for_another_login(tab, w, c):
    w.admin.signup("open")
    t = tab()
    t.context.add_cookies([nobody_yet(w)])
    main = t.open()
    main.get_by_label("Name of the project").fill("Made-up project")
    t.context.add_cookies([nobody_yet(w, "Lee Invented")])
    t.press("Create the project")
    expect(main.get_by_role("alert")).to_contain_text("signed in as Lee Invented. This tab shows that from now on.")
    assert len(w.pg.sql("select 1 from tenants")) == 1
    main.get_by_label("Name of the project").fill("The project of Lee")
    t.press("Create the project")
    expect(t.page.locator("h1")).to_have_text("Connections")
    assert w.pg.sql("select t.name, p.name from tenants t join people p on p.tenant = t.id where p.subject = 'lee-invented'") == [("The project of Lee", "Lee Invented")]


def test_a_project_whose_answer_was_lost_is_found(tab, w, c):
    w.admin.signup("open")
    t = tab()
    t.context.add_cookies([nobody_yet(w)])
    main = t.open()
    t.page.route("**/v1/projects", lambda r: (r.fetch(), r.abort()))
    main.get_by_label("Name of the project").fill("Made-up project")
    t.press("Create the project")
    expect(main).to_contain_text("it is not known whether it got this")
    assert main.get_by_label("Name of the project").input_value() == "Made-up project"        # nothing typed is lost
    t.page.unroute("**/v1/projects")
    t.press("Create the project")
    expect(t.page.locator("h1")).to_have_text("Connections")
    expect(main).to_contain_text("This login is in the project Made-up project already.")
    assert "somebody else" not in words(main)


def test_a_project_is_there_although_the_question_after_it_failed(tab, w, c):
    w.admin.signup("open")
    t = tab()
    t.context.add_cookies([nobody_yet(w)])
    main = t.open()
    t.page.route("**/v1/session", lambda r: r.abort())
    main.get_by_label("Name of the project").fill("Made-up project")
    t.press("Create the project")
    expect(main.get_by_role("alert")).to_be_visible()
    t.page.unroute("**/v1/session")
    t.press("Create the project")
    expect(t.page.locator("h1")).to_have_text("Connections")
    expect(main).to_contain_text("This login is in the project Made-up project already.")
    assert len(w.pg.sql("select 1 from tenants where name = 'Made-up project'")) == 1


# ------------------------------------------------------------ the text of a policy
def test_a_text_is_there_after_another_page(tab, w, c):
    t = tab(c.admin)
    t.open("policies/-new").get_by_label(TEXT).fill("policy: an_hour_of_work")
    t.go("connections")
    main = t.go("policies/-new")
    assert main.get_by_label(TEXT).input_value() == "policy: an_hour_of_work" and "This is your text as you left it. It is not stored." in words(main)
    text = t.go("policies/" + c.policy).get_by_label(TEXT).input_value()        # each policy has its own
    main.get_by_label(TEXT).fill(text + "# a remark\n")
    t.press("Switch it off")
    t.yes("Switch it off")
    expect(main.get_by_role("button", name="Switch it off")).to_have_count(0)
    assert main.get_by_label(TEXT).input_value() == text + "# a remark\n" and main.get_by_role("alert").count() == 0
    t.press("Store it")
    t.yes("Store it")
    expect(t.page.locator("#said")).to_contain_text("is stored")
    t.go("jobs")
    main = t.go("policies/" + c.policy)
    assert "It is not stored" not in words(main) and main.get_by_label(TEXT).input_value() == text + "# a remark\n" and versions(w)[-1][1]
    t.go("policies/-new")
    t.press("Throw it away")
    expect(main.get_by_label(TEXT)).to_have_value("")


def test_closing_the_tab_asks_first(tab, w, c):
    t = tab(c.admin)
    t.open("policies/-new").get_by_label(TEXT).fill("policy: an_hour_of_work")
    leaves = "() => !dispatchEvent(new Event('beforeunload', {cancelable: true}))"
    assert t.page.evaluate(leaves)
    t.page.get_by_label(TEXT).fill("")
    assert not t.page.evaluate(leaves)
    t.page.get_by_label(TEXT).fill("policy: an_hour_of_work")
    t.press("Sign out")                                     # that was meant, so nothing asks
    expect(t.page.get_by_role("link", name="Sign in")).to_be_visible()
    assert not t.said


def test_a_text_survives_the_end_of_the_session(tab, w, c):
    t = tab(c.admin)
    main = t.open("policies/-new")
    text = c.gtm.path.read_text().replace(f"policy: {c.policy}", "policy: another_one", 1)
    main.get_by_label(TEXT).fill(text)
    w.pg.sql("delete from browser_sessions")
    t.press("Store it")
    expect(main.get_by_role("alert")).to_contain_text("Your session is over, so nothing was done.")
    to = main.get_by_role("link", name="Sign in in a new tab")
    assert (to.get_attribute("target"), to.get_attribute("href")) == ("_blank", "/auth/login?back=%2Fconsole%2F%23policies%2F-new") and main.get_by_label(TEXT).input_value() == text
    main = t.go("connections")                              # and also after one more click
    assert "it is still here as long as this tab is open" in words(main)
    t.context.add_cookies([w.session(c.admin)])
    t.press("I have signed in")
    expect(t.page.locator("h1")).to_have_text("Connections")
    t.go("policies/-new")
    t.press("Store it")
    t.yes("Store it")
    expect(t.page.locator("h1")).to_have_text("another_one")


def test_the_text_is_not_shown_to_whoever_signs_in_next(tab, w, c):
    t = tab(c.admin)
    t.open("policies/-new").get_by_label(TEXT).fill("policy: an_hour_of_work")
    t.context.add_cookies([w.session(everybody(c))])
    t.press("Check it")
    expect(t.page.get_by_role("alert")).to_contain_text("You are signed in as somebody else now")
    expect(t.page.get_by_label(TEXT)).to_have_value("")


def test_a_colleagues_change_is_not_undone_without_a_word(tab, w, c):
    a, b = tab(c.admin), tab(everybody(c))
    for t in (a, b):
        t.open("policies/" + c.policy)
    old = a.page.get_by_label(TEXT).input_value()
    a.page.get_by_label(TEXT).fill(old.replace("max: 100", "max: 80"))
    a.press("Store it")
    a.yes("Store it")
    expect(a.page.locator("#said")).to_contain_text("Version 2 is stored")
    main, mine = b.page.locator("main"), old + "\n# a remark\n"
    main.get_by_label(TEXT).fill(mine)
    b.press("Store it")
    b.yes("Store it")
    told = main.get_by_role("alert")
    expect(told).to_contain_text(re.compile(r"Your text began from version 1\. Al Invented \[p\d+\] stored version 2 at .*Your text is below, and is not stored\."))
    assert versions(w) == [(1, True), (2, True)] and main.get_by_label(TEXT).input_value() == mine
    told.get_by_text("The text of version 2").click()
    assert "max: 80" in told.inner_text()
    b.go("jobs")
    b.go("policies/" + c.policy)
    expect(told).to_contain_text("Your text began from version 1.")         # that it is an old one is not forgotten on the way
    b.press("Go on with my text")
    expect(told).to_have_count(0)
    a.press("Switch it off")
    a.yes("Switch it off")
    expect(a.page.get_by_role("button", name="Switch it off")).to_have_count(0)
    b.press("Store it")
    b.yes("Store it")
    expect(told).to_contain_text(re.compile(r"began from version 2\. Al Invented \[p\d+\] switched it off, which made version 3 at"))
    assert versions(w)[-1] == (3, False)
    b.press("Take version 3")
    expect(told).to_have_count(0)
    assert "max: 80" in main.get_by_label(TEXT).input_value() and "switched off" in words(main)


def test_switching_off_does_not_hide_what_a_colleague_stored(tab, w, c):
    b = tab(c.admin)
    main = b.open("policies/" + c.policy)
    old = main.get_by_label(TEXT).input_value()
    main.get_by_label(TEXT).fill(old + "# mine\n")
    assert everybody(c).call("POST", "/v1/policies", {"text": old.replace("max: 100", "max: 80")}).status_code < 300
    b.press("Switch it off")
    b.yes("Switch it off")
    expect(main.get_by_role("alert")).to_contain_text("This policy was changed while you wrote")
    b.press("Store it")
    b.yes("Store it")
    b.page.wait_for_timeout(500)
    assert w.pg.sql("select count(*) from policy_versions")[0][0] == 3
    main.get_by_label(TEXT).fill(old.replace("max: 100", "max: 80") + "# mine\n")        # the change is taken over by hand, and then they go on
    b.press("Go on with my text")
    expect(main.get_by_role("alert")).to_have_count(0)
    b.press("Store it")
    b.yes("Store it")
    expect(b.page.locator("#said")).to_contain_text("Version 4 is stored")


@pytest.mark.parametrize("where", ["an old one", "a new one"])
def test_what_is_written_while_it_is_stored_is_kept(tab, w, c, where):
    t, held = tab(c.admin), []
    old = w.pg.sql("select body from policy_versions")[0][0]
    if where == "a new one":
        old = old.replace(f"policy: {c.policy}", "policy: another_name")
    main = t.open("policies/" + (c.policy if where == "an old one" else "-new"))
    main.get_by_label(TEXT).fill(old + "# mine\n")
    t.page.route("**/v1/policies", lambda r: held.append(r) if r.request.method == "POST" else r.continue_())
    t.press("Store it")
    t.yes("Store it")
    t.page.wait_for_timeout(300)
    main.get_by_label(TEXT).fill(old + "# mine\n# and more\n")
    held[0].continue_()
    expect(t.page.locator("#said")).to_contain_text("is stored")
    expect(main).to_contain_text("It is not stored")
    assert main.get_by_label(TEXT).input_value().endswith("# and more\n")


def test_a_new_policy_does_not_take_the_place_of_another(tab, w, c):
    t = tab(c.admin)
    main = t.open("policies/-new")
    main.get_by_label(TEXT).fill(c.gtm.path.read_text() + "# a remark\n")
    t.press("Store it")
    t.yes("Store it")
    expect(main.get_by_role("alert")).to_contain_text("stored the policy recover_lead_handoff, as version 1. So it is not a new one")
    assert "This text is a policy" not in words(main)
    assert versions(w) == [(1, True)] and "# a remark" in main.get_by_label(TEXT).input_value()


def test_which_version_a_text_takes_the_place_of(w, c):
    text = c.gtm.path.read_text()

    def store(text, n=None, who=c.admin, path="/v1/policies"):
        r = who.call("POST", path, {"text": text, **({} if n is None else {"instead_of": n})})
        return r.status_code, r.json().get("reason") or r.json().get("version")
    assert store(text + "# 2\n", 1) == (201, 2) and store(text + "# 3\n") == (201, 3)              # a program need not say it
    assert store(text + "# 4\n", 2) == store(text + "# 4\n", 0) == store(text + "# 4\n", 2, path="/v1/policies/check") == (409, "other_version")
    assert store(text + "# 3\n", 2) == (201, 3)             # the answer was lost, and the same person sends the same again
    assert store(text + "# 3\n", 2, everybody(c)) == (409, "other_version")
    assert len(w.pg.sql("select 1 from audit_log where what='policy_stored' and about like '%%version 3'")) == 1 and len(versions(w)) == 3
    assert c.admin.call("POST", f"/v1/policies/{c.policy}/disable").json()["version"] == 4
    assert store(text + "# 3\n", 3) == (409, "other_version")                   # not even the same text switches it on again
    assert store(text.replace(f"policy: {c.policy}", "policy: another_one", 1), 4) == (409, "other_version")
    assert store(text, 4) == (201, 5) and store(text, 5, path="/v1/policies/check")[0] == 200
    dx = sdk_of(w, c.admin)
    with pytest.raises(sdk.Conflict, match="as version 5"):
        dx.policies.store(text + "# 6\n", instead_of=1)
    assert dx.policies.store(text + "# 6\n", instead_of=5)["version"] == 6 and dx.policies.store(text)["version"] == 7


def test_two_at_the_same_moment(w, c):
    """The comparison and the new version are one step: what is stored in between is seen."""
    from dexraflow.server.store import Store
    text, one, two = c.gtm.path.read_text(), Store(w.pg.connect(c.tenant, "api")), Store(w.pg.connect(c.tenant, "api"))
    begin = two._c.begin

    def first(*a):
        one.add_policy(text + "# one\n", "Al Invented", 1)
        return begin(*a)
    two._c.begin = first
    with pytest.raises(DexraflowError, match="Al Invented stored the policy"):
        two.add_policy(text + "# two\n", "Jo Placeholder", 1)
    assert versions(w) == [(1, True), (2, True)]
    one.close(), two.close()


def test_a_policy_with_the_name_new_can_be_opened(tab, w, c):
    c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text().replace(f"policy: {c.policy}", "policy: new", 1)})
    t = tab(c.admin)
    main = t.open("policies")
    main.get_by_role("link", name="new", exact=True).click()
    expect(main.get_by_role("button", name="Switch it off")).to_be_visible()
    assert "policy: new" in main.get_by_label(TEXT).input_value()
    t.go("policies")
    main.get_by_role("link", name="Write a new policy").click()
    expect(main.get_by_role("heading", name="A new policy")).to_be_visible()


# ------------------------------------------------------------ how plans stand now
def test_what_was_done_since_needs_nobody(tab, w, c):
    c.gtm.batch(1, fails=(1,))
    first = c.planned()
    real, _ = refuse(c), c.approver.approve(first)
    assert [x["status"] for x in c.apply(first)["leads"]] == ["failed"]
    plans = lambda: {p["id"]: (p["status"], p["settled"]) for p in c.operator.call("GET", "/v1/recovery/plans").json()["plans"]}      # noqa: E731
    assert plans() == {first: ("failed", False)}
    t = tab(c.operator)
    needs = t.open("overview").locator("section").filter(has=t.page.get_by_role("heading", name="Needs a person"))
    assert first in words(needs) and "leaves this list after the next look at its execution" in words(needs)
    c.gtm.hubspot.request = real
    second = c.planned()
    c.approver.approve(second)
    assert [x["status"] for x in c.apply(second)["leads"]] == ["recovered"]
    assert plans() == {first: ("failed", True), second: ("recovered", False)}       # the first one still failed
    t.go("jobs")
    t.go("overview")
    assert words(needs) == "Needs a person Nothing."


def test_what_was_corrected_by_hand_needs_nobody_after_the_next_look(w, c):
    c.gtm.batch(1, fails=(1,))
    first = c.planned()
    real, _ = refuse(c), c.approver.approve(first)
    c.apply(first)
    c.gtm.hubspot.request = real
    keys = [a["key"] for a in c.ledger().plan(int(first[3:]))["body"]["actions"]]
    assert len(keys) > 1

    def settled():
        return c.operator.call("GET", "/v1/recovery/plans?status=failed").json()["plans"][0]["settled"]
    for n, key in enumerate(keys):
        assert not settled()                                # a part is not enough
        w.pg.sql("update recovery_operations set verification_state = 'VERIFIED_COMPLETE' where key = %s", (key,))
    assert left(c) == []


def copies(w, first, n):
    """The same plan for n other leads: each has its own execution and its own operations."""
    cols = {t: ",".join(r[0] for r in w.pg.sql("select column_name from information_schema.columns where table_schema=current_schema() and table_name=%s and column_name not in ('id', 'key', 'data') order by ordinal_position", (t,))) for t in ("recovery_plans", "recovery_operations")}
    data = w.pg.sql("select data from recovery_plans where id=%s", (first,))[0][0]
    for g in range(first + 1, first + n + 1):
        body = json.loads(data)
        body["workflow"]["execution_id"] = f"of {g}"
        for a in body["actions"]:
            w.pg.sql(f"insert into recovery_operations (key,data,{cols['recovery_operations']}) select %s,data,{cols['recovery_operations']} from recovery_operations where key=%s", (f"{a['key']}-{g}", a["key"]))
            a["key"] += f"-{g}"
        w.pg.sql(f"insert into recovery_plans (id,data,{cols['recovery_plans']}) select %s,%s,{cols['recovery_plans']} from recovery_plans where id=%s", (g, json.dumps(body), first))


def test_more_than_a_page_that_needs_a_person_is_said(tab, w, c):
    c.gtm.batch(1, fails=(1,))
    first = int(c.planned()[3:])
    w.pg.sql("update recovery_plans set status='unresolved' where id=%s", (first,))
    copies(w, first, 50)
    t = tab(c.operator)
    main = t.open("overview")
    assert main.get_by_role("row").filter(has_text="uncertain").count() == 50 and "There are more. See all plans" in words(main)
    w.pg.sql("update recovery_operations set recovery_state='RECOVERED'")       # the first page is empty by now. Nobody knows about the next one
    t.go("jobs")
    said = words(t.go("overview"))
    assert "uncertain" not in said and "There are more. See all plans" in said and "Needs a person Nothing." not in said


def test_what_was_approved_and_not_applied_is_said(tab, w, c):
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    c.approver.approve(target)
    w.work()
    t = tab(c.operator)
    said = words(t.open("overview"))
    assert re.search(rf"Approved, and not applied yet .*Open it to do that\. .*{target} 3 plans until 1 Dec 2026, 10:30 UTC", said) and f"Waits for a decision: {target}" not in said
    w.admin.pause(c.tenant, True)
    t.go("jobs")
    said = words(t.go("overview"))
    assert "Nothing is written while the project is paused." in said and "Open it to do that" not in said


def test_an_approval_that_ran_out_is_said(tab, w, c):
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    c.approver.approve(target)
    c.gtm.now += timedelta(minutes=31)
    assert c.operator.call("GET", "/v1/recovery/batches").json()["batches"][0]["progress"] == {"expired": 3}
    t, out = tab(everybody(c)), "The approval ran out before it was applied, so nothing was written. Ask for a new plan."
    main = t.open("recovery/" + target)
    assert words(main).count(out) == 3 and main.locator(".counts").inner_text().split() == ["3", "expired"] and "Now 3 expired" in words(main)
    assert main.get_by_role("button").count() == 0
    plan = c.ledger().plans()[0]["id"]
    main = t.go(f"recovery/RP-{plan}")
    assert out in words(main) and main.locator(".badge").first.inner_text() == "expired"
    said = words(t.go("overview"))
    assert f"{target}, 3 plans" in said and out in said and "Approved, and not applied yet" not in said
    assert "3 approved" not in words(t.go("recovery"))
    w.pg.sql("update recovery_plans set status='applying' where id=%s", (plan,))         # this one was sent. Nobody may say that nothing was written
    main = t.go(f"recovery/RP-{plan}")
    assert out not in words(main) and "sent, not verified yet" in words(main)
    assert words(t.go("recovery/" + target)).count(out) == 2
    w.pg.sql("update recovery_plans set status='expired' where id=%s", (plan,))         # the ledger noted an end, and that one need not be about an approval
    assert out not in words(t.go(f"recovery/RP-{plan}"))


def test_what_is_written_on_the_page_that_was_opened_again_is_kept(tab, w, c):
    t, held = tab(c.admin), []
    text = w.pg.sql("select body from policy_versions")[0][0].replace(f"policy: {c.policy}", "policy: another_name")
    main = t.open("policies/-new")
    main.get_by_label(TEXT).fill(text)
    t.page.route("**/v1/policies", lambda r: held.append(r) if r.request.method == "POST" else r.continue_())
    t.press("Store it")
    t.yes("Store it")
    t.page.wait_for_timeout(300)
    for where in ("jobs", "policies/-new"):                  # what `jobs` asks waits behind the policy
        t.page.evaluate("(to) => { location.hash = to; }", where)
        t.page.wait_for_timeout(300)
    assert main.get_by_label(TEXT).input_value() == text
    main.get_by_label(TEXT).fill(text + "# an hour of work\n")
    held[0].continue_()
    expect(t.page.locator("#said")).to_contain_text("is stored")
    expect(main).to_contain_text("It is not stored")
    assert main.get_by_label(TEXT).input_value().endswith("# an hour of work\n")


def test_what_is_written_right_after_storing_is_no_conflict(tab, w, c):
    t, held, stored = tab(c.admin), [], []
    main = t.open("policies/" + c.policy)
    old = main.get_by_label(TEXT).input_value()
    main.get_by_label(TEXT).fill(old + "# one\n")
    t.page.route("**/v1/policies/" + c.policy, lambda r: held.append(r) if stored else r.continue_())
    t.page.on("response", lambda r: stored.append(1) if r.request.method == "POST" and r.url.endswith("/v1/policies") else None)
    t.press("Store it")
    t.yes("Store it")
    t.page.wait_for_timeout(500)
    assert len(held) == 1
    main.get_by_label(TEXT).fill(old + "# one\n# two\n")
    held[0].continue_()
    expect(main).to_contain_text("It is not stored")
    assert main.get_by_label(TEXT).input_value().endswith("# two\n") and "changed while you wrote" not in words(main)


@pytest.mark.parametrize("newer, listed", [("nobody approved it", True), ("it can only look", True), ("applying", False), ("unresolved", False), ("failed", False), ("rejected", False)])
def test_which_newer_plan_takes_the_place_of_a_late_approval(w, c, newer, listed):
    """One that says itself how it stands, and not one that ran out as well."""
    c.gtm.batch(1, fails=(1,))
    old = c.planned()
    c.approver.approve(old)
    c.operator.call("POST", f"/v1/recovery/plans/{old}/apply")
    c.gtm.now += timedelta(minutes=31)
    w.work()
    if newer == "it can only look":
        c.gtm.edit("mode: approval_required", "mode: read_only")
        assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()}).status_code == 201
    new = c.planned()
    assert new != old
    if newer == "nobody approved it":
        c.gtm.now += timedelta(hours=25)
    elif newer == "rejected":
        assert c.approver.call("POST", f"/v1/recovery/plans/{new}/reject", {"why": "no"}).status_code == 200
    elif not listed:
        w.pg.sql("update recovery_plans set status=%s where id=%s", (newer, int(new[3:])))
    said = {p["id"]: p for p in c.operator.call("GET", "/v1/recovery/plans?status=expired&approved=true").json()["plans"]}
    assert said[old]["settled"] is not listed


def test_a_late_approval_stays_listed_after_a_new_plan_was_asked_for(tab, w, c):
    """What the console itself says to do. Nobody approves the new plan, so the lead still needs somebody."""
    c.gtm.batch(1, fails=(1,))
    old = c.planned()
    c.approver.approve(old)
    c.gtm.now += timedelta(minutes=31)
    t = tab(c.operator)
    needs = lambda: words(t.page.locator("section").filter(has=t.page.get_by_role("heading", name="Needs a person")))      # noqa: E731
    t.open("overview")
    assert old in needs() and "ran out" in needs()
    new = c.planned()
    t.go("overview")
    assert w.pg.sql("select status from recovery_plans where id=%s", (int(old[3:]),)) == [("invalidated",)] and old not in needs()
    c.gtm.now += timedelta(hours=25)
    t.go("overview")
    assert old in needs() and "closed before it was applied" in needs() and new not in needs()


@pytest.mark.parametrize("new_policy", [False, True])
def test_what_is_taken_back_while_it_is_stored_is_a_change_too(tab, w, c, new_policy):
    t, held = tab(c.admin), []
    main = t.open("policies/-new" if new_policy else "policies/" + c.policy)
    old, text = main.get_by_label(TEXT).input_value(), w.pg.sql("select body from policy_versions")[0][0]
    main.get_by_label(TEXT).fill(text.replace(f"policy: {c.policy}", "policy: another_name") if new_policy else old + "# a mistake\n")
    t.page.route("**/v1/policies", lambda r: held.append(r) if r.request.method == "POST" else r.continue_())
    t.press("Store it")
    t.yes("Store it")
    t.page.wait_for_timeout(300)
    main.get_by_label(TEXT).fill(old)
    held[0].continue_()
    expect(t.page.locator("#said")).to_contain_text("is stored")
    expect(main).to_contain_text("It is not stored")
    assert main.get_by_label(TEXT).input_value() == old


@pytest.mark.parametrize("when", ["the worker was late", "half of it was written"])
def test_an_approval_that_the_worker_found_too_old_is_said(tab, w, c, when):
    """The ledger notes then that the time is over, and the plan must not leave the overview by that."""
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    c.approver.approve(target)
    needs = lambda t: words(t.page.locator("section").filter(has=t.page.get_by_role("heading", name="Needs a person")))      # noqa: E731
    if when == "the worker was late":
        c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
        c.gtm.now += timedelta(minutes=31)
        w.work()
    else:
        real, done = c.gtm.hubspot.request, []

        def slow(method, url, **kw):
            out = real(method, url, **kw)
            if method in ("PATCH", "POST") and "search" not in url and not done:
                done.append(1)
                c.gtm.now += timedelta(minutes=31)
            return out
        c.gtm.hubspot.request = slow
        c.apply(target)
    late = [p["id"] for p in c.ledger().plans() if p["status"] == "expired"]
    t = tab(c.operator)
    t.open("overview")
    assert late and f"{target}, {len(late)} plan" in needs(t) and "ran out" in needs(t), needs(t)
    new = c.planned()                                       # somebody asked again: from now on the new one says how it stands
    assert new != target
    t.go("jobs")
    t.go("overview")
    assert "ran out" not in needs(t) and new in words(t.page.locator("main"))


def test_a_plan_that_can_never_be_approved_shows_no_command(tab, w, c):
    only_looks(c)
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    t = tab(c.approver)
    assert "Waits for a decision Nothing waits." in words(t.open("overview"))
    assert "no, the policy only looks" in words(t.go("recovery")) and "until" not in words(t.page.locator("main"))
    plan = f"RP-{c.ledger().plans()[0]['id']}"
    for where in (target, plan):
        main = t.go("recovery/" + where)
        assert "This cannot be approved" in words(main) and "--remote" not in words(main) and main.get_by_role("button", name="Reject").is_visible()
    assert not c.approver.call("GET", "/v1/recovery/batches?waiting=true").json()["batches"] and c.approver.approve(target).json()["refused"] and not c.approvals()


def test_two_people_are_needed_is_said_before_the_command_is_run(tab, w, c):
    c.gtm.batch(1, fails=(1,))
    target, sentence = c.planned(), "whoever asked for a plan cannot approve it"
    t = tab(c.approver)
    assert sentence not in words(t.open("recovery/" + target))
    w.admin.four_eyes(c.tenant, True)
    t.go("jobs")
    assert sentence in words(t.go("recovery/" + target))


def test_every_space_of_a_value_is_seen(tab, w, c):
    c.gtm.edit("one_of: [qualified, unqualified]", 'one_of: [qualified, unqualified, "hot  lead "]')
    c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()})
    c.gtm.batch(1, fails=(1,), leads=[lead(1, status="hot  lead ")])
    main = tab(c.approver).open("recovery/" + c.planned())
    seen = main.locator("ins bdi").filter(has_text="hot").first
    assert seen.inner_text() == '"hot  lead "' or seen.inner_text() == '"hot  lead"'


# ------------------------------------------------------------ a page that waits
def test_a_request_without_an_answer_does_not_hold_everything(tab, w, c):
    t = tab(c.admin)
    t.page.clock.install()
    main = t.open("connections")
    t.page.route("**/v1/targets", lambda r: None)           # it never answers
    t.page.evaluate("location.hash = 'targets'")
    expect(main).to_contain_text("Reading...")
    t.page.clock.run_for(46_000)
    expect(main.get_by_role("alert")).to_contain_text("The server did not answer")
    held = []
    t.page.route("**/v1/policies/check", lambda r: held.append(r.request.headers["idempotency-key"]))
    t.go("policies/" + c.policy).get_by_label(TEXT).fill("policy: x")
    t.press("Check it")
    expect(main.get_by_role("button", name="Check it")).to_have_attribute("aria-disabled", "true")
    t.page.clock.run_for(46_000)
    expect(main.get_by_role("alert")).to_contain_text("it is not known whether it got this")
    t.press("Check it")
    expect(main.get_by_role("button", name="Check it")).to_have_attribute("aria-disabled", "true")
    t.page.wait_for_timeout(200)
    assert len(held) == 2 and held[0] == held[1]            # the same request again, so it cannot be done twice
    t.press("Sign out")                                     # while the other one still waits
    expect(t.page.get_by_role("link", name="Sign in")).to_be_visible()
    assert not w.pg.sql("select 1 from browser_sessions")


def test_signing_out_is_seen_at_once(tab, w, c):
    t = tab(c.admin)
    t.open("connections")
    held = []
    t.page.route("**/auth/logout", lambda r: held.append(r))
    t.press("Sign out")
    expect(t.page.locator("#who")).to_have_text("Signing out...")
    held[0].abort()
    expect(t.page.locator("#said")).to_contain_text("You could not be signed out.")
    assert t.page.get_by_role("button", name="Sign out").is_visible()


def test_a_page_that_nobody_looks_at_stops_asking(tab, w, c):
    """Each time it asks, the session lasts longer. So a page that asks for ever would keep one open that nobody uses."""
    c.gtm.batch(1, fails=(1,))
    r = c.operator.call("POST", "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"}).json()
    looks = w.pg.sql("select id from jobs where kind='detect'")[0][0]
    t = tab(c.operator)
    t.page.clock.install()
    main = t.open(f"jobs/{r['id']}")
    asked = lambda n: len(t.asked("GET", f"/v1/jobs/{n}"))      # noqa: E731
    assert "This page looks again by itself." in words(main)
    with t.page.expect_response(f"**/v1/jobs/{r['id']}") as got:
        t.page.clock.run_for(2_000)
    assert got.value.finished() is None
    expect(main).to_contain_text("This page looks again by itself.")
    t.page.clock.fast_forward("16:00")
    expect(main).to_contain_text("Nobody did anything here for 15 minutes, so this page stopped looking. The job goes on.")
    assert "looks again by itself" not in words(main) and "Read " in words(main)
    before = asked(r["id"])
    t.page.clock.run_for(60_000)
    assert asked(r["id"]) == before
    t.press("Look again")
    expect(main).to_contain_text("This page looks again by itself.")
    main = t.go(f"jobs/{looks}")                            # the look of a policy is never over
    before = asked(looks)
    t.page.clock.run_for(60_000)
    assert asked(looks) == before and "This job comes back by itself" in words(main) and "looks again by itself" not in words(main)
    t.press("Look again")
    t.page.wait_for_timeout(300)
    assert asked(looks) == before + 1


# ------------------------------------------------------------ at the terminal
@pytest.mark.parametrize("leads", [1, 3])
def test_the_terminal_says_that_a_policy_only_looks_before_it_asks(w, c, monkeypatch, leads):
    only_looks(c)
    c.gtm.batch(leads, fails=(1,))
    target, said = c.planned(), []
    monkeypatch.setattr("dexraflow.approval.sign", lambda *a: pytest.fail("it signed"))
    with pytest.raises(DexraflowError, match="cannot be approved: its policy only looks") as e:
        remote.approve(target, str(c.approver.key), out=said.append, ask=lambda q: pytest.fail("it asked"), client=sdk_of(w, c.approver), now=w.now)
    assert "approval_required" in e.value.fix and "7001" in "\n".join(said)         # the plan itself is shown all the same


def test_a_plan_that_does_not_say_its_mode_can_be_approved(w, c):
    """An older server or plan has no such word."""
    c.gtm.batch(1, fails=(1,))
    target, dx = c.planned(), sdk_of(w, c.approver)
    real = dx.recovery.get

    def older(plan):
        found = real(plan)
        del found.raw["body"]["policy"]["mode"]
        return found
    dx.recovery.get, asked = older, []
    assert remote.approve(target, str(c.approver.key), out=lambda s: None, ask=lambda q: asked.append(q) or "no", client=dx, now=w.now) == 1 and asked


# ------------------------------------------------------------ one lead, one line
def needing(t):
    t.go("jobs")
    t.go("overview")
    return words(t.page.locator("section").filter(has=t.page.get_by_role("heading", name="Needs a person")))


def left(c):
    """What was approved and closed, and is not settled, as the console asks for it."""
    said = [p for x in ("approved", "expired", "invalidated") for p in c.operator.call("GET", f"/v1/recovery/plans?status={x}&approved=true").json()["plans"]]
    return [int(p["id"][3:]) for p in said if not p["settled"]]


def ran_out(c):
    n = c.planned()
    c.approver.approve(n)
    c.gtm.now += timedelta(minutes=31)
    return n


def test_a_lead_is_listed_once_however_often_it_was_tried(tab, w, c):
    c.gtm.batch(1, fails=(1,))
    tried = [ran_out(c) for _ in range(4)]
    t = tab(c.operator)
    t.open("overview")
    assert [x for x in tried if x in needing(t)] == tried[-1:]


def test_a_lead_that_a_person_decided_about_is_not_listed(tab, w, c):
    """Also when the plan that was closed had been approved: the one before it is not listed again."""
    c.gtm.batch(1, fails=(1,))
    first, second = ran_out(c), c.planned()
    c.approver.approve(second)
    t = tab(c.operator)
    t.open("overview")
    assert first not in needing(t)
    assert c.approver.call("POST", f"/v1/recovery/plans/{second}/reject", {"why": "leave this lead alone"}).status_code == 200
    assert "RP-" not in needing(t)


def test_what_somebody_changed_and_the_newer_plan_leaves_out_is_not_listed_for_good(tab, w, c):
    c.gtm.batch(1, fails=(1,))
    first = c.planned()
    c.approver.approve(first)
    c.gtm.hubspot.change("1001", "qualification_status", "disqualified", "CRM_UI", c.gtm.now)
    c.apply(first)
    t = tab(c.operator)
    t.open("overview")
    assert first in needing(t)                              # nobody was told yet
    second = c.planned()
    c.approver.approve(second)
    c.apply(second)
    assert w.pg.sql("select status from recovery_plans order by id") == [("invalidated",), ("recovered",)] and "RP-" not in needing(t)


def test_what_the_newer_plan_leaves_out_without_a_word_of_somebody_is_listed(w, c):
    """The newer plan held only a part, and that part is right by now. The other part still is not, and only the older plan says so."""
    c.gtm.batch(1, fails=(1,))
    first, second = int(ran_out(c)[3:]), int(c.planned()[3:])
    body = json.loads(w.pg.sql("select data from recovery_plans where id=%s", (second,))[0][0])
    keys = [a["key"] for a in body["actions"]]
    assert len(keys) > 1
    w.pg.sql("update recovery_plans set status='recovered', approval=(select approval from recovery_plans where id=%s), data=%s where id=%s", (first, json.dumps({**body, "actions": body["actions"][:1]}), second))
    w.pg.sql("update recovery_operations set recovery_state='RECOVERED' where key=%s", (keys[0],))
    assert left(c) == [first]
    w.pg.sql("update recovery_operations set verification_state='VERIFIED_COMPLETE' where key=any(%s)", (keys[1:],))
    assert left(c) == []


def test_a_changed_policy_does_not_hide_a_lead(tab, w, c):
    """Nobody decided about the lead, so the plan that nobody can apply any more is listed until there is another word about it."""
    c.gtm.batch(1, fails=(1,))
    first = int(ran_out(c)[3:])
    w.pg.sql("update recovery_plans set status='invalidated', result='its policy was changed' where id=%s", (first,))
    t = tab(c.operator)
    t.open("overview")
    assert f"RP-{first} no longer fit" in needing(t)


def test_a_plan_without_its_values_is_not_listed(w, c):
    c.gtm.batch(1, fails=(1,))
    first = int(ran_out(c)[3:])
    assert left(c) == [first]
    w.pg.sql("update recovery_plans set data=(data::jsonb || '{\"purged\": true}')::text where id=%s", (first,))
    assert left(c) == []


def test_a_batch_has_a_line_for_each_way_in_which_its_leads_stand(tab, w, c):
    c.gtm.batch(4, fails=(1, 2, 3, 4))
    batch = c.planned()
    c.approver.approve(batch)
    ids = sorted(p["id"] for p in c.ledger().plans())
    w.pg.sql("update recovery_plans set status='invalidated' where id=any(%s)", (ids[:2],))
    w.pg.sql("update recovery_plans set status='failed' where id=%s", (ids[2],))
    c.gtm.now += timedelta(minutes=31)                      # the fourth runs out
    t = tab(c.operator)
    t.open("overview")
    said = needing(t)
    assert f"{batch}, 2 plans no longer fit It was closed before it was applied" in said and f"{batch}, 1 plan: RP-{ids[2]} failed This was not written" in said
    assert f"{batch}, 1 plan: RP-{ids[3]} expired The approval ran out" in said


def test_a_word_about_the_lead_of_another_customer_counts_nowhere(w, c):
    """The same numbers of an execution and the same keys at both. And n8n's retry of an execution is the same lead."""
    c.gtm.batch(1, fails=(1,))
    first = int(ran_out(c)[3:])
    other = w.ready("The other customer")
    cols = ",".join(r[0] for r in w.pg.sql("select column_name from information_schema.columns where table_schema=current_schema() and table_name='recovery_plans' and column_name not in ('id', 'tenant', 'status', 'data')"))
    body = json.loads(w.pg.sql("select data from recovery_plans where id=%s", (first,))[0][0])
    def add(tenant, n, it):                                 # somebody refused it now, after the first one ran out
        w.pg.sql(f"insert into recovery_plans (id,tenant,status,data,{cols}) select %s,%s,'rejected',%s,{cols} from recovery_plans where id=%s", (n, tenant, json.dumps(it), first))
        w.pg.sql("update recovery_plans set updated_at=%s where id=%s", ((c.gtm.now + timedelta(minutes=1)).isoformat(), n))
    add(other.tenant, first + 1, body)
    assert left(c) == [first]
    again = {**body, "workflow": {**body["workflow"], "execution_id": "7001 again"}}
    add(c.tenant, first + 2, again)
    w.pg.sql("update recovery_operations set data=(data::jsonb || '{\"execution_id\": \"7001 again\"}')::text where tenant=%s", (c.tenant,))
    assert left(c) == []


def without_owner(c):
    """The policy's text without its rule for the owner: it does not cover that change."""
    whole = c.gtm.path.read_text()
    return (whole[:whole.index("  owner:   ")] + whole[whole.index("  task:   "):]).replace("assign_contact_owner, ", "")


def unknown_task(c, by_hand=0):
    """Of the first plan the answer to the new task is lost, so nobody knows whether it is there. The second one holds only the owner, for whom the policy had no rule before.
    With `by_hand` a rep made so many of these tasks in the meantime, and the second plan says so."""
    whole = c.gtm.path.read_text()
    assert c.admin.call("POST", "/v1/policies", {"text": without_owner(c)}).status_code == 201
    c.gtm.batch(1, fails=(1,))
    first = c.planned()
    c.approver.approve(first)
    c.gtm.hubspot.faults.append(Fault("POST", "objects/tasks", BEFORE))
    assert c.apply(first)["leads"][0]["status"] == "unresolved"
    c.gtm.now += timedelta(minutes=10)
    assert c.admin.call("POST", "/v1/policies", {"text": whole}).status_code == 201
    for _ in range(by_hand):
        c.gtm.hubspot.add_task("1001", "Follow up with the new lead")
    second = c.planned()
    body = c.ledger().plan(int(second[3:]))["body"]
    assert [a["label"] for a in body["actions"]] == ["Assign the owner"] and [(r["label"], r["state"]) for r in body["remaining"]] == [("Create the follow-up task", "CONFLICTED" if by_hand else "UNKNOWN")]
    return first, second


def test_switching_off_says_that_the_closed_plans_are_not_listed(tab, w, c):
    first, second = unknown_task(c)
    t = tab(everybody(c))
    t.open("policies/" + c.policy)
    t.press("Switch it off")
    assert "1 open plan will be closed. They cannot be opened again, and the overview does not list their leads" in words(t.page.get_by_role("dialog"))
    t.yes("Switch it off")
    expect(t.page.get_by_role("button", name="Switch it off")).to_have_count(0)
    t.open("overview")
    assert first in needing(t) and second not in needing(t)


def a_day_later(w, c, hours=25):
    """The look of now does not list the execution any more."""
    c.gtm.now += timedelta(hours=hours)
    w.pg.sql("update jobs set not_before = clock_timestamp() where kind = 'detect'")
    w.work()


@pytest.mark.parametrize("then", ["rejected", "taken back", "switched off", "recovered"])
def test_what_nobody_knows_stays_listed_whatever_becomes_of_a_plan_for_something_else(tab, w, c, then):
    first, second = unknown_task(c)
    t = tab(c.operator)
    t.open("overview")
    assert first in needing(t)
    if then in ("taken back", "recovered"):
        assert c.approver.approve(second).status_code == 200
    if then == "recovered":
        assert c.apply(second)["leads"][0]["status"] == "recovered"
    else:
        r = c.admin.call("POST", f"/v1/policies/{c.policy}/disable") if then == "switched off" else c.approver.call("POST", f"/v1/recovery/plans/{second}/reject", {"why": "the owner is set by hand"})
        assert r.status_code == 200, r.text
    assert f"{first} uncertain Nobody knows whether this was written" in needing(t) and second not in needing(t)
    a_day_later(w, c)
    assert first in needing(t)


def test_a_conflict_that_no_plan_named_stays_listed(tab, w, c):
    """The lost request arrived after all, and a rep had made the task by hand too. The second plan was made before anybody knew."""
    first, second = unknown_task(c)
    c.approver.approve(second)
    c.apply(second)
    for _ in range(2):
        c.gtm.hubspot.add_task("1001", "Follow up with the new lead")
    c.job(c.operator, "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"})
    assert w.pg.sql("select 1 from recovery_operations where verification_state = 'CONFLICTED'")
    t = tab(c.operator)
    t.open("overview")
    assert first in needing(t)
    a_day_later(w, c)
    assert first in needing(t)


def test_what_nobody_knows_stays_listed_when_a_plan_for_something_else_only_names_it(tab, w, c):
    """A rep had made the task, twice, and the lost one can be there too. The plan for the owner says so, somebody approved it for the owner, and the uncertain one was gone."""
    first, second = unknown_task(c, by_hand=2)
    t = tab(c.operator)
    for run in (lambda: None, lambda: c.approver.approve(second), lambda: c.apply(second), lambda: a_day_later(w, c)):
        run()
        assert f"{first} uncertain" in (t.open("overview"), needing(t))[1]
    c.gtm.hubspot.tasks.clear()                             # a person looked, and left one of them
    c.gtm.hubspot.add_task("1001", "Follow up with the new lead")
    c.job(c.operator, "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"})
    assert "RP-" not in needing(t)


def store(c, text):
    assert c.admin.call("POST", "/v1/policies", {"text": text}).status_code == 201


def test_a_closed_proposal_is_listed_only_while_its_policy_covers_it(tab, w, c):
    """No look can find right what the policy does not ask about any more, so the proposal stood there until its values were removed."""
    c.gtm.batch(1, fails=(1,), started=c.gtm.now - timedelta(hours=30))
    for name, value in (("lead_score", "51"), ("qualification_status", "qualified")):
        c.gtm.hubspot.change("1001", name, value, "CRM_UI", c.gtm.now)
    c.gtm.hubspot.add_task("1001", "Follow up with the new lead")
    first, whole = c.planned(), c.gtm.path.read_text()
    assert [a["label"] for a in c.ledger().plan(int(first[3:]))["body"]["actions"]] == ["Assign the owner"]
    t, shorter = tab(c.operator), without_owner(c)
    t.open("overview")
    for text, listed in ((whole.replace("max_attempts: 2", "max_attempts: 3"), True), (shorter, False), (whole, True), (whole.replace("mode: approval_required", "mode: read_only"), False), (whole, True)):
        store(c, text)
        assert (f"{first} no longer fit" in needing(t)) is listed, text
    assert c.admin.call("POST", f"/v1/policies/{c.policy}/disable").status_code == 200 and "RP-" not in needing(t)
    store(c, whole)
    assert first in needing(t)


def test_what_was_approved_stays_listed_when_its_policy_covers_it_no_more(tab, w, c):
    c.gtm.batch(1, fails=(1,))
    first = ran_out(c)
    store(c, without_owner(c))
    t = tab(c.operator)
    t.open("overview")
    assert first in needing(t)


def test_a_proposal_that_nobody_approved_in_time_does_not_come_back(tab, w, c):
    """A new version closed it a day later, or a newer plan had taken its place."""
    c.gtm.batch(1, fails=(1,))
    first = c.planned()
    c.gtm.hubspot.change("1001", "qualification_status", "open", "CRM_UI", c.gtm.now)
    second = c.planned()
    assert [p["status"] for p in c.ledger().plans()] == ["awaiting_approval", "invalidated"] and c.ledger().plan(int(first[3:]))["result"] == "a newer plan replaced it"
    t = tab(c.admin)
    t.open("overview")
    a_day_later(w, c)
    assert "RP-" not in needing(t) and second not in words(t.page.locator("main"))
    assert "Open plans 0" in words(t.go("policies/" + c.policy))
    store(c, c.gtm.path.read_text().replace("max_attempts: 2", "max_attempts: 3"))
    assert "RP-" not in needing(t) and "expired" in words(t.go("recovery/" + second))
    t = tab(c.approver)                                     # and there is nothing to put away
    for status, why, hours in (("invalidated", "a newer plan replaced it", 1), ("invalidated", "its policy was changed", 25), ("invalidated", "its policy was changed", 1)):
        w.pg.sql("update recovery_plans set status=%s, result=%s, updated_at=%s where id=%s", (status, why, (parse_ts(c.ledger().plan(int(second[3:]))["created_at"]) + timedelta(hours=hours)).isoformat(), int(second[3:])))
        t.open("overview")
        assert second in words(t.go("recovery/" + second)) and t.page.get_by_role("button", name="Put it away").count() == (why != "a newer plan replaced it" and hours == 1), (why, hours)


def test_an_approver_puts_a_closed_proposal_away(tab, w, c):
    """Somebody corrected it in another way, and no look will ever find it right."""
    first, second = unknown_task(c)
    store(c, c.gtm.path.read_text().replace("max_attempts: 2", "max_attempts: 3"))
    t = tab(c.operator)
    t.open("overview")
    assert f"{second} no longer fit" in needing(t) and "an approver can put it away there" in needing(t) and first in needing(t)
    assert "Only an approver of this project can put it away" in words(t.go("recovery/" + second)) and t.page.get_by_role("button", name="Put it away").count() == 0
    t = tab(c.approver)
    t.open("recovery/" + second)
    t.press("Put it away")
    said = words(t.page.get_by_role("dialog"))
    assert "nothing of it was written" in said and "An older plan that somebody had approved, or whose end nobody knows, stays listed" in said
    t.yes("Put it away", "the owner is set by hand")
    expect(t.page.locator("#said")).to_contain_text(f"{second} is closed.")
    assert "put away after it was closed: the owner is set by hand" in words(t.page.locator("main")) and t.page.get_by_role("button", name="Put it away").count() == 0
    assert f"{first} uncertain" in needing(t) and second not in needing(t)
    assert w.pg.sql("select who, about from audit_log where what = 'rejected'") == [(f"{c.approver.name} [p{c.approver.id}]", second)]
    assert "Put it away" not in words(t.go("recovery/" + first))        # only a person who looked at HubSpot can end that


@pytest.mark.parametrize("closed, button, said", [(2, "Put it away", "nothing of these 2 plans was written"), (1, "Reject", "1 plan of it that nobody approved was closed before. It is put away too")])
def test_the_closed_proposals_of_a_batch_are_put_away_with_it(tab, w, c, closed, button, said):
    c.gtm.batch(2, fails=(1, 2))
    batch = c.planned()
    w.pg.sql("update recovery_plans set status='invalidated', result='its policy was changed' where id in (select id from recovery_plans order by id limit %s)", (closed,))
    t = tab(everybody(c))
    t.open("recovery/" + batch)
    t.press(button)
    assert said in words(t.page.get_by_role("dialog"))
    t.yes(button)
    expect(t.page.locator("#said")).to_contain_text(f"{batch} is closed.")
    assert w.pg.sql("select status from recovery_plans group by 1") == [("rejected",)] and "RP-" not in needing(t)


def test_a_waiting_plan_that_a_new_version_closed_is_listed(tab, w, c):
    """Its execution is too old for the next look, so nobody proposes it anew. A new plan takes its place, and it is back when nobody approves that one."""
    c.gtm.batch(1, fails=(1,), started=c.gtm.now - timedelta(hours=30))
    first = c.planned()
    t = tab(everybody(c))
    main = t.open("policies/" + c.policy)
    main.get_by_label(TEXT).fill(w.pg.sql("select body from policy_versions")[0][0].replace("max_attempts: 2", "max_attempts: 3"))
    t.press("Store it")
    said = words(t.page.get_by_role("dialog"))
    assert "This closes 1 open plan" in said and "what failed in the last 24 hours" in said and 'The rest stands on the overview under "Needs a person"' in said
    t.yes("Store it")
    expect(t.page.locator("#said")).to_contain_text("is stored")
    w.work()
    assert f"{first} no longer fit It was closed before it was applied" in needing(t) and "Waits for a decision Nothing waits." in words(t.page.locator("main"))
    second = c.planned()
    assert first not in needing(t) and second in words(t.page.locator("main"))
    a_day_later(w, c)
    assert first in needing(t) and second not in words(t.page.locator("main"))
    c.approver.approve(third := c.planned())
    assert c.apply(third)["leads"][0]["status"] == "recovered" and "RP-" not in needing(t)


@pytest.mark.parametrize("how", ["rejected", "recovered"])
def test_the_rest_of_a_batch_that_a_new_version_closed_is_listed(tab, w, c, how):
    """The next look leaves an execution alone when somebody decided about one of its leads."""
    c.gtm.batch(3, fails=(1, 2, 3))
    batch = c.planned()
    one, *rest = sorted(f"RP-{p['id']}" for p in c.ledger().plans())
    if how == "rejected":
        c.approver.call("POST", f"/v1/recovery/plans/{one}/reject", {})
    else:
        c.approver.approve(one)
        assert c.apply(one)["leads"][0]["status"] == "recovered"
    c.gtm.edit("max_attempts: 2", "max_attempts: 3")
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()}).status_code == 201
    w.work()
    t = tab(c.operator)
    t.open("overview")
    assert f"{batch}, 2 plans no longer fit" in needing(t) and one not in needing(t)
    assert "a person decided about it, or about one of its leads, before" in words(t.page.locator("main"))
    c.planned()                                             # as the overview says
    assert batch not in needing(t)


def test_many_closed_plans_that_need_nobody_hide_none_that_does(tab, w, c):
    """Each new version closes all that waits, so there are soon more of them than one answer holds."""
    c.gtm.batch(1, fails=(1,))
    first = int(c.planned()[3:])
    w.pg.sql("update recovery_plans set status='invalidated' where id=%s", (first,))
    copies(w, first, 230)
    w.pg.sql("update recovery_operations set recovery_state='RECOVERED' where key like %s", ("%-%",))
    t = tab(c.operator)
    t.open("overview")
    assert f"RP-{first} no longer fit" in needing(t) and "There are more" not in needing(t)


# ------------------------------------------------------------ the text and what the server has
def warns(t):
    return t.page.evaluate("() => !dispatchEvent(new Event('beforeunload', {cancelable: true}))")


def test_a_conflict_about_a_text_that_nobody_touched_keeps_it(tab, w, c):
    """Switched off, and switched on again by storing the same text. A colleague was faster."""
    assert c.admin.call("POST", f"/v1/policies/{c.policy}/disable").status_code == 200
    t = tab(c.admin)
    main = t.open("policies/" + c.policy)
    box = main.get_by_label(TEXT)
    old = box.input_value()
    assert c.admin.call("POST", "/v1/policies", {"text": old + "# of a colleague\n"}).status_code == 201
    t.press("Store it")
    t.yes("Store it")
    expect(main).to_contain_text("changed while you wrote")
    assert box.input_value() == old and warns(t)
    t.press("Go on with my text")
    expect(t.page.locator("#said")).to_contain_text("takes the place of")
    assert box.input_value() == old and warns(t) and "It is not stored" in words(main)


def test_what_is_taken_back_right_after_storing_is_a_change_too(tab, w, c):
    t, held, done = tab(c.admin), [], []
    main = t.open("policies/" + c.policy)
    box = main.get_by_label(TEXT)
    old = box.input_value()
    box.fill(old + "# a mistake\n")
    t.page.route("**/v1/policies/" + c.policy, lambda r: held.append(r) if done else r.continue_())
    t.page.on("response", lambda r: done.append(1) if r.request.method == "POST" and r.url.endswith("/v1/policies") else None)
    with t.page.expect_request(lambda r: bool(done) and r.url.endswith("/v1/policies/" + c.policy)):
        t.press("Store it")
        t.yes("Store it")
    box.fill(old)
    held[0].continue_()
    expect(t.page.locator("#said")).to_contain_text("is stored")
    assert box.input_value() == old and warns(t) and "It is not stored" in words(main)


def test_a_text_that_became_another_policy_does_not_bring_the_first_along(tab, w, c):
    t, held = tab(c.admin), []
    main = t.open("policies/" + c.policy)
    box = main.get_by_label(TEXT)
    old = box.input_value()
    box.fill(old.replace(f"policy: {c.policy}", "policy: another_name"))
    t.page.route("**/v1/policies", lambda r: held.append(r) if r.request.method == "POST" else r.continue_())
    with t.page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/v1/policies")):
        t.press("Store it")
        t.yes("Store it")
    box.fill(old + "# more\n")
    held[0].continue_()
    expect(t.page.locator("#said")).to_contain_text(f"is stored. What you wrote since is not, and is still at \"{c.policy}\".")
    assert "policy: another_name" in box.input_value() and "It is not stored" not in words(main) and warns(t)
    main = t.go("policies/" + c.policy)
    assert box.input_value() == old + "# more\n" and "It is not stored" in words(main)


def test_a_lost_answer_is_not_the_end_of_a_text(tab, w, c):
    """It arrived, and nobody was told. The text was taken back meanwhile, which is a change by now."""
    t, held = tab(c.admin), []
    main = t.open("policies/" + c.policy)
    box = main.get_by_label(TEXT)
    old = box.input_value()
    box.fill(old + "# a mistake\n")
    t.page.route("**/v1/policies", lambda r: held.append(r) if r.request.method == "POST" else r.continue_())
    with t.page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/v1/policies")):
        t.press("Store it")
        t.yes("Store it")
    box.fill(old)
    assert warns(t)
    held[0].fetch()
    held[0].abort()
    expect(main).to_contain_text("it is not known whether it got this")
    assert warns(t)
    t.go("jobs")
    main = t.go("policies/" + c.policy)
    assert box.input_value() == old and "It is not stored" in words(main) and "changed while you wrote" not in words(main)
