"""A server with two names: one for people and their browsers, and one for programs and the command line. Each does its own work and nothing else."""
import socket

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
import requests  # noqa: E402
import test_server_web as TW  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from server_world import ISSUER, Person, ServerWorld  # noqa: E402
from test_server_client import Wire  # noqa: E402
from test_server_run import Programs, _status, given  # noqa: E402
from test_server_web import SESSION, Browser, person_token, with_console  # noqa: E402

from dexraflow import remote  # noqa: E402
from dexraflow.client import ApiError, Dexraflow  # noqa: E402
from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.server import run  # noqa: E402

APP, API = "https://app.example.com", "https://api.example.com"
needs_postgres = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")


@pytest.fixture(autouse=True)
def no_settings(monkeypatch):
    for name in ("LISTEN", "PUBLIC_URL", "API_URL", "PROXIES"):
        monkeypatch.delenv(f"DEXRAFLOW_{name}", raising=False)


def both(app, url=APP, api=API):
    hosts = [frozenset({u.split("//")[1], u.split("//")[1] + ":443"}) for u in (url, api)]
    return run.Named(app, hosts[0], url, api, hosts[1])


# ---------------------------------------------------------------- the setting
def test_the_second_name_is_as_strict_as_the_first_and_another_one(monkeypatch):
    given(monkeypatch, listen="0.0.0.0", proxies="10.0.0.0/24", public_url=APP, api_url=API + "/")
    f = run.front(False, 8710)
    assert (f.url, f.hosts, f.api, f.api_hosts) == (APP, {"app.example.com", "app.example.com:443"}, API, {"api.example.com", "api.example.com:443"})
    for wrong in ("http://api.example.com", "http://localhost", "https://", "api.example.com", API + "/v1", API + "?x", API + "#x", API + ":0", API + ":x", "https://name:password@api.example.com", "https://a b.example.com", API + "\r\nx: y"):
        given(monkeypatch, api_url=wrong)
        with pytest.raises(DexraflowError, match="DEXRAFLOW_API_URL must be like"):
            run.front(False, 8710)
    for same in (APP, APP + "/", "https://APP.example.com", APP + ":8443", "https://app.example.com."):        # a browser sends a cookie to each port of a name
        given(monkeypatch, api_url=same)
        with pytest.raises(DexraflowError, match="another name"):
            run.front(False, 8710)
    given(monkeypatch, api_url=API, public_url="", listen="127.0.0.1", proxies="")
    with pytest.raises(DexraflowError, match="another name"):
        run.front(False, 8710)
    with pytest.raises(DexraflowError, match="--local"):
        run.front(True, 8710)
    given(monkeypatch, api_url="")
    assert run.front(False, 8710) == run.Front("127.0.0.1", "", None, ())


# ---------------------------------------------------------------- what each name answers
def heard():
    """An app that takes everything, and what it got to see."""
    got = []

    async def app(scope, receive, send):
        got.append((scope["path"], {k.decode(): v.decode() for k, v in scope["headers"]}))
        await send({"type": "http.response.start", "status": 200, "headers": [(b"set-cookie", b"a=b"), (b"X-Content-Type-Options", b"nosniff"), (b"access-control-allow-origin", b"none")]})
        await send({"type": "http.response.body", "body": b"in"})
    return got, app


