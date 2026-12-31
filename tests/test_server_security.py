"""Attacks on the server, one for each of the security requirements S1 to S15 that a program can carry. What is measured is what
reaches HubSpot. The attacker has what the requirement says: another customer's login, the API's database user, or the whole database."""
import base64
import hashlib
import json
import time
from datetime import timedelta

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
import psycopg2  # noqa: E402
from batch_world import lead  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from server_world import LOGIN_KEY, Person, ServerWorld, ssh_key  # noqa: E402

from dexraflow import approval  # noqa: E402
from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.recovery.model import digest  # noqa: E402
from dexraflow.server import worker as W  # noqa: E402
from dexraflow.server.admin import set_approver  # noqa: E402
from dexraflow.server.vault import Opener, Sealer, make_key  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")


@pytest.fixture
def w(tmp_path):
    world = ServerWorld(tmp_path)
    yield world
    world.close()


@pytest.fixture
def c(w):
    out = w.ready()
    out.gtm.batch(3, fails=(2,))
    return out


def everything(w):
    """All that is stored, as one text."""
    tables = [r[0] for r in w.pg.sql("select tablename from pg_tables where schemaname = current_schema()")]
    return "\n".join(str(r) for t in tables for r in w.pg.sql(f"select * from {t}")) + w.journal.read_text()


def refused(c, target):
    """The worker was asked to apply it, and nothing reached HubSpot."""
    before = list(c.gtm.hubspot.writes)
    c.world.work()
    assert c.gtm.hubspot.writes == before
    return c.operator.call("GET", f"/v1/recovery/{'plans' if target[:2] == 'RP' else 'batches'}/{target}").json()


def force(c, target):
    """An apply job, put into the table by somebody who holds the database."""
    c.world.pg.sql("insert into jobs (tenant, kind, request, by_whom, request_digest) values (%s, 'apply', %s, 'somebody', 'x')", (c.tenant, json.dumps({"target": target})))


# ------------------------------------------------------------ S1: customers cannot reach each other
def test_s1_a_customer_gets_nothing_of_another_one(w):
    a, b = w.ready("Customer A"), w.ready("Customer B", edit=("Follow up with the new lead", "MARKED follow-up"))
    b.gtm.batch(3, fails=(2, 3))
    a.gtm.batch(2, fails=(2,))
    mine = a.planned()
    target = b.planned()
    job = b.operator.call("POST", "/v1/recovery/inspect", {"policy": b.policy, "execution": "7001"}).json()["id"]
    b.approver.approve(target)
    theirs = b.operator.call("GET", f"/v1/recovery/batches/{target}").json()
    assert "MARKED" in json.dumps(theirs)
    only_b = sorted({p["id"] for p in theirs["plans"]} | {target}, key=lambda x: int(x[3:]))
    op = theirs["plans"][0]["actions"][0]["operation"]
    everyone = (a.admin, a.approver, a.operator)
    for who in everyone:
        for path in [*(f"/v1/recovery/{'plans' if t[:2] == 'RP' else 'batches'}/{t}" for t in only_b if t != mine), f"/v1/recovery/operations/{op}", f"/v1/jobs/{job}",
                     f"/v1/recovery/history?target={only_b[-1]}", "/v1/recovery/plans", "/v1/recovery/history", "/v1/policies", "/v1/connections", "/v1/me"]:
            r = who.call("GET", path)
            assert "MARKED" not in r.text and "Customer B" not in r.text and str(4242000 + b.tenant) not in r.text, path
            if "/v1/recovery/plans/" in path and path.rsplit("/", 1)[1] not in {p["id"] for p in a.operator.call("GET", "/v1/recovery/plans").json()["plans"]} | {mine}:
                assert r.status_code == 404, (path, r.text)
        assert who.call("GET", f"/v1/jobs/{job}").status_code == 404
    seen = {p["id"] for p in a.operator.call("GET", "/v1/recovery/plans").json()["plans"]} | {mine}
    for t in (x for x in only_b if x not in seen):
        part = "plans" if t[:2] == "RP" else "batches"
        assert a.operator.call("POST", f"/v1/recovery/{part}/{t}/apply").status_code == 404
        assert a.approver.call("POST", f"/v1/recovery/{part}/{t}/reject", {}).status_code == 404
        assert a.approver.call("POST", f"/v1/recovery/{part}/{t}/approve", a.approver.signed(t, "a" * 64)).status_code == 404
    assert a.operator.call("POST", f"/v1/jobs/{job}/cancel").status_code == 404
    # The answer for what another customer has is the same as for what nobody has.
    x, y = (a.operator.call("GET", f"/v1/jobs/{n}").json() for n in (job, 999_999))
    assert {k: v for k, v in x.items() if k != "request_id"} == {k: v for k, v in y.items() if k != "request_id"} | {"detail": x["detail"]}


