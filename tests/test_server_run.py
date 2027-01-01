"""The programs of the server as they run for others: where they listen, who they answer, how they get out, and how somebody sees that they work."""
import http.server
import ipaddress
import json
import logging
import os
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
pytest.importorskip("jwt")
import jwt  # noqa: E402
import psycopg2  # noqa: E402
import requests  # noqa: E402
from batch_world import BatchWorld  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from made_up_s3 import MadeUpS3  # noqa: E402
from pg_server import Server, owner_dsn  # noqa: E402
from server_world import AUDIENCE, ISSUER, LOGIN_KEY  # noqa: E402

from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.server import admin, db, health, journal_s3, run  # noqa: E402
from dexraflow.server.approvals import Journal  # noqa: E402
from dexraflow.server.restore import fingerprint, introduce  # noqa: E402
from dexraflow.server.vault import make_key  # noqa: E402

HERE = Path(__file__).resolve().parent
PUBLIC = "https://dexraflow.example.com"
SETTINGS = ("LISTEN", "PUBLIC_URL", "PROXIES", "EGRESS", "HEARTBEAT", "LOGIN_HOSTS", "EGRESS_DSN", "WORKER_KEY")


@pytest.fixture(autouse=True)
def no_settings(monkeypatch):
    for name in SETTINGS:
        monkeypatch.delenv(f"DEXRAFLOW_{name}", raising=False)
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "")            # so that what a test sets here goes away after it
        monkeypatch.delenv(name)


def given(monkeypatch, **settings):
    for name, value in settings.items():
        monkeypatch.setenv(f"DEXRAFLOW_{name.upper()}", value)


# ---------------------------------------------------------------- where the API listens
def test_the_api_is_for_this_computer_unless_somebody_says_otherwise(monkeypatch):
    assert run.front(True, 8710) == run.Front("127.0.0.1", "http://localhost:8710", frozenset({"localhost:8710", "127.0.0.1:8710", "[::1]:8710"}), ())
    assert run.front(False, 8710) == run.Front("127.0.0.1", "", None, ())


def test_the_api_listens_for_others_only_behind_https_and_known_proxies(monkeypatch):
    good = {"listen": "0.0.0.0", "public_url": PUBLIC, "proxies": "10.0.0.0/24, 10.0.1.0/24"}
    given(monkeypatch, **good)
    f = run.front(False, 8710)
    assert f == run.Front("0.0.0.0", PUBLIC, frozenset({"dexraflow.example.com", "dexraflow.example.com:443"}), (ipaddress.ip_network("10.0.0.0/24"), ipaddress.ip_network("10.0.1.0/24")))
    with pytest.raises(DexraflowError, match="--local"):
        run.front(True, 8710)
    for name, value in (("public_url", ""), ("proxies", ""), ("proxies", "0.0.0.0/0"), ("proxies", "::/0"), ("proxies", "10.0.0.5/24"), ("proxies", "the load balancer"), ("listen", "dexraflow.example.com"),
                        ("public_url", "http://dexraflow.example.com"), ("public_url", "http://localhost"), ("public_url", "https://"), ("public_url", "dexraflow.example.com"), ("public_url", PUBLIC + "/path"),
                        ("public_url", "https://name:password@dexraflow.example.com"), ("public_url", PUBLIC + "?x"), ("public_url", PUBLIC + "#x"), ("public_url", PUBLIC + ":0"), ("public_url", PUBLIC + ":x"),
                        ("public_url", "https://dexraflow.example.com\r\nx: y"), ("public_url", "https://a b.example.com")):
        given(monkeypatch, **{**good, name: value})
        with pytest.raises(DexraflowError):
            run.front(False, 8710)
    for at in ("::", "10.0.0.7", "192.168.1.4"):
        given(monkeypatch, listen=at, public_url="", proxies="")
        with pytest.raises(DexraflowError, match="PUBLIC_URL"):
            run.front(False, 8710)


def test_uvicorn_gets_its_limits_and_believes_nobody(monkeypatch, tmp_path):
    """Its own default believes every program on this computer about the sender's address."""
    import uvicorn
    make_key(tmp_path)
    (tmp_path / "journal").touch()
    given(monkeypatch, listen="0.0.0.0", public_url=PUBLIC + "/", proxies="10.0.0.0/24", environment="production", api_dsn="host=/nowhere", worker_pub=str(tmp_path / "worker.pub"), journal=str(tmp_path / "journal"),
          egress="http://127.0.0.1:8712")
    monkeypatch.delenv("DEXRAFLOW_TEST_ACCOUNTS", raising=False)
    monkeypatch.setattr(run, "_logs", lambda: None)
    monkeypatch.setattr(run.Guard, "start", lambda self: ("made-up", "production"))
    seen = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.append((app, kw)))
    assert run.api(8710, False) == 0
    app, kw = seen[0]
    assert kw["proxy_headers"] is False and kw["access_log"] is False and kw["server_header"] is False and kw["ws"] == "none" and kw["host"] == "0.0.0.0"
    assert kw["limit_concurrency"] == 900 and 60 < kw["timeout_keep_alive"] < 120 and 20 < kw["timeout_graceful_shutdown"] < 100
    assert isinstance(app, run.Named) and app.hosts == {"dexraflow.example.com", "dexraflow.example.com:443"}
    assert os.environ["HTTPS_PROXY"] == "http://127.0.0.1:8712"
    given(monkeypatch, worker_key=str(tmp_path / "worker.key"))
    with pytest.raises(DexraflowError, match="worker's key"):
        run.api(8710, False)


def test_only_the_public_name_is_answered():
    """A page of somebody else, whose name leads to this address, must not talk to the API as if it were its own."""
    asked = []

    async def app(scope, receive, send):
        asked.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"in"})
    c = TestClient(run.Named(app, frozenset({"dexraflow.example.com", "dexraflow.example.com:443"})))
    for host in ("dexraflow.example.com", "DEXRAFLOW.example.com", "dexraflow.example.com:443"):
        assert c.get("/v1/me", headers={"host": host}).status_code == 200
    asked.clear()
    for host in ("evil.example.com", "10.0.0.7", "dexraflow.example.com.evil.example.com", "dexraflow.example.com:80", "dexraflow.example.com:8710", "", "dexraflow.example.com, evil.example.com"):
        r = c.get("/v1/me", headers={"host": host})
        assert r.status_code == 421 and r.json()["reason"] == "other_host" and r.headers["cache-control"] == "no-store", host
        assert c.get("/healthz/../v1/me", headers={"host": host}).status_code == 421
    assert not asked and c.get("/healthz", headers={"host": "10.0.0.7:8710"}).status_code == 200
    for hosts in ((), (b"evil.example.com", b"dexraflow.example.com"), (b"dexraflow.example.com", b"evil.example.com")):        # two names: whoever stands in front may have read the other one
        assert _status(run.Named(app, frozenset({"dexraflow.example.com"})), hosts) == 421
    assert _status(run.Named(app, frozenset({"dexraflow.example.com"})), (b"dexraflow.example.com",)) == 200


