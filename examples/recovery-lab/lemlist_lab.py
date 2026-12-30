"""Add missing leads to a lemlist campaign with a real n8n, scenario by scenario. Opt-in: no test or CI job starts this.

    python examples/recovery-lab/lemlist_lab.py                                        # real n8n, simulated lemlist
    python examples/recovery-lab/lemlist_lab.py --lemlist real --campaign cam_XXXX     # real n8n, one real test campaign
    python examples/recovery-lab/lemlist_lab.py --lemlist real --campaign cam_XXXX --remove FILE.leads.json

HubSpot is always simulated here. In lemlist it writes to the one campaign you name, at most 12 made-up leads
at example.com, removes one or two of them and unsubscribes one. It never launches a lead, and it stops before
the first write unless the campaign is empty, has no steps, and does not launch leads by itself. See README.md.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import requests

from dexraflow.errors import DexraflowError
from dexraflow.recovery import policy as policies
from dexraflow.recovery.engine import RecoveryEngine
from dexraflow.recovery.hubspot import HubSpotDestination
from dexraflow.recovery.ledger import APPLYING, Ledger
from dexraflow.recovery.lemlist import API, MARK, LemlistCampaigns
from dexraflow.recovery.model import ENROLL
from dexraflow.recovery.n8n import N8nEvidence
from dexraflow.testing.fake_http import FakeResponse
from dexraflow.testing.recovery_sim import Crash, SimLemlist
from lab import COMPANY, STEPS, TITLE, Case, Lab, refused

ADD, LIMIT, OURS = "Add to campaign", 12, re.compile(r"dxlab-\d+-[a-z]\d+@example\.com", re.I)
LIST = "/v2/unsubscribes/variables/"

POLICY = """policy: dxlab_enrollment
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
  enrollment: {{destination: lemlist, step: {add}, campaign: {campaign}, email: lead.body.email, include: {{region: source.region}}}}
recovery:
  allowed_actions: [update_contact_properties, enroll_in_campaign]
  allowed_fields: [jobtitle, company]
  max_attempts: 2
  approval_expiry_minutes: 10
  settle_minutes: 1
"""


def must(ok: Any, why: Any) -> None:
    """Like assert, but `python -O` does not remove it."""
    if not ok:
        raise AssertionError(why)


class Simulated(SimLemlist):
    """The package's simulator, and the pages only the lab uses."""

    def answer(self, method: str, path: str, kw: dict) -> FakeResponse:
        m = re.fullmatch(r"/api/campaigns/([^/]+)/(sequences|leads/([^/]*))", path)
        if m and method == "GET":
            return FakeResponse(200, {"seq_1": {"_id": "seq_1", "steps": []}} if m[2] == "sequences" else [{"_id": x["_id"], "contactId": x["contactId"]} for x in self.leads])
        if m and method == "DELETE":
            leave = (kw.get("params") or {}).get("action") == "remove"
            lead = next((x for x in self.leads if m[3] == (x["_id"] if leave else x["variables"]["email"])), None)
            if not lead:
                return FakeResponse(404, {"error": "An email is required to unsub a lead"})
            if leave:
                self.leads.remove(lead)
            else:                               # as on the real one: the contact's `unsubscribed` stays false
                self.unsubscribed.add(m[3])
                self.contacts[m[3]]["fields"]["unsubEmail"] = True
            return FakeResponse(200, {"_id": lead["_id"]})
        if method == "POST" and (m := re.fullmatch(r"/api/v2/unsubscribes/variables/(.+)", path)):
            self.unsubscribed.add(m[1])
            return FakeResponse(200, {"_id": "uns_1", "value": m[1], "source": "api"})
        return super().answer(method, path, kw)


