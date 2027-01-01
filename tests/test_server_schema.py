"""The second version of the database: what its functions allow, and that an existing database gets there too."""
import hashlib

import pytest

pytest.importorskip("psycopg2")
import psycopg2  # noqa: E402
from pg_server import Server, owner_dsn  # noqa: E402

from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.server import db  # noqa: E402
from dexraflow.server.jobs import Jobs  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
ISSUER = "https://login.example.com"


@pytest.fixture
def s():
    server = Server()
    yield server
    server.drop()


def as_role(s, role, sql, args=(), tenant=None, version=str(db.SCHEMA)):
    c = psycopg2.connect(getattr(s, role))
    try:
        with c, c.cursor() as q:
            q.execute(f"set local search_path to {s.schema}")
            q.execute("select set_config('dexraflow.tenant', %s, true), set_config('dexraflow.version', %s, true)", (str(tenant or ""), version))
            q.execute(sql, args)
            return q.fetchall() if q.description else q.rowcount
    finally:
        c.close()


def shape(s):
    """Everything that decides who may do what: columns, functions, rights, walls, triggers."""
    return {what: sorted(map(str, s.sql(sql, (s.schema,)))) for what, sql in {
        "columns": "select table_name, column_name, data_type, column_default, is_nullable from information_schema.columns where table_schema = %s",
        "functions": "select p.proname, pg_get_function_arguments(p.oid), p.prosecdef, p.proacl::text, md5(p.prosrc) from pg_proc p where p.pronamespace = %s::regnamespace",
        "rights": "select grantee, table_name, column_name, privilege_type from information_schema.column_privileges where table_schema = %s",
        "tables": "select grantee, table_name, privilege_type from information_schema.table_privileges where table_schema = %s",
        "walls": "select tablename, policyname, permissive, roles::text, cmd, qual, with_check from pg_policies where schemaname = %s",
        "secured": "select relname, relrowsecurity from pg_class where relnamespace = %s::regnamespace and relkind = 'r'",
        "triggers": "select c.relname, t.tgname from pg_trigger t join pg_class c on c.oid = t.tgrelid where not t.tgisinternal and c.relnamespace = %s::regnamespace"}.items()}


def test_an_existing_database_becomes_the_same_as_a_new_one(s, monkeypatch):
    old = Server.__new__(Server)
    old.schema, old.owner = "told" + s.schema[1:10], s.owner
    old.sql(f"create schema {old.schema}")
    with monkeypatch.context() as m:                   # a version 1, as it was made before
        m.setattr(db, "_second", lambda *_: None)
        db.install(old.owner, old.schema)
    try:
        t = db.add_tenant(old.owner, "Made-up customer", old.schema)
        with pytest.raises(DexraflowError, match="another version"):
            db.about(old.owner, old.schema)
        assert db.upgrade(old.owner, old.schema, "test") and not db.upgrade(old.owner, old.schema)
        assert db.about(old.owner, old.schema)["environment"] == "test" and old.sql("select id from tenants") == [(t,)]
        a, b = shape(old), shape(s)
        plain = lambda x: {k: [r.replace(old.schema, "S").replace(s.schema, "S") for r in v] for k, v in x.items()}      # noqa: E731
        a, b = plain(a), plain(b)
        for k in a:
            assert a[k] == b[k], k
    finally:
        old.drop()


def test_every_table_with_a_customer_has_a_wall(s):
    """A new table that is left out of `OWN` would have none, and no other test would see it."""
    with_customer = {r[0] for r in s.sql("select table_name from information_schema.columns where table_schema = %s and column_name = 'tenant'", (s.schema,))} | {"tenants"}
    alone = {"flows", "invites"}                       # nobody's user can read or write them, see below
    assert with_customer - alone == set(db.OWN)
    assert {r[0] for r in s.sql("select relname from pg_class where relnamespace = %s::regnamespace and relkind = 'r' and relrowsecurity", (s.schema,))} == set(db.OWN)
    for table in ("flows", "invites", "browser_sessions"):
        for role in ("api", "worker", "egress", "audit"):
            for sql in (f"select 1 from {table}", f"delete from {table}"):
                with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                    as_role(s, role, sql)


