"""Three people use the whole server, each in a browser of their own: an admin, an operator and an approver. Everything on this side is the real code, over https and with the
cookies of a hosted server. Only what belongs to others is made-up: the login service, HubSpot, n8n and lemlist. No request leaves the computer."""
import html
import os
import re
import socket
import ssl
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
if not os.environ.get("DEXRAFLOW_REQUIRE_BROWSER"):
    pytest.importorskip("playwright")
import browser_evidence  # noqa: E402
import hubspot_world as H  # noqa: E402
import requests  # noqa: E402
import test_server_console as TC  # noqa: E402
import test_server_web as TW  # noqa: E402
import uvicorn  # noqa: E402
from batch_world import BatchWorld  # noqa: E402
from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from playwright.sync_api import Error, expect, sync_playwright  # noqa: E402
from recovery_world import T0  # noqa: E402
from server_world import ISSUER, Person  # noqa: E402

from dexraflow import remote  # noqa: E402
from dexraflow.client import Dexraflow  # noqa: E402
from dexraflow.server import auth  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
SHOTS = os.environ.get("DEXRAFLOW_TEST_SHOTS", "")


def certificate(folder):
    """For https at 127.0.0.1, so that the cookies are those of a hosted server."""
    key, name = ec.generate_private_key(ec.SECP256R1()), x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "a made-up server")])
    now = datetime.now(timezone.utc)
    c = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
         .not_valid_after(now + timedelta(days=2)).add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), False).add_extension(x509.BasicConstraints(True, None), True).sign(key, hashes.SHA256()))
    pem = folder / "tls.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()) + c.public_bytes(serialization.Encoding.PEM))
    return pem


class Hosted(H.HubSpotWorld):
    """The whole server at an https address of this computer, with its login for browsers, Dexraflow's app at HubSpot, and the real worker."""

    def __init__(self, tmp_path, patch):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.here, real = f"https://127.0.0.1:{s.getsockname()[1]}", auth.Auth.asks
        super().__init__(tmp_path, patch, public_url=self.here)
        patch.setattr(auth.Auth, "asks", real)              # `HubSpotWorld` puts a stand-in there. Here the sessions are the real ones
        patch.setattr(TW, "HERE", self.here)                # what the made-up services expect to be asked for
        patch.setattr(H, "BACK", self.here + "/connect/hubspot/callback")
        patch.setattr(Person, "token", lambda self, **more: TW.person_token(self, **more))
        wire = H.Wire.request

        def to_lemlist(this, method, url, headers=None, **kw):
            if urlsplit(url).hostname != "api.lemlist.com":
                return wire(this, method, url, headers, **kw)
            self.wire.append((method, url))
            return next(iter(self.gtm.values())).lemlist.request(method, url, headers={**this.headers, **(headers or {})}, **kw)
        patch.setattr(H.Wire, "request", to_lemlist)
        TW.with_console(self, self.here)
        self.pem = certificate(self.folder)
        self.program = uvicorn.Server(uvicorn.Config(self.app, log_level="error", lifespan="off", ws="none", ssl_certfile=str(self.pem), ssl_keyfile=str(self.pem)))
        self.thread = threading.Thread(target=lambda: self.program.run(sockets=[s]), daemon=True)
        self.thread.start()
        while not self.program.started:
            time.sleep(0.01)

    def now(self):
        return super().now() if self.gtm else T0 + timedelta(hours=1)

    def tools_of(self, tenant):
        """The made-up tools of a project that somebody made in the browser."""
        folder = self.tmp / f"gtm{tenant}"
        folder.mkdir()
        w = self.gtm[tenant] = BatchWorld(folder)
        w.ledger.close()
        w.hubspot.portal = str(4242000 + tenant)
        self.hs.accounts[w.hubspot.portal] = w.hubspot
        return w

    def at_the_terminal(self, who, line, answer=None):
        """The command that somebody copied, on their own computer: the same code as `dexraflow recovery approve ... --remote`."""
        target = re.fullmatch(r"dexraflow recovery approve (R[PB]-\d+) --remote", line)[1]
        s, out, asked = requests.Session(), [], []
        s.trust_env, s.verify = False, str(self.pem)
        said = remote.approve(target, str(who.key), out=out.append, ask=lambda q: (asked.append(q), answer or target)[1], client=Dexraflow(self.here, token=who.token(), session=s), now=self.now)
        return said, "\n".join(out + asked)

    @contextmanager
    def working(self):
        over = threading.Event()

        def run():
            while not over.is_set():
                if not self.work():
                    over.wait(0.05)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        try:
            with browser_evidence.before_it_ends(self):
                yield
        finally:
            over.set()
            t.join(20)

    def close(self):
        self.program.should_exit = True
        self.thread.join(10)
        super().close()


