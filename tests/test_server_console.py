"""The console in a real browser, against the real API. What a person sees is what the API said, whatever a lead, a workflow or a colleague is called."""
import json
import os
import re
import sys
import unicodedata
from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
if not os.environ.get("DEXRAFLOW_REQUIRE_BROWSER"):
    pytest.importorskip("playwright")
import browser_evidence  # noqa: E402
from batch_world import contact, lead  # noqa: E402
from console_world import Served  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from playwright.sync_api import Error, expect, sync_playwright  # noqa: E402
from server_world import Person  # noqa: E402
from test_server_reads import changed, left_out, said_by  # noqa: E402

from dexraflow import ui  # noqa: E402
from dexraflow.recovery import cli  # noqa: E402
from dexraflow.recovery import ledger as L  # noqa: E402
from dexraflow.recovery.batch import Batches  # noqa: E402
from dexraflow.server import jobs as J  # noqa: E402
from dexraflow.server import pages  # noqa: E402
from dexraflow.util import spelled  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
FILES = Path(pages.__file__).parent / "console"
SCREENS = ("overview", "recovery", "look", "jobs", "policies", "policies/-new", "connections", "targets", "keys", "history", "audit")


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Error:                   # the one of this very playwright is not on this computer. Another one does as well
            cache = next(x.parent for x in Path(p.chromium.executable_path).parents if x.name.startswith("chromium-"))
            found = sorted(x for x in cache.glob("chromium_headless_shell-*/*/chrome-headless-shell*") if x.stem == "chrome-headless-shell")
            if not found and not os.environ.get("DEXRAFLOW_REQUIRE_BROWSER"):
                pytest.skip("needs a browser: python -m playwright install chromium")
            b = p.chromium.launch(executable_path=found[-1])
        yield b
        b.close()


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = Served(tmp_path, monkeypatch)
    yield world
    world.close()


@pytest.fixture
def c(w):
    return w.ready()


class Tab:
    """One browser with one person in it. It notes everything that a page of the console must never do."""

    def __init__(self, browser, w, who=None, **more):
        self.w, self.said, self.sent = w, [], []
        self.context = browser.new_context(**{"viewport": {"width": 1280, "height": 900}, **more})
        self.context.set_default_timeout(8000)
        if who:
            self.context.add_cookies([w.session(who)])
        self.context.add_init_script("window.ran = []; addEventListener('securitypolicyviolation', (e) => window.ran.push('violation: ' + e.violatedDirective + ' ' + e.blockedURI))")
        self.page = self.context.new_page()
        self.page.on("console", lambda m: self.said.append(m.text) if m.type in ("error", "warning") and not m.text.startswith("Failed to load resource") else None)
        self.page.on("pageerror", lambda e: self.said.append(f"error in the page: {e}"))
        self.page.on("dialog", lambda d: (self.said.append(f"dialog: {d.message}"), d.dismiss()))
        self.page.on("request", lambda r: self.sent.append(r))
        browser_evidence.watch(self)

    def open(self, where=""):
        """The page, when it has its answer."""
        self.page.goto(f"{self.w.here}/console/#{where}")
        return self.there()

    def go(self, where):
        if self.page.url.endswith("#" + where):
            self.page.reload()
        self.page.evaluate("(to) => { location.hash = to; }", where)
        self.page.wait_for_function("(to) => document.getElementById('main').dataset.at === '#' + to", arg=where)
        return self.there()

    def there(self):
        self.page.wait_for_function("() => document.querySelector('main h1') && !document.querySelector('main').hasAttribute('aria-busy')")
        return self.page.locator("main")

    def press(self, name, **more):
        self.page.get_by_role("button", name=name, exact=True, **more).click()

    def yes(self, name, why=None):
        box = self.page.get_by_role("dialog")
        if why is not None:
            box.get_by_role("textbox").fill(why)
        box.get_by_role("button", name=name, exact=True).click()

    def asked(self, method="POST", part=""):
        return [r for r in self.sent if r.method == method and part in r.url]

    def good(self):
        assert not self.said and self.page.evaluate("window.ran") == []
        for r in self.sent:
            path = r.url.removeprefix(self.w.here)
            assert path != r.url, f"asked somebody else: {r.url}"
            assert not re.search(r"approve(\?|$)", path), "the console never approves"
            if path.startswith(("/v1/", "/auth/log")):
                assert r.headers.get("x-dexraflow-console") == "1", path
            if r.method == "POST":
                assert re.fullmatch(r"[0-9a-f]{32}", r.headers.get("idempotency-key", "")), path
        assert self.page.evaluate("async () => localStorage.length + sessionStorage.length + (await indexedDB.databases()).length + (await caches.keys()).length + document.cookie.length") == 0


@pytest.fixture
def tab(browser, w, request, tmp_path):
    """Give a browser to somebody. At the end of the test each is looked through."""
    with browser_evidence.closed(request.node.nodeid, tmp_path) as made:
        def new(who=None, **more):
            made.append(Tab(browser, w, who, **more))
            return made[-1]
        yield new


def words(place):
    return re.sub(r"\s+", " ", place.inner_text())


def everybody(c, *roles):
    """Somebody with all roles, so that every button is there."""
    return Person(c.world, c.tenant, "Kim Placeholder", roles or ("viewer", "operator", "approver", "admin"))


# ------------------------------------------------------------ how it is sent
def test_the_page_may_load_nothing_from_elsewhere(w):
    for path, kind in (("", "text/html; charset=utf-8"), ("app.js", "text/javascript; charset=utf-8"), ("style.css", "text/css; charset=utf-8"), ("mark.svg", "image/svg+xml"), ("mark-reversed.svg", "image/svg+xml")):
        r = w.client.get(f"/console/{path}")
        assert r.status_code == 200 and r.headers["content-type"] == kind, path
        assert r.headers["content-security-policy"] == ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        assert (r.headers["x-content-type-options"], r.headers["referrer-policy"], r.headers["cache-control"], r.headers["x-frame-options"]) == ("nosniff", "no-referrer", "no-store", "DENY")
    assert w.client.get("/console", follow_redirects=False).headers["location"] == "/console/"
    for path in ("other.js", "../api.py", "%2e%2e/api.py", "..%2fapi.py", "index.html"):
        r = w.client.get(f"/console/{path}")
        assert r.status_code == 404 and "problem+json" in r.headers["content-type"], path


