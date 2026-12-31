"""PostgreSQL: the tables, who may do what in them, and a connection that belongs to one customer.

Three walls keep customers apart:

1. A connection is made for one customer and has no way to ask for another.
2. The customer is part of every key.
3. Row security. The database shows and takes only rows of the customer that the transaction names, and the user that
   the server logs in with can neither switch that off nor own a table. `connect` refuses any other user.

The third one catches a statement that forgets the customer. It does not stop somebody who can run statements of their own: they could
name another customer. So no statement is ever put together from what a request holds, and the two users are kept to what they need.

The statements come from `dexraflow/recovery/ledger.py`, which writes them for SQLite too. What differs is translated here.
"""
from __future__ import annotations

import re
import select
import time
from typing import Any, Iterator

import psycopg2

from ..errors import DexraflowError

SCHEMA = 1
API, WORKER = "dexraflow_api", "dexraflow_worker"            # the two users that the server logs in with
LOCK_SECONDS, STATEMENT_SECONDS, IDLE_SECONDS, CONNECT_SECONDS = 10, 30, 30, 10
ME = "nullif(current_setting('dexraflow.tenant', true), '')::bigint"
# Times are text, as in SQLite, and compared as text: that needs plain byte order, whatever language the database has.
T = 'text collate "C"'
OWN = ("tenants", "people", "api_keys", "policy_versions", "connections", "allowed_targets", "audit_log", "jobs", "recovery_operations", "recovery_plans", "recovery_attempts", "recovery_claims", "recovery_batches", "recovery_events")
TABLES = f"""
create table dexraflow_meta (key text primary key, value text not null);
create table tenants (
  id bigint generated always as identity primary key, name text not null, created_at timestamptz not null default clock_timestamp(),
  paused boolean not null default false, four_eyes boolean not null default false,       -- four_eyes: whoever asked for a plan cannot approve it
  turn boolean);                                                                         -- never set: the right to change it is what PostgreSQL asks for to wait for one's turn
create table people (
  id bigint generated always as identity unique, issuer text not null, subject text not null, name text not null, roles text[] not null default '{{}}',
  signing_key text not null default '', created_at timestamptz not null default clock_timestamp(), off_at timestamptz,
  tenant bigint not null references tenants (id), primary key (tenant, id));
create unique index one_login on people (issuer, subject) where off_at is null;          -- somebody who was turned off can be added again, as a new person
create table api_keys (
  id bigint generated always as identity unique, person bigint not null, name text not null, hash text not null, roles text[] not null default '{{}}',
  created_at timestamptz not null default clock_timestamp(), expires_at timestamptz not null, off_at timestamptz,
  tenant bigint not null references tenants (id), primary key (tenant, id), foreign key (tenant, person) references people (tenant, id),
  check (roles <@ '{{viewer,operator,events}}'));                  -- a program never approves, and never changes who may
create table policy_versions (
  id bigint not null, name {T} not null, digest {T} not null, body text not null, enabled boolean not null,
  by_whom text not null, created_at timestamptz not null default clock_timestamp(),
  tenant bigint not null default {ME} references tenants (id), primary key (tenant, id));      -- only added to. The newest row of a name counts
create index policies_named on policy_versions (tenant, name, id);
create table connections (
  service text not null check (service in ('n8n', 'hubspot', 'lemlist', 'slack')), address text not null, account text not null, sealed text not null,
  by_whom text not null, created_at timestamptz not null default clock_timestamp(), confirmed_at timestamptz,
  tenant bigint not null default {ME} references tenants (id), primary key (tenant, service));
create unique index one_owner on connections (service, account) where confirmed_at is not null;      -- one account, or n8n server, belongs to one customer: the one whose key opened it
create table allowed_targets (
  service text not null check (service in ('hubspot', 'lemlist', 'slack')), target text not null,
  tenant bigint not null references tenants (id), primary key (tenant, service, target));
create table audit_log (
  id bigint generated always as identity, at timestamptz not null default clock_timestamp(), who text not null, what text not null, about text not null default '',
  tenant bigint not null default {ME} references tenants (id), primary key (tenant, id));
create table jobs (
  id bigint not null, kind text not null, status text not null default 'queued', request text not null,
  by_whom text not null default '', by_person bigint, by_key bigint, idempotency_key text, request_digest text not null default '',
  created_at timestamptz not null default clock_timestamp(), not_before timestamptz not null default clock_timestamp(), finished_at timestamptz,
  stop_asked text not null default '', result text,
  lease_no bigint not null default 0, died bigint not null default 0, worker text, renewed_at timestamptz, lease_until timestamptz,
  tenant bigint not null default {ME} references tenants (id),
  primary key (tenant, id), unique (tenant, idempotency_key));
create unique index one_apply_at_a_time on jobs (tenant) where kind in ('apply', 'close') and status = 'running';      -- `close` ends an interrupted plan by hand: never while one is applied
create unique index one_look_at_a_time on jobs (tenant) where kind = 'detect' and status = 'running';      -- a slow service of one customer must not hold every worker
create index jobs_open on jobs (status, not_before) where status in ('queued', 'running', 'waiting');
create table recovery_operations (
  key {T} not null, execution_state {T} not null, verification_state {T} not null, recovery_state {T} not null, updated_at {T} not null, data {T} not null,
  tenant bigint not null default {ME} references tenants (id), primary key (tenant, key));
create table recovery_plans (
  id bigint not null, status {T} not null, digest {T} not null, same_as {T} not null, created_at {T} not null, updated_at {T} not null,
  data {T} not null, approval {T}, result {T},
  tenant bigint not null default {ME} references tenants (id), primary key (tenant, id));
create table recovery_attempts (
  id bigint not null, op_key {T} not null, plan_id bigint not null, action {T} not null, started_at {T} not null, finished_at {T},
  result {T} not null, reference {T},
  tenant bigint not null default {ME} references tenants (id), job bigint, lease_no bigint, primary key (tenant, id));
create index attempts_of on recovery_attempts (tenant, op_key);
create table recovery_claims (
  record {T} not null, plan_id bigint not null, token {T} not null, job bigint not null, lease_no bigint not null, claimed_at {T} not null,
  tenant bigint not null default {ME} references tenants (id), primary key (tenant, record));
create table recovery_batches (
  id bigint not null, created_at {T} not null, digest {T} not null, data {T} not null,
  tenant bigint not null default {ME} references tenants (id), primary key (tenant, id));
create table recovery_events (
  id bigint not null, at {T} not null, plan_id bigint, op_key {T}, event {T} not null, detail {T} not null,
  tenant bigint not null default {ME} references tenants (id), job bigint, lease_no bigint, primary key (tenant, id));
create index events_of on recovery_events (tenant, plan_id);
create index events_named on recovery_events (tenant, event);

-- Numbers that a customer sees are counted for that customer alone. Otherwise they would tell how much the others do.
-- Whoever adds a row holds the customer's turn, so no number is given twice.
create function own_number() returns trigger language plpgsql set search_path = {{schema}}, pg_temp as $$
begin
  execute format('select coalesce(max(id), 0) + 1 from %I where tenant = $1', tg_table_name) into new.id using new.tenant;
  return new;
end $$;
create trigger own_number before insert on policy_versions for each row execute function own_number();
create trigger own_number before insert on jobs for each row execute function own_number();
create trigger own_number before insert on recovery_attempts for each row execute function own_number();
create trigger own_number before insert on recovery_events for each row execute function own_number();

-- A connection that the API changed has to be confirmed again, by the worker.
create function not_confirmed_yet() returns trigger language plpgsql set search_path = {{schema}}, pg_temp as $$
begin
  if current_user = '{API}' then
    new.confirmed_at := null;
  end if;
  return new;
end $$;
create trigger not_confirmed_yet before insert or update on connections for each row execute function not_confirmed_yet();

-- Which job is next, over all customers. It gives away two numbers and nothing else. A customer who was served longest ago
-- comes first, so that one with a thousand jobs does not keep the others waiting.
create function next_jobs() returns table (tenant bigint, job bigint) language sql security definer set search_path = {{schema}}, pg_temp as $$
  select x.tenant, x.id from (select distinct on (j.tenant) j.tenant, j.id from jobs j join tenants t on t.id = j.tenant
  where not t.paused and (j.status in ('queued', 'waiting') and j.not_before <= clock_timestamp() or j.status = 'running' and j.lease_until < clock_timestamp())
    and not (j.kind in ('apply', 'close') and exists (select 1 from jobs o where o.tenant = j.tenant and o.id <> j.id and o.kind in ('apply', 'close') and o.status = 'running'))
    and not (j.kind = 'detect' and exists (select 1 from jobs o where o.tenant = j.tenant and o.id <> j.id and o.kind = 'detect' and o.status = 'running'))
  order by j.tenant, j.not_before, j.id) x order by (select max(o.renewed_at) from jobs o where o.tenant = x.tenant) nulls first, x.id limit 20 $$;
revoke all on function next_jobs() from public;

-- Whose login this is, before the customer is known. It gives away two numbers and nothing else.
create function login(whose_issuer text, whose_subject text) returns table (tenant bigint, person bigint) language sql security definer set search_path = {{schema}}, pg_temp as $$
  select p.tenant, p.id from people p where p.issuer = whose_issuer and p.subject = whose_subject and p.off_at is null $$;
revoke all on function login(text, text) from public;

-- For the way out: is this the n8n server of any customer? Yes or no, and not whose.
create function known_n8n(host text) returns boolean language sql security definer set search_path = {{schema}}, pg_temp as $$
  select exists (select 1 from connections c where c.service = 'n8n' and c.account = host) $$;
revoke all on function known_n8n(text) from public;

-- The API can end a job that nobody works on, and nothing else: it cannot take one from a worker, nor give it out again.
create function api_only_ends_jobs() returns trigger language plpgsql set search_path = {{schema}}, pg_temp as $$
begin
  if current_user = '{API}' and new.status is distinct from old.status and not (
      new.status = 'cancelled' and old.status in ('queued', 'waiting')
      or new.status in ('cancelled', 'waiting') and old.status = 'running' and old.lease_until < clock_timestamp()) then
    raise insufficient_privilege using message = 'the API may not change a job from ' || old.status || ' to ' || new.status;
  end if;
  return new;
end $$;
create trigger api_only_ends_jobs before update on jobs for each row execute function api_only_ends_jobs();
"""
# The API decides and asks. It can neither note an attempt nor hold a record, so it cannot start a write to a service. It can store a sealed key,
# but not read one. People, API keys and what may be written to are changed by the owner of the tables only (`dexraflow-server admin`).
GRANTS = f"""
revoke create on schema {{schema}} from public, {API}, {WORKER};           -- up to PostgreSQL 14 everybody can add a function to `public`, which others then call
grant usage on schema {{schema}} to {API}, {WORKER};
grant select on all tables in schema {{schema}} to {API}, {WORKER};
revoke select on connections from {API};
revoke select on api_keys from {WORKER};
grant select (tenant, service, address, by_whom, created_at, confirmed_at) on connections to {API};
grant update (confirmed_at) on connections to {WORKER};
grant select (tenant, id, off_at, expires_at) on api_keys to {WORKER};
grant insert (service, address, account, sealed, by_whom), update (address, account, sealed, by_whom, created_at), delete on connections to {API};
grant insert (name, digest, body, enabled, by_whom) on policy_versions to {API};
grant insert (who, what, about) on audit_log to {API}, {WORKER};
grant execute on function login(text, text) to {API};
grant execute on function known_n8n(text) to {WORKER};
grant update (turn) on tenants to {API}, {WORKER};
grant insert, update on jobs, recovery_operations, recovery_plans, recovery_batches to {WORKER};
grant insert, update (event, detail) on recovery_events to {WORKER};       -- `purge` takes old values out
grant insert, update on recovery_attempts to {WORKER};
grant insert, update, delete on recovery_claims to {WORKER};
grant execute on function next_jobs() to {WORKER};
grant insert (kind, request, by_whom, by_person, by_key, idempotency_key, request_digest, not_before), update (stop_asked, status, finished_at) on jobs to {API};
grant update (status, updated_at, result, approval) on recovery_plans to {API};
grant update (recovery_state, verification_state, updated_at, data) on recovery_operations to {API};
grant insert (at, plan_id, op_key, event, detail, job, lease_no) on recovery_events to {API};
create policy api_is_no_worker on recovery_events as restrictive for insert to {API} with check (job is null and lease_no is null);
"""