@pytest.mark.parametrize("role", ["api", "worker"])
def test_s1_the_database_holds_when_the_program_forgets_the_customer(w, role):
    a, b = w.ready("Customer A"), w.ready("Customer B")
    b.gtm.batch(2, fails=(2,))
    b.planned()
    conn = w.pg.connect(a.tenant, role)()
    readable = {"people": "id", "policy_versions": "id", "connections": "service", "allowed_targets": "target", "audit_log": "id", "jobs": "id", "recovery_plans": "id", "recovery_events": "id", "tenants": "id"}
    for table, column in readable.items():
        whose = "id" if table == "tenants" else "tenant"
        assert {r[0] for r in conn.execute(f"select {whose} from {table}")} <= {a.tenant}, table
        assert conn.execute(f"select {column} from {table} where {whose} = ?", (b.tenant,)).fetchall() == []
    conn.begin()
    with pytest.raises(psycopg2.Error):
        conn.execute("insert into audit_log (tenant, who, what) values (?, 'x', 'y')", (b.tenant,))
    conn.execute("rollback")
    conn.close()


def test_s1_a_worker_never_opens_the_keys_of_another_customer(w):
    a, b = w.ready("Customer A"), w.ready("Customer B")
    for c in (a, b):
        c.gtm.batch(2, fails=(2,))
    ta, tb = a.planned(), b.planned()                       # `services` in server_world checks the key each time
    for c, t in ((a, ta), (b, tb)):
        c.approver.approve(t)
        c.apply(t)
    assert a.gtm.hubspot.writes and len(a.gtm.hubspot.writes) == len(b.gtm.hubspot.writes)


# ------------------------------------------------------------ S2, S3, S7: other people's keys
def test_s2_the_api_can_store_a_key_and_not_read_it(w, c):
    conn = w.pg.connect(c.tenant, "api")()
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        conn.execute("select sealed from connections")
    conn.close()
    assert w.pg.connect(c.tenant, "worker")().execute("select count(*) from connections where sealed <> ''").fetchone()[0] == 2
    assert not hasattr(w.settings.sealer, "open") and not any("rivate" in type(v).__name__ for v in vars(w.settings.sealer).values())


def test_s2_a_key_does_not_open_for_another_customer_service_or_address(tmp_path):
    make_key(tmp_path)
    seal, unlock = Sealer((tmp_path / "worker.pub").read_bytes()), Opener((tmp_path / "worker.key").read_bytes())
    sealed = seal.seal(1, "n8n", "https://a.example.com", {"key": "made-up-secret-key"})
    assert unlock.open(1, "n8n", "https://a.example.com", sealed) == {"key": "made-up-secret-key"}
    lock, text = sealed[:11], sealed[11:]
    assert lock == f"2:{hashlib.sha256((tmp_path / 'worker.pub').read_bytes()).hexdigest()[:8]}:"
    assert "made-up" not in sealed and b"made-up" not in base64.b64decode(text) and seal.seal(1, "n8n", "https://a.example.com", {"key": "made-up-secret-key"}) != sealed
    raw = bytearray(base64.b64decode(text))
    raw[-1] ^= 1
    for args in ((2, "n8n", "https://a.example.com", sealed), (1, "hubspot", "https://a.example.com", sealed), (1, "n8n", "https://evil.example.com", sealed),
                 (1, "n8n", "https://a.example.com", lock + base64.b64encode(raw).decode()), (1, "n8n", "https://a.example.com", lock + "AAAA"), (1, "n8n", "https://a.example.com", "AAAA"),
                 (1, "n8n", "https://a.example.com", ""), (1, "n8n", "https://a.example.com", "2:00000000:" + text)):
        with pytest.raises(DexraflowError) as e:
            unlock.open(*args)
        assert e.value.reason == "key_does_not_open"
    assert (tmp_path / "worker.key").stat().st_mode & 0o077 == 0


def test_s2_a_connection_whose_address_was_changed_in_the_database_sends_nothing(w, c):
    w.pg.sql("update connections set address = 'https://evil.example.com/api/v1' where service = 'n8n'")
    j = c.job(c.operator, "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"})
    assert j["status"] == "failed" and j["result"]["reason"] == "key_does_not_open" and not c.gtm.n8n.calls


def test_s3_no_key_is_in_an_answer_a_table_the_journal_or_a_log(w, c, caplog):
    caplog.set_level("DEBUG")
    answers = []
    ask = w.client.request
    w.client.request = lambda *a, **k: answers.append(r := ask(*a, **k)) or r
    program = w.admin.add_key(c.tenant, c.operator.id, "a program", ["viewer", "operator"])
    t = c.planned()
    c.approver.approve(t)
    c.apply(t)
    w.call(program, "GET", "/v1/connections")
    w.call(program + "x", "GET", "/v1/connections")
    c.admin.call("POST", "/v1/connections", {"service": "n8n", "address": "https://u:made-up-password-1@n8n.example.com", "key": "made-up-n8n-key-that-is-wrong"})
    c.admin.call("POST", "/v1/connections", {"service": "nothing", "address": "x", "key": "made-up-n8n-key-that-is-wrong"})
    everywhere = everything(w) + "".join(r.text + str(r.headers) for r in answers) + caplog.text
    for secret in (f"made-up-n8n-key-{c.tenant}", f"made-up-hubspot-key-{c.tenant}", "made-up-n8n-key-that-is-wrong", "made-up-password-1", program, program.split("_", 3)[3]):
        assert secret not in everywhere, secret[:12]