def test_each_name_does_its_own_work_only():
    got, app = heard()
    people, programs = (TestClient(both(app), base_url=u) for u in (APP, API))
    key = {"Authorization": "Bearer made-up"}
    pages = ("/", "/console", "/console/", "/console/app.js", "/auth/login", "/auth/callback", "/auth/logout", "/connect/hubspot/callback", "/v1", "/V1/me", "/console/../v1x", "/docs", "/redoc", "/openapi.json")
    for path in ("/console/", "/auth/callback?code=x", "/connect/hubspot/callback?code=x", "/v1/me", "/v1/session", "/v1/openapi.json"):
        assert people.get(path).status_code == 200, path
    for path in ("/v1/me", "/v1/recovery/plans", "/v1/openapi.json"):
        assert programs.get(path, headers=key).status_code == 200, path
    assert programs.get("/v1/login").status_code == 200         # what `dexraflow login` asks first
    got.clear()

    for path in pages:
        for headers in ({}, key):
            r = programs.get(path, headers=headers, follow_redirects=False)
            assert (r.status_code, r.json()["reason"]) == (421, "other_address") and APP in r.json()["fix"] and "location" not in r.headers, path
    for method, path in (("GET", "/v1/me"), ("POST", "/v1/keys"), ("OPTIONS", "/v1/me"), ("GET", "/v1/session"), ("GET", "/v1/login/"), ("GET", "/v1/openapi.json")):
        r = programs.request(method, path, headers={"Cookie": "__Host-dexraflow=made-up", "Origin": APP, "X-Dexraflow-Console": "1"})
        assert (r.status_code, r.json()["reason"], r.headers["www-authenticate"]) == (401, "not_signed_in", "Bearer"), path
    for path in (*pages, "/v1/me", "/v1/session"):
        for value in ("Bearer made-up", "Bearer dxk_made_up", "Basic x", ""):
            r = people.get(path, headers={"Authorization": value})
            assert (r.status_code, r.json()["reason"]) == (421, "other_address") and API in r.json()["fix"], path
    r = people.get("/v1/login")                                 # so nobody logs in there, with a code in the browser, for nothing
    assert (r.status_code, r.json()["reason"]) == (421, "other_address") and API in r.json()["fix"]
    assert not got                                              # nothing behind it was asked
    assert all(x.headers["connection"] == "close" and x.headers["cache-control"] == "no-store" for x in (r, programs.get("/"), programs.get("/v1/me")))


def test_a_cookie_is_neither_read_nor_set_at_the_name_for_programs():
    got, app = heard()
    people, programs = (TestClient(both(app), base_url=u) for u in (APP, API))
    r = programs.get("/v1/me", headers=[("Authorization", "Bearer made-up"), ("Cookie", "__Host-dexraflow=1"), ("cookie", "x=2")])
    assert r.status_code == 200 and "cookie" not in got[-1][1] and got[-1][1]["authorization"] == "Bearer made-up" and "set-cookie" not in r.headers
    r = people.get("/v1/me", headers={"Cookie": "__Host-dexraflow=1"})
    assert got[-1][1]["cookie"] == "__Host-dexraflow=1" and r.headers["set-cookie"] == "a=b"


def test_both_names_and_no_third_one():
    got, app = heard()
    c, one = TestClient(both(app)), TestClient(run.Named(app, frozenset({"app.example.com"})))
    key = {"Authorization": "Bearer made-up"}
    for host in ("api.example.com", "API.example.com", "api.example.com:443"):
        assert c.get("/v1/me", headers={**key, "Host": host}).status_code == 200
    got.clear()
    for host in ("evil.example.com", "10.0.0.7", "api.example.com:80", "api.example.com:8710", "api.example.com.", "x.api.example.com", "example.com", "", "api.example.com, app.example.com"):
        r = c.get("/v1/me", headers={**key, "Host": host})
        assert (r.status_code, r.json()["reason"]) == (421, "other_host"), host
    for hosts in ((), (b"api.example.com", b"app.example.com"), (b"app.example.com", b"api.example.com"), (b"api.example.com", b"api.example.com")):
        assert _status(both(app), hosts) == 421
    assert not got and c.get("/healthz", headers={"Host": "10.0.0.7:8710"}).status_code == 200          # a load balancer asks by number
    assert [c.get("/healthz", headers={"Host": h}).status_code for h in ("api.example.com", "app.example.com")] == [200, 200]
    # Each answer tells a browser to stay with https, also a refusal. With one name nothing is new.
    for r in (c.get("/console/", headers={"Host": "app.example.com"}), c.get("/", headers={"Host": "api.example.com"}), c.get("/v1/me", headers={"Host": "api.example.com"}), c.get("/v1/me", headers={"Host": "app.example.com", **key})):
        assert r.headers["strict-transport-security"] == "max-age=31536000" and r.headers["x-content-type-options"] == "nosniff"
    r = one.get("/v1/me", headers={**key, "Host": "app.example.com", "Cookie": "x=1"})
    assert r.status_code == 200 and "strict-transport-security" not in r.headers and got[-1][1]["cookie"] == "x=1" and r.headers["set-cookie"] == "a=b"


