"""The login of a browser, its session, and the limits for those whom nobody knows yet. The login service is made-up, and everything on this side is the real code."""
import base64
import concurrent.futures
import hashlib
import json
import secrets
import threading
import time
from types import SimpleNamespace
from ipaddress import ip_network
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

pytest.importorskip("psycopg2")
import jwt  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from server_world import AUDIENCE, ISSUER, LOGIN_KEY, Person, ServerWorld  # noqa: E402

from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.server import api, auth, web  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
HERE, CONSOLE, SECRET = "https://dexraflow.example.com", "made-up-console", "made-up-secret-of-the:console"
SESSION, BEGUN = "__Host-dexraflow", "__Host-dexraflow-login"


class Answer:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return json.loads(json.dumps(self.body))


class Service:
    """A made-up login service (OpenID Connect). It is as strict as a real one, and `lie` changes what it says about somebody."""

    def __init__(self):
        self.codes, self.asked, self.lie, self.key, self.algorithm, self.kid = {}, [], {}, LOGIN_KEY, "RS256", "one"
        self.about = {"issuer": ISSUER, "jwks_uri": f"{ISSUER}/keys", "authorization_endpoint": f"{ISSUER}/authorize", "token_endpoint": f"{ISSUER}/token", "code_challenge_methods_supported": ["S256"]}
        self.wait = lambda: None

    def get(self, url, **how):
        self.asked.append(url)
        assert how["allow_redirects"] is False and how["timeout"]
        if url == f"{ISSUER}/.well-known/openid-configuration":
            self.wait()
            return Answer(self.about)
        assert url == f"{ISSUER}/keys"
        return Answer({"keys": [{**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(LOGIN_KEY.public_key())), "kid": "one", "use": "sig"}]})

    def authorize(self, url, subject="al", name="Al Invented"):
        """Somebody logs in there. Gives the address to which their browser is sent back."""
        said = {k: v[0] for k, v in parse_qs(urlsplit(url).query, strict_parsing=True).items()}
        assert url.startswith(f"{ISSUER}/authorize?") and said["response_type"] == "code" and said["client_id"] == CONSOLE and said["redirect_uri"] == f"{HERE}/auth/callback" and "openid" in said["scope"]
        assert "email" not in said["scope"]
        code = secrets.token_urlsafe(16)
        self.codes[code] = {**said, "sub": subject, "name": name}
        return f"/auth/callback?code={code}&state={said['state']}&iss={ISSUER}"

    def post(self, url, data, auth, **how):
        self.asked.append(url)
        self.wait()
        assert url == f"{ISSUER}/token" and how["allow_redirects"] is False and how["timeout"]
        if auth is None:
            assert self.about["token_endpoint_auth_methods_supported"] == ["client_secret_post"]
            auth = data["client_id"], data["client_secret"]
        assert tuple(map(unquote, auth)) == (CONSOLE, SECRET)
        begun = self.codes.pop(data["code"], None)
        proof = base64.urlsafe_b64encode(hashlib.sha256(data.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode()
        if not begun or begun["redirect_uri"] != data["redirect_uri"] or begun.get("code_challenge", proof) != proof:
            return Answer({"error": "invalid_grant"}, 400)
        now = int(time.time())
        said = {"iss": ISSUER, "aud": CONSOLE, "sub": begun["sub"], "name": begun["name"], "email": "al@example.com", "nonce": begun["nonce"], "iat": now, "exp": now + 300, **self.lie}
        token = jwt.encode({k: v for k, v in said.items() if v is not None}, self.key, algorithm=self.algorithm, headers={"kid": self.kid})
        return Answer({"token_type": "Bearer", "access_token": "made-up-access-token-that-nobody-keeps", "id_token": token})


class Senders:
    """Lets a test say from which address a request comes, as a connection would."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        for k, v in scope.get("headers", ()):
            if k == b"made-up-sender":
                scope = {**scope, "client": (v.decode(), 1)}
        await self.app(scope, receive, send)


class Browser:
    def __init__(self, w, base=HERE):
        self.w, self.service, self.home = w, w.service, base
        self.http = TestClient(w.app, base_url=base, raise_server_exceptions=False, follow_redirects=False)

    def begin(self, back=None):
        r = self.http.get("/auth/login", params={"back": back} if back is not None else None)
        assert r.status_code == 303, r.text
        return r.headers["location"]

    def arrive(self, path):
        """Come back from the login service. A browser keeps the strict cookie to itself then, and the test's client does not know that."""
        kept = {k: v for k, v in self.http.cookies.items() if k not in (SESSION, "dexraflow")}
        r = self.http.get(path, headers={"Cookie": "; ".join(f"{k}={v}" for k, v in kept.items())} if kept else {"Cookie": "none=1"})
        assert SESSION + "=" not in r.request.headers["cookie"]
        return r

    def login(self, subject="al", name="Al Invented", back=None):
        r = self.arrive(self.service.authorize(self.begin(back), subject, name))
        assert r.status_code == 303, r.text
        return r

    def call(self, method, path, body=None, **headers):
        """As the console's own script does it. A header that is None is left out."""
        h = {"X-Dexraflow-Console": "1", **({"Origin": self.home, "Sec-Fetch-Site": "same-origin", "Idempotency-Key": secrets.token_hex(8)} if method != "GET" else {}), **{k.replace("_", "-"): v for k, v in headers.items()}}
        given = {} if body is None else {"content": body} if isinstance(body, bytes) else {"json": body}
        return self.http.request(method, path, headers={k: v for k, v in h.items() if v is not None}, **given)

    @property
    def session(self):
        return self.http.cookies.get(SESSION)


def with_console(w, base=HERE, **settings):
    w.service = Service()
    w.settings.logins = auth.Logins(ISSUER, AUDIENCE, session=lambda: w.service)
    w.settings.console, w.settings.public_url = web.Console(CONSOLE, SECRET), base
    for k, v in settings.items():
        setattr(w.settings, k, v)
    app = api.create(w.settings)
    w.app = Senders(app)
    w.app.app = app
    w.client = TestClient(w.app, raise_server_exceptions=False)
    return w


@pytest.fixture
def w(tmp_path):
    world = with_console(ServerWorld(tmp_path))
    yield world
    world.close()


@pytest.fixture
def c(w):
    return w.ready()


def person_token(p, **more):
    return jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "sub": p.subject, "iat": int(time.time()), "exp": int(time.time()) + 600, **more}, LOGIN_KEY, algorithm="RS256", headers={"kid": "one"})


