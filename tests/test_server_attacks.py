"""What an attack on the server found, one test for each finding. Each of them failed before its correction."""
import concurrent.futures
import io
import json
import os
import stat
import threading
import time
from datetime import timedelta

import pytest

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
import requests  # noqa: E402
from batch_world import refused_in_front  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from server_world import LOGIN_KEY, Person, ServerWorld  # noqa: E402
from test_server_client import Wire, person  # noqa: E402

from dexraflow import http, remote  # noqa: E402
from dexraflow.client import Dexraflow  # noqa: E402
from dexraflow.errors import DexraflowError, hide, mask, own_secrets  # noqa: E402
from dexraflow.recovery.model import digest  # noqa: E402
from dexraflow.server import admin as A  # noqa: E402
from dexraflow.server import auth  # noqa: E402
from dexraflow.server import worker as W  # noqa: E402
from dexraflow.server.admin import set_approver  # noqa: E402
from dexraflow.server.approvals import Approvals, Journal  # noqa: E402
from dexraflow.server.ledger import PostgresLedger  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
HALF = "\ud83d"


@pytest.fixture
def w(tmp_path):
    world = ServerWorld(tmp_path)
    yield world
    world.close()


def batch(w, n=4, **more):
    c = w.ready(**more)
    c.gtm.batch(n, fails=tuple(range(1, n + 1)))
    target = c.planned()
    return c, target


def contacts(c):
    """The contacts that were written to."""
    return {path for _, path in c.gtm.hubspot.writes if "/contacts/" in path}


def at_the_write(c, number, what):
    """Do `what` in the moment when HubSpot gets the update of the lead with this number."""
    ask, seen = c.gtm.hubspot.answer, []

    def answer(method, path, kw):
        out = ask(method, path, kw)
        if method == "PATCH" and path not in seen:
            seen.append(path)
            if len(seen) == number:
                what()
        return out
    c.gtm.hubspot.answer = answer


# ------------------------------------------------------------ an approval is used once
def snapshot(w):
    """The tables that a restore would bring back."""
    return {t: w.pg.sql(f"select to_jsonb(x)::text from {t} x") for t in ("jobs", "recovery_plans", "recovery_operations", "recovery_attempts")}


def restore(w, was):
    w.pg.sql("set session_replication_role = replica; delete from recovery_attempts; delete from recovery_operations")
    for t in ("recovery_operations", "recovery_attempts"):
        for (row,) in was[t]:
            w.pg.sql(f"set session_replication_role = replica; insert into {t} select * from jsonb_populate_record(null::{t}, %s::jsonb)", (row,))
    for t, key in (("jobs", "id"), ("recovery_plans", "id")):
        for (row,) in was[t]:
            x = json.loads(row)
            for column in ("status", "data", "result", "lease_until", "lease_no", "worker", "run_at", "finished_at"):
                if column in x:
                    value = json.dumps(x[column]) if isinstance(x[column], (dict, list)) else x[column]
                    w.pg.sql(f"set session_replication_role = replica; update {t} set {column} = %s where tenant = %s and {key} = %s", (value, x["tenant"], x[key]))


def test_a_restored_database_does_not_bring_a_used_approval_back(w):
    """The database is set back to the moment after the request. The job gets the same number and the same lease again."""
    c, target = batch(w, 2)
    c.approver.approve(target)
    r = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
    was = snapshot(w)
    w.work()
    assert r.status_code == 202 and len(contacts(c)) == 2
    restore(w, was)
    c.gtm.hubspot.tasks_hidden = True
    before = len(c.gtm.hubspot.writes)
    for i in list(c.gtm.hubspot.contacts):                                    # HubSpot looks as if nothing had been written
        c.gtm.hubspot.contacts[i].pop("lead_score", None) if isinstance(c.gtm.hubspot.contacts[i], dict) else None
    w.work()
    j = c.operator.call("GET", f"/v1/jobs/{r.json()['id']}").json()
    assert len(c.gtm.hubspot.writes) == before and {x["status"] for x in j["leads"] if x["plan"]} == {"invalidated"} and "used before" in json.dumps(j), j


def test_no_two_runs_have_the_same_name(w):
    c, target = batch(w, 2)
    c.approver.approve(target)
    c.apply(target)
    runs = {e["run"] for e in Journal(w.journal).entries(c.tenant) if e["what"] == "sent"}
    assert len(runs) == 1 and len(next(iter(runs)).split(":")[2]) == 32


def test_what_is_noted_as_used_is_the_plan_that_was_checked(w):
    """The content of the plans is changed in the database as soon as a run takes them. The note must be about what was signed."""
    c, target = batch(w, 2)
    codes = {digest(p["body"]) for p in c.ledger().plans()}
    c.approver.approve(target)
    at_the_write(c, 1, lambda: w.pg.sql("update recovery_plans set data = jsonb_set(data::jsonb, '{approval_expiry_minutes}', '29')::text"))
    c.apply(target)
    noted = {e["plan"] for e in Journal(w.journal).entries(c.tenant) if e["what"] == "sent"}
    assert noted and noted <= codes


def test_what_was_not_checked_is_not_sent(w, tmp_path):
    w.customer()
    with pytest.raises(DexraflowError) as e:
        Approvals(w.approvers, Journal(w.journal), 1, "a run").used(1001)
    assert e.value.code == "DX502" and not Journal(w.journal).tenants()


def test_after_a_refused_request_the_approval_is_used_up_and_nobody_is_told_otherwise(w):
    """HubSpot refuses the first request (429) and is then down. "The approval stands" would be wrong: it counts once."""
    c, target = batch(w, 1)
    c.approver.approve(target)
    ask, state = c.gtm.hubspot.answer, {"refused": False}

    def answer(method, path, kw):
        from dexraflow.testing.recovery_sim import FakeResponse
        if method == "PATCH":
            state["refused"] = True
            return FakeResponse(429, {"message": "slow down"})
        return FakeResponse(503, {"message": "down"}) if state["refused"] else ask(method, path, kw)
    c.gtm.hubspot.answer = answer
    j = c.apply(target)
    assert state["refused"] and not c.approvals(), j
    assert [e for e in Journal(w.journal).entries(c.tenant) if e["what"] == "sent"]


# ------------------------------------------------------------ a cancellation counts, whatever the database says
@pytest.mark.parametrize("shown", ["awaiting_approval", "expired", "recovered", "invalidated"])
def test_a_cancellation_is_noted_whatever_the_database_says_about_the_plan(w, shown):
    c, target = batch(w, 2)
    c.approver.approve(target)
    was = w.pg.sql("select id, status from recovery_plans")
    w.pg.sql("update recovery_plans set status = %s", (shown,))
    c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "stop"})
    for n, status in was:
        w.pg.sql("update recovery_plans set status = %s where id = %s", (status, n))
    j = c.apply(target)
    assert not c.gtm.hubspot.writes and "its batch was cancelled" in json.dumps(j), j


def test_a_cancellation_counts_also_when_the_content_was_exchanged_in_that_moment(w):
    c, target = batch(w, 2)
    c.approver.approve(target)
    was = w.pg.sql("select id, status, data from recovery_plans")
    w.pg.sql("update recovery_plans set data = jsonb_set(data::jsonb, '{approval_expiry_minutes}', '29')::text")
    c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "stop"})
    for n, status, data in was:
        w.pg.sql("update recovery_plans set status = %s, data = %s where id = %s", (status, data, n))
    c.apply(target)
    assert not c.gtm.hubspot.writes


def test_a_cancellation_and_an_approval_at_the_same_time(w):
    """Whoever is told that it was cancelled can rely on it: nothing is written afterwards."""
    c = w.ready()
    for i in range(6):
        eid = str(7001 + i)
        c.gtm.batch(2, fails=(1, 2), eid=eid, started=c.gtm.now - timedelta(minutes=30 - i))
        target = c.planned(eid)
        code = c.approver.call("GET", f"/v1/recovery/batches/{target}").json()["code"]
        body, gate = c.approver.signed(target, code), threading.Barrier(2)

        def one(path, what):
            gate.wait()
            return c.approver.call("POST", f"/v1/recovery/batches/{target}/{path}", what).status_code
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            yes, no = pool.submit(one, "approve", body), pool.submit(one, "reject", {"why": "stop"})
            yes, no = yes.result(), no.result()
        before = len(c.gtm.hubspot.writes)
        r = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
        w.work()
        assert no != 200 or len(c.gtm.hubspot.writes) == before, (yes, no, r.text)


def test_a_new_plan_after_a_cancellation_can_be_approved(w):
    c, target = batch(w, 2)
    c.approver.approve(target)
    assert c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "stop"}).status_code == 200
    c.gtm.now += timedelta(minutes=5)
    again = c.planned()
    assert again != target and c.approver.approve(again).status_code == 200
    c.apply(again)
    assert len(contacts(c)) == 2


# ------------------------------------------------------------ the journal
def test_a_line_that_was_cut_off_does_not_stop_the_approvals(w):
    c, target = batch(w, 2)
    c.approver.approve(target)
    with open(w.journal, "ab") as f:
        f.write(b'{"at": "2026-12-01T10:00:00+00:00", "what": "canc')               # the computer lost power
    j = c.apply(target)
    assert len(contacts(c)) == 2, j
    lines = w.journal.read_bytes().split(b"\n")
    assert sum(line.startswith(b"{") and line.endswith(b"}") for line in lines) == len(lines) - 2        # the cut-off one, and the end


def test_a_line_that_was_changed_does_stop_them(w):
    c, target = batch(w, 2)
    c.approver.approve(target)
    for bad in (b'{"at": "x", "what": 5, "tenant": 1}\n', b'{"not json"}\n', b'{}\n'):
        was = w.journal.read_bytes()
        w.journal.write_bytes(was + bad)
        with pytest.raises(DexraflowError):
            Journal(w.journal).entries(c.tenant)
        w.journal.write_bytes(was)


def test_a_note_that_does_not_fit_on_the_disk_leaves_nothing_behind(w, monkeypatch):
    j = Journal(w.journal)
    j.add("sent", 1, plan="a")
    was, write = w.journal.read_bytes(), os.write
    monkeypatch.setattr("dexraflow.server.approvals.os.write", lambda fd, data: write(fd, data[:10]))
    with pytest.raises(DexraflowError):
        j.add("cancelled", 1, plan="b")
    assert w.journal.read_bytes() == was


# ------------------------------------------------------------ what the approver sees
class Lies(Wire):
    """A server in other hands: it changes what it sends about a batch or a plan."""

    def __init__(self, world, change):
        super().__init__(world)
        self.change = change

    def request(self, method, url, **kw):
        r = super().request(method, url, **kw)
        if method == "GET" and ("/batches/" in url or "/plans/" in url):
            said = r.json()
            self.change(said)
            r.json = lambda: said
        return r