def test_a_program_of_an_earlier_version_does_nothing_on_these_tables(s, monkeypatch):
    """The first version never asked which version the tables have. A worker of it that somebody forgot to stop would take jobs and write, with approvals that do not name the server."""
    s.sql("update dexraflow_meta set value = 'open' where key = 'signup'")
    t, p = project(s)
    s.sql("insert into api_keys (tenant, person, name, hash, expires_at) values (%s, %s, 'x', 'x', now() + interval '1 day')", (t, p))
    jobs = Jobs(s.connect(t))
    n = jobs.add("inspect", {})[0]["id"]
    for role in ("api", "worker"):
        for table in db.OWN:
            for version in ("", "1", "3"):
                try:
                    assert as_role(s, role, f"select count(*) from {table}", (), t, version) == [(0,)], table
                except psycopg2.errors.InsufficientPrivilege:         # not even this version may read it whole
                    pass
        assert as_role(s, role, "select 1 from tenants", (), t) == [(1,)]

    class Before(db.Connection):                    # as the first version opened it
        def _prepare(self):
            super()._prepare()
            with self._c.cursor() as q:
                q.execute("reset dexraflow.version")
    for role in ("api", "worker"):
        old = Jobs(lambda: Before(getattr(s, role), t, s.schema))
        with pytest.raises(DexraflowError, match="does not exist"):
            old.add("inspect", {})
        with pytest.raises(DexraflowError, match="does not exist"):
            old.take(n, "a worker")
    assert jobs.take(n, "a worker")


def test_the_users_that_an_upgrade_needs_are_named(s, monkeypatch):
    """Whoever ran the first version has two of them."""
    s.sql("update dexraflow_meta set value = '1' where key = 'schema'")
    monkeypatch.setattr(db, "USERS", (*db.USERS, "dexraflow_made_up"))
    for run in (lambda: db.upgrade(s.owner, s.schema), lambda: db.install(s.owner, s.schema + "x")):
        s.sql(f"create schema if not exists {s.schema}x")
        try:
            with pytest.raises(DexraflowError, match="no user dexraflow_made_up$") as e:
                run()
            assert "dexraflow-server users" in e.value.fix
        finally:
            s.sql(f"drop schema {s.schema}x")


def test_no_function_is_open_to_everybody(s):
    """Up to now PostgreSQL gives every new function to everybody. Which user may call which is written down here once more."""
    may = {role: {r[0] for r in s.sql("select p.proname from pg_proc p where p.pronamespace = %s::regnamespace and p.prorettype <> 'trigger'::regtype and has_function_privilege(%s, p.oid, 'execute')", (s.schema, role))} for role in db.USERS}
    assert may[db.EGRESS] == {"known_n8n"} and may[db.AUDIT] == {"customers"}
    assert may[db.WORKER] == {"next_jobs", "held", "taken", "customers", "mark", "clean"}
    assert may[db.API] == {"login", "held", "session_open", "session_look", "session_close", "sessions_close", "flow_start", "flow_take", "project_new", "key_new", "key_seal", "key_off", "connection_take"}


def test_the_way_out_and_the_copy_can_do_nothing_else(s):
    s.tenant()
    for role, table in (("egress", "dexraflow_meta"), ("egress", "connections"), ("egress", "jobs"), ("audit", "connections"), ("audit", "recovery_plans"), ("audit", "api_keys"), ("audit", "people")):
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            as_role(s, role, f"select 1 from {table}")
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        as_role(s, "audit", "delete from audit_log")
    assert as_role(s, "egress", "select known_n8n('n8n.example.com')") == [(False,)]


def project(s, subject="somebody", invite="", name="Made-up project"):
    return as_role(s, "api", "select tenant, person from project_new(%s,%s,%s,%s,%s)", (ISSUER, subject, "Al Invented", name, invite))[0]


def refused(why):
    return pytest.raises(psycopg2.errors.RaiseException, match=why)