def install(dsn: str, schema: str = "public") -> None:
    """Make the tables, as the user who will own them. The two users of the server have to exist: making them is the administrator's."""
    c = psycopg2.connect(dsn)
    try:
        with c, c.cursor() as q:
            q.execute(f"set local search_path to {_name(schema)}")
            q.execute("select to_regclass('dexraflow_meta')")
            if q.fetchone()[0]:
                q.execute("select value from dexraflow_meta where key = 'schema'")
                if int(q.fetchone()[0]) != SCHEMA:
                    raise DexraflowError("DX502", "The server's database was made by another version of Dexraflow")
                return
            q.execute(TABLES.replace("{schema}", _name(schema)))
            for table in OWN:
                column = "id" if table == "tenants" else "tenant"
                q.execute(f"alter table {table} enable row level security; create policy own on {table} using ({column} = {ME}) with check ({column} = {ME})")
            q.execute(GRANTS.replace("{schema}", _name(schema)))
            q.execute("insert into dexraflow_meta values ('schema', %s)", (str(SCHEMA),))
    finally:
        c.close()


def _name(schema: str) -> str:
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
        raise ValueError("not a plain schema name")
    return schema


def add_tenant(dsn: str, name: str, schema: str = "public") -> int:
    """Only the owner of the tables can: nobody who reaches the server."""
    c = psycopg2.connect(dsn)
    try:
        with c, c.cursor() as q:
            q.execute(f"insert into {_name(schema)}.tenants (name) values (%s) returning id", (name,))
            return int(q.fetchone()[0])
    finally:
        c.close()