def test_the_console_holds_nothing_that_could_run_or_keep_a_value():
    page, program, style = ((FILES / x).read_text() for x in ("index.html", "app.js", "style.css"))
    assert re.findall(r"<script[^>]*>", page) == ['<script src="app.js" defer>'] and not re.search(r"<style|\sstyle=|\son\w+=|https?:|//", page)
    assert not re.search(r"innerHTML|outerHTML|insertAdjacent|document\.write|createContextualFragment|DOMParser|\beval\b|new Function|localStorage|sessionStorage|indexedDB|document\.cookie|setAttribute\(.(on|style)|import\(|/approve", program)
    assert not re.search(r"https?://(?!n8n\.example\.com)", program) and not re.search(r"url\(|@import", style)


def test_a_character_is_spelled_as_python_does(tab, w):
    """The same for each one that exists. Which ones exist is a question of the Unicode version, and theirs can differ."""
    t = tab()
    t.open()
    odd = t.page.evaluate("() => Array.from({length: 0x110000}, (_, n) => n).filter((n) => spelled(String.fromCodePoint(n)) !== String.fromCodePoint(n))")
    mine = {n for n in range(0x110000) if spelled(chr(n)) != chr(n)}
    differ = set(odd) ^ mine
    assert len(mine) > 100_000 and not [hex(n) for n in differ if unicodedata.category(chr(n)) != "Cn" and n in mine] and all(unicodedata.category(chr(n)) == "Cn" or n not in mine for n in differ) and len(differ) < (10_000 if sys.version_info >= (3, 12) else 20_000)      # Python 3.11 knows the Unicode of 2021
    some = [n for n in (0, 9, 10, 13, 0x1B, 0x7F, 0x85, 0xA0, 0xAD, 0x34F, 0x200B, 0x202E, 0x2028, 0x2066, 0x2800, 0x3164, 0xFE0F, 0xFEFF, 0xE000, 0xE0001, 0xE0101, 0x1D173, 0x10FFFF, ord("a"), ord(" "), ord("\\"), 0x5D0, 0x1F600)]
    assert t.page.evaluate("(x) => x.map((n) => spelled(String.fromCodePoint(n)))", some) == [spelled(chr(n)) for n in some]
    assert t.page.evaluate("() => spelled('a\\ud800b')") == spelled("a\ud800b") == "a\\ud800b"


def test_every_word_for_a_state_is_known(tab, w):
    t = tab()
    t.open()
    known, runs, left = t.page.evaluate("() => [Object.keys(STANDS), Object.keys(RUNS), Object.keys(LEFT)]")
    from dexraflow.recovery.service import LEFT
    assert set(cli.STANDS_AT) | set(cli.COUNTED) <= set(known) and set(runs) == {J.QUEUED, J.RUNNING, J.PAUSED, J.FINISHED, J.FAILED, J.STOPPED} and set(left) == set(LEFT)


# ------------------------------------------------------------ signing in
def session(t, **said):
    t.page.route("**/v1/session", lambda r: r.fulfill(json={"signed_in": True, "name": "Pat Made-up", "project": None, "roles": [], "may_create": "off", "login": True, **said}))


def test_somebody_who_is_not_signed_in(tab, w):
    t = tab()
    main = t.open("recovery/RB-7")
    assert main.get_by_role("link", name="Sign in").get_attribute("href") == "/auth/login?back=%2Fconsole%2F%23recovery%2FRB-7" and not t.page.get_by_role("navigation").is_visible()
    assert not t.asked("GET", "/v1/recovery")               # nothing else is asked for
    session(t, signed_in=False, login=False)
    t.page.reload()
    assert "dexraflow login" in words(t.there())


def test_a_session_that_is_over_leads_to_the_login(tab, w, c):
    t = tab(c.operator)
    t.open("overview")
    w.pg.sql("delete from browser_sessions")
    main = t.go("recovery")
    expect(main).to_contain_text("Your session is over")
    assert main.get_by_role("link", name="Sign in").is_visible() and "Made-up customer" not in t.page.locator("body").inner_text()


def test_signing_out_ends_the_session_at_the_server(tab, w, c):
    t = tab(c.operator)
    t.open("overview")
    t.press("Sign out")
    expect(t.page.get_by_role("link", name="Sign in")).to_be_visible()
    assert w.pg.sql("select count(*) from browser_sessions")[0][0] == 0


@pytest.mark.parametrize("how", ["invite", "open", "off"])
def test_a_project_of_ones_own(tab, w, c, how):
    t, got = tab(c.admin), []
    session(t, may_create=how)

    def made(route):
        got.append(route.request.post_data_json)
        session(t, project={"customer": 7, "name": "Made-up project"}, roles=["viewer", "admin"])
        route.fulfill(status=201, json={"customer": 7, "name": "Made-up project", "person": "p9"})
    t.page.route("**/v1/projects", made)
    main = t.open()
    if how == "off":
        assert "projects cannot be made here" in words(main) and main.get_by_role("textbox").count() == 0
        return
    main.get_by_label("Name of the project").fill("Made-up project")
    assert main.get_by_label("Invite code").count() == (how == "invite")
    if how == "invite":
        t.press("Create the project")
        assert not got                                      # the browser says that the code is missing
        main.get_by_label("Invite code").fill("a-made-up-code")
    t.press("Create the project")
    expect(t.page.locator("#who")).to_contain_text("Made-up project")
    assert got == [{"name": "Made-up project", **({"invite": "a-made-up-code"} if how == "invite" else {})}]