def looks(w, c, target, change=lambda b: None, answer="no"):
    said = []
    out = remote.approve(target, str(c.approver.key), out=said.append, ask=lambda q: answer, client=Dexraflow("https://dexraflow.test", token=c.approver.token(), session=Lies(w, change)), now=w.now)
    return out, "\n".join(said)


CLEAR = "\x1b[2J\x1b[3J\x1b[H\r\x9b2J\u202e\u2028\u3164"


def everywhere(b):
    b["created_at"] = CLEAR + b["created_at"]
    for p in b.get("plans", []):
        p["why"] = p["created_at"] = CLEAR
        p["approval"] = {"by": CLEAR, "at": CLEAR, "expires_at": CLEAR}
    if "batch" in b:
        b["batch"]["others"] = [{"lead": 9, "contact": CLEAR, "state": CLEAR, "why": CLEAR + "x" * 5000}] * 3000
    else:
        b["why"], b["approval"] = CLEAR, {"by": CLEAR, "at": CLEAR, "expires_at": CLEAR}


@pytest.mark.parametrize("one", [False, True])
def test_a_server_cannot_clear_the_screen_of_the_approver(w, one):
    c, target = batch(w, 2)
    if one:
        target = f"RP-{c.ledger().plans()[0]['id']}"
    _, seen = looks(w, c, target, everywhere)
    assert not [x for x in seen if x != "\n" and not x.isprintable()] and "\u3164" not in seen and len(seen) < 60_000
    end = seen[seen.index("What you sign, and nothing else"):]
    assert "HubSpot contact 1001" in end or "HubSpot contact 1002" in end


@pytest.mark.parametrize("change", [lambda b: b["batch"].update(counts={CLEAR: 1}), lambda b: b["batch"].update(counts={"complete": CLEAR}), lambda b: b.update(plans=[None]), lambda b: b["plans"][0].update(status=CLEAR),
                                    lambda b: b["plans"][0]["body"].update(actions=5), lambda b: b.pop("batch"), lambda b: b["plans"].pop(), lambda b: b["plans"][0]["body"].update(purged=True)])
def test_what_cannot_be_read_is_refused(w, change):
    c, target = batch(w, 2)
    with pytest.raises(DexraflowError) as e:
        looks(w, c, target, change, answer=target)
    assert e.value.code == "DX601" and "\x1b" not in str(e.value) and not c.approvals()


def test_a_server_cannot_push_the_plan_out_of_the_window(w):
    c, target = batch(w, 2)

    def wide(b):
        b["plans"][0]["body"]["workflow"]["lead"] = " " * 1_000_000 + "1"
    with pytest.raises(DexraflowError):
        looks(w, c, target, lambda b: b["plans"][0]["body"]["record"].update(id="x" * 1_000_000))
    try:
        assert len(looks(w, c, target, wide)[1]) < 60_000
    except DexraflowError as e:
        assert e.code == "DX601"


@pytest.mark.parametrize("field, value", [("name", "Sandbox rehearsal"), ("workflow", "w"), ("execution", "1"), ("policy", "rehearsal_only")])
def test_the_head_of_a_batch_has_to_fit_the_plans_that_are_signed(w, field, value):
    c, target = batch(w, 2)
    with pytest.raises(DexraflowError) as e:
        looks(w, c, target, lambda b: b["batch"].update({field: value}), answer=target)
    assert "does not fit its plans" in str(e.value) and not c.approvals()
    assert looks(w, c, target)[0] == 1


def test_the_proposal_still_shows_everything(w):
    c, target = batch(w, 2)
    out, seen = looks(w, c, target, answer=target)
    assert out == 0 and len(c.approvals()) == 2 and all(x in seen for x in ("lead_score", "qualification_status", "Follow up with the new lead", "1001", "1002"))


# ------------------------------------------------------------ an end in the middle of a batch
@pytest.mark.parametrize("stop", ["pause", "forbid", "disconnect", "replace"])
def test_a_batch_that_runs_stops_when_it_may_not_go_on(w, stop):
    c, target = batch(w, 6)
    c.approver.approve(target)
    key = {"service": "hubspot", "address": str(4242000 + c.tenant), "key": f"made-up-hubspot-key-{c.tenant}"}

    def end():
        w.setup.ending.set()                                                # only so that `work` returns: the job itself is given back
        w.setup.ending.clear()
        {"pause": lambda: w.admin.pause(c.tenant, True), "forbid": lambda: w.admin.forbid(c.tenant, "hubspot", "4242"),
         "disconnect": lambda: c.admin.call("DELETE", "/v1/connections/hubspot"), "replace": lambda: c.admin.call("POST", "/v1/connections", key)}[stop]()
    at_the_write(c, 2, end)
    j = c.apply(target)
    if stop == "replace":                                                   # it goes on by itself, with the key that counts now
        assert len(contacts(c)) == 6, j
        return
    assert len(contacts(c)) == 2, j
    if stop == "pause":
        assert len(c.approvals()) == 4 and j["status"] == "waiting" or j["status"] == "queued", j
        w.admin.pause(c.tenant, False)
        w.work()
        assert len(contacts(c)) == 6


def test_a_pause_does_not_end_the_look_for_failures(w):
    """The pause comes after a worker took the look, and before it began."""
    c = w.ready()
    take = W.Jobs.take

    def paused(self, job, who):
        out = take(self, job, who)
        w.admin.pause(c.tenant, True)
        return out
    with pytest.MonkeyPatch.context() as m:
        m.setattr(W.Jobs, "take", paused)
        w.work()
    assert w.pg.sql("select status from jobs where kind = 'detect'")[0][0] in ("queued", "waiting")
    w.admin.pause(c.tenant, False)
    c.gtm.batch(2, fails=(2,))
    w.work()
    assert c.operator.call("GET", "/v1/recovery/plans").json()["plans"]


def test_a_restart_does_not_end_the_look_for_failures(w):
    c = w.ready()
    take, setup = W.Jobs.take, w.worker()

    def ending(self, job, who):
        out = take(self, job, who)
        setup.ending.set()
        return out
    with pytest.MonkeyPatch.context() as m:
        m.setattr(W.Jobs, "take", ending)
        w.work(setup)
    c.gtm.batch(2, fails=(2,))
    w.work()
    assert c.operator.call("GET", "/v1/recovery/plans").json()["plans"]


def test_the_api_cannot_end_a_pause(w):
    c = w.ready()
    w.admin.pause(c.tenant, True)
    for role in ("api", "worker"):
        conn = w.pg.connect(c.tenant, role)()
        conn.begin()
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            conn.execute("update tenants set paused = false")
        conn.execute("rollback")
        conn.close()


# ------------------------------------------------------------ a policy is never on while nobody looks
def test_a_policy_and_its_look_are_stored_together(w):
    c = w.ready()
    w.work()
    for i in range(100):
        r = c.operator.call("POST", "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"})
        if r.status_code == 429:
            break
    assert r.status_code == 429 or i == 99
    text = c.gtm.path.read_text().replace("max_batch_size: 50", "max_batch_size: 40")
    assert c.admin.call("POST", "/v1/policies", {"text": text}).status_code == 201
    on = w.pg.sql("select max(id) from policy_versions where enabled")[0][0]
    assert w.pg.sql("select count(*) from jobs where kind = 'detect' and status in ('queued', 'waiting') and request::jsonb->>'version' = %s", (str(on),))[0][0] == 1


# ------------------------------------------------------------ one customer cannot disturb another one
def test_the_key_of_one_customer_hides_nothing_for_another_one(w):
    """A connects "lemlist" with a word as its key that is in B's data. Before, the whole worker, and the API, hid that word for everybody."""
    a, b = w.ready("Customer A"), w.ready("Customer B")
    word = "lead2@example.com"
    a.admin.call("POST", "/v1/connections", {"service": "lemlist", "address": "tea_madeup", "key": word})
    a.admin.call("POST", "/v1/connections", {"service": "n8n", "address": f"https://n8n{a.tenant}.example.com/api/v1", "key": "why-this-long-text"})
    w.work()
    b.gtm.batch(3, fails=(2, 3))
    target = b.planned()
    b.approver.approve(target)
    b.apply(target)
    assert len(contacts(b)) == 3 and mask(word) == word
    r = b.operator.call("POST", "/v1/recovery/plans", {"policy": "why-this-long-text", "execution": "7001"})
    assert "***" not in r.text


def test_a_secret_stays_hidden_in_its_own_job_also_in_threads():
    from dexraflow.recovery.together import at_once
    seen = []
    with own_secrets():
        hide("a-word-that-no-other-test-hides")
        at_once([lambda: seen.append(mask("a-word-that-no-other-test-hides"))] * 3)
        assert mask("a-word-that-no-other-test-hides") == "***"
    assert set(seen) == {"***"} and mask("a-word-that-no-other-test-hides") == "a-word-that-no-other-test-hides"


def test_a_key_that_opens_nothing_claims_nothing(w):
    """Somebody writes the account of another company next to an invented key."""
    c = w.ready("The owner")
    thief = w.ready("Somebody else")
    theirs = str(4242000 + c.tenant)
    assert thief.admin.call("POST", "/v1/connections", {"service": "hubspot", "address": theirs, "key": "made-up-invented-key"}).status_code == 201
    c.gtm.batch(2, fails=(2,))
    assert c.planned()


def test_staff_can_take_an_account_back(w):
    c = w.ready()
    c.gtm.batch(2, fails=(2,))
    c.planned()
    account = w.pg.sql("select account from connections where service = 'hubspot'")[0][0]
    assert w.admin.release("hubspot", account) == c.tenant
    with pytest.raises(DexraflowError):
        w.admin.release("hubspot", account)


def test_only_a_few_requests_of_a_customer_at_the_same_time(w):
    """Each one holds a connection to the database. The others still get an answer."""
    a, b = w.ready("Customer A"), w.ready("Customer B")
    gate, inside, most = threading.Event(), [], []
    real = W.Store.policies

    def slow(self):
        inside.append(1)
        most.append(len(inside))
        gate.wait(5)
        inside.pop()
        return real(self)
    from dexraflow.server.store import Store
    with pytest.MonkeyPatch.context() as m:
        m.setattr(Store, "policies", slow)
        with concurrent.futures.ThreadPoolExecutor(12) as pool:
            asked = [pool.submit(a.operator.call, "GET", "/v1/policies") for _ in range(12)]
            time.sleep(1)
            assert b.operator.call("GET", "/v1/me").status_code == 200
            gate.set()
            codes = [x.result().status_code for x in asked]
    assert max(most) <= 5 and codes.count(200) >= 5 and set(codes) <= {200, 429}


