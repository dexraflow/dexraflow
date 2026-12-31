"""Each connector sends its own login, also when the user's netrc file has one for the host.

`requests` replaces a login header with the entry of ~/.netrc for the host, or with its
`default` entry. Here a real server on this computer writes down what arrives.
"""
import base64
import importlib.util
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

from dexraflow import connector_kit, doctor, home, http
from dexraflow.crm.hubspot import HubSpotCRM
from dexraflow.crm.pipedrive import PipedriveCRM
from dexraflow.crm.salesforce import SalesforceCRM
from dexraflow.recovery.lemlist import LemlistCampaigns
from dexraflow.recovery.n8n import N8nEvidence
from dexraflow.recovery.slack import SlackChannels
from dexraflow.sources.calendly import Calendly
from dexraflow.sources.generic_webhook import GenericWebhook

PACKAGE = Path(__file__).resolve().parent.parent / "dexraflow"
KEY = "made-up-key"
ANSWER = {"ok": True, "success": True, "done": True, "results": [], "records": [], "data": [], "collection": [], "leads": [], "pagination": {}}


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


NETRC_LOGIN = basic("netrc-user", "netrc-password")


class Server:
    """Writes down (path, headers) of every request. `/to?<address>` sends the caller on to that address."""

    def __init__(self):
        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.path, dict(self.headers.items())))
                if self.path.startswith("/to?"):
                    self.send_response(302)
                    self.send_header("Location", self.path.removeprefix("/to?"))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = json.dumps(ANSWER).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_POST = do_HEAD = do_GET

            def log_message(self, *a):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def logins(self) -> list[str | None]:
        return [headers.get("Authorization") for _, headers in self.seen]

    def close(self):
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def server(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    s = Server()
    yield s
    s.close()


@pytest.fixture(params=["machine 127.0.0.1", "default"])
def netrc_file(request, tmp_path, monkeypatch):
    """A made-up netrc file: with an entry for the host, and with one for every host."""
    path = tmp_path / "made-up-netrc"
    path.write_text(f"{request.param} login netrc-user password netrc-password\n")
    path.chmod(0o600)
    monkeypatch.setenv("NETRC", str(path))
    return path


def scaffolded(name: str, kind: str, folder: str, tmp_path: Path):
    """The class that `dexraflow connector new` writes, loaded as if it stood in the package."""
    for each in ("crm", "sources", "notify"):
        (tmp_path / "dexraflow" / each).mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "dexraflow"\n')
    (tmp_path / ".env.example").write_text("")
    assert connector_kit.cmd_new(name, kind, root=tmp_path, out=lambda line: None) == 0
    spec = importlib.util.spec_from_file_location(f"dexraflow.{folder}.{name}", tmp_path / "dexraflow" / folder / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def hubspot(url, patch, tmp_path):
    patch.setattr("dexraflow.crm.hubspot.API", url)
    HubSpotCRM(KEY, "424242").owner_list()


def salesforce(url, patch, tmp_path):
    SalesforceCRM(KEY, "00D000000000001", instance_url=url)._call("GET", f"{url}/query")


def pipedrive(url, patch, tmp_path):
    crm = PipedriveCRM(KEY, "example")
    crm._base = url
    crm._request("/api/v1/users", {})


def lemlist(url, patch, tmp_path):
    patch.setattr("dexraflow.recovery.lemlist.API", url)
    LemlistCampaigns(KEY)._call("GET", "/team")


def slack(url, patch, tmp_path):
    patch.setattr("dexraflow.recovery.slack.API", url)
    SlackChannels(KEY)._call("GET", "auth.test")


def n8n(url, patch, tmp_path):
    N8nEvidence(url, KEY)._get("/executions", {})


def calendly(url, patch, tmp_path):
    patch.setattr("dexraflow.sources.calendly.API", url)
    Calendly(KEY)._get("/users/me")


def generic_webhook(url, patch, tmp_path):
    GenericWebhook(f"{url}/leads", KEY)._get()


def new_crm(url, patch, tmp_path):
    scaffolded("acme_crm", "crm", "crm", tmp_path).AcmeCrmCRM(KEY, "424242")._call("GET", url)


def new_source(url, patch, tmp_path):
    scaffolded("acme_source", "source", "sources", tmp_path).AcmeSource(KEY)._get(url)


BEARER = {"Authorization": f"Bearer {KEY}"}
CONNECTORS = [                                     # (one call, the login that has to arrive)
    (hubspot, BEARER), (salesforce, BEARER), (slack, BEARER), (calendly, BEARER), (generic_webhook, BEARER),
    (new_crm, BEARER), (new_source, BEARER),
    (lemlist, {"Authorization": basic("", KEY)}),                               # basic login on purpose
    (pipedrive, {"x-api-token": KEY, "Authorization": None}),                   # a header of their own, so the
    (n8n, {"X-N8N-API-KEY": KEY, "Authorization": None}),                       # netrc password came on top of it
]


@pytest.mark.parametrize("call,login", CONNECTORS, ids=[c.__name__ for c, _ in CONNECTORS])
def test_a_connector_sends_its_own_login(call, login, server, netrc_file, monkeypatch, tmp_path):
    call(server.url, monkeypatch, tmp_path)
    assert server.seen
    for _, headers in server.seen:
        assert {name: headers.get(name) for name in login} == login


TOKEN_INFO = "/oauth/v2/private-apps/get/access-token-info"        # HubSpot takes the key in the body here, not in a header


def test_the_status_line_sends_its_own_login(server, netrc_file, monkeypatch):
    monkeypatch.setattr(doctor, "HUBSPOT_API", server.url)
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", KEY)
    monkeypatch.setenv("HUBSPOT_PORTAL_ID", "424242")
    home.hubspot_status()
    assert [(path, headers.get("Authorization")) for path, headers in server.seen] == [
        (TOKEN_INFO, None), ("/account-info/v3/details", f"Bearer {KEY}")]


def test_doctor_sends_each_service_its_own_login(server, netrc_file, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(doctor, "HUBSPOT_API", f"{server.url}/hubspot")
    monkeypatch.setattr("dexraflow.recovery.slack.API", f"{server.url}/slack")
    monkeypatch.setattr("dexraflow.recovery.lemlist.API", f"{server.url}/lemlist")
    for name, value in (("HUBSPOT_ACCESS_TOKEN", "h-key"), ("HUBSPOT_PORTAL_ID", "424242"), ("SLACK_BOT_TOKEN", "xoxb-key"), ("LEMLIST_API_KEY", "l-key")):
        monkeypatch.setenv(name, value)
    doctor.examine(ai_probe=None)
    assert [headers.get("Authorization") for path, headers in server.seen if path == f"/hubspot{TOKEN_INFO}"] == [None]
    arrived = {(path.split("/")[1], headers.get("Authorization")) for path, headers in server.seen if not path.endswith(TOKEN_INFO)}
    assert arrived == {("hubspot", "Bearer h-key"), ("slack", "Bearer xoxb-key"), ("lemlist", basic("", "l-key"))}


# ---------------------------------------------------------------- the shared session
def test_a_redirect_does_not_bring_the_netrc_login_back(server, netrc_file):
    s = http.own_session()
    s.headers["Authorization"] = f"Bearer {KEY}"
    s.get(f"{server.url}/to?/same-host")
    assert server.logins() == [f"Bearer {KEY}"] * 2
    server.seen.clear()                                  # to another host: neither the key nor a password goes along
    other = f"http://localhost:{server.port}/other-host"
    netrc_file.write_text(netrc_file.read_text() + "machine localhost login netrc-user password netrc-password\n")
    s.get(f"{server.url}/to?{other}")
    assert [path for path, _ in server.seen][1:] == ["/other-host"] and server.logins() == [f"Bearer {KEY}", None]


def test_a_login_written_in_the_address_is_still_used(server, netrc_file):
    GenericWebhook(server.url.replace("//", "//someone:secret@") + "/leads", KEY)._get()
    assert server.logins() == [basic("someone", "secret")]


def test_a_proxy_and_certificates_from_the_environment_still_count(server, monkeypatch, tmp_path):
    s = http.own_session()
    assert s.trust_env
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(tmp_path / "company.pem"))
    assert s.merge_environment_settings("https://api.example.com", {}, None, None, None)["verify"] == str(tmp_path / "company.pem")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("HTTP_PROXY", server.url)
    s.get("http://api.example.com/through-the-proxy")
    assert [path for path, _ in server.seen] == ["http://api.example.com/through-the-proxy"]


def test_a_session_handed_in_is_used_as_it_is(server, netrc_file):
    own = requests.Session()
    source = GenericWebhook(f"{server.url}/leads", KEY, session=own)
    source._get()
    assert source._s is own and own.auth is None and server.logins() == [NETRC_LOGIN]       # the caller's choice


def test_every_session_comes_from_the_one_place():
    made = [str(p.relative_to(PACKAGE)) for p in sorted(PACKAGE.rglob("*.py")) if re.search(r"requests\.Session\(\)", p.read_text(encoding="utf-8"))]
    assert made == []
