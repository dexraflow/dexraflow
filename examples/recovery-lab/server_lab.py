"""The batch lab through a Dexraflow server on this computer: PostgreSQL, the API and a worker as processes of their own, the Python SDK, and an
approver who signs with an SSH key.

    DEXRAFLOW_OWNER_DSN="host=... user=owner dbname=postgres" python examples/recovery-lab/server_lab.py --size 10 --find

The options are those of batch_lab.py. DEXRAFLOW_OWNER_DSN is a PostgreSQL that may be changed: it gets a schema of its own for each run, and the two
users of the server when they are missing. With --real it writes to the test accounts, in the same places as batch_lab.py.

Only the login is made up: who is asking is confirmed by a key of this lab, and not by a login service. Nothing listens outside of this computer.
"""
from __future__ import annotations

import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import batch_lab
from batch_lab import HERE, FRONT, BatchLab, measured, states, tidy
from lemlist_lab import must

import dexraflow

ISSUER, AUDIENCE = "https://login.example.com", "dexraflow"
HOLD = "task:1:after"                            # the worker is killed there, and another one has to go on
LEASE = 200                                      # seconds until the job of a dead worker is free


def the_api(folder: Path) -> None:
    import uvicorn

    from dexraflow.server.api import Settings, create
    from dexraflow.server.approvals import Journal
    from dexraflow.server.auth import Logins
    from dexraflow.server.run import _logs
    from dexraflow.server.vault import Sealer
    s, login = json.loads((folder / "api.json").read_text()), (folder / "login.pub").read_bytes()
    _logs()
    settings = Settings(s["dsn"], Sealer((folder / "worker.pub").read_bytes()), Journal(folder / "journal"), Logins(ISSUER, AUDIENCE, lambda token: login), "cli", s["schema"], local=True, only=frozenset(s["only"]), server=tuple(s["server"]))
    uvicorn.run(create(settings), host="127.0.0.1", port=s["port"], access_log=False, server_header=False)


def the_worker() -> None:
    import requests
    from counted import Counter

    from dexraflow.server.run import worker
    counter = Counter()
    requests.Session.send = lambda self, request, **kw: counter(self, request, **kw)       # type: ignore[method-assign]
    worker(local=True)