def test_a_new_project_leads_to_its_connections_at_once(tab, w, c):
    """Not by way of the overview, which asks a dozen things one after the other: on a slow computer the button did nothing for five seconds and more."""
    t = tab(c.admin)
    session(t, may_create="open")
    t.page.route("**/v1/recovery/**", lambda route: None)       # these are never answered

    def made(route):
        t.page.unroute("**/v1/session")                         # from here on it is the real one, who has a project
        route.fulfill(status=201, json={"customer": c.tenant, "name": "Made-up customer", "person": c.admin.id})
    t.page.route("**/v1/projects", made)
    t.open().get_by_label("Name of the project").fill("Made-up customer")
    t.press("Create the project")
    expect(t.page.get_by_role("heading", name="Connections", level=1)).to_be_visible()
    expect(t.page.get_by_role("status")).to_have_text("The project is there.")
    assert t.page.url.endswith("/console/#connections") and not t.asked("GET", "/v1/recovery")


# ------------------------------------------------------------ the review
def shown_review(c, t, target):
    """(the lines of the command line, the words of the page)"""
    ledger, n = c.ledger(), int(target[3:])
    with ui.no_colour():
        if target.startswith("RP"):
            lines = cli.proposal(ledger.plan(n))
        else:
            engine = type("Engine", (), {"ledger": ledger})()
            b, many = ledger.batch(n), Batches(engine)
            lines = cli.batch_proposal(b, many.plans(b), many.code(b)[0], many.written(many.plans(b)))
    # A change stands in a table here: `field: old -> new` is three cells.
    lines = [y for x in said_by(lines) for y in (re.split(r": | -> ", x.strip()) if " -> " in x else [x.replace("Code of exactly this plan: ", "").replace("Code of exactly these plans, those that wait: ", "")])]
    return lines, words(t.go("recovery/" + target)).replace("“", '"')


def test_the_page_of_a_batch_shows_all_that_the_command_line_shows(tab, w, c):
    c.gtm.batch(5, fails=(2, 3, 5), leads=[lead(1), lead(2), lead(3, status="unheard of"), lead(4), lead(5, email="")])
    target = c.planned()
    t = tab(c.approver)
    t.open("overview")
    lines, page = shown_review(c, t, target)
    page = page.replace("Lead 5 Contact Stands at", "lead 5").replace("\t", " ")
    assert len(lines) > 40 and [x for x in left_out(lines, page) if x != "lead 5"] == []
    assert f"dexraflow recovery approve {target} --remote" in page and "It cannot be approved on this page" in page and "no conditional write" in page
    assert left_out(lines, page.replace("reminder", "")) and left_out(lines, page.replace("101", ""))            # it would be seen


def test_the_page_of_a_plan_shows_all_that_the_command_line_shows(tab, w, c):
    c.gtm.batch(1, fails=(1,))
    target = c.planned()
    t = tab(c.approver)
    t.open("overview")
    lines, page = shown_review(c, t, target)
    assert len(lines) > 15 and left_out(lines, page) == []
    row = t.page.get_by_role("row").filter(has_text="lead_score").first
    assert re.sub(r"\s+", " ", row.inner_text()) == 'lead_score empty "51"'
    c.approver.approve(target)
    page = shown_review(c, t, target)[1]
    assert "Approved by Sam Sample" in page and "approve RP" not in page


def test_there_is_no_way_to_approve_here(tab, w, c):
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    t = tab(everybody(c))
    main = t.open("recovery/" + target)
    names = [b.inner_text() for b in main.get_by_role("button").all()]
    assert names and "Reject" in names and not [n for n in names if re.search("approve", n, re.I)]
    assert not [r for r in t.sent if "approve" in r.url]


HOSTILE = {"image": '<img src=x onerror="window.ran.push(1)">', "script": "<script>window.ran.push(2)</script>", "quotes": "\"'`><svg/onload=window.ran.push(3)>", "turned": "invoice\u202egpj.exe\u2066", "hidden": "zero\u200bwidth\x1b[2J", "hebrew": "\u05d0\u05d1\u05d2"}


@pytest.mark.parametrize("which", HOSTILE)
def test_whatever_a_name_or_value_is_it_is_text(tab, w, which):
    bad = HOSTILE[which]
    c = w.ready("Made-up " + bad)
    boss = everybody(c)
    boss.name = bad
    w.pg.sql("update people set name = %s where id = %s", (bad, boss.id))
    said = '"' + spelled(json.dumps(bad, ensure_ascii=False))[1:-1] + '"'
    c.gtm.edit("one_of: [qualified, unqualified]", f"one_of: [qualified, unqualified, {json.dumps(bad)}]")
    text = c.gtm.path.read_text() + "\n# " + (bad if which != "hidden" else "a remark") + "\n"
    assert boss.call("POST", "/v1/policies", {"text": text}).status_code == 201
    c.gtm.batch(3, fails=(2, 3), leads=[lead(1), lead(2, status=bad), lead(3)], workflowName=bad)
    c.gtm.n8n.executions["7001"]["workflowData"]["name"] = bad
    j = c.job(boss, "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"})
    target = j["result"]["approve_with"]
    t = tab(boss)
    main = t.open("recovery/" + target)
    assert re.sub(r"\s+", " ", said) in words(main) or which == "hidden", words(main)      # the value that would be written, whole and in quotes
    assert spelled(bad) in t.page.locator("#who").inner_text() and spelled(bad)[:10] in words(main)
    assert main.locator("img, script, svg").count() == 0
    for where in ("overview", "recovery", "jobs", f"jobs/{j['id']}", "policies", f"policies/{c.policy}", "connections", "keys", "history", "audit"):
        t.go(where)
        body = t.page.locator("body").inner_text()
        assert not re.search("[\u202e\u2066\u200b\x1b]", body), where
        assert t.page.locator("main img, main script, main svg").count() == 0
    # The person may also turn it down with such a reason, and the next one reads it.
    t.go("recovery/" + target)
    t.press("Reject")
    t.yes("Reject", bad)
    expect(t.page.locator("main")).to_contain_text("rejected")
    t.go("history")
    assert not re.search("[\u202e\u2066\u200b\x1b]", t.page.locator("body").inner_text()) and t.page.evaluate("window.ran") == []