def test_an_api_for_others_does_not_start_without_its_way_out(monkeypatch, tmp_path):
    """Otherwise it would ask the login service and HubSpot directly, and nobody would notice. One that has neither asks nobody."""
    began = settings_of_the_api(monkeypatch, tmp_path)
    for more in ({"login_issuer": ISSUER, "login_audience": AUDIENCE}, {"hubspot_client_id": "made-up", "hubspot_client_secret": "made-up-secret-of-the-app"}):
        with monkeypatch.context() as m:
            given(m, **more)
            with pytest.raises(DexraflowError, match="DEXRAFLOW_EGRESS is not set"):
                run.api(8710, False)
            assert not began
            given(m, environment="local")
            assert run.api(8710, True) == 0 and began.pop()         # on one's own computer there is none
            given(m, environment="production", egress="http://127.0.0.1:8712")
            assert run.api(8710, False) == 0 and began.pop() and os.environ["HTTPS_PROXY"] == "http://127.0.0.1:8712"
    for name in ("HTTPS_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name)
    assert run.api(8710, False) == 0 and began.pop() and "HTTPS_PROXY" not in os.environ


def settings_of_the_api(monkeypatch, folder, dsn="host=/nowhere", schema="public"):
    """`run.api` can be called after this. What it would start is in the list that this gives back."""
    import uvicorn
    make_key(folder)
    (folder / "journal").touch()
    for name in ("TEST_ACCOUNTS", "LOGIN_ISSUER", "HUBSPOT_CLIENT_ID", "HUBSPOT_CLIENT_SECRET", "CONSOLE_CLIENT_ID", "CONSOLE_CLIENT_SECRET"):
        monkeypatch.delenv(f"DEXRAFLOW_{name}", raising=False)
    given(monkeypatch, environment="production", api_dsn=dsn, server_schema=schema, worker_pub=str(folder / "worker.pub"), journal=str(folder / "journal"))
    began = []
    monkeypatch.setattr(run, "_logs", lambda: None)
    monkeypatch.setattr(run.Guard, "start", lambda self: ("made-up", "production"))
    monkeypatch.setattr(run.Guard, "__call__", lambda self: "")
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: began.append((app, kw)))
    return began


# ---------------------------------------------------------------- nobody can fill the connections
def asked(app, at=None, body=(), headers=()):
    """The status and the headers of one answer, asked without a server. `at`: the other end of the connection."""
    import asyncio
    said, parts = [], list(body)

    async def receive():
        return {"type": "http.request", "body": b"x", "more_body": parts.pop(0)}

    async def send(message):
        said.append(message)
    asyncio.run(app({"type": "http", "path": "/x", "method": "GET", "headers": list(headers), "client": at}, receive, send))
    return said[0]["status"], (b"connection", b"close") in said[0]["headers"]


def test_a_connection_is_closed_when_the_request_did_not_arrive_or_too_many_rest(monkeypatch):
    reads, now = [0], [1000.0]
    monkeypatch.setattr(run, "time", type("Time", (), {"monotonic": staticmethod(lambda: now[0])}))

    async def app(scope, receive, send):
        for _ in range(reads[0]):
            await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})
    front, sends = run.Named(app, None), [(b"content-length", b"2")]
    for headers, read, closes in (([], 0, False), ([(b"content-length", b"0")], 0, False), (sends, 0, True), (sends, 1, True), (sends, 2, False), ([(b"transfer-encoding", b"chunked")], 1, True)):
        reads[0] = read
        assert asked(front, ("192.0.2.1", 1), [True, False], headers) == (200, closes), (headers, read)
    reads[0] = 0
    assert [asked(front, ("192.0.2.2", i))[1] for i in range(run.MOST_RESTING + 5)] == [False] * run.MOST_RESTING + [True] * 5
    assert asked(front, ("192.0.2.2", 0)) == (200, False)           # it does not rest any more when it is used again
    now[0] += run.KEEP_ALIVE + 1
    assert asked(front, ("192.0.2.3", 1)) == (200, False) and len(front._resting) == 1


class Live:
    """What `run.api` would start, with the same settings, at another port."""

    def __init__(self, app, kw):
        import uvicorn
        self.socket = socket.create_server(("127.0.0.1", 0), backlog=1000)
        # Within one computer Linux takes megabytes of an answer that nobody reads, and then it is out. Over a real network it takes as little as this
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
        self.port, self.server, self.held = self.socket.getsockname()[1], uvicorn.Server(uvicorn.Config(app, **{**kw, "port": 0})), []
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.socket]}, daemon=True)
        self.thread.start()

    def send(self, head, wait=10):
        """Open a connection, and send what comes before the end of a request's headers."""
        c = socket.create_connection(("127.0.0.1", self.port), timeout=wait)
        self.held.append(c)
        c.sendall(f"{head}\r\nHost: dexraflow.example.com\r\n".encode() + b"\r\n")
        return c

    def ask(self, path, key=""):
        """The status. The connection is closed afterwards."""
        with self.send(f"GET {path} HTTP/1.1\r\nConnection: close" + (f"\r\nAuthorization: Bearer {key}" if key else "")) as c:
            return c.recv(100)[9:12].decode()

    def open(self):
        return len(self.server.server_state.connections)

    def release(self):
        while self.held:
            self.held.pop().close()

    def close(self):
        self.release()
        self.server.should_exit = self.server.force_exit = True
        self.thread.join(10)
        self.socket.close()


def until(done, seconds=10):
    end = time.monotonic() + seconds
    while not done() and time.monotonic() < end:
        time.sleep(0.02)
    return done()


@pytest.fixture
def many_files():
    """Both ends of each connection are in this process."""
    resource = pytest.importorskip("resource")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    most = 4096 if hard == resource.RLIM_INFINITY else min(4096, hard)
    if soft != resource.RLIM_INFINITY and soft < most:
        resource.setrlimit(resource.RLIMIT_NOFILE, (most, hard))
    yield
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


BEHIND = pytest.mark.parametrize("proxies, rests", [("", run.KEEP_ALIVE_HERE), ("127.0.0.1/32", run.KEEP_ALIVE)])


@pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
@BEHIND
def test_neither_a_customer_nor_a_stranger_can_fill_the_connections(monkeypatch, tmp_path, many_files, proxies, rests):
    """Requests whose end never comes, more than the API takes at all: with one key, and without any. Another customer and the load balancer notice nothing."""
    from dexraflow.server import web
    pg = Server()
    try:
        a = admin.Admin(pg.owner, pg.schema)
        keys = [a.add_key(t, a.add_person(t, ISSUER, f"al-{t}", "Al Invented", ["viewer"]), "a program", ["viewer"]) for t in (pg.tenant(), pg.tenant("Another customer"))]
        began = settings_of_the_api(monkeypatch, tmp_path, pg.api, pg.schema)
        given(monkeypatch, public_url=PUBLIC, proxies=proxies)
        assert run.api(8710, False) == 0 and began[0][1]["timeout_keep_alive"] == rests
        live = Live(*began[0])
        try:
            assert [live.ask("/v1/me", k) for k in keys] == ["200", "200"]
            for path, key in (("/v1/recovery/inspect", keys[0]), ("/healthz", ""), ("/nowhere", "")):
                for _ in range(run.MOST_REQUESTS + 30):
                    live.send(f"POST {path} HTTP/1.1\r\nContent-Length: 1000" + (f"\r\nAuthorization: Bearer {key}" if key else ""))
                assert until(lambda: live.open() <= web.HERE), (path, live.open())
                assert [live.ask("/v1/me", keys[1]), live.ask("/healthz")] == ["200", "200"], path
                live.release()
                assert until(lambda: live.open() == 0)
        finally:
            live.close()
    finally:
        pg.drop()


@BEHIND
def test_in_a_flood_the_health_check_still_gets_its_answer(monkeypatch, tmp_path, many_files, proxies, rests):
    """Otherwise the load balancer would have the API replaced, together with every request on its way."""
    import asyncio
    began = settings_of_the_api(monkeypatch, tmp_path)
    given(monkeypatch, public_url=PUBLIC, proxies=proxies)
    assert run.api(8710, False) == 0
    front, kw = began[0]
    inside, end = [], threading.Event()

    async def slow(scope, receive, send):
        assert scope["type"] == "http"
        inside.append(1)
        while scope["path"] != "/healthz" and not end.is_set():
            await asyncio.sleep(0.02)
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"0")]})
        await send({"type": "http.response.body", "body": b""})
    live = Live(run.Named(slow, front.hosts), kw)
    try:
        taken = [live.send("GET /x HTTP/1.1") for _ in range(run.MOST_REQUESTS)]
        assert until(lambda: len(inside) == run.MOST_REQUESTS)
        for _ in range(30):
            with live.send("GET /x HTTP/1.1") as c, c.makefile("rb") as f:
                said = f.read()                 # to its end: the connection is closed
            assert said.startswith(b"HTTP/1.1 503 ") and b"\r\nretry-after: " in said and json.loads(said.split(b"\r\n\r\n")[1])["retryable"]
        assert [live.ask("/healthz") for _ in range(5)] == ["200"] * 5
        monkeypatch.setattr(health, "WAIT", 5)
        assert health.check("api", live.port) == ""
        end.set()
        assert {c.recv(100)[9:12] for c in taken} == {b"200"}
        assert live.ask("/x") == "200"
    finally:
        end.set()
        live.close()


@pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
@pytest.mark.parametrize("known", [True, False])
def test_who_does_not_read_an_answer_is_cut_off(monkeypatch, tmp_path, many_files, known):
    """Whole requests, sent in one go on each connection, and nobody reads what comes back. They count for their sender until the answer is out."""
    from dexraflow.server import web
    monkeypatch.setattr(run, "SENDING", 6)                  # long enough to look at them first, also on a busy computer
    pg = Server()
    try:
        a = admin.Admin(pg.owner, pg.schema)
        keys = [a.add_key(t, a.add_person(t, ISSUER, f"al-{t}", "Al Invented", ["viewer"]), "a program", ["viewer"]) for t in (pg.tenant(), pg.tenant("Another customer"))]
        began = settings_of_the_api(monkeypatch, tmp_path, pg.api, pg.schema)
        given(monkeypatch, public_url=PUBLIC, proxies="127.0.0.1/32")
        assert run.api(8710, False) == 0
        front, live = began[0][0], Live(*began[0])
        try:
            assert [live.ask("/v1/me", k) for k in keys] == ["200", "200"]
            for _ in range(web.HERE // 2):
                c = socket.socket()
                c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
                c.connect(("127.0.0.1", live.port))
                live.held.append(c)
                one = "GET /v1/openapi.json HTTP/1.1\r\nHost: dexraflow.example.com\r\nX-Forwarded-For: 198.51.100.7\r\n" + (f"Authorization: Bearer {keys[0]}\r\n" if known else "")
                c.sendall(f"{one}\r\n".encode() * 20)      # each answer that waits counts, so those above HERE are refused, and their connection ends
            assert until(lambda: front._here >= web.HERE // 2)
            assert live.open() and [live.ask("/v1/me", keys[1]), live.ask("/healthz")] == ["200", "200"]
            assert until(lambda: front._here == 0 and live.open() == 0, 30), (front._here, live.open())      # nobody closed them on the other side
        finally:
            live.close()
    finally:
        pg.drop()


@pytest.fixture
def begun(monkeypatch, tmp_path, many_files):
    """The real program with two customers. Gives what stands in front, the server, a key of each, and the database."""
    pg = Server()
    try:
        a = admin.Admin(pg.owner, pg.schema)
        keys = [a.add_key(t, a.add_person(t, ISSUER, f"al-{t}", "Al Invented", ["viewer"]), "a program", ["viewer"]) for t in (pg.tenant(), pg.tenant("Another customer"))]
        began = settings_of_the_api(monkeypatch, tmp_path, pg.api, pg.schema)
        given(monkeypatch, public_url=PUBLIC, proxies="127.0.0.1/32")
        assert run.api(8710, False) == 0
        live = Live(*began[0])
        try:
            assert [live.ask("/v1/me", k) for k in keys] == ["200", "200"]
            yield began[0][0], live, keys, pg
        finally:
            live.close()
    finally:
        pg.drop()


@pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
@pytest.mark.parametrize("host", ["[", "[::1", "a]b", "x:y", ""])
def test_an_error_is_answered_whatever_the_host_header_says(begun, host, caplog):
    """/healthz answers under every name, and the address in an error was made from that name. It was an error of the server, with a whole traceback in the log for each request of anybody."""
    _, live, *_ = begun
    caplog.clear()
    with socket.create_connection(("127.0.0.1", live.port), timeout=10) as c:
        c.sendall(f"POST /healthz HTTP/1.1\r\nHost: {host}\r\nContent-Length: 0\r\n\r\n".encode())
        said = b""
        while more := c.recv(4096):
            said += more
    assert said.startswith(b"HTTP/1.1 404 ") and b"application/problem+json" in said and not [r for r in caplog.records if r.levelname == "ERROR"]


def deaf(live, path, times, key="", last=""):
    """Whole requests in one go, and nobody reads what comes back."""
    c = socket.socket()
    c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
    c.connect(("127.0.0.1", live.port))
    live.held.append(c)
    one = f"GET {path} HTTP/1.1\r\nHost: dexraflow.example.com\r\nX-Forwarded-For: 198.51.100.7\r\n" + (f"Authorization: Bearer {key}\r\n" if key else "")
    c.settimeout(3)
    try:
        c.sendall(f"{one}\r\n".encode() * times)
    except OSError:                                          # it was closed before it had taken all
        pass


@pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
def test_answers_that_nobody_reads_do_not_hold_the_customers_turns_or_the_database(begun, monkeypatch):
    """With the versions of the image a dependency of FastAPI lasts until the answer is out. Five answers were enough to lock out the whole customer."""
    front, live, keys, pg = begun
    monkeypatch.setattr(run, "SENDING", 6)
    pg.sql("insert into policy_versions (id, name, digest, body, enabled, by_whom, tenant) values (999, 'long', 'd', repeat('\u00e9', 64000), true, 'Al', (select min(id) from tenants))")
    connected = lambda: pg.sql("select count(*) from pg_stat_activity where pid <> pg_backend_pid() and usename is not null")[0][0]      # noqa: E731
    before = connected()
    for n in range(1, 7):                                   # one more than a customer has turns
        deaf(live, "/v1/policies/long", 3, keys[0])
        assert until(lambda: front._here >= n)
        time.sleep(0.2)                                     # its answer has begun
    assert [live.ask("/v1/me", keys[0]) for _ in range(5)] == ["200"] * 5 and front._here >= 6
    assert until(lambda: connected() <= before)


@pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
@pytest.mark.parametrize("path", ["/healthz", "/health%0Az", "/healthz%0A", "/healthz%3Fx", "/nowhere"])
def test_requests_that_count_for_nobody_do_not_fill_the_server(begun, monkeypatch, path):
    """For the health check, or refused over a limit. The connection ends with them, so there is no second one behind."""
    front, live, keys, _ = begun
    if path == "/nowhere":
        monkeypatch.setattr("dexraflow.server.web.Door.guest", lambda *a: (_ for _ in ()).throw(DexraflowError("DX401", "made up", reason="too_many_requests")))
    for _ in range(40):
        deaf(live, path, 1500)
    assert front._here <= 40 and live.ask("/v1/me", keys[1]) == "200"
    assert until(lambda: live.open() == 0)


@pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
@pytest.mark.parametrize("times", [10, 13, 15, 17])
def test_the_rest_of_an_answer_that_nobody_reads_is_cut_off_too(begun, monkeypatch, times):
    """uvicorn calls it sent when less than 64 KB wait here, and then waits for the reader for ever."""
    front, live, keys, _ = begun
    monkeypatch.setattr(run, "SENDING", 3)
    for _ in range(3):
        deaf(live, "/v1/openapi.json", times)
    waits = lambda: [x.transport.get_write_buffer_size() for x in list(live.server.server_state.connections)]      # noqa: E731
    time.sleep(1)
    assert front._here >= sum(1 for n in waits() if n)       # it counts for as long as something waits
    assert until(lambda: not any(waits()) and front._here == 0, 15), (waits(), front._here)


def test_a_secret_from_a_file_has_no_line_break(monkeypatch):
    monkeypatch.setenv("DEXRAFLOW_HUBSPOT_CLIENT_ID", "1234\n")
    monkeypatch.setenv("DEXRAFLOW_HUBSPOT_CLIENT_SECRET", "a-made-up-secret\n")
    assert "\\n" not in repr(vars(run.hubspot()))
    monkeypatch.setenv("DEXRAFLOW_HUBSPOT_CLIENT_SECRET", "\n")          # the file was empty
    with pytest.raises(DexraflowError, match="belong together"):
        run.hubspot()
    monkeypatch.setenv("DEXRAFLOW_HUBSPOT_CLIENT_ID", "\n")
    assert run.hubspot() is None


def test_the_limits_fit_into_each_other():
    from dexraflow.server import web
    assert web.ALL_HERE + web.ALL_READS < run.MOST_REQUESTS and run.MOST_REQUESTS + run.MOST_RESTING < run.MOST_CONNECTIONS


def _status(app, hosts):
    """Ask without a client, which would write one Host header of its own."""
    import asyncio
    said = []

    async def send(message):
        said.append(message)
    asyncio.run(app({"type": "http", "path": "/v1/me", "method": "GET", "headers": [(b"host", h) for h in hosts]}, None, send))
    return said[0]["status"]


# ---------------------------------------------------------------- how the programs get out
def test_what_leaves_goes_through_the_proxy_and_only_amazons_own_library_does_not(monkeypatch):
    from dexraflow import http as H
    run._way_out("http://proxy.internal:8711")
    assert urllib.request.getproxies()["https"] == "http://proxy.internal:8711"
    assert urllib.request.proxy_bypass_environment("kms.us-east-1.amazonaws.com") and not urllib.request.proxy_bypass_environment("n8n.example.com")
    assert not urllib.request.proxy_bypass_environment("evilamazonaws.com")
    s, seen = H.Session(), []

    class Adapter(requests.adapters.HTTPAdapter):
        def send(self, request, **kw):
            seen.append(kw["proxies"].get("https"))
            raise requests.ConnectionError
    s.mount("https://", Adapter())
    for url in ("https://n8n.example.com/", "https://x.execute-api.us-east-1.amazonaws.com/", "https://127.0.0.1/"):       # an n8n of a customer can have a name there too
        with pytest.raises(requests.ConnectionError):
            s.get(url)
    assert seen == ["http://proxy.internal:8711"] * 3
    for wrong in ("", "proxy.internal:8711", "https://proxy.internal:8711", "http://proxy.internal", "http://name:password@proxy.internal:8711", "http://proxy.internal:8711/x"):
        with pytest.raises(DexraflowError):
            run._way_out(wrong)


def test_a_door_that_is_not_open_is_not_silently_missing(monkeypatch):
    given(monkeypatch, egress_dsn="host=/nowhere", login_hosts="login.example.com")
    monkeypatch.setattr(run, "_logs", lambda: None)
    with pytest.raises(DexraflowError, match="API's door"):
        run.egress(0)


# ---------------------------------------------------------------- health
@pytest.fixture
def answers():
    """A program that says what it is told to, or nothing."""
    s, says, asked = socket.create_server(("127.0.0.1", 0)), {"text": b""}, []

    def serve():
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                return
            with c:
                if says["text"] is None:
                    continue                    # taken and closed at once
                asked.append(c.recv(1000))
                if says["text"] == b"":
                    time.sleep(1)
                else:
                    c.sendall(says["text"])
    threading.Thread(target=serve, daemon=True).start()
    yield s.getsockname()[1], says, asked
    s.close()


def test_the_health_of_the_api_and_the_way_out(answers, monkeypatch):
    port, says, asked = answers
    monkeypatch.setattr(health, "WAIT", 0.3)
    for text, api, egress in ((b"HTTP/1.1 200 OK\r\n\r\n", True, True), (b"HTTP/1.1 503 Service Unavailable\r\n\r\n", True, False), (b"HTTP/1.1 500 x\r\n\r\n", False, False), (b"HTTP/1.1 404 x\r\n\r\n", False, False),
                              (b"hello", False, False), (b"", False, False)):
        says["text"] = text
        assert (health.check("api", port) == "") is api and (health.check("egress", port) == "") is egress, text
        if text == b"":
            time.sleep(1.8)                     # until it takes the next one
    assert asked[0].startswith(b"GET /healthz HTTP/1.1\r\n")
    says["text"] = None
    assert health.check("egress", port) == "" and health.check("api", port) != ""      # a door that is full works
    says["text"] = b"HTTP/1.1 200 OK\r\n\r\n"
    with socket.create_server(("127.0.0.1", 0)) as gone:
        shut = gone.getsockname()[1]
    assert health.check("egress", port, port) == "" and "no sign" in health.check("egress", port, shut) and "no sign" in health.check("egress", shut) and "no sign" in health.check("api", shut)
    given(monkeypatch, listen="0.0.0.0")
    assert health.check("api", port) == ""


def test_the_health_of_the_worker_is_a_sign_that_it_gave(tmp_path, monkeypatch, capsys):
    assert "not set" in health.check("worker")
    file = tmp_path / "beat"
    given(monkeypatch, heartbeat=str(file))
    assert "no sign" in health.check("worker")
    health.Heartbeat(str(file))()
    assert health.check("worker") == "" and health.main(["worker"]) == 0 and capsys.readouterr().out == "alive\n"
    old = time.time() - health.SILENT - 60
    os.utime(file, (old, old))
    assert "16 minutes" in health.check("worker") and health.main(["worker"]) == 1 and admin.main(["health", "worker"]) == 1


def test_a_heartbeat_that_cannot_be_written_does_not_end_the_work(tmp_path, caplog):
    beat = health.Heartbeat(str(tmp_path / "missing" / "beat"))
    with caplog.at_level(logging.INFO, "dexraflow.server"):
        beat()
        beat()
    assert caplog.text.count("could not be written") == 1 and caplog.text.count("the worker is at work") == 1
    health.Heartbeat(None)()


def test_a_signal_never_waits_for_the_thread_that_it_interrupts():
    """With a lock in it, as `threading.Event` has one, some of these programs never ended: the signal came while the lock was taken. It was one in thirty here, so 120 show it."""
    program = ("import signal\nfrom dexraflow.server.health import Ending\nend = Ending()\nend.LOOK = 0\nsignal.signal(signal.SIGTERM, end.set)\n"
               "print('up', flush=True)\nwhile not end.wait(0.00005): pass\nassert end.is_set()")
    for _ in range(20):
        some = [subprocess.Popen([sys.executable, "-c", program], stdout=subprocess.PIPE) for _ in range(6)]
        try:
            for p in some:
                p.stdout.readline()
            for p in some:
                p.send_signal(signal.SIGTERM)
            assert [p.wait(20) for p in some] == [0] * 6
        finally:
            for p in some:
                p.kill()
                p.stdout.close()


def test_who_waits_for_the_end_hears_of_it_soon():
    from dexraflow.server import worker as W
    end = health.Ending()
    assert not end.wait(0.01) and not end.is_set() and isinstance(W.Setup.__dataclass_fields__["ending"].default_factory(), health.Ending)
    threading.Timer(0.2, end.set).start()
    began = time.monotonic()
    assert end.wait(30) and time.monotonic() - began < 10
    end.clear()
    assert not end.is_set()


def test_the_worker_gives_its_sign_between_its_steps_and_not_beside_them(monkeypatch):
    """A worker that hangs in a job must look like one that hangs."""
    from dexraflow.server import worker as W
    beats = []
    setup = W.Setup("host=/nowhere", Path("x"), None, None, beat=lambda: beats.append(time.monotonic()))

    def hangs(_):
        before = len(beats)
        time.sleep(0.3)
        assert len(beats) == before
        setup.ending.set()
        return 0
    monkeypatch.setattr(W, "once", hangs)
    W.serve(setup, 0.01)
    assert len(beats) == 1


def test_the_worker_gives_its_sign_before_each_lead_and_each_request_that_changes_something(monkeypatch):
    """A long batch is one job. Without a sign inside of it, a worker that is well would be ended in the middle."""
    from types import SimpleNamespace as Made

    from dexraflow.server import worker as W
    told = []
    monkeypatch.setattr(W, "NotifyingLedger", lambda *a: Made(plan=lambda n: {}, sent=lambda plan: True))          # the real one asks its database at once
    setup = W.Setup("host=/nowhere", Path("x"), None, None, beat=lambda: told.append("sign"), server=("made-up", "local"))
    run_ = W.Run(setup, 1, {"id": "j1"}, Made(number=1, renew=lambda: told.append("lease") or True, stop=lambda: ""), None)
    run_.why_not = lambda: ""
    assert run_.stop() == "" and told == ["sign", "lease"]
    told.clear()
    run_.approvals = Made(used=told.append)
    run_.ledger.before_sending(7)
    assert told == ["sign", 7]


# ---------------------------------------------------------------- the settings of the database's users
def test_a_password_can_be_kept_apart_from_the_address(monkeypatch):
    import psycopg2
    given(monkeypatch, api_dsn="host=db.example.com user=dexraflow_api sslmode=verify-full", api_password="made up ' \\ password")
    said = psycopg2.extensions.parse_dsn(admin._need("DEXRAFLOW_API_DSN"))
    assert said == {"host": "db.example.com", "user": "dexraflow_api", "sslmode": "verify-full", "password": "made up ' \\ password"}
    given(monkeypatch, api_password="")
    assert admin._need("DEXRAFLOW_API_DSN") == "host=db.example.com user=dexraflow_api sslmode=verify-full"


@pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
def test_the_databases_users_get_their_passwords_and_the_database_does_not_see_them(monkeypatch):
    import psycopg2
    user, said = "dexraflow_made_up", []
    real = psycopg2.extensions.encrypt_password
    monkeypatch.setattr(psycopg2.extensions, "encrypt_password", lambda *a: said.append(real(*a)) or said[-1])

    def stored():
        c = psycopg2.connect(owner_dsn())
        with c, c.cursor() as q:
            q.execute("select rolpassword, rolcanlogin, rolsuper, rolbypassrls, rolcreaterole from pg_authid where rolname = %s", (user,))
            row = q.fetchone()
        c.close()
        return row
    try:
        admin.set_users(owner_dsn(), {user: "a made-up password 1"})
        assert stored() == (said[0], True, False, False, False) and said[0].startswith("SCRAM-SHA-256$")
        admin.set_users(owner_dsn(), {user: "a made-up password 2"})
        assert stored()[0] == said[1] != said[0]
        with pytest.raises(DexraflowError, match="fewer than 16"):
            admin.set_users(owner_dsn(), {user: "short"})
        assert stored()[0] == said[1]
    finally:
        c = psycopg2.connect(owner_dsn())
        with c, c.cursor() as q:
            q.execute(f"drop role if exists {user}")
        c.close()


@pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
def test_the_owner_of_the_tables_needs_no_superuser(monkeypatch):
    """A managed database gives nobody that. Its first user may make users and databases, and no more."""
    import psycopg2

    from dexraflow.server import egress
    real, name = psycopg2.extensions.make_dsn, "dexraflow_made_up_owner"

    def sql(dsn, *statements):
        c = psycopg2.connect(dsn)
        c.autocommit = True
        with c.cursor() as q:
            for s in statements:
                q.execute(s)
        c.close()
    sql(owner_dsn(), f"create role {name} login createrole createdb nosuperuser nobypassrls")
    mine = real(owner_dsn(), user=name, dbname=name)
    try:
        sql(real(owner_dsn(), user=name), f"create database {name}")
        admin.set_users(mine, {"dexraflow_made_up_2": "a made-up password 1"})
        admin.set_users(mine, {"dexraflow_made_up_2": "a made-up password 2"})
        s3 = MadeUpS3()
        monkeypatch.setattr(journal_s3, "client", lambda: s3)
        given(monkeypatch, owner_dsn=mine, environment="test", server_schema="public", staff="Sam", journal="s3://made-up-bucket/journal", approvers="s3://made-up-bucket/approvers.json")
        said = []
        assert admin.main(["init"], said.append) == 2 and not said and not s3.rows      # where would the worker's key go?
        given(monkeypatch, kms_key="alias/made-up")
        assert admin.main(["init"], said.append) == 0 and said == ["Made the tables, and s3://made-up-bucket/journal, and s3://made-up-bucket/approvers.json"]
        assert admin.main(["customer", "Made-up customer"], said.append) == 0 and said[-1] == "Customer 1"
        sql(mine, "insert into connections (tenant, service, address, account, sealed, by_whom) values (1, 'n8n', 'https://n8n.example.com/api/v1', 'n8n.example.com', '\\x00', 'p1')")
        allowed = egress.connected(real(mine, user="dexraflow_egress", password="made-up"))
        assert allowed("n8n.example.com") and not allowed("evil.example.com")
    finally:
        sql(owner_dsn(), f"drop database if exists {name} with (force)", "drop role if exists dexraflow_made_up_2", f"drop role if exists {name}")


def test_a_public_key_can_be_given_as_text(tmp_path):
    line = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA made-up"
    (tmp_path / "k.pub").write_text("in the file")
    assert admin._key(line).read_text(encoding="utf-8") == line and admin._key(str(tmp_path / "k.pub")).read_text(encoding="utf-8") == "in the file"
    assert admin._key("ssh-ed25519.pub") == Path("ssh-ed25519.pub") and admin._key("my key.pub") == Path("my key.pub")        # names of files


# ---------------------------------------------------------------- the real programs
def free():
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


class Programs:
    """The API, a worker and the way out, each a process of its own, not --local, with a made-up internet behind the way out."""

    def __init__(self, folder):
        self.folder, self.pg, self.asked, self.started = folder, Server(), [], {}
        self.cert()
        self.internet = self.services()
        self.names = folder / "names.json"
        self.lead(**{"n8n.example.com": ["93.184.215.14"], "other.example.com": ["93.184.215.15"], "api.hubapi.com": ["93.184.215.16"], "login.example.com": ["93.184.215.17"]})
        self.direct = folder / "direct"
        self.direct.touch()
        self.tenant = self.pg.tenant()
        a = admin.Admin(self.pg.owner, self.pg.schema)
        a.add_person(self.tenant, ISSUER, "al", "Al Invented", ["viewer", "operator", "admin"])
        make_key(folder)
        (folder / "journal").touch()
        self.pg.sql("update dexraflow_meta set value = 'test' where key = 'environment'")
        introduce(Journal(folder / "journal"), db.about(self.pg.owner, self.pg.schema), fingerprint((folder / "worker.pub").read_bytes()), "a test")
        (folder / "approvers.json").write_text("{}")
        self.api_port, self.worker_door, self.api_door = free(), free(), free()

    def cert(self):
        names = ",".join(f"DNS:{n}" for n in ("n8n.example.com", "other.example.com", "api.hubapi.com", "login.example.com"))
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{self.folder}/k", "-out", f"{self.folder}/c", "-days", "2", "-subj", "/CN=made-up", "-addext", f"subjectAltName={names}"],
                       check=True, capture_output=True)

    def services(self):
        asked = self.asked

        class One(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                host, path = self.headers["Host"], self.path.split("?")[0]
                asked.append((host, path, self.headers.get("X-N8N-API-KEY") or self.headers.get("Authorization") or ""))
                key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(LOGIN_KEY.public_key()))
                said = {("login.example.com", "/.well-known/openid-configuration"): {"issuer": ISSUER, "jwks_uri": f"{ISSUER}/keys"}, ("login.example.com", "/keys"): {"keys": [{**key, "kid": "one", "use": "sig"}]},
                        ("n8n.example.com", "/api/v1/executions"): {"data": []}, ("api.hubapi.com", "/account-info/v3/details"): {"portalId": 4242}}.get((host, path))
                body = json.dumps(said or {"message": "not found"}).encode()
                self.send_response(200 if said else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), One)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.folder / "c", self.folder / "k")
        s.socket = context.wrap_socket(s.socket, server_side=True, do_handshake_on_connect=False)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        return s

    def lead(self, **names):
        self.names.write_text(json.dumps(names))

    def env(self, **more):
        f = self.folder
        return {"PATH": os.environ["PATH"], "HOME": str(f), "PYTHONPATH": str(HERE.parent), "PYTHONDONTWRITEBYTECODE": "1", "MADE_UP_DIRECT": str(self.direct), "MADE_UP_NAMES": str(self.names),
                "MADE_UP_PORT": str(self.internet.server_address[1]), "REQUESTS_CA_BUNDLE": f"{f}/c", "DEXRAFLOW_SERVER_SCHEMA": self.pg.schema, "DEXRAFLOW_JOURNAL": f"{f}/journal", "DEXRAFLOW_LOG": "off",
                "DEXRAFLOW_ENVIRONMENT": "test", "DEXRAFLOW_TEST_ACCOUNTS": "n8n:n8n.example.com,hubspot:4242", **more}

    def start(self, name, *args, **settings):
        log = open(self.folder / f"{name}.log", "wb")
        self.started[name] = subprocess.Popen([sys.executable, str(HERE / "server_programs.py"), *args], env=self.env(**settings), stdout=log, stderr=subprocess.STDOUT, cwd=self.folder)
        log.close()
        return self.started[name]

    def log(self, name):
        return (self.folder / f"{name}.log").read_text()

    def way_out(self):
        self.start("egress", "egress", "--port", str(self.worker_door), "--api-port", str(self.api_door), DEXRAFLOW_EGRESS_DSN=self.pg.egress, DEXRAFLOW_LOGIN_HOSTS="login.example.com")
        self.wait(lambda: health.check("egress", self.worker_door, self.api_door) == "", "egress")

    def api(self, **more):
        self.start("api", "api", "--port", str(self.api_port), DEXRAFLOW_API_DSN=self.pg.api, DEXRAFLOW_WORKER_PUB=f"{self.folder}/worker.pub", DEXRAFLOW_LOGIN_ISSUER=ISSUER, DEXRAFLOW_LOGIN_AUDIENCE=AUDIENCE,
                   DEXRAFLOW_LOGIN_CLIENT_ID="cli", DEXRAFLOW_LOGIN_CLIENTS="cli", DEXRAFLOW_PUBLIC_URL=PUBLIC, DEXRAFLOW_PROXIES="127.0.0.1/32", DEXRAFLOW_EGRESS=f"http://127.0.0.1:{self.api_door}", **more)
        self.wait(lambda: socket.create_connection(("127.0.0.1", self.api_port), timeout=1).close() is None, "api")

    def worker(self, name="worker", door=None):
        more = {"DEXRAFLOW_EGRESS": f"http://127.0.0.1:{door or self.worker_door}"} if door != 0 else {}
        return self.start(name, "worker", DEXRAFLOW_WORKER_DSN=self.pg.worker, DEXRAFLOW_WORKER_KEY=f"{self.folder}/worker.key", DEXRAFLOW_APPROVERS=f"{self.folder}/approvers.json",
                          DEXRAFLOW_HEARTBEAT=f"{self.folder}/{name}.beat", **more)

    def wait(self, done, name, seconds=20):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                if done():
                    return
            except OSError:
                pass
            if name in self.started and self.started[name].poll() is not None:
                break
            time.sleep(0.05)
        raise AssertionError(f"{name}: {self.log(name)[-2000:]}")

    def call(self, method, path, body=None, host="dexraflow.example.com"):
        now = int(time.time())
        token = jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "sub": "al", "iat": now, "exp": now + 600, "azp": "cli", "client_id": "cli"}, LOGIN_KEY, algorithm="RS256", headers={"kid": "one"})
        return requests.request(method, f"http://127.0.0.1:{self.api_port}{path}", headers={"Host": host, "Authorization": f"Bearer {token}", "Idempotency-Key": f"a-test-{time.monotonic_ns()}", "X-Forwarded-For": "192.0.2.7"},
                                json=body, timeout=15)

    def connect(self):
        for service, address in (("n8n", "https://n8n.example.com/api/v1"), ("hubspot", "4242")):
            r = self.call("POST", "/v1/connections", {"service": service, "address": address, "key": f"made-up-{service}-key-1"})
            assert r.status_code == 201, r.text

    def ask_for_work(self, execution):
        r = self.call("POST", "/v1/recovery/inspect", {"policy": self.policy, "execution": execution})
        assert r.status_code == 202, r.text
        return r.json()["id"]

    def confirmed(self):
        return {c["service"]: c["confirmed"] for c in self.call("GET", "/v1/connections").json()["connections"]}

    def through(self, door, host):
        with socket.create_connection(("127.0.0.1", door), timeout=10) as c:
            c.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
            return c.recv(100).split(b"\r\n")[0].split(b" ")[1].decode()

    def end(self, name, seconds=15):
        p = self.started.pop(name)
        if p.poll() is None:
            p.send_signal(signal.SIGTERM)
        try:
            return p.wait(seconds)
        finally:
            if p.poll() is None:
                p.kill()

    def close(self):
        for name in list(self.started):
            p = self.started.pop(name)
            p.kill()
            p.wait(10)
        self.internet.shutdown()
        self.internet.server_close()
        self.pg.drop()