# ---------------------------------------------------------------- the whole API behind both
@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.setattr(Person, "token", lambda self, **more: person_token(self, **more))
    monkeypatch.setattr(TW, "HERE", APP)        # what the made-up login service expects to be asked for
    world = with_console(ServerWorld(tmp_path), APP, api_url=API)
    world.app = both(world.app)
    world.client = TestClient(world.app, base_url=API, raise_server_exceptions=False)
    yield world
    world.close()


@needs_postgres
def test_a_login_of_one_name_is_no_use_at_the_other(w):
    c = w.ready()
    al, token = Browser(w, APP), {"Authorization": f"Bearer {c.approver.token()}"}
    al.login(c.admin.subject, c.admin.name)
    assert al.session and al.call("GET", "/v1/me").json()["name"] == c.admin.name and al.call("GET", "/v1/session").json()["api"] == API
    # The session of the browser, sent to the name for programs by a page or a program that has it
    cookie = {"Cookie": f"{SESSION}={al.session}", "X-Dexraflow-Console": "1", "Origin": APP}
    assert w.client.get("/v1/me", headers=cookie).status_code == 401
    assert w.client.get("/v1/me", headers={**cookie, **token}).json()["name"] == c.approver.name     # with a login beside it, the login counts and not the cookie
    # A login or key at the name for people
    r = al.call("GET", "/v1/me", Authorization=token["Authorization"])
    assert (r.status_code, r.json()["reason"]) == (421, "other_address")
    # What the console writes has to come from itself, and the other name is not itself
    for origin in (API, "https://evil.example.com", "null"):
        assert al.call("POST", "/v1/keys", {"name": "x", "roles": ["viewer"]}, Origin=origin, Sec_Fetch_Site="same-site").status_code == 403, origin
    c.gtm.batch(2, fails=(2,))
    target, sam = c.planned(), Browser(w, APP)
    sam.login(c.approver.subject, c.approver.name)
    said = sam.call("POST", f"/v1/recovery/batches/{target}/approve", {"statement": "x", "signature": "x"}).json()
    assert said["reason"] == "not_from_here" and said["fix"] == f"Run: dexraflow login --server {API} and then dexraflow recovery approve {target} --remote", said
    made = al.call("POST", "/v1/keys", {"name": "x", "roles": ["viewer"]})
    assert made.status_code == 201, made.text
    assert Dexraflow(API, api_key=made.json()["key"], session=Wire(w)).me()["roles"] == ["viewer"]
    assert [s["url"] for s in w.client.get("/v1/openapi.json", headers=token).json()["servers"]] == [API]


@needs_postgres
def test_the_description_names_for_each_address_the_server_that_answers_there(w):
    """Whoever makes a client from it asks at the address that it names. So each one is asked at the address for programs, with a login: it has to know every one of those, and none of the others."""
    token = {"Authorization": f"Bearer {w.ready().admin.token()}"}
    said, browsers = w.client.get("/v1/openapi.json", headers=token).json(), set()
    for path, how in said["paths"].items():
        for method, about in how.items():
            r = w.client.request(method, path.replace("{", "").replace("}", ""), headers=token, json={"account": "4242"} if path.endswith("/confirm") else None, follow_redirects=False)
            elsewhere = r.status_code == 421 or r.status_code == 403 and r.json()["reason"] == "not_from_here"
            assert [x["url"] for x in about.get("servers", said["servers"])] == [APP if elsewhere else API], f"{method} {path}: {r.status_code} {r.text}"
            browsers |= {path} if elsewhere else set()
    assert browsers == {"/auth/login", "/auth/callback", "/auth/logout", "/v1/connections/hubspot/login", "/v1/connections/hubspot/pending", "/v1/connections/hubspot/confirm"}
    one = with_console(w, APP, api_url="").app.app.openapi()       # with one address there is nothing to tell apart
    assert "servers" not in one and not [x for how in one["paths"].values() for x in how.values() if "servers" in x]


