"""Which server is this, and is its database still the one that it was? Two whole servers, every mix of their parts, and a real restore."""
import json
import os
import shutil
import subprocess
import threading
import time
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
import batch_world  # noqa: E402
from batch_world import lead  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from made_up_s3 import MadeUpS3  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from server_world import Person, ServerWorld  # noqa: E402

from dexraflow.approval import usable_key  # noqa: E402
from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.server import admin as A  # noqa: E402
from dexraflow.server import audit_copy, db, journal_s3, run  # noqa: E402
from dexraflow.server import restore as R  # noqa: E402
from dexraflow.server import worker as W  # noqa: E402
from dexraflow.server.admin import set_approver  # noqa: E402
from dexraflow.server.approvals import SENT, Journal  # noqa: E402
from dexraflow.server.restore import Guard  # noqa: E402
from dexraflow.server.upkeep import Upkeep  # noqa: E402
from dexraflow.testing.recovery_sim import BEFORE, Fault  # noqa: E402
from dexraflow.util import utcnow  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")


@pytest.fixture
def w(tmp_path):
    world = ServerWorld(tmp_path)
    yield world
    world.close()


@pytest.fixture
def two(tmp_path):
    """Two servers with the same customer number, the same people with the same keys, and the same failed execution."""
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    one, two = ServerWorld(tmp_path / "one"), ServerWorld(tmp_path / "two")
    yield one, two
    one.close()
    two.close()


def test_the_approval_of_one_server_is_worth_nothing_at_another_one(two):
    """A test server and the one for customers count the same customers and plans, and the same person approves at both with the same key."""
    a, b = (x.ready() for x in two)
    for c in (a, b):
        c.gtm.batch(2, fails=(2,))
    b.approver.key = a.approver.key                          # the same person, with one key
    pub = a.approver.key.with_suffix(".key.pub").read_text()
    set_approver(two[1].approvers, b.tenant, b.approver.id, pub)
    two[1].pg.sql("update people set signing_key=%s where id=%s", (usable_key(pub), b.approver.id))
    ta, tb = a.planned(), b.planned()
    pa, pb = (c.approver.call("GET", f"/v1/recovery/batches/{t}").json() for c, t in ((a, ta), (b, tb)))
    assert (a.tenant, a.approver.id, ta) == (b.tenant, b.approver.id, tb)
    signed = a.approver.signed(tb, pb["code"])                 # as server one would have it signed, with the very code of server two
    r = b.approver.approve(tb, signed)
    assert r.status_code == 409 and r.json()["reason"] == "other_statement" and not b.approvals(), r.text

    # Somebody who holds the API of server two takes it all the same. The worker does not.
    two[1].settings.server = two[0].identity
    assert b.approver.approve(tb, signed).status_code == 200
    j = b.apply(tb)
    assert not b.gtm.hubspot.writes and "another server" in str(j), j
    two[1].settings.server = two[1].identity
    assert pa["code"] and a.approver.approve(ta).status_code == 200 and a.apply(ta)["status"] == "finished" and a.gtm.hubspot.writes


# ------------------------------------------------------------ a real restore: PostgreSQL's own programs, and what happened after the backup
def tool(name):
    import glob
    initdb = shutil.which("initdb") or next(iter(glob.glob("/usr/lib/postgresql/*/bin/initdb")), "")
    found = os.path.join(os.path.dirname(initdb), name)
    return found if initdb and os.path.exists(found) else shutil.which(name)


def back_up(w, file):
    subprocess.run([tool("pg_dump"), "-Fc", "-n", w.pg.schema, "-f", str(file), "-d", w.pg.owner], check=True)


def put_back(w, file):
    w.pg.sql(f"drop schema {w.pg.schema} cascade")
    subprocess.run([tool("pg_restore"), "--exit-on-error", "-d", w.pg.owner, str(file)], check=True)


def guarded(w):
    """As `run.py` starts them: the API and the worker ask whether the database is the right one."""
    w.settings.ready, w.setup.guard = w.guard(), w.guard()


def rows(w, sql, *args):
    return w.pg.sql(sql, args)


needs_tools = pytest.mark.skipif(not (tool("pg_dump") and tool("pg_restore")), reason="needs pg_dump and pg_restore")


