"""Run the recovery engine against a real n8n, scenario by scenario. Opt-in: no test or CI job starts this.

    python examples/recovery-lab/lab.py                                  # real n8n, simulated HubSpot
    python examples/recovery-lab/lab.py --hubspot real --account 1234    # real n8n, real HubSpot test account

n8n runs real workflows whose steps call a relay on this computer. The relay passes each request on
to HubSpot, or refuses it or loses its answer, as the scenario wants. So n8n's record of a failure
is real, and the key for HubSpot never enters n8n. See README.md for the setup and the safeguards.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import requests

from dexraflow.crm.hubspot import API, HubSpotCRM, HubSpotError
from dexraflow.errors import DexraflowError
from dexraflow.recovery import policy as policies
from dexraflow.recovery.batch import Batches, counts
from dexraflow.recovery.destinations import DestinationError
from dexraflow.recovery.engine import RecoveryEngine
from dexraflow.recovery.hubspot import HubSpotDestination
from dexraflow.recovery.ledger import Ledger
from dexraflow.recovery.n8n import N8nEvidence
from dexraflow.testing.fake_http import FakeResponse
from dexraflow.testing.recovery_sim import Crash, SimHubSpot

PORT = 5691
MOST_REAL = 10                                      # leads in the batch, when HubSpot is the real one
TITLE, COMPANY, SUBJECT = "Head of Testing", "Dexraflow test data", "Dexraflow test follow-up"
STEPS = (("Create contact", "contact"), ("Update qualification", "qualify"), ("Assign owner", "owner"), ("Create follow-up task", "task"))
BLOCKED = {3: ("missing downstream notification", "in a lab of its own: slack_lab.py"),
           4: ("missing outreach enrollment", "in a lab of its own: lemlist_lab.py"),
           5: ("duplicate enrollment", "in a lab of its own: lemlist_lab.py"),
           17: ("cross-tenant isolation", "Dexraflow has no tenants. One installation serves one HubSpot account")}

POLICY = """policy: dxlab
version: 1
mode: approval_required
workflow: {{connector: n8n, id: "{workflow}"}}
sources: {{lead: Webhook, source: Score lead, contact: Create contact}}
subject: {{key: hubspot_contact_id, from: contact.id, correlation: lead.body.email}}
outcome:
  destination: hubspot
  object: contact
  step: Update qualification
  required_fields:
    jobtitle: {{expected_from: source.title}}
    company: {{expected_from: source.company, one_of: ["{company}"]}}
  owner: {{step: Assign owner, route_by: source.region, routes: {{emea: "{owner}"}}}}
  task: {{step: Create follow-up task, subject: Dexraflow test follow-up, body: Made-up lead. Nothing to do.}}
recovery:
  allowed_actions: [update_contact_properties, assign_contact_owner, create_follow_up_task]
  allowed_fields: [jobtitle, company]
  max_attempts: 2
  approval_expiry_minutes: 10
  settle_minutes: 1
"""


class Listening(ThreadingHTTPServer):
    """n8n opens up to 50 connections at once. With Python's own queue of 5, some time out before they get here, and leads would fail that were not meant to."""
    request_queue_size = 128


class Tap:
    """The network session of the HubSpot client: counts what is sent and injects one kind of trouble."""

    def __init__(self, base: Any):
        self.base, self.headers, self.sent = base, base.headers, []
        self.lock, self.trouble = threading.Lock(), None
        self.down = False

    def request(self, method: str, url: str, **kw: Any) -> Any:
        write = method == "PATCH" or (method == "POST" and url.endswith("/tasks"))
        if self.down and not write:
            self.sent.append((method, 503))
            return FakeResponse(503, {"message": "injected by the lab"})
        if write and self.trouble == "429":
            self.trouble = None
            self.sent.append((method, 429))
            return FakeResponse(429, {"message": "injected by the lab"}, {"Retry-After": "1"})
        with self.lock:
            r = self.base.request(method, url, **kw)
        self.sent.append((method, r.status_code))
        if write and self.trouble == "crash":
            self.trouble = None
            raise Crash()
        if write and self.trouble == "down after":
            self.down = True
        return r

    @property
    def writes(self) -> int:
        return sum(status < 300 for method, status in self.sent if method == "PATCH" or status == 201)


