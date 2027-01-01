"""What a failed test of the console leaves behind (`browser_evidence.py`), shown with tests that fail on purpose."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
if not os.environ.get("DEXRAFLOW_REQUIRE_BROWSER"):
    pytest.importorskip("playwright")
from pg_server import owner_dsn  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
HERE = Path(__file__).resolve().parent
FAILS = '''
import threading, time
from test_server_console import browser, c, tab, w

def test_a_dialog_and_an_answer_that_never_comes(tab, w, c):
    tab(c.admin)                                    # never opened
    t = tab(c.operator)
    w.the_cookie = t.context.cookies()[0]["value"]
    print("THE COOKIE", w.the_cookie)
    t.open("overview")
    t.page.route("**/v1/jobs?**", lambda route: None)
    t.page.route("**/v1/policies", lambda route: route.fulfill(status=503, json={"detail": "busy"}, headers={"Retry-After": "2"}))
    t.page.evaluate("""() => { const as = {headers: {"X-Dexraflow-Console": "1"}}; fetch("/v1/policies", as); fetch("/v1/jobs?code=a-made-up-code&limit=5", as); console.log("said by the page");
        const it = document.createElement("dialog"); it.textContent = "Is this what you want?"; document.body.append(it); it.showModal(); }""")
    t.page.wait_for_timeout(300)
    with w.working():
        assert False, "on purpose"

def test_a_page_that_hangs(tab, w, c):
    t = tab(c.operator)
    t.open("overview")
    t.page.evaluate("() => { setTimeout(() => { const end = Date.now() + 14000; while (Date.now() < end); }, 0); }")
    t.page.get_by_role("button", name="Never there").click(timeout=500)

def test_what_only_shows_at_the_end(tab, w, c):
    t = tab(c.operator)
    t.open("overview")
    t.page.evaluate("() => console.error('something is wrong')")
    t.page.wait_for_timeout(100)

def test_that_is_well(tab, w, c):
    tab(c.operator).open("overview")
'''


@pytest.fixture(scope="module")
def failed(tmp_path_factory):
    """(what pytest printed, the folder)"""
    here = tmp_path_factory.mktemp("on-purpose")
    (here / "test_on_purpose.py").write_text(FAILS, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(HERE), str(HERE.parent)]), "DEXRAFLOW_TEST_EVIDENCE": str(here / "kept")}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "conftest", "--rootdir", str(here), "--basetemp", str(here / "tmp"), str(here / "test_on_purpose.py")],
                       cwd=here, env=env, capture_output=True, text=True, timeout=300)
    assert re.search(r"^2 failed, 2 passed, (\d+ warnings?, )?1 error in", r.stdout, re.M), r.stdout[-5000:] + r.stderr[-2000:]
    return r.stdout, here / "kept"


def test_each_tab_is_kept_as_it_was_when_the_test_failed(failed):
    said, kept = failed
    folder = kept / "test-a-dialog-and-an-answer-that-never-comes"
    assert f"is in {folder}" in said
    assert {f.name for f in folder.iterdir()} == {"call-program.txt", "call-tab1.txt", "call-tab1.png", "call-tab2.txt", "call-tab2.png"}
    text = (folder / "call-tab2.txt").read_text(encoding="utf-8")
    assert "/console/#overview" in text and "shows #overview, and is ready" in text and "== open as a dialog\nIs this what you want?" in text and "said by the page" in text and "Made-up customer" in text
    lines = {x.split()[-1].split("/v1/", 1)[1]: x for x in text.splitlines() if "/v1/" in x}
    assert "  503  " in lines["policies"] and " ms " in lines["policies"] and "no answer yet" in lines["jobs?code=...&limit=5"]
    assert (folder / "call-tab2.png").read_bytes()[:4] == b"\x89PNG"
    assert "SecurityError" not in said                      # a tab that was never opened does not add an error of its own


def test_the_server_is_looked_at_before_its_worker_is_told_to_end(failed):
    then, after = (failed[1] / "test-a-dialog-and-an-answer-that-never-comes" / "call-program.txt").read_text(encoding="utf-8").split("######## call")
    assert "######## then" in then and "(run)" in then and "== the database" in then and "never for more than 2 s" in then
    assert "(run)" not in after and "MainThread" in after


def test_a_page_that_hangs_does_not_stop_the_rest(failed):
    text = (failed[1] / "test-a-page-that-hangs" / "call-tab1.txt").read_text(encoding="utf-8")
    assert "(no answer after 3." in text and "/v1/recovery/plans" in text and "== the page as text" in text


def test_what_is_only_found_when_the_tabs_are_looked_through_is_kept_too(failed):
    said, kept = failed
    assert "something is wrong" in (kept / "test-what-only-shows-at-the-end" / "teardown-tab1.txt").read_text(encoding="utf-8")
    assert f"is in {kept / 'test-what-only-shows-at-the-end'}" in said and not (kept / "test-that-is-well").exists()


def test_no_header_and_no_cookie_is_kept(failed):
    said, kept = failed
    cookie = said.split("THE COOKIE ")[1].split()[0]
    texts = [f.read_text(encoding="utf-8") for f in kept.rglob("*.txt")]
    assert len(cookie) > 40 and len(texts) >= 6
    for text in texts:
        assert cookie not in text and "a-made-up-code" not in text and "uthorization:" not in text and "ookie:" not in text and "x-dexraflow" not in text.lower()