@pytest.fixture
def after(w, tmp_path, monkeypatch, capsys):
    """Two customers, a backup, then everything that takes something away, and the backup is put back."""
    w.environment(monkeypatch)
    w.settings.journal = Journal(w.journal)             # with the real clock, like the database
    guarded(w)
    a, b = w.ready("Customer A"), w.ready("Customer B")
    former = Person(w, a.tenant, "Flo Former", ("viewer", "operator"))
    helper = Person(w, a.tenant, "Hal Helper", ("viewer", "operator", "admin"))
    key = w.admin.add_key(a.tenant, a.operator.id, "a program", ["viewer", "operator"])
    other_key = w.admin.add_key(b.tenant, b.operator.id, "a program", ["viewer", "operator"])
    for c in (a, b):
        c.gtm.batch(3, fails=(2, 3), leads=[lead(1), lead(2, qualification_score=61.0625), lead(3)])
    used, cancelled = a.planned(), b.planned()
    waiting = a.operator.call("POST", "/v1/recovery/inspect", {"policy": a.policy, "execution": "7001"}).json()["id"]
    w.pg.sql("update jobs set not_before = now() + interval '1 hour' where id = %s and tenant = %s", (waiting, a.tenant))        # it still waits when the backup is made
    w.guard().mark()
    back_up(w, tmp_path / "backup")

    said = []
    def staff(*args, code=0):                           # noqa: E306
        assert A.main([str(x) for x in args], said.append) == code, (args, capsys.readouterr().err)
        out, said[:] = "\n".join(said), []
        return out
    signed = a.approver.signed(used, a.approver.call("GET", f"/v1/recovery/batches/{used}").json()["code"])
    assert a.approver.approve(used, signed).status_code == 200 and a.apply(used)["status"] == "finished"
    writes = len(a.gtm.hubspot.writes)
    theirs = b.approver.signed(cancelled, b.approver.call("GET", f"/v1/recovery/batches/{cancelled}").json()["code"])
    assert b.approver.approve(cancelled, theirs).status_code == 200
    assert b.approver.call("POST", f"/v1/recovery/batches/{cancelled}/reject", {"why": "no"}).status_code in (200, 202)
    staff("key-off", a.tenant, rows(w, "select id from api_keys where tenant=%s", a.tenant)[0][0])
    staff("person-off", a.tenant, former.id)
    staff("roles", a.tenant, helper.id, "--role", "viewer")
    staff("forbid", b.tenant, "hubspot", "4242")
    staff("release", "hubspot", rows(w, "select account from connections where tenant=%s and service='hubspot'", b.tenant)[0][0])
    assert a.admin.call("DELETE", "/v1/connections/n8n").status_code == 200
    assert b.admin.call("POST", f"/v1/policies/{b.policy}/disable").status_code == 200
    staff("four-eyes", b.tenant, "on")
    staff("forget", a.tenant, 1003, code=1)              # the job that still waits is named: it could store what it reads
    c = int(staff("customer", "Customer C").split()[-1])
    new = Person(w, c, "Nia New", ("viewer", "approver"), listed=False)
    staff("approver", c, new.id, "--signing-key", new.key.with_suffix(".key.pub"))
    numbers = {"tenant": c, "person": new.id, "log": rows(w, "select max(id) from audit_log")[0][0]}
    put_back(w, tmp_path / "backup")
    return SimpleNamespace(w=w, a=a, b=b, c=c, former=former, helper=helper, key=key, other_key=other_key, used=used, cancelled=cancelled, signed=signed, theirs=theirs, writes=writes, numbers=numbers, staff=staff, waiting=waiting)


@needs_tools
def test_a_database_that_was_put_back_does_nothing(after):
    w, a = after.w, after.a
    # The attack without the guard: the key that was turned off works again, and so does the person.
    w.settings.ready = lambda: ""
    assert w.call(after.key, "GET", "/v1/me").status_code == 200 and after.former.call("GET", "/v1/me").status_code == 200
    guarded(w)
    for who in (after.key, after.former.token(), a.admin.token(), None):
        r = w.call(who, "GET", "/v1/me")
        assert r.status_code == 503 and r.json()["reason"] == "held" and "restored" in r.text, r.text
    assert w.client.get("/healthz").status_code != 503                  # the program runs, so nobody has to start it again and again
    w.pg.sql("update jobs set not_before = now()")
    assert w.work() == 0 and w.setup.guard.mark() and rows(w, "select count(*) from jobs where status='running'")[0][0] == 0
    for command in (("resume", a.tenant), ("customer", "Customer D"), ("daily",), ("forget", a.tenant, 1002), ("checked",)):
        after.staff(*command, code=2)