class Lab:
    def __init__(self, a: argparse.Namespace):
        self.a, self.run = a, datetime.now(timezone.utc).strftime("%m%d%H%M%S")
        self.n8n, self.reader = os.environ["N8N_API_URL"].rstrip("/"), os.environ["N8N_API_KEY"]
        self.admin = {"X-N8N-API-KEY": os.environ["N8N_ADMIN_KEY"]}
        self.faults: dict[tuple[str, str], Any] = {}
        self.contacts: dict[str, str] = {}
        self.asked: set[str] = set()            # addresses a contact was asked for, whether or not an answer came
        self.tasks: list[str] = []
        self.credential = ""                    # a made-up one in n8n, when a lab needs it
        self.lock, self.cleanup = threading.Lock(), a.out.with_name(f"{a.out.name}.{self.run}.cleanup.json")
        self.tmp, self.workflows = Path(tempfile.mkdtemp(prefix="dxlab-")), {}
        self.real = a.hubspot == "real"
        if self.real:
            self.base: Any = requests.Session()
            self.portal, token = a.account, os.environ["HUBSPOT_ACCESS_TOKEN"]
        else:
            self.base, self.portal, token = SimHubSpot(lambda: datetime.now(timezone.utc)), "4242", "made-up"
            self.base.defined |= {"jobtitle", "company"}
        self.token = token
        self.relay_crm = self.crm(Tap(self.base))
        self.owner = a.owner or sorted(self.relay_crm.owners())[0]
        self.leads, self.reused = self.run, bool(a.contacts)
        if a.contacts:
            self.reuse(a.contacts)

    def reuse(self, file: Path) -> None:
        """Take the contacts of an earlier run that broke off, and make no new one. Only reads, and
        only accepts contacts the lab made and nothing has touched."""
        d = HubSpotDestination(self.relay_crm, read_only=True)
        for cid in json.loads(file.read_text(encoding="utf-8"))["contacts"]:
            s = d.read(cid, ["email", "lastname", "jobtitle", "company", "hubspot_owner_id"])
            v = {k: f.value or "" for k, f in s.fields.items()} if s else {}
            m = re.fullmatch(r"dxlab-(\d+)-\w+@example\.com", v.get("email", ""))
            if not m or v["lastname"] != "Test data" or v["jobtitle"] or v["company"] or v["hubspot_owner_id"] or d.tasks(cid):
                raise SystemExit(f"Contact {cid} is not an untouched contact of the lab. Nothing was written")
            self.leads = m[1]
            self.contacts[v["email"]] = str(cid)
        if len({e.split("-")[1] for e in self.contacts}) != 1:
            raise SystemExit("These contacts are not from one run of the lab. Nothing was written")

    def crm(self, tap: Tap) -> HubSpotCRM:
        return HubSpotCRM(self.token, self.portal, allowed_writes={self.portal}, session=tap)

    # -- the relay: what the steps of the workflow call ---------------------------
    def step(self, name: str, b: dict) -> tuple[int, dict] | None:
        lead, fault = b["lead"], self.faults.get((b["lead"]["email"], name))
        ours = re.fullmatch(rf"dxlab-{self.leads}-\w+@example\.com", str(lead["email"]), re.I)
        if not ours or name != "contact" and str(b.get("contact")) != self.contacts.get(lead["email"]):
            return 400, {"message": "not a lead of this lab"}               # another program found the relay
        if isinstance(fault, int):
            return fault, {"status": "error", "message": f"injected by the lab: {fault}"}
        if fault == "lost before":
            return None
        if fault == "slow 429":
            time.sleep(4)
            return 429, {"status": "error", "message": "injected by the lab: 429"}
        cid, answer = str(b.get("contact") or ""), {}
        if name == "contact":
            cid = self.contact(lead["email"])
            answer = {"id": cid}
        elif name == "qualify":
            self.relay_crm.write("PATCH", f"{API}/crm/v3/objects/contacts/{cid}", action="lab", json={
                "properties": {"jobtitle": lead["title"], "company": lead["company"]}})
        elif name == "owner":
            self.relay_crm.write("PATCH", f"{API}/crm/v3/objects/contacts/{cid}", action="lab", json={"properties": {"hubspot_owner_id": self.owner}})
        elif name == "task":
            self.tasks.append(self.relay_crm.create_task(cid, self.owner, SUBJECT, "Made-up lead. Made by the lab workflow."))
            if self.real:
                self.note()
        return None if fault == "lost after" else (200, answer or {"ok": True})

    def contact(self, email: str) -> str:
        """Create it, or find the one an earlier run of the same lead made."""
        if email not in self.contacts:
            if self.reused:
                raise HubSpotError("the lab was told to make no new contact")
            self.asked.add(email)
            if self.real:
                self.note()                     # before the request: its answer can be lost
                made = self.relay_crm.write("POST", f"{API}/crm/v3/objects/contacts", action="lab", json={
                    "properties": {"email": email, "firstname": "Dexraflow", "lastname": "Test data"}})
                self.contacts[email] = str(made["id"])
                self.note()                     # at once: the list has to survive a run that breaks off
            else:
                self.contacts[email] = self.base.add_contact(str(500 + len(self.contacts)), email=email)
        return self.contacts[email]

    def note(self) -> None:
        """What to remove afterwards, in a file of its own: ids, and the made-up addresses."""
        with self.lock:
            self.cleanup.write_text(json.dumps(
                {"account": self.portal, "contacts": sorted(self.contacts.values()), "tasks": sorted(set(self.tasks)), "emails": sorted(self.asked)}, indent=1), encoding="utf-8")

    def count(self) -> None:
        """Find every task on the lab's contacts, whoever made it: the workflow, n8n's retry or Dexraflow."""
        d, unread = HubSpotDestination(self.crm(Tap(self.base)), read_only=True), []
        for email in sorted(self.asked - set(self.contacts)):                # made perhaps, but no answer came
            try:
                if found := d.find("email", email).object_id:
                    self.contacts[email] = found
            except DestinationError as e:
                unread.append(f"{email} ({e})")
        for contact in list(self.contacts.values()):
            try:
                self.tasks += [t.id for t in d.tasks(contact)]
            except DestinationError as e:
                unread.append(f"{contact} ({e})")
        if self.real:
            self.note()
            print(f"What to remove afterwards: {self.cleanup}")
        print(f"Made in HubSpot ({'real' if self.real else 'simulated'}): {len(self.contacts)} contacts, {len(set(self.tasks))} tasks." +
              (f" The tasks of these contacts could not be read, so look there too: {', '.join(unread)}" if unread else ""), flush=True)

    def serve(self) -> ThreadingHTTPServer:
        lab = self

        class Relay(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def do_POST(self) -> None:
                b = json.loads(self.rfile.read(int(self.headers["content-length"])))
                try:
                    got = lab.step(self.path.strip("/"), b)
                except HubSpotError as e:
                    got = e.status or 502, {"message": str(e)}
                if got is None:
                    self.connection.close()
                    return
                body = json.dumps(got[1]).encode()
                try:
                    self.send_response(got[0])
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except ConnectionError:
                    print(f"n8n did not wait for the answer of {self.path}", flush=True)
        server = Listening(("127.0.0.1", PORT), Relay)
        server.daemon_threads = False           # server_close waits for a request that is still under way
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    # -- n8n ----------------------------------------------------------------------
    def workflow(self, name: str, batch: bool = False, steps: tuple = STEPS, last: dict | None = None, go_on: bool = False) -> None:
        """`go_on`: n8n goes on after a request that fails. By default the first one ends the execution, for every lead."""
        def node(title: str, kind: str, version: float, **parameters: Any) -> dict:
            return {"id": title, "name": title, "type": f"n8n-nodes-base.{kind}", "typeVersion": version, "position": [200 * len(nodes), 0], "parameters": parameters}

        def call(title: str, path: str) -> dict:
            lead = "$json" if path == "contact" else "$('Score lead').item.json"
            contact = "null" if path == "contact" else "$('Create contact').item.json.id"
            return node(title, "httpRequest", 4.2, method="POST", url=f"http://127.0.0.1:{PORT}/{path}", sendBody=True, specifyBody="json",
                        jsonBody=f"={{{{ JSON.stringify({{lead: {lead}, contact: {contact}}}) }}}}", options={"timeout": 60000 * (5 if go_on else 1)})        # many leads at once wait for one HubSpot account
        path, nodes = f"dxlab-{name}-{self.run}", []
        nodes.append({**node("Webhook", "webhook", 2, httpMethod="POST", path=path, responseMode="onReceived", options={}), "webhookId": path})
        if batch:
            nodes.append(node("Score lead", "splitOut", 1, fieldToSplitOut="body.leads", options={}))
        else:
            nodes.append(node("Score lead", "set", 3.4, mode="raw", jsonOutput="={{ JSON.stringify($json.body) }}", options={}))
        for title, step in steps:
            nodes.append(call(title, step) | ({"onError": "continueRegularOutput"} if go_on else {}))
        if last:
            nodes.append({**last, "position": [200 * len(nodes), 0]})
        made = requests.post(f"{self.n8n}/workflows", headers=self.admin, timeout=30, json={
            "name": f"Dexraflow lab {name} {self.run}", "nodes": nodes, "settings": {"executionOrder": "v1"},
            "connections": {x["name"]: {"main": [[{"node": y["name"], "type": "main", "index": 0}]]} for x, y in zip(nodes, nodes[1:])}})
        made.raise_for_status()
        self.workflows[name] = made.json()["id"]
        requests.post(f"{self.n8n}/workflows/{self.workflows[name]}/activate", headers=self.admin, json={}, timeout=30).raise_for_status()

    def fire(self, body: dict, name: str = "handoff") -> None:
        url = f"{self.n8n.removesuffix('/api/v1')}/webhook/dxlab-{name}-{self.run}"
        for _ in range(40):                         # a workflow answers a moment after it was switched on
            r = requests.post(url, json=body, timeout=30)
            if r.status_code != 404:
                return r.raise_for_status()
            time.sleep(0.25)
        raise SystemExit("n8n did not start answering on the lab's webhook")

    def lead(self, tag: str, **more: str) -> dict:
        return {"email": f"dxlab-{self.leads}-{tag}@example.com", "title": TITLE, "company": COMPANY, "region": "emea", **more}

    def ended(self, want: int, name: str = "handoff", minutes: int = 3) -> dict[str, list[dict]]:
        """Every ended execution by the lead it was about, oldest first."""
        for _ in range(240 * minutes):
            r = requests.get(f"{self.n8n}/executions", headers={"X-N8N-API-KEY": self.reader}, timeout=30,
                             params={"workflowId": self.workflows[name], "limit": 100, "includeData": "true"})
            rows = r.json()["data"]
            if len(rows) >= want:
                break
            time.sleep(0.25)
        else:
            raise SystemExit(f"Only {len(rows)} of {want} executions of the {name} workflow ended in {minutes} minutes")
        out: dict[str, list[dict]] = {}
        for e in reversed(rows):
            body = e["data"]["resultData"]["runData"]["Webhook"][0]["data"]["main"][0][0]["json"]["body"]
            out.setdefault(body.get("email", "batch"), []).append(e)
        return out

    def switch_off(self) -> None:
        """The lab's own workflows: off, so that nothing can start them. Its made-up credential: gone."""
        jobs = [(f"Workflow {w} could not be switched off", "post", f"workflows/{w}/deactivate", {"json": {}}) for w in self.workflows.values()]
        if self.credential:
            jobs.append(("The made-up credential could not be deleted", "delete", f"credentials/{self.credential}", {}))
        for what, method, path, more in jobs:
            try:
                requests.request(method, f"{self.n8n}/{path}", headers=self.admin, timeout=30, **more).raise_for_status()
            except requests.RequestException as e:
                print(f"{what}, so do that in n8n: {type(e).__name__}", flush=True)

    # -- Dexraflow ----------------------------------------------------------------
    def case(self, tag: str, name: str = "handoff") -> "Case":
        return Case(self, tag, name)


class Case:
    """One scenario with a ledger, a policy file and a counted HubSpot session of its own."""

    def __init__(self, lab: Lab, tag: str, name: str):
        self.lab, self.email, self.tap = lab, lab.lead(tag)["email"], Tap(lab.base)
        self.execution = str(lab.ran[name].get(self.email if name != "batch" else "batch", [{"id": "0"}])[0]["id"])
        self.contact = lab.contacts.get(self.email, "")
        folder = lab.tmp / tag
        folder.mkdir(exist_ok=True)
        self.path, self.db = folder / "policy.yaml", folder / "ledger.db"
        if not self.path.exists():
            text = POLICY.format(workflow=lab.workflows[name], owner=lab.owner, company=COMPANY)
            if name == "batch":                     # the step that hands on one item for each lead
                text = text.replace("lead: Webhook", "lead: Score lead").replace("lead.body.email", "lead.email").replace("max_attempts", "max_batch_size: 1000\n  max_attempts")
            self.path.write_text(text, encoding="utf-8")

    def engine(self, writes: bool = True) -> RecoveryEngine:
        return RecoveryEngine(N8nEvidence(self.lab.n8n, self.lab.reader), HubSpotDestination(self.lab.crm(self.tap), read_only=not writes), Ledger(self.db))

    def look(self) -> dict[str, str]:
        return {f.kind.split("_")[-1]: f"{f.verification}: {f.reason}" for f in self.engine(False).inspect(policies.load(self.path), self.execution).findings}

    def approved(self) -> int:
        plan, result, _ = self.engine(False).plan(policies.load(self.path), self.execution)
        if not plan:
            raise AssertionError("no plan: " + "; ".join(f"{f.label}: {f.verification}, {f.reason}" for f in result.findings))
        self.engine(False).approve(plan["id"], "Lab", plan["digest"][:12])
        return plan["id"]

    def apply(self, plan: int) -> str:
        return self.engine().apply(plan)["status"]

    def state(self) -> tuple[str | None, str | None, str | None, list[str]]:
        """(job title, company, owner, subjects of the tasks), read from HubSpot directly. The owner
        is "ours", "other" or None."""
        d = HubSpotDestination(self.lab.crm(Tap(self.lab.base)), read_only=True)
        s = d.read(self.contact, ["jobtitle", "company", "hubspot_owner_id"])
        title, company, owner = (s.fields[k].value or None for k in ("jobtitle", "company", "hubspot_owner_id"))
        return title, company, "ours" if owner == self.lab.owner else owner and "other", [t.subject for t in d.tasks(self.contact)]


DONE = (TITLE, COMPANY, "ours", [SUBJECT])
UNTOUCHED = (None, None, None, [])


def refused(do: Callable[[], Any]) -> str:
    try:
        do()
    except DexraflowError as e:
        return f"refused, {e.code}: {str(e)[:160]}"
    raise AssertionError("it was not refused")


def recovers(x: Case, writes: int) -> str:
    plan = x.approved()
    status = x.apply(plan)
    assert (status, x.state(), x.tap.writes) == ("recovered", DONE, writes), (status, x.state(), x.tap.writes)
    again = x.apply(plan)
    assert again == "recovered" and x.tap.writes == writes, "the second apply wrote again"
    return f"recovered with {writes} write(s), read back; a second apply wrote nothing"


def qualification(lab: Lab) -> tuple:
    x = lab.case("s01")
    return x, "the missing title, company, owner and task are proposed, written once and read back", recovers(x, 3)


def owner(lab: Lab) -> tuple:
    x = lab.case("s02")
    return x, "only the owner and the task are written, not the properties that worked", recovers(x, 2)


def lost_success(lab: Lab) -> tuple:
    x = lab.case("s06")
    seen = x.look()
    assert seen["properties"].startswith("VERIFIED_COMPLETE"), seen
    return x, "HubSpot shows that the write arrived, so it is not repeated", "properties: " + seen["properties"] + "; " + recovers(x, 2)


def lost_failure(lab: Lab) -> tuple:
    x = lab.case("s07")
    return x, "after the settle time HubSpot shows nothing, so the write is proposed", recovers(x, 3)


def worker_crash(lab: Lab) -> tuple:
    x = lab.case("s08")
    plan = x.approved()
    x.tap.trouble = "crash"
    try:
        x.apply(plan)
        raise AssertionError("the crash did not happen")
    except Crash:
        pass
    before, status = x.tap.writes, x.apply(plan)
    assert before == 1 and x.tap.writes == 1 and x.state() == (TITLE, COMPANY, None, []), (before, x.tap.writes, x.state())
    return x, "after a crash right behind the first write, the next apply only reads", f"first write found in HubSpot, nothing sent again, plan {status}: the rest needs a new plan"


def manual_update(lab: Lab) -> tuple:
    x = lab.case("s09")
    plan = x.approved()
    lab.relay_crm.write("PATCH", f"{API}/crm/v3/objects/contacts/{x.contact}", action="lab", json={"properties": {"jobtitle": "Changed meanwhile"}})
    said = refused(lambda: x.apply(plan))
    assert x.tap.writes == 0 and x.state() == ("Changed meanwhile", None, None, []), x.state()
    return x, "a change between approval and apply is kept", said


def newer_execution(lab: Lab) -> tuple:
    x = lab.case("s10")
    plan = x.approved()
    lab.faults[(x.email, "qualify")] = "slow 429"           # it changes nothing in HubSpot: only n8n knows of it
    lab.fire(lab.lead("s10", title="Newer title"))
    time.sleep(1.5)
    running = refused(lambda: x.apply(plan))
    lab.ended(lab.fired + 1)
    lab.fired += 1
    ended = x.look()["properties"]
    assert "later" in running and ended.startswith("CONFLICTED") and x.tap.writes == 0 and x.state() == UNTOUCHED, (running, ended, x.state())
    return x, "a later execution about the same contact stops the plan, while it runs and after it", f"while it ran: {running}; after it: {ended}"


def batch(lab: Lab) -> tuple:
    """One execution about several leads. The update of the second and fourth is refused: n8n names only the second."""
    x, policy_leads = lab.case("s11", "batch"), [lab.lead(f"b{i}")["email"] for i in range(lab.a.batch)]
    n, ids = len(policy_leads), [lab.contacts[e] for e in policy_leads]

    def states() -> list:
        out = []
        for x.contact in ids:
            out.append(x.state())
        x.contact = ""
        return out

    def propose() -> dict:
        many = Batches(x.engine(False))
        found = many.engine.survey(policies.load(x.path), x.execution)
        made = many.propose(policies.load(x.path), found)[0]
        assert made, counts(found)
        many.approve(made["id"], "Lab", many.code(made)[0][:12])
        return made | {"written": sum(f.kind == "update_contact_properties" and f.verification == "VERIFIED_COMPLETE" for r in found for f in r.findings)}
    first = propose()
    assert first["written"] == n - 2 and len(first["plans"]) == n, first
    lab.relay_crm.write("PATCH", f"{API}/crm/v3/objects/contacts/{ids[3]}", action="lab", json={"properties": {"jobtitle": "Changed meanwhile"}})
    x.tap.trouble = "crash"
    try:
        Batches(x.engine()).apply(first["id"])
        raise AssertionError("the crash did not happen")
    except Crash:
        pass
    began = time.monotonic()
    r = Batches(x.engine()).apply(first["id"])          # goes on after the crash
    seconds = time.monotonic() - began
    status = [row["status"] for row in r["rows"]]
    assert status[3] == "invalidated" and status.count("recovered") == n - 2 and not r["stopped"], (status, r["stopped"])
    second = propose()                                  # what is left: the first lead's task, and the owner and the task of the changed contact
    assert len(second["plans"]) == 2, second
    Batches(x.engine()).apply(second["id"])
    want = [DONE] * n
    want[3] = ("Changed meanwhile", None, "ours", [SUBJECT])
    writes = 2 * n + 1                                  # an owner and a task for each, and the properties of the second
    assert states() == want and x.tap.writes == writes, (states(), x.tap.writes)
    again = Batches(x.engine()).apply(first["id"])["rows"] + Batches(x.engine()).apply(second["id"])["rows"]
    assert not again and x.tap.writes == writes
    return x, "each lead is recovered by itself: what worked is not written again, a person's change is kept, and a crash stops no other lead", (
        f"{n} leads, n8n named one failure of two. HubSpot showed {first['written']} updates that had worked. After a crash the next apply went on, "
        f"and stopped only for the lead a person had changed. A second batch did what was left. {writes} writes in all, none twice; a further apply wrote nothing. "
        f"{seconds / (n - 1):.1f} s for each lead")


def wrong_hubspot_key(lab: Lab, x: Case) -> str:
    """Only for the real HubSpot: the simulated one takes any key. Nothing can be written with it."""
    wrong = HubSpotDestination(HubSpotCRM("pat-na1-wrong", lab.portal, session=requests.Session()))
    engine = RecoveryEngine(N8nEvidence(lab.n8n, lab.reader), wrong, Ledger(lab.tmp / "wrong-key.db"))
    return refused(lambda: engine.inspect(policies.load(x.path), x.execution))


def credentials(lab: Lab) -> tuple:
    x = lab.case("s12")
    first = recovers(x, 3)
    bad_n8n = refused(lambda: N8nEvidence(lab.n8n, "wrong-key").execution(x.execution))
    said = f"n8n's own 401: {first}. A wrong n8n key: {bad_n8n}"
    if lab.real:
        said += f". A wrong HubSpot key: {wrong_hubspot_key(lab, x)}"
    return x, "a 401 in n8n is recovered with Dexraflow's own key; a wrong key of Dexraflow's stops it", said


def rate_limit(lab: Lab) -> tuple:
    x = lab.case("s13")
    plan = x.approved()
    x.tap.trouble = "429"
    status = x.apply(plan)
    assert status == "recovered" and x.state() == DONE and x.tap.writes == 3 and ("PATCH", 429) in x.tap.sent
    return x, "a refused write is tried once more after the wait HubSpot asks for", "429, then recovered with 3 accepted writes"


def no_history(lab: Lab) -> tuple:
    x = lab.case("s14")
    requests.delete(f"{lab.n8n}/executions/{x.execution}", headers=lab.admin, timeout=30).raise_for_status()
    said = refused(x.approved)
    assert x.tap.writes == 0 and x.state() == UNTOUCHED, x.state()
    return x, "without n8n's record nothing is proposed", said


def policy_violation(lab: Lab) -> tuple:
    x = lab.case("s15")
    seen = x.look()["properties"]
    assert "VERIFIED" not in seen and x.tap.writes == 0 and x.state() == UNTOUCHED, (seen, x.state())
    return x, "a value outside the policy's limits is never proposed", seen


def two_workers(lab: Lab) -> tuple:
    x = lab.case("s16")
    plan, said = x.approved(), []

    def work(_: int) -> None:
        try:
            said.append(x.apply(plan))
        except DexraflowError as e:
            said.append(f"refused, {e.code}")
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(work, range(4)))
    assert x.tap.writes == 3 and x.state() == DONE and "recovered" in said, (x.tap.writes, said)
    return x, "of four workers one writes", f"3 writes in all: {sorted(said)}"