class OneCampaign:
    """Every request to lemlist goes through here, also those of Dexraflow: one campaign, made-up leads, few writes."""

    def __init__(self, base: Any, campaign: str, note: Path, pause: float = 0):
        self.base, self.campaign, self.note, self.pause = base, campaign, note, pause
        self.tried, self.most, self.lock, self.last, self.open = 0, LIMIT, threading.Lock(), 0.0, False
        self.emails: set[str] = set()
        self.made: dict[str, str] = {}          # lead id -> address

    def keep(self) -> None:
        self.note.write_text(json.dumps({"campaign": self.campaign, "tried": self.tried, "emails": sorted(self.emails), "leads": self.made}, indent=1), encoding="utf-8")

    def request(self, method: str, url: str, **kw: Any) -> Any:
        must(url.startswith(API + "/"), "the lab only calls lemlist")
        path, body = unquote(url.removeprefix(API)), kw.get("json") or {}
        here = f"/campaigns/{self.campaign}"
        with self.lock:
            if method == "GET":
                who = re.fullmatch(r"/(?:leads|v2/unsubscribes/variables)/(.+)", path) or path == "/contacts" and (path, str(kw["params"]["idsOrEmails"]))
                must(path in ("/team", here, f"{here}/settings", f"{here}/sequences", f"{here}/leads/") or who and (OURS.fullmatch(who[1]) or who[1].lower() == "example.com"),
                     "the lab only reads its own campaign and leads")
            elif method == "POST" and path.startswith(LIST):
                must(self.open and OURS.fullmatch(path.removeprefix(LIST)), "the lab only puts its own made-up addresses on the unsubscribe list")
                self.emails.add(path.removeprefix(LIST))
                self.keep()
            elif method == "POST":
                must(self.open, "the campaign was not checked yet")
                must(path == f"{here}/leads/" and OURS.fullmatch(str(body.get("email"))), "the lab only adds its own made-up leads to its own campaign")
                must(self.tried < self.most, f"the lab adds at most {self.most} leads")
                self.tried += 1
                self.emails.add(body["email"])
                self.keep()                     # before the request: the list has to survive a lost answer
            else:
                must(method == "DELETE" and path.removeprefix(f"{here}/leads/") in {*self.made, *self.made.values()}, "the lab only removes its own leads")
            time.sleep(max(0, self.last + self.pause - time.monotonic()))
            self.last = time.monotonic()
            r = self.base.request(method, url, **kw)
            if method == "POST" and not path.startswith(LIST) and r.status_code == 200:
                self.made[str(r.json()["_id"])] = body["email"]
                self.keep()
        return r


class LemlistTap:
    """The lemlist session of one scenario: counts what Dexraflow adds and loses one answer."""

    def __init__(self, base: OneCampaign):
        self.base, self.trouble, self.sent = base, None, []

    def request(self, method: str, url: str, **kw: Any) -> Any:
        if method == "POST" and self.trouble == "never sent":
            self.trouble = None
            self.sent.append((method, 0))
            raise requests.ReadTimeout("injected by the lab: the request never reached lemlist")
        r = self.base.request(method, url, **kw)
        self.sent.append((method, r.status_code))
        if method == "POST" and self.trouble and r.status_code == 200:
            trouble, self.trouble = self.trouble, None
            raise Crash() if trouble == "crash" else requests.ReadTimeout("injected by the lab: the answer is lost")
        return r

    @property
    def posts(self) -> int:
        return sum(method == "POST" for method, _ in self.sent)


