"""What a second review of approvals, customers and the network found."""
import http.client
import json
import socket
import threading
import time

import pytest

pytest.importorskip("psycopg2")
uvicorn = pytest.importorskip("uvicorn")
pytest.importorskip("fastapi")
from server_world import ServerWorld  # noqa: E402

from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.recovery import policy as P  # noqa: E402
from dexraflow.server import admin as A  # noqa: E402
from dexraflow.server.api import create  # noqa: E402
from dexraflow.server.store import Store  # noqa: E402


@pytest.fixture
def w(tmp_path):
    world = ServerWorld(tmp_path)
    yield world
    world.close()


@pytest.mark.parametrize("text", ["[" * 64000, "{" * 64000, "a: " + "[" * 64000, "- " * 32000, "a: " + "[" * 20 + "]" * 20])
def test_a_policy_with_open_brackets_is_refused_quickly(text):
    began = time.monotonic()
    with pytest.raises(P.PolicyError, match="nested too deeply"):
        P.parse(text, "")
    assert time.monotonic() - began < 3


def test_policies_that_take_long_to_read_use_up_the_limit_of_their_customer(w, monkeypatch):
    from types import SimpleNamespace

    from dexraflow.server import api
    monkeypatch.setattr(api, "time", SimpleNamespace(time=time.time, monotonic=lambda: 1000.0))        # so that a slow computer gives the same result
    a, b = w.ready("A"), w.ready("B")
    slow = {"text": "a: [" + "1," * 7000 + "]"}
    got = [a.admin.call("POST", "/v1/policies", slow).status_code for _ in range(30)]
    assert got[0] == 422 and got[-1] == 429 and got.count(422) < 25
    assert b.admin.call("POST", "/v1/policies", {"text": b.gtm.path.read_text()}).status_code == 201


def test_a_stop_command_with_a_wrong_number_fails(w, monkeypatch, capsys):
    c, other = w.ready("A"), w.ready("B")
    for name, value in (("OWNER_DSN", w.pg.owner), ("SERVER_SCHEMA", w.pg.schema), ("APPROVERS", str(w.approvers))):
        monkeypatch.setenv(f"DEXRAFLOW_{name}", value)
    listed, person = w.approvers.read_text(), str(c.approver.id)
    said = []
    for wrong in (("forbid", "1", "hubspot", "4224"), ("forbid", "99", "hubspot", "4242"), ("approver", str(other.tenant), person, "--remove"), ("approver", "99", person, "--remove")):
        assert A.main(list(wrong), said.append) == 2, wrong
    assert not said and w.approvers.read_text() == listed and len(w.pg.sql("select 1 from allowed_targets")) == 2
    assert A.main(["forbid", str(c.tenant), "hubspot", "4242"], said.append) == 0 and A.main(["approver", str(c.tenant), person, "--remove"], said.append) == 0
    capsys.readouterr()


@pytest.mark.parametrize("writes", [False, True])
def test_a_connection_that_is_exchanged_while_a_job_begins_is_checked_first(w, monkeypatch, writes):
    a, b = w.ready("A"), w.ready("B")
    for c in (a, b):
        c.gtm.batch(2, fails=(1,))
        target = c.planned()
    assert b.approver.approve(target).status_code == 200
    theirs, used, checked, real = f"https://n8n{a.tenant}.example.com/api/v1", [], [], w.services

    def services(tenant, keys, writes, store):
        out = real(tenant, keys, writes, store)
        used.append(keys["n8n"]["address"])
        check = out["source"].check
        out["source"].check = lambda: (checked.append(keys["n8n"]["address"]), check())[1]
        return out
    w.setup.services = services
    rows, once = Store._rows, [1]

    def exchanged(self, sql, args=()):          # right after the first question about connections
        got = rows(self, sql, args)
        if once and "from connections" in sql and ("sealed" in sql or "confirmed_at" in sql):
            once.pop()
            assert b.admin.call("POST", "/v1/connections", {"service": "n8n", "address": theirs, "key": "another-made-up-key"}).status_code == 201
        return got
    monkeypatch.setattr(Store, "_rows", exchanged)
    b.apply(target) if writes else b.job(b.operator, "/v1/recovery/inspect", {"policy": b.policy, "execution": "7001"})
    assert not once and (theirs not in used or theirs in checked)
    assert ("n8n", theirs.split("/")[2], a.tenant) in w.pg.sql("select service, account, tenant from connections where confirmed_at is not null")
    assert not w.pg.sql(f"select 1 from connections where tenant = {b.tenant} and service = 'n8n' and confirmed_at is not null")


def test_a_request_that_does_not_arrive_is_ended(w):
    w.ready()
    w.settings.slowest = 1.0
    s = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(create(w.settings), log_level="critical"))
    t = threading.Thread(target=server.run, kwargs={"sockets": [s]}, daemon=True)
    t.start()
    try:
        with socket.create_connection(s.getsockname(), timeout=10) as c:
            c.sendall(b"POST /v1/policies HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n{")
            answer = http.client.HTTPResponse(c)
            answer.begin()
            assert answer.status == 408 and json.loads(answer.read())["reason"] == "not_received"
            assert c.recv(10) == b""            # and the connection is closed
    finally:
        server.should_exit = True
        t.join(10)


def test_forbid_names_what_is_missing(w):
    with pytest.raises(DexraflowError, match="no such permission"):
        w.admin.forbid(w.customer(), "slack", "4242")