def down_while_verifying(lab: Lab) -> tuple:
    x = lab.case("s18")
    plan = x.approved()
    x.tap.trouble = "down after"
    first = x.apply(plan)
    x.tap.down = False
    x.tap.trouble = None
    sent = x.tap.writes
    second = x.apply(plan)
    assert first == "applying" and sent == 1 and x.tap.writes == 1 and x.state() == (TITLE, COMPANY, None, []), (first, second, sent, x.state())
    return x, "a write that cannot be read back is not called recovered", f"first {first}; after HubSpot was back, read without another write, plan {second}"


SCENARIOS = {1: ("missing CRM qualification", qualification), 2: ("missing owner", owner), 6: ("lost successful response", lost_success),
             7: ("lost unsuccessful response", lost_failure), 8: ("worker crash", worker_crash), 9: ("concurrent manual update", manual_update),
             10: ("newer workflow execution", newer_execution), 11: ("batch failure", batch), 12: ("missing or invalid credentials", credentials),
             13: ("rate limiting", rate_limit), 14: ("missing execution history", no_history), 15: ("policy violation", policy_violation),
             16: ("concurrent recovery workers", two_workers), 18: ("provider unavailable during verification", down_while_verifying)}
FAULTS = {1: ("qualify", 429), 2: ("owner", 429), 6: ("qualify", "lost after"), 7: ("qualify", "lost before"), 8: ("qualify", 429), 9: ("qualify", 429),
          10: ("qualify", 429), 12: ("qualify", 401), 13: ("qualify", 429), 14: ("qualify", 429), 15: ("qualify", 429), 16: ("qualify", 429), 18: ("qualify", 429)}