def test_each_customer_has_its_own_numbers(w):
    a, b = w.ready("Customer A"), w.ready("Customer B")
    for c in (a, b):
        c.gtm.batch(2, fails=(2,))
        c.planned()
    for table in ("jobs", "policy_versions", "recovery_events"):
        rows = {t: sorted(n for (x, n) in w.pg.sql(f"select tenant, id from {table}") if x == t) for t in (a.tenant, b.tenant)}
        assert rows[a.tenant][0] == rows[b.tenant][0] == 1, (table, rows)
        assert rows[b.tenant] == list(range(1, len(rows[b.tenant]) + 1)), (table, rows)


# ------------------------------------------------------------ what a service sends
def test_half_a_character_does_not_stop_a_batch(w):
    c = w.ready()
    c.gtm.batch(2, fails=(2,), error={"message": f"cut off {HALF}", "httpCode": "429", "description": HALF})
    target = c.planned()
    r = c.approver.call("GET", f"/v1/recovery/batches/{target}")
    assert r.status_code == 200 and r.text.isascii()
    said = []
    assert remote.approve(target, str(c.approver.key), out=lambda s: said.append(s.encode()), ask=lambda q: target, client=person(w, c.approver), now=w.now) == 0
    c.apply(target)
    assert len(contacts(c)) == 2
    assert http.answer(type("R", (), {"json": lambda s: {"a" + HALF: [HALF, "whole \U0001f600"]}, "content": b'"\\ud83d"'})()) == {"a\ufffd": ["\ufffd", "whole \U0001f600"]}


def test_a_slow_service_does_not_hold_the_worker(w, monkeypatch):
    """The look ends, says why, and the next one comes later than usual."""
    c = w.ready()
    c.gtm.batch(2, fails=(2,))
    monkeypatch.setattr(W, "AT_MOST", -1)                                   # the time is over before the first answer
    w.work()
    (status, result, wait), = w.pg.sql("select status, result, extract(epoch from not_before - clock_timestamp()) from jobs where kind = 'detect'")
    assert status == "waiting" and "so long" in result and wait > W.LOOK_EVERY * 2 and not c.gtm.n8n.calls
    monkeypatch.undo()
    w.pg.sql("update jobs set not_before = clock_timestamp()")
    w.work()
    assert c.operator.call("GET", "/v1/recovery/plans").json()["plans"]


def test_the_time_is_only_for_what_looks():
    """After a write the result has to be read, however long that takes."""
    asked = []
    token = http.limits.set(http.Limits(lambda: asked.append(1)))
    try:
        ok = type("R", (), {"status_code": 200})()
        http.send(lambda: ok)
        http.send(lambda: ok, repeatable=False)
    finally:
        http.limits.reset(token)
    assert asked == [1]


def test_a_worker_that_dies_at_a_look_again_and_again_says_so_and_looks_again_later(w):
    c = w.ready()
    w.pg.sql("update jobs set died = %s, status = 'running', lease_no = 1, lease_until = clock_timestamp() - interval '1 minute' where kind = 'detect'", (W.MOST_DEATHS_LOOKING + 1,))
    w.work()
    (status, result, wait), = w.pg.sql("select status, result, extract(epoch from not_before - clock_timestamp()) from jobs where kind = 'detect'")
    assert status in ("waiting", "queued") and "again and again" in str(result) and wait > 60
    assert "again and again" in c.operator.call("GET", "/v1/policies").text


def _packed(times=1):
    import gzip
    body = b'"' + b"a" * (http.MOST_BYTES * 2) + b'"'
    for _ in range(times):
        body = gzip.compress(body)
    return body