@pytest.fixture(autouse=True)
def with_a_key_name(monkeypatch):
    """The real `Logins._find` looks for the key that a token names."""
    monkeypatch.setattr(Person, "token", lambda self, **more: person_token(self, **more))


# ------------------------------------------------------------ the whole way
def test_a_person_logs_in_and_works_in_the_browser(w, c):
    b = Browser(w)
    assert b.call("GET", "/v1/session").json() == {"signed_in": False, "name": "", "project": None, "roles": [], "may_create": "off", "login": True}
    r = b.login(c.admin.subject, back="/console/#connections")
    assert r.headers["location"] == "/console/#connections"
    session = next(x for x in r.headers.get_list("set-cookie") if x.startswith(SESSION + "="))
    assert {"HttpOnly", "Secure", "SameSite=strict", "Path=/", "Max-Age=43200"} <= {x.strip() for x in session.split(";")} and "domain" not in session.lower()
    assert b.http.cookies.get(BEGUN) is None
    said = b.call("GET", "/v1/session").json()
    assert said == {"signed_in": True, "name": "Al Invented", "project": {"customer": c.tenant, "name": "Made-up customer"}, "roles": ["admin", "viewer"], "may_create": "off", "login": True, "as": f"{c.tenant}.{c.admin.id}"}
    assert b.call("GET", "/v1/me").json()["person"] == f"p{c.admin.id}" and b.call("GET", "/v1/connections").status_code == 200
    assert b.call("POST", f"/v1/policies/{c.policy}/disable").json()["enabled"] is False
    assert b.call("POST", "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"}).status_code == 403      # no more than this person has


def test_the_cookie_of_the_beginning_is_short_and_can_come_back(w):
    r = Browser(w).http.get("/auth/login")
    cookie = {x.strip() for x in r.headers["set-cookie"].split(";")[1:]}
    assert r.headers["set-cookie"].startswith(BEGUN + "=") and cookie == {"HttpOnly", "Secure", "SameSite=lax", "Path=/", "Max-Age=600"}
    said = parse_qs(urlsplit(r.headers["location"]).query)
    assert said["code_challenge_method"] == ["S256"] and min(len(said[k][0]) for k in ("state", "nonce", "code_challenge")) >= 43


def test_nothing_of_the_login_is_kept(w, c, caplog):
    """No token, no email address, no cookie, no state: neither in the database nor in the log."""
    caplog.set_level("DEBUG")
    b = Browser(w)
    where = b.begin()
    state, begun = parse_qs(urlsplit(where).query)["state"][0], b.http.cookies.get(BEGUN)
    rows = str(w.pg.sql("select * from flows"))
    assert state not in rows and begun not in rows
    assert b.http.get(w.service.authorize(where, c.admin.subject)).status_code == 303
    assert w.pg.sql("select issuer, subject, label from browser_sessions") == [(ISSUER, c.admin.subject, "Al Invented")] and not w.pg.sql("select 1 from flows")
    everything = str([w.pg.sql(f"select * from {t}") for t in ("browser_sessions", "people", "audit_log", "tenants", "flows")]) + "".join(r.getMessage() for r in caplog.records if not r.name.startswith("http")) + w.journal.read_text()      # `httpx` is the browser here
    for secret in ("made-up-access-token", "al@example.com", b.session, SECRET, state, begun):
        assert secret not in everything
    assert SECRET not in repr(w.settings.console)


@pytest.mark.parametrize("change", [{"code_challenge_methods_supported": None}, {"token_endpoint_auth_methods_supported": ["client_secret_post"]}])
def test_a_service_without_pkce_or_with_the_secret_in_the_form(w, change):
    w.service.about.update(change)
    b = Browser(w)
    where = b.begin()
    assert ("code_challenge" in where) == ("code_challenge_methods_supported" not in change)
    assert b.http.get(w.service.authorize(where)).status_code == 303 and b.call("GET", "/v1/session").json()["signed_in"]


def test_a_name_can_neither_look_like_somebody_else_nor_be_an_email_address(w):
    for name, shown in (("Al\u202eInvented\n[p1]", "Al Invented (p1)"), ("al@example.com", "Somebody"), (None, "Somebody"), ({"a": 1}, "Somebody"), ("x" * 300, "x" * 80), ("\ud800", "Somebody")):
        w.service.lie = {"name": name}
        b = Browser(w)
        b.login()
        assert b.call("GET", "/v1/session").json()["name"] == shown


# ------------------------------------------------------------ attacks on the login
def refused(w, b, path, reason, status):
    r = b.http.get(path)
    assert r.status_code == status and r.json()["reason"] == reason, r.text
    assert SESSION not in r.headers.get("set-cookie", "") and not w.pg.sql("select 1 from browser_sessions")
    return r


def test_a_state_is_good_once_and_in_one_browser(w):
    b, other = Browser(w), Browser(w)
    back = w.service.authorize(b.begin())
    other.begin()                                       # it has a cookie of its own
    refused(w, other, back, "login_over", 409)
    refused(w, b, back, "login_over", 409)              # and whoever tried has used it up
    for wrong in ("", "?code=x", "?code=x&state=", "?code=x&state=wrong", "?code=x&state=" + "a" * 43, "?code=x&state=%00%ff"):
        b.begin()
        refused(w, b, "/auth/callback" + wrong, "login_over", 409)
    back = w.service.authorize(b.begin())
    b.http.cookies.clear()                              # no cookie at all: somebody was sent a link
    refused(w, b, back, "login_over", 409)
    assert not [x for x in w.service.asked if x.endswith("/token")]      # the service was never asked
    back = w.service.authorize(b.begin())
    assert b.http.get(back).status_code == 303
    b.http.cookies.set(BEGUN, "a" * 43)
    assert b.http.get(back).json()["reason"] == "login_over" and len(w.pg.sql("select 1 from browser_sessions")) == 1


def test_a_state_used_twice_by_the_same_browser(w):
    b = Browser(w)
    back, cookie = w.service.authorize(b.begin()), b.http.cookies.get(BEGUN)
    assert b.http.get(back).status_code == 303
    again = TestClient(w.app, base_url=HERE, follow_redirects=False, cookies={BEGUN: cookie})
    assert again.get(back).json()["reason"] == "login_over"