class LemlistLab(Lab):
    def __init__(self, a: argparse.Namespace):
        super().__init__(a)
        self.real_lemlist, self.campaign = a.lemlist == "real", a.campaign
        self.key = os.environ["LEMLIST_API_KEY"].strip() if self.real_lemlist else "made-up"
        self.lemlist = OneCampaign(requests.Session() if self.real_lemlist else Simulated(lambda: datetime.now(timezone.utc), campaigns=(a.campaign,)),
                                   a.campaign, a.out.with_name(f"{a.out.name}.{self.run}.leads.json"), 0.15 if self.real_lemlist else 0)
        self.facts: dict[str, Any] = {}         # what the documentation leaves open

    def ask_lemlist(self, method: str, path: str, none: bool = False, **kw: Any) -> Any:
        """lemlist without Dexraflow's own code, to act as n8n or as a person, and to check the result."""
        for _ in range(4):
            r = self.lemlist.request(method, f"{API}{path}", auth=("", self.key), timeout=30, allow_redirects=False, **kw)
            if r.status_code != 429:
                break
            time.sleep(min(60, int(r.headers.get("Retry-After") or 2)))
        if none and r.status_code == 404:
            return None
        must(r.status_code == 200, f"lemlist answered {method} with HTTP {r.status_code}: {str(getattr(r, 'text', ''))[:120]}")
        return r.json()

    def safe(self) -> None:
        """Stop before the first write if anything could be sent from this campaign."""
        here = f"/campaigns/{self.campaign}"
        steps = self.ask_lemlist("GET", f"{here}/sequences")
        must(isinstance(steps, dict) and steps and all(isinstance(s, dict) and s.get("steps") == [] for s in steps.values()), "the campaign has steps. Use one without any")
        must(self.ask_lemlist("GET", f"{here}/settings")["automation"]["autoReview"] is False, "the campaign launches new leads by itself. Switch that off")
        must(self.ask_lemlist("GET", f"{here}/leads/") == [], "the campaign has leads already. Use an empty one, or remove the lab's with --remove")
        self.lemlist.open = True
        self.lemlist.keep()                     # without this list nothing starts

    def add(self, email: str) -> str:
        return self.ask_lemlist("POST", f"/campaigns/{self.campaign}/leads/", params={"deduplicate": "true"}, json={"email": email, "region": "emea"})["_id"]

    def enrolled(self, email: str) -> list[dict]:
        return self.ask_lemlist("GET", f"/leads/{quote(email, safe='')}", none=True, params={"version": "v2"}) or []

    def step(self, name: str, b: dict) -> tuple[int, dict] | None:
        if name != "add":
            return super().step(name, b)
        email = b["lead"]["email"]
        if email not in self.leads_of_the_run:              # another program found the relay
            return 400, {"message": "not a lead of this lab"}
        fault = self.faults.get((email, name))
        if isinstance(fault, int):
            return fault, {"message": f"injected by the lab: {fault}"}
        if fault == "lost before":
            return None
        lead = self.add(email)
        # The answer looks like lemlist's own: its id tells Dexraflow that this step added the lead.
        return None if fault == "lost after" else (200, {"_id": lead, "campaignId": self.campaign, "email": email})

    def lemlist_node(self) -> dict:
        """n8n's own lemlist node with a made-up key. lemlist itself refuses it, so it can never add anyone."""
        r = requests.post(f"{self.n8n}/credentials", headers=self.admin, timeout=30,
                          json={"name": f"Dexraflow lab {self.run}, made up", "type": "lemlistApi", "data": {"apiKey": "made-up"}})
        r.raise_for_status()
        self.credential = str(r.json()["id"])
        return {"id": ADD, "name": ADD, "type": "n8n-nodes-base.lemlist", "typeVersion": 2.1, "credentials": {"lemlistApi": {"id": self.credential, "name": r.json()["name"]}},
                "parameters": {"resource": "lead", "operation": "create", "campaignId": self.campaign, "email": "={{ $('Score lead').item.json.email }}",
                               "additionalFields": {"deduplicate": True}}}