@pytest.fixture
def site():
    """A real server on this computer that answers with what a test puts in."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    says = {"status": 200, "headers": {}, "body": b"{}"}
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(dict(self.headers))
            self.send_response(says["status"])
            for k, v in {**says["headers"], "Content-Length": str(len(says["body"]))}.items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(says["body"])
            except OSError:
                pass
        do_POST = do_PATCH = do_GET

        def log_message(self, *a):
            pass
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}", says, seen
    s.shutdown()
    s.server_close()


@pytest.mark.parametrize("times, header", [(1, "gzip"), (2, "gzip, gzip")])
def test_a_small_answer_that_unpacks_to_a_large_one_is_refused(site, times, header):
    url, says, _ = site
    says.update(body=_packed(times), headers={"Content-Encoding": header})
    assert len(says["body"]) < 100_000
    with pytest.raises(http.TooMuch):
        http.Session().get(url)
    with pytest.raises(http.Unreachable):
        http.send(lambda: http.Session().get(url))


def test_no_password_of_this_computer_goes_to_a_service(site, tmp_path, monkeypatch):
    url, _, seen = site
    (tmp_path / "netrc").write_text("default login operator password made-up-password\n")
    monkeypatch.setenv("NETRC", str(tmp_path / "netrc"))
    http.Session().get(url, headers={"Authorization": "Bearer made-up"})
    assert seen[0]["Authorization"] == "Bearer made-up" and seen[0]["Accept-Encoding"] == "identity"


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_hubspot_does_not_follow_a_redirect(site, status, monkeypatch):
    """Neither a question nor a write. And a write that is answered this way did not work."""
    from dexraflow.crm.hubspot import HubSpotCRM, HubSpotError
    url, says, seen = site
    says.update(status=status, headers={"Location": url + "/elsewhere"})
    s = http.Session()
    real = s.request
    s.request = lambda method, u, **kw: real(method, url + "/x", **kw)
    monkeypatch.setattr(http.time, "sleep", lambda n: None)
    crm = HubSpotCRM("made-up-key", "4242", allowed_writes={"4242"}, session=s)
    for method, path in (("GET", "/crm/v3/objects/contacts/1"), ("PATCH", "/crm/v3/objects/contacts/1")):
        seen.clear()
        with pytest.raises(HubSpotError, match="redirect"):
            crm._call(method, path, json={} if method == "PATCH" else None)
        assert len(seen) <= 4 and (method == "GET" or len(seen) == 1)


def test_the_team_of_a_lemlist_or_slack_key_is_compared(monkeypatch):
    from dexraflow.recovery.destinations import DestinationError
    from dexraflow.recovery.lemlist import LemlistCampaigns
    from dexraflow.recovery.slack import SlackChannels
    asked = []

    class S:
        headers = {}

        def request(self, method, url, **kw):
            asked.append(url)
            body = {"_id": "tea_PRODUCTION", "name": "x"} if "lemlist" in url else {"ok": True, "team_id": "TPRODUCTION", "user_id": "U1", "bot_id": "B1"}
            return type("R", (), {"status_code": 200, "json": lambda s: body, "headers": {}, "content": b"{}", "text": "{}"})()
        get = lambda self, url, **kw: self.request("GET", url, **kw)      # noqa: E731
        post = lambda self, url, **kw: self.request("POST", url, **kw)    # noqa: E731
    for made in (LemlistCampaigns("made-up-key-of-another-team", set(), read_only=True, session=S(), team="tea_TEST"), SlackChannels("xoxb-made-up", set(), read_only=True, session=S(), team="TTEST")):
        for _ in range(2):
            asked.clear()
            with pytest.raises(DestinationError):
                made.check_account()
            assert len(asked) == 1                                         # and nothing else is asked with this key


# ------------------------------------------------------------ people, keys and logins
def test_a_key_can_do_no_more_than_its_person(w):
    c = w.ready()
    c.gtm.batch(2, fails=(2,))
    key = w.admin.add_key(c.tenant, c.operator.id, "a program", ["viewer", "operator", "events"])
    ask = {"policy": c.policy, "execution": "7001"}
    assert w.call(key, "POST", "/v1/recovery/inspect", ask).status_code == 202
    w.admin.set_roles(c.tenant, c.operator.id, ["viewer"])
    assert w.call(key, "POST", "/v1/recovery/inspect", ask).status_code == 403 and w.call(key, "GET", "/v1/me").status_code == 200
    assert "events" in w.call(key, "GET", "/v1/me").json()["roles"]


def test_whoever_stops_being_an_approver_has_approved_nothing(w):
    c, target = batch(w, 2)
    c.approver.approve(target)
    with pytest.raises(DexraflowError):
        w.admin.set_roles(c.tenant, c.approver.id, ["viewer"])             # not without the journal
    w.admin.set_roles(c.tenant, c.approver.id, ["viewer"], w.settings.journal)
    c.apply(target)
    assert not c.gtm.hubspot.writes


def test_a_person_who_was_turned_off_can_come_back_and_still_not_approve_their_own_plan(w):
    c = w.ready()
    c.gtm.batch(2, fails=(2,))
    w.work()                                                                # what the first look plans, nobody asked for
    c.gtm.batch(2, fails=(1,), eid="7002", started=c.gtm.now - timedelta(minutes=30))
    w.admin.four_eyes(c.tenant, True)
    both = Person(w, c.tenant, "Pat Pretend", ("viewer", "operator", "approver"))
    target = c.job(both, "/v1/recovery/plans", {"policy": c.policy, "execution": "7002"})["result"]["approve_with"]
    w.admin.turn_off(c.tenant, both.id, w.settings.journal)
    assert both.call("GET", "/v1/me").status_code == 401
    c.gtm.now += timedelta(minutes=5)
    again = Person(w, c.tenant, "Pat Pretend", ("viewer", "operator", "approver"))
    assert again.id != both.id and again.call("GET", "/v1/me").status_code == 200
    r = again.approve(target)
    assert r.status_code == 409 and r.json()["reason"] == "own_plan", r.text


class Service:
    """The login service, and how often it was asked."""

    def __init__(self, *kids):
        self.kids, self.asked, self.down = list(kids), 0, False

    def __call__(self):
        self.asked += 1
        if self.down:
            raise requests.ConnectionError("down")
        return {k: LOGIN_KEY.public_key() for k in self.kids}


def signed(kid):
    import jwt
    now = int(time.time())
    return jwt.encode({"iss": "https://login.example.com", "aud": "dexraflow", "sub": "sam", "iat": now, "exp": now + 600}, LOGIN_KEY, algorithm="RS256", headers={"kid": kid})


@pytest.fixture
def logins(monkeypatch):
    service, clock = Service("one"), [1000.0]
    out = auth.Logins("https://login.example.com", "dexraflow")
    monkeypatch.setattr(out, "_fetch", service)
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])
    return out, service, clock


def test_strangers_cannot_make_the_api_ask_the_login_service_again_and_again(logins):
    out, service, clock = logins
    assert out.subject(signed("one")) == "sam"
    for i in range(50):
        with pytest.raises(auth.NotSignedIn):
            out.subject(signed(f"made-up-{i}"))
    assert service.asked <= 2 and out.subject(signed("one")) == "sam"


def test_a_key_that_the_login_service_took_back_counts_no_more(logins):
    out, service, clock = logins
    out.subject(signed("one"))
    service.kids = ["two"]
    clock[0] += auth.KEYS_FRESH + 1
    with pytest.raises(auth.NotSignedIn):
        out.subject(signed("one"))
    assert out.subject(signed("two")) == "sam"


def test_when_the_login_service_is_down_nobody_is_told_that_they_are_not_signed_in(logins):
    out, service, clock = logins
    service.down = True
    with pytest.raises(DexraflowError) as e:
        out.subject(signed("one"))
    assert e.value.code == "DX502"
    service.down = False
    clock[0] += auth.KEYS_AGAIN + 1
    assert out.subject(signed("one")) == "sam"
    service.down = True
    clock[0] += auth.KEYS_FRESH + 1
    assert out.subject(signed("one")) == "sam"                              # for a while with what is known
    clock[0] += auth.KEYS_LAST + 1
    with pytest.raises(DexraflowError):
        out.subject(signed("one"))


# ------------------------------------------------------------ requests that are sent wrongly
@pytest.mark.parametrize("address", ["https://[::1", "https://n8n.example.com:99999", "n8n.example.com", "ftp://n8n.example.com", "https://"])
def test_a_wrong_address_is_the_mistake_of_whoever_sent_it(w, address):
    c = w.ready()
    r = c.admin.call("POST", "/v1/connections", {"service": "n8n", "address": address, "key": "made-up-n8n-key-1"})
    assert 400 <= r.status_code < 500 and "N8N_API_URL" not in r.text, r.text


def test_an_empty_key_does_not_replace_the_one_that_works(w):
    c = w.ready()
    assert 400 <= c.admin.call("POST", "/v1/connections", {"service": "hubspot", "address": str(4242000 + c.tenant), "key": " " * 20}).status_code < 500
    c.gtm.batch(2, fails=(2,))
    assert c.planned()


def test_the_same_connection_sent_twice_at_once_is_no_conflict(w):
    c = w.ready()
    for _ in range(5):
        c.admin.call("DELETE", "/v1/connections/hubspot")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            sent = [pool.submit(c.admin.call, "POST", "/v1/connections", {"service": "hubspot", "address": str(4242000 + c.tenant), "key": f"made-up-hubspot-key-{c.tenant}"}) for _ in range(2)]
            assert [x.result().status_code for x in sent] == [201, 201]


def test_a_rejection_needs_a_good_idempotency_key_before_it_does_anything(w):
    c, target = batch(w, 2)
    c.approver.approve(target)
    w.pg.sql("update recovery_plans set status = 'applying' where id = (select min(id) from recovery_plans)")
    noted = w.journal.read_text()
    for key in (None, "a b", "x" * 9000):
        r = c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "stop"}, idempotency_key=key)
        assert r.status_code == 400, r.text
    assert w.journal.read_text() == noted and len(c.approvals()) == 1
    first, again = (c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "stop"}, idempotency_key="the-same-word") for _ in range(2))
    assert first.status_code == again.status_code == 202 and first.json()["id"] == again.json()["id"]


@pytest.mark.parametrize("more", [{"minutes": 60}, {"at": timedelta(minutes=30)}, {"at": timedelta(minutes=-60)}], ids=["too long", "a clock that is ahead", "a clock that is behind"])
def test_an_approval_that_the_worker_would_refuse_is_refused_at_once(w, more):
    c, target = batch(w, 2)
    if "at" in more:
        more = {"at": w.now() + more["at"]}
    r = c.approver.approve(target, **more)
    assert r.status_code == 409 and not c.approvals(), r.text
    assert c.approver.approve(target).status_code == 200


def test_the_list_of_plans_comes_in_pages(w):
    c, _ = batch(w, 5)
    seen, before = [], None
    while True:
        page = c.operator.call("GET", "/v1/recovery/plans?limit=2" + (f"&before={before}" if before else "")).json()
        assert len(page["plans"]) <= 2
        seen += [p["id"] for p in page["plans"]]
        before = page["next"]
        if not before:
            break
    assert len(seen) == len(set(seen)) == 5


# ------------------------------------------------------------ the operator's commands
def test_two_changes_of_the_list_of_approvers_at_the_same_time_are_both_kept(w):
    c = w.ready()
    pub = c.approver.key.with_suffix(".key.pub").read_text()
    for n in range(100, 110):
        A.set_approver(w.approvers, 7, n, pub)
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: A.set_approver(w.approvers, 7, n, None if n < 110 else pub), range(100, 120)))
    assert set(json.loads(w.approvers.read_text())["7"]) == {f"p{n}" for n in range(110, 120)}


def test_who_may_read_the_list_of_approvers_stays_as_it_was(w):
    c = w.ready()
    w.approvers.chmod(0o640)
    A.set_approver(w.approvers, c.tenant, c.approver.id, None)
    assert stat.S_IMODE(w.approvers.stat().st_mode) == 0o640


def test_init_does_not_put_keys_where_others_can_read(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "open"
    folder.mkdir()
    folder.chmod(0o755)
    monkeypatch.setenv("DEXRAFLOW_OWNER_DSN", "postgresql://nobody@127.0.0.1:1/none")
    monkeypatch.setenv("DEXRAFLOW_STAFF", "Kim Keeper")
    assert A.main(["init", str(folder)]) == 2 and not list(folder.iterdir()) and "chmod 700" in capsys.readouterr().err


@pytest.mark.parametrize("dsn", ["postgresql://owner:made-up@pass-word@127.0.0.1:1/x", "postgresql://owner:made-up/pass-word@127.0.0.1:1/x", "host=127.0.0.1 port=1 password=made-up pass-word"])
def test_a_mistyped_database_address_shows_no_password(dsn, monkeypatch, capsys, tmp_path):
    (tmp_path / "journal").write_text('{"at": "2026-12-01T00:00:00+00:00", "tenant": 0, "what": "server"}\n')
    for name, value in (("OWNER_DSN", dsn), ("STAFF", "Kim Keeper"), ("JOURNAL", str(tmp_path / "journal"))):
        monkeypatch.setenv(f"DEXRAFLOW_{name}", value)
    assert A.main(["customer", "Made up"]) == 2
    said = "".join(capsys.readouterr())
    assert "pass-word" not in said and "made-up" not in said and "database" in said, said


def test_a_list_of_test_accounts_is_never_ignored(monkeypatch):
    from dexraflow.server import run
    monkeypatch.setenv("DEXRAFLOW_TEST_ACCOUNTS", "hubspot:4242")
    monkeypatch.delenv("DEXRAFLOW_ENVIRONMENT", raising=False)
    for said in ("", "local"):                  # "local" is what `init` stores on a server for one computer
        monkeypatch.setenv("DEXRAFLOW_ENVIRONMENT", said)
        assert run._only(True) == {"hubspot:4242"}
        with pytest.raises(DexraflowError):
            run._only(False)


def test_the_log_holds_no_address_of_a_lead(monkeypatch):
    """urllib3 writes a header that it cannot read into the log, as it came."""
    import logging

    from dexraflow.server import run
    monkeypatch.setattr(logging.getLogger("dexraflow"), "propagate", True)       # a test of the command line may have run before, and that one writes to a file alone
    root, out = logging.getLogger(), io.StringIO()
    monkeypatch.setattr(logging.getLogger("dexraflow"), "propagate", True)       # the command line switches that off, for as long as a process lives
    handlers, level, was = root.handlers[:], root.level, {n: logging.getLogger(n).level for n in ("urllib3", "requests")}
    try:
        root.handlers = [logging.StreamHandler(out)]
        run._logs()
        for h in root.handlers:
            h.stream = out
        logging.getLogger("urllib3.connection").warning("Failed to parse headers (url=https://x/?email=lead1@example.com): unparsed data: 'lead1@example.com'")
        logging.getLogger("dexraflow.server").warning("about lead1@example.com")
    finally:
        root.handlers, root.level = handlers, level
        for n, v in was.items():
            logging.getLogger(n).setLevel(v)
    assert "lead1@example.com" not in out.getvalue() and "about" in out.getvalue()


# ---------------------------------------------------------------- stale workers
def before_the_note(monkeypatch, what):
    """Do `what` after the last check of the approval, right before the journal is told that it is used."""
    real, seen = Approvals.used, []

    def used(self, plan_id):
        if not seen:
            seen.append(plan_id)
            what(plan_id)
        return real(self, plan_id)
    monkeypatch.setattr(Approvals, "used", used)
    return seen


@pytest.mark.parametrize("seconds", [21, 45, 60 * 40])
def test_nothing_is_sent_long_after_the_last_look(w, monkeypatch, seconds):
    """A computer that slept, or a disk that needed very long, in the moment before the request."""
    c, target = batch(w, 1)
    c.approver.approve(target)

    def sleep(plan_id):
        c.gtm.now += timedelta(seconds=seconds)
    assert before_the_note(monkeypatch, sleep) == []
    c.apply(target)
    assert not c.gtm.hubspot.writes
    rows = w.pg.sql("select result from recovery_attempts")
    (status, why), = w.pg.sql("select status, result from recovery_plans")
    if seconds > 1800:                                                           # by then the approval itself is over, so it is not even noted as used
        assert not rows and status == "failed" and "it is over" in why
    else:
        assert [r[0] for r in rows] == ["not_applied"] and status == "failed" and "too much time" in why


def test_a_short_wait_before_the_request_is_no_problem(w, monkeypatch):
    c, target = batch(w, 1)
    c.approver.approve(target)

    def sleep(plan_id):
        c.gtm.now += timedelta(seconds=3)
    before_the_note(monkeypatch, sleep)
    c.apply(target)
    assert contacts(c) and w.pg.sql("select status from recovery_plans") == [("recovered",)]


def test_a_cancellation_after_the_last_check_still_counts(w, monkeypatch):
    c, target = batch(w, 2)
    c.approver.approve(target)
    before_the_note(monkeypatch, lambda plan_id: c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "no"}))
    c.apply(target)
    assert not c.gtm.hubspot.writes and '"sent"' not in w.journal.read_text()


def test_an_approver_who_is_removed_after_the_last_check_still_counts(w, monkeypatch):
    c, target = batch(w, 2)
    c.approver.approve(target)
    before_the_note(monkeypatch, lambda plan_id: Journal(w.journal, lambda: w.now()).add("approver_removed", c.tenant, person=f"p{c.approver.id}"))
    c.apply(target)
    assert not c.gtm.hubspot.writes


def test_whoever_hangs_with_the_journal_stops_nobody_for_long(w, monkeypatch):
    import fcntl

    from dexraflow.server import approvals as P
    monkeypatch.setattr(P, "LOCK_WAIT", 0.3)
    c, target = batch(w, 2)
    c.approver.approve(target)
    other = w.ready("Another customer")
    with open(w.journal, "rb") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        began = time.monotonic()
        c.apply(target)
        r = c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "no"})
        assert r.status_code == 503 and time.monotonic() - began < 6
        assert not c.gtm.hubspot.writes
        assert other.job(other.operator, "/v1/recovery/plans", {"policy": other.policy, "execution": "1"})["status"] == "failed"      # it was looked at
    assert len(c.approvals()) == 2                       # nothing was sent, so the approval stands
    c.apply(target)
    assert contacts(c)


def test_a_journal_that_can_be_read_but_not_written_costs_no_approval(w, monkeypatch):
    c, target = batch(w, 2)
    c.approver.approve(target)
    real = os.open
    monkeypatch.setattr(os, "open", lambda path, flags, *a, **kw: (_ for _ in ()).throw(PermissionError("no")) if str(path) == str(w.journal) and flags & os.O_RDWR else real(path, flags, *a, **kw))
    c.apply(target)
    monkeypatch.undo()
    assert not c.gtm.hubspot.writes and len(c.approvals()) == 2
    c.apply(target)
    assert contacts(c)


def test_a_customer_has_one_look_at_a_time(w):
    from dexraflow.server.jobs import next_jobs
    c = w.ready()
    w.work()
    w.pg.sql("update jobs set status = 'queued', not_before = clock_timestamp()")
    one, = w.pg.sql("select id from jobs where kind = 'detect'")
    w.pg.sql("insert into jobs (kind, request, idempotency_key, request_digest, tenant) values ('detect', '{}', 'look 99', '', %s)" % c.tenant)
    from dexraflow.server.jobs import Jobs
    jobs = Jobs(w.pg.connect(c.tenant, "worker"))
    assert jobs.take(one[0], "a worker") == 1 or jobs.get(one[0])["status"] == "running"
    other = next(i for i, in w.pg.sql("select id from jobs where idempotency_key = 'look 99'"))
    assert next_jobs(w.pg.worker, w.pg.schema) == [] and jobs.take(other, "another worker") is None
    jobs.close()


def test_a_customer_whose_row_is_locked_holds_up_nobody_else(w, monkeypatch):
    a, b = w.ready("Made-up A"), w.ready("Made-up B")
    w.work()
    real, tried = W.do, []

    def do(setup, tenant, job):
        tried.append(tenant)
        return False if tenant == a.tenant else real(setup, tenant, job)
    monkeypatch.setattr(W, "do", do)
    w.pg.sql("update jobs set renewed_at = null, not_before = clock_timestamp()")
    assert w.work() == 1 and tried.count(a.tenant) <= 2 and b.tenant in tried


@pytest.mark.parametrize("later", [False, True])
def test_a_database_that_does_not_answer_holds_a_worker_only_for_a_while(w, monkeypatch, later):
    """Something in front of the database takes the connection, or also the login, and is silent after that."""
    import socket

    from dexraflow.server import db
    monkeypatch.setattr(db, "STATEMENT_SECONDS", -13)    # it waits for 2 seconds
    real = db.open_to(w.pg.worker).get_dsn_parameters()
    quiet, ends, kept = threading.Event(), threading.Event(), []
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()

    def pump(a, b, down):
        while not ends.is_set():
            try:
                data = a.recv(65536)
            except OSError:
                return
            if not data:
                return
            if not (down and quiet.is_set()):
                b.sendall(data)

    def serve():
        while not ends.is_set():
            try:
                near, _ = s.accept()
            except OSError:
                return
            kept.append(near)
            if later:
                host = real.get("host", "")
                far = socket.socket(socket.AF_UNIX) if host.startswith("/") else socket.create_connection((host, int(real["port"])))
                if host.startswith("/"):
                    far.connect(f"{host}/.s.PGSQL.{real['port']}")
                kept.append(far)
                threading.Thread(target=pump, args=(near, far, False), daemon=True).start()
                threading.Thread(target=pump, args=(far, near, True), daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    try:
        through = psycopg2.extensions.make_dsn(w.pg.worker, host="127.0.0.1", port=s.getsockname()[1], sslmode="disable", gssencmode="disable")
        began = time.monotonic()
        with pytest.raises(psycopg2.OperationalError):
            c = db.open_to(through)
            assert later                                 # the login went through
            quiet.set()
            with c.cursor() as q:
                q.execute("select 1")
        assert time.monotonic() - began < 12
    finally:
        ends.set()
        for x in (s, *kept):
            x.close()


# ------------------------------------------------------------ the second attack: the moments between two notes
def as_api(w, c, sql, args=()):
    """What somebody can do who has the login of the API to the database."""
    conn = w.pg.connect(c.tenant, "api")()
    conn.begin(wait=False)
    conn.execute(sql, args)
    conn.execute("commit")
    conn.close()


@pytest.mark.parametrize("changed", [True, False])
def test_the_signed_end_counts_also_when_the_database_names_a_later_one(w, monkeypatch, changed):
    c, target = batch(w, 1)
    c.approver.approve(target, minutes=1)
    if changed:
        as_api(w, c, "update recovery_plans set approval = jsonb_set(approval::jsonb, '{expires_at}', '\"2099-01-01T00:00:00+00:00\"')::text")
    c.gtm.now += timedelta(seconds=59)

    def slow(plan_id):
        c.gtm.now += timedelta(seconds=19)
    before_the_note(monkeypatch, slow)
    c.apply(target)
    assert not c.gtm.hubspot.writes


def test_the_signed_end_counts_in_the_last_moment(w, monkeypatch):
    """The row is changed after the check. Then the note is made in time, and the end comes while the attempt is noted."""
    c, target = batch(w, 1)
    c.approver.approve(target, minutes=1)
    c.gtm.now += timedelta(seconds=50)
    real = PostgresLedger.start_attempt

    def slow(self, *a):
        c.gtm.now += timedelta(seconds=15)
        return real(self, *a)
    monkeypatch.setattr(PostgresLedger, "start_attempt", slow)
    later = Approvals.genuine

    ends = c.ledger().plans()[0]["approval"]["expires_at"]

    def genuine(self, plan):
        plan["approval"]["expires_at"] = ends
        why = later(self, plan)
        plan["approval"]["expires_at"] = "2099-01-01T00:00:00+00:00"
        return why
    monkeypatch.setattr(Approvals, "genuine", genuine)
    c.apply(target)
    assert not c.gtm.hubspot.writes and [r[0] for r in w.pg.sql("select result from recovery_attempts")] == ["not_applied"]


def test_a_cancelled_batch_covers_a_plan_that_the_database_hides_in_that_moment(w):
    c, target = batch(w, 2)
    one = c.approver.call("GET", f"/v1/recovery/batches/{target}").json()["waiting"][0]
    assert c.approver.approve(one).status_code == 200
    (was,), = w.pg.sql("select data from recovery_batches")
    less = json.loads(was)
    less["plans"] = [n for n in less["plans"] if f"RP-{n}" != one]
    w.pg.sql("update recovery_batches set data = %s", (json.dumps(less),))
    r = c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "stop all"})
    assert r.status_code == 409 and r.json()["reason"] == "batch_not_confirmed"          # it was shown less than the journal knows of
    w.pg.sql("update recovery_batches set data = %s", (was,))
    j = c.apply(one)
    assert not c.gtm.hubspot.writes and "its batch was cancelled" in json.dumps(j), j


def test_the_number_of_a_cancelled_batch_can_come_back_for_other_plans(w):
    """After the database was restored. The cancellation was about the plans of then."""
    c, target = batch(w, 2)
    plans = c.ledger().plans()
    c.world.settings.journal.add("cancelled", c.tenant, target="RB-7", by="Sam")
    mine = Approvals(w.approvers, w.setup.journal, c.tenant, "a run", w.now, w.identity)
    mine.batch("RB-7", plans)
    c.approver.approve(target)
    assert not mine.genuine(c.ledger().plans()[0])
    c.world.settings.journal.add("cancelled", c.tenant, target="RB-7", by="Sam")
    assert mine.genuine(c.ledger().plans()[0]) == "its batch was cancelled"


def test_a_batch_is_noted_once_also_when_its_worker_ended_before_the_note(w, monkeypatch):
    c = w.ready()
    c.gtm.batch(2, fails=(1, 2))
    real = Approvals.batch
    monkeypatch.setattr(Approvals, "batch", lambda *a: (_ for _ in ()).throw(RuntimeError("the computer failed")))
    w.work()
    assert not Journal(w.journal).tenants()
    monkeypatch.setattr(Approvals, "batch", real)
    for _ in range(3):
        c.gtm.now += timedelta(minutes=16)
        w.pg.sql("update jobs set not_before = clock_timestamp() where kind = 'detect'")
        w.work()
    notes = Journal(w.journal).entries(c.tenant)
    assert [(e["what"], e["target"], len(e["plans"])) for e in notes] == [("batch", "RB-1", 2)] and "example.com" not in w.journal.read_text()


@pytest.mark.parametrize("last", [True, False])
def test_an_approver_who_is_taken_off_the_list_after_the_check_does_not_count(w, monkeypatch, last):
    c, target = batch(w, 1)
    c.approver.approve(target)

    def remove(*a):
        set_approver(w.approvers, c.tenant, c.approver.id, None)
    if last:                                                                     # even later: the approval is noted as used
        real = PostgresLedger.start_attempt
        monkeypatch.setattr(PostgresLedger, "start_attempt", lambda self, *a: (remove(), real(self, *a))[1])
    else:
        before_the_note(monkeypatch, remove)
    c.apply(target)
    assert not c.gtm.hubspot.writes and "taken off the worker's list" in w.pg.sql("select result from recovery_plans")[0][0]


def test_a_cancellation_while_a_slow_database_notes_the_attempt(w, monkeypatch):
    c, target = batch(w, 1)
    c.approver.approve(target)
    real, said = PostgresLedger.start_attempt, []

    def slow(self, *a):
        if not said:
            part = "plans" if target.startswith("RP") else "batches"
            said.append(c.approver.call("POST", f"/v1/recovery/{part}/{target}/reject", {"why": "no"}).status_code)
            c.gtm.now += timedelta(seconds=18)
        return real(self, *a)
    monkeypatch.setattr(PostgresLedger, "start_attempt", slow)
    c.apply(target)
    assert said == [202] and not c.gtm.hubspot.writes
    assert [r[0] for r in w.pg.sql("select result from recovery_attempts")] == ["not_applied"]


def test_when_the_journal_cannot_be_read_in_the_last_moment_nothing_is_sent(w, monkeypatch):
    c, target = batch(w, 1)
    c.approver.approve(target)
    real = PostgresLedger.start_attempt
    monkeypatch.setattr(PostgresLedger, "start_attempt", lambda self, *a: (w.journal.rename(w.journal.with_name("away")), real(self, *a))[1])
    c.apply(target)
    assert not c.gtm.hubspot.writes and [r[0] for r in w.pg.sql("select result from recovery_attempts")] == ["not_applied"]


def test_nobody_gets_around_four_eyes_with_a_row_in_the_history(w):
    c = w.ready()
    w.work()
    c.gtm.batch(1, fails=(1,))
    w.admin.four_eyes(c.tenant, True)
    both = Person(w, c.tenant, "Pat Pretend", ("viewer", "operator", "approver"))
    as_api(w, c, "insert into recovery_events (at, plan_id, op_key, event, detail) values (?,1001,null,'plan_created',?)", (w.now().isoformat(), json.dumps({"by": "Dexraflow"})))      # also before there is a plan
    target = c.job(both, "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"})["result"]["approve_with"]
    as_api(w, c, "insert into recovery_events (at, plan_id, op_key, event, detail) values (?,1001,null,'plan_created',?)", (w.now().isoformat(), json.dumps({"by": "Dexraflow"})))
    assert both.approve(target).json()["reason"] == "own_plan"


def test_a_journal_that_was_put_back_and_grew_again_is_noticed(w):
    c, target = batch(w, 1)
    c.approver.approve(target)
    for i in range(3):
        w.settings.journal.add("sent", c.tenant, plan="%064x" % i, target=f"RP-{i + 100}", run="another")
    old, plan = w.journal.read_bytes(), c.ledger().plans()[0]
    mine = Approvals(w.approvers, Journal(w.journal, w.now), c.tenant, "a run", w.now, w.identity)
    assert not mine.genuine(plan)
    w.journal.write_bytes(old.splitlines(True)[0])
    while w.journal.stat().st_size < len(old):
        Journal(w.journal, w.now).add("cancelled", c.tenant, target=f"RP-{plan['id']}", plan="of now", by="Sam")
    with pytest.raises(DexraflowError, match="not the one that was read before"):
        mine.genuine(plan)


def test_a_note_does_not_go_into_a_journal_that_was_replaced_in_that_moment(w, monkeypatch):
    import fcntl
    import shutil
    c, target = batch(w, 1)
    held, got = open(w.journal, "rb"), []
    fcntl.flock(held, fcntl.LOCK_EX)
    part = "plans" if target.startswith("RP") else "batches"
    t = threading.Thread(target=lambda: got.append(c.approver.call("POST", f"/v1/recovery/{part}/{target}/reject", {"why": "no"}).status_code))
    t.start()
    time.sleep(0.5)
    shutil.copy(w.journal, w.journal.with_name("new"))
    w.journal.with_name("new").replace(w.journal)
    held.close()
    t.join()
    assert got == [503] and "cancelled" not in w.journal.read_text() and {p["status"] for p in c.ledger().plans()} == {"awaiting_approval"}


def test_the_look_tells_how_many_never_got_to_the_list(w):
    c = w.ready(edit=("lead: Split leads", "lead: Score lead"))
    refused_in_front(c.gtm)
    w.work()
    look = c.operator.call("GET", "/v1/policies").json()["policies"][0]["last_look"]
    assert look["refused_before_the_list"] == [{"execution": "7001", "step": "Enrich", "items": 1}] and "example.com" not in json.dumps(look)
    w.pg.sql("update jobs set not_before = clock_timestamp() where kind = 'detect'")
    w.work()                                                                     # and again, for as long as it is listed
    assert c.operator.call("GET", "/v1/policies").json()["policies"][0]["last_look"]["refused_before_the_list"]


def test_the_approver_sees_for_which_customer_they_sign(w):
    c, target = batch(w, 1)
    said = []
    remote.approve(target, str(c.approver.key), out=said.append, ask=lambda q: "no", client=person(w, c.approver), now=w.now)
    assert f"for customer {c.tenant}, as approver p{c.approver.id}" in "\n".join(said)


@pytest.mark.parametrize("says", [{}, {"customer": 99}, {"person": "p99"}])
def test_a_server_that_names_another_customer_than_at_the_login_gets_no_signature(w, monkeypatch, says):
    c, target = batch(w, 1)
    client, said = person(w, c.approver), []
    monkeypatch.setattr(remote, "saved", lambda: {"server": "https://dexraflow.test", "token": "made-up", "customer": c.tenant, "person": f"p{c.approver.id}"})
    monkeypatch.setattr(remote, "Dexraflow", lambda *a, **kw: client)
    me = client.me()
    monkeypatch.setattr(client, "me", lambda: {**me, **says})
    ask = lambda q: target             # noqa: E731
    if not says:
        assert remote.approve(target, str(c.approver.key), out=said.append, ask=ask, now=w.now) == 0
        return
    with pytest.raises(DexraflowError, match="another customer or approver"):
        remote.approve(target, str(c.approver.key), out=said.append, ask=ask, now=w.now)
    assert not said and not c.approvals()


# ------------------------------------------------------------ the third attack
def as_worker(w, c, sql, args=()):
    conn = w.pg.connect(c.tenant, "worker")()
    conn.begin(wait=False)
    conn.execute(sql, args)
    conn.execute("commit")
    conn.close()


def without(w, c, one, number="id"):
    """The batch's row without this plan. Returns what it was."""
    (was,), = w.pg.sql("select data from recovery_batches")
    less = json.loads(was)
    as_worker(w, c, "update recovery_batches set data=?", (json.dumps({**less, "plans": [n for n in less["plans"] if f"RP-{n}" != one]}),))
    return was