def test_a_login_that_took_too_long(w):
    b = Browser(w)
    back = w.service.authorize(b.begin())
    w.pg.sql("update flows set ends_at = now()")
    refused(w, b, back, "login_over", 409)


def test_begun_logins_do_not_pile_up(w):
    """Anybody can begin one, so what is over goes with the next one."""
    b = Browser(w)
    for _ in range(3):
        b.begin()
    w.pg.sql("update flows set ends_at = now()")
    b.begin()
    assert w.pg.sql("select count(*) from flows") == [(1,)]


OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.mark.parametrize("lie", [
    {"nonce": "another"}, {"nonce": None}, {"nonce": ""}, {"aud": "another-client"}, {"aud": None}, {"aud": AUDIENCE}, {"aud": [CONSOLE, "another"]}, {"azp": "another-client"}, {"iss": "https://other.example.com"}, {"iss": None},
    {"exp": int(time.time()) - 120}, {"exp": None}, {"iat": None}, {"iat": int(time.time()) + 4000}, {"sub": None}, {"sub": ""}, {"sub_profile": "ai_agent"}], ids=str)
def test_what_the_service_says_has_to_belong_to_this_login(w, lie):
    b = Browser(w)
    w.service.lie = lie
    refused(w, b, w.service.authorize(b.begin()), "login_failed", 400)


@pytest.mark.parametrize("key, algorithm, kid", [("", "none", "one"), ("a-made-up-shared-secret-of-32-characters", "HS256", "one"), (OTHER_KEY, "RS256", "one"), (LOGIN_KEY, "RS512", "one"), (LOGIN_KEY, "RS256", "unknown")])
def test_an_id_token_that_nobody_signed(w, key, algorithm, kid):
    b = Browser(w)
    w.service.key, w.service.algorithm, w.service.kid = key, algorithm, kid
    refused(w, b, w.service.authorize(b.begin()), "login_failed", 400)


def test_answers_of_another_service_and_a_no(w):
    b = Browser(w)
    ask = lambda change: change(w.service.authorize(b.begin()))      # noqa: E731
    refused(w, b, ask(lambda p: p.replace(f"iss={ISSUER}", "iss=https://other.example.com")), "login_failed", 400)
    refused(w, b, ask(lambda p: p + "&iss=https://other.example.com"), "login_failed", 400)
    refused(w, b, ask(lambda p: p + "&code=another"), "login_failed", 400)
    r = refused(w, b, ask(lambda p: p + "&error=access_denied&error_description=%3Cscript%3Eread+this"), "login_failed", 400)
    assert "read this" not in r.text
    assert not [x for x in w.service.asked if x.endswith("/token")]
    refused(w, b, ask(lambda p: p.replace("code=", "code=x")), "login_failed", 400)          # the service does not know this code
    used = w.service.authorize(b.begin())
    w.service.codes.clear()
    refused(w, b, used, "login_failed", 400)
    w.service.post = lambda *a, **k: Answer(["not", "a", "login"])
    refused(w, b, w.service.authorize(b.begin()), "login_failed", 400)

    def down(*a, **k):
        raise ConnectionError("no answer, and the code was: made-up")
    w.service.post = down
    r = b.http.get(w.service.authorize(b.begin()))
    assert r.status_code == 503 and "made-up" not in r.text


def test_a_person_reads_a_page_and_not_json(w):
    r = Browser(w).http.get("/auth/callback?state=x", headers={"Accept": "text/html,*/*"})
    assert r.status_code == 409 and r.headers["content-type"].startswith("text/html") and "over, was used" in r.text and "script" not in r.text and "default-src 'none'" in r.headers["content-security-policy"]
    assert Browser(w).http.get("/v1/me", headers={"Accept": "text/html"}).headers["content-type"] == "application/problem+json"


@pytest.mark.parametrize("back", ["https://other.example.com/", "//other.example.com", "/\\other.example.com", "/console/../auth/logout", "/console/@other.example.com", "javascript:alert(1)", "/console/#a\r\nSet-Cookie: x=y", "/console", "", "/v1/me", "/console/#" + "a" * 300, "/console/#\n"])
def test_nobody_is_sent_to_another_place(w, back):
    r = Browser(w).login(back=back)
    assert r.headers["location"] == "/console/" and "x=y" not in str(r.headers)


def test_a_session_that_was_there_before_the_login_is_worth_nothing(w, c):
    """Somebody puts a session that they know into the browser of another person, and waits until that person logs in."""
    b, known = Browser(w), secrets.token_urlsafe(32)
    b.http.cookies.set(SESSION, known, domain="dexraflow.example.com", path="/")
    b.login(c.admin.subject)
    thief = Browser(w)
    thief.http.cookies.set(SESSION, known)
    assert thief.call("GET", "/v1/me").status_code == 401 and known not in [x.value for x in b.http.cookies.jar]
    first = b.session
    b.login(c.admin.subject)                            # and each login gives a new one, and ends the one before
    assert b.session != first
    thief = Browser(w)
    thief.http.cookies.set(SESSION, first)
    assert thief.call("GET", "/v1/me").status_code == 401 and b.call("GET", "/v1/me").status_code == 200


# ------------------------------------------------------------ a session
@pytest.fixture
def b(w, c):
    out = Browser(w)
    out.login(c.admin.subject)
    return out


def test_a_stolen_cookie_is_worth_nothing_after_the_logout(w, c, b):
    thief = Browser(w)
    thief.http.cookies.set(SESSION, b.session)
    assert thief.call("GET", "/v1/me").status_code == 200
    r = b.call("POST", "/auth/logout")
    assert r.json() == {"signed_in": False} and b.session is None
    assert thief.call("GET", "/v1/me").status_code == 401 and thief.call("GET", "/v1/session").json()["signed_in"] is False
    assert b.call("POST", "/auth/logout").status_code == 200        # once more does no harm


@pytest.mark.parametrize("change", ["seen_at = now() - interval '61 minutes'", "ends_at = now()"])
def test_a_session_ends_when_nobody_uses_it_and_after_twelve_hours(w, c, b, change):
    (left,) = w.pg.sql("select extract(epoch from ends_at - now())::int from browser_sessions")[0]
    assert 11.9 * 3600 < left <= 12 * 3600
    w.pg.sql("update browser_sessions set seen_at = now() - interval '59 minutes'")
    assert b.call("GET", "/v1/me").status_code == 200
    w.pg.sql(f"update browser_sessions set {change}")
    assert b.call("GET", "/v1/me").status_code == 401