@pytest.fixture(scope="module")
def programs(tmp_path_factory):
    if owner_dsn() is None:
        pytest.skip("needs PostgreSQL")
    folder = tmp_path_factory.mktemp("programs")
    p = Programs(folder)
    try:
        p.way_out()
        p.api()
        (folder / "gtm").mkdir()
        r = p.call("POST", "/v1/policies", {"text": BatchWorld(folder / "gtm").path.read_text()})
        assert r.status_code == 201, r.text + p.log("api") + p.log("egress")
        p.policy = r.json()["name"]
        yield p
    finally:
        p.close()


def test_a_login_is_checked_through_the_apis_door(programs):
    """The API has no other way to the login service than its door: it looks up no name by itself."""
    assert programs.call("GET", "/v1/me").status_code == 200
    assert [a[:2] for a in programs.asked if a[0] == "login.example.com"][:2] == [("login.example.com", "/.well-known/openid-configuration"), ("login.example.com", "/keys")]
    assert programs.direct.read_text() == ""


def test_the_real_api_answers_to_its_own_name_only(programs):
    assert programs.call("GET", "/v1/me").status_code == 200
    for host in ("evil.example.com", f"127.0.0.1:{programs.api_port}", "localhost"):
        assert programs.call("GET", "/v1/me", host=host).status_code == 421
    with socket.create_connection(("127.0.0.1", programs.api_port), timeout=5) as c:
        c.sendall(b"GET /v1/me HTTP/1.1\r\nHost: dexraflow.example.com\r\nHost: evil.example.com\r\nConnection: close\r\n\r\n")
        assert c.recv(100).split(b" ")[1] in (b"400", b"421")
    r = programs.call("GET", "/v1/me")
    assert "server" not in {k.lower() for k in r.headers}