def test_a_project_of_ones_own_only_when_the_operator_lets_it(s):
    with refused("signup_off"):
        project(s)
    s.sql("update dexraflow_meta set value = 'invite' where key = 'signup'")
    with refused("invite_needed"):
        project(s)
    s.sql("insert into invites (hash, note, ends_at) values ('good', '', now() + interval '1 day'), ('over', '', now() - interval '1 second')")
    with refused("invite_needed"):
        project(s, invite="over")
    t, p = project(s, invite="good")
    assert s.sql("select roles, tenant from people where id = %s", (p,)) == [(["viewer", "operator", "admin"], t)]
    with refused("invite_needed"):                     # once
        project(s, "another", invite="good")
    s.sql("update dexraflow_meta set value = 'open' where key = 'signup'")
    with refused("has_project"):
        project(s)
    s.sql("update dexraflow_meta set value = '2' where key = 'signup_a_day'")
    project(s, "another")
    with refused("too_many_projects"):
        project(s, "a third")
    s.sql("update people set off_at = now() where id = %s", (p,))
    with refused("signup_off"):                        # whoever was turned off does not come back alone
        project(s)
    for role in ("api", "worker"):
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            as_role(s, role, "update dexraflow_meta set value = 'open' where key = 'signup'")
    assert s.sql("select what from audit_log where tenant = %s", (t,)) == [("project_new",)]


def test_a_key_is_made_within_the_roles_of_its_person_and_never_comes_back(s):
    s.sql("update dexraflow_meta set value = 'open' where key = 'signup'")
    t, p = project(s)
    other, _ = project(s, "another")
    new = lambda roles, days=90, tenant=t, whose=p: as_role(s, "api", "select key_new(%s,'our program',%s,%s)", (whose, roles, days), tenant)[0][0]      # noqa: E731
    n = new(["viewer", "events"])
    good = hashlib.sha256(b"made-up").hexdigest()
    call = lambda sql, args, tenant=t: as_role(s, "api", sql, args, tenant)[0][0]      # noqa: E731
    assert not call("select key_seal(%s,%s)", (n, good), other) and call("select key_seal(%s,%s)", (n, good)) and not call("select key_seal(%s,%s)", (n, "0" * 64))
    for roles, days, tenant, why in ((["approver"], 90, t, "not_readable"), (["admin"], 90, t, "not_readable"), ([], 90, t, "not_readable"), (["viewer"], 367, t, "not_readable"), (["viewer"], 0, t, "not_readable"), (["viewer"], 90, other, "role_missing")):
        with refused(why):
            new(roles, days, tenant)
    s.sql("update people set roles = '{viewer}' where id = %s", (p,))
    with refused("role_missing"):
        new(["operator"])
    assert not call("select key_off(%s)", (n,), other) and call("select key_off(%s)", (n,))
    off = s.sql("select off_at from api_keys where id = %s", (n,))
    assert call("select key_off(%s)", (n,)) and s.sql("select off_at from api_keys where id = %s", (n,)) == off
    for sql in ("update api_keys set off_at = null", "update api_keys set expires_at = now()", "insert into api_keys (tenant, person, name, hash, expires_at) values (1, 1, 'x', 'x', now())", "update people set roles = '{approver}'"):
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            as_role(s, "api", sql, (), t)
    for _ in range(20):
        new(["viewer"])
    with refused("too_many_keys"):
        new(["viewer"])


def test_a_session_ends_by_itself_and_by_the_clock(s):
    look = lambda h, idle=60: as_role(s, "api", "select issuer, subject, tenant, person from session_look(%s,%s)", (h, idle))      # noqa: E731
    as_role(s, "api", "select session_open('a',%s,'somebody','Al',12), session_open('b',%s,'somebody','Al',12), session_open('c',%s,'another','Bo',12)", (ISSUER,) * 3)
    assert look("a") == [(ISSUER, "somebody", None, None)] and look("nothing") == []
    s.sql("update browser_sessions set seen_at = now() - interval '61 minutes' where hash = 'a'")
    assert look("a") == []
    s.sql("update browser_sessions set ends_at = now() where hash = 'b'")
    assert look("b") == [] and look("c")
    as_role(s, "api", "select session_close('c')")
    assert look("c") == []