def test_s7_an_account_belongs_to_one_customer(w, c):
    c.gtm.batch(2, fails=(2,))
    c.planned()                                                              # the worker opened both accounts with this customer's keys
    other = w.ready("Another company")
    other.gtm.batch(2, fails=(2,))
    other.planned()
    for service, address in (("n8n", f"https://n8n{c.tenant}.example.com/api/v1"), ("n8n", f"https://N8N{c.tenant}.example.com:443/api/v1/"), ("hubspot", str(4242000 + c.tenant))):
        r = other.admin.call("POST", "/v1/connections", {"service": service, "address": address, "key": f"made-up-{service}-key-{other.tenant}"})
        assert r.status_code == 201 and {x["service"]: x["confirmed"] for x in other.admin.call("GET", "/v1/connections").json()["connections"]}[service] is False
        before = len(other.gtm.hubspot.writes)
        j = other.job(other.operator, "/v1/recovery/plans", {"policy": other.policy, "execution": "7001"})
        assert j["status"] == "failed" and j["result"]["reason"] == "account_taken" and len(other.gtm.hubspot.writes) == before, (address, j)
        own = f"https://n8n{other.tenant}.example.com/api/v1" if service == "n8n" else str(4242000 + other.tenant)
        other.admin.call("POST", "/v1/connections", {"service": service, "address": own, "key": f"made-up-{service}-key-{other.tenant}"})


# ------------------------------------------------------------ S4, S5: who may approve, and until when
def test_s4_only_a_signed_in_approver_approves(w, c):
    target = c.planned()
    code = c.approver.call("GET", f"/v1/recovery/batches/{target}").json()["code"]
    path, good = f"/v1/recovery/batches/{target}/approve", c.approver.signed(target, code)
    key = w.admin.add_key(c.tenant, c.approver.id, "a program of the approver", ["viewer", "operator"])
    assert w.call(key, "POST", path, good).status_code == 403
    w.pg.sql("update api_keys set roles = '{viewer,operator}'")
    with pytest.raises(psycopg2.errors.CheckViolation):
        w.pg.sql("update api_keys set roles = '{viewer,approver}'")
    with pytest.raises(DexraflowError):
        w.admin.add_key(c.tenant, c.approver.id, "more", ["approver"])
    assert c.admin.call("POST", path, good).status_code == 403 and c.operator.call("POST", path, good).status_code == 403
    now = int(time.time())
    head = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode()
    unsigned = head + "." + c.approver.token().split(".")[1] + "."
    from cryptography.hazmat.primitives.asymmetric import rsa
    others = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for token in (c.approver.token(exp=now - 5), c.approver.token(aud="another-program"), c.approver.token(iss="https://evil.example.com"), c.approver.token(sub="nobody"), c.approver.token(sub=None),
                  c.approver.token(exp=None), c.approver.token(key=others), unsigned, c.approver.token(key="x" * 40, algorithm="HS256"), None, "", "dxk_1_1_" + "a" * 43):
        r = w.call(token, "POST", path, good)
        assert r.status_code == 401, r.text
    for more in ({"by": "Sam Sample"}, {"approver": "p1"}, {"roles": ["approver"]}):
        assert c.approver.call("POST", path, {**good, **more}).status_code == 400
    second = Person(w, c.tenant, "Kim Fictional", ("viewer", "approver"))
    assert second.call("POST", path, good).json()["reason"] == "other_statement"                                 # somebody else's signature
    assert c.approver.call("POST", path, c.approver.signed(target, code, key=second.key)).json()["reason"] == "wrong_signature"
    assert not c.approvals()
    assert c.approver.call("POST", path, good).status_code == 200


def test_s4_nobody_can_give_themselves_a_role(w, c):
    conn = w.pg.connect(c.tenant, "api")()
    for sql in ("update people set roles = '{approver}'", "insert into people (tenant, issuer, subject, name) values (1, 'a', 'b', 'c')", "update api_keys set roles = '{operator}'",
                "insert into allowed_targets (tenant, service, target) values (1, 'hubspot', '1')", "update tenants set four_eyes = false", "delete from people"):
        conn.begin(wait=False)
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            conn.execute(sql)
        conn.execute("rollback")
    conn.close()


