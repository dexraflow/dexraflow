"""What the operator does: every act is in the audit log, and what takes something away is noted in the journal before it is done."""
import hashlib
import json
import os

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
import psycopg2  # noqa: E402
from batch_world import lead  # noqa: E402
from made_up_s3 import MadeUpS3, S3Error  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from server_world import Person, ServerWorld, ssh_key  # noqa: E402

from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.server import admin as A  # noqa: E402
from dexraflow.server import db  # noqa: E402
from dexraflow.server import journal_s3 as S  # noqa: E402
from dexraflow.server.approvals import Journal  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
WHO = "staff Kim Keeper"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ServerWorld(tmp_path)
    world.environment(monkeypatch)
    yield world
    world.close()


def staff(*args, code=0):
    said = []
    assert A.main([str(x) for x in args], said.append) == code, args
    return "\n".join(said)


def log(w, tenant):
    return w.pg.sql("select who, what, about from audit_log where tenant=%s and who=%s order by id", (tenant, WHO))


def noted(w, tenant):
    return [{k: v for k, v in e.items() if k not in ("at", "tenant", "by")} for e in Journal(w.journal).entries(tenant) if e.get("by") == WHO]


def state(w, *but):
    """Everything that a command could change, but for the marker."""
    return {t: str(w.pg.sql(f"select * from {t} order by 1, 2" + (" , 3" if t == "allowed_targets" else ""))) for t in ("tenants", "people", "api_keys", "allowed_targets", "connections", "invites", "browser_sessions", "audit_log") if t not in but}


# Each act: the command, its line in the audit log, and what the journal holds before it is done
ACTS = {
    "roles": (("roles", "{c}", "{sam}", "--role", "viewer"), ("roles", "p{sam}: viewer"), [{"what": "approver_removed", "person": "p{sam}"}, {"what": "roles", "person": "p{sam}", "roles": ["viewer"]}]),
    "person-off": (("person-off", "{c}", "{sam}"), ("person_off", "p{sam}"), [{"what": "approver_removed", "person": "p{sam}"}, {"what": "person_off", "person": "p{sam}"}]),
    "key-off": (("key-off", "{c}", "{key}"), ("key_off", "key {key}"), [{"what": "key_off", "key": "{key}"}]),
    "forbid": (("forbid", "{c}", "hubspot", "4242"), ("forbidden", "hubspot 4242"), [{"what": "forbidden", "service": "hubspot", "target": "4242"}]),
    "release": (("release", "hubspot", "{account}"), ("released", "hubspot {account}"), [{"what": "released", "service": "hubspot", "account": "{account}"}]),
    "pause": (("pause", "{c}"), ("paused", ""), [{"what": "paused", "on": True}]),
    "four-eyes": (("four-eyes", "{c}", "on"), ("four_eyes_on", ""), [{"what": "four_eyes", "on": True}]),
}
GIVES = {
    "allow": (("allow", "{c}", "hubspot", "777"), ("allowed", "hubspot 777")),
    "resume": (("resume", "{c}"), ("resumed", "")),
    "key": (("key", "{c}", "{jo}", "a program", "--role", "viewer"), ("key_new", "key 2 of p{jo}: viewer")),
    "person": (("person", "{c}", "Nia New", "--issuer", "https://login.example.com", "--subject", "nia", "--role", "viewer"), ("person_new", "p4: viewer")),
    "purge": (("purge", "{c}"), ("purged", "the values of 0 records older than 90 days")),
}


@pytest.fixture
def c(w):
    c = w.ready()
    w.admin.add_key(c.tenant, c.operator.id, "a program", ["viewer"])
    c.gtm.batch(2, fails=(2,))
    c.planned()                                 # the worker opens the accounts
    w.pg.sql("insert into browser_sessions (hash, issuer, subject, label, ends_at) values ('a', 'https://login.example.com', %s, 'x', now() + interval '1 hour'), ('b', 'https://login.example.com', %s, 'x', now() + interval '1 hour')",
             (c.approver.subject, c.operator.subject))
    names = {"c": c.tenant, "sam": c.approver.id, "jo": c.operator.id, "key": w.pg.sql("select id from api_keys")[0][0], "account": w.pg.sql("select account from connections where service='hubspot'")[0][0]}

    def fill(x):
        if isinstance(x, (list, tuple)):
            return type(x)(fill(y) for y in x)
        if isinstance(x, dict):
            return {k: fill(v) for k, v in x.items()}
        out = x.format(**names) if isinstance(x, str) else x
        return names["key"] if x == "{key}" else out
    c.fill = fill
    return c