class Enrolling(Case):
    def __init__(self, lab: LemlistLab, tag: str, name: str = "handoff"):
        super().__init__(lab, tag, name)
        self.path.write_text(POLICY.format(workflow=lab.workflows[name], company=COMPANY, add=ADD, campaign=lab.campaign), encoding="utf-8")
        self.lemlist, self.rounds = LemlistTap(lab.lemlist), 0

    def engine(self, writes: bool = True, allowed: bool = True) -> RecoveryEngine:
        out = LemlistCampaigns(self.lab.key, {self.lab.campaign} if allowed else set(), read_only=not writes, session=self.lemlist)
        return RecoveryEngine(N8nEvidence(self.lab.n8n, self.lab.reader), HubSpotDestination(self.lab.crm(self.tap), read_only=not writes), Ledger(self.db), outreach=out)

    def settled(self, plan: int) -> str:
        """Apply, and again while lemlist does not show the lead yet. Every later apply may only read."""
        for self.rounds in range(1, 7):
            status = self.apply(plan)
            if status != APPLYING:
                return status
            time.sleep(5)
        return status

    def one(self, posts: int = 1, ours: bool = True) -> dict:
        """The one lead with this address, read without Dexraflow's code."""
        rows = self.lab.enrolled(self.email.lower())
        must(len(rows) == 1 and self.lemlist.posts == posts, f"{len(rows)} lead(s) in lemlist, {self.lemlist.posts} sent by Dexraflow")
        must(rows[0]["campaign"]["id"] == self.lab.campaign and bool(rows[0]["variables"].get(MARK)) == ours, "the lead is not the one that was expected")
        must(self.state()[:2] == (TITLE, COMPANY), self.state())
        return rows[0]

    def finding(self) -> Any:
        plan, result, _ = self.engine(False).plan(policies.load(self.path), self.execution)
        f = next(f for f in result.findings if f.kind == ENROLL)
        must(f.recoverable == bool(plan and ENROLL in [a["kind"] for a in plan["body"]["actions"]]), "the plan and the finding do not agree")
        return f

    def abstains(self, because: str) -> str:
        f = self.finding()
        must(because in f.reason and not f.recoverable, f"{f.verification}: {f.reason}")
        return f"{f.verification}: {f.reason}"


def missing(lab: LemlistLab) -> tuple:
    x = Enrolling(lab, "l01")
    plan = x.approved()
    must(x.lemlist.posts == 0 and not lab.enrolled(x.email), "somebody was added before apply")
    blocked = Enrolling(lab, "l01")
    said = refused(lambda: blocked.engine(allowed=False).apply(plan))
    must("DX302" in said and "ALLOWED_WRITE_CAMPAIGNS" in said and blocked.lemlist.posts == 0 and x.state()[:2] == (None, None), said)
    status, rounds = x.settled(plan), x.rounds
    lead = x.one()
    again = x.apply(plan)
    x.one()
    must((status, again) == ("recovered", "recovered") and lead["variables"].get("region") == "emea", (status, again))
    lab.facts |= {"applies_until_a_new_lead_was_seen": rounds, "status_of_a_new_lead": lead.get("status"), "state_of_a_new_lead": lead.get("state")}
    return x, "the fields are repaired first, then the lead is added once; without the campaign in the guard nothing is written", \
        f"guard empty: {said}; then recovered after {rounds} apply, 1 lead; a second apply added nothing"


def refused_by_lemlist(lab: LemlistLab) -> tuple:
    x = Enrolling(lab, "l02", "node")
    run = lab.ran["node"][x.email][0]["data"]["resultData"]["runData"][ADD][-1]
    error = run.get("error") or {}
    must("401" in json.dumps(error) or "authentication" in json.dumps(error).lower(), json.dumps(error)[:300])
    status = x.settled(x.approved())
    x.one()
    must(status == "recovered", status)
    return x, "n8n's own lemlist node was refused by lemlist (made-up key), so the lead is added once", f"n8n recorded: {str(error.get('message'))[:100]}; {status}, 1 lead"


def there(lab: LemlistLab) -> tuple:
    x = Enrolling(lab, "l03")
    seen = x.look()["campaign"]
    x.one(posts=0, ours=False)
    must(seen.startswith("VERIFIED_COMPLETE"), seen)
    must(not x.finding().recoverable, "a plan would add the lead again")
    return x, "n8n's request arrived although its answer was lost, so nobody is added", seen