def test_a_person_who_is_turned_off_or_loses_a_role_in_the_middle(w, c, b):
    assert b.call("POST", "/v1/policies/check-nothing/disable").status_code == 404      # allowed, only not there
    w.admin.set_roles(c.tenant, c.admin.id, ["viewer"])
    assert b.call("POST", "/v1/policies/check-nothing/disable").status_code == 403 and b.call("GET", "/v1/session").json()["roles"] == ["viewer"]
    w.admin.turn_off(c.tenant, c.admin.id)
    assert b.call("GET", "/v1/me").status_code == 401
    assert b.call("GET", "/v1/session").json()["signed_in"] is False and not w.pg.sql("select 1 from browser_sessions")      # not even as somebody without a project


def test_the_cookie_does_not_count_beside_another_login(w, c, b):
    me = lambda **h: b.call("GET", "/v1/me", **h)       # noqa: E731
    for wrong in ("", "Bearer ", "Bearer dxk_1_1_" + "a" * 43, "Basic eDp5", "Bearer " + "a" * 40):
        assert me(authorization=wrong).status_code == 401, wrong
    assert me(authorization=f"Bearer {c.operator.token()}").json()["person"] == f"p{c.operator.id}"
    assert me().json()["person"] == f"p{c.admin.id}"
    assert b.call("POST", "/auth/logout", authorization=f"Bearer {c.operator.token()}").status_code == 200 and me().status_code == 200       # it ended nothing


CHANGES = [("POST", "/auth/logout", None), ("POST", "/v1/projects", {"name": "x"}), ("POST", "/v1/keys", {"name": "x", "roles": ["viewer"]}), ("DELETE", "/v1/keys/1", None), ("DELETE", "/v1/connections/n8n", None), ("POST", "/v1/policies/x/disable", None)]


@pytest.mark.parametrize("headers", [
    {"X_Dexraflow_Console": None}, {"X_Dexraflow_Console": "0"}, {"Origin": None}, {"Origin": "https://other.example.com"}, {"Origin": "null"}, {"Origin": HERE + ".other.example.com"}, {"Origin": "http://dexraflow.example.com"},
    {"Sec_Fetch_Site": "cross-site"}, {"Sec_Fetch_Site": "same-site"}, {"Sec_Fetch_Site": "none"},
    {"Content_Type": "application/x-www-form-urlencoded"}, {"Content_Type": "multipart/form-data; boundary=x"}, {"Content_Type": "text/plain"}, {"Content_Type": "text/plain; application/json"}, {"Content_Type": ""}], ids=str)
def test_another_page_cannot_use_the_session(w, c, b, headers):
    for method, path, body in CHANGES:
        r = b.call(method, path, None if body is None else json.dumps(body).encode(), **{**({"Content_Type": "application/json"} if body else {}), **headers})
        assert r.status_code == 403 and r.json()["reason"] == "not_from_here", (path, r.text)
    assert b.call("GET", "/v1/me").status_code == 200 and len(b.call("GET", "/v1/connections").json()["connections"]) == 2 and not w.pg.sql("select 1 from api_keys")


def test_a_body_without_a_kind_is_not_read_either(b):
    r = b.http.request("POST", "/v1/keys", content=b'{"name": "x", "roles": ["viewer"]}', headers={"X-Dexraflow-Console": "1", "Origin": HERE})
    assert r.status_code == 403
    assert b.http.request("POST", "/v1/keys", json={"name": "x", "roles": ["viewer"]}, headers={"X-Dexraflow-Console": "1", "Origin": HERE}).status_code == 201        # an older browser does not send Sec-Fetch-Site


def test_reading_needs_the_header_of_the_console_too(b):
    """A link, a picture or a form on another page can send the cookie, and never this header."""
    for path in ("/v1/me", "/v1/session", "/v1/connections"):
        assert b.call("GET", path, X_Dexraflow_Console=None).json()["reason"] == "not_from_here"


def test_a_get_changes_nothing(w, b):
    """Every address that answers GET, asked with a session. What the tables hold is the same afterwards, but for when the session was seen."""
    held = lambda: {t: w.pg.sql(f"select * from {t} order by 1") for t in ("tenants", "people", "api_keys", "policy_versions", "connections", "allowed_targets", "audit_log", "jobs", "pending_connections", "invites")}      # noqa: E731
    before, session = held(), b.session
    for path, how in w.app.app.openapi()["paths"].items():
        if "get" in how:
            b.call("GET", path.replace("{", "").replace("}", ""))
    for path in ("/auth/logout", "/v1/projects"):
        assert b.call("GET", path).status_code == 404
    assert held() == before and b.session == session and b.call("GET", "/v1/me").status_code == 200


def test_nobody_approves_in_the_browser(w, c):
    """The session of an approver looks and rejects. What is signed is worked out on their own computer, so the terminal's own address does not take a session."""
    c.gtm.batch(2, fails=(2,))
    target = c.planned()
    b = Browser(w)
    b.login(c.approver.subject)
    code = b.call("GET", f"/v1/recovery/batches/{target}").json()["code"]
    r = b.call("POST", f"/v1/recovery/batches/{target}/approve", c.approver.signed(target, code))
    assert r.status_code == 403 and r.json()["reason"] == "not_from_here" and "--remote" in r.json()["fix"] and not c.approvals()
    assert b.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "no"}).status_code == 200


def test_there_is_no_door_for_browsers_without_a_console(w, c, b):
    w.settings.console = None
    client = TestClient(api.create(w.settings), base_url=HERE, follow_redirects=False)
    assert client.get("/auth/login").status_code == client.get("/auth/callback").status_code == 404
    h = {"X-Dexraflow-Console": "1", "Cookie": f"{SESSION}={b.session}; dexraflow={b.session}"}
    assert client.get("/v1/me", headers=h).status_code == 401 and client.get("/v1/session", headers=h).json()["login"] is False