@pytest.mark.parametrize("act", ACTS)
def test_what_takes_something_away_is_in_the_journal_and_the_audit_log(w, c, act):
    command, line, notes = (c.fill(x) for x in ACTS[act])
    staff(*command)
    assert log(w, c.tenant)[-1] == (WHO, *line) and noted(w, c.tenant) == notes
    assert w.guard().look() == "" and int(db.about(w.pg.owner, w.pg.schema)["marker"]) == 1      # a backup from before it is known as one


@pytest.mark.parametrize("act", GIVES)
def test_what_gives_something_is_in_the_audit_log(w, c, act):
    command, line = (c.fill(x) for x in GIVES[act])
    staff(*command)
    assert log(w, c.tenant)[-1] == (WHO, *line) and not noted(w, c.tenant)


@pytest.mark.parametrize("act", ACTS)
def test_nothing_is_taken_away_that_cannot_be_noted(w, c, act, monkeypatch):
    """The other way round a backup would bring it back, and nobody would know."""
    before, real = state(w), Journal._add
    monkeypatch.setattr(Journal, "_add", lambda self, tenant, note, unless: real(self, tenant, note, unless) if tenant == 0 else (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
    staff(*c.fill(ACTS[act][0]), code=2)
    assert state(w) == before


@pytest.mark.parametrize("how, path, note, table", [("DELETE", "/v1/connections/hubspot", {"what": "disconnected", "service": "hubspot"}, "connections"), ("POST", "/v1/policies/{policy}/disable", {"what": "policy_off", "policy": "{policy}"}, "policy_versions")])
def test_what_an_admin_takes_away_in_the_api_is_noted_first_too(w, c, how, path, note, table, monkeypatch):
    fill = lambda x: x.replace("{policy}", c.policy)      # noqa: E731
    before = str(w.pg.sql(f"select * from {table} order by 1, 2"))
    with monkeypatch.context() as m:
        m.setattr(Journal, "_add", lambda *a: (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
        assert c.admin.call(how, fill(path)).status_code >= 400
    assert str(w.pg.sql(f"select * from {table} order by 1, 2")) == before
    assert c.admin.call(how, fill(path)).status_code == 200
    e = next(e for e in Journal(w.journal).entries(c.tenant) if e["what"] == note["what"])
    assert {k: e[k] for k in note} == {k: fill(v) for k, v in note.items()} and str(w.pg.sql(f"select * from {table} order by 1, 2")) != before


@pytest.mark.parametrize("act", [*ACTS, "allow", "resume", "key", "person"])
def test_nothing_is_done_without_its_line_in_the_audit_log(w, c, act, monkeypatch):
    before = state(w)
    monkeypatch.setattr(A.Admin, "_audit", lambda *a: (_ for _ in ()).throw(psycopg2.errors.DiskFull("made up")))
    staff(*c.fill({**ACTS, **GIVES}[act][0]), code=2)
    assert state(w) == before


@pytest.mark.parametrize("command", [("roles", "99", "{sam}"), ("person-off", "99", "{sam}"), ("person-off", "{c}", "99"), ("key-off", "99", "{key}"), ("key-off", "{c}", "99"), ("release", "hubspot", "1"), ("pause", "99"), ("resume", "99"),
                                     ("four-eyes", "99", "on"), ("company", "{c}", "99"), ("company", "{c}", "{c}"), ("person", "99", "X", "--issuer", "i", "--subject", "s"), ("customer", "X", "Y"), ("key", "{c}", "99", "x")])
def test_a_wrong_number_changes_nothing_and_leaves_no_note(w, c, command):
    before, notes = state(w), w.journal.read_text()
    if command[0] == "customer":
        with pytest.raises(SystemExit):
            staff(*command)
    else:
        staff(*c.fill(command), code=2)
    assert state(w) == before and w.journal.read_text() == notes


@pytest.mark.parametrize("missing", ["STAFF", "JOURNAL", "OWNER_DSN"])
def test_no_command_without_a_name_and_a_journal(w, c, missing, monkeypatch, capsys):
    monkeypatch.delenv(f"DEXRAFLOW_{missing}")
    before = state(w)
    staff("pause", c.tenant, code=2)
    assert f"DEXRAFLOW_{missing} is not set" in capsys.readouterr().err and state(w) == before
    monkeypatch.setenv("DEXRAFLOW_STAFF", "Kim\x1b[31m")
    if missing == "STAFF":
        staff("pause", c.tenant, code=2)


def test_a_person_who_is_off_has_no_session_left(w, c):
    staff("person-off", c.tenant, c.approver.id)
    assert w.pg.sql("select hash from browser_sessions") == [("b",)] and c.approver.call("GET", "/v1/me").status_code in (401, 403)


def test_the_act_was_done_also_when_no_marker_can_be_set(w, c, monkeypatch, capsys):
    monkeypatch.setattr(A.Guard, "mark", lambda self: (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
    staff("pause", c.tenant)
    assert "no new marker" in capsys.readouterr().err and w.pg.sql("select paused from tenants") == [(True,)]


# ------------------------------------------------------------ a job goes on only while its person may still ask for it
def test_a_job_ends_when_its_person_loses_the_role(w):
    c = w.ready()
    c.gtm.batch(5, fails=(1, 2, 3, 4, 5), goes_on=True)
    target = c.planned()
    assert c.approver.approve(target).status_code == 200
    add, n = c.gtm.hubspot.answer, []

    def answer(method, path, kw):
        if method in ("PATCH", "POST") and "search" not in path and "batch/read" not in path and not n:
            n.append(1)
            staff("roles", c.tenant, c.operator.id, "--role", "viewer")
        return add(method, path, kw)
    c.gtm.hubspot.answer = answer
    j = c.apply(target)
    assert n and "lost the role" in j["result"]["stopped"], j
    states = [p["status"] for p in c.ledger().plans()]
    assert states.count("approved") >= 3, states


def test_rejecting_a_batch_is_one_note_for_the_whole_batch(w):
    """In S3 each note is a request. A hundred of them one after the other would take longer than whoever asked waits."""
    c = w.ready()
    c.gtm.batch(12, fails=tuple(range(1, 13)), goes_on=True)
    target = c.planned()
    before = len(w.journal.read_text().splitlines())
    assert c.approver.call("POST", f"/v1/recovery/batches/{target}/reject").status_code in (200, 202)
    assert len(w.journal.read_text().splitlines()) == before + 1
    assert {e["target"] for e in Journal(w.journal).entries(c.tenant) if e["what"] == "cancelled"} == {target, *(f"RP-{p['id']}" for p in c.ledger().plans())} and len(c.ledger().plans()) == 12


# ------------------------------------------------------------ what customers share, and who may come
def test_two_customers_of_one_company_get_one_number(w):
    a, b, other, last = (w.pg.tenant(x) for x in "ABCD")
    staff("company", a, b)
    staff("company", b, other)
    assert w.pg.sql("select id, company from tenants order by id") == [(a, a), (b, a), (other, a), (last, None)]
    assert log(w, a) == [(WHO, "company", f"the same as customer {b}")] and len(log(w, b)) == 2
    e = w.pg.tenant("E")
    staff("company", last, e)
    staff("company", a, last, code=2)               # that would join four customers, and two were named
    assert w.pg.sql("select company from tenants where id=%s", (last,)) == [(last,)]


def test_an_invite_is_shown_once_and_stored_as_its_fingerprint(w):
    code = staff("invite", "for Example Ltd", "--days", "3")
    row, = w.pg.sql("select hash, note, ends_at - now() between interval '2 days' and interval '3 days', used_at from invites")
    assert row == (hashlib.sha256(code.encode()).hexdigest(), "for Example Ltd", True, None) and len(code) >= 32
    assert noted(w, 0) == [{"what": "staff", "did": "invite", "about": "for Example Ltd"}] and code not in w.journal.read_text() and code not in str(state(w))
    for days in ("0", "91"):
        staff("invite", "x", "--days", days, code=2)
    assert staff("invite", "again") != code


def test_who_can_make_a_project_is_the_operators_to_say(w):
    about = lambda: db.about(w.pg.owner, w.pg.schema)      # noqa: E731
    assert about()["signup"] == "off"
    staff("signup", "invite")
    staff("signup", "open", "--a-day", "5")
    assert (about()["signup"], about()["signup_a_day"]) == ("open", "5") and [e["about"] for e in noted(w, 0)] == ["invite", "open"]
    staff("signup", "open", "--a-day", "-1", code=2)
    with pytest.raises(SystemExit):
        staff("signup", "all")


# ------------------------------------------------------------ the worker's own list
def test_whose_key_was_put_on_the_list_is_noted_in_both_places(w):
    c = w.ready()
    key = ssh_key(w.folder, "another").with_suffix(".key.pub")
    staff("approver", c.tenant, c.approver.id, "--signing-key", key)
    by_ssh = __import__("subprocess").run(["ssh-keygen", "-l", "-f", str(key)], capture_output=True, text=True, check=True).stdout.split()[1]
    assert noted(w, c.tenant)[-1] == {"what": "approver_listed", "person": f"p{c.approver.id}", "fingerprint": by_ssh}
    assert log(w, c.tenant)[-1] == (WHO, "approver_listed", f"p{c.approver.id} {by_ssh}")
    staff("approver", c.tenant, c.approver.id, "--remove")
    assert noted(w, c.tenant)[-1]["fingerprint"] == "" and log(w, c.tenant)[-1][1] == "approver_unlisted"
    before, notes = w.approvers.read_text(), w.journal.read_text()
    staff("approver", 99, c.approver.id, "--signing-key", key, code=2)
    staff("approver", c.tenant, c.approver.id, "--signing-key", key, "--remove", code=2)
    assert w.approvers.read_text() == before and w.journal.read_text() == notes


def test_the_approver_of_a_customer_who_was_deleted_comes_off_the_list_too(w):
    c = w.ready("Customer A")
    staff("remove-customer", c.tenant, "--yes-delete", "Customer A")
    key = ssh_key(w.folder, "another").with_suffix(".key.pub")
    staff("approver", c.tenant, c.approver.id, "--signing-key", key, code=2)                    # nobody is added to them any more
    assert f"p{c.approver.id}" in w.approvers.read_text()
    staff("approver", c.tenant, c.approver.id, "--remove")
    assert f"p{c.approver.id}" not in w.approvers.read_text() and noted(w, c.tenant)[-1] == {"what": "approver_listed", "person": f"p{c.approver.id}", "fingerprint": ""}
    staff("approver", c.tenant, c.approver.id, "--remove", code=2)                              # nobody is there


def test_the_list_is_not_changed_when_it_cannot_be_noted(w, monkeypatch):
    c = w.ready()
    before = w.approvers.read_text()
    real = Journal._add
    monkeypatch.setattr(Journal, "_add", lambda self, tenant, note, unless: real(self, tenant, note, unless) if tenant == 0 else (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
    staff("approver", c.tenant, c.approver.id, "--remove", code=2)
    assert w.approvers.read_text() == before and not log(w, c.tenant)


# ------------------------------------------------------------ everything in S3
def test_a_server_whose_journal_and_list_are_in_s3(w, monkeypatch, tmp_path):
    s3 = MadeUpS3()
    monkeypatch.setattr(S, "client", lambda: s3)
    monkeypatch.setenv("DEXRAFLOW_JOURNAL", "s3://made-up-bucket/journal")
    monkeypatch.setenv("DEXRAFLOW_APPROVERS", "s3://made-up-bucket/approvers.json")
    monkeypatch.setenv("DEXRAFLOW_ENVIRONMENT", "test")
    w.pg.sql(f"drop schema {w.pg.schema} cascade")
    w.pg.sql(f"create schema {w.pg.schema}")
    folder = tmp_path / "new"
    said = staff("init", folder)
    assert sorted(x.name for x in folder.iterdir()) == ["worker.key", "worker.pub"] and "s3://made-up-bucket/approvers.json" in said
    monkeypatch.setenv("DEXRAFLOW_WORKER_PUB", str(folder / "worker.pub"))
    about = db.about(w.pg.owner, w.pg.schema)
    whose, = S.open_journal("s3://made-up-bucket/journal").entries(0)
    assert (whose["what"], whose["id"], whose["environment"], whose["by"]) == ("server", about["server"], "test", WHO)
    n = int(staff("customer", "Customer A").split()[-1])
    person = Person(w, n, "Sam Sample", ("approver",), listed=False)
    staff("approver", n, person.id, "--signing-key", person.key.with_suffix(".key.pub"))
    assert list(json.loads(S.open_file("s3://made-up-bucket/approvers.json").read_text())[str(n)]) == [f"p{person.id}"]
    staff("init", tmp_path / "again", code=2)              # the list and the journal are there already, and stay
    assert str(n) in json.loads(S.open_file("s3://made-up-bucket/approvers.json").read_text())


def test_init_in_a_cloud_can_be_run_again(w, monkeypatch):
    s3 = MadeUpS3()
    monkeypatch.setattr(S, "client", lambda: s3)
    for name, value in {"JOURNAL": "s3://made-up-bucket/journal", "APPROVERS": "s3://made-up-bucket/approvers.json", "KMS_KEY": "alias/made-up"}.items():
        monkeypatch.setenv(f"DEXRAFLOW_{name}", value)
    s3.trouble["put"] = [None, "lost after"]               # the answer to the list of approvers
    assert "was there already" not in staff("init")
    S.open_file("s3://made-up-bucket/approvers.json").replace('{"1": {}}', MadeUpS3.etag(b"{}"))
    assert "s3://made-up-bucket/approvers.json was there already" in staff("init")
    assert S.open_file("s3://made-up-bucket/approvers.json").read_text() == '{"1": {}}'
    s3.put_object(Bucket="made-up-bucket", Key="approvers.json", Body=b"[]", ChecksumAlgorithm="SHA256")
    staff("init", code=2)                                   # something is there, and it is no list


def in_s3(w, monkeypatch, **notes):
    """The journal of this server is in S3, and so long that no look at it ends in time: `notes` more of the server, and of the customer."""
    s3, was = MadeUpS3(), Journal(w.journal)
    j = S.S3Journal(s3, "made-up-bucket", "journal")
    monkeypatch.setattr(S, "client", lambda: s3)
    monkeypatch.setenv("DEXRAFLOW_JOURNAL", "s3://made-up-bucket/journal")
    for t in (0, *was.tenants()):
        for e in was.entries(t):
            j.add(**{k: v for k, v in e.items() if k != "at"})
    for t, n in notes.items():
        for i in range(n):
            j.add("made up", int(t[1:]), n=i)
    monkeypatch.setattr(S, "PORTION", 4)
    monkeypatch.setattr(S, "WAIT", 0.0)
    return s3


@pytest.mark.parametrize("whose", ["t0", "t1"])
def test_every_command_works_with_a_journal_of_years(w, monkeypatch, whose, capsys):
    a, b = w.ready("Customer A"), w.ready("Customer B")
    assert (a.tenant, b.tenant) == (1, 2)
    in_s3(w, monkeypatch, **{whose: 30})
    with pytest.raises(DexraflowError, match="still being read"):
        S.open_journal("s3://made-up-bucket/journal").entries(int(whose[1:]))
    key = w.pg.sql("insert into api_keys (tenant, person, name, hash, roles, expires_at) values (%s, %s, 'x', 'x', '{viewer}', now()) returning id", (a.tenant, a.operator.id))[0][0]
    account = w.pg.sql("update connections set confirmed_at=now() where tenant=%s and service='hubspot' returning account", (a.tenant,))[0][0]
    for command in (("pause", 1), ("resume", 1), ("four-eyes", 1, "on"), ("key-off", 1, key), ("roles", 1, a.admin.id, "--role", "viewer"), ("forbid", 1, "hubspot", "4242"), ("release", "hubspot", account),
                    ("approver", 1, a.approver.id, "--remove"), ("person-off", 1, a.operator.id), ("forget", 1, 1002), ("purge", 1), ("signup", "off"), ("daily",), ("upgrade",), ("restored",), ("checked",),
                    ("remove-customer", 1, "--yes-delete", "Customer A")):
        staff(*command)
    assert capsys.readouterr().err == "" and w.pg.sql("select id from tenants") == [(b.tenant,)]
    monkeypatch.setattr(S, "SAY_EVERY", 0.0)
    staff("restored")
    assert "The journal of approvals is still being read: " in capsys.readouterr().err


@pytest.mark.parametrize("command", [("approver", "1", "{sam}", "--remove"), ("remove-customer", "1", "--yes-delete", "Customer A")])
def test_a_long_journal_is_read_before_the_customer_is_locked(w, monkeypatch, command):
    """That takes minutes, in which nobody else could do anything for this customer."""
    a, tried = w.ready("Customer A"), []
    s3 = in_s3(w, monkeypatch, t1=30)

    def free(what, kw):
        if what == "get" and f"{1:020d}" in kw["Key"]:
            tried.append(w.pg.sql("select id from tenants for update nowait"))
    s3.before = free
    monkeypatch.setattr(S, "TOGETHER", 1)
    staff(*(x.format(sam=a.approver.id) for x in command))
    assert len(tried) >= 30


def test_somebody_is_taken_off_the_list_although_the_answer_got_lost(w, monkeypatch):
    c, s3 = w.ready(), MadeUpS3()
    monkeypatch.setattr(S, "client", lambda: s3)
    monkeypatch.setenv("DEXRAFLOW_APPROVERS", "s3://made-up-bucket/approvers.json")
    S.open_file("s3://made-up-bucket/approvers.json").replace(w.approvers.read_text(), None)
    s3.trouble["put"] = ["lost after"]
    staff("approver", c.tenant, c.approver.id, "--remove")
    assert log(w, c.tenant) == [(WHO, "approver_unlisted", f"p{c.approver.id}")]


def test_init_makes_a_server_that_can_start_and_never_a_second_one_over_it(w, monkeypatch, tmp_path):
    w.pg.sql(f"drop schema {w.pg.schema} cascade")
    w.pg.sql(f"create schema {w.pg.schema}")
    for name in ("JOURNAL", "APPROVERS"):
        monkeypatch.delenv(f"DEXRAFLOW_{name}")
    folder = tmp_path / "new"
    staff("init", folder)
    assert sorted(x.name for x in folder.iterdir()) == ["approvers.json", "journal", "worker.key", "worker.pub"]
    monkeypatch.setenv("DEXRAFLOW_JOURNAL", str(folder / "journal"))
    monkeypatch.setenv("DEXRAFLOW_WORKER_PUB", str(folder / "worker.pub"))
    monkeypatch.setenv("DEXRAFLOW_APPROVERS", str(folder / "approvers.json"))
    staff("customer", "Customer A")
    text = (folder / "worker.key").read_bytes()
    staff("init", folder, code=2)
    assert (folder / "worker.key").read_bytes() == text


def test_upgrade_notes_whose_the_journal_is(w, monkeypatch, tmp_path):
    """A server of the first version has a journal without that note, and does not start before."""
    (tmp_path / "old").write_text(json.dumps({"at": "2026-12-01T09:00:00+00:00", "what": "cancelled", "tenant": 1, "target": "RP-1", "plan": "x"}) + "\n")
    monkeypatch.setenv("DEXRAFLOW_JOURNAL", str(tmp_path / "old"))
    staff("customer", "Customer A", code=2)
    staff("upgrade")
    staff("upgrade")
    j = Journal(tmp_path / "old")
    assert [e["what"] for e in j.entries(0)] == ["server"] and len(j.entries(1)) == 1
    staff("customer", "Customer A")


def test_every_part_names_the_workers_key_the_same_way(w, monkeypatch):
    pub, key, older = w.folder / "worker.pub", w.folder / "worker.key", w.folder / "older"
    older.write_bytes(b"0" * 32)
    says = A.worker_key()
    assert says == hashlib.sha256(pub.read_bytes()).hexdigest()[:8]
    monkeypatch.delenv("DEXRAFLOW_WORKER_PUB")
    assert A.worker_key() == ""
    monkeypatch.setenv("DEXRAFLOW_WORKER_KEY", f"{key}:{older}")            # the newest first
    assert A.worker_key() == says
    monkeypatch.setenv("DEXRAFLOW_KMS_KEY", "alias/made-up")
    assert A.worker_key() not in ("", says)


# ------------------------------------------------------------ a customer who leaves
def test_a_customer_is_removed_whole_and_nobody_else(w):
    a, b = w.ready("Customer A"), w.ready("Customer B")
    for c in (a, b):
        c.gtm.batch(2, fails=(2,), leads=[lead(1), lead(2)])
        target = c.planned()
        assert c.approver.approve(target).status_code == 200 and c.apply(target)["status"] == "finished"
        w.pg.sql("insert into browser_sessions (hash, issuer, subject, label, ends_at) values (%s, 'https://login.example.com', %s, 'x', now() + interval '1 hour')", (str(c.tenant), c.operator.subject))
    count = lambda t: {n: w.pg.sql(f"select count(*) from {n} where {'id' if n == 'tenants' else 'tenant'} = %s", (t,))[0][0]      # noqa: E731
                       for n, in w.pg.sql("select table_name from information_schema.columns where table_schema = current_schema() and column_name = 'tenant' union select 'tenants'")}
    theirs = count(b.tenant)
    staff("remove-customer", a.tenant, "--yes-delete", "Customer B", code=2)
    staff("remove-customer", a.tenant, "--yes-delete", "customer a", code=2)
    with pytest.raises(SystemExit):
        staff("remove-customer", a.tenant)
    assert count(a.tenant)["recovery_plans"] == 2 and not noted(w, a.tenant)
    w.pg.sql("update jobs set status='running', lease_until=now() + interval '1 minute' where tenant=%s and kind='apply'", (a.tenant,))
    staff("remove-customer", a.tenant, "--yes-delete", "Customer A", code=2)
    assert count(a.tenant)["people"] == 3 and not noted(w, a.tenant)
    w.pg.sql("update jobs set status='finished', lease_until=null where tenant=%s and kind='apply'", (a.tenant,))
    staff("remove-customer", a.tenant, "--yes-delete", "Customer A")
    assert not any(count(a.tenant).values()) and count(b.tenant) == theirs, count(a.tenant)
    assert w.pg.sql("select hash from browser_sessions") == [(str(b.tenant),)] and noted(w, a.tenant) == [{"what": "customer_removed"}]
    assert a.admin.call("GET", "/v1/me").status_code in (401, 403) and b.admin.call("GET", "/v1/me").status_code == 200


def test_a_removal_that_failed_is_not_repeated_after_a_restore(w, monkeypatch):
    """The customer goes on working, and nobody can take a note back."""
    a, b = w.ready("Customer A"), w.ready("Customer B")
    monkeypatch.setattr(A, "remove", lambda *x: (_ for _ in ()).throw(psycopg2.OperationalError("made up")))
    staff("remove-customer", a.tenant, "--yes-delete", "Customer A", code=2)
    monkeypatch.undo()
    w.environment(monkeypatch)
    assert not noted(w, a.tenant) and a.admin.call("GET", "/v1/me").status_code == 200
    real = Journal._add
    monkeypatch.setattr(Journal, "_add", lambda self, tenant, note, unless: real(self, tenant, note, unless) if tenant == 0 else (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
    staff("remove-customer", a.tenant, "--yes-delete", "Customer A", code=2)            # without the note nothing is deleted
    monkeypatch.setattr(Journal, "_add", real)
    staff("restored")
    assert w.pg.sql("select id from tenants order by id") == [(a.tenant,), (b.tenant,)]


def test_a_removal_that_was_noted_and_not_done_says_so(w, monkeypatch, capsys):
    """S3 takes the note, its answer is lost, and S3 is away for the next seconds."""
    w.environment(monkeypatch)
    c, s3 = w.ready(), in_s3(w, monkeypatch)
    monkeypatch.setattr(S, "WAIT", 0.3)
    put = s3.put_object

    def lost(**kw):
        if b"customer_removed" in kw["Body"]:
            s3.trouble["put"], s3.trouble["list"] = ["lost after"], [S3Error(503, "SlowDown")] * 50
        return put(**kw)
    monkeypatch.setattr(s3, "put_object", lost)
    assert A.main(["remove-customer", str(c.tenant), "--yes-delete", "Made-up customer"], print) == 2
    said = capsys.readouterr().err
    assert "Nothing was" not in said and "the next `restored` deletes a customer who is still there" in said and "Run this again" in said
    assert c.admin.call("GET", "/v1/me").status_code == 200
    s3.trouble["list"] = []
    monkeypatch.setattr(s3, "put_object", put)
    assert A.main(["remove-customer", str(c.tenant), "--yes-delete", "Made-up customer"], print) == 0 and w.pg.sql("select 1 from tenants") == []


class NoAnswer(psycopg2.extensions.connection):
    """The commit is done, or not, and its answer is lost."""
    done = True

    def __exit__(self, kind, value, trace):
        if kind is None:
            self.commit() if NoAnswer.done else self.rollback()
            raise psycopg2.OperationalError("made up: no answer to the commit")
        return super().__exit__(kind, value, trace)


@pytest.mark.parametrize("done", [True, False])
def test_a_removal_whose_answer_was_lost_can_be_run_again(w, monkeypatch, capsys, done):
    w.environment(monkeypatch)
    c, said, read = w.ready(), [], A.Admin._read
    w.pg.sql("update connections set kind='oauth' where service='hubspot'")
    monkeypatch.setattr(NoAnswer, "done", done)
    with monkeypatch.context() as m:
        m.setattr(A.Admin, "_read", lambda self, t: (read(self, t), m.setattr(db, "open_to", lambda dsn: psycopg2.connect(dsn, connection_factory=NoAnswer))))
        assert A.main(["remove-customer", str(c.tenant), "--yes-delete", "Made-up customer"], said.append) == 2 and said == []
    assert "Run this again" in capsys.readouterr().err and (w.pg.sql("select 1 from tenants") == []) == done
    for _ in range(2):                                      # and once more does no harm
        said.clear()
        assert A.main(["remove-customer", str(c.tenant), "--yes-delete", "Made-up customer"], said.append) == 0
        assert A.LOGIN_LEFT in said[-1] and w.pg.sql("select 1 from tenants") == []
    assert A.main(["remove-customer", str(c.tenant + 1), "--yes-delete", "Made-up customer"], print) == 2      # somebody who never was


@pytest.mark.parametrize("where", ["S3", "a file"])
def test_a_clear_no_of_the_journal_leaves_nothing_open(w, monkeypatch, capsys, where):
    w.environment(monkeypatch)
    c = w.ready()
    if where == "S3":
        in_s3(w, monkeypatch).trouble["put"] = [S3Error(403, "AccessDenied")]
    else:
        w.journal.chmod(0o400)
    assert A.main(["remove-customer", str(c.tenant), "--yes-delete", "Made-up customer"], print) == 2
    w.journal.chmod(0o600)
    said = capsys.readouterr().err
    assert "Nothing was written" in said and "can be in the journal" not in said and c.admin.call("GET", "/v1/me").status_code == 200


def test_the_workers_key_is_not_exchanged_for_itself(w, monkeypatch, capsys, tmp_path):
    """The setting still names the old one: that must not look as if it were done."""
    from dexraflow.server.vault import make_key
    w.environment(monkeypatch)
    w.ready()
    assert A.main(["upgrade", "--new-worker-key"], print) == 2 and "names this key of the worker already" in capsys.readouterr().err
    make_key(tmp_path / "new")                              # it makes the folder
    old, said = os.environ["DEXRAFLOW_WORKER_PUB"], []
    monkeypatch.setenv("DEXRAFLOW_WORKER_PUB", str(tmp_path / "new" / "worker.pub"))
    assert A.main(["upgrade", "--new-worker-key"], said.append) == 0 and "before" not in said[0]
    monkeypatch.setenv("DEXRAFLOW_WORKER_PUB", old)           # another window of the shell, which still has the old one
    assert A.main(["pause", "1"], print) == 2 and "DEXRAFLOW_WORKER_PUB names the new one here too" in capsys.readouterr().err
    assert A.main(["upgrade", "--new-worker-key"], said.append) == 0 and "goes back to it" in said[1]


def test_a_new_key_of_the_worker_whose_note_was_not_confirmed_comes_to_an_end(w, monkeypatch, capsys, tmp_path):
    """"Do it again, until it ends without an error" never ended: a key that the journal names already is an error too."""
    from dexraflow.server.vault import make_key
    w.environment(monkeypatch)
    w.ready()
    s3 = in_s3(w, monkeypatch)
    monkeypatch.setattr(S, "WAIT", 0.3)
    make_key(tmp_path / "new")
    monkeypatch.setenv("DEXRAFLOW_WORKER_PUB", str(tmp_path / "new" / "worker.pub"))
    put = s3.put_object

    def lost(**kw):
        s3.trouble["put"], s3.trouble["list"] = ["lost after"], [S3Error(503, "SlowDown")] * 50
        return put(**kw)
    with monkeypatch.context() as m:
        m.setattr(s3, "put_object", lost)
        assert A.main(["upgrade", "--new-worker-key"], print) == 2
    said = capsys.readouterr().err
    assert "Run this again. When it then says that the journal names this key already, it was: go on." in said and "until it ends without an error" not in said
    s3.trouble["list"] = []
    assert A.main(["upgrade", "--new-worker-key"], print) == 2
    said = capsys.readouterr().err
    assert "The journal names this key of the worker already, since 20" in said and "(by staff Kim Keeper)" in said and "If that is the new one, this was done before: go on" in said
    assert A.main(["pause", "1"], print) == 0


def test_the_setting_that_counts_is_the_one_that_is_named(w, monkeypatch, capsys):
    """The key service is looked at first. To change DEXRAFLOW_WORKER_PUB would not have helped."""
    w.environment(monkeypatch, KMS_KEY="arn:aws:kms:eu-central-1:111122223333:key/made-up")
    w.ready()
    assert A.main(["pause", "1"], print) == 2
    said = capsys.readouterr().err
    assert "DEXRAFLOW_KMS_KEY names the new one here too" in said and "WORKER_PUB" not in said
    monkeypatch.delenv("DEXRAFLOW_KMS_KEY")
    monkeypatch.delenv("DEXRAFLOW_WORKER_PUB")
    from dexraflow.server.vault import make_key
    make_key(w.folder / "other")
    monkeypatch.setenv("DEXRAFLOW_WORKER_KEY", str(w.folder / "other" / "worker.key"))
    assert A.main(["pause", "1"], print) == 2 and "DEXRAFLOW_WORKER_KEY names the new one here too" in capsys.readouterr().err


@pytest.mark.parametrize("what", ["pause", "key-off", "person-off"])
def test_a_note_whose_answer_was_lost_is_not_called_nothing(w, monkeypatch, capsys, what):
    w.environment(monkeypatch)
    c, s3 = w.ready(), in_s3(w, monkeypatch)
    w.admin.add_key(c.tenant, c.operator.id, "our program", ["viewer"])
    monkeypatch.setattr(S, "WAIT", 0.3)
    put, had = s3.put_object, []

    def lost(**kw):
        had.append(kw["Key"])
        s3.trouble["put"], s3.trouble["list"] = ["lost after"], [S3Error(503, "SlowDown")] * 50
        return put(**kw)
    monkeypatch.setattr(s3, "put_object", lost)
    assert A.main([what, str(c.tenant), *([] if what == "pause" else ["1"])], print) == 2 and had
    said = capsys.readouterr().err
    assert "It is not known whether this was noted" in said and "Nothing was" not in said


def test_a_journal_that_only_grows_keeps_a_note_that_failed_too_late(w, monkeypatch):
    """The disk fails after the line was written, and the file cannot be made shorter."""
    from dexraflow.server import approvals
    def no(*a):
        raise PermissionError(1, "made up")
    j = approvals.Journal(w.journal)
    with monkeypatch.context() as m:
        m.setattr(approvals.os, "fsync", lambda fd: no())
        m.setattr(approvals.os, "ftruncate", no)
        with pytest.raises(DexraflowError) as e:
            j.add("made up", 1)
    assert "not known" in str(e.value.fix) and not getattr(e.value, "nothing_noted", False)
    assert [x["what"] for x in approvals.Journal(w.journal).entries(1)][-1] == "made up"