def translate(sql: str) -> str:
    if "%" in sql:
        raise ValueError("a percent sign is not expected in a statement")
    return re.sub(r"\binstr\(", "strpos(", sql).replace("?", "%s")


def patient(c: Any) -> None:
    """How psycopg2 waits for the database, for every connection of this process. The limits above are kept by the database, and one that
    does not answer keeps none: a worker would wait for ever after a failover, with nothing in its log."""
    end = time.monotonic() + (CONNECT_SECONDS if c.status == psycopg2.extensions.STATUS_SETUP else STATEMENT_SECONDS + 15)      # libpq leaves this limit to us
    while (state := c.poll()) != psycopg2.extensions.POLL_OK:
        ready = select.poll()
        ready.register(c.fileno(), select.POLLIN if state == psycopg2.extensions.POLL_READ else select.POLLOUT)
        if (left := end - time.monotonic()) <= 0 or not ready.poll(left * 1000):
            raise psycopg2.OperationalError("the database does not answer")


psycopg2.extensions.set_wait_callback(patient)


def open_to(dsn: str) -> Any:
    """A connection that does not wait for ever. To one server: with several, one that hangs would never give way to the next."""
    where = psycopg2.extensions.parse_dsn(dsn)
    if any("," in str(where.get(k) or "") for k in ("host", "hostaddr")):
        raise DexraflowError("DX502", "The address of the server's database names several hosts", fix="Name one host. A managed database moves its name to the new server by itself.")
    return psycopg2.connect(dsn, connect_timeout=CONNECT_SECONDS, application_name="dexraflow", keepalives=1, keepalives_idle=20, keepalives_interval=5, keepalives_count=3,
                            tcp_user_timeout=30000)