def test_a_batch_under_another_number_is_not_told_to_be_cancelled(w):
    """Whoever has the worker's login to the database gives it another number, so that its cancellation is noted for a batch that the journal does not know."""
    c, _ = batch(w, 2)
    as_worker(w, c, "update recovery_batches set id=7 where id=1")
    one = c.approver.call("GET", "/v1/recovery/batches/RB-7").json()["waiting"][0]
    assert c.approver.approve(one).status_code == 200
    without(w, c, one)
    r = c.approver.call("POST", "/v1/recovery/batches/RB-7/reject", {"why": "stop all"})
    assert r.status_code == 409 and r.json()["reason"] == "batch_not_confirmed"


def test_a_plan_that_was_changed_while_its_batch_was_noted_does_not_get_away(w, monkeypatch):
    c, was = w.ready(), {}
    c.gtm.batch(2, fails=(1, 2))
    add = PostgresLedger.add_batch

    def between(self, data):
        pid = data["plans"][0]
        if not was:
            (was[pid],), = w.pg.sql("select data from recovery_plans where id=%s", (pid,))
            as_worker(w, c, "update recovery_plans set data=? where id=?", (json.dumps({**json.loads(was[pid]), "x": 1}), pid))
        return add(self, data)
    monkeypatch.setattr(PostgresLedger, "add_batch", between)
    target = c.planned()
    (pid, row), = was.items()
    as_worker(w, c, "update recovery_plans set data=? where id=?", (row, pid))
    assert c.approver.approve(f"RP-{pid}").status_code == 200
    before = without(w, c, f"RP-{pid}")
    said = c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "stop all"})
    assert said.status_code == 409 and said.json()["reason"] == "batch_not_confirmed"
    as_worker(w, c, "update recovery_batches set data=?", (before,))
    c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "stop all"})       # shown whole again
    r = c.operator.call("POST", f"/v1/recovery/plans/RP-{pid}/apply")
    w.work()
    assert r.status_code == 409 and r.json()["reason"] == "not_approved" and not c.gtm.hubspot.writes