def lost(lab: LemlistLab) -> tuple:
    x = Enrolling(lab, "l04")
    f = x.finding()
    must(f.recoverable and not lab.enrolled(x.email), f"{f.verification}: {f.reason}")
    status = x.settled(x.approved())
    x.one()
    must(status == "recovered", status)
    return x, "n8n's request never arrived: added once after the settle time, because lemlist refuses a second one", f"{status}, 1 lead"


def answer_lost(lab: LemlistLab) -> tuple:
    x = Enrolling(lab, "l05")
    plan = x.approved()
    x.lemlist.trouble = "lost"
    status = x.settled(plan)
    again = x.apply(plan)
    x.one()
    must((status, again) == ("recovered", "recovered"), (status, again))
    return x, "lemlist's answer to Dexraflow is lost: the lead is found by its mark and not added again", f"{status} after {x.rounds} apply, 1 request, 1 lead"


def crash(lab: LemlistLab) -> tuple:
    x = Enrolling(lab, "l06")
    plan = x.approved()
    x.lemlist.trouble = "crash"
    try:
        x.apply(plan)
        raise AssertionError("the crash did not happen")
    except Crash:
        pass
    status = x.settled(plan)
    x.one()
    must(status == "recovered", status)
    return x, "after a crash right behind the request, the next apply only reads", f"{status}, 1 request, 1 lead"


def workers(lab: LemlistLab) -> tuple:
    x = Enrolling(lab, "l07")
    plan, said = x.approved(), []

    def work(_: int) -> None:
        try:
            said.append(x.apply(plan))
        except DexraflowError as e:
            said.append(f"refused, {e.code}")
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(work, range(4)))
    status = x.settled(plan)
    x.one()
    must(status == "recovered", (status, said))
    return x, "of four workers one adds the lead", f"{sorted(said)}, 1 request, 1 lead"


def removed(lab: LemlistLab) -> tuple:
    x = Enrolling(lab, "l08")
    lead = x.one(posts=0, ours=False)
    lab.ask_lemlist("DELETE", f"/campaigns/{lab.campaign}/leads/{lead['_id']}", params={"action": "remove"})
    for _ in range(12):
        contact = (lab.ask_lemlist("GET", "/contacts", none=True, params={"idsOrEmails": x.email}) or [None])[0]
        if not lab.enrolled(x.email) and not (contact or {}).get("campaigns"):
            break
        time.sleep(5 if lab.real_lemlist else 0)
    lab.facts |= {"contact_stays_after_the_lead_is_removed": contact is not None, "campaigns_of_a_contact_in_none": (contact or {}).get("campaigns", "not in the answer"),
                  "unsubscribed_is_a_yes_or_no": isinstance((contact or {}).get("unsubscribed"), bool)}
    seen = x.finding()
    must(not seen.recoverable and "it is not in the campaign now" in seen.reason, f"{seen.verification}: {seen.reason}")
    return x, "a lead that a person removed is not put back", f"{seen.verification}: {seen.reason}"


def capitals(lab: LemlistLab) -> tuple:
    x = Enrolling(lab, "l09")
    lab.facts["a_lookup_ignores_capitals"] = bool(lab.enrolled(x.email))
    seen = x.look()["campaign"]
    must(seen.startswith("VERIFIED_COMPLETE") and x.lemlist.posts == 0, seen)
    return x, "a lead that is there in small letters is found, although the workflow wrote capitals", seen


def opted_out(lab: LemlistLab) -> tuple:
    x = Enrolling(lab, "l10")
    lead = lab.add(x.email)
    lab.ask_lemlist("DELETE", f"/campaigns/{lab.campaign}/leads/{quote(x.email, safe='')}")   # by the address, and without action=remove, lemlist unsubscribes the person
    left = lab.enrolled(x.email)
    contact = lab.ask_lemlist("GET", "/contacts", params={"idsOrEmails": x.email})[0]
    lab.facts |= {"an_unsubscribed_lead_stays_in_the_campaign": bool(left), "contact_after_an_opt_out": {"unsubscribed": contact["unsubscribed"], "unsubEmail": contact["fields"].get("unsubEmail")}}
    if left:
        lab.ask_lemlist("DELETE", f"/campaigns/{lab.campaign}/leads/{lead}", params={"action": "remove"})
    for _ in range(12):
        f = x.finding()
        if "unsubscribe" in f.reason:
            break
        time.sleep(5 if lab.real_lemlist else 0)
    must(not f.recoverable and "unsubscribe" in f.reason and x.lemlist.posts == 0, f"{f.verification}: {f.reason}")
    return x, "somebody who opted out in lemlist is not added", f"{f.verification}: {f.reason}"