def test_an_error_text_is_text_too(tab, w, c):
    t = tab(c.operator)
    t.open("overview")
    t.page.route("**/v1/jobs*", lambda r: r.fulfill(status=409, json={"detail": HOSTILE["image"], "fix": "turn\u202e", "request_id": "req_<b>", "problems": [{"line": 1, "field": "<i>", "message": HOSTILE["script"]}]}))
    main = t.go("jobs")
    said = main.get_by_role("alert").inner_text()
    assert HOSTILE["image"] in said and "turn\\u202e" in said and "req_<b>" in said and HOSTILE["script"] in said and main.locator("img, b >> text=req").count() == 0


def test_the_old_and_the_new_value_do_not_change_places(tab, w, c):
    """Letters that run from right to left turn around what stands beside them in the same line, also an arrow."""
    c.gtm.edit("one_of: [qualified, unqualified]", "one_of: [qualified, unqualified, \u05d0\u05d1\u05d2]")
    c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()})
    c.gtm.batch(1, fails=(1,), leads=[lead(1, status="\u05d0\u05d1\u05d2")])
    target = c.planned()
    t = tab(c.approver)
    main = t.open("recovery/" + target)
    row = main.get_by_role("row").filter(has_text="qualification_status").first
    field, old, new = (row.locator("td").nth(i).bounding_box() for i in range(3))
    assert field["x"] < old["x"] < new["x"] and row.locator("ins bdi").inner_text() == '"\u05d0\u05d1\u05d2"' and row.locator("td").nth(1).inner_text().strip() == "empty"


def test_a_very_long_value_stays_in_its_place(tab, w, c):
    long = "a" * 1000                                       # a longer one is never proposed
    c.gtm.edit("one_of: [qualified, unqualified]", f"one_of: [qualified, unqualified, {long}]")
    c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()})
    c.gtm.batch(1, fails=(1,), leads=[lead(1, status=long)])
    target = c.planned()
    for width in (375, 1280):
        t = tab(c.approver, viewport={"width": width, "height": 800})
        said = t.open("recovery/" + target).inner_text()
        assert long in said.replace("\n", "")          # all of it: nobody decides about a part
        assert t.page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_a_purged_plan_is_said_to_be_empty(tab, w, c):
    from dexraflow.server import worker as W
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "made-up"})
    assert W.purge(w.pg.worker, w.pg.schema, c.tenant, 90, lambda: c.gtm.now + timedelta(days=200)) > 0
    t = tab(everybody(c))
    main = t.open("recovery/" + target)
    assert words(main).count("The values of this plan were removed") == 3
    assert main.get_by_role("button").count() == 0
    plan = c.approver.call("GET", f"/v1/recovery/batches/{target}").json()["plans"][0]["id"]
    assert "The values of this plan were removed" in words(t.go("recovery/" + plan))
    for where in ("recovery", "history", "overview"):
        t.go(where)


def test_a_hundred_leads(tab, w):
    c = w.ready(size=100)
    c.gtm.batch(100, fails=tuple(range(2, 101)))
    target = c.planned()
    t = tab(c.approver, viewport={"width": 375, "height": 800})
    main = t.open("recovery/" + target)
    assert main.locator("article").count() == 100 and "contact 1100" in words(main) and f"{contact(57, lead(57))}" in words(main)
    assert t.page.evaluate("document.documentElement.scrollWidth <= innerWidth") and "these 100 plans" in words(main)


def test_leads_without_a_plan_say_why(tab, w, c):
    c.gtm.batch(3, fails=(2, 3), leads=[lead(1), lead(2), lead(3, email="")])
    t = tab(c.approver)
    main = t.open("recovery/" + c.planned())
    row = main.get_by_role("table", name="Leads without a plan").get_by_role("row").nth(1)
    assert "not known" in row.inner_text() and "it has no email address" in row.inner_text()


def test_too_late_to_approve(tab, w, c):
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    c.gtm.now += timedelta(hours=25)
    t = tab(c.approver)
    main = t.open("recovery/" + target)
    assert "too late to approve" in words(main) and "--remote" not in words(main) and "expired" in words(main)
    assert "Nothing waits." in words(t.go("overview"))


# ------------------------------------------------------------ deciding, and carrying it out
def test_rejecting_with_a_reason(tab, w, c):
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    t = tab(c.approver)
    t.open("recovery/" + target)
    t.press("Reject")
    t.yes("Go back")
    assert not t.asked()                                    # nothing happened yet
    t.press("Reject")
    t.page.keyboard.press("Escape")
    expect(t.page.get_by_role("dialog")).to_have_count(0)
    assert not t.asked()
    t.press("Reject")
    t.yes("Reject", "made-up reason")
    expect(t.page.locator("main")).to_contain_text("made-up reason")
    assert {p["status"] for p in c.ledger().plans()} == {L.REJECTED} and t.page.get_by_role("button", name="Reject").count() == 0
    assert "made-up reason" in words(t.go("history")) and "rejected" in words(t.page.locator("main"))