def test_on_ones_own_computer_the_cookie_has_another_name(tmp_path):
    with pytest.raises(DexraflowError, match="public address"):
        web.origin_of("http://localhost:8710", False)
    assert web.origin_of("http://localhost:8710/", True) == "http://localhost:8710" and web.origin_of("https://Dexraflow.example.com:443", False) == HERE
    for wrong in ("", "http://dexraflow.example.com", "https://x@dexraflow.example.com", "https://dexraflow.example.com/path", "ftp://localhost"):
        with pytest.raises(DexraflowError):
            web.origin_of(wrong, True)
    world = with_console(ServerWorld(tmp_path, local=True), "http://localhost:8710")
    try:
        b = Browser(world, "http://localhost:8710")
        where = b.begin()
        said = parse_qs(urlsplit(where).query)
        assert said["redirect_uri"] == ["http://localhost:8710/auth/callback"]
        assert {x.name: x.secure for x in b.http.cookies.jar} == {"dexraflow-login": False}
    finally:
        world.close()


def test_while_everything_is_held_nobody_logs_in(w, c, b):
    back = Browser(w)
    at = w.service.authorize(back.begin(), c.admin.subject)
    w.pg.sql("update dexraflow_meta set value = 'restored' where key = 'hold'")
    assert b.call("GET", "/v1/me").status_code == 401
    r = back.http.get(at)
    assert r.status_code == 503 and r.json()["reason"] == "held"


# ------------------------------------------------------------ access tokens
def test_a_token_has_to_end_within_a_day_and_belong_to_a_program_of_ours(w, c):
    now, p = int(time.time()), c.operator
    status = lambda **more: w.call(p.token(**more), "GET", "/v1/me").status_code      # noqa: E731
    assert status(exp=now - 60 + 24 * 3600, iat=now - 60) == 200 and status(exp=now - 60 + 24 * 3600 + 1, iat=now - 60) == 401
    assert status(sub_profile="ai_agent") == status(sub_profile=["ai_agent"]) == status(sub_profile="user ai_agent") == 401 and status(sub_profile="user") == 200
    assert status(client_id="somebody-else") == 200
    w.settings.logins.clients = frozenset({"cli", "other-of-ours"})
    assert status() == status(client_id="somebody-else") == status(azp="somebody-else") == status(client_id="cli", azp="somebody-else") == status(client_id=["cli"]) == 401
    assert status(client_id="cli") == status(azp="cli") == 200


# ------------------------------------------------------------ the limits before anybody is known
def test_healthz_says_only_that_it_runs(w, c, monkeypatch):
    w.settings.senders_a_minute, w.settings.ready = 1, lambda: "it was put back"
    client = TestClient(api.create(w.settings))
    with monkeypatch.context() as m:
        m.setattr(api.psycopg2, "connect", lambda *a, **k: pytest.fail("the database was asked"))
        for _ in range(5):                              # what stands in front asks it all the time, and has no login
            r = client.request("GET", "/healthz", content=b"x" * 300_000)
            assert (r.status_code, r.json()) == (200, {"ok": True})
    assert client.get("/v1/login").status_code == 503 and client.get("/v1/login").status_code == 429


def test_healthz_answers_when_every_thread_is_taken(w, c, shared):
    mine = [{"Authorization": f"Bearer {x.operator.token()}"} for x in (c, w.ready("Another"), w.ready("A third"))]        # one alone may not have so many here
    assert [shared.get("/v1/me", headers=x).status_code for x in mine] == [200] * 3
    hangs, inside = threading.Event(), threading.Semaphore(0)
    w.settings.ready = lambda: (inside.release(), hangs.wait(20))[2:]
    with concurrent.futures.ThreadPoolExecutor(46) as pool:
        others = [pool.submit(shared.get, "/v1/login", headers=mine[i % 3]) for i in range(45)]
        try:
            assert all(inside.acquire(timeout=10) for _ in range(40))          # as many threads as there are
            assert pool.submit(shared.get, "/healthz").result(5).status_code == 200
        finally:
            hangs.set()
        assert {f.result().status_code for f in others} == {200}


@pytest.fixture
def connections(monkeypatch):
    """How many connections the login check had open at the same time."""
    now, most, lock, real = [0], [0], threading.Lock(), auth.open_to

    def opened(dsn):
        c = real(dsn)
        with lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
        time.sleep(0.01)

        class Counted:
            def __enter__(self): return c.__enter__()
            def __exit__(self, *a): return c.__exit__(*a)
            def cursor(self): return c.cursor()

            def close(self):
                with lock:
                    now[0] -= 1
                c.close()
        return Counted()
    monkeypatch.setattr(auth, "open_to", opened)
    real_connection = auth.Connection

    class Slow(real_connection):
        def __init__(self, *a):
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            super().__init__(*a)
            time.sleep(0.02)

        def close(self):
            super().close()
            with lock:
                now[0] -= 1
    monkeypatch.setattr(auth, "Connection", Slow)
    return most


def flood(w, headers, senders, times, at="/v1/me", threads=60):
    """Many requests at the same moment, each with a login that nobody has. Their answers."""
    ask = lambda i: w.shared.get(at, headers={**headers(i), "made-up-sender": senders(i)}).status_code      # noqa: E731
    with concurrent.futures.ThreadPoolExecutor(threads) as pool:
        return list(pool.map(ask, range(times)))


@pytest.fixture
def shared(w):
    """One server for all requests of a test, with its one set of threads: `TestClient` makes a new one for each request otherwise."""
    with TestClient(w.app, raise_server_exceptions=False) as client:
        w.shared = client
        yield client


invented = lambda i: {"Authorization": f"Bearer dxk_1_{i + 1}_{secrets.token_urlsafe(32)}"}      # noqa: E731


def test_a_sender_who_guesses_is_stopped_before_the_database_is_asked(w, c, connections, shared):
    ask = lambda sender="192.0.2.1", **h: shared.get("/v1/me", headers={"made-up-sender": sender, **(h or invented(1))})      # noqa: E731
    asked, real = [], auth.Auth._program
    auth.Auth._program, before = lambda self, key: asked.append(1) or real(self, key), real
    try:
        codes = [ask().status_code for _ in range(60)]
    finally:
        auth.Auth._program = before
    assert codes[:20] == [401] * 20 and set(codes[30:]) == {429} and len(asked) == codes.count(401) <= web.SENDER / web.WRONG + 2      # each wrong one counts as ten
    r = ask()
    assert r.headers["retry-after"] and r.json()["reason"] == "too_many_requests" and r.json()["retryable"]
    assert ask(Authorization=f"Bearer {c.operator.token()}").status_code == 429       # a good login from there that is new has to wait too
    assert ask("192.0.2.2", Authorization=f"Bearer {c.operator.token()}").status_code == 200