def never_sent(lab: LemlistLab) -> tuple:
    x = Enrolling(lab, "l11")
    plan = x.approved()
    x.lemlist.trouble = "never sent"
    said = []
    for _ in range(2):
        try:
            said.append(x.apply(plan))
        except DexraflowError as e:
            said.append(f"refused, {e.code}")
    must("recovered" not in said and x.lemlist.posts == 1 and not lab.enrolled(x.email), said)
    return x, "Dexraflow's own request is lost: it is not called recovered, and not sent a second time", f"{said}, no lead"


SCENARIOS = {"l01": ("a failed update kept the lead from being added", missing, "qualify", 429), "l02": ("lemlist refused n8n's request", refused_by_lemlist, "", None),
             "l03": ("n8n's request arrived, its answer was lost", there, "add", "lost after"), "l04": ("n8n's request was lost", lost, "add", "lost before"),
             "l05": ("the answer to Dexraflow's request is lost", answer_lost, "qualify", 429), "l06": ("crash right after the request", crash, "qualify", 429),
             "l07": ("four workers at once", workers, "qualify", 429), "l08": ("a person removed the lead", removed, "", None),
             "l09": ("the address in capitals", capitals, "add", "lost after"), "l10": ("the person opted out", opted_out, "qualify", 429),
             "l11": ("Dexraflow's own request never arrives", never_sent, "qualify", 429)}


def remove(lab: LemlistLab, file: Path) -> int:
    """Take the lab's own leads out of the campaign again. The contacts stay in lemlist."""
    kept = json.loads(file.read_text(encoding="utf-8"))
    must(kept["campaign"] == lab.campaign and all(OURS.fullmatch(e) for e in kept["emails"]), "this file is not from this campaign and lab")
    here = {x["_id"]: e for e in kept["emails"] for x in lab.enrolled(e) if x["campaign"]["id"] == lab.campaign}
    lab.lemlist.made = dict(here)
    for lead in here:
        lab.ask_lemlist("DELETE", f"/campaigns/{lab.campaign}/leads/{lead}", params={"action": "remove"})
    print(f"Removed {len(here)} leads. The file names {len(kept['leads'])}: any other was not in the campaign any more. Their contacts are still in lemlist.")
    return 0