@needs_tools
def test_what_the_journal_knows_is_repeated_and_everything_is_held(after):
    w, a, b = after.w, after.a, after.b
    said = after.staff("restored")
    assert f"gone: {after.c}" in said and "again forgotten" in said
    guarded(w)
    assert "checked" in a.admin.call("GET", "/v1/me").text and w.work() == 0            # until a person looked
    assert not rows(w, "select 1 from api_keys where off_at is null")                   # every key: which ones came after the backup nobody knows
    assert rows(w, "select off_at is not null from people where id=%s", after.former.id) == [(True,)]
    assert rows(w, "select roles from people where id=%s", after.helper.id) == [(["viewer"],)]
    assert not rows(w, "select 1 from allowed_targets where tenant=%s", b.tenant) and rows(w, "select 1 from allowed_targets where tenant=%s", a.tenant)
    assert rows(w, "select service from connections where tenant=%s", a.tenant) == [("hubspot",)] and rows(w, "select service from connections where tenant=%s", b.tenant) == [("n8n",)]
    assert not rows(w, "select 1 from connections where confirmed_at is not null")
    assert rows(w, "select enabled from policy_versions where tenant=%s order by id desc limit 1", b.tenant) == [(False,)] and rows(w, "select enabled from policy_versions where tenant=%s order by id desc limit 1", a.tenant) == [(True,)]
    assert rows(w, "select id, four_eyes, paused, repairs_from is not null from tenants order by id") == [(a.tenant, False, True, True), (b.tenant, True, True, True)]
    assert {p["status"] for p in b.ledger().plans()} == {"cancelled"}
    assert {f"RP-{p['id']}": p["status"] for p in a.ledger().plans()} == {e["target"]: "unresolved" for e in Journal(w.journal).entries(a.tenant) if e["what"] == SENT}        # all of them were sent after the backup
    assert rows(w, "select status from jobs where tenant=%s and id=%s", a.tenant, after.waiting) == [("cancelled",)]
    assert {s for s, in rows(w, "select status from jobs where kind='detect'")} == {"waiting"}      # somebody still looks for failures
    forgotten = next(p for p in a.ledger().plans() if p["body"]["record"]["id"] == "1003")
    assert forgotten["body"].get("purged") and not next(p for p in a.ledger().plans() if p["body"]["record"]["id"] == "1002")["body"].get("purged")
    assert {t for t, in rows(w, "select tenant from audit_log where what='restored' and who='staff Kim Keeper'")} == {a.tenant, b.tenant}
    before = rows(w, "select count(*) from people where off_at is null")
    after.staff("restored")                                                               # again: it changes nothing more
    assert rows(w, "select count(*) from people where off_at is null") == before


@needs_tools
def test_after_a_restore_nothing_old_can_be_used_and_no_number_comes_twice(after, monkeypatch):
    w, a, b = after.w, after.a, after.b
    after.staff("restored")
    after.staff("checked")
    after.staff("checked", code=2)
    guarded(w)
    assert a.admin.call("GET", "/v1/me").status_code == 200
    assert w.call(after.key, "GET", "/v1/me").status_code == 401 and w.call(after.other_key, "GET", "/v1/me").status_code == 401 and after.former.call("GET", "/v1/me").status_code in (401, 403)
    assert after.helper.call("POST", "/v1/recovery/inspect", {"policy": a.policy, "execution": "7001"}).status_code == 403
    assert rows(w, "select count(*) from tenants where paused") == [(2,)]
    for c in (a, b):
        after.staff("resume", c.tenant)

    # What was approved is not approved again, neither what was used nor what was cancelled. Also not by somebody who writes it into the database.
    for c, target, signed in ((a, after.used, after.signed), (b, after.cancelled, after.theirs)):
        assert c.approver.approve(target, signed).status_code == 409
        for p in c.ledger().plans():
            w.pg.sql("update recovery_plans set status='approved', approval=%s where tenant=%s and id=%s", (json.dumps({"by": "Sam Sample", "at": w.now().isoformat(), "expires_at": (w.now() + timedelta(minutes=20)).isoformat(), "code": p["digest"][:12],
                     "proof": {**signed, "plans": [[x["id"], x["digest"]] for x in c.ledger().plans()]}}), c.tenant, p["id"]))
        w.pg.sql("insert into jobs (tenant, kind, request, by_whom) values (%s, 'apply', %s, 'somebody')", (c.tenant, json.dumps({"target": target})))
    assert w.work() >= 2
    assert len(a.gtm.hubspot.writes) == after.writes and not b.gtm.hubspot.writes

    # Numbers: nobody gets the one of somebody who is gone.
    d = int(after.staff("customer", "Customer D").split()[-1])
    assert d > after.numbers["tenant"] + 1000 and w.admin.add_person(d, "https://login.example.com", "dee", "Dee", ["viewer"]) > after.numbers["person"] + 1000
    assert rows(w, "select max(id) from audit_log")[0][0] > after.numbers["log"] + 1000

    # The customers are still apart.
    assert a.admin.call("GET", "/v1/connections").json() != b.admin.call("GET", "/v1/connections").json()
    for table in ("recovery_plans", "jobs", "connections", "policy_versions"):
        with closing(w.pg.connect(a.tenant, "api")()) as mine:
            seen = {t for t, in mine.execute(f"select tenant from {table}").fetchall()}
        assert seen == {a.tenant}, table