def test_an_ordinary_batch_is_confirmed_when_it_is_cancelled(w):
    c, target = batch(w, 3)
    c.approver.approve(target)
    assert c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "no"}).status_code == 200


@pytest.mark.parametrize("deduplicated", [True, False])
def test_a_plan_that_stands_twice_in_its_batch_is_done_once(w, monkeypatch, deduplicated):
    """The row of the batch names it twice, and while the next lead is written everything about it is set back. A person has removed its task."""
    from dexraflow.recovery import batch as B
    c = w.ready()
    c.gtm.batch(2, fails=(1, 2), at="Create follow-up task", goes_on=True)
    target = c.planned()
    c.approver.approve(target)
    a, b = sorted(p["id"] for p in c.ledger().plans())
    (row,), = w.pg.sql("select data from recovery_batches")
    as_worker(w, c, "update recovery_batches set data=?", (json.dumps({**json.loads(row), "plans": [a, b, a]}),))
    if not deduplicated:                                                         # then the approval itself has to stop it
        monkeypatch.setattr(B, "dict", type("Every", (), {"fromkeys": staticmethod(list)}), raising=False)
        monkeypatch.setattr(B.Batches, "_turn", staticmethod(lambda p: 0))
    ops, h, done = w.pg.sql("select key, verification_state, data from recovery_operations"), c.gtm.hubspot, []
    ask = h.answer

    def answer(method, path, kw):
        out = ask(method, path, kw)
        if method == "POST" and path.endswith("/objects/tasks") and kw["json"]["associations"][0]["to"]["id"] == "1002" and not done:
            done.append(1)
            as_worker(w, c, "update recovery_plans set status='approved', result=null where id=?", (a,))
            as_worker(w, c, "update recovery_attempts set op_key='x', result='not_applied' where plan_id=?", (a,))
            for k, v, d in ops:
                as_worker(w, c, "update recovery_operations set recovery_state='APPROVED', verification_state=?, data=? where key=?", (v, d, k))
            for t in [k for k, t in h.tasks.items() if t["contact"] == "1001"]:
                h.tasks.pop(t)
        return out
    h.answer = answer
    c.apply(target)
    assert done and len([1 for m, p in h.writes if m == "POST" and p.endswith("/objects/tasks")]) == 2


@pytest.mark.parametrize("how", ["cancelled", "no journal", "slow"])
def test_what_was_never_sent_does_not_use_up_the_attempts(w, monkeypatch, how):
    c = w.ready(edit=("  max_attempts: 2\n", "  max_attempts: 1\n"))
    c.gtm.batch(1, fails=(1,))
    target, real, said = c.planned(), PostgresLedger.start_attempt, []
    c.approver.approve(target)

    def slow(self, *a):
        n = real(self, *a)
        if not said:
            said.append(how)
            if how == "cancelled":
                part = "plans" if target.startswith("RP") else "batches"
                c.approver.call("POST", f"/v1/recovery/{part}/{target}/reject", {"why": "wait"})
            elif how == "slow":
                c.gtm.now += timedelta(seconds=21)
            else:
                w.journal.rename(w.journal.with_name("away"))
        return n
    monkeypatch.setattr(PostgresLedger, "start_attempt", slow)
    c.apply(target)
    if how == "no journal":
        w.journal.with_name("away").rename(w.journal)
    assert not c.gtm.hubspot.writes and w.pg.sql("select result, reference from recovery_attempts") == [("not_applied", "no request")]
    c.gtm.now += timedelta(minutes=30)
    again = c.job(c.operator, "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"})["result"]["approve_with"]
    assert c.approver.approve(again).status_code == 200
    c.apply(again)
    assert c.gtm.hubspot.writes and "recovered" in {p["status"] for p in c.ledger().plans()}