def test_a_request_of_a_stranger_who_sends_too_much_is_not_even_read(w, c, shared):
    w.settings.sender_a_minute = 1
    client, read = TestClient(api.create(w.settings), raise_server_exceptions=False), []

    def body():
        read.append(1)
        yield b"{}"
    codes = [client.post("/v1/policies", content=body(), headers=invented(1)).status_code for _ in range(3)]
    assert codes[0] == 401 and codes[1:] == [429, 429]
    import asyncio
    sent = []

    async def receive():
        read.append("read")
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)
    app, scope = api.create(w.settings), {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": "/v1/policies", "raw_path": b"/v1/policies", "root_path": "", "scheme": "http", "query_string": b"",
                                          "headers": [(b"authorization", invented(1)["Authorization"].encode())], "client": ("192.0.2.1", 1), "server": ("127.0.0.1", 80)}
    asyncio.run(app(dict(scope), receive, send))
    read.clear()
    asyncio.run(app(dict(scope), receive, send))
    assert [m["status"] for m in sent if m["type"] == "http.response.start"] == [401, 429] and not read


def test_a_customer_is_served_while_strangers_flood(w, c, connections, shared):
    """From one address, and from a thousand: whoever was let in before does not stand in the same line."""
    other, key = w.ready("Another customer"), w.admin.add_key(c.tenant, c.operator.id, "our program", ["viewer"])
    mine = {"Authorization": f"Bearer {key}", "made-up-sender": "198.51.100.7"}
    assert shared.get("/v1/me", headers=mine).status_code == 200
    connections[0] = 0
    end, codes, took = threading.Event(), [], []

    def customer():
        while not end.is_set():
            at = time.monotonic()
            codes.append(shared.get("/v1/me", headers=mine).status_code)
            took.append(time.monotonic() - at)
            time.sleep(0.05)
    t = threading.Thread(target=customer)
    t.start()
    try:
        one = flood(w, invented, lambda i: "192.0.2.1", 300)
        # new here, and while only one address floods, a stranger from elsewhere gets in too
        new = shared.get("/v1/me", headers={"Authorization": f"Bearer {other.operator.token()}", "made-up-sender": "198.51.100.8"}).status_code
        began = time.monotonic()
        many = flood(w, invented, lambda i: f"10.0.{i // 250}.{i % 250}", 900)
        seconds = time.monotonic() - began
    finally:
        end.set()
        t.join()
    assert set(codes) == {200} and len(codes) > 5 and max(took) < 3, (codes, max(took))
    # Each login that is refused counts as WRONG requests, but only when it was refused: as many as may be here at the same time can be let in before that.
    # And with each second there is room for a few more: on a busy computer this takes longer
    assert one.count(429) > 200 and new == 200 and many.count(401) <= web.SENDERS / web.WRONG * (1 + (seconds + 1) / 60) + web.ALL_HERE, (one.count(401), many.count(401), seconds)
    assert many.count(429) + many.count(401) == 900
    assert connections[0] <= web.AT_ONCE + 1            # those of strangers, and the one of the customer


def test_tokens_with_names_of_keys_that_nobody_knows_do_not_use_up_the_threads(w, c, shared):
    """While the login service hangs: a program's key needs no answer from there, and a person whose token is known does not wait for it."""
    key, person = {"Authorization": f"Bearer {w.admin.add_key(c.tenant, c.operator.id, 'our program', ['viewer'])}"}, {"Authorization": f"Bearer {c.operator.token()}"}
    assert shared.get("/v1/me", headers=key).status_code == shared.get("/v1/me", headers=person).status_code == 200
    hangs, asked = threading.Event(), threading.Event()
    w.service.wait = lambda: (asked.set(), hangs.wait(20))
    w.settings.logins._tried = w.settings.logins._read = time.monotonic() - auth.KEYS_FRESH - 1
    wrong = lambda i: {"Authorization": "Bearer " + jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "sub": "x", "iat": 1, "exp": 2}, LOGIN_KEY, algorithm="RS256", headers={"kid": f"made-up-{i}"})}      # noqa: E731
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        others = pool.submit(flood, w, wrong, lambda i: f"10.0.0.{i}", 120, "/v1/me", 80)
        try:
            assert asked.wait(10)
            at = time.monotonic()
            for _ in range(5):
                assert shared.get("/v1/me", headers=key).status_code == shared.get("/v1/me", headers=person).status_code == 200
            took, done = time.monotonic() - at, others.done()
        finally:
            hangs.set()
        codes = others.result()
    assert took < 3 and not done and set(codes) <= {401, 429, 503}


def test_a_login_service_that_hangs_holds_only_a_few_places(w, c, shared):
    """Somebody begins many logins and sends a code for each, while the service does not answer."""
    begun = []
    for _ in range(web.EXCHANGES + 4):
        b = Browser(w)
        begun.append((b, w.service.authorize(b.begin())))
    hangs, inside = threading.Event(), []
    w.service.wait = lambda: (inside.append(1), hangs.wait(20))
    with concurrent.futures.ThreadPoolExecutor(len(begun)) as pool:
        answers = [pool.submit(shared.get, back, headers={"Cookie": f"{BEGUN}={b.http.cookies.get(BEGUN)}", "made-up-sender": f"192.0.2.{i}"}, follow_redirects=False) for i, (b, back) in enumerate(begun)]
        try:
            late = [f.result().status_code for f in concurrent.futures.wait(answers, 10, concurrent.futures.FIRST_COMPLETED).done]
            assert shared.get("/v1/me", headers={"Authorization": f"Bearer {c.operator.token()}", "made-up-sender": "198.51.100.8"}).status_code == 200      # new here, and the others still wait
        finally:
            hangs.set()
        codes = [f.result().status_code for f in answers]
    assert set(late) == {429} and codes.count(303) == web.EXCHANGES == len(inside)


def test_a_customer_above_the_limit_does_not_have_the_database_asked(w, c, monkeypatch):
    w.settings.a_minute = 30
    token, asked = c.operator.token(), []
    assert w.call(token, "GET", "/v1/me").status_code == 200
    real = auth.open_to
    monkeypatch.setattr(auth, "open_to", lambda dsn: asked.append(1) or real(dsn))
    codes = [w.call(token, "GET", "/v1/login").status_code for _ in range(10)] + [w.call(token, "GET", "/v1/me").status_code for _ in range(40)]
    assert codes.count(429) >= 20 and len(asked) == codes[10:].count(200)