class Rows:
    """What a statement outside of a transaction gave: read whole, because its transaction is over."""

    def __init__(self, rows: list, count: int):
        self._rows, self.rowcount = rows, count

    def fetchone(self) -> Any:
        return self._rows.pop(0) if self._rows else None

    def fetchall(self) -> list:
        rows, self._rows = self._rows, []
        return rows

    def __iter__(self) -> Iterator:
        return iter(self.fetchall())


class Connection:
    """For one customer. It understands the ledger's statements, and names the customer in each transaction."""

    def __init__(self, dsn: str, tenant: int, schema: str = "public"):
        self._dsn, self.tenant, self._schema, self.in_transaction = dsn, int(tenant), _name(schema), False
        self._c: Any = None
        self._open()

    def _open(self) -> None:
        self._c = open_to(self._dsn)
        try:
            self._prepare()
        except BaseException:                   # without its limits and the check of its user it must not be used. The next statement opens a new one
            self.close()
            raise

    def _prepare(self) -> None:
        self._c.autocommit = True               # transactions are begun and ended by name, below
        with self._c.cursor() as q:
            q.execute(f"set search_path to {self._schema}, pg_temp; set lock_timeout to '{LOCK_SECONDS}s'; set statement_timeout to '{STATEMENT_SECONDS}s'; "
                      f"set idle_in_transaction_session_timeout to '{IDLE_SECONDS}s'")       # a frozen worker must not lock its customer out
            q.execute("select current_setting('synchronous_commit') in ('off', 'local')")
            if q.fetchone()[0]:                 # a note about a write has to survive a crash
                q.execute("set synchronous_commit to on")
            q.execute("select bool_and(row_security_active(c.oid)), (select rolsuper or rolbypassrls from pg_roles where rolname = current_user), "
                      "(select rolsuper or rolbypassrls from pg_roles where rolname = session_user), has_schema_privilege(current_user, %s, 'create') "
                      "from pg_class c where c.relnamespace = %s::regnamespace and c.relname = any(%s)", (self._schema, self._schema, list(OWN)))
            safe, strong, strong_before, adds = q.fetchone()
        if safe and not strong and not strong_before and adds:
            raise DexraflowError("DX502", "The server's database user can add functions to the schema that others then run",
                                 fix=f"As the owner: revoke create on schema {self._schema} from public, {API}, {WORKER}")
        if not safe or strong or strong_before:
            raise DexraflowError("DX502", "The server must not use a database user for whom the walls between customers do not hold",
                                 fix=f"Log in as {API} or {WORKER}. Neither owns a table, and neither may be a superuser.")

    def close(self) -> None:
        self.in_transaction = False
        if self._c is not None:
            self._c.close()

    def begin(self, wait: bool = True) -> None:
        """Begin to write. Whoever writes for this customer waits here until the one before is done: SQLite allows one writer
        at a time, and the ledger's rules rely on that. What is read after this line cannot have changed before the end. Without `wait`
        only for a single statement about a row that no rule looks at together with others."""
        if self._c.closed:
            self._open()
        try:
            self._run("begin isolation level read committed; select set_config('dexraflow.tenant', %s, true)", (str(self.tenant),))
            self.in_transaction = True
            if wait and not self._run("select 1 from tenants where id = %s for update", (self.tenant,)).fetchone():
                raise DexraflowError("DX502", "This customer does not exist")
        except BaseException:                   # it waited too long for the one before. The next try has to begin anew
            self._rollback()
            raise

    def execute(self, sql: str, args: tuple = ()) -> Any:
        if sql == "rollback":
            return self._rollback()
        if sql == "commit":
            q = self._run("commit")
            self.in_transaction = False
            if q.statusmessage != "COMMIT":     # PostgreSQL answers a commit of a failed transaction with ROLLBACK, and no error
                raise psycopg2.InternalError("the transaction was rolled back")
            return q
        sql, args = translate(sql), tuple(x.replace("\0", "") if isinstance(x, str) else x for x in args)
        if self.in_transaction:
            return self._run(sql, args)
        if self._c.closed:
            self._open()
        try:
            q = self._run("begin read only; select set_config('dexraflow.tenant', %s, true); " + sql, (str(self.tenant), *args))
            out = Rows(q.fetchall() if q.description else [], q.rowcount)
            self._run("commit")
            return out
        except psycopg2.Error:
            self._rollback()
            raise

    def _run(self, sql: str, args: tuple = ()) -> Any:
        q = self._c.cursor()
        q.execute(sql, args or None)
        return q

    def _rollback(self) -> None:
        self.in_transaction = False
        try:
            self._run("rollback")
        except psycopg2.Error:                  # the connection is gone, and the transaction with it. The next statement opens a new one
            self._c.close()


def clock_ahead(dsn: str) -> float:
    """By how many seconds this computer's clock is ahead of the database's. Approvals end by the first, leases by the second."""
    c = open_to(dsn)
    try:
        with c, c.cursor() as q:
            before = time.time()
            q.execute("select extract(epoch from clock_timestamp())::double precision")
            return (before + time.time()) / 2 - float(q.fetchone()[0])
    finally:
        c.close()