def only_an_allowed_campaign(p: argparse.ArgumentParser, a: argparse.Namespace) -> None:
    if not re.fullmatch(r"cam_\w+", a.campaign) or a.campaign not in {x.strip() for x in os.environ.get("ALLOWED_WRITE_CAMPAIGNS", "").split(",")}:
        p.error("--campaign must name the test campaign, and it must be in ALLOWED_WRITE_CAMPAIGNS")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--lemlist", choices=("simulated", "real"), default="simulated")
    p.add_argument("--campaign", default="", help="the id of an empty test campaign without steps; needed with --lemlist real")
    p.add_argument("--remove", type=Path, help="remove the leads of an earlier run, from its .leads.json file, and do nothing else")
    p.add_argument("--n8n-version", default="not stated")
    p.add_argument("--out", type=Path, default=Path("lemlist-lab-results.json"))
    a = p.parse_args()
    a.hubspot, a.account, a.owner, a.contacts, real = "simulated", "", "", None, a.lemlist == "real"
    if lacking := [k for k in ("N8N_API_URL", "N8N_API_KEY", "N8N_ADMIN_KEY", *(["LEMLIST_API_KEY"] if real else [])) if not os.environ.get(k)]:
        p.error("set " + ", ".join(lacking))
    if real:
        only_an_allowed_campaign(p, a)
    if a.remove and not real:
        p.error("--remove needs --lemlist real: a simulated lemlist forgets its leads when the lab ends")
    a.campaign = a.campaign or "cam_A1B2C3D4E5F6G7H8I"
    lab, rows = LemlistLab(a), []
    if a.remove:
        return remove(lab, a.remove)
    try:
        lab.safe()
    except (AssertionError, KeyError, TypeError) as e:
        print(f"Nothing was written. {e if isinstance(e, AssertionError) else 'lemlist sent settings that cannot be read'}")
        return 2
    commit = subprocess.run(["git", "describe", "--always", "--dirty"], capture_output=True, text=True, check=False).stdout.strip()
    leads = {tag: lab.lead(tag) for tag in SCENARIOS}
    small = leads["l09"]["email"]
    leads["l09"]["email"] = small.replace("dxlab", "DXlab").replace("example", "Example")
    lab.leads_of_the_run = {x["email"] for x in leads.values()}
    lab.lead = lambda tag, **more: leads[tag]
    server = lab.serve()
    try:
        lab.workflow("handoff", steps=(*STEPS[:2], (ADD, "add")))
        lab.workflow("node", steps=STEPS[:2], last=lab.lemlist_node())
        for tag, (_, _, step, fault) in SCENARIOS.items():
            if fault:
                lab.faults[(leads[tag]["email"], step)] = fault
        lab.faults[(leads["l09"]["email"], "add")] = "lost before"                      # the lab adds this one itself, in small letters
        lab.add(small)
        for tag, lead in leads.items():
            lab.fire(lead, "node" if tag == "l02" else "handoff")
        lab.ran = {"handoff": lab.ended(len(SCENARIOS) - 1), "node": lab.ended(1, "node")}
        ended = time.monotonic()
        print(f"n8n ran {len(SCENARIOS)} executions.", flush=True)
        for tag in sorted(SCENARIOS, key=lambda t: t == "l04"):
            name, scenario, _, _ = SCENARIOS[tag]
            if tag == "l04":
                time.sleep(max(0, 62 - (time.monotonic() - ended)))
            row = {"scenario": tag, "name": name}
            try:
                x, expected, observed = scenario(lab)
                row |= {"result": "pass", "expected": expected, "observed": observed, "n8n_execution": x.execution, "requests_by_dexraflow": x.lemlist.posts}
            except Exception as e:  # noqa: BLE001  one broken scenario must not hide the others
                row |= {"result": "fail", "observed": f"{type(e).__name__}: {str(e)[:500]}"}
            row["observed"] = row["observed"].replace(lab.campaign, "the campaign")
            rows.append(row)
            print(f"{tag} {row['result']}: {name}: {row['observed'][:260]}", flush=True)
    finally:
        server.shutdown()
        server.server_close()
        a.out.write_text(json.dumps({
            "date": datetime.now(timezone.utc).isoformat(timespec="seconds"), "commit": commit, "n8n": {"real": True, "version": a.n8n_version},
            "lemlist": {"real": real, "environment": "one test campaign without steps" if real else "simulated in this process"}, "hubspot": {"real": False},
            "verification": "the leads read without Dexraflow's code after each scenario", "requests_to_add": lab.lemlist.tried, "leads_added": len(lab.lemlist.made),
            "facts": lab.facts, "scenarios": sorted(rows, key=lambda r: r["scenario"])}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"lemlist ({'real' if real else 'simulated'}): {lab.lemlist.tried} requests to add, {len(lab.lemlist.made)} leads made. Written to {a.out}")
        print(f"What to remove afterwards: {lab.lemlist.note}", flush=True)
        lab.switch_off()
    return 1 if any(r["result"] == "fail" for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