def test_applying_and_following_the_job(tab, w, c):
    c.gtm.batch(4, fails=(2, 3, 4))
    target = c.planned()
    c.approver.approve(target)
    t = tab(everybody(c, "viewer", "operator", "approver"))
    main = t.open("recovery/" + target)
    assert main.get_by_role("button", name="Cancel the approval").is_visible()
    t.press("Apply what was approved")
    t.yes("Apply")
    expect(main).to_contain_text("waits for a worker")
    assert "#jobs/" in t.page.url
    with w.working():
        expect(main).to_contain_text("4 recovered", timeout=30_000)
        expect(main.get_by_role("button", name="Stop it")).to_have_count(0, timeout=30_000)
    said = words(main)
    assert "That a job is finished does not mean that every lead is recovered." in said
    done = words(t.go("recovery/" + target))
    assert "4 recovered" in done and t.page.get_by_role("link", name="Apply").count() == 0 and "apply what was approved" in done            # the job is found again


def test_what_needs_a_person_is_marked(tab, w, c):
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    (first, second, _) = c.approver.call("GET", f"/v1/recovery/batches/{target}").json()["waiting"]
    w.pg.sql("update recovery_plans set status = 'unresolved' where id = %s", (int(first[3:]),))
    w.pg.sql("update recovery_plans set status = 'applying' where id = %s", (int(second[3:]),))
    t = tab(everybody(c))
    main = t.open("overview")
    assert "Nobody knows whether this was written" in words(main) and "is not verified yet" in words(main)
    main = t.go("recovery/" + target)
    assert "Nobody knows whether this was written" in words(main)
    main = t.go("recovery/" + second)
    t.press("Close it as uncertain")
    assert "Look at the services first" in words(t.page.get_by_role("dialog"))
    t.yes("Close it", "looked at it")
    expect(main).to_contain_text("close what was interrupted")
    with w.working():
        expect(main).to_contain_text("Closed as uncertain", timeout=20_000)


def test_stopping_a_job(tab, w, c):
    c.gtm.batch(3, fails=(2, 3))
    job = c.operator.call("POST", "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"}).json()["id"]
    t = tab(c.operator)
    main = t.open(f"jobs/{job}")
    t.press("Stop it")
    expect(main).to_contain_text("The job ended before it was done")
    assert main.get_by_role("button", name="Stop it").count() == 0


def test_looking_at_an_execution(tab, w, c):
    c.gtm.batch(3, fails=(2, 3))
    t = tab(c.operator)
    main = t.open("look")
    with w.working():
        t.press("Only look")
        assert not t.asked()                                # the number is missing
        main.get_by_label("Number of the execution in n8n").fill("7001")
        t.press("Only look")
        expect(main).to_contain_text("it is missing", timeout=20_000)
        assert "Nothing was proposed" in words(main) and not [r for r in t.asked() if r.url.endswith("/plans")]
        t.go("look")
        main.get_by_label("Number of the execution in n8n").fill("7001")
        t.press("Look, and make a plan")
        main.get_by_role("link", name="RB-1").click()
        expect(main.get_by_role("heading", level=1)).to_have_text("RB-1")


def test_a_failed_job_says_why(tab, w, c):
    t = tab(c.operator)
    c.job(c.operator, "/v1/recovery/plans", {"policy": c.policy, "execution": "404404"})
    n = c.operator.call("GET", "/v1/jobs?kind=plan").json()["jobs"][0]["id"]
    main = t.open(f"jobs/{n}")
    assert "The job failed" in words(main) and re.search(r"Code DX\d+", words(main))


# ------------------------------------------------------------ how it asks
def test_the_same_thing_again_is_the_same_request(tab, w, c):
    c.gtm.batch(3, fails=(2, 3))
    c.approver.approve(c.planned())
    t = tab(c.operator)
    t.open("recovery/RB-1")
    lost = []

    def lose(route):
        lost.append(route.fetch())                          # the server did it, and the answer is lost
        route.abort()
    t.page.route("**/apply", lose, times=1)
    t.press("Apply what was approved")
    t.yes("Apply")
    expect(t.page.get_by_role("alert")).to_contain_text("it is not known whether it got this")
    t.press("Apply what was approved")
    t.yes("Apply")
    expect(t.page.locator("main")).to_contain_text("waits for a worker")
    keys = [r.headers["idempotency-key"] for r in t.asked("POST", "/apply")]
    assert len(keys) == 2 and len(set(keys)) == 1 and w.pg.sql("select count(*) from jobs where kind = 'apply'")[0][0] == 1
    t.go("recovery/RB-1")                                   # and once it was answered, the next one is a new request
    t.press("Apply what was approved")
    with t.page.expect_request("**/apply"):                 # the page of the batch says "waits for a worker" too, of the first job
        t.yes("Apply")
    expect(t.page.locator("h1")).to_contain_text("Job")
    assert len({r.headers["idempotency-key"] for r in t.asked("POST", "/apply")}) == 2


def test_it_waits_as_long_as_the_server_says(tab, w, c):
    t, at = tab(c.operator), []

    def busy(route):
        at.append(t.page.evaluate("performance.now()"))
        route.fulfill(status=429, headers={"Retry-After": "1"}, json={"detail": "Too many requests", "fix": "Wait.", "request_id": "req_made_up", "reason": "too_many_requests"})
    t.open("overview")
    t.page.route("**/v1/jobs*", busy)
    main = t.go("jobs")
    said = main.get_by_role("alert").inner_text()
    assert len(at) == 3 and all(b - a >= 990 for a, b in zip(at, at[1:])) and "Too many requests" in said and "Wait." in said and "req_made_up" in said
    t.page.unroute("**/v1/jobs*")
    t.press("Try again")
    expect(main).to_contain_text("look for failed executions")


def test_one_request_after_the_other(tab, w, c):
    t = tab(everybody(c))
    now, most = [0], [0]
    t.page.on("request", lambda r: "/v1/" in r.url and (now.__setitem__(0, now[0] + 1), most.__setitem__(0, max(most[0], now[0]))))
    for done in ("requestfinished", "requestfailed"):
        t.page.on(done, lambda r: "/v1/" in r.url and now.__setitem__(0, now[0] - 1))
    for where in SCREENS:
        t.open(where) if where == "overview" else t.go(where)
    for where in SCREENS * 2:                               # somebody who clicks faster than the server answers
        t.page.evaluate("(to) => { location.hash = to; }", where)
    t.page.wait_for_function("() => document.querySelector('main').dataset.at === '#audit' && !document.querySelector('main').hasAttribute('aria-busy')")
    assert most[0] == 1 and "Audit log" == t.page.locator("h1").inner_text()