@pytest.mark.parametrize("who", ["the api", "a worker that has read it"])
def test_nobody_writes_into_a_journal_that_was_put_back(w, who):
    c, target = batch(w, 1)
    c.approver.approve(target)
    journal = w.settings.journal if who == "the api" else w.setup.journal
    journal.add("sent", c.tenant, plan="1" * 64, target="RP-1", run="z")
    old = w.journal.read_bytes()
    journal.add("sent", c.tenant, plan="2" * 64, target="RP-2", run="z")
    w.journal.with_name("old").write_bytes(old)
    w.journal.with_name("old").replace(w.journal)
    with pytest.raises(DexraflowError, match="not the one that was read before"):
        journal.add("cancelled", c.tenant, target=target)
    assert w.journal.read_bytes() == old


@pytest.mark.parametrize("name", ["Sam {Ops} Sample", "}", "Sam \\} \"}\" Sample}"])
def test_a_line_that_was_cut_off_at_any_place_stops_nobody(w, name):
    c, target = batch(w, 1)
    before = w.journal.read_bytes()
    w.settings.journal.add("cancelled", c.tenant, target="RP-1", plan="x", by=name)
    full = w.journal.read_bytes()
    assert json.loads(full.splitlines()[-1])["by"] == name
    for end in range(len(before) + 1, len(full)):                                # the computer failed here
        w.journal.write_bytes(full[:end])
        mine = Journal(w.journal, w.now)
        mine.add("cancelled", c.tenant, target="RP-2", plan="y", by="x")
        assert [e["target"] for e in mine.entries(c.tenant) if e["what"] == "cancelled"][-1] == "RP-2"


def test_whoever_gets_the_role_back_is_told_to_wait(w):
    c, target = batch(w, 1)
    w.admin.set_roles(c.tenant, c.approver.id, ["viewer"], w.settings.journal)
    c.gtm.now += timedelta(minutes=1)
    w.admin.set_roles(c.tenant, c.approver.id, ["viewer", "approver"], w.settings.journal)
    r = c.approver.approve(target)
    assert r.status_code == 409 and r.json()["reason"] == "approver_removed" and {p["status"] for p in c.ledger().plans()} == {"awaiting_approval"}
    c.gtm.now += timedelta(minutes=2)
    assert c.approver.approve(target).status_code == 200
    c.apply(target)
    assert c.gtm.hubspot.writes


@pytest.mark.parametrize("me", [{"customer": "x"}, {"customer": None}, {"person": None}, {"name": None}])
def test_a_server_that_says_nonsense_about_the_customer_gets_an_error_and_no_signature(w, monkeypatch, me):
    c, target = batch(w, 1)
    client, said = person(w, c.approver), []
    real = client.me()
    monkeypatch.setattr(client, "me", lambda: {**real, **me})
    try:
        remote.approve(target, str(c.approver.key), out=said.append, ask=lambda q: "no", client=client, now=w.now)
    except DexraflowError as e:
        assert e.code == "DX601" and not said
    assert not c.approvals()


# ---------------------------------------------------------------- what a further look found

@pytest.mark.parametrize("shown", ["applying", "awaiting_approval", "recovered", "rejected"])
def test_the_warning_about_a_batch_comes_again_and_whatever_became_of_the_plans_shown(w, shown):
    c, _ = batch(w, 2)
    as_worker(w, c, "update recovery_batches set id=7 where id=1")
    first, hidden = sorted(p["id"] for p in c.ledger().plans())
    assert c.approver.approve(f"RP-{hidden}").status_code == 200
    without(w, c, f"RP-{hidden}")
    as_worker(w, c, "update recovery_plans set status=? where id=?", (shown, first))
    for _ in range(2):                           # the client sends it again by itself when an answer is lost
        r = c.approver.call("POST", "/v1/recovery/batches/RB-7/reject", {"why": "stop"}, idempotency_key="the-same-key-01")
        assert r.status_code == 409 and r.json()["reason"] == "batch_not_confirmed"


def test_a_key_that_was_used_for_another_request_is_still_refused(w):
    c, target = batch(w, 2)
    as_worker(w, c, "update recovery_plans set status='applying'")
    assert c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "a"}, idempotency_key="the-same-key-01").status_code == 202
    assert c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "a"}, idempotency_key="the-same-key-01").status_code == 202
    assert c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "b"}, idempotency_key="the-same-key-01").status_code == 422


@pytest.mark.parametrize("fails", [1, 2])
def test_a_stop_counts_when_the_connection_of_the_lease_breaks_in_that_moment(w, monkeypatch, fails):
    from dexraflow.server.jobs import Jobs
    c, target = batch(w, 4)
    c.approver.approve(target)
    left, renew = [], Jobs.renew

    def breaks(self, *a):
        if left:
            left.pop()
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        return renew(self, *a)
    monkeypatch.setattr(Jobs, "renew", breaks)

    def stop():
        (n,), = w.pg.sql("select id from jobs where kind='apply'")
        assert c.operator.call("POST", f"/v1/jobs/{n}/cancel").status_code == 200
        left.extend([1] * fails)
    at_the_write(c, 1, stop)
    job = c.apply(target)
    w.work()
    assert len(contacts(c)) == 1 and c.operator.call("GET", f"/v1/jobs/{job['id']}").json()["status"] == "cancelled"


def test_a_database_that_is_silent_for_a_moment_loses_no_lead(w, monkeypatch):
    from dexraflow.server.jobs import Jobs
    c, target = batch(w, 3)
    c.approver.approve(target)
    left, renew = [1, 1, 1], Jobs.renew

    def breaks(self, *a):
        if left:
            left.pop()
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        return renew(self, *a)
    monkeypatch.setattr(Jobs, "renew", breaks)
    c.apply(target)
    w.work()
    assert [p["status"] for p in c.ledger().plans()] == ["recovered"] * 3


def look_again(w):
    w.pg.sql("update jobs set not_before = clock_timestamp() where kind='detect'")
    w.work()


@pytest.mark.parametrize("noted", [True, False], ids=["at the next execution", "before the note"])
def test_a_look_that_breaks_off_leaves_no_batch_without_a_note(w, monkeypatch, noted):
    from dexraflow.recovery.service import RecoveryService
    c = w.ready()
    c.gtm.batch(2, fails=(1, 2))
    propose = RecoveryService._propose if not noted else RecoveryService.propose_found
    name = propose.__name__

    def breaks(self, *a, **k):
        propose(self, *a, **k)
        raise DexraflowError("DX502", "The server's ledger is not available")
    with monkeypatch.context() as m:
        m.setattr(RecoveryService, name, breaks)
        w.work()
    r = c.approver.approve("RB-1")
    if noted:
        assert r.status_code == 200
    else:
        assert r.status_code == 409 and r.json()["reason"] == "batch_not_confirmed"
        look_again(w)
        assert c.approver.approve("RB-1").status_code == 200
    assert c.approver.call("POST", "/v1/recovery/batches/RB-1/reject", {"why": "no"}).status_code == 200


def test_a_batch_that_the_database_changed_cannot_be_approved(w):
    c, target = batch(w, 3)
    without(w, c, c.approver.call("GET", f"/v1/recovery/batches/{target}").json()["waiting"][0])
    r = c.approver.approve(target)
    assert r.status_code == 409 and r.json()["reason"] == "batch_not_confirmed"


def silent(monkeypatch, times):
    """The database answers no renewal so often, and for so long that the lease counts as lost."""
    from dexraflow.server import jobs
    left, renew = [1] * times, jobs.Jobs.renew

    def breaks(self, *a):
        if left:
            left.pop()
            time.sleep(0.02)
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        return renew(self, *a)
    monkeypatch.setattr(jobs, "SILENT_SECONDS", 0.01)
    monkeypatch.setattr(jobs.Jobs, "renew", breaks)


def test_a_long_silence_does_not_end_the_look_of_a_policy_for_ever(w, monkeypatch):
    c = w.ready()
    c.gtm.batch(3, fails=(1, 2, 3))
    with monkeypatch.context() as m:
        silent(m, 2)
        w.work()
    look_again(w)
    (status,), = w.pg.sql("select status from jobs where kind='detect'")
    assert status == "waiting" and len(c.ledger().plans()) == 3


@pytest.mark.parametrize("what", ["paused", "still_allowed", "reach"])
def test_a_database_that_fails_between_two_leads_loses_no_approved_lead(w, monkeypatch, what):
    from dexraflow.server.store import Store
    c, target = batch(w, 3)
    c.approver.approve(target)
    broken, ask = [], getattr(Store, what)

    def breaks(self, *a):
        if broken and broken.pop():
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        return ask(self, *a)
    monkeypatch.setattr(Store, what, breaks)
    at_the_write(c, 1, lambda: broken.append(1))
    c.apply(target)
    w.work()
    assert not broken and [p["status"] for p in c.ledger().plans()] == ["recovered"] * 3


@pytest.mark.parametrize("kind", ["apply", "inspect", "detect"])
def test_a_check_that_never_works_does_not_keep_the_worker_busy(w, monkeypatch, caplog, kind):
    from dexraflow.server import worker
    from dexraflow.server.store import Store
    c, target = batch(w, 2)
    c.approver.approve(target)

    def breaks(self):
        raise psycopg2.OperationalError("permission denied for table tenants")
    if kind == "inspect":
        assert c.operator.call("POST", "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"}).status_code == 202
    monkeypatch.setattr(Store, "paused", breaks)
    if kind == "apply":
        c.apply(target)
    if kind == "detect":
        look_again(w)
    w.work()

    def job():
        return w.pg.sql("select status, result::json->>'silent', result::json->>'code' from jobs where kind=%s order by id desc limit 1", (kind,))[0]
    assert job() == ("waiting", "2", "DX502")           # again at once, and from then on with a pause
    assert sum("in a row" in r.getMessage() for r in caplog.records) >= 2
    monkeypatch.setattr(worker, "MOST_SILENT", 2)
    w.pg.sql("update jobs set not_before=clock_timestamp() where status='waiting'")
    w.work()
    assert job() == (("waiting", "3", "DX502") if kind == "detect" else ("failed", None, "DX502"))
    assert not c.gtm.hubspot.writes


@pytest.mark.parametrize("when", ["during a lead", "after the last lead"])
def test_a_ledger_that_fails_once_loses_no_approved_lead(w, monkeypatch, when):
    from dexraflow.server.ledger import PostgresLedger
    c, target = batch(w, 4)
    c.approver.approve(target)
    name, broken = ("finish_attempt", [1]) if when == "during a lead" else ("event", [1])
    real = getattr(PostgresLedger, name)

    def breaks(self, *a, **k):
        if self.lease and broken and (name != "event" or a[0] == "batch_finished"):
            broken.pop()
            raise DexraflowError("DX502", "The server's ledger is not available (LockNotAvailable)")
        return real(self, *a, **k)
    monkeypatch.setattr(PostgresLedger, name, breaks)
    sent = []
    at_every_write(c, sent)
    job = c.apply(target)
    w.work()
    job = c.operator.call("GET", f"/v1/jobs/{job['id']}").json()
    done = sorted(x["status"] for x in job["leads"])
    assert not broken and job["status"] in ("finished", "waiting") and len(sent) == len(set(sent))
    assert "approved" not in done and done.count("recovered") >= 3      # the one it failed in was looked at, and nothing was sent for it again


