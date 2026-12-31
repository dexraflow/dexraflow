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


def test_policies_that_take_long_to_read_use_up_the_limit_of_their_customer(w):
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