@needs_tools
@pytest.mark.parametrize("before", ["it was approved", "it was made", "a worker had begun"])
def test_what_was_sent_after_the_backup_needs_a_person(w, tmp_path, monkeypatch, before):
    """The answer to a new task was lost after the backup. The database that was put back knows a proposal, and called it cancelled: nobody was told that there can be a task.
    Or it knows that a worker had begun, but of no request, and said of each change that it was not attempted."""
    w.environment(monkeypatch)
    w.settings.journal = Journal(w.journal)
    guarded(w)
    c = w.ready()
    c.gtm.batch(1, "7001", fails=(1,))
    c.gtm.batch(1, "7002", fails=(1,), leads=[lead(2)])
    sent, never = c.planned("7001"), c.planned("7002")
    if before != "it was made":
        assert c.approver.approve(sent).status_code == 200
    assert c.approver.approve(never).status_code == 200
    w.guard().mark()
    begun = before == "a worker had begun"
    if begun:
        w.pg.sql("update recovery_plans set status='applying'")
    back_up(w, tmp_path / "backup")
    if begun:
        w.pg.sql("update recovery_plans set status='approved'")
    if before == "it was made":
        assert c.approver.approve(sent).status_code == 200
    c.gtm.hubspot.faults.append(Fault("POST", "objects/tasks", BEFORE))
    assert c.apply(sent)["leads"][0]["status"] == "unresolved"
    writes, signed = len(c.gtm.hubspot.writes), c.approver.signed(sent, c.approver.call("GET", f"/v1/recovery/plans/{sent}").json()["code"])
    put_back(w, tmp_path / "backup")
    said = []
    for again in (["restored"], ["restored"], ["checked"], ["resume", str(c.tenant)]):
        assert A.main(again, said.append) == 0
    guarded(w)
    get = lambda: {p["id"]: (p["status"], p["settled"]) for p in c.operator.call("GET", "/v1/recovery/plans").json()["plans"]}      # noqa: E731
    assert get() == {sent: ("unresolved", False), never: ("unresolved" if begun else "cancelled", False)}
    shown = c.operator.call("GET", f"/v1/recovery/plans/{sent}").json()
    assert "after something of it was sent. Whether it was written is not known" in shown["why"] and {a["outcome"] for a in shown["actions"]} == {"unresolved"}
    assert not begun or {a["outcome"] for a in c.operator.call("GET", f"/v1/recovery/plans/{never}").json()["actions"]} == {"not_attempted"}      # the journal knows of no request
    w.pg.sql("update jobs set not_before = now()")
    w.work()                                                                                # nobody approved anything since, so nothing is written
    for target in (sent, never):
        assert c.approver.approve(target, signed if target == sent else None).status_code == 409 and reject(c.approver, target) == 409
        w.pg.sql("insert into jobs (tenant, kind, request, by_whom) values (%s, 'apply', %s, 'somebody')", (c.tenant, json.dumps({"target": target})))
    w.work()
    assert len(c.gtm.hubspot.writes) == writes and get()[sent] == ("unresolved", False)
    h = c.gtm.hubspot                                                                       # somebody looks into HubSpot and corrects it, and the next look finds it right
    for name, value in (("lead_score", "51"), ("qualification_status", "qualified"), ("hubspot_owner_id", "101")):
        h.change("1001", name, value, "CRM_UI", c.gtm.now)
    h.add_task("1001", "Follow up with the new lead", at=c.gtm.now)
    assert c.gtm.whole(1)
    c.job(c.operator, "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"})
    assert get()[sent] == ("unresolved", True)


def reject(who, target):
    return who.call("POST", f"/v1/recovery/plans/{target}/reject", {}).status_code