def test_a_key_that_is_turned_off_is_a_stranger_again(w, c, shared):
    mine = {"Authorization": f"Bearer {w.admin.add_key(c.tenant, c.operator.id, 'our program', ['viewer'])}"}
    ask = lambda: shared.get("/v1/me", headers=mine).status_code      # noqa: E731
    assert ask() == 200
    w.pg.sql("update api_keys set off_at = now()")
    codes = [ask() for _ in range(60)]
    assert codes[0] == 401 and codes.count(429) > 20


@pytest.mark.parametrize("what", ["key", "session"])
def test_what_was_turned_off_cannot_use_up_its_customers_limit(w, c, monkeypatch, what):
    """It asks only addresses that check no login, so it is never refused. A minute after its last check it is a stranger, however often it came in between."""
    now, w.settings.a_minute = [time.monotonic()], 30
    for module in (auth, api):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    if what == "key":
        mine = {"Authorization": f"Bearer {w.admin.add_key(c.tenant, c.operator.id, 'leaked', ['viewer'])}"}
        assert w.client.get("/v1/me", headers=mine).status_code == 200
        w.pg.sql("update api_keys set off_at = now()")
    else:
        b = Browser(w)
        b.login(c.operator.subject)
        mine = {"Cookie": f"{SESSION}={b.session}"}
        assert b.call("GET", "/v1/me").status_code == 200 and b.call("POST", "/auth/logout").status_code == 200
    for _ in range(3):
        now[0] += 19
        assert w.client.get("/v1/login", headers=mine).status_code == 200
    now[0] += 4
    assert [w.client.get("/v1/login", headers=mine).status_code for _ in range(60)] == [200] * 60         # as a stranger, with the limit of its address
    assert c.admin.call("GET", "/v1/me").status_code == 200


def test_somebody_without_a_project_is_a_stranger(w, c, shared, monkeypatch):
    """Anybody can have a login at the login service. Only a customer has a limit of their own."""
    monkeypatch.setattr(web, "time", SimpleNamespace(monotonic=lambda at=time.monotonic(): at))      # the limit fills up again while a slow computer asks
    who = {"Authorization": "Bearer " + jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "sub": "nobody-yet", "iat": int(time.time()), "exp": int(time.time()) + 600}, LOGIN_KEY, algorithm="RS256", headers={"kid": "one"})}
    codes = [shared.get("/v1/session", headers=who).status_code for _ in range(web.SENDER + 40)]
    assert codes[0] == 200 and codes.count(429) >= 40


def test_the_senders_address_is_believed_from_our_own_proxy_only():
    class Request:
        def __init__(self, here, *said):
            self.client = here and type("C", (), {"host": here})
            self.headers = type("H", (), {"getlist": lambda s, k: list(said)})()
    ours = (ip_network("10.0.0.0/8"), ip_network("fd00::/8"))
    who = lambda *a: web.sender(Request(*a), ours)      # noqa: E731
    assert who("192.0.2.1", "198.51.100.7") == "192.0.2.1"                          # whoever connects directly can write what they like
    assert who("10.0.0.5", "198.51.100.7") == who("::ffff:10.0.0.5", "198.51.100.7") == "198.51.100.7"
    assert who("10.0.0.5", "1.1.1.1, 198.51.100.7") == who("10.0.0.5", "1.1.1.1", "2.2.2.2,198.51.100.7") == "198.51.100.7"       # what stands before it came from outside
    assert who("10.0.0.5") == who("10.0.0.5", "unknown") == who("10.0.0.5", "198.51.100.7, ") == "10.0.0.5"
    assert who("fd00::1", "2001:db8:1:2:3:4:5:6") == who("2001:db8:1:2::9") == "2001:db8:1:2::/64" and who("2001:db8:1:3::9") != who("2001:db8:1:2::9")
    assert who(None) == "nobody" and who("testclient") == "testclient"
    assert web.sender(Request("10.0.0.5", "198.51.100.7"), ()) == "10.0.0.5"


def test_the_limit_counts_for_the_address_that_the_proxy_wrote(w, c):
    w.settings.proxies, w.settings.sender_a_minute = (ip_network("10.0.0.0/8"),), 2
    client = TestClient(Senders(api.create(w.settings)))
    ask = lambda here, said: client.get("/v1/login", headers={"made-up-sender": here, "X-Forwarded-For": said}).status_code      # noqa: E731
    assert [ask("10.0.0.5", f"{i}.1.1.1, 198.51.100.7") for i in range(1, 5)] == [200, 200, 429, 429] and ask("10.0.0.5", "198.51.100.8") == 200
    assert [ask("192.0.2.1", f"198.51.100.{i}") for i in range(20, 24)] == [200, 200, 429, 429]


def test_the_list_of_senders_does_not_grow_for_ever(monkeypatch):
    door, now = web.Door(60, 10**9), [1000.0]
    monkeypatch.setattr(web.time, "monotonic", lambda: now[0])
    for i in range(12_000):
        now[0] += 0.001
        with door.guest(str(i)):
            pass
    assert len(door._seen) <= 5001 and not door._here


def test_how_many_requests_of_strangers_are_here_at_once():
    door, held = web.Door(10**6, 10**6), []

    def come(who):
        g = door.guest(who)
        g.__enter__()
        held.append(g)
    for _ in range(web.HERE):
        come("one")
    with pytest.raises(DexraflowError, match="Too many"):
        come("one")
    for i in range(web.ALL_HERE - web.HERE):
        come(f"another {i}")
    with pytest.raises(DexraflowError, match="Too many"):
        come("a new one")
    for g in held:
        g.__exit__(None, None, None)
    held.clear()
    come("one")


def test_how_many_requests_of_one_customer_are_here_at_once(w, c, monkeypatch):
    door = web.Door()
    held = [door.customer(1) for _ in range(web.HERE)] + [door.customer(2)]
    for x in held:
        x.__enter__()
    with pytest.raises(DexraflowError, match="at the same time"), door.customer(1):
        pass
    for x in held:
        x.__exit__(None, None, None)
    assert not door._customers
    assert c.operator.call("GET", "/v1/me").status_code == 200
    monkeypatch.setattr(web, "HERE", 0)
    r = c.operator.call("GET", "/v1/me")
    assert (r.status_code, r.json()["reason"], r.json()["retryable"]) == (429, "too_many_requests", True)