def test_s4_whoever_asked_cannot_approve_where_two_people_are_wanted(w):
    c = w.ready()
    w.work()                                                                  # the first look for failures. What it plans, nobody asked for
    c.gtm.batch(3, fails=(2,))
    w.admin.four_eyes(c.tenant, True)
    w.admin.set_roles(c.tenant, c.approver.id, ["viewer", "operator", "approver"])
    j = c.job(c.approver, "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"})
    target = j["result"]["approve_with"]
    assert c.approver.approve(target).json()["reason"] == "own_plan"
    key = w.admin.add_key(c.tenant, c.approver.id, "their program", ["viewer", "operator"])
    c.gtm.batch(3, fails=(3,), eid="7002", started=c.gtm.now - timedelta(minutes=30))
    r = w.call(key, "POST", "/v1/recovery/plans", {"policy": c.policy, "execution": "7002"})
    w.work()
    again = c.operator.call("GET", f"/v1/jobs/{r.json()['id']}").json()["result"]["approve_with"]
    assert c.approver.approve(again).json()["reason"] == "own_plan"                                              # also through a program of theirs
    assert Person(w, c.tenant, "Kim Fictional", ("viewer", "approver")).approve(target).status_code == 200


def test_s5_a_key_that_is_turned_off_stops_its_job_before_the_next_lead(w):
    c = w.ready()
    c.gtm.batch(6, fails=(1, 2, 3, 4, 5, 6))
    target = c.planned()
    c.approver.approve(target)
    key = w.admin.add_key(c.tenant, c.operator.id, "a program", ["viewer", "operator"])
    number = int(key.split("_")[2])
    r = w.call(key, "POST", f"/v1/recovery/batches/{target}/apply")
    ask, seen = c.gtm.hubspot.answer, []

    def answer(method, path, kw):
        if method == "PATCH":
            seen.append(path)
            if len(set(seen)) == 2:
                w.admin.key_off(c.tenant, number)
        return ask(method, path, kw)
    c.gtm.hubspot.answer = answer
    w.work()
    j = c.operator.call("GET", f"/v1/jobs/{r.json()['id']}").json()
    done = [x for x in j["leads"] if x["status"] == "recovered"]
    assert len(done) == 2 and "turned off" in j["result"]["stopped"], j["result"]
    assert w.call(key, "GET", "/v1/me").status_code == 401


def test_s5_a_person_who_is_turned_off_can_do_nothing_and_their_approvals_are_gone(w, c):
    target = c.planned()
    c.approver.approve(target)
    w.admin.turn_off(c.tenant, c.approver.id, w.settings.journal)
    assert c.approver.call("GET", "/v1/me").status_code == 401
    j = c.apply(target)
    assert not c.gtm.hubspot.writes and {x["status"] for x in j["leads"] if x["plan"]} == {"invalidated"}, j
    assert "approver was removed" in json.dumps(j)


def test_s5_an_approver_who_leaves_the_workers_list_counts_no_more(w, c):
    target = c.planned()
    c.approver.approve(target)
    set_approver(w.approvers, c.tenant, c.approver.id, None)
    j = c.apply(target)
    assert not c.gtm.hubspot.writes and "no approver on the worker's list" in json.dumps(j)


# ------------------------------------------------------------ S10, S11, S13
def test_s10_a_customer_who_floods_hinders_nobody_else(tmp_path):
    w = ServerWorld(tmp_path, a_minute=60)
    try:
        a, b = w.ready("Customer A"), w.ready("Customer B")
        codes = [a.operator.call("GET", "/v1/me").status_code for _ in range(90)]
        assert codes.count(429) >= 20 and b.operator.call("GET", "/v1/me").status_code == 200
        limited = next(r for r in (a.operator.call("GET", "/v1/me") for _ in range(50)) if r.status_code == 429)
        assert limited.headers["retry-after"] and limited.json()["retryable"]
    finally:
        w.close()


def test_s10_waiting_jobs_and_sizes_have_a_limit(w, c):
    w.pg.sql("insert into jobs (tenant, kind, request, request_digest) select %s, 'inspect', '{}', 'x' from generate_series(1, 100)", (c.tenant,))
    r = c.operator.call("POST", "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"})
    assert r.status_code == 429 and r.json()["reason"] == "too_many_jobs"
    other = w.ready("Another customer")
    assert other.operator.call("POST", "/v1/recovery/inspect", {"policy": other.policy, "execution": "7001"}).status_code == 202
    assert c.admin.call("POST", "/v1/policies", {"text": "x" * (300 * 1024)}).status_code == 413
    assert c.admin.call("POST", "/v1/policies", {"text": "x" * (70 * 1024)}).status_code == 400

    def endless():
        for _ in range(400):
            yield b"x" * 1024
    r = w.client.post("/v1/policies", content=endless(), headers={"Authorization": f"Bearer {c.admin.token()}"})
    assert r.status_code == 413


@pytest.mark.parametrize("role", ["api", "worker"])
def test_s11_the_audit_log_and_the_history_only_grow(w, c, role):
    c.approver.approve(c.planned())
    conn = w.pg.connect(c.tenant, role)()
    for table in ("audit_log", "recovery_events", "policy_versions"):                          # a purge may take values out of the history, and nothing else
        for sql in (f"delete from {table}", f"update {table} set tenant = tenant", f"truncate {table}"):
            conn.begin(wait=False)
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                conn.execute(sql)
            conn.execute("rollback")
    log = str(conn.execute("select * from audit_log").fetchall())
    conn.close()
    assert "approved" in log and "Sam Sample" in log and "@example.com" not in log