@needs_tools
def test_after_a_restore_only_what_began_later_is_repaired(after, monkeypatch):
    w, a = after.w, after.a
    after.staff("restored")
    after.staff("checked")
    after.staff("resume", a.tenant)
    guarded(w)
    r = a.admin.call("POST", "/v1/connections", {"service": "n8n", "address": f"https://n8n{a.tenant}.example.com/api/v1", "key": f"made-up-n8n-key-{a.tenant}"})
    assert r.status_code == 201, r.text
    a.gtm.batch(2, "7050", fails=(2,), leads=[lead(7), lead(8)])                     # it failed before, and nobody looked at it
    start = utcnow() + timedelta(minutes=5)
    monkeypatch.setattr(batch_world, "T0", start)
    a.gtm.now = start + timedelta(hours=1)
    a.gtm.batch(3, "7100", fails=(2,), leads=[lead(4), lead(5), lead(6)], started=start)
    a.gtm.batch(2, "7101", fails=(2,), leads=[lead(7), lead(8)], started=start, mode="retry", retryOf="7050")
    for old in ("7001", "7050", "7101"):                         # what the old one did, and what was repaired of it, is not all in this database
        j = a.job(a.operator, "/v1/recovery/plans", {"policy": a.policy, "execution": old})
        assert not j["result"].get("approve_with") and (old == "7001" or "began before" in str(j["result"])), j
    target = a.planned("7100")
    assert a.approver.approve(target).status_code == 200 and a.apply(target)["status"] == "finished"
    assert len(a.gtm.hubspot.writes) > after.writes and all(a.gtm.whole(i) for i in (4, 5, 6))


@needs_tools
def test_the_numbers_of_the_copy_of_the_audit_log_count_too(after, tmp_path, monkeypatch):
    """The journal knows nobody's number who was never turned off. The copy knows the last line of the log."""
    (tmp_path / "copy").mkdir()
    store = audit_copy.open_copy(str(tmp_path / "copy"))
    store.put(f"{after.a.tenant:020d}/{5_000_000:012d}-{5_000_001:012d}", b"made up")
    monkeypatch.setenv("DEXRAFLOW_AUDIT_COPY", str(tmp_path / "copy"))
    after.staff("restored")
    after.staff("checked")
    assert rows(after.w, "select max(id) from audit_log")[0][0] > 6_000_000


@needs_tools
@pytest.mark.parametrize("cut", [False, True], ids=["at once", "interrupted"])
def test_the_copy_of_the_audit_log_fits_after_a_restore(w, tmp_path, monkeypatch, capsys, cut):
    """And a second run sees the backup as the first one did: what was given back long before it stays."""
    w.environment(monkeypatch)
    (tmp_path / "copy").mkdir()
    monkeypatch.setenv("DEXRAFLOW_AUDIT_COPY", str(tmp_path / "copy"))
    monkeypatch.setattr(audit_copy.copy, "__defaults__", (0,))

    def staff(*args, code=0):
        said = []
        assert A.main([str(x) for x in args], said.append) == code, (args, said, capsys.readouterr().err)
        return "\n".join(said)
    a, b = w.ready("Customer A"), w.ready("Customer B")
    helper = Person(w, a.tenant, "Hal Helper", ("viewer", "operator", "admin"))
    long_ago = Journal(w.journal, lambda: utcnow() - timedelta(days=30))
    long_ago.add("forbidden", a.tenant, service="hubspot", target="4242")
    long_ago.add("roles", a.tenant, person=f"p{helper.id}", roles=["viewer"])
    w.guard().mark()
    back_up(w, tmp_path / "backup")
    staff("four-eyes", a.tenant, "on")
    staff("forget", a.tenant, 1002)
    staff("four-eyes", b.tenant, "on")
    c = int(staff("customer", "Customer C").split()[-1])
    staff("daily")
    before = rows(w, "select max(id) from audit_log")[0][0]
    put_back(w, tmp_path / "backup")
    if cut:                                                 # after the contact of the first customer was forgotten again: that made a line with a new, high number
        real = Upkeep.close_plans
        monkeypatch.setattr(Upkeep, "close_plans", lambda self, *x: real(self, *x) if self.tenant == a.tenant else ([], ["RP-1"]))
        staff("restored", code=2)
        assert rows(w, "select max(id) from audit_log")[0][0] > before + 1000
        monkeypatch.setattr(Upkeep, "close_plans", real)
    assert "again forbidden" not in staff("restored") and rows(w, "select value from dexraflow_meta where key='put_back'")
    assert rows(w, "select target from allowed_targets where tenant=%s", a.tenant) == [("4242",)] and sorted(rows(w, "select roles from people where id=%s", helper.id)[0][0]) == ["admin", "operator", "viewer"]
    staff("checked")
    assert not rows(w, "select 1 from dexraflow_meta where key='put_back'")            # the next restore begins anew
    assert all(n > before + 1000 for n, in rows(w, "select id from audit_log where what='restored'"))
    for _ in range(2):
        staff("daily")
        said = staff("audit-check")                         # also about customer C, who was lost, and is in the copy
        assert f"Customer {c}" not in said and "Line" not in said
    assert "'restored'" in str([audit_copy.open_copy(str(tmp_path / "copy")).read(f).decode().replace('"', "'") for f, _, _ in audit_copy._files(audit_copy.open_copy(str(tmp_path / "copy")), b.tenant)])

    d = int(staff("customer", "Customer D").split()[-1])
    staff("daily")
    staff("remove-customer", b.tenant, "--yes-delete", "Customer B")
    staff("audit-check")
    w.pg.sql("delete from audit_log where tenant=%s", (d,))
    w.pg.sql("delete from recovery_events where tenant=%s", (d,))
    w.pg.sql("delete from tenants where id=%s", (d,))      # by whoever owns the database, and without a word
    assert f"Customer {d}: is in the copy, but not in the database" in staff("audit-check", code=1)