class Elsewhere(BaseHTTPRequestHandler):
    """The pages of the login service and of HubSpot. A person presses a link there, so that the way back begins at another site, as in real life."""
    world, people, seen = None, (), []

    def do_GET(self):
        w, host = self.world, self.headers["Host"]
        address = f"https://{host}{self.path}"
        self.seen.append(address)
        rows = [("nothing", "/")]
        if address.startswith(f"{ISSUER}/authorize?"):
            rows = [(name, w.here + w.service.authorize(address, subject, name)) for name, subject in self.people]
        elif address.startswith("https://app.hubspot.com/oauth/"):
            rows = [(f"account {a}", w.here + w.hs.login(address, a)) for a in w.hs.accounts]
        body = ("<!doctype html><title>made-up</title><link rel=icon href=data:,>" + "".join(f'<p><a href="{html.escape(to)}">{html.escape(word)}</a>' for word, to in rows)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def browser(tmp_path_factory):
    """A browser for which these two names lead to this computer. (Playwright's own way to answer in their place does not see where a server sends a browser.)"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate(tmp_path_factory.mktemp("elsewhere")))
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    rules = ",".join(f"MAP {name} 127.0.0.1:{server.server_port}" for name in (urlsplit(ISSUER).hostname, "app.hubspot.com"))
    with sync_playwright() as p:
        how = {"args": [f"--host-resolver-rules={rules}"]}
        try:
            b = p.chromium.launch(**how)
        except Error:                   # as in test_server_console.py
            cache = next(x.parent for x in Path(p.chromium.executable_path).parents if x.name.startswith("chromium-"))
            found = sorted(x for x in cache.glob("chromium_headless_shell-*/*/chrome-headless-shell*") if x.stem == "chrome-headless-shell")
            if not found and not os.environ.get("DEXRAFLOW_REQUIRE_BROWSER"):
                pytest.skip("needs a browser: python -m playwright install chromium")
            b = p.chromium.launch(executable_path=found[-1], **how)
        yield b
        b.close()
    server.shutdown()


class Tab(TC.Tab):

    def __init__(self, browser, w, name="", **more):
        super().__init__(browser, w, None, ignore_https_errors=True, **more)
        self.name, self.n = name, 0
        self.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=w.here)

    def sign_in(self, who):
        self.page.get_by_role("link", name="Sign in").click()
        self.page.get_by_role("link", name=who, exact=True).click()
        self.page.wait_for_url(self.w.here + "/console/**")
        return self.there()

    def shot(self, what):
        if SHOTS:
            self.n += 1
            self.page.screenshot(path=str(Path(SHOTS) / f"{self.name}-{self.n:02d}-{what}.png"), full_page=True)

    def heading(self, name):
        expect(self.page.get_by_role("heading", name=name, level=1)).to_be_visible()
        return self.there()

    def good(self):
        self.sent = [r for r in self.sent if r.is_navigation_request() is False]
        super().good()


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = Hosted(tmp_path, monkeypatch)
    monkeypatch.setattr(Elsewhere, "world", world)
    monkeypatch.setattr(Elsewhere, "people", [("Al Invented", "al-1"), ("Jo Placeholder", "jo-1"), ("Sam Sample", "sam-1")])
    yield world
    world.close()


@pytest.fixture
def tab(browser, w, request, tmp_path):
    with browser_evidence.closed(request.node.nodeid, tmp_path) as made:
        def new(name="", **more):
            made.append(Tab(browser, w, name, **more))
            return made[-1]
        yield new


def section(t, name):
    return t.page.locator("main section").filter(has=t.page.get_by_role("heading", name=name, exact=True))


def test_three_people_from_the_first_login_to_the_last(tab, w, monkeypatch):
    w.admin.signup("invite")
    invite = w.admin.invite("for a made-up customer")
    al, jo, sam = tab("al"), tab("jo"), tab("sam")

    # -- the admin signs in, and makes the project
    main = al.open()
    al.shot("before")
    assert "Create a project" in al.sign_in("Al Invented").inner_text()
    form = al.page.get_by_label("Name of the project")
    form.fill("Made-up customer")
    al.page.get_by_label("Invite code").fill("a-made-up-code")
    al.press("Create the project")
    expect(main).to_contain_text("A new project needs an invite, and this one is missing, over or used")
    al.shot("wrong-invite")
    al.page.get_by_label("Invite code").fill(invite)
    al.press("Create the project")
    al.heading("Connections")
    al.shot("connections-empty")
    tenant = w.pg.sql("select id from tenants")[0][0]
    tools = w.tools_of(tenant)

    # -- whoever runs the server adds the others, and says where may be written
    jos, sams = Person(w, tenant, "Jo Placeholder", ("viewer", "operator")), Person(w, tenant, "Sam Sample", ("viewer", "approver"))
    w.pg.sql("update people set subject = split_part(lower(name), ' ', 1) || '-1' where id in (%s, %s)", (jos.id, sams.id))
    jos.subject, sams.subject = "jo-1", "sam-1"
    w.admin.allow(tenant, "hubspot", tools.hubspot.portal)

    with w.working():
        # -- three services
        n8n = section(al, "n8n")
        n8n.get_by_label("Address of its API").fill("http://n8n.internal/api/v1")
        n8n.get_by_label("Key", exact=True).fill("a-made-up-n8n-key-1234")
        n8n.get_by_role("button", name="Connect n8n").click()
        expect(n8n).to_contain_text("This is not the address of an n8n API")
        n8n.get_by_label("Address of its API").fill(f"https://n8n{tenant}.example.com/api/v1")
        n8n.get_by_role("button", name="Connect n8n").click()
        expect(n8n).to_contain_text(f"n8n{tenant}.example.com")
        n8n.get_by_role("button", name="Check it now").click()
        expect(al.page.locator("main")).to_contain_text("The key opened the account.")
        al.shot("checked")
        al.go("connections")
        section(al, "HubSpot").get_by_role("button", name="Connect with HubSpot's login").click()
        al.page.get_by_role("link", name=f"account {tools.hubspot.portal}").click()
        al.page.wait_for_url(w.here + "/console/#connections")
        al.there()
        expect(main).to_contain_text("Is this your HubSpot account?")
        al.shot("is-this-your-account")
        assert tools.hubspot.portal in main.inner_text()
        al.press("Yes, connect this account")
        expect(al.page.get_by_role("heading", name="Is this your HubSpot account?")).to_have_count(0)
        section(al, "HubSpot").get_by_role("button", name="Check it now").click()
        expect(al.page.locator("main")).to_contain_text("The key opened the account.")
        al.go("connections")
        lemlist = section(al, "lemlist")
        lemlist.get_by_label("Id of the team").fill("tea_simulated")
        lemlist.get_by_label("Key", exact=True).fill("a-made-up-lemlist-key")
        lemlist.get_by_role("button", name="Connect lemlist").click()
        expect(lemlist).to_contain_text("tea_simulated")
        lemlist.get_by_role("button", name="Check it now").click()
        expect(al.page.locator("main")).to_contain_text("The key opened the account.")
        al.go("connections")
        assert main.locator(".badge.good").count() == 3 and "Slack" not in main.inner_text()
        al.shot("connections")
        w.long_ago(tenant)                      # the made-up executions are older than this minute

        # -- a policy with two mistakes, then without
        al.go("policies/-new")
        area = al.page.get_by_label("Text of the policy")
        text = tools.path.read_text()
        area.fill(text.replace("max: 100", "max: a lot").replace("on_unknown: abstain", "on_unknown: guess"))
        al.press("Check it")
        expect(al.page.locator(".box.bad .mistakes li")).to_have_count(2)
        al.shot("policy-mistakes")
        al.press("Store it")
        expect(al.page.locator(".box.bad .mistakes li")).to_have_count(2)
        assert not w.pg.sql("select 1 from policy_versions")
        area.fill(text)
        al.press("Store it")
        al.yes("Store it")
        al.heading("recover_lead_handoff")
        al.shot("policy")

        # -- the operator looks at an execution that failed
        tools.batch(3, fails=(2, 3))
        jo.open("look")
        jo.sign_in("Jo Placeholder")
        jo.heading("Look at an execution")      # the way back leads to where the link led
        jo.page.get_by_label("Number of the execution in n8n").fill("7001")
        jo.press("Look, and make a plan")
        expect(jo.page.locator("main")).to_contain_text(re.compile("This (is proposed|waits already):"))       # the look of the policy can have been faster
        jo.shot("proposed")
        jo.page.get_by_role("link", name=re.compile(r"R[PB]-\d+")).first.click()
        jo.heading(re.compile(r"RB-\d+"))
        batch = jo.page.url.rsplit("/", 1)[-1]
        assert jo.page.get_by_role("button", name="Apply what was approved").count() == 0

        # -- the approver reviews it, copies the command, and signs elsewhere
        sam.open()
        sam.sign_in("Sam Sample")
        sam.shot("overview")
        sam.page.get_by_role("link", name=batch).first.click()
        sam.heading(batch)
        page = sam.page.locator("main").inner_text()
        sam.shot("review")
        sam.press("Copy")
        line = sam.page.evaluate("navigator.clipboard.readText()")
        assert w.at_the_terminal(sams, line, "no")[0] == 1 and not w.pg.sql("select 1 from recovery_plans where status='approved'")
        done, said = w.at_the_terminal(sams, line)
        assert done == 0 and "is approved by Sam Sample" in said
        for value in re.findall(r"^  (\w+): .* -> (\".*\")$", said, re.M):
            assert value[0] in page and value[1] in page
        assert re.search(r"those that wait: ([0-9a-f]{12})", said)[1] in page
        sam.page.reload()
        expect(sam.there()).to_contain_text("Approved by Sam Sample")
        sam.shot("approved")

        # -- the operator applies it
        jo.page.reload()
        jo.there()
        jo.press("Apply what was approved")
        jo.shot("apply-sure")
        jo.yes("Apply")
        expect(jo.page.locator("dd .badge").first).to_have_text("finished", timeout=30_000)
        jo.shot("applied")
        assert all(tools.whole(i) for i in (1, 2, 3)) and jo.page.locator("tbody .badge.good").count() == 3

    # -- a key for a program
    al.go("keys")
    al.page.get_by_label("Name", exact=True).fill("a made-up program")
    al.press("Make the key")
    key = al.page.locator(".box.good code").inner_text()
    al.shot("key")
    assert re.fullmatch(rf"dxk_{tenant}_\d+_[\w-]{{43}}", key) and w.call(key, "GET", "/v1/me").status_code == 200
    al.press("I have it")
    expect(al.page.get_by_text(key)).to_have_count(0)
    al.press("Turn it off")
    al.yes("Turn it off")
    expect(al.page.locator("main")).to_contain_text("turned off")
    assert w.call(key, "GET", "/v1/me").status_code == 401
    al.go("history")
    al.shot("history")
    al.go("audit")
    assert "key off" in al.page.locator("main").inner_text()
    al.shot("audit")

    # -- and out
    cookies = al.context.cookies()
    al.press("Sign out")
    expect(al.page.get_by_role("link", name="Sign in")).to_be_visible()
    assert not w.pg.sql("select 1 from browser_sessions where subject='al-1'") and not [c for c in al.context.cookies() if c["name"] == "__Host-dexraflow"] and [c for c in cookies if c["name"] == "__Host-dexraflow"]
    al.context.add_cookies([c for c in cookies])
    al.page.reload()
    expect(al.page.get_by_role("link", name="Sign in")).to_be_visible()


def test_a_text_that_was_begun_is_kept_through_a_new_login(tab, w):
    """The session ends while somebody writes. They sign in in a second tab, at the real address of the login, and go on in the first."""
    tenant = w.customer()
    who = Person(w, tenant, "Al Invented", ("viewer", "admin"))
    w.pg.sql("update people set subject = 'al-1' where id = %s", (who.id,))
    al = tab("al")
    al.open("policies/-new")
    al.sign_in("Al Invented")
    al.heading("Write a policy")
    text = w.gtm[tenant].path.read_text()
    al.page.get_by_label("Text of the policy").fill(text)
    w.pg.sql("delete from browser_sessions")
    al.press("Check it")
    with al.context.expect_page() as other:
        al.page.get_by_role("link", name="Sign in in a new tab").click()
    other.value.get_by_role("link", name="Al Invented", exact=True).click()
    expect(other.value.get_by_role("heading", name="Write a policy", level=1)).to_be_visible()
    other.value.close()
    assert al.page.get_by_label("Text of the policy").input_value() == text
    al.press("Store it")
    al.yes("Store it")
    al.heading("recover_lead_handoff")
