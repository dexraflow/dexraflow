"""What a busy worker owes to each customer, and what a slow network, a slow database and a wrong clock may not do to it."""
import json
import socket
import threading
import time
from pathlib import Path

import pytest

psycopg2 = pytest.importorskip("psycopg2")
from test_server_egress import service, through  # noqa: E402,F401
from test_server_ledger import s  # noqa: E402,F401

from dexraflow import http  # noqa: E402
from dexraflow.crm.hubspot import HubSpotCRM, HubSpotError  # noqa: E402
from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.recovery.lemlist import LemlistCampaigns  # noqa: E402
from dexraflow.recovery.destinations import DestinationError  # noqa: E402
from dexraflow.recovery.slack import SlackChannels  # noqa: E402
from dexraflow.server import db, egress  # noqa: E402
from dexraflow.server import worker as W  # noqa: E402
from dexraflow.server.jobs import APPLY, DETECT, FINISHED, INSPECT, Jobs, me, next_jobs  # noqa: E402
from dexraflow.server.ledger import LeaseLost, PostgresLedger  # noqa: E402


@pytest.fixture
def busy(s, monkeypatch):  # noqa: F811
    """The real loop and the real queue. Only what a job does is made up: `does(tenant)`."""
    served = []

    class Run:
        does = staticmethod(lambda tenant: None)

        def __init__(self, setup, tenant, job, lease, store):
            self.tenant = tenant

        def go(self):
            served.append(self.tenant)
            Run.does(self.tenant)
            return FINISHED, {}, None

        def close(self):
            pass
    monkeypatch.setattr(W, "Run", Run)
    return W.Setup(s.worker, Path("/none"), None, None, s.schema), served, Run


def test_one_job_that_was_dropped_does_not_put_a_customer_last_for_ever(s, busy, monkeypatch):  # noqa: F811
    setup, served, Run = busy
    monkeypatch.setattr(W, "STAND_BACK", 3)             # on a busy computer a job takes a quarter of a second
    a, b = s.tenant("A"), s.tenant("B")
    one, two = Jobs(s.connect(a)), Jobs(s.connect(b))
    began = time.monotonic()
    one.add(INSPECT, {})
    one.add(INSPECT, {})
    two.add(INSPECT, {})

    def does(tenant):
        if tenant == a and served.count(a) == 1:
            raise LeaseLost()                    # a short trouble, once
        if tenant == b and time.monotonic() - began < 20 and served.count(a) < 2:
            two.add(INSPECT, {})                 # the other one always has work
            time.sleep(0.02)
    Run.does = staticmethod(does)
    W.once(setup)
    again = [i for i, x in enumerate(served) if x == a][1]
    assert time.monotonic() - began < 15 and served[:again].count(b) > 3, served       # it stood back for a while, and then had its turn


def test_the_standing_looks_do_not_keep_an_approved_plan_waiting(s):  # noqa: F811
    a = s.tenant("A")
    jobs = Jobs(s.connect(a))
    looks = [jobs.add(DETECT, {"policy": str(i)})[0]["id"] for i in range(3)]
    plan = jobs.add(APPLY, {"target": "RP-1"})[0]["id"]
    s.sql(f"update jobs set not_before = clock_timestamp() - interval '1 minute' where id = {plan}")
    s.sql(f"update jobs set not_before = clock_timestamp() - interval '5 seconds' where id in ({', '.join(map(str, looks))})")
    assert next_jobs(s.worker, s.schema) == [(a, plan)]
    s.sql(f"update jobs set not_before = clock_timestamp() - interval '2 minutes' where id = {looks[1]}")
    assert next_jobs(s.worker, s.schema) == [(a, looks[1])]          # and a look that waited longer is not kept waiting either


def test_the_clock_is_compared_before_every_job(s, busy, monkeypatch):  # noqa: F811
    setup, served, Run = busy
    jobs, ahead = Jobs(s.connect(s.tenant("A"))), [0.0]
    for _ in range(4):
        jobs.add(INSPECT, {})
    monkeypatch.setattr(W, "clock_ahead", lambda dsn: ahead[0])
    Run.does = staticmethod(lambda tenant: ahead.__setitem__(0, 600.0 if len(served) == 2 else 0.0))
    assert W.once(setup) == 2 and len(served) == 2


class Noted:
    """A session that notes the time limit of each request, and does not answer."""

    def __init__(self):
        self.asked, self.headers = [], {}

    def request(self, method, url, timeout=None, **kw):
        self.asked.append((method, timeout))
        raise __import__("requests").ReadTimeout()


@pytest.mark.parametrize("write", [
    lambda x: HubSpotCRM("made-up", "4242", allowed_writes={"4242"}, session=x)._call("PATCH", "https://api.hubapi.com/crm/v3/objects/contacts/1", repeatable=False, attempts=1, json={}),
    lambda x: LemlistCampaigns("made-up", {"cam_1"}, session=x)._call("POST", "/campaigns/cam_1/leads", write=True),
    lambda x: SlackChannels("made-up", {"C1"}, session=x)._call("POST", "chat.postMessage", write=True)])
def test_a_write_does_not_wait_long_for_a_connection(write):
    """What was checked right before it would grow old meanwhile."""
    x = Noted()
    with pytest.raises((DestinationError, HubSpotError)):
        write(x)
    assert x.asked[-1][1] == (http.CONNECT, http.TIMEOUT), x.asked


