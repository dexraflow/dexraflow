"""The two names in a real browser: what the console says about the other one, and that a page of one name gets nothing at the other. The names end in .localhost, which a browser finds
on its own computer, and a browser counts both as one site, as it does with app.example.com and api.example.com."""
import os
import socket
import threading
import time

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
if not os.environ.get("DEXRAFLOW_REQUIRE_BROWSER"):
    pytest.importorskip("playwright")
import hubspot_world as H  # noqa: E402
import test_server_console as TC  # noqa: E402
import test_server_journey as TJ  # noqa: E402
import test_server_web as TW  # noqa: E402
import uvicorn  # noqa: E402
from console_world import Served  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from playwright.sync_api import expect  # noqa: E402
from test_server_journey import browser  # noqa: E402, F401

from dexraflow.server import run  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
API = "https://api.example.com"


class TwoNames(TJ.Hosted):
    """The hosted server, and in front of it what the real program puts there."""

    def __init__(self, tmp_path, patch):
        super().__init__(tmp_path, patch)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port, self.asked = s.getsockname()[1], []
        self.here, self.api = f"https://app.dexraflow.localhost:{port}", f"https://api.dexraflow.localhost:{port}"
        for place, name, value in ((TW, "HERE", self.here), (H, "BACK", self.here + "/connect/hubspot/callback")):
            patch.setattr(place, name, value)
        TW.with_console(self, self.here, api_url=self.api)
        front = run.Named(self.app, *({x.removeprefix("https://")} if i in (0, 3) else x for i, x in enumerate((self.here, self.here, self.api, self.api))))

        async def seen(scope, receive, send):
            sent = {k.decode(): v.decode() for k, v in scope["headers"]}
            self.asked.append((sent["host"], scope["method"], scope["path"], sent.get("cookie", "")))
            await front(scope, receive, send)
        self.second = uvicorn.Server(uvicorn.Config(seen, log_level="error", lifespan="off", ws="none", http="h11", ssl_certfile=str(self.pem), ssl_keyfile=str(self.pem)))
        self.also = threading.Thread(target=lambda: self.second.run(sockets=[s]), daemon=True)
        self.also.start()
        while not self.second.started:
            time.sleep(0.01)

    def close(self):
        self.second.should_exit = True
        self.also.join(10)
        super().close()


def test_a_page_of_one_name_gets_nothing_at_the_other(browser, tmp_path, monkeypatch):      # noqa: F811
    w = TwoNames(tmp_path, monkeypatch)
    monkeypatch.setattr(TJ.Elsewhere, "world", w)
    monkeypatch.setattr(TJ.Elsewhere, "people", [("Al Invented", "al-1")])
    t = None
    try:
        t = TJ.Tab(browser, w)
        t.open()
        t.sign_in("Al Invented")
        assert "Al Invented" in t.page.locator("body").inner_text()
        t.good()                                    # the console works, and asked only its own name
        cookie, = [k for k in t.context.cookies() if k["name"] == TW.SESSION]
        assert (cookie["domain"], cookie["sameSite"], cookie["secure"], cookie["httpOnly"]) == ("app.dexraflow.localhost", "Strict", True, True)

        # From a page of the console: neither with its session, nor with a login that somebody put into it
        ask = "async ([to, how]) => { try { const r = await fetch(to, how); return [r.type, r.status, await r.text()]; } catch (e) { return e.name; } }"
        w.asked.clear()
        assert t.page.evaluate(ask, [w.here + "/v1/me", {"headers": {"Authorization": "Bearer dxk_made_up"}}])[1] == 421
        assert t.page.evaluate("document.querySelector('main') !== null")
        # The name for programs has no page, and gets no cookie
        r = t.page.goto(w.api + "/console/")
        assert r.status == 421 and w.here in r.json()["fix"]
        r = t.page.goto(w.api + "/v1/me")
        assert r.status == 401
        for to in (w.api + "/v1/me", w.here + "/v1/me"):           # and a page there, if there ever is one, reads nothing of either
            got = t.page.evaluate(ask, [to, {"credentials": "include", "headers": {"X-Dexraflow-Console": "1"}}])
            assert got == "TypeError" or got[1] == 401, to
        for to in (w.here + "/v1/keys", w.here + "/auth/logout"):  # nor does it write there: its Origin is another one
            t.page.evaluate(ask, [to, {"method": "POST", "mode": "no-cors", "credentials": "include", "body": "{}"}])
        assert ("app.dexraflow.localhost" in {h.split(":")[0] for h, *_ in w.asked}) and not [x for x in w.asked if x[0].startswith("api.") and x[3]], w.asked
        assert not w.pg.sql("select 1 from api_keys")
        t.page.goto(w.here + "/console/")
        assert "Al Invented" in t.there().page.locator("body").inner_text()          # still signed in
    finally:
        if t:
            t.context.close()
        w.close()


# ---------------------------------------------------------------- what the console says
@pytest.fixture
def served(tmp_path, monkeypatch):
    world = Served(tmp_path, monkeypatch)
    yield world
    world.close()


def test_the_console_names_the_address_for_programs(browser, served):       # noqa: F811
    w, c = served, served.ready()
    c.gtm.batch(2, fails=(2,))
    target = c.planned()
    for api in ("", API):
        w.settings.api_url = api
        t = TC.Tab(browser, w, c.approver)
        main = t.open(f"recovery/{target}")
        said = TC.words(main)
        assert f"dexraflow recovery approve {target} --remote" in said and (f"dexraflow login --server {API}" in said) is bool(api)
        r = c.approver.call("POST", f"/v1/recovery/{'plans' if target.startswith('RP') else 'batches'}/{target}/approve", {"statement": "x", "signature": "x"})
        assert API not in r.text                    # whoever sent this has the address already
        t.good()
        t.context.close()
        t = TC.Tab(browser, w, c.admin)
        assert (f"Programs use the address {API}" in TC.words(t.open("keys"))) is bool(api)
        t.context.close()
        t = TC.Tab(browser, w)
        t.page.route("**/v1/session", lambda r, _, api=api: r.fulfill(json={"signed_in": False, "name": "", "project": None, "roles": [], "may_create": "off", "login": False, **({"api": api} if api else {})}))
        t.open()
        expect(t.page.locator("main code").first).to_have_text(f"dexraflow login --server {API}" if api else "dexraflow login")
        t.context.close()