def test_a_login_that_was_begun_is_given_out_once_and_only_to_its_browser(s):
    start = "select flow_start(%s,'hubspot','browser','n','v','/','7','8','s',10)"
    take = lambda state, kind="hubspot", browser="browser": as_role(s, "api", "select tenant, person, session from flow_take(%s,%s,%s)", (state, kind, browser))      # noqa: E731
    as_role(s, "api", start, ("one",))
    assert take("one") == [(7, 8, "s")] and take("one") == []
    for n, wrong in enumerate(({"browser": "another"}, {"kind": "login"})):
        as_role(s, "api", start, (f"w{n}",))
        assert take(f"w{n}", **wrong) == [] and take(f"w{n}") == []      # a wrong try uses it up
    as_role(s, "api", start, ("late",))
    s.sql("update flows set ends_at = now()")
    assert take("late") == []


def connect(s, tenant, service, account):
    as_role(s, "worker", "select 1", (), tenant)
    s.sql("insert into connections (tenant, service, address, account, sealed, by_whom) values (%s,%s,%s,%s,'x','x')", (tenant, service, account, account))
    as_role(s, "worker", "update connections set confirmed_at = now() where service = %s", (service,), tenant)


def test_only_projects_of_one_company_share_an_n8n(s):
    a, b, c = (s.tenant() for _ in range(3))
    s.sql("update tenants set company = 5 where id in (%s,%s)", (a, b))
    connect(s, a, "n8n", "n8n.example.com")
    assert as_role(s, "worker", "select taken('n8n','n8n.example.com')", (), b) == [(False,)] and as_role(s, "worker", "select taken('n8n','n8n.example.com')", (), c) == [(True,)]
    connect(s, b, "n8n", "n8n.example.com")
    with pytest.raises(psycopg2.errors.UniqueViolation):
        connect(s, c, "n8n", "n8n.example.com")
    connect(s, a, "hubspot", "4242")
    with pytest.raises(psycopg2.errors.UniqueViolation):      # an account that is written to never is
        connect(s, b, "hubspot", "4242")


def test_since_when_an_account_is_looked_after(s):
    """What failed earlier is not repaired. A new key for the same account must not move that moment, and nobody can write it."""
    a, b = s.tenant(), s.tenant()
    since = lambda t: s.sql("select since from connections where tenant = %s", (t,))[0][0]      # noqa: E731
    api = lambda t, sql, args=(): as_role(s, "api", sql, args, t)      # noqa: E731
    connect(s, a, "hubspot", "4242")
    first = since(a)
    for sql in ("update connections set since = '2020-01-01'", "insert into connections (service, address, account, sealed, by_whom, since) values ('n8n','x','x','x','x','2020-01-01')"):
        for role in ("api", "worker"):
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                as_role(s, role, sql, (), a)
    api(a, "update connections set sealed = 'another key', created_at = clock_timestamp() where service = 'hubspot'")
    as_role(s, "worker", "update connections set confirmed_at = now(), token_ends = now(), renewed_at = now()", (), a)
    assert since(a) == first
    s.sql("insert into people (tenant, issuer, subject, name) values (%s, %s, 'al', 'Al') returning id", (a, ISSUER))
    (p,), = s.sql("select id from people")
    api(a, "insert into pending_connections (service, account, shown, scopes, sealed, person, session, ends_at) values ('hubspot','4242','x','x','x',%s,'mine', now() + interval '1 minute')", (p,))
    assert api(a, "select connection_take('hubspot',%s,'mine','Al')", (p,)) == [("4242",)] and since(a) == first      # from a key to a login
    assert s.sql("select kind, confirmed_at from connections") == [("oauth", None)]
    as_role(s, "worker", "update connections set confirmed_at = now()", (), a)
    api(a, "update connections set broken = 'HubSpot refused it'")
    api(a, "update connections set broken = ''")
    as_role(s, "worker", "update connections set confirmed_at = now()", (), a)
    assert since(a) == first
    api(b, "insert into connections (service, address, account, sealed, by_whom) values ('hubspot','4242','4242','x','x')")      # it is still somebody else's, and waits
    waiting = since(b)
    api(a, "update connections set account = '4343', address = '4343'")
    assert since(a) > first and since(b) > waiting
    as_role(s, "worker", "update connections set confirmed_at = now()", (), b)
    waiting = since(b)
    api(a, "update connections set broken = 'removed'")
    moved = since(a)
    api(a, "update connections set broken = ''")
    assert since(a) > moved and since(b) == waiting       # removed, and connected again
    api(a, "update connections set account = '4242', address = '4242'")
    api(b, "delete from connections")
    assert since(a) > moved