@needs_postgres
def test_a_program_at_the_wrong_name_is_told_the_right_one(w, tmp_path, monkeypatch):
    monkeypatch.setenv("DEXRAFLOW_LOGIN_FILE", str(tmp_path / "me" / "login.json"))
    with pytest.raises(ApiError) as e:
        Dexraflow(APP, api_key="dxk_made_up", session=Wire(w)).me()
    assert e.value.status == 421 and API in f"{e.value} {e.value.fix}"
    wire, asked = Wire(w), []
    own = wire.request
    wire.request = lambda method, url, **kw: (asked.append(url), own(method, url, **{"headers": {}, **kw}))[1]
    with pytest.raises(DexraflowError) as e:                    # told, and not taken there: a login goes only where the person said
        remote.login(APP, out=lambda s: None, session=wire, sleep=lambda s: None)
    assert API in e.value.fix and asked == [f"{APP}/v1/login"] and not (tmp_path / "me").exists()


@needs_postgres
def test_nobody_gets_a_second_share_of_the_limits_by_the_second_name(w):
    """Whoever asks at both is one sender."""
    app = with_console(w, APP, api_url=API, sender_a_minute=6).app
    people, programs = (TestClient(both(app), base_url=u, raise_server_exceptions=False) for u in (APP, API))
    said = [(programs.get("/v1/login") if i % 2 else people.get("/v1/session")).status_code for i in range(10)]
    many = said.index(429)
    assert said == [200] * many + [429] * (10 - many) and many <= 6, said


# ---------------------------------------------------------------- the real program
@pytest.fixture(scope="module")
def programs(tmp_path_factory):
    if owner_dsn() is None:
        pytest.skip("needs PostgreSQL")
    p = Programs(tmp_path_factory.mktemp("names"))
    start = p.start
    p.start = lambda name, *args, **settings: start(name, *args, **{**settings, **({"DEXRAFLOW_PUBLIC_URL": APP, "DEXRAFLOW_API_URL": API} if name == "api" else {})})
    try:
        p.way_out()
        p.api()
        yield p
    finally:
        p.close()


def test_the_real_program_with_two_names(programs):
    p = programs
    assert p.call("GET", "/v1/me", host="api.example.com").json()["name"] == "Al Invented"
    r = p.call("GET", "/v1/me", host="app.example.com")
    assert (r.status_code, r.json()["reason"]) == (421, "other_address") and API in r.json()["fix"] and "strict-transport-security" in r.headers
    here, ask = f"http://127.0.0.1:{p.api_port}", lambda host, path: requests.get(here + path, headers={"Host": host}, timeout=10, allow_redirects=False)
    assert ask("app.example.com", "/console/").status_code == 200 and ask("api.example.com", "/console/").status_code == 421 and ask("dexraflow.example.com", "/console/").status_code == 421
    assert ask("app.example.com", "/v1/session").json()["api"] == API and ask("api.example.com", "/v1/session").status_code == 401
    assert ask("api.example.com", "/v1/login").json()["issuer"] == ISSUER and ask("app.example.com", "/v1/login").status_code == 421
    assert ask("10.0.0.7:8710", "/healthz").status_code == 200
    # As raw bytes, since a client puts a path in order before it sends it
    for host, path, status in (("api.example.com", "/v1/../console/", b"401"), ("api.example.com", "/%76%31/me", b"401"), ("api.example.com", "https://app.example.com/console/", b"421"), ("api.example.com", "/healthz/../console/", b"421")):
        with socket.create_connection(("127.0.0.1", p.api_port), timeout=10) as s:
            s.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            assert s.recv(200).split(b" ")[1] == status, path