def test_restored_repeats_the_removal_of_a_customer(w, monkeypatch):
    w.environment(monkeypatch)
    a, b = w.ready("Customer A"), w.ready("Customer B")
    Journal(w.journal).add("customer_removed", b.tenant, by="staff Kim Keeper")           # and then the database was put back
    said = []
    assert A.main(["restored"], said.append) == 0 and "customer_removed" in str(said)
    assert rows(w, "select id from tenants") == [(a.tenant,)] and not rows(w, "select 1 from people where tenant=%s", b.tenant)


def test_restored_that_did_not_come_to_its_end_is_run_again(w, monkeypatch, capsys):
    """The programs can stop anywhere. Until its last note is in the journal nobody can end the hold."""
    w.environment(monkeypatch)
    c = w.ready()
    guarded(w)
    c.gtm.batch(2, fails=(2,))
    c.planned()
    monkeypatch.setattr(Upkeep, "close_plans", lambda *a: (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
    assert A.main(["restored"]) == 2
    guarded(w)
    assert c.admin.call("GET", "/v1/me").status_code == 503 and w.work() == 0
    assert A.main(["checked"]) == 2 and "did not come to its end" in capsys.readouterr().err
    monkeypatch.undo()
    w.environment(monkeypatch)
    assert A.main(["restored"], print) == 0 and A.main(["checked"], print) == 0


# ------------------------------------------------------------ the marker
def test_a_marker_is_in_the_database_first(w, monkeypatch):
    c = w.ready()
    guard, order = w.guard(), []
    add = Journal.add
    monkeypatch.setattr(Journal, "add", lambda self, what, *a, **kw: (order.append((what, db.about(w.pg.owner, w.pg.schema)["marker"])), add(self, what, *a, **kw))[1])
    assert guard.mark() == "" and order == [("marker", "1")] and guard.look() == ""
    monkeypatch.setattr(Journal, "add", lambda *a, **kw: (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
    with pytest.raises(DexraflowError):
        guard.mark()
    assert guard.look() == ""                               # the database is ahead. That is no restore
    monkeypatch.setattr(Journal, "add", add)
    assert guard.mark() == "" and db.about(w.pg.owner, w.pg.schema)["marker"] == "3" and c


def test_a_marker_does_not_hide_a_restore(w, monkeypatch):
    """The database is put back between the look and the new marker."""
    guard = w.guard()
    for _ in range(3):
        assert guard.mark() == ""
    real = Guard._why

    def then(self, *a, **kw):
        out = real(self, *a, **kw)
        w.pg.sql("update dexraflow_meta set value='2' where key='marker'")
        return out
    monkeypatch.setattr(Guard, "_why", then)
    assert "put back" in guard.mark()
    monkeypatch.setattr(Guard, "_why", real)
    assert "put back" in guard.look() and db.about(w.pg.owner, w.pg.schema)["marker"] == "2"


def test_two_workers_mark_at_the_same_time(w):
    guards, said = [w.guard() for _ in range(4)], []
    threads = [threading.Thread(target=lambda g=g: said.extend(g.mark() for _ in range(5))) for g in guards]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert said == [""] * 20 and w.guard().look() == ""


def test_a_worker_marks_after_its_start_each_hour_and_before_it_applies(w, monkeypatch):
    marker = lambda: int(db.about(w.pg.owner, w.pg.schema)["marker"])      # noqa: E731
    c = w.ready()
    guarded(w)
    c.gtm.batch(2, fails=(2,))
    target = c.planned()
    assert marker() == 1                                    # its first job. Not one for each
    c.approver.approve(target)
    c.apply(target)
    assert marker() == 2
    w.setup.guard._marked -= 3601
    c.operator.call("POST", "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"})
    w.work()
    assert marker() == 3


def test_nothing_is_applied_when_the_database_was_put_back_a_moment_ago(w):
    """The answer of the last minute is not enough before something is written."""
    c = w.ready()
    w.setup.guard = w.guard()
    c.gtm.batch(2, fails=(2,))
    target = c.planned()
    c.approver.approve(target)
    assert w.setup.guard() == ""
    Journal(w.journal).add("marker", 0, n=99)
    c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
    assert w.work() == 1 and not c.gtm.hubspot.writes and "put back" in w.setup.guard()      # it was given back once, and not taken again and again
    assert rows(w, "select status from jobs where kind='apply'") == [("waiting",)]


@pytest.mark.parametrize("answers, done", [(2, 0), (3, 1)])
def test_a_job_stops_when_the_server_is_held(w, answers, done):
    """It is asked when the job begins, before each lead, and once more before the first change of a lead. So the third answer ends the first lead before anything is written."""
    c = w.ready()
    c.gtm.batch(4, fails=(1, 2, 3, 4), goes_on=True)
    target = c.planned()
    c.approver.approve(target)
    n = []

    class Later:
        mark = staticmethod(lambda: "")
        hourly = staticmethod(lambda: "" if not n else "held")

        def __call__(self):
            n.append(1)
            return "held" if len(n) > answers else ""
    w.setup.guard = Later()
    j = c.apply(target)
    states = [p["status"] for p in c.ledger().plans()]
    assert j["status"] in ("queued", "waiting") and sorted(states) == ["approved"] * (4 - done) + ["recovered"] * done, (j, states)


def test_a_journal_that_does_not_answer_holds_everything_after_some_minutes(w, monkeypatch):
    guard, now = w.guard(), [1000.0]
    monkeypatch.setattr(R, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=time.sleep))
    assert guard() == ""
    monkeypatch.setattr(guard._journal, "entries", lambda tenant: (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
    now[0] += 61
    assert guard() == ""                                    # what was right a minute ago
    now[0] += 300
    assert "cannot be checked" in guard()
    monkeypatch.undo()
    guard._at = float("-inf")
    assert guard() == ""
    fresh = w.guard()
    monkeypatch.setattr(fresh._journal, "entries", lambda tenant: (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
    assert "cannot be checked" in fresh()                   # nothing was right yet


def test_one_request_looks_and_the_others_do_not_wait(w, monkeypatch):
    guard = w.guard()
    assert guard() == ""
    guard._at = float("-inf")
    looking, go = threading.Event(), threading.Event()
    look = guard.look
    monkeypatch.setattr(guard, "look", lambda: (looking.set(), go.wait(10), look())[2])
    t = threading.Thread(target=guard)
    t.start()
    assert looking.wait(10) and guard() == ""               # at once, while the other one still looks
    go.set()
    t.join()


# ------------------------------------------------------------ S14: every mix of the parts of two servers
def start(monkeypatch, which, settings):
    """Start the API or the worker as an operator does, but for the program that waits for requests or jobs."""
    import uvicorn
    begun = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: begun.append(app))
    monkeypatch.setattr(W, "serve", begun.append)
    monkeypatch.setattr(run.signal, "signal", lambda *a: None)
    monkeypatch.setattr(run, "_logs", lambda: None)
    for name in ("STAFF", "OWNER_DSN", "WORKER_PUB", "WORKER_KEY", "ENVIRONMENT"):
        monkeypatch.delenv(f"DEXRAFLOW_{name}", raising=False)
    for name, value in settings.items():
        monkeypatch.setenv(f"DEXRAFLOW_{name}", str(value))
    (run.api(8710, True) if which == "api" else run.worker(True))
    return begun


def parts(w, which):
    key = {"WORKER_PUB": w.folder / "worker.pub"} if which == "api" else {"WORKER_KEY": w.folder / "worker.key"}
    return {"API_DSN": w.pg.api, "WORKER_DSN": w.pg.worker, "SERVER_SCHEMA": w.pg.schema, "JOURNAL": w.journal, "APPROVERS": w.approvers, **key}


@pytest.mark.parametrize("which", ["api", "worker"])
def test_s14_a_server_whose_parts_belong_together_starts(two, monkeypatch, which):
    for w in two:
        begun, = start(monkeypatch, which, parts(w, which))
        if which == "worker":
            assert begun.server == w.identity and begun.guard() == ""
        else:
            assert TestClient(begun, base_url="http://localhost:8710").get("/v1/me").status_code == 401      # it asks who that is, and is not held


@pytest.mark.parametrize("which", ["api", "worker"])
@pytest.mark.parametrize("wrong, words", [("SERVER_SCHEMA", "two different servers"), ("JOURNAL", "two different servers"), ("KEY", "worker's key"), ("ENVIRONMENT", "told that it is production"),
                                          ("EMPTY", "does not say to which server"), ("NAMED", "same environment")])
def test_s14_no_mix_of_two_servers_starts(two, monkeypatch, which, wrong, words, tmp_path):
    a, b = two
    settings = parts(a, which)
    if wrong == "KEY":
        settings.update({k: v for k, v in parts(b, which).items() if k.startswith("WORKER_") and k != "WORKER_DSN"})
    elif wrong == "ENVIRONMENT":
        settings["ENVIRONMENT"] = "production"
    elif wrong == "EMPTY":
        (tmp_path / "empty").touch()
        settings["JOURNAL"] = tmp_path / "empty"
    elif wrong == "NAMED":                                 # the database of a test server that somebody made into one for customers
        a.pg.sql("update dexraflow_meta set value='production' where key='environment'")
    else:
        settings[wrong] = parts(b, which)[wrong]
    with pytest.raises(DexraflowError) as e:
        start(monkeypatch, which, settings)
    assert e.value.code == "DX102" and words in str(e.value), e.value


@pytest.mark.parametrize("wrong", ["OWNER_DSN", "JOURNAL", "WORKER_PUB", "ENVIRONMENT"])
def test_s14_no_command_changes_a_mix_of_two_servers(two, monkeypatch, wrong, capsys):
    a, b = two
    a.environment(monkeypatch)
    if wrong == "OWNER_DSN":
        monkeypatch.setenv("DEXRAFLOW_SERVER_SCHEMA", b.pg.schema)
    else:
        monkeypatch.setenv(f"DEXRAFLOW_{wrong}", str({"JOURNAL": b.journal, "WORKER_PUB": b.folder / "worker.pub", "ENVIRONMENT": "test"}[wrong]))
    journals = a.journal.read_text(), b.journal.read_text()
    assert A.main(["customer", "Customer X"]) == 2 and A.main(["checked"]) == 2, capsys.readouterr()
    if wrong in ("OWNER_DSN", "JOURNAL"):
        assert A.main(["restored"]) == 2
    if wrong != "ENVIRONMENT":
        assert A.main(["upgrade"]) == 2
    assert not a.pg.sql("select 1 from tenants") and not b.pg.sql("select 1 from tenants") and (a.journal.read_text(), b.journal.read_text()) == journals


def test_an_exchanged_worker_key_is_noted_once_somebody_said_so(two, monkeypatch, capsys):
    a, b = two
    a.environment(monkeypatch, WORKER_PUB=b.folder / "worker.pub")
    assert A.main(["upgrade"]) == 2 and "another key" in capsys.readouterr().err
    assert A.main(["upgrade", "--new-worker-key"], print) == 0 and A.main(["customer", "Customer X"], print) == 0
    monkeypatch.setenv("DEXRAFLOW_WORKER_PUB", str(a.folder / "worker.pub"))
    assert A.main(["customer", "Customer Y"]) == 2          # the old one does not count any more


@pytest.mark.parametrize("which", ["api", "worker"])
def test_a_server_with_a_journal_of_years_starts(w, monkeypatch, which, tmp_path):
    """For as long as it is read. Meanwhile the worker says that it is alive, or it would be ended and would begin anew."""
    s3, beats = MadeUpS3(), []
    j = journal_s3.S3Journal(s3, "made-up-bucket", "journal")
    for e in Journal(w.journal).entries(0):
        j.add(**{k: v for k, v in e.items() if k != "at"})
    for i in range(30):
        j.add("made up", 0, n=i)
    monkeypatch.setattr(journal_s3, "client", lambda: s3)
    monkeypatch.setattr(journal_s3, "PORTION", 4)
    monkeypatch.setattr(journal_s3, "WAIT", 0.0)
    monkeypatch.setattr(run, "Heartbeat", lambda file: lambda: beats.append(len(s3.calls)))
    begun, = start(monkeypatch, which, {**parts(w, which), "JOURNAL": "s3://made-up-bucket/journal"})
    assert len(set(beats)) > 6 if which == "worker" else TestClient(begun, base_url="http://localhost:8710").get("/v1/me").status_code == 401
    guard = begun.guard if which == "worker" else None
    assert guard is None or guard._journal.step is None    # from now on each look is short again


def test_a_server_that_was_put_back_starts_and_does_nothing(w, monkeypatch):
    """It must not end again and again, and the operator needs its answer."""
    Journal(w.journal).add("marker", 0, n=5)
    app, = start(monkeypatch, "api", parts(w, "api"))
    client = TestClient(app, base_url="http://localhost:8710")
    assert client.get("/healthz").status_code == 200 and client.get("/v1/login").json()["reason"] == "held"
    setup, = start(monkeypatch, "worker", parts(w, "worker"))
    assert "put back" in setup.guard()