def test_s13_an_invisible_character_is_shown_and_not_carried_out(w):
    c = w.ready()
    c.gtm.batch(2, fails=(2,))
    r = c.approver.call("POST", f"/v1/recovery/batches/{c.planned()}/reject", {"why": "a\x1b[2J\u202eb\u200bc"})
    history = c.operator.call("GET", "/v1/recovery/history").text
    assert not any(x in r.text + history for x in ("\x1b", "\u202e", "\u200b", "\\u001b", "\\u202e", "\\u200b"))


# ------------------------------------------------------------ S15: the server cannot approve by itself
@pytest.fixture
def approved(c):
    target = c.planned()
    plan = c.operator.call("GET", f"/v1/recovery/batches/{target}").json()["plans"][0]["id"]
    return c, target, plan


def put(c, plan, approval_, status="approved"):
    c.world.pg.sql("update recovery_plans set status=%s, approval=%s where tenant=%s and id=%s", (status, json.dumps(approval_), c.tenant, int(plan[3:])))


def row(c, plan):
    p = c.ledger().plan(int(plan[3:]))
    now = c.world.now()
    return p, {"by": "Sam Sample [p1]", "at": now.isoformat(), "digest": p["digest"], "expires_at": (now + timedelta(minutes=30)).isoformat()}


def test_s15_an_approval_that_is_only_written_into_the_database(approved):
    c, target, plan = approved
    p, made_up = row(c, plan)
    for proof in (None, {}, {"statement": "yes", "signature": "yes"}, {"statement": approval.statement(*c.world.identity, c.tenant, plan, p["digest"], f"p{c.approver.id}", c.world.now(), 30), "signature": "-----BEGIN SSH SIGNATURE-----\nAAAA\n-----END SSH SIGNATURE-----\n"}):
        put(c, plan, {**made_up, **({"proof": proof} if proof is not None else {})})
        force(c, plan)
        assert refused(c, plan)["status"] == "invalidated"


def test_s15_an_approver_who_was_added_in_the_database_only(approved):
    c, target, plan = approved
    p, made_up = row(c, plan)
    intruder = Person(c.world, c.tenant, "Kim Intruder", ("viewer", "approver"), listed=False)
    r = intruder.approve(target)
    assert r.status_code == 200                                              # the API and the database believe it
    j = c.apply(target)
    assert not c.gtm.hubspot.writes and {x["status"] for x in j["leads"] if x["plan"]} == {"invalidated"}
    # The approver's own number with the intruder's key does not help either.
    c.world.pg.sql("update people set signing_key=%s where id=%s", (approval.usable_key(intruder.key.with_suffix(".key.pub").read_text()), c.approver.id))
    put(c, plan, {**made_up, "proof": intruder.signed(plan, p["digest"], who=f"p{c.approver.id}")})
    force(c, plan)
    assert refused(c, plan)["status"] == "invalidated"


@pytest.mark.parametrize("what", ["another plan", "another customer", "over", "later", "too long", "older than the plan", "another purpose", "changed", "a list that names it"])
def test_s15_a_real_signature_for_something_else(approved, what):
    c, target, plan = approved
    w, now, me = c.world, c.world.now(), c.approver
    p, made_up = row(c, plan)
    good = me.signed(plan, p["digest"])
    if what == "another plan":
        proof = me.signed("RP-1", p["digest"])
    elif what == "another customer":
        proof = me.signed(plan, p["digest"], tenant=c.tenant + 1)
    elif what == "over":
        proof = me.signed(plan, p["digest"], at=now - timedelta(minutes=31))
    elif what == "later":
        proof = me.signed(plan, p["digest"], at=now + timedelta(minutes=10))
    elif what == "too long":
        proof = me.signed(plan, p["digest"], minutes=23 * 60)
    elif what == "older than the plan":
        w.pg.sql("update recovery_plans set created_at=%s where id=%s", (now.isoformat(), int(plan[3:])))
        proof = me.signed(plan, p["digest"], at=now - timedelta(minutes=5))
    elif what == "another purpose":
        import subprocess
        text = good["statement"]
        (w.folder / "x").write_text(text)
        subprocess.run(["ssh-keygen", "-Y", "sign", "-q", "-f", str(me.key), "-n", "git", str(w.folder / "x")], check=True)
        proof = {"statement": text, "signature": (w.folder / "x.sig").read_text()}
    elif what == "changed":
        proof = {**good, "statement": good["statement"].replace("until: ", "until:  ")}
    else:                                                                     # a signed batch, whose list was changed to hold this plan
        proof = {**me.signed("RB-1", digest([1, [[1, "a" * 64]]])), "plans": [[int(plan[3:]), p["digest"]]]}
    put(c, plan, {**made_up, "proof": proof})
    force(c, plan)
    assert refused(c, plan)["status"] == "invalidated"


