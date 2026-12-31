"""A server with Dexraflow's own app at a made-up HubSpot: its login, its tokens, and accounts that take no other token. No request leaves the computer."""
import json
import logging
import re
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import requests
from fastapi.testclient import TestClient
from server_world import ServerWorld

from dexraflow import http
from dexraflow.server import auth
from dexraflow.server.tokens import OWNERS, READ, WRITE, App
from dexraflow.testing.fake_http import FakeResponse

HERE, BACK = "https://app.example.com", "https://app.example.com/connect/hubspot/callback"
ID, SECRET = "made-up-app-id", "made-up-client-secret-of-the-app"
ALL = f"{READ} {WRITE} {OWNERS}"


class MadeUpHubSpot:
    """As strict as HubSpot's documentation: exactly these forms, a code once, and an access token until it ends."""

    def __init__(self):
        self.accounts, self.codes, self.logins, self.access, self.asked, self.n = {}, {}, {}, {}, [], 0
        self.rotates, self.says_whose, self.lasts, self.faults, self.sent, self.seen = True, True, 1800, [], [], set()
        self.introspects = True

    def word(self, what):
        self.n += 1
        w = f"made-up-{what}-{self.n:08d}"
        self.seen.add(w)
        return w

    # -- the browser
    def login(self, go, account="4242", scopes=ALL):
        """What somebody does at HubSpot: choose an account, and allow it. Gives the address they are sent back to."""
        at, asked = urlsplit(go), {k: v[0] for k, v in parse_qs(urlsplit(go).query).items()}
        assert (at.scheme, at.netloc, at.path) == ("https", "app.hubspot.com", "/oauth/authorize")
        assert asked == {"client_id": ID, "redirect_uri": BACK, "scope": ALL, "state": asked["state"]} and len(asked["state"]) >= 43
        code = self.word("code")
        self.codes[code] = (account, scopes, asked["redirect_uri"])
        return f"/connect/hubspot/callback?code={code}&state={asked['state']}"

    def lead(self, account, scopes=ALL):
        """A login that is there already."""
        refresh = self.word("refresh")
        self.logins[refresh] = {"account": account, "scopes": scopes}
        return refresh

    # -- the login service
    def tokens(self, refresh):
        row, access = self.logins[refresh], self.word("access")
        self.access[access] = refresh
        if self.rotates:                        # the one before is worth nothing now
            new = self.word("refresh")
            self.logins[new] = self.logins.pop(refresh)
            self.access[access] = refresh = new
        whose = {"hub_id": int(row["account"])} if self.says_whose else {}
        return FakeResponse(200, {"access_token": access, "refresh_token": refresh, "expires_in": self.lasts, "token_type": "bearer", "scopes": [*row["scopes"].split(), "oauth"], "user_id": 7, **whose})

    def form(self, path, form):
        assert form.pop("client_id") == ID and form.pop("client_secret") == SECRET
        dead = FakeResponse(400, {"status": "BAD_REFRESH_TOKEN", "error": "invalid_grant", "error_description": f"not valid: {form.get('refresh_token')}", "message": str(form)})
        if path == "/oauth/2026-09/token/introspect":
            assert set(form) == {"token", "token_type_hint"}
            if not self.introspects:
                return FakeResponse(500, {"message": form["token"]})
            row = self.logins.get(self.access.get(form["token"]))
            return FakeResponse(200, {"active": bool(row), "token": form["token"], **({"hub_id": int(row["account"]), "hub_domain": f"made-up-{row['account']}.example.com", "scopes": row["scopes"].split()} if row else {})})
        if path == "/oauth/2026-09/token/revoke":
            assert set(form) == {"token", "token_type_hint"}
            return FakeResponse(200, {}) if self.logins.pop(form["token"], None) else dead
        assert path == "/oauth/2026-09/token", path
        if form["grant_type"] == "authorization_code":
            assert set(form) == {"grant_type", "code", "redirect_uri"}
            account, scopes, back = self.codes.pop(form["code"], (None, None, None))
            return self.tokens(self.lead(account, scopes)) if account and back == form["redirect_uri"] else dead
        assert form["grant_type"] == "refresh_token" and set(form) == {"grant_type", "refresh_token"}
        return self.tokens(form["refresh_token"]) if form["refresh_token"] in self.logins else dead

    @property
    def renewed(self):
        return sum(1 for path, form in self.asked if form.get("grant_type") == "refresh_token")

    def request(self, method, url, headers, **kw):
        at = urlsplit(url)
        assert at.scheme == "https" and at.netloc == "api.hubapi.com", url
        for fault in [f for f in self.faults if f[0] in f"{method} {at.path}"]:
            self.faults.remove(fault)
            if (out := fault[1]()) is not None:
                return out
        if at.path.startswith("/oauth/"):
            assert method == "POST" and not at.query and "Authorization" not in headers and kw.get("allow_redirects") is False
            self.asked.append((at.path, dict(kw["data"])))
            return self.form(at.path, dict(kw["data"]))
        token = re.fullmatch(r"Bearer (\S+)", headers.get("Authorization", ""))[1]
        self.sent.append((method, at.path, token))
        row = self.logins.get(self.access.get(token))
        if not row:
            return FakeResponse(401, {"status": "error", "category": "EXPIRED_AUTHENTICATION", "message": f"The OAuth token {token} expired"})
        if not at.path.startswith("/account-info") and (WRITE if method in ("PATCH", "DELETE") or at.path.endswith("/tasks") and method == "POST" else READ) not in row["scopes"]:
            return FakeResponse(403, {"category": "MISSING_SCOPES", "message": "scopes are missing"})
        return self.accounts[row["account"]].request(method, url, **kw)

    def end(self, token=None):
        """These access tokens end now, earlier than was said."""
        for t in [token] if token else list(self.access):
            self.access.pop(t)