def test_the_health_command_agrees_with_the_real_api(programs):
    said = requests.get(f"http://127.0.0.1:{programs.api_port}/healthz", headers={"Host": "10.0.0.7:8710"}, timeout=5).status_code
    done = subprocess.run([sys.executable, "-m", "dexraflow.server.health", "api", "--port", str(programs.api_port)], env=programs.env(), capture_output=True, text=True)
    assert said != 421 and (done.returncode == 0) is (said == 200), (said, done.stdout, done.stderr)


def test_the_doors_of_the_real_proxy(programs):
    p = programs
    assert [p.through(p.api_door, h) for h in ("login.example.com", "api.hubapi.com", "n8n.example.com", "slack.com", "api.lemlist.com", "169.254.169.254")] == ["200", "200", "403", "403", "403", "403"]
    assert [p.through(p.worker_door, h) for h in ("login.example.com", "other.example.com", "evil.example.com", "169.254.169.254")] == ["403"] * 4
    done = subprocess.run([sys.executable, "-m", "dexraflow.server.health", "egress", "--port", str(p.worker_door), "--api-port", str(p.api_door)], env=p.env(), capture_output=True, text=True)
    assert done.returncode == 0 and done.stdout == "alive\n"


def test_a_worker_without_its_door_reaches_nothing(programs):
    """S6. What is shown here is that the program has no other way and looks up no name. That nobody else on its computer has one is the work of the cloud's network."""
    p = programs
    assert p.worker("no-door", 0).wait(20) == 2 and "DEXRAFLOW_EGRESS is not set" in p.log("no-door")
    p.connect()
    p.asked.clear()
    for name, door in (("dead-door", free()), ("wrong-door", p.api_door)):
        job = p.ask_for_work(str(8000 + door))
        p.worker(name, door)
        p.wait(lambda: p.call("GET", f"/v1/jobs/{job}").json()["status"] not in ("queued", "running"), name, 60)      # noqa: B023
        assert p.end(name) == 0
        p.call("POST", f"/v1/jobs/{job}/cancel")
        assert p.confirmed() == {"n8n": False, "hubspot": False} or name == "wrong-door" and not p.confirmed()["n8n"], name
        assert not [a for a in p.asked if a[0] == "n8n.example.com"] and p.direct.read_text() == "", name
        assert name == "wrong-door" or not p.asked