def test_s15_a_plan_that_was_changed_after_the_approval(approved):
    c, target, plan = approved
    p, made_up = row(c, plan)
    good = c.approver.signed(plan, p["digest"])
    body = json.loads(json.dumps(p["body"]).replace('"101"', '"102"'))
    assert body != p["body"]
    c.world.pg.sql("update recovery_plans set data=%s, digest=%s where id=%s", (json.dumps(body), digest(body), int(plan[3:])))
    put(c, plan, {**made_up, "digest": digest(body), "proof": good})
    force(c, plan)
    before = list(c.gtm.hubspot.writes)
    c.world.work()
    assert c.gtm.hubspot.writes == before == []


def test_s15_a_cancelled_approval_that_was_set_back(approved):
    c, target, plan = approved
    c.approver.approve(target)
    kept = c.ledger().plan(int(plan[3:]))["approval"]
    r = c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "changed my mind"})
    assert r.status_code == 200 and {p["status"] for p in r.json()["plans"]} == {"cancelled"}
    put(c, plan, kept)
    force(c, plan)
    assert refused(c, plan)["why"] and not c.gtm.hubspot.writes


def test_s15_an_approval_is_good_for_one_time(approved):
    c, target, plan = approved
    c.approver.approve(target)
    kept = c.ledger().plan(int(plan[3:]))["approval"]
    c.apply(target)
    sent = list(c.gtm.hubspot.writes)
    assert sent
    # Everything about it is taken back in the database and in HubSpot, so that only the journal still knows.
    for t in ("recovery_attempts", "recovery_events", "recovery_claims"):
        c.world.pg.sql(f"delete from {t}")
    c.world.pg.sql("update recovery_operations set recovery_state='APPROVED', verification_state='VERIFIED_MISSING'")
    for cid in c.gtm.hubspot.contacts:
        c.gtm.hubspot.contacts[cid] = {"email": c.gtm.hubspot.contacts[cid]["email"]}
    c.gtm.hubspot.tasks.clear()
    put(c, plan, kept)
    force(c, plan)
    refused(c, plan)
    assert c.gtm.hubspot.writes == sent


def test_s15_without_its_journal_or_list_the_worker_writes_nothing_and_the_approval_stands(approved):
    c, target, plan = approved
    c.approver.approve(target)
    for file in (c.world.journal, c.world.approvers):
        away = file.rename(file.with_name("away"))
        j = c.apply(target)
        assert not c.gtm.hubspot.writes and {x["status"] for x in j["leads"] if x["plan"]} == {"approved"}, (file.name, j)
        away.rename(file)
    c.world.settings.journal.add("cancelled", c.tenant, plan="of something else")
    assert [e["what"] for e in c.world.setup.journal.entries(c.tenant)] == ["batch", "cancelled"]
    c.world.journal.write_text("")                                            # somebody emptied it
    c.apply(target)
    assert not c.gtm.hubspot.writes and {p["status"] for p in c.ledger().plans()} == {"approved"}


def test_an_approval_that_expires_while_the_job_waits(approved):
    c, target, plan = approved
    c.approver.approve(target, minutes=10)
    r = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
    c.gtm.now += timedelta(minutes=11)
    c.world.work()
    j = c.operator.call("GET", f"/v1/jobs/{r.json()['id']}").json()
    assert not c.gtm.hubspot.writes and {x["status"] for x in j["leads"] if x["plan"]} == {"expired"}, j


def test_an_approval_that_is_taken_back_in_the_middle_of_a_batch(w):
    c = w.ready()
    c.gtm.batch(4, fails=(1, 2, 3, 4))
    target = c.planned()
    c.approver.approve(target)
    ask, seen = c.gtm.hubspot.answer, []

    def answer(method, path, kw):
        out = ask(method, path, kw)
        if method == "PATCH":
            seen.append(path)
            if len(seen) == 1:
                c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "stop"})
        return out
    c.gtm.hubspot.answer = answer
    j = c.apply(target)
    states = [x["status"] for x in j["leads"] if x["plan"]]
    assert states.count("cancelled") == 3 and len({p for _, p in c.gtm.hubspot.writes if "/contacts/" in p}) == 1, (states, c.gtm.hubspot.writes)


# ------------------------------------------------------------ replays and stale workers
def test_the_same_request_again_is_the_same_job_and_writes_once(approved):
    c, target, plan = approved
    c.approver.approve(target)
    path = f"/v1/recovery/batches/{target}/apply"
    first = c.operator.call("POST", path, idempotency_key="the-same-word-1")
    again = c.operator.call("POST", path, idempotency_key="the-same-word-1")
    assert first.json()["id"] == again.json()["id"]
    c.world.work()
    sent = list(c.gtm.hubspot.writes)
    late = c.operator.call("POST", path, idempotency_key="the-same-word-1")
    assert late.status_code == 202 and late.json()["id"] == first.json()["id"] and late.json()["status"] == "finished"
    assert c.operator.call("POST", "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"}, idempotency_key="the-same-word-1").json()["reason"] == "key_reused"
    assert c.operator.call("POST", path, idempotency_key=None).status_code == 400
    assert c.operator.call("POST", path).json()["reason"] == "not_approved"          # a new request, and nothing is left to do
    c.world.work()
    assert c.gtm.hubspot.writes == sent