class Wire:
    """In place of `http.Session`: whoever is asked, a made-up one answers."""
    world = None

    def __init__(self, *_):
        self.headers = {}

    def request(self, method, url, headers=None, **kw):
        w, host = self.world, urlsplit(url).hostname
        w.wire.append((method, url))
        if w.hook:
            w.hook(method, url)
        if host == "api.hubapi.com":
            return w.hs.request(method, url, {**self.headers, **(headers or {})}, **kw)
        n8n = {f"n8n{t}.example.com": g.n8n for t, g in w.gtm.items()}
        if host not in n8n:
            raise requests.ConnectionError(f"nobody is at {host}")
        return n8n[host].request(method, url, **kw)

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, data=None, **kw):
        return self.request("POST", url, data=data, **kw)


class HubSpotWorld(ServerWorld):
    def __init__(self, tmp_path, monkeypatch, **settings):
        self.hs, self.wire, self.hook = MadeUpHubSpot(), [], None
        self.app = App(ID, SECRET, lambda: Wire())
        super().__init__(tmp_path, **{"hubspot": self.app, "public_url": HERE, **settings})
        monkeypatch.setattr(Wire, "world", self)
        monkeypatch.setattr(http, "Session", Wire)
        monkeypatch.setattr(http.time, "sleep", lambda s: None)
        monkeypatch.setattr(logging.getLogger("dexraflow"), "propagate", True)       # so that a test sees every line, whatever ran before

        # The console's sessions are made elsewhere (`web.py`). Here a header says which one it is, and the login comes as before.
        def asks(this, request):
            request.state.session = request.headers.get("x-test-session", "")
            return this.caller(request.headers.get("authorization"))
        monkeypatch.setattr(auth.Auth, "asks", asks)
        self.setup = self.real()

    def real(self, **more):
        """A worker with the real connectors, so that what they are given is tested too."""
        engine = {"sleep": lambda s: None}
        return replace(self.worker(), **{"services": None, "hubspot": self.app, "engine": engine, "local": False, **more})

    def customer(self, *a, **kw):
        tenant = super().customer(*a, **kw)
        sim = self.gtm[tenant].hubspot
        sim.portal = str(4242000 + tenant)
        self.hs.accounts[sim.portal] = sim
        self.admin.allow(tenant, "hubspot", sim.portal)
        return tenant

    def with_login(self, name="Made-up customer", scopes=ALL, **more):
        """A customer whose HubSpot is connected with a login there."""
        c = self.ready(name, **more)
        b = Browser(self, c.admin)
        r = b.connect(str(4242000 + c.tenant), scopes)
        assert r.status_code == 201, r.text
        return c

    def row(self, tenant, what="broken"):
        return self.pg.sql(f"select {what} from connections where tenant={tenant} and service='hubspot'")[0][0]

    def stored(self, tenant):
        """What is sealed, opened with the worker's key."""
        address, sealed = self.pg.sql(f"select address, sealed from connections where tenant={tenant} and service='hubspot'")[0]
        return self.setup.opener.open(tenant, "hubspot", address, sealed)

    def everything(self):
        """All that is stored or was written into the journal."""
        tables = [r[0] for r in self.pg.sql("select table_name from information_schema.tables where table_schema = current_schema()")]
        return json.dumps([self.pg.sql(f"select * from {t}") for t in tables], default=str) + self.journal.read_text()


class Browser:
    """One browser with its own cookies, in which somebody is signed in to the console."""

    def __init__(self, world, person, session="made-up-session-1"):
        self.world, self.person, self.session = world, person, session
        self.client = TestClient(world.client.app, base_url=HERE, raise_server_exceptions=False, follow_redirects=False)

    def call(self, method, path, body=None):
        head = {"Authorization": f"Bearer {self.person.token()}", "X-Test-Session": self.session}
        return self.client.request(method, path, headers=head, **({"json": body} if body is not None else {}))

    def begin(self):
        r = self.call("POST", "/v1/connections/hubspot/login")
        assert r.status_code == 200, r.text
        return r.json()["go"]

    def open(self, address):
        """Follow a link: the browser sends its cookies, and nothing says who is signed in."""
        return self.client.get(address)

    def pending(self):
        return self.call("GET", "/v1/connections/hubspot/pending")

    def confirm(self, account):
        return self.call("POST", "/v1/connections/hubspot/confirm", {"account": account})

    def connect(self, account, scopes=ALL):
        r = self.open(self.world.hs.login(self.begin(), account, scopes))
        assert r.status_code == 303, r.text
        return self.confirm(account)
