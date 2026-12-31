"""A whole server for one test: PostgreSQL, the API with logins and keys, a worker with made-up services, and approvers with real SSH keys."""
import json
import subprocess
from datetime import timedelta

import jwt
from batch_world import BatchWorld
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pg_server import Server

from dexraflow import approval
from dexraflow.recovery.ledger import APPROVED
from dexraflow.server import db
from dexraflow.server import worker as W
from dexraflow.server.admin import Admin, set_approver
from dexraflow.server.api import Settings, create
from dexraflow.server.approvals import Journal
from dexraflow.server.auth import Logins
from dexraflow.server.restore import Guard, fingerprint, introduce
from dexraflow.server.vault import Opener, Sealer, make_key

ISSUER, AUDIENCE = "https://login.example.com", "dexraflow"
LOGIN_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEYS = {}


def ssh_key(folder, name):
    file = folder / f"{name}.key"
    if not file.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "made-up", "-f", str(file)], check=True)
    return file


class Person:
    def __init__(self, world, tenant, name, roles, listed=True):
        self.world, self.tenant, self.name, self.subject = world, tenant, name, f"{name}-{tenant}".lower().replace(" ", "-")
        self.key = ssh_key(world.folder, self.subject)
        pub = self.key.with_suffix(".key.pub").read_text()
        self.id = world.admin.add_person(tenant, ISSUER, self.subject, name, list(roles), pub)
        if listed and "approver" in roles:
            set_approver(world.approvers, tenant, self.id, pub)

    def token(self, key=None, algorithm="RS256", **more):
        now = __import__("time").time()
        said = {"iss": ISSUER, "aud": AUDIENCE, "sub": self.subject, "iat": int(now), "exp": int(now) + 600, **more}
        return jwt.encode({k: v for k, v in said.items() if v is not None}, key or LOGIN_KEY, algorithm=algorithm)

    def call(self, method, path, body=None, **headers):
        return self.world.call(self.token(), method, path, body, **headers)

    def signed(self, target, code, minutes=30, key=None, tenant=None, who=None, at=None, server=None):
        text = approval.statement(*(server or self.world.identity), tenant or self.tenant, target, code, who or f"p{self.id}", at or self.world.now(), minutes)
        return {"statement": text, "signature": approval.sign(text, key or self.key)}

    def approve(self, target, body=None, **more):
        part = "plans" if target.startswith("RP") else "batches"
        code = self.call("GET", f"/v1/recovery/{part}/{target}").json()["code"]
        return self.call("POST", f"/v1/recovery/{part}/{target}/approve", body or self.signed(target, code, **more))