def test_an_old_approval_that_is_sent_again_changes_nothing(approved):
    c, target, plan = approved
    code = c.approver.call("GET", f"/v1/recovery/batches/{target}").json()["code"]
    body, path = c.approver.signed(target, code), f"/v1/recovery/batches/{target}/approve"
    assert c.approver.call("POST", path, body).status_code == 200 and c.approver.call("POST", path, body).status_code == 200
    c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {})
    r = c.approver.call("POST", path, body)
    assert r.status_code == 409 and not c.approvals(), r.text


def test_a_worker_that_was_suspended_sends_nothing_after_it_wakes(w):
    c = w.ready()
    c.gtm.batch(4, fails=(1, 2, 3, 4))
    target = c.planned()
    c.approver.approve(target)
    r = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
    ask, sent, asleep = c.gtm.hubspot.answer, [], []

    def answer(method, path, kw):
        if method == "PATCH":
            sent.append((asleep and asleep[-1] or "first", path + str(sorted(kw["json"]["properties"]))))
            if len(sent) == 1:                                                # it sleeps with the first request on its way, and another worker takes over
                asleep.append("second")
                w.pg.sql("update jobs set lease_until = clock_timestamp() - interval '1 second', renewed_at = clock_timestamp() - interval '200 seconds' where status = 'running'")
                c.gtm.now += timedelta(minutes=20)
                w.work(w.worker())
                asleep.append("woke up")
        return ask(method, path, kw)
    c.gtm.hubspot.answer = answer
    w.work()
    assert not [x for x in sent if x[0] == "woke up"], sent
    paths = [p for _, p in sent]
    assert len(paths) == len(set(paths)), "a contact was written twice"
    print(sent, c.operator.call("GET", f"/v1/jobs/{r.json()['id']}").json())


def test_a_worker_that_dies_with_a_request_on_its_way(w):
    from dexraflow.testing.recovery_sim import Crash
    c = w.ready()
    c.gtm.batch(4, fails=(1, 2, 3, 4))
    target = c.planned()
    c.approver.approve(target)
    r = c.operator.call("POST", f"/v1/recovery/batches/{target}/apply")
    ask, seen = c.gtm.hubspot.answer, []

    def answer(method, path, kw):
        out = ask(method, path, kw)
        if method == "PATCH":
            seen.append(path + str(sorted(kw["json"]["properties"])))
            if len(seen) == 2:
                raise Crash()
        return out
    c.gtm.hubspot.answer = answer
    with pytest.raises(Crash):
        w.work()
    w.pg.sql("update jobs set lease_until = clock_timestamp() - interval '1 second' where status = 'running'")
    for _ in range(4):
        w.work(w.worker())
        w.pg.sql("update jobs set not_before = clock_timestamp()")
        c.gtm.now += timedelta(minutes=6)
    j = c.operator.call("GET", f"/v1/jobs/{r.json()['id']}").json()
    assert len(seen) == len(set(seen)), "a contact was written twice"
    print(j["status"], j["result"], [(x["lead"], x["status"], x["why"]) for x in j["leads"]])


_ = (LOGIN_KEY, W, ssh_key)


# ------------------------------------------------------------ S9: the values of leads are only where they are needed
def test_s9_lead_values_are_in_plans_and_results_only_and_go_with_a_purge(w, c, caplog):
    caplog.set_level("DEBUG")
    value = "61.0625"                                                                                # the score of one lead
    c.gtm.batch(3, fails=(2,), leads=[lead(1), lead(2, qualification_score=61.0625), lead(3)])
    t = c.planned()
    c.job(c.operator, "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"})
    c.approver.approve(t)
    c.apply(t)
    c.gtm.batch(3, eid="7002", fails=(1,), leads=[lead(4, qualification_score=61.0625), lead(5), lead(6)])
    c.approver.call("POST", f"/v1/recovery/batches/{c.planned('7002')}/reject", {"why": "MARKED-WORDS"})
    tables = {r[0]: str(w.pg.sql(f"select * from {r[0]}")) for r in w.pg.sql("select tablename from pg_tables where schemaname = current_schema()")}
    assert all(value in tables[name] for name in ("jobs", "recovery_plans", "recovery_operations"))
    kept = {"jobs", "recovery_plans", "recovery_operations", "recovery_batches"}
    assert not [name for name, text in tables.items() if name not in kept and value in text]
    assert value not in caplog.text and value not in w.journal.read_text()
    assert not [x for x in ("lead2@example.com", "lead4@example.com") if x in everything(w) + caplog.text]    # an address is in none of them
    w.pg.sql("update jobs set finished_at = finished_at - interval '200 days' where finished_at is not null")
    c.gtm.now += timedelta(days=200)
    assert W.purge(w.pg.worker, w.pg.schema, c.tenant, 90, lambda: c.gtm.now) > 0
    left = everything(w)
    assert value not in left and "MARKED-WORDS" not in left
    assert {p["status"] for p in c.ledger().plans()} == {"recovered", "rejected"}                                 # what was done is still known, so it is not done again