def test_an_event_does_not_read_every_policy_anew(w, monkeypatch):
    c, read = w.ready(), []
    text = c.gtm.path.read_text()
    for i in range(20):
        assert c.admin.call("POST", "/v1/policies", {"text": text.replace("policy: ", f"policy: p{i}_", 1)}).status_code == 201
    key = w.admin.add_key(c.tenant, c.operator.id, "n8n", ["events"])
    real = P._read
    monkeypatch.setattr(P, "_read", lambda *a: (read.append(1), real(*a))[1])
    for _ in range(3):
        assert w.call(key, "POST", "/v1/executions/events", {"execution": "1", "workflow": P.parse(text, "").workflow_id}).status_code == 202
    assert len(read) <= 1


@pytest.mark.parametrize("text", ["? " + "x." * 4000 + ".\n: {" + ",".join(map(str, range(200))) + "}", "? " + "x" * 30000 + "\U0001F600\n: {" + ",".join(f"a{i}" for i in range(5200)) + "}",
                                  "{" + ",".join(f"a{i}" for i in range(9500)) + "}"])
def test_a_policy_with_long_or_very_many_names_is_refused_quickly(text):
    began = time.thread_time()               # the work itself, whatever else this computer does
    with pytest.raises(P.PolicyError) as e:
        P.parse(text, "")
    assert time.thread_time() - began < 3 and len(e.value.problems) <= P.MOST_PROBLEMS


def test_an_event_reads_a_policy_once_also_when_other_texts_took_its_place(w, monkeypatch):
    c, read = w.ready(), []
    key = w.admin.add_key(c.tenant, c.operator.id, "n8n", ["events"])
    real = P._read
    monkeypatch.setattr(P, "_read", lambda *a: (read.append(1), real(*a))[1])
    for _ in range(3):
        P.parse.cache_clear()
        assert w.call(key, "POST", "/v1/executions/events", {"execution": "1", "workflow": "another"}).status_code == 404
    assert len(read) == 1


@pytest.mark.parametrize("how", ["exchanged", "removed"])
def test_a_connection_that_changes_while_its_key_is_checked_is_not_used(w, how):
    a, b = w.ready("A"), w.ready("B")
    for c in (a, b):
        c.gtm.batch(2, fails=(1,))
        c.planned()
    plan = f"RP-{b.ledger().plans()[0]['id']}"
    assert b.approver.approve(plan).status_code == 200
    theirs, mine = "https://nobodys.example.com/api/v1", f"https://n8n{b.tenant}.example.com/api/v1"        # one of A's would not even be asked
    assert b.admin.call("POST", "/v1/connections", {"service": "n8n", "address": theirs, "key": "another-made-up-key"}).status_code == 201
    real, once, used = w.services, [1], []

    def change():
        if once and once.pop():
            if how == "removed":
                assert b.admin.call("DELETE", "/v1/connections/n8n").status_code == 200
            else:
                assert b.admin.call("POST", "/v1/connections", {"service": "n8n", "address": mine, "key": "made-up-key-again"}).status_code == 201

    def services(tenant, keys, writes, store):
        if "n8n" not in keys:
            raise DexraflowError("DX102", "n8n is not connected", reason="not_connected")
        out = real(tenant, keys, writes, store)
        used.append((keys["n8n"]["address"], len(b.gtm.hubspot.writes)))
        out["source"].check = change
        return out
    w.setup.services, before = services, len(b.gtm.hubspot.writes)
    b.apply(plan)
    assert used[0] == (theirs, before)
    if how == "removed":
        assert len(used) == 1 and len(b.gtm.hubspot.writes) == before
    else:
        assert used[1] == (mine, before) and len(b.gtm.hubspot.writes) > before


def test_many_problems_under_long_names_take_no_long_time():
    text = "".join("  " * i + "? " + "x." * 149 + "y\n" + "  " * i + ":\n" for i in range(10)) + "".join("  " * 10 + f"? {i}\n" + "  " * 10 + ": 1\n" for i in range(1500))
    began = time.monotonic()
    with pytest.raises(P.PolicyError):
        P.parse(text, "")
    assert time.monotonic() - began < 3


def test_whoever_asks_for_a_look_does_not_have_the_policy_read(w, monkeypatch):
    c = w.ready()
    P.parse.cache_clear()
    monkeypatch.setattr(P, "_read", lambda *a: pytest.fail("the interface read it"))
    for part in ("inspect", "plans"):
        assert c.operator.call("POST", f"/v1/recovery/{part}", {"policy": c.policy, "execution": "7001"}).status_code == 202
        assert c.operator.call("POST", f"/v1/recovery/{part}", {"policy": "another", "execution": "7001"}).status_code == 404


def test_without_a_list_of_approvers_nobody_seems_to_be_removed(tmp_path):
    with pytest.raises(DexraflowError, match="no list of approvers"):
        A.set_approver(tmp_path / "wrong.json", 1, 1, None)


def test_whoever_hangs_up_while_sending_leaves_no_error_in_the_log(w, caplog):
    import asyncio
    w.ready()
    said, sent = [{"type": "http.request", "body": b"{", "more_body": True}, {"type": "http.disconnect"}], []

    async def receive():
        return said.pop(0)

    async def send(message):
        sent.append(message)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": "/v1/policies", "raw_path": b"/v1/policies", "root_path": "", "scheme": "http",
             "query_string": b"", "headers": [(b"content-length", b"100")], "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80)}
    asyncio.run(create(w.settings)(scope, receive, send))
    assert sent[0]["status"] == 408 and not [r for r in caplog.records if r.levelname == "ERROR"]