class ServerLab(BatchLab):
    def __init__(self, a: Any):
        super().__init__(a)
        self.folder, self.running = self.tmp / "server", {}
        self.folder.mkdir()

    def begin(self) -> None:
        import psycopg2
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        from dexraflow.server import db
        from dexraflow.server.admin import Admin, set_approver
        from dexraflow.server.approvals import Journal
        from dexraflow.server.restore import fingerprint, introduce
        from dexraflow.server.vault import make_key
        owner, self.schema, word = os.environ["DEXRAFLOW_OWNER_DSN"], f"lab{self.run}", secrets.token_hex(16)
        c = psycopg2.connect(owner)
        with c, c.cursor() as q:
            q.execute(f"create schema {self.schema}")
            for role in db.USERS:
                q.execute("select 1 from pg_roles where rolname = %s", (role,))
                q.execute(f"{'alter' if q.fetchone() else 'create'} role {role} login password %s", (word,))
        c.close()
        db.install(owner, self.schema, "test")
        about = db.about(owner, self.schema)
        self.server = (about["server"], about["environment"])
        self.dsn = {role: psycopg2.extensions.make_dsn(owner, user=role, password=word) for role in (db.API, db.WORKER)}
        make_key(self.folder)
        (self.folder / "journal").touch()
        introduce(Journal(self.folder / "journal"), about, fingerprint((self.folder / "worker.pub").read_bytes()), "the lab")
        (self.folder / "approvers.json").write_text("{}")
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.login = key
        (self.folder / "login.pub").write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "made-up", "-f", str(self.folder / "sam")], check=True)
        pub, admin = (self.folder / "sam.pub").read_text(), Admin(owner, self.schema)
        self.tenant, other = db.add_tenant(owner, "Made-up customer", self.schema), db.add_tenant(owner, "Another made-up customer", self.schema)
        people = {name: admin.add_person(tenant, ISSUER, name, called, ["viewer", role], pub if role == "approver" else "")
                  for name, tenant, called, role in (("sam", self.tenant, "Sam Sample", "approver"), ("jo", self.tenant, "Jo Placeholder", "operator"), ("al", self.tenant, "Al Invented", "admin"),
                                                     ("eve", other, "Eve Elsewhere", "operator"))}
        set_approver(self.folder / "approvers.json", self.tenant, people["sam"], pub)
        program = admin.add_key(self.tenant, people["jo"], "the lab", ["viewer", "operator"], 1)
        teams = {"slack": self.ask_slack("GET", "auth.test")["team_id"], "lemlist": self.ask_lemlist("GET", "/team")["_id"]}
        for service, target in (("hubspot", self.portal), ("lemlist", self.campaign), ("slack", self.channel)):
            admin.allow(self.tenant, service, target)
        with socket.create_server(("127.0.0.1", 0)) as s:
            port = s.getsockname()[1]
        only = [f"hubspot:{self.portal}", "n8n:127.0.0.1", *(f"{k}:{v}" for k, v in teams.items())]
        self.only = ",".join(only)
        (self.folder / "api.json").write_text(json.dumps({"dsn": self.dsn[db.API], "schema": self.schema, "only": only, "port": port, "server": self.server}))
        (self.folder / "api.json").chmod(0o600)
        self.address = f"http://127.0.0.1:{port}"
        self.start("api")
        from dexraflow.client import Dexraflow
        self.sdk = Dexraflow(self.address, api_key=program)
        for _ in range(100):
            try:
                self.sdk.me()
                break
            except dexraflow.errors.DexraflowError:
                time.sleep(0.2)
        al = self.person("al")
        for service, address, key in (("n8n", self.n8n, self.reader), ("hubspot", self.portal, self.token), ("lemlist", teams["lemlist"], self.key), ("slack", teams["slack"], self.bot)):
            al.connections.add(service, address, key if self.real else key.ljust(16, "-"))         # the simulated services look at no key, and the API takes none that is shorter
        c = psycopg2.connect(owner)                 # the batch ran before this server was made, and what began before an account was connected is not repaired
        with c, c.cursor() as q:
            q.execute(f"update {self.schema}.connections set since = since - interval '1 day'")
        c.close()
        self.policy = al.policies.store(self.path.read_text(encoding="utf-8"))["name"]

    def person(self, name: str) -> Any:
        import jwt

        from dexraflow.client import Dexraflow
        now = int(time.time())
        return Dexraflow(self.address, token=jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "sub": name, "iat": now, "exp": now + 600}, self.login, algorithm="RS256"))

    def start(self, what: str, hold: str = "") -> None:
        from dexraflow.server import db
        env = {**{k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}, "PYTHONPATH": str(Path(dexraflow.__file__).parents[1]), "PYTHONDONTWRITEBYTECODE": "1"}
        if what == "worker":
            only = {"contacts": sorted(self.contacts.values()), "emails": sorted(self.emails), "campaign": self.campaign, "channel": self.channel, "most": 5 * self.a.size}
            env |= {"DEXRAFLOW_WORKER_DSN": self.dsn[db.WORKER], "DEXRAFLOW_WORKER_KEY": str(self.folder / "worker.key"), "DEXRAFLOW_APPROVERS": str(self.folder / "approvers.json"),
                    "DEXRAFLOW_JOURNAL": str(self.folder / "journal"), "DEXRAFLOW_SERVER_SCHEMA": self.schema, "DEXRAFLOW_ENVIRONMENT": "test", "DEXRAFLOW_TEST_ACCOUNTS": self.only,
                    "DEXRAFLOW_READ_TOGETHER": os.environ.get("DEXRAFLOW_READ_TOGETHER", ""),
                    "DXLAB_LOG": str(self.log), "DXLAB_ONLY": json.dumps(only), "DXLAB_HOLD": hold, "DXLAB_SIMULATED": "" if self.real else f"http://127.0.0.1:{FRONT}"}
        with (self.folder / f"{what}.log").open("a") as log:
            self.running[what] = subprocess.Popen([sys.executable, str(HERE / "server_lab.py"), what, str(self.folder)], cwd=self.folder, env=env, stdout=log, stderr=log)

    def end(self, what: str, how: int = signal.SIGTERM) -> None:
        if p := self.running.pop(what, None):
            p.send_signal(how)
            p.wait(timeout=600)

    def writes(self) -> int:
        return len([x for x in self.noted() if x["event"] == "sent" and x["kind"]])

    def phase(self, what: str, began: float, start: int, **more: Any) -> None:
        self.phases.append({"what": what, "seconds": round(time.time() - began, 1), **measured(self.noted(start)), **more})

    def size(self) -> int:
        return self.log.stat().st_size if self.log.exists() else 0