def test_a_problem_says_what_to_do_and_its_number(tab, w, c):
    t = tab(c.operator)
    main = t.open("recovery/RB-999")
    said = main.get_by_role("alert").inner_text()
    assert "There is no such thing in this project" in said and "Check the number." in said and re.search(r"req_[0-9a-f]{16}", said)
    for odd in ("recovery/%3Cimg%3E", "recovery/../../v1/me", "jobs/1%2Fcancel", "%", "__proto__", "constructor/x", "policies/%2e%2e%2fjobs"):
        t.page.evaluate("(to) => { location.hash = to; }", odd)
        t.there()
    assert not t.asked()


# ------------------------------------------------------------ what a customer sets up
def test_connecting_and_disconnecting(tab, w, c):
    t = tab(c.admin)
    c.gtm.batch(3, fails=(2, 3))
    c.planned()                                             # with it the worker has opened both
    main = t.open("connections")
    n8n, lemlist = (main.locator("section").filter(has=t.page.get_by_role("heading", name=x, exact=True)) for x in ("n8n", "lemlist"))
    assert "yes" in n8n.inner_text() and "Not connected." in lemlist.inner_text() and "made-up-n8n-key" not in t.page.content()
    lemlist.get_by_label("Id of the team").fill("tea_madeup")
    lemlist.get_by_label("Key", exact=True).fill("a-made-up-lemlist-key")
    assert lemlist.get_by_label("Key", exact=True).get_attribute("type") == "password"
    lemlist.get_by_role("button", name="Connect lemlist").click()
    expect(lemlist).to_contain_text("tea_madeup")
    assert "not yet" in lemlist.inner_text() and "a-made-up-lemlist-key" not in t.page.content() + t.page.url and "lemlist" in words(t.go("overview"))
    t.go("connections")
    lemlist.get_by_role("button", name="Disconnect").click()
    t.yes("Disconnect")
    expect(lemlist).to_contain_text("Not connected.")
    assert [x["service"] for x in c.admin.call("GET", "/v1/connections").json()["connections"]] == ["hubspot", "n8n"]


def test_the_key_of_n8n_is_refused_with_a_reason(tab, w, c):
    t = tab(c.admin)
    main = t.open("connections")
    n8n = main.locator("section").filter(has=t.page.get_by_role("heading", name="n8n", exact=True))
    n8n.get_by_text("Replace the address or the key").click()
    n8n.get_by_label("Address of its API").fill("not an address")
    n8n.get_by_label("Key", exact=True).fill("a-made-up-key-of-n8n")
    n8n.get_by_role("button", name="Replace the connection").click()
    expect(n8n.get_by_role("alert")).to_contain_text("This is not the address of an n8n API")
    assert n8n.get_by_label("Address of its API").input_value() == "not an address"           # what was typed stays


def test_checking_a_connection(tab, w, c):
    t = tab(c.admin)
    t.page.route("**/v1/connections/n8n/check", lambda r: r.fulfill(status=202, json={"id": 77, "kind": "check"}))
    t.page.route("**/v1/jobs/77", lambda r: r.fulfill(json={"id": 77, "kind": "check", "status": "finished", "request": {"service": "n8n"}, "started_by": "Al Invented", "created_at": "2026-12-01T10:00:00+00:00", "finished_at": None, "stop_asked_by": "", "result": {}}))
    main = t.open("connections")
    main.locator("section").filter(has=t.page.get_by_role("heading", name="n8n", exact=True)).get_by_role("button", name="Check it now").click()
    expect(main).to_contain_text("The key opened the account.")


def test_hubspot_with_its_own_login(tab, w, c):
    t, got = tab(c.admin), []
    c.admin.call("DELETE", "/v1/connections/hubspot")
    t.page.route("**/v1/connections/hubspot/pending", lambda r: r.fulfill(json={"service": "hubspot", "account": "4242", "shown": "made-up.example.com <b>", "scopes": ["crm.objects.contacts.read"], "missing": ["crm.objects.owners.read"], "ends_at": "2026-12-01T10:10:00+00:00"}))
    t.page.route("**/v1/connections/hubspot/confirm", lambda r: (got.append(r.request.post_data_json), r.fulfill(json={"service": "hubspot"})))
    main = t.open("connections")
    said = words(main)
    assert "Is this your HubSpot account?" in said and "made-up.example.com <b>" in said and "crm.objects.owners.read" in said and not got     # nothing without a person's word
    t.press("Yes, connect this account")
    expect(t.page.locator("#said")).to_contain_text("HubSpot is connected.")
    assert got == [{"account": "4242"}]


@pytest.mark.parametrize("to", ["https://login.example.com/x", "javascript:window.ran.push(1)", "http://app.hubspot.com/oauth", "https://app.hubspot.com.example.com/", "https://example.com/?app.hubspot.com"])
def test_only_hubspots_own_login_is_opened(tab, w, c, to):
    t = tab(c.admin)
    t.page.route("**/v1/connections/hubspot/login", lambda r: r.fulfill(json={"go": to}))
    main = t.open("connections")
    main.get_by_role("button", name="Connect again with HubSpot's login").click()
    expect(main.get_by_role("alert")).to_contain_text("another address than HubSpot's login")
    assert t.page.url.startswith(w.here)