def test_a_write_whose_connection_takes_too_long_is_never_sent(service, through):  # noqa: F811
    def slowly():
        time.sleep(1.5)
        return ["93.184.215.14"]
    x, _ = through({"n8n.example.com": slowly})
    with pytest.raises(__import__("requests").RequestException):
        x.patch("https://n8n.example.com/", json={}, timeout=(0.5, 5))
    time.sleep(1.5)
    assert service["asked"] in ([], [b""])


@pytest.mark.parametrize("asked, waits", [(b"slow", 0), (b"fast", 1.3)])
def test_the_way_out_ends_only_when_nothing_is_on_its_way(asked, waits):
    """A request that comes in when the time is over is answered, or not passed on at all."""
    got, up = [], socket.create_server(("127.0.0.1", 0))

    def serve():
        x, _ = up.accept()
        while d := x.recv(1000):
            got.append(d)
            time.sleep(1.2 if d == b"slow" else 0.01)
            x.sendall(b"answer to " + d)
    threading.Thread(target=serve, daemon=True).start()
    p = egress.Proxy(("127.0.0.1", 0), lambda h: True, lambda h: ["93.184.215.14"], lambda a, seconds: socket.create_connection(up.getsockname()), total=1.0)
    threading.Thread(target=p.serve_forever, daemon=True).start()
    try:
        c = socket.create_connection(p.server_address, timeout=8)
        c.sendall(b"CONNECT api.hubapi.com:443 HTTP/1.1\r\n\r\n")
        assert b"200" in c.recv(100)
        c.sendall(asked)                                        # the answer to the slow one comes after the end
        assert c.recv(100) == b"answer to " + asked
        time.sleep(waits)
        c.settimeout(3)
        assert c.recv(100) == b"" and got == [asked]            # then it is closed, before anybody sends the next one into it
    finally:
        p.shutdown()
        p.server_close()
        up.close()


def test_a_database_that_is_silent_is_given_up_after_the_time_for_connecting(monkeypatch):
    monkeypatch.setattr(db, "CONNECT_SECONDS", 1)
    silent = socket.create_server(("127.0.0.1", 0))
    began = time.monotonic()
    with pytest.raises(psycopg2.OperationalError):
        db.open_to(f"host=127.0.0.1 port={silent.getsockname()[1]} dbname=x user=x sslmode=disable")
    silent.close()
    assert time.monotonic() - began < 5


@pytest.mark.parametrize("dsn", ["host=a.example.com,b.example.com dbname=x", "postgresql://u@a.example.com,b.example.com/x", "hostaddr=192.0.2.1,192.0.2.2 dbname=x"])
def test_several_database_hosts_are_refused(dsn):
    with pytest.raises(DexraflowError, match="several hosts"):
        db.open_to(dsn)


def test_a_connection_without_its_limits_is_not_used(s, monkeypatch):  # noqa: F811
    c = s.connect(s.tenant("A"))()
    c.close()
    real, failed = db.Connection._prepare, []

    def once(self):
        if not failed:
            failed.append(1)
            raise psycopg2.OperationalError("cancelled in this very moment")
        real(self)
    monkeypatch.setattr(db.Connection, "_prepare", once)
    with pytest.raises(psycopg2.OperationalError):
        c.execute("select 1").fetchall()
    assert c.execute("select current_setting('lock_timeout')").fetchall() == [("10s",)]


def test_a_large_purge_lets_the_worker_write_its_notes(s, monkeypatch):  # noqa: F811
    a = s.tenant("A")
    body = json.dumps({"created_at": "2026-01-01T00:00:00+00:00", "policy": {"name": "p", "digest": "d"}, "workflow": {"id": "w", "execution_id": "1"}, "record": {"id": "1"},
                       "actions": [{"key": "k", "kind": "update", "label": "l", "expected": {"a": "b"}}]})
    s.sql("insert into recovery_plans (id,status,digest,same_as,created_at,updated_at,data,tenant) select 1000+i,'recovered','d','s','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00',%s,%s from generate_series(1,250) i", (body, a))
    s.sql("insert into recovery_operations (key,execution_state,verification_state,recovery_state,updated_at,data,tenant) select 'k'||i,'FAILED','V','RECOVERED','2026-01-01','{\"expected\":{\"a\":1}}',%s from generate_series(1,250) i", (a,))
    jobs = Jobs(s.connect(a))
    n = jobs.add(APPLY, {"target": "RP-1"})[0]["id"]
    notes = PostgresLedger(s.connect(a), lease=(n, jobs.take(n, me())))
    real, waited, over = db.Connection._run, [], threading.Event()

    def slow(self, sql, args=()):
        if threading.current_thread().name == "purge":
            time.sleep(0.002)
        return real(self, sql, args)
    monkeypatch.setattr(db.Connection, "_run", slow)
    removed = []
    t = threading.Thread(target=lambda: (removed.append(W.purge(s.worker, s.schema, a, 90)), over.set()), name="purge")
    began = time.monotonic()
    t.start()
    while not over.is_set() and time.monotonic() - began < 60:
        before = time.monotonic()
        notes.event("still_here")
        waited.append(time.monotonic() - before)
        time.sleep(0.02)
    t.join()
    took = time.monotonic() - began
    assert removed == [500] and max(waited) < took * 0.6, (took, max(waited))
    assert not s.sql("select 1 from recovery_plans where strpos(data, 'expected') > 0") and W.purge(s.worker, s.schema, a, 90) == 0