def compare(lab: Lab) -> list[dict]:
    """The same failure left to n8n's own retry and to Dexraflow. Both against the same HubSpot."""
    out = []
    for tag, title in (("c1", "the task was made, but its answer was lost"), ("c2", "a person corrected the title after the failure")):
        lab.faults[(lab.lead(tag)["email"], "task" if tag == "c1" else "qualify")] = "lost after" if tag == "c1" else 429
        lab.fire(lab.lead(tag))
        lab.fired += 1
    lab.ran["handoff"] = lab.ended(lab.fired)
    for tag, title in (("c1", "the task was made, but its answer was lost"), ("c2", "a person corrected the title after the failure")):
        x = lab.case(tag)
        if tag == "c2":
            lab.relay_crm.write("PATCH", f"{API}/crm/v3/objects/contacts/{x.contact}", action="lab", json={"properties": {"jobtitle": "Corrected by hand"}})
        seen = x.look()
        lab.faults.pop((x.email, "task" if tag == "c1" else "qualify"))
        requests.post(f"{lab.n8n}/executions/{x.execution}/retry", headers=lab.admin, json={}, timeout=60).raise_for_status()
        lab.fired += 1
        lab.ended(lab.fired)
        title_now, _, _, made = x.state()
        out.append({"case": title, "dexraflow": "; ".join(f"{k}: {v}" for k, v in seen.items()), "dexraflow_writes": x.tap.writes,
                    "after_n8n_retry": f"job title {title_now!r}, {len(made)} task(s)"})
    return out