def test_a_side_question_that_fails_does_not_take_the_page_away(tab, w, c):
    t = tab(c.admin)
    t.page.route("**/v1/connections/hubspot/pending", lambda r: r.fulfill(status=403, json={"detail": "made-up refusal", "request_id": "req_x"}))
    main = t.open("connections")
    assert "made-up refusal" in main.get_by_role("alert").inner_text() and main.get_by_role("button", name="Check it now").count() == 2


def test_what_a_connection_lacks_is_said(tab, w, c):
    t = tab(c.admin)
    t.page.route("**/v1/connections", lambda r: r.fulfill(json={"connections": [{"service": "hubspot", "address": "4242", "by": "Al Invented", "at": "2026-12-01T10:00:00+00:00", "confirmed": True, "kind": "oauth", "missing": ["crm.objects.owners.read"], "broken": "2026-12-01T10:00:00+00:00"}]}))
    said = words(t.open("connections"))
    assert "Missing: crm.objects.owners.read" in said and "does not accept this login any more" in said


def test_hubspots_login_is_opened(browser, w, c):
    t = Tab(browser, w, c.admin)
    t.page.route("**/v1/connections/hubspot/login", lambda r: r.fulfill(json={"go": "https://app-eu1.hubspot.com/oauth/authorize?state=made-up"}))
    t.context.route("https://*.hubspot.com/**", lambda r: r.fulfill(body="the made-up login of HubSpot"))
    t.open("connections").get_by_role("button", name="Connect again with HubSpot's login").click()
    t.page.wait_for_url("https://app-eu1.hubspot.com/**")
    t.context.close()


def test_without_a_login_at_hubspot_there_is_the_key(tab, w, c):
    t = tab(c.admin)
    t.page.route("**/v1/connections/hubspot/login", lambda r: r.fulfill(status=409, json={"detail": "Not offered here", "reason": "service_not_offered", "request_id": "req_x"}))
    main = t.open("connections")
    main.get_by_role("button", name="Connect again with HubSpot's login").click()
    expect(main.get_by_role("alert")).to_contain_text("This server has no login at HubSpot.")
    expect(main.get_by_label("Number of the account")).to_be_focused()


def test_where_it_may_write_cannot_be_changed_here(tab, w, c):
    t = tab(everybody(c))
    main = t.open("targets")
    assert "4242" in words(main) and "The operator of this server sets them" in words(main) and main.get_by_role("button").count() + main.get_by_role("textbox").count() == 0


def test_a_policy_is_checked_and_stored(tab, w, c):
    c.gtm.batch(3, fails=(2, 3))
    c.planned()
    text = c.gtm.path.read_text()
    t = tab(c.admin)
    main = t.open("policies/" + c.policy)
    area = main.get_by_label("Text of the policy")
    assert area.input_value() == text
    area.fill(text.replace("mode: approval_required", "mode: by_itself"))
    t.press("Check it")
    expect(main).to_contain_text("This is not a policy yet")
    line = next(i for i, x in enumerate(text.splitlines(), 1) if x.startswith("mode:"))
    assert f"Line {line}:" in words(main) and t.page.evaluate("document.activeElement.value.slice(document.activeElement.selectionStart, document.activeElement.selectionEnd)").startswith("mode: by_itself")
    assert t.page.evaluate("document.activeElement.scrollTop") < 60          # and it is in sight
    t.press("Store it")                                     # it is checked first, and never sent
    expect(main).to_contain_text("This is not a policy yet")
    area.fill(changed(text))
    t.press("Store it")
    assert "This closes 3 open plans" in words(t.page.get_by_role("dialog"))
    t.yes("Go back")
    assert not [r for r in t.asked() if r.url.endswith("/v1/policies")] and len(c.ledger().plans(L.WAITING)) == 3
    t.press("Store it")
    t.yes("Store it")
    expect(t.page.locator("#said")).to_contain_text("is stored")
    assert not c.ledger().plans(L.WAITING) and main.get_by_role("table", name="Versions").get_by_role("row").count() == 3
    t.press("Switch it off")
    t.yes("Switch it off")
    expect(main.get_by_role("button", name="Switch it off")).to_have_count(0)
    assert not c.admin.call("GET", f"/v1/policies/{c.policy}").json()["enabled"]


def test_the_first_policy(tab, w):
    c = w.ready()
    t = tab(c.admin)
    main = t.open("policies/-new")
    main.get_by_label("Text of the policy").fill(c.gtm.path.read_text().replace(f"policy: {c.policy}", "policy: another_one", 1))
    t.press("Store it")
    t.yes("Store it")
    expect(main.get_by_role("heading", level=1)).to_have_text("another_one")


def test_characters_that_do_not_show_are_named(tab, w, c):
    t = tab(c.admin)
    main = t.open("policies/-new")
    main.get_by_label("Text of the policy").fill(c.gtm.path.read_text() + "# fine\u202e\u200b\n")
    t.press("Check it")
    expect(main).to_contain_text("characters that do not show")
    assert "# fine\\u202e\\u200b" in words(main)


# ------------------------------------------------------------ people and keys
def test_a_key_is_shown_once(tab, w, c):
    t = tab(everybody(c))
    w.pg.sql("update people set signing_key = '' where name = 'Kim Placeholder'")
    main = t.open("keys")
    people = main.get_by_role("table", name="People")
    assert ["no signing key yet" in people.get_by_role("row").filter(has_text=x).inner_text() for x in ("Sam Sample", "Kim Placeholder", "Jo Placeholder")] == [False, True, False]
    assert [x.get_attribute("value") for x in main.get_by_role("checkbox").all()] == ["viewer", "operator", "events"]         # a program never approves
    assert f"This project has the number {c.tenant} there" in main.inner_text()                # whoever runs the server needs it for every command
    main.get_by_label("Name").fill("a made-up program")
    main.get_by_role("checkbox", name="operator").check()
    t.press("Make the key")
    key = main.locator("code", has_text="dxk_").inner_text()
    assert main.get_by_text("There is no key yet.").count() == 0
    assert w.client.get("/v1/me", headers={"Authorization": f"Bearer {key}"}).json()["program"] and key not in t.page.url
    t.press("I have it")
    expect(main.get_by_role("table", name="API keys")).to_contain_text("a made-up program")
    assert key not in t.page.content()
    t.go("overview")
    t.go("keys")
    assert key not in t.page.content()
    t.press("Turn it off")
    t.yes("Turn it off")
    expect(main).to_contain_text("turned off")
    assert w.client.get("/v1/me", headers={"Authorization": f"Bearer {key}"}).status_code == 401