def at_every_write(c, sent):
    ask = c.gtm.hubspot.request

    def request(method, url, **kw):
        if method in ("PATCH", "PUT") or method == "POST" and not url.endswith("/search"):
            sent.append((method, url, json.dumps(kw.get("json"), sort_keys=True)))
        return ask(method, url, **kw)
    c.gtm.hubspot.request = request


def test_a_ledger_that_never_takes_one_lead_ends_the_job_and_not_in_a_fast_loop(w, monkeypatch):
    """A lead that cannot be started is no progress: otherwise the count would begin anew each time, without a pause."""
    from dexraflow.server import worker
    from dexraflow.server.ledger import PostgresLedger
    c, target = batch(w, 3)
    c.approver.approve(target)
    first, claim, tries = min(p["id"] for p in c.ledger().plans()), PostgresLedger.claim, []

    def breaks(self, record, plan):
        if plan == first:
            tries.append(1)
            assert len(tries) < 20
            raise DexraflowError("DX502", "The server's ledger is not available (DataError)")
        return claim(self, record, plan)
    monkeypatch.setattr(PostgresLedger, "claim", breaks)
    monkeypatch.setattr(worker, "MOST_SILENT", 3)
    job = c.apply(target)
    assert job["status"] == "waiting" and len(tries) <= 3 and sorted(x["status"] for x in job["leads"]) == ["approved", "recovered", "recovered"]
    for _ in range(4):
        w.pg.sql("update jobs set not_before=clock_timestamp() where status='waiting' and kind='apply'")
        w.work()
    job = c.operator.call("GET", f"/v1/jobs/{job['id']}").json()
    assert job["status"] == "failed" and job["result"]["code"] == "DX502"


def test_a_check_that_fails_after_every_lead_does_not_end_a_batch_that_goes_on(w, monkeypatch):
    from dexraflow.server import worker
    from dexraflow.server.store import Store
    c, target = batch(w, 5)
    c.approver.approve(target)
    broken, ask = [], Store.paused

    def breaks(self):
        if broken:
            broken.clear()
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        return ask(self)
    monkeypatch.setattr(Store, "paused", breaks)
    monkeypatch.setattr(worker, "MOST_SILENT", 2)
    tell = worker.Run.why_not
    seen = [0]

    def why_not(self):
        n = [p["status"] for p in self.ledger.plans()].count("recovered")
        if n > seen[0]:
            seen[0] = n
            broken.append(1)
        return tell(self)
    monkeypatch.setattr(worker.Run, "why_not", why_not)
    c.apply(target)
    w.work()
    assert [p["status"] for p in c.ledger().plans()] == ["recovered"] * 5
    assert w.pg.sql("select status from jobs where kind='apply'")[0][0] == "finished"


def test_a_silence_is_told_as_one_and_the_problem_before_it_comes_back(w, monkeypatch):
    from dexraflow.server.store import Store
    from dexraflow.testing.fake_http import FakeResponse
    c = w.ready()
    c.gtm.batch(2, fails=(1, 2))
    monkeypatch.setattr(c.gtm.n8n, "request", lambda *a, **k: FakeResponse(401, {"message": "unauthorized"}))

    def last():
        said = c.operator.call("GET", "/v1/policies").json()["policies"][0]["last_look"]
        return said["code"], said["problem"]
    w.work()
    before = last()
    assert before[0] == "DX206"
    with monkeypatch.context() as m:
        m.setattr(Store, "paused", lambda self: (_ for _ in ()).throw(psycopg2.OperationalError("gone")))
        look_again(w)
        assert last()[0] == "DX502" and "database" in last()[1]
    w.pg.sql("update jobs set not_before = clock_timestamp() where kind='detect'")
    (n,), = w.pg.sql("select id from jobs where kind='detect'")
    w.setup.ending.set()
    W.do(w.setup, c.tenant, n)
    assert last() == before


def test_a_ledger_that_never_notes_an_end_does_not_begin_lead_after_lead(w, monkeypatch):
    """After three it only looks: whatever is wrong there, a person should see it before the rest of the batch is written."""
    from dexraflow.server.ledger import PostgresLedger
    c, target = batch(w, 6)
    c.approver.approve(target)
    sent, broken, real = [], [1], PostgresLedger.finish_attempt
    at_every_write(c, sent)

    def breaks(self, *a, **k):
        if broken:
            raise DexraflowError("DX502", "The server's ledger is not available (DataError)")
        return real(self, *a, **k)
    monkeypatch.setattr(PostgresLedger, "finish_attempt", breaks)
    number = c.apply(target)["id"]

    def state():
        w.pg.sql("update jobs set not_before=clock_timestamp() where status='waiting' and kind='apply'")
        w.work()
        return c.operator.call("GET", f"/v1/jobs/{number}").json()
    for _ in range(4):
        job = state()
    begun = len(sent)
    assert sorted(x["status"] for x in job["leads"]) == ["applying"] * 3 + ["approved"] * 3 and len(set(sent)) == begun
    broken.clear()                              # the database is well again. What was begun is settled by reading, and nothing more is sent
    c.gtm.now += timedelta(minutes=10)
    for _ in range(3):
        job = state()
    assert len(sent) == begun and "applying" not in {x["status"] for x in job["leads"]} and [x["status"] for x in job["leads"]].count("approved") == 3


@pytest.mark.parametrize("arrived", [False, True])
@pytest.mark.parametrize("back", ["before the job is given back", "after its lease"])
def test_a_database_that_stays_away_after_each_write_does_not_cost_lead_after_lead(w, monkeypatch, back, arrived):
    """The run that was cut off can note nothing about itself, so the count comes from the history. An end that was only read later does not begin it anew."""
    from dexraflow.server import db
    from dexraflow.server.jobs import Jobs
    c, target = batch(w, 8)
    c.approver.approve(target)
    down, on = [], [1]
    ask, run, finish = c.gtm.hubspot.request, db.Connection._run, Jobs.finish

    def request(method, url, **kw):
        if on and (method in ("PATCH", "PUT") or method == "POST" and not url.endswith(("/search", "/read"))):
            down.append(1)                      # neither HubSpot's answer nor the database's arrives
            if arrived:
                ask(method, url, **kw)
            raise requests.ReadTimeout("no answer")
        return ask(method, url, **kw)

    def _run(self, sql, args=()):
        if down and sql != "rollback":
            raise psycopg2.OperationalError("the database does not answer")
        return run(self, sql, args)

    def over(self, *a, **k):
        if back != "after its lease":
            down.clear()
        try:
            return finish(self, *a, **k)
        finally:
            down.clear()
    c.gtm.hubspot.request = request
    monkeypatch.setattr(db.Connection, "_run", _run)
    monkeypatch.setattr(Jobs, "finish", over)
    number = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply").json()["id"]

    def go(times):
        for _ in range(times):
            w.work()
            c.gtm.now += timedelta(seconds=90)
            w.pg.sql("update jobs set not_before=clock_timestamp() where status='waiting' and kind='apply'")
            w.pg.sql("update jobs set lease_until=clock_timestamp()-interval '1 second' where status='running' and kind='apply'")
        return c.operator.call("GET", f"/v1/jobs/{number}").json()
    job = go(10)
    states = [x["status"] for x in job["leads"]]
    assert job["status"] == "finished" and states.count("approved") == 5 and "applying" not in states and "3 leads in a row" in job["result"]["stopped"]
    on.clear()                                  # a person looked, and asks again: that is a new job, and it goes on
    number = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply").json()["id"]
    states = [x["status"] for x in go(1)["leads"]]
    assert states.count("recovered") == 5 and "approved" not in states


def test_leads_that_ended_well_begin_the_count_anew_whatever_the_run_could_note(w, monkeypatch):
    """Two cut off, two that ended well, a read that fails between two leads, and one more cut off: that is one in a row, not three."""
    from dexraflow.server.ledger import PostgresLedger
    c, target = batch(w, 7)
    c.approver.approve(target)
    first, now, quiet = min(p["id"] for p in c.ledger().plans()), [0], [1]
    start, end, read = PostgresLedger.start_attempt, PostgresLedger.finish_attempt, PostgresLedger.plan

    def gone():
        return DexraflowError("DX502", "The server's ledger is not available (OperationalError)")

    def starts(self, key, plan, *a):
        now[0] = plan
        return start(self, key, plan, *a)

    def ends(self, *a, **k):
        if now[0] in (first, first + 1, first + 4):
            raise gone()
        return end(self, *a, **k)

    def reads(self, n):
        if self.lease and quiet and n == first + 4 and read(self, first + 3)["status"] == "recovered":
            quiet.pop()
            raise gone()
        return read(self, n)
    for name, instead in (("start_attempt", starts), ("finish_attempt", ends), ("plan", reads)):
        monkeypatch.setattr(PostgresLedger, name, instead)
    c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
    for _ in range(4):
        w.work()
        w.pg.sql("update jobs set not_before=clock_timestamp() where status='waiting' and kind='apply'")
    states = [p["status"] for p in sorted(c.ledger().plans(), key=lambda p: p["id"])]
    assert not quiet and states[2:4] + states[5:] == ["recovered"] * 4


def test_three_failed_leads_stop_a_batch_also_when_the_end_of_the_run_cannot_be_noted(w, monkeypatch):
    from dexraflow.server.ledger import PostgresLedger
    from dexraflow.testing.fake_http import FakeResponse
    c, target = batch(w, 8)
    c.approver.approve(target)
    ask, note = c.gtm.hubspot.request, PostgresLedger.event

    def request(method, url, **kw):
        return FakeResponse(400, {"message": "no", "category": "VALIDATION_ERROR"}) if method == "PATCH" else ask(method, url, **kw)

    def event(self, name, *a, **k):
        if self.lease and name == "batch_stopped":
            raise DexraflowError("DX502", "The server's ledger is not available (OperationalError)")
        return note(self, name, *a, **k)
    c.gtm.hubspot.request = request
    monkeypatch.setattr(PostgresLedger, "event", event)
    number = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply").json()["id"]
    for _ in range(4):
        w.work()
        w.pg.sql("update jobs set not_before=clock_timestamp() where status='waiting' and kind='apply'")
    job = c.operator.call("GET", f"/v1/jobs/{number}").json()
    assert job["status"] == "finished" and sorted(x["status"] for x in job["leads"]) == ["approved"] * 5 + ["failed"] * 3 and job["result"]["stopped"]