class ServerWorld:
    def __init__(self, tmp_path, local=False, environment="local", **settings):
        """With `environment="production"` it writes nothing until `qualified()` was called."""
        self.pg, self.folder = Server(environment), tmp_path / "server"
        self.folder.mkdir()
        make_key(self.folder)
        self.journal, self.approvers = self.folder / "journal", self.folder / "approvers.json"
        self.record = self.folder / "qualification.json"
        self.journal.touch()
        self.approvers.write_text("{}")
        about = db.about(self.pg.owner, self.pg.schema)
        self.identity = (about["server"], about["environment"])
        introduce(Journal(self.journal), about, fingerprint((self.folder / "worker.pub").read_bytes()), "a test")
        self.admin, self.gtm, self.n = Admin(self.pg.owner, self.pg.schema), {}, 0
        self.settings = Settings(self.pg.api, Sealer((self.folder / "worker.pub").read_bytes()), Journal(self.journal, lambda: self.now()), Logins(ISSUER, AUDIENCE, lambda token: LOGIN_KEY.public_key()), "cli",
                                 self.pg.schema, local=local, server=self.identity, clock=lambda: self.now(), record=self.record, **settings)
        self.client = TestClient(create(self.settings), raise_server_exceptions=False)
        self.setup = self.worker()
        self.tmp = tmp_path

    def environment(self, monkeypatch, **more):
        """What an operator sets to run a command on this server."""
        for name, value in {"OWNER_DSN": self.pg.owner, "WORKER_DSN": self.pg.worker, "API_DSN": self.pg.api, "AUDIT_DSN": self.pg.audit, "SERVER_SCHEMA": self.pg.schema, "JOURNAL": self.journal, "APPROVERS": self.approvers,
                            "WORKER_PUB": self.folder / "worker.pub", "STAFF": "Kim Keeper", **more}.items():
            monkeypatch.setenv(f"DEXRAFLOW_{name}", str(value))

    def qualified(self, change=lambda said: None):
        """The record that all fifteen requirements were shown on this server. `change` can spoil it."""
        said = {"server": self.identity[0], "requirements": {f"S{n}": {"on": "2026-11-20", "by": "Kim Keeper", "evidence": f"the made-up report {n}"} for n in range(1, 16)}}
        text = change(said)
        self.record.write_text(text if isinstance(text, str) else json.dumps(said))

    def guard(self):
        return Guard(self.pg.worker, self.pg.schema, Journal(self.journal), fingerprint((self.folder / "worker.pub").read_bytes()), self.identity[1])

    def now(self):
        return next(iter(self.gtm.values())).now

    def worker(self, **more):
        """Another worker, with its own settings and view of the journal."""
        return W.Setup(self.pg.worker, self.approvers, Journal(self.journal, lambda: self.now()), Opener((self.folder / "worker.key").read_bytes()), self.pg.schema, services=self.services, local=True,
                       clock=lambda: self.now(), server=self.identity, **{"record": self.record, **more})

    def services(self, tenant, keys, writes, store):
        """The made-up tools of this customer, behind the same lists as the real ones."""
        w = self.gtm[tenant]
        assert "hubspot" not in keys or keys["hubspot"]["key"] == f"made-up-hubspot-key-{tenant}"          # its own keys, and nobody else's
        w.allowed = store.allowed("hubspot")
        engine = w.engine(writes=writes)
        self.setup.engine["sleep"] = engine.sleep
        return {"source": engine.source, "destination": engine.destination, "channel": engine.channel, "outreach": engine.outreach}

    def long_ago(self, tenant):
        """The accounts were connected before the executions here, which are of December 2026. What began earlier is not repaired."""
        self.pg.sql("update connections set since='2026-11-01' where tenant=%s", (tenant,))

    def customer(self, name="Made-up customer", **more):
        tenant = self.pg.tenant(name)
        folder = self.tmp / f"gtm{tenant}"
        folder.mkdir()
        w = self.gtm[tenant] = BatchWorld(folder, **more)
        w.ledger.close()
        if len(self.gtm) > 1:
            w.now = self.now()
        self.admin.allow(tenant, "hubspot", "4242")
        return tenant

    def ready(self, name="Made-up customer", edit=(), **more):
        """A customer with an approver, an operator and an admin, everything connected, and the policy stored."""
        tenant = self.customer(name, **more)
        out = Customer(self, tenant)
        if edit:
            out.gtm.edit(*edit)
        for service, address in (("n8n", f"https://n8n{tenant}.example.com/api/v1"), ("hubspot", f"{4242000 + tenant}")):
            r = out.admin.call("POST", "/v1/connections", {"service": service, "address": address, "key": f"made-up-{service}-key-{tenant}"})
            assert r.status_code == 201, r.text
        self.long_ago(tenant)
        r = out.admin.call("POST", "/v1/policies", {"text": out.gtm.path.read_text()})
        assert r.status_code == 201, r.text
        out.policy = r.json()["name"]
        return out

    def call(self, token, method, path, body=None, **headers):
        self.n += 1
        if method == "POST" and "idempotency_key" not in headers:
            headers["idempotency_key"] = f"a-test-{self.n:06d}"
        given = {k.replace("_", "-"): v for k, v in headers.items() if v is not None}
        return self.client.request(method, path, headers={**({"Authorization": f"Bearer {token}"} if token else {}), **given}, **({"json": body} if body is not None else {}))

    def work(self, setup=None):
        return W.once(setup or self.setup)

    def close(self):
        self.client.close()
        self.pg.drop()


class Customer:
    def __init__(self, world, tenant):
        self.world, self.tenant, self.gtm = world, tenant, world.gtm[tenant]
        self.approver = Person(world, tenant, "Sam Sample", ("viewer", "approver"))
        self.operator = Person(world, tenant, "Jo Placeholder", ("viewer", "operator"))
        self.admin = Person(world, tenant, "Al Invented", ("viewer", "admin"))
        self.policy = ""

    def job(self, person, path, body=None, **headers):
        """Ask for a job, let a worker do it, and give what it became."""
        r = person.call("POST", path, body, **headers)
        assert r.status_code == 202, r.text
        self.world.work()
        return person.call("GET", f"/v1/jobs/{r.json()['id']}").json()

    def planned(self, eid="7001"):
        j = self.job(self.operator, "/v1/recovery/plans", {"policy": self.policy, "execution": eid})
        assert j["status"] == "finished", json.dumps(j)
        return j["result"]["approve_with"]

    def apply(self, target, **headers):
        part = "plans" if target.startswith("RP") else "batches"
        return self.job(self.operator, f"/v1/recovery/{part}/{target}/apply", **headers)

    def ledger(self):
        from dexraflow.server.ledger import PostgresLedger
        return PostgresLedger(self.world.pg.connect(self.tenant, "api"), lambda: self.world.now())

    def approvals(self):
        return [p for p in self.ledger().plans() if p["status"] == APPROVED]


__all__ = ["Customer", "Person", "ServerWorld", "timedelta"]