def test_s9_a_purge_touches_one_customer_and_nothing_recent(w, c):
    b = w.ready("Another customer")
    for x in (b, c):
        x.gtm.batch(3, fails=(2,), leads=[lead(1), lead(2, qualification_score=61.0625), lead(3)])
        x.planned()
    assert W.purge(w.pg.worker, w.pg.schema, c.tenant, 90, lambda: c.gtm.now) == 0
    w.pg.sql("update jobs set finished_at = finished_at - interval '200 days' where finished_at is not null")
    W.purge(w.pg.worker, w.pg.schema, c.tenant, 90, lambda: c.gtm.now + timedelta(days=200))
    assert "61.0625" in str(b.ledger().plans()) and "61.0625" not in str(c.ledger().plans())


# ------------------------------------------------------------ S14: test and production are apart
def test_s14_a_test_server_uses_the_accounts_on_its_list_and_no_other(tmp_path):
    w = ServerWorld(tmp_path, only=frozenset({"n8n:n8n1.example.com", "hubspot:4242001"}))
    try:
        c = w.ready()
        r = c.admin.call("POST", "/v1/connections", {"service": "hubspot", "address": "99887766", "key": "made-up-hubspot-key-9"})
        assert r.status_code == 409 and r.json()["reason"] == "not_on_the_list"
        assert c.admin.call("POST", "/v1/connections", {"service": "n8n", "address": "https://n8n.customer.example.com", "key": "made-up-n8n-key-9"}).status_code == 409
        c.gtm.batch(3, fails=(2,))
        w.setup.only = frozenset({"n8n:n8n1.example.com", "hubspot:4242001"})
        t = c.planned()
        c.approver.approve(t)
        w.setup.only = frozenset({"n8n:n8n1.example.com", "hubspot:1"})                               # the worker looks at its own list, whatever the API let in
        c.apply(t)
        assert not c.gtm.hubspot.writes and c.approvals()
    finally:
        w.close()


def test_s14_nothing_of_a_test_server_counts_on_another_one(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a, b = ServerWorld(tmp_path / "a"), ServerWorld(tmp_path / "b")
    try:
        x, y = a.ready(), b.ready()
        for c in (x, y):
            c.gtm.batch(3, fails=(2,))
            c.planned()
        key = a.admin.add_key(x.tenant, x.operator.id, "a program", ["viewer"])
        assert a.call(key, "GET", "/v1/recovery/plans").status_code == 200 and b.call(key, "GET", "/v1/recovery/plans").status_code == 401
        code = x.approver.call("GET", "/v1/recovery/batches/RB-1").json()["code"]
        assert y.approver.approve("RB-1", x.approver.signed("RB-1", code)).status_code >= 400 and not y.approvals()
        ours, theirs = Opener((a.folder / "worker.key").read_bytes()), b.pg.sql("select address, sealed from connections where service = 'hubspot'")[0]
        with pytest.raises(DexraflowError):
            ours.open(y.tenant, "hubspot", *theirs)
    finally:
        a.close()
        b.close()


@pytest.mark.parametrize("settings", [{}, {"DEXRAFLOW_ENVIRONMENT": "test"}, {"DEXRAFLOW_ENVIRONMENT": "production", "DEXRAFLOW_TEST_ACCOUNTS": "hubspot:1"}, {"DEXRAFLOW_ENVIRONMENT": "prod"}, {"DEXRAFLOW_ENVIRONMENT": "local"}])
def test_s14_a_server_that_does_not_know_which_one_it_is_does_not_start(monkeypatch, settings):
    from dexraflow.server.run import _only
    for name in ("DEXRAFLOW_ENVIRONMENT", "DEXRAFLOW_TEST_ACCOUNTS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(DexraflowError):
        _only(False)


def test_a_program_cannot_take_the_name_of_the_servers_own_look(w):
    """Otherwise a key that may only ask for plans could keep a customer's failures from being found."""
    c = w.ready()
    c.gtm.batch(3, fails=(2,))
    version = w.pg.sql("select max(id) from policy_versions")[0][0]
    for key in (f"look {version + 1}", f"detect:{version + 1}", f"look%20{version + 1}", f"look\t{version + 1}"):
        c.operator.call("POST", "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"}, idempotency_key=key)
    assert not [k for (k,) in w.pg.sql("select idempotency_key from jobs where kind = 'plan'") if " " in k]
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()}).status_code == 201
    w.work()
    assert c.operator.call("GET", "/v1/policies").json()["policies"][0]["last_look"]["looked_at"]