def test_a_worker_reaches_what_is_connected_through_its_door(programs):
    p = programs
    p.connect()
    p.asked.clear()
    p.worker()
    job = p.ask_for_work("7001")
    p.wait(lambda: p.call("GET", f"/v1/jobs/{job}").json()["status"] in ("finished", "failed"), "worker", 60)
    assert p.confirmed() == {"n8n": True, "hubspot": True}, p.log("worker") + p.log("egress")
    assert ("n8n.example.com", "/api/v1/executions", "made-up-n8n-key-1") in p.asked and ("api.hubapi.com", "/account-info/v3/details", "Bearer made-up-hubspot-key-1") in p.asked
    assert p.direct.read_text() == ""                       # neither the worker nor the API looked up a name
    done = subprocess.run([sys.executable, "-m", "dexraflow.server.health", "worker"], env=p.env(DEXRAFLOW_HEARTBEAT=f"{p.folder}/worker.beat"), capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert "the worker is at work" in p.log("worker") and "made-up-n8n-key" not in p.log("worker") + p.log("api") + p.log("egress")


def test_a_name_that_changes_its_target_is_followed_by_nobody(programs):
    p = programs
    p.connect()
    assert p.through(p.worker_door, "n8n.example.com") == "200"
    p.lead(**{"n8n.example.com": ["169.254.169.254"], "login.example.com": ["10.0.0.5"]})
    try:
        assert p.through(p.worker_door, "n8n.example.com") == "403" and p.through(p.api_door, "login.example.com") == "403"
    finally:
        p.lead(**{"n8n.example.com": ["93.184.215.14"], "api.hubapi.com": ["93.184.215.16"], "login.example.com": ["93.184.215.17"]})
    assert p.through(p.worker_door, "n8n.example.com") == "200"


@pytest.mark.parametrize("cut", [False, True])
def test_the_api_ends_with_0_only_when_every_answer_is_out(programs, cut):
    """The platform reads this number. A request waits in the database when the API is told to end. With its answer out in time that is a clean end, and else it is not.
    It has a body that nobody reads, and arrived whole all the same."""
    p, got = programs, []
    p.end("api")
    p.api(MADE_UP_LAST_REQUESTS="2" if cut else "20")
    p.connect()

    def ask():
        try:
            got.append(p.call("DELETE", "/v1/connections/n8n", {"nobody": "reads this"}).status_code)
        except requests.ConnectionError:
            got.append(None)
    asking, other = threading.Thread(target=ask), psycopg2.connect(p.pg.owner)
    try:
        with other.cursor() as q:
            q.execute(f"select * from {p.pg.schema}.connections for update")
        asking.start()
        p.wait(lambda: p.pg.sql("select 1 from pg_stat_activity where wait_event_type = 'Lock' and query like '%connections%'"), "api")
        api = p.started["api"]
        api.send_signal(signal.SIGTERM)
        time.sleep(1)
        assert api.poll() is None
        if not cut:
            other.rollback()
        assert p.end("api") == (1 if cut else 0), p.log("api")
        asking.join(20)
        assert got == [None if cut else 200]
    finally:
        other.close()
        p.api()                                 # for the tests after this one


def test_half_an_upload_does_not_look_like_a_request_that_was_cut_off(programs):
    """Anybody can leave one behind, also without a login. Nothing was begun for it, and whoever reads the number would look for what broke off."""
    p = programs
    p.end("api")
    p.api(MADE_UP_LAST_REQUESTS="2")
    try:
        with socket.create_connection(("127.0.0.1", p.api_port), timeout=5) as s:
            s.sendall(b"POST /v1/policies HTTP/1.1\r\nHost: dexraflow.example.com\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{")
            time.sleep(0.5)
            assert p.end("api") == 0 and "Cancel 1 running task" in p.log("api"), p.log("api")
    finally:
        p.api()                                 # for the tests after this one


def test_the_programs_end_when_they_are_told_to(programs):
    """A container service kills what is still there after a while, and that would be in the middle of a lead."""
    p = programs
    p.worker("last")
    p.wait(lambda: (p.folder / "last.beat").exists(), "last")
    for name in ("last", "api", "egress"):
        start = time.monotonic()
        assert p.end(name) == 0 and time.monotonic() - start < 10, name