def test_who_may_only_read_gets_no_buttons(tab, w, c):
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    t = tab(Person(w, c.tenant, "Vic Invented", ("viewer",)))
    t.open("overview")
    for where in (*SCREENS, "recovery/" + target, "policies/" + c.policy):
        if where == "policies/-new":
            continue
        main = t.go(where)
        assert [x.inner_text() for x in main.get_by_role("button").all() if x.inner_text() != "Copy"] == [] and main.get_by_role("textbox").count() == 0, where
        assert main.get_by_role("alert").count() == 0, where
    assert not t.asked()


def test_no_approver_and_paused_are_said_first(tab, w):
    c = w.ready()
    w.admin.set_roles(c.tenant, c.approver.id, ["viewer"], w.settings.journal)
    t = tab(c.admin)
    assert "This project has no approver yet" in words(t.open("overview"))
    w.admin.pause(c.tenant, True)
    t.go("jobs")
    assert "This project is paused" in words(t.go("overview"))


def test_the_last_look_is_told(tab, w, c):
    c.gtm.batch(3, fails=(2, 3), leads=[lead(1), lead(2), lead(3, email="")])
    t = tab(c.operator)
    assert "Dexraflow has not looked yet." in words(t.open("overview"))
    w.work()
    t.go("jobs")
    main = t.go("overview")
    assert "Looked 1 Dec 2026, 10:00 UTC." in words(main) and "RB-1" in words(main) and "until 2 Dec 2026, 10:00 UTC" in words(main)
    w.pg.sql("update jobs set result = %s where kind = 'detect'", (json.dumps({"problem": "n8n did not answer", "code": "DX502", "looked_at": "2026-12-01T10:00:00+00:00"}),))
    t.go("jobs")
    assert "it is not known whether something has to be recovered" in words(t.go("overview"))


def test_older_ones_are_a_button_away(tab, w, c):
    for n in range(105):
        w.pg.sql("insert into audit_log (tenant, who, what, about) values (%s, 'Al Invented', %s, '')", (c.tenant, f"made_up_{n}"))
    t = tab(c.admin)
    main = t.open("audit")
    assert "made up 104" in words(main) and "made up 0 " not in words(main) + " "
    t.press("Show older ones")
    expect(main).to_contain_text("made up 0")
    assert main.get_by_role("button", name="Show older ones").count() == 0


# ------------------------------------------------------------ for everybody
@pytest.mark.parametrize("width", [375, 1280])
def test_each_screen_fits_and_can_be_used_without_a_mouse(tab, w, c, width):
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    t = tab(everybody(c), viewport={"width": width, "height": 800})
    t.open("recovery")
    for where in (*SCREENS, "recovery/" + target, f"recovery/RP-{c.ledger().plans()[0]['id']}", "policies/" + c.policy, "jobs/1"):
        main = t.go(where)
        assert t.page.evaluate("document.documentElement.scrollWidth <= innerWidth"), where
        assert main.get_by_role("alert").count() == 0, where
        assert t.page.evaluate("document.activeElement.tagName") == "H1", where                      # a screen reader begins at the new page
        assert t.page.evaluate("""() => [...document.querySelectorAll('input, select, textarea')].filter((x) => !x.labels.length).length
            + [...document.querySelectorAll('button, a')].filter((x) => !x.textContent.trim()).length + (document.querySelectorAll('h1').length - 1) + [...document.querySelectorAll('[id]')].length - new Set([...document.querySelectorAll('[id]')].map((x) => x.id)).size""") == 0, where
        assert t.page.title().endswith("- Dexraflow")
    menu = t.page.get_by_role("button", name="Menu")
    assert menu.is_visible() == (width == 375)
    if width == 375:
        assert not t.page.get_by_role("navigation").is_visible()
        menu.press("Enter")
        t.page.get_by_role("link", name="Policies").press("Enter")
        expect(t.page.locator("h1")).to_have_text("Policies")
        assert not t.page.get_by_role("navigation").is_visible()
    t.page.reload()
    t.there()
    t.page.keyboard.press("Tab")
    assert t.page.evaluate("document.activeElement.id") == "skip"
    t.page.keyboard.press("Enter")
    assert t.page.evaluate("document.activeElement.id") == "main"


def light(colour):
    def one(x):
        x = int(x, 16) / 255
        return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4
    return 0.2126 * one(colour[1:3]) + 0.7152 * one(colour[3:5]) + 0.0722 * one(colour[5:7])


def test_every_text_can_be_read_on_its_ground():
    style = (FILES / "style.css").read_text()
    for theme in re.findall(r":root \{(.*?)\}", style, re.S):
        c = dict(re.findall(r"--([\w-]+): (#[0-9a-f]{6})", theme))
        for ink, ground in [("ink", "surface"), ("ink", "raised"), ("ink", "sunken"), ("muted", "surface"), ("muted", "raised"), ("muted", "sunken"), ("brand", "surface"), ("brand", "raised"), ("brand", "soft"), ("on-brand", "brand"),
                            ("good", "good-soft"), ("signal-ink", "signal-soft"), ("bad", "bad-soft"), ("bad", "raised")]:
            a, b = sorted((light(c[ink]), light(c[ground])), reverse=True)
            assert (a + 0.05) / (b + 0.05) >= 4.5, (ink, ground, round((a + 0.05) / (b + 0.05), 2))

