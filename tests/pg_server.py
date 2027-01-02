"""A PostgreSQL for the tests: the one that DEXRAFLOW_TEST_POSTGRES names, or one of its own in a new folder, on a socket only."""
import atexit
import os
import shutil
import subprocess
import tempfile
import time
import uuid

import psycopg2

from dexraflow.server import db

_owner = None


def owner_dsn():
    global _owner
    if _owner is None:
        _owner = os.environ.get("DEXRAFLOW_TEST_POSTGRES") or _start()
        if _owner is None:
            return None
        c = psycopg2.connect(_owner)
        c.autocommit = True
        with c.cursor() as q:
            for role in db.USERS:
                q.execute("select pg_advisory_lock(4711)")
                q.execute("select 1 from pg_roles where rolname = %s", (role,))
                if not q.fetchone():
                    q.execute(f"create role {role} login password 'made-up'")
                q.execute("select pg_advisory_unlock(4711)")
        c.close()
    return _owner


def _start():
    tool = shutil.which("initdb") or next((p for p in __import__("glob").glob("/usr/lib/postgresql/*/bin/initdb")), None)
    if not tool:
        return None
    here = tempfile.mkdtemp(prefix="dxpg", dir=os.environ.get("DEXRAFLOW_TEST_PG_DIR"))        # a socket's path must be short
    run = lambda *a: subprocess.run([os.path.join(os.path.dirname(tool), a[0]), *a[1:]], check=True, stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL)      # noqa: E731
    run("initdb", "-D", f"{here}/d", "-U", "owner", "-A", "trust", "-E", "UTF8", "--no-sync")
    run("pg_ctl", "-D", f"{here}/d", "-w", "-l", f"{here}/log", "-o", f"-k {here} -c listen_addresses='' -c fsync=off -c max_connections=300", "start")

    def stop():
        subprocess.run([os.path.join(os.path.dirname(tool), "pg_ctl"), "-D", f"{here}/d", "-m", "immediate", "stop"], stdout=subprocess.DEVNULL)
        shutil.rmtree(here, ignore_errors=True)
    atexit.register(stop)
    return f"host={here} user=owner dbname=postgres"


def as_user(dsn, role):
    return psycopg2.extensions.make_dsn(dsn, user=role, password="made-up")


class Server:
    """Tables of their own for one test."""

    def __init__(self, environment="local"):
        self.schema, self.owner = "t" + uuid.uuid4().hex[:12], owner_dsn()
        self.sql(f"create schema {self.schema}")
        db.install(self.owner, self.schema, environment)
        self.api, self.worker, self.egress, self.audit = (as_user(self.owner, role) for role in db.USERS)

    def sql(self, sql, args=None):
        c = psycopg2.connect(self.owner)
        try:
            with c, c.cursor() as q:
                q.execute(f"set local search_path to {self.schema}" if sql[:13] != "create schema" else "select 1")
                q.execute(sql, args)
                return q.fetchall() if q.description else q.rowcount
        finally:
            c.close()

    def tenant(self, name="Made-up customer"):
        return db.add_tenant(self.owner, name, self.schema)

    def connect(self, tenant, role="worker"):
        return lambda: db.Connection(getattr(self, role), tenant, self.schema)

    def drop(self):
        self.sql(f"drop schema {self.schema} cascade")


def use_everywhere():
    """Every ledger of the recovery tests becomes one in PostgreSQL: a customer for each file name, a worker with its own job for each object."""
    from dexraflow.recovery import ledger as L
    from dexraflow.server.jobs import Jobs
    from dexraflow.server.ledger import PostgresLedger
    class Direct(db.Connection):
        """A test may also change a row behind the ledger's back."""
        def execute(self, sql, args=()):
            if self.in_transaction or sql.split()[0] not in ("insert", "update", "delete"):
                return super().execute(sql, args)
            self.begin()
            out = super().execute(sql, args)
            super().execute("commit")
            return out

    if owner_dsn() is None:
        raise RuntimeError("DEXRAFLOW_TEST_LEDGER=postgres needs PostgreSQL's programs, or DEXRAFLOW_TEST_POSTGRES")
    server, customers = Server(), {}
    atexit.register(server.drop)

    def ledger(path, clock=L.utcnow):
        if str(path) not in customers or str(path) == ":memory:":       # in SQLite each of these is another one, and empty
            customers[str(path)] = server.tenant(str(path))
        tenant = customers[str(path)]
        connect = lambda: Direct(server.worker, tenant, server.schema)      # noqa: E731
        jobs = Jobs(connect)
        job = jobs.add("test", {})[0]["id"]
        number = jobs.take(job, "a test")
        jobs.close()
        out = PostgresLedger(connect, clock, (job, number))
        out.path = str(path)
        return out
    ledger.server, ledger.customers = server, customers
    L.Ledger = ledger


def claims_and_dies(dsn, schema, tenant, n, number, ready):
    """Runs in a process of its own, which is killed. It is here because that process loads this file, and must not start a PostgreSQL that nobody ends."""
    from dexraflow.server.ledger import PostgresLedger
    ledger = PostgresLedger(lambda: db.Connection(dsn, tenant, schema), lease=(n, number))
    claim = ledger.claim("hubspot/4242/contact/555", 1001)                      # kept: Python ends one that nobody holds any more
    claim.__enter__()
    ledger._c.begin()                                       # and in the middle of a write
    ledger._c.execute("insert into recovery_events (at, event, detail) values ('', 'half', '{}')")
    ready.set()
    time.sleep(60)