@pytest.mark.parametrize("known, most", [(True, web.ALL_READS), (False, web.READS)])
def test_who_sends_slowly_keeps_out_only_others_who_send(w, c, monkeypatch, known, most):
    door = web.Door()
    held = [door.reading(known) for _ in range(most)] + [door.reading(not known)]
    for x in held:
        x.__enter__()
    with pytest.raises(DexraflowError, match="Too many"), door.reading(known):
        pass
    with door.guest("somebody whose request is whole"), door.customer(1):
        pass
    for x in held:
        x.__exit__(None, None, None)
    assert set(door._reads.values()) == {0}
    assert c.operator.call("GET", "/v1/me").status_code == 200
    monkeypatch.setattr(web, "ALL_READS" if known else "READS", 0)
    token = c.operator.token()                      # one: a token of the next second is another one, and the server does not know it yet
    ask = (lambda *a: w.call(token, *a)) if known else lambda way, path, body=None: TestClient(api.create(w.settings)).request(way, path, json=body)
    assert ask("GET", "/v1/me").status_code == (200 if known else 401)              # it sends nothing, so nobody waits for it
    r = ask("POST", "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"})
    assert (r.status_code, r.json()["reason"], r.json()["retryable"]) == (429, "too_many_requests", True)


def test_no_answer_sends_a_client_to_http(w, c):
    """This program sees plain http, because TLS ends in front of it. A client that follows a redirect sends its request again, with the key in it."""
    said = {"service": "hubspot", "address": str(4242000 + c.tenant), "key": "made-up-hubspot-key-2"}
    assert w.client.post("/v1/connections/", json=said, headers={"Authorization": f"Bearer {c.admin.token()}"}, follow_redirects=False).status_code == 404
    paths = {r.path for r in w.app.app.routes if "{" not in r.path}
    assert len(paths) > 20
    w.settings.senders_a_minute = 10**6
    client = TestClient(api.create(w.settings), follow_redirects=False)
    for i, path in enumerate(sorted(paths)):
        for there in (path + "/", path.rstrip("/")):
            r = client.get(there or "/", headers={"Authorization": f"Bearer {c.admin.token()}"})
            assert "location" not in r.headers or r.headers["location"] == "/console/" or r.headers["location"].startswith("https://"), there


def test_a_login_that_is_begun_counts_for_more(w):
    """Each one is a row in the database, and anybody can begin one."""
    client = TestClient(w.app, base_url=HERE, follow_redirects=False)
    codes = [client.get("/auth/login").status_code for _ in range(web.SENDER // web.BEGUN + 20)]
    assert codes.count(429) >= 10 and len(w.pg.sql("select 1 from flows")) == codes.count(303) < web.SENDER // web.BEGUN + 10


# ------------------------------------------------------------ the settings
def test_the_settings_of_the_console(monkeypatch):
    from dexraflow.server import run
    for name in ("CONSOLE_CLIENT_ID", "CONSOLE_CLIENT_SECRET", "LOGIN_ISSUER", "LOGIN_AUDIENCE"):
        monkeypatch.delenv(f"DEXRAFLOW_{name}", raising=False)
    assert run._console() is None
    monkeypatch.setenv("DEXRAFLOW_CONSOLE_CLIENT_ID", CONSOLE)
    with pytest.raises(DexraflowError, match="CLIENT_SECRET"):
        run._console()
    monkeypatch.setenv("DEXRAFLOW_CONSOLE_CLIENT_SECRET", SECRET)
    with pytest.raises(DexraflowError, match="LOGIN_ISSUER"):
        run._console()
    monkeypatch.setenv("DEXRAFLOW_LOGIN_ISSUER", ISSUER)
    monkeypatch.setenv("DEXRAFLOW_LOGIN_AUDIENCE", CONSOLE)
    with pytest.raises(DexraflowError, match="must not be the client id"):
        run._console()
    monkeypatch.setenv("DEXRAFLOW_LOGIN_AUDIENCE", AUDIENCE)
    assert run._console() == web.Console(CONSOLE, SECRET)


def test_the_api_starts_with_its_settings(tmp_path, monkeypatch):
    """What is read from the environment arrives where it belongs: once each, by name."""
    import uvicorn

    from dexraflow.server import run
    from dexraflow.server.vault import make_key
    make_key(tmp_path)
    (tmp_path / "journal").touch()
    for name, value in {"API_DSN": "host=/tmp", "WORKER_PUB": str(tmp_path / "worker.pub"), "JOURNAL": str(tmp_path / "journal"), "LOGIN_ISSUER": ISSUER, "LOGIN_AUDIENCE": AUDIENCE, "LOGIN_CLIENT_ID": "cli", "LOGIN_CLIENTS": "cli, another",
                        "CONSOLE_CLIENT_ID": CONSOLE, "CONSOLE_CLIENT_SECRET": SECRET, "HUBSPOT_CLIENT_ID": "made-up-app", "HUBSPOT_CLIENT_SECRET": "made-up-secret-of-the-app", "ENVIRONMENT": "", "TEST_ACCOUNTS": "", "WORKER_KEY": "", "PUBLIC_URL": ""}.items():
        monkeypatch.setenv(f"DEXRAFLOW_{name}", value)
    made, how = [], {}
    monkeypatch.setattr(api, "create", lambda settings: made.append(settings))
    monkeypatch.setattr(uvicorn, "run", lambda app, **k: how.update(k))
    monkeypatch.setattr(run, "_logs", lambda: None)
    monkeypatch.setattr(run.Guard, "start", lambda self: ("made-up", "local"))
    assert run.api(8710, True) == 0
    s = made[0]
    assert (s.client_id, s.local, s.public_url, s.console, s.only, s.logins.clients) == ("cli", True, "http://localhost:8710", web.Console(CONSOLE, SECRET), None, {"cli", "another"})
    assert (s.hubspot.client_id, s.hubspot.wait, run.hubspot().wait) == ("made-up-app", run.HUBSPOT_WAIT, 60)       # the worker has the time that HubSpot asks for
    assert how["proxy_headers"] is False            # or uvicorn itself would believe what a sender on this computer writes