def test_what_was_opened_in_the_browser_is_taken_by_the_same_person_and_session(s):
    s.sql("update dexraflow_meta set value = 'open' where key = 'signup'")
    t, p = project(s)
    put = "insert into pending_connections (service, account, shown, scopes, sealed, person, session, ends_at) values ('hubspot','4242','Made-up','x','sealed-text',%s,'mine', now() + interval '10 minutes')"
    take = lambda person, session, tenant=t: as_role(s, "api", "select connection_take('hubspot',%s,%s,'Al')", (person, session), tenant)[0][0]      # noqa: E731
    as_role(s, "api", put, (p,), t)
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        as_role(s, "api", "select sealed from pending_connections", (), t)
    other, _ = project(s, "another")
    see = lambda tenant: as_role(s, "api", "select account from pending_connections", (), tenant)      # noqa: E731
    assert see(t) == [("4242",)] and see(other) == []
    assert take(p, "theirs") is None and take(p + 1, "mine") is None and take(p, "mine", other) is None
    assert take(p, "mine") == "4242" and take(p, "mine") is None
    assert s.sql("select kind, confirmed_at, sealed from connections where tenant = %s", (t,)) == [("oauth", None, "sealed-text")]


def test_while_everything_is_held_nobody_gets_in_and_no_job_is_given_out(s):
    s.sql("update dexraflow_meta set value = 'open' where key = 'signup'")
    t, _ = project(s)
    s.sql("insert into jobs (tenant, kind, request) values (%s, 'plan', '{}')", (t,))
    as_role(s, "api", "select session_open('a',%s,'somebody','Al',12)", (ISSUER,))
    assert db_jobs(s) and as_role(s, "api", "select * from login(%s,'somebody')", (ISSUER,))
    s.sql("update dexraflow_meta set value = 'restored' where key = 'hold'")
    assert not db_jobs(s) and not as_role(s, "api", "select * from login(%s,'somebody')", (ISSUER,)) and not as_role(s, "api", "select * from session_look('a',60)")
    with refused("held"):
        project(s, "another")


def db_jobs(s):
    return as_role(s, "worker", "select * from next_jobs()")


@pytest.mark.parametrize("dsn, good", [("host=/tmp dbname=x", True), ("host=localhost", True), ("dbname=x", True), ("host=db.example.com", False), ("host=db.example.com sslmode=require", False),
                                       ("host=localhost hostaddr=192.0.2.1", False), ("service=x", False), ("host=db.example.com sslmode=verify-full", True)])
def test_a_database_on_another_computer_needs_a_checked_connection(dsn, good, monkeypatch):
    """S12. Nothing is opened here: only the decision is asked for."""
    for name in ("PGHOST", "PGHOSTADDR", "PGSERVICE"):
        monkeypatch.delenv(name, raising=False)
    opened = []
    monkeypatch.setattr(db.psycopg2, "connect", lambda *a, **k: opened.append(a))
    if good:
        db.open_to(dsn)
    else:
        with pytest.raises(DexraflowError, match="not safe"):
            db.open_to(dsn)
    assert bool(opened) == good
    monkeypatch.setenv("PGHOST", "db.example.com")
    if dsn == "dbname=x":
        with pytest.raises(DexraflowError, match="not safe"):
            db.open_to(dsn)