def only_a_test_account(p: argparse.ArgumentParser, a: argparse.Namespace) -> None:
    """Stop before the first write unless HubSpot itself says that this is a test account."""
    if not a.account or a.account not in {x.strip() for x in os.environ.get("ALLOWED_WRITE_PORTALS", "").split(",")}:
        p.error("--account must name the test account, and it must be in ALLOWED_WRITE_PORTALS")
    if not a.owner:
        p.error("--owner must name the owner of the test contacts")
    r = requests.get(f"{API}/account-info/v3/details", headers={"Authorization": f"Bearer {os.environ['HUBSPOT_ACCESS_TOKEN']}"}, timeout=30).json()
    if str(r.get("portalId")) != a.account or r.get("accountType") not in ("DEVELOPER_TEST", "SANDBOX"):
        p.error("the key does not belong to that account, or it is not a HubSpot test account. Nothing was written")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--hubspot", choices=("simulated", "real"), default="simulated")
    p.add_argument("--account", default="", help="the HubSpot test account to write to; needed with --hubspot real")
    p.add_argument("--owner", default="", help="the HubSpot owner id the test contacts get; needed with --hubspot real, as that person can be notified")
    p.add_argument("--contacts", type=Path, help="the .cleanup.json of a run that broke off: use its contacts and make no new ones")
    p.add_argument("--batch", type=int, default=5, metavar="N", help=f"leads in the batch of scenario 11, from 5. At most {MOST_REAL} with --hubspot real")
    p.add_argument("--n8n-version", default="not stated")
    p.add_argument("--out", type=Path, default=Path("recovery-lab-results.json"))
    a = p.parse_args()
    if missing := [k for k in ("N8N_API_URL", "N8N_API_KEY", "N8N_ADMIN_KEY", *(["HUBSPOT_ACCESS_TOKEN"] if a.hubspot == "real" else [])) if not os.environ.get(k)]:
        p.error("set " + ", ".join(missing))
    if a.hubspot == "real":
        only_a_test_account(p, a)
        if a.contacts and not a.contacts.is_file():
            p.error("--contacts must name the .cleanup.json file of an earlier run")
    if not 5 <= a.batch <= (MOST_REAL if a.hubspot == "real" else 1000):
        p.error("--batch is out of range")
    lab = Lab(a)
    if lab.real:                                    # before the first write: without this list nothing starts
        try:
            a.out.parent.mkdir(parents=True, exist_ok=True)
            lab.note()
        except OSError as e:
            p.error(f"the list of what to remove afterwards cannot be written: {e}. Nothing was written to HubSpot")
    server = lab.serve()
    started = time.monotonic()
    commit = subprocess.run(["git", "describe", "--always", "--dirty"], capture_output=True, text=True, check=False).stdout.strip()
    rows: list[dict] = []
    try:
        lab.workflow("handoff")
        lab.workflow("batch", batch=True)
        lab.ran, lab.fired = {}, len(FAULTS)
        for n, (step, fault) in FAULTS.items():
            lead = lab.lead(f"s{n:02}", **({"company": "Not on the list"} if n == 15 else {}))
            lab.faults[(lead["email"], step)] = fault
            lab.fire(lead)
        many = [lab.lead(f"b{i}") for i in range(a.batch)]
        lab.faults[(many[1]["email"], "qualify")], lab.faults[(many[3]["email"], "qualify")] = 429, 503
        lab.fire({"leads": many}, "batch")
        lab.ran = {"handoff": lab.ended(lab.fired), "batch": lab.ended(1, "batch")}
        ended = time.monotonic()
        print(f"n8n ran {lab.fired + 1} executions.", flush=True)

        def one(n: int) -> dict:
            name, scenario = SCENARIOS[n]
            row, began = {"scenario": n, "name": name}, time.monotonic()
            try:
                x, expected, observed = scenario(lab)
                row |= {"result": "pass", "expected": expected, "observed": observed, "n8n_execution": x.execution, "hubspot_contact": ("…" + x.contact[-4:]) if x.contact else None,
                        "accepted_writes": x.tap.writes, "hubspot_answers": {f"{m} {s}": x.tap.sent.count((m, s)) for m, s in dict.fromkeys(x.tap.sent)}}
            except Exception as e:  # noqa: BLE001  one broken scenario must not hide the others
                row |= {"result": "fail", "observed": f"{type(e).__name__}: {str(e)[:400]}"}
            return row | {"seconds": round(time.monotonic() - began, 1)}
        lost = {6, 7, 11}                           # in 11 nothing is known of the leads n8n does not name
        with ThreadPoolExecutor(6) as pool:
            rows = list(pool.map(one, [n for n in SCENARIOS if n != 10 and n not in lost]))
            lab.fired -= 1                          # scenario 14 deleted one
            rows.append(one(10))
            try:
                comparison = compare(lab)
            except Exception as e:  # noqa: BLE001  the results so far are worth keeping
                comparison = [{"case": "the comparison broke off", "after_n8n_retry": f"{type(e).__name__}: {str(e)[:300]}", "dexraflow_writes": None}]
            print("Waiting out the settle time of a lost answer ...", flush=True)
            time.sleep(max(0, 62 - (time.monotonic() - ended)))
            rows += pool.map(one, sorted(lost))
    finally:
        lab.switch_off()
        server.shutdown()
        server.server_close()
        lab.count()
    rows += [{"scenario": n, "name": name, "result": "blocked", "observed": why} for n, (name, why) in BLOCKED.items()]
    rows.sort(key=lambda r: r["scenario"])
    report = {"date": datetime.now(timezone.utc).isoformat(timespec="seconds"), "commit": commit, "n8n": {"real": True, "version": a.n8n_version},
              "hubspot": {"real": lab.real, "environment": "developer test account" if lab.real else "simulated in this process"},
              "verification": "job title, company, owner and tasks read from HubSpot after each scenario, in 11 for every lead", "scenarios": rows, "comparison": comparison}
    a.out.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    for r in rows:
        print(f"{r['scenario']:>3} {r['result']:<8} {r['name']} ({r.get('seconds', 0)} s): {r['observed'][:170]}")
    for c in comparison:
        print(f"    {c['case']}: n8n retry -> {c['after_n8n_retry']}; Dexraflow wrote {c['dexraflow_writes']}")
    print(f"{time.monotonic() - started:.0f} seconds. Written to {a.out}")
    return 1 if any(r["result"] == "fail" for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