def refused(what: Any, *reasons: str) -> str:
    from dexraflow.client import ApiError
    try:
        what()
    except ApiError as e:
        must(e.reason in reasons, f"it was refused for another reason: {e.code} {e.reason}")
        return str(e.reason)
    raise AssertionError("it was not refused")


def rounds(lab: ServerLab) -> dict:
    from dexraflow import remote
    execution, facts = str(lab.execution), {}

    def planned() -> Any:
        began, start = time.time(), lab.size()
        found = lab.sdk.recovery.plan(lab.policy, execution).wait(timeout=1800)
        lab.phase("plan", began, start)
        return found

    def approve(target: str, minutes: int = 30) -> None:
        said: list[str] = []
        code = remote.approve(target, str(lab.folder / "sam"), minutes, out=said.append, ask=lambda q: target, client=lab.person("sam"))
        must(code == 0 and any("is approved by Sam Sample" in x for x in said), "the approver's command did not approve it")
    try:
        lab.begin()
        # Nobody says which execution it is: the worker looks by itself, and proposes.
        began, start = time.time(), lab.size()
        lab.start("worker")
        while not (waiting := lab.sdk.recovery.waiting()):
            must(time.time() - began < 1800 and lab.running["worker"].poll() is None, "nothing was found by itself")
            time.sleep(1)
        lab.phase("look by itself", began, start)
        must(len(waiting) == 1 and waiting[0].startswith("RB-"), f"{len(waiting)} proposals, and not one batch")
        first = lab.sdk.recovery.batch(waiting[0])
        must(str(first.raw["execution"]) == execution, "it proposed something for another execution")
        facts["found by itself"] = {"n8n called the execution": lab.ended(1, "batch")["batch"][0]["status"], "proposed": first.id}
        before, checks = lab.writes(), {}
        must(before == 0, "the search wrote something")
        # What must not write anything
        checks["without an approval"] = refused(lambda: lab.sdk.recovery.apply(first.id), "not_approved")
        checks["another customer sees it"] = refused(lambda: lab.person("eve").recovery.batch(first.id), "not_found")
        checks["another customer applies it"] = refused(lambda: lab.person("eve").recovery.apply(first.id), "not_found")
        checks["an operator approves it"] = refused(lambda: lab.person("jo")._post(f"/v1/recovery/batches/{first.id}/approve", {"statement": "x", "signature": "x"}), "role_missing")
        approve(first.id, minutes=1)
        time.sleep(66)
        late = {x.status for x in lab.sdk.recovery.apply(first.id).wait(timeout=900).leads if x.plan}
        must(late == {"expired"}, f"the plans of an approval that ran out are {late}")
        checks["an approval that ran out"] = "expired"
        must(lab.writes() == 0, "something was written with an approval that had run out")
        second = planned()
        approve(second.approve_with)
        lab.person("sam").recovery.reject(second.approve_with, "the lab takes it back")
        checks["an approval that was taken back"] = refused(lambda: lab.sdk.recovery.apply(second.approve_with), "not_approved", "closed")
        must(lab.writes() == 0, "something was written after the approval was taken back")
        facts["wrote nothing"] = checks
        # The recovery. The first worker is killed right after a task was made, and the next one goes on
        found = planned()
        facts["batches"] = []
        for turn in range(1, 6):
            target = found.approve_with
            if not target:
                break
            approve(target)
            began, start = time.time(), lab.size()
            if turn == 1:
                lab.by_hand("changed after the approval")
                lab.end("worker")
                lab.start("worker", HOLD)
            job = lab.sdk.recovery.apply(target)
            if turn == 1:
                while not (held := next((x for x in lab.noted(start) if x["event"] == "held"), None)):
                    must(time.time() - began < 900 and lab.running["worker"].poll() is None, "the worker never came to the moment at which it is killed")
                    time.sleep(0.1)
                lab.end("worker", signal.SIGKILL)
                lead = next(x for x in lab.batch if held["about"] in (x["email"], lab.contacts.get(x["email"])))
                lab.stopped[str(lead["lead"])] = {"kind": held["kind"], "when": HOLD.split(":")[2]}
                lab.phase("apply, until the worker was killed", began, start, killed=f"{held['kind']}, after")
                print(f"  the worker was killed at {HOLD}", flush=True)
                began, start = time.time(), lab.size()
                lab.start("worker")
            done = job.wait(timeout=LEASE + 3600)
            lab.phase("apply", began, start)
            ended: dict[str, int] = {}
            for x in done.leads:
                if x.plan:
                    ended[x.status] = ended.get(x.status, 0) + 1
            facts["batches"].append({"leads": len(found.plans), "ended": ended})
            print(f"  {target}: job {job.status}, {ended}" + (f", stopped: {tidy(lab, done.stopped)}" if done.stopped else ""), flush=True)
            before = lab.writes()
            time.sleep(62)
            must(lab.writes() == before, "something was written after the job was over")
            found = planned()
        must(not found.approve_with, "after five rounds there is still something to recover")
        facts["rounds"] = len(facts["batches"])
        lab.said = {str(x.position): x.state for x in found.without_plan}
        must(len(lab.said) == len(lab.batch), f"the answer is about {len(lab.said)} leads")
        count = {s: sum(x == s for x in lab.said.values()) for s in sorted(set(lab.said.values()))}
        facts["found in the end"] = count
        facts["the journal"] = {w: n for w in ("batch", "used", "sent", "cancelled") if (n := sum(json.loads(x).get("what") == w for x in (lab.folder / "journal").read_text().splitlines()))}
        logs = "".join((lab.folder / f"{x}.log").read_text() for x in ("api", "worker"))
        must(not any(k and k in logs for k in (lab.token, lab.bot, lab.key, lab.reader)) and "@example.com" not in logs, "a key or an address is in a log")
        facts["keys or addresses in the logs"] = 0
        return facts
    finally:
        for what in list(lab.running):
            lab.end(what, signal.SIGTERM if what == "worker" else signal.SIGKILL)


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] in ("api", "worker"):
        the_api(Path(sys.argv[2])) if sys.argv[1] == "api" else the_worker()
        return 0
    if not os.environ.get("DEXRAFLOW_OWNER_DSN"):
        raise SystemExit("set DEXRAFLOW_OWNER_DSN: a PostgreSQL on this computer that may be changed")
    batch_lab.BatchLab, batch_lab.rounds = ServerLab, rounds        # type: ignore[misc]
    return batch_lab.main()


if __name__ == "__main__":
    raise SystemExit(main())
