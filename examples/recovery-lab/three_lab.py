"""Recover one failed workflow in HubSpot, lemlist and Slack at once, with a real n8n. Opt-in: no test or CI job starts this.

    python examples/recovery-lab/three_lab.py            # real n8n, the three services simulated
    python examples/recovery-lab/three_lab.py --real --account 1234 --owner 5678 --channel C0123456789 --campaign cam_XXXX

With --real it writes to one HubSpot test account, one Slack channel and one lemlist campaign: at most 9 made-up
contacts at example.com with a task each, 9 leads and 9 messages. The safeguards of the three other labs apply, and it
stops before the first write unless all of them hold. It removes nothing. See README.md.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

import dexraflow
from dexraflow.crm.hubspot import API
from dexraflow.errors import DexraflowError
from dexraflow.recovery import cli
from dexraflow.recovery import policy as policies
from dexraflow.recovery.engine import RecoveryEngine
from dexraflow.recovery.hubspot import HubSpotDestination
from dexraflow.recovery.ledger import APPLYING, Ledger
from dexraflow.recovery.lemlist import MARK, LemlistCampaigns
from dexraflow.recovery.model import ENROLL, MESSAGE, OWNER, TASK, UPDATE
from dexraflow.recovery.n8n import N8nEvidence
from dexraflow.recovery.slack import SlackChannels
from dexraflow.testing.fake_http import FakeResponse
from dexraflow.testing.recovery_sim import Crash
from lab import COMPANY, DONE, POLICY, STEPS, UNTOUCHED, Case, only_a_test_account, refused
from lemlist_lab import ADD, LemlistLab, LemlistTap, must, only_an_allowed_campaign
from slack_lab import TELL, TEXT, SlackLab, SlackTap, only_an_allowed_channel, plain

ALL = [UPDATE, OWNER, TASK, ENROLL, MESSAGE]
IN_ORDER = ["HubSpot", "HubSpot", "HubSpot", "lemlist", "Slack"]
EVERYTHING = POLICY.replace("policy: dxlab\n", "policy: dxlab_three\n").replace("recovery:\n", """\
  enrollment: {{destination: lemlist, step: {add}, campaign: {campaign}, email: lead.body.email, include: {{region: source.region}}}}
  message: {{destination: slack, step: {tell}, channel: {channel}, text: "{text}", about: lead.body.email, include: {{Region: source.region}}}}
recovery:
""").replace("create_follow_up_task]", "create_follow_up_task, enroll_in_campaign, send_channel_message]")


class Noted:
    """One service's session: notes every write in the order all three share, and can refuse one."""

    def __init__(self, tap: Any, name: str, order: list[str]):
        self.tap, self.name, self.order, self.refuse = tap, name, order, None
        self.headers = getattr(tap, "headers", {})

    def request(self, method: str, url: str, **kw: Any) -> Any:
        if method == "PATCH" or method == "POST" and url.endswith(("/objects/tasks", "/leads/", "chat.postMessage")):
            if self.refuse:
                answer, self.refuse = self.refuse, None
                return answer
            self.order.append(self.name)
        return self.tap.request(method, url, **kw)


class ThreeLab(SlackLab, LemlistLab):
    """The three labs in one: each keeps its own limits and its own list of what it made."""

    def __init__(self, a: argparse.Namespace):
        super().__init__(a)
        self.everyone = {tag: self.lead(tag) for tag in SCENARIOS}
        typed = self.everyone["a08"]
        typed["email"] = typed["email"].replace("dxlab", "DXlab").replace("example", "Example")
        if not self.real:
            self.lemlist.base.ignores_capitals = True           # as the real one does
        self.emails = self.leads_of_the_run = {x["email"] for x in self.everyone.values()}

    def adopt(self, email: str) -> None:
        """Note what the command line made, as it does not go through the lab's sessions."""
        self.lemlist.made |= {x["_id"]: email for x in self.enrolled(email.lower()) if x["campaign"]["id"] == self.campaign}
        self.lemlist.keep()
        self.slack.made = sorted({*self.slack.made, *(m["ts"] for m in self.messages(email))})
        self.slack.keep()


class Whole(Case):
    def __init__(self, lab: ThreeLab, tag: str):
        super().__init__(lab, tag, "handoff")
        self.email = lab.everyone[tag]["email"]
        self.execution, self.contact = str(lab.ran["handoff"][self.email][0]["id"]), lab.contacts[self.email]
        self.path.write_text(EVERYTHING.format(workflow=lab.workflows["handoff"], owner=lab.owner, company=COMPANY, add=ADD, campaign=lab.campaign,
                                               tell=TELL, channel=lab.channel, text=TEXT), encoding="utf-8")
        self.lemlist, self.slack, self.order = LemlistTap(lab.lemlist), SlackTap(lab.slack), []
        self.to = {"HubSpot": Noted(self.tap, "HubSpot", self.order), "lemlist": Noted(self.lemlist, "lemlist", self.order), "Slack": Noted(self.slack, "Slack", self.order)}

    def engine(self, writes: bool = True, without: str = "") -> RecoveryEngine:
        """`without` names the service whose write guard is empty."""
        lab, crm = self.lab, self.lab.crm(self.to["HubSpot"])
        if without == "HubSpot":
            crm._allowed = set()
        return RecoveryEngine(N8nEvidence(lab.n8n, lab.reader), HubSpotDestination(crm, read_only=not writes), Ledger(self.db),
                              outreach=LemlistCampaigns(lab.key, set() if without == "lemlist" else {lab.campaign}, read_only=not writes, session=self.to["lemlist"]),
                              channel=SlackChannels(lab.bot, set() if without == "Slack" else {lab.channel}, read_only=not writes, session=self.to["Slack"]),
                              sleep=lambda s: time.sleep(5 * s if lab.real else s))         # a real service can take a while to list what is new

    def approved(self, kinds: list[str] = ALL) -> int:
        plan = super().approved()
        got = [a["kind"] for a in self.engine(False).ledger.plan(plan)["body"]["actions"]]
        must(got == kinds, f"the plan has {got}")
        return plan

    def settled(self, plan: int) -> str:
        """Apply, and again while a service does not show the change yet. Every later apply may only read."""
        for _ in range(6):
            status = self.apply(plan)
            if status != APPLYING:
                break
            time.sleep(5 if self.lab.real else 0)
        return status

    def there(self, contact: tuple = DONE, leads: int = 1, messages: int = 1, by_dexraflow: bool = True, task_by_dexraflow: bool = True) -> None:
        """What the three services show, and in which words, read without Dexraflow's lemlist and Slack code."""
        got = self.lab.enrolled(self.email.lower())
        told = self.lab.messages(self.email)
        must(self.state() == contact, self.state())
        must((len(got), len(told)) == (leads, messages), f"{len(got)} lead(s) in lemlist, {len(told)} message(s) in Slack")
        must(all(x["campaign"]["id"] == self.lab.campaign and bool(x["variables"].get(MARK)) == by_dexraflow for x in got), "the lead is not the one that was expected")
        must(all(x["variables"].get("region") == "emea" for x in got), "the lead has another region than the workflow gave it")
        must(all((m.get("metadata") or {}).get("event_type") == ("dexraflow_recovery" if by_dexraflow else None) for m in told), "the message is not the one that was expected")
        approved = f"{TEXT}\nLead: {self.email}\nRegion: emea\n" if by_dexraflow else f"{TEXT}: {self.email}"
        must(all(plain(m["text"]).startswith(approved) for m in told), "the message says something else")
        for task in self.tasks():
            must(task["hubspot_owner_id"] == self.lab.owner, "the task belongs to somebody else")
            must(all(w in task["hs_task_body"] for w in (("Made-up lead. Nothing to do.", "Dexraflow recovery ") if task_by_dexraflow else ("Made by the lab workflow",))), "the task has another note")

    def tasks(self) -> list[dict]:
        """The contact's tasks as HubSpot has them."""
        ids = [t.id for t in HubSpotDestination(self.lab.relay_crm, read_only=True).tasks(self.contact)]
        r = self.lab.base.request("POST", f"{API}/crm/v3/objects/tasks/batch/read", timeout=30, json={
            "inputs": [{"id": i} for i in ids], "properties": ["hs_task_subject", "hs_task_body", "hubspot_owner_id"]}) if ids else None
        must(r is None or r.status_code == 200, "the tasks could not be read")
        return [x["properties"] for x in r.json()["results"]] if r else []

    def nothing_new(self) -> str:
        plan, result, _ = self.engine(False).plan(policies.load(self.path), self.execution)
        must(plan is None, "there is something to recover again")
        return "; ".join(f"{f.label}: {f.verification}" for f in result.findings)

    def command(self, *words: str, writes: bool = False, without: str = "") -> tuple[int, dict | str]:
        """`dexraflow recovery ...`. With real services it is a process of its own that reads its keys from the environment."""
        lab, words = self.lab, (*words, "--json")
        if lab.real:
            env = {**{k: os.environ[k] for k in ("PATH", "HOME", "LANG", "HUBSPOT_ACCESS_TOKEN", "SLACK_BOT_TOKEN", "LEMLIST_API_KEY") if k in os.environ},
                   "PYTHONPATH": str(Path(dexraflow.__file__).parents[1]), "N8N_API_URL": lab.n8n, "N8N_API_KEY": lab.reader, "HUBSPOT_PORTAL_ID": lab.portal,
                   "DEXRAFLOW_DB": str(self.db), "ALLOWED_WRITE_PORTALS": "" if without == "HubSpot" else lab.portal,
                   "ALLOWED_WRITE_CAMPAIGNS": "" if without == "lemlist" else lab.campaign, "ALLOWED_WRITE_CHANNELS": "" if without == "Slack" else lab.channel}
            r = subprocess.run([sys.executable, "-m", "dexraflow", "recovery", *words], cwd=self.path.parent, env=env, capture_output=True, text=True, timeout=300, check=False)
            code, said = r.returncode, r.stdout if r.stdout.strip() else r.stderr
        else:
            p, lines = argparse.ArgumentParser(), []
            cli.add_arguments(p)
            try:
                code = cli.run(p.parse_args(words), out=lines.append, engine=self.engine(writes, without))
            except DexraflowError as e:
                code, lines = 1, [f"{e.code}: {e}"]
            said = "\n".join(lines)
        try:
            return code, json.loads(said)
        except ValueError:
            return code, said


def proposed(x: Whole) -> tuple[str, str, list[str]]:
    """A plan made on the command line: its name, its code, and what it would do."""
    code, got = x.command("plan", "--execution-id", x.execution, "--policy", str(x.path))
    if code or not isinstance(got, dict) or not got.get("plan"):
        raise AssertionError("no plan: " + (str([(o.get("label"), o.get("verification"), o.get("reason")) for o in got.get("operations", [])]) if isinstance(got, dict) else got))
    return f"RP-{got['plan']['id']}", got["plan"]["digest"][:12], [a["kind"] for a in got["plan"]["body"]["actions"]]


def by_command(lab: ThreeLab) -> tuple:
    x = Whole(lab, "a01")
    if lab.real:                                    # a process of its own writes here, so note now what it may make
        lab.lemlist.tried, lab.slack.posts = lab.lemlist.tried + 1, lab.slack.posts + 1
        lab.lemlist.emails.add(x.email)
        lab.lemlist.keep()
    try:
        return x, *on_the_command_line(lab, x)
    finally:
        if lab.real:
            lab.adopt(x.email)


def on_the_command_line(lab: ThreeLab, x: Whole) -> tuple[str, str]:
    rp, digest, kinds = proposed(x)
    must(kinds == ALL, f"the plan has {kinds}")
    early, said = x.command("apply", rp, writes=True)
    must(early == 1 and "not been approved" in str(said), said)
    must(x.command("approve", rp, "--by", "Lab", "--confirm", digest)[0] == 0, "it could not be approved")
    code, dry = x.command("apply", rp, "--dry-run")
    must(code == 0 and dry["would_write"] and x.state() == UNTOUCHED, dry)
    for name in x.to:                               # one empty guard is enough: no service is written to
        code, said = x.command("apply", rp, writes=True, without=name)
        must(code == 1 and "DX302" in str(said), said)
    x.there(UNTOUCHED, leads=0, messages=0)
    began, plans = time.monotonic(), 1
    code, done = x.command("apply", rp, writes=True)
    took = time.monotonic() - began
    for _ in range(8):                              # a service can list what is new later than Dexraflow waits for it
        if not isinstance(done, dict) or done["status"] not in (APPLYING, "failed"):
            break
        if done["status"] == "failed":              # then the next apply only reads, and the rest needs a new plan
            must({r["outcome"] for r in done["results"]} <= {"recovered", "not_needed", "not_attempted"}, [(r["label"], r["outcome"], r["why"]) for r in done["results"]])
            (rp, digest, _), plans = proposed(x), plans + 1
            must(x.command("approve", rp, "--by", "Lab", "--confirm", digest)[0] == 0, "it could not be approved")
        time.sleep(5 if lab.real else 0)
        code, done = x.command("apply", rp, writes=True)
    must(code == 0 and isinstance(done, dict) and done["status"] == "recovered", done if isinstance(done, str) else [(r["label"], r["outcome"], r["why"]) for r in done["results"]])
    must(plans > 1 or [r["outcome"] for r in done["results"]] == ["recovered"] * 5, "not all five were written")
    x.there()
    must(x.command("apply", rp, writes=True)[0] == 0, "the second apply failed")
    x.there()
    must(lab.real or x.order == IN_ORDER, x.order)
    lab.facts |= {"seconds_to_apply_five_changes": round(took, 1), "plans_needed_on_the_command_line": plans}
    return "plan, approve and apply on the command line: contact, owner, task, lead and message, each once; with one of the three guards empty nothing is written anywhere", \
        "refused before the approval, and three times for an empty guard, with DX302; then " + f"5 of 5 recovered with {plans} plan(s); a second apply wrote nothing"


def outside_only(lab: ThreeLab) -> tuple:
    x = Whole(lab, "a02")
    status = x.settled(x.approved([ENROLL, MESSAGE]))
    x.there(task_by_dexraflow=False)
    must(status == "recovered" and x.order == ["lemlist", "Slack"], (status, x.order))
    return x, "HubSpot is right already, so only the lead and the message are written", f"{status}; writes: {', '.join(x.order)}"


def lost_in_between(lab: ThreeLab) -> tuple:
    x = Whole(lab, "a03")
    plan = x.approved()
    x.lemlist.trouble = "lost"
    status = x.settled(plan)
    x.there()
    must(status == "recovered" and x.order == IN_ORDER, (status, x.order))
    return x, "lemlist's answer is lost half-way: the lead is found by its mark, and only then the message is sent", f"{status}; writes: {', '.join(x.order)}"


def crash_in_between(lab: ThreeLab) -> tuple:
    x = Whole(lab, "a04")
    plan = x.approved()
    x.lemlist.trouble = "crash"
    try:
        x.apply(plan)
        raise AssertionError("the crash did not happen")
    except Crash:
        pass
    after = x.settled(plan)
    x.there(messages=0)
    must(after == "failed" and x.order == IN_ORDER[:4], (after, x.order))
    status = x.settled(x.approved([MESSAGE]))
    x.there()
    must(status == "recovered" and x.order == IN_ORDER, (status, x.order))
    return x, "a crash between lemlist and Slack: the next apply only reads, and a new plan has only the message", f"first plan {after}, the lead was found; second plan {status} with 1 message"


def refused_in_between(lab: ThreeLab) -> tuple:
    x = Whole(lab, "a05")
    plan = x.approved()
    x.to["lemlist"].refuse = FakeResponse(403, text="injected by the lab")
    first = x.settled(plan)
    x.there(leads=0, messages=0)
    must(first == "failed" and x.order == IN_ORDER[:3], (first, x.order))
    status = x.settled(x.approved([ENROLL, MESSAGE]))
    x.there()
    must(status == "recovered" and x.order == IN_ORDER, (status, x.order))
    return x, "lemlist refuses the lead: nobody is told about a lead that is not there, and a new plan has only what is left", f"first plan {first}, no message; second plan {status}"


def changed_contact(lab: ThreeLab) -> tuple:
    x = Whole(lab, "a06")
    plan = x.approved()
    lab.relay_crm.write("PATCH", f"{API}/crm/v3/objects/contacts/{x.contact}", action="lab", json={"properties": {"jobtitle": "Changed meanwhile"}})
    said = refused(lambda: x.apply(plan))
    x.there(("Changed meanwhile", None, None, []), leads=0, messages=0)
    must(not x.order, x.order)
    return x, "a person changed the contact after the approval: nothing is written in any of the three", said


def other_address(lab: ThreeLab) -> tuple:
    x = Whole(lab, "a07")
    other = x.email.replace("-a07@", "-x07@")
    lab.relay_crm.write("PATCH", f"{API}/crm/v3/objects/contacts/{x.contact}", action="lab", json={"properties": {"email": other}})
    plan = x.approved([UPDATE, OWNER, TASK])
    why = {f.kind: f.reason for f in x.engine(False).inspect(policies.load(x.path), x.execution).findings}
    status = x.settled(plan)
    x.there(leads=0, messages=0)
    must(status == "recovered" and x.order == IN_ORDER[:3] and "another email address" in why[ENROLL] and "nobody is told yet" in why[MESSAGE], (status, x.order, why))
    must(not lab.enrolled(other) and not lab.messages(other), "the other address was written to")
    x.nothing_new()
    return x, "the contact has another address in HubSpot now: it is repaired, but nobody is added and nobody is told", f"{status} in HubSpot; the lead: {why[ENROLL]}"


def workers(lab: ThreeLab) -> tuple:
    x = Whole(lab, "a08")
    plan, said = x.approved(), []

    def work(_: int) -> None:
        try:
            said.append(x.apply(plan))
        except DexraflowError as e:
            said.append(f"refused, {e.code}")
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(work, range(4)))
    must({"recovered", APPLYING} & set(said) and set(said) <= {"recovered", APPLYING, "refused, DX503"}, said)
    status = x.settled(plan)
    x.there()
    must(status == "recovered" and x.order == IN_ORDER, (status, said, x.order))
    seen = x.nothing_new()
    return x, "four workers at once, with an address in capitals: each change is made once, and a new look finds all of it", f"{sorted(said)}; writes: {', '.join(x.order)}; then {seen}"


def all_there(lab: ThreeLab) -> tuple:
    x = Whole(lab, "a09")
    seen = x.nothing_new()
    x.there(by_dexraflow=False, task_by_dexraflow=False)
    must(not x.order and seen.count("VERIFIED_COMPLETE") == 5, (x.order, seen))
    return x, "everything arrived, and only the last answer was lost: nothing is proposed", seen


SCENARIOS = {"a01": ("everything is missing, on the command line", by_command, "qualify", 429), "a02": ("only the lead and the message are missing", outside_only, "add", 429),
             "a03": ("lemlist's answer is lost half-way", lost_in_between, "qualify", 429), "a04": ("crash between lemlist and Slack", crash_in_between, "qualify", 429),
             "a05": ("lemlist refuses half-way", refused_in_between, "qualify", 429), "a06": ("a person changed the contact after the approval", changed_contact, "qualify", 429),
             "a07": ("another email address in HubSpot", other_address, "qualify", 429), "a08": ("four workers at once", workers, "qualify", 429),
             "a09": ("all of it arrived, the last answer was lost", all_there, "tell", "lost after")}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--real", action="store_true", help="use the real HubSpot, lemlist and Slack; needs the four options below")
    p.add_argument("--account", default="", help="the HubSpot test account to write to")
    p.add_argument("--owner", default="", help="the HubSpot owner id the test contacts get. That person can be notified")
    p.add_argument("--channel", default="", help="the id of a private Slack test channel")
    p.add_argument("--campaign", default="", help="the id of an empty lemlist test campaign without steps")
    p.add_argument("--n8n-version", default="not stated")
    p.add_argument("--out", type=Path, default=Path("three-lab-results.json"))
    a = p.parse_args()
    a.contacts, a.hubspot = None, "real" if a.real else "simulated"
    a.slack = a.lemlist = a.hubspot
    if lacking := [k for k in ("N8N_API_URL", "N8N_API_KEY", "N8N_ADMIN_KEY", *(["HUBSPOT_ACCESS_TOKEN", "SLACK_BOT_TOKEN", "LEMLIST_API_KEY"] if a.real else [])) if not os.environ.get(k)]:
        p.error("set " + ", ".join(lacking))
    if a.real:
        only_an_allowed_channel(p, a)
        only_an_allowed_campaign(p, a)
        only_a_test_account(p, a)
    else:
        a.account, a.owner, a.channel, a.campaign = "", "", "C0123456789", "cam_A1B2C3D4E5F6G7H8I"
    lab, rows = ThreeLab(a), []
    lab.began = datetime.now(timezone.utc)
    try:                                            # before the first write: everything can be read, and the three lists can be kept
        lab.messages()
        lab.safe()
        lab.note()
    except (AssertionError, KeyError, TypeError, OSError) as e:
        print(f"Nothing was written. {e if isinstance(e, (AssertionError, OSError)) else 'lemlist sent settings that cannot be read'}")
        return 2
    commit = subprocess.run(["git", "describe", "--always", "--dirty"], capture_output=True, text=True, check=False).stdout.strip()
    server = lab.serve()
    try:
        lab.workflow("handoff", steps=(*STEPS, (ADD, "add"), (TELL, "tell")))
        for tag, (_, _, step, fault) in SCENARIOS.items():
            lab.faults[(lab.everyone[tag]["email"], step)] = fault
            lab.fire(lab.everyone[tag])
        lab.ran = {"handoff": lab.ended(len(SCENARIOS))}
        print(f"n8n ran {len(SCENARIOS)} executions.", flush=True)
        for tag, (name, scenario, _, _) in SCENARIOS.items():
            row, began = {"scenario": tag, "name": name}, time.monotonic()
            try:
                x, expected, observed = scenario(lab)
                row |= {"result": "pass", "expected": expected, "observed": observed, "n8n_execution": x.execution, "hubspot_contact": "…" + x.contact[-4:],
                        "writes_by_dexraflow": x.order or "none" if tag != "a01" or not lab.real else "made by the command line, not counted by the lab"}
            except Exception as e:  # noqa: BLE001  one broken scenario must not hide the others
                row |= {"result": "fail", "observed": f"{type(e).__name__}: {e}"}
            hide = {lab.campaign: "the campaign", lab.channel: "the channel", lab.portal: "the account", lab.owner: "the owner", **dict.fromkeys(lab.contacts.values(), "the contact")}
            for secret, name_of_it in hide.items():
                row["observed"] = re.sub(rf"\b{re.escape(secret)}\b", name_of_it, row["observed"])
            row["observed"] = row["observed"][:600]
            rows.append(row | {"seconds": round(time.monotonic() - began, 1)})
            print(f"{tag} {row['result']}: {name}: {row['observed'][:300]}", flush=True)
    finally:
        server.shutdown()
        server.server_close()
        try:                                        # a post whose answer was lost has no id yet
            lab.slack.made = sorted({*lab.slack.made, *(m["ts"] for m in lab.messages() if f"dxlab-{lab.run}-" in json.dumps(m).lower())})
        except (AssertionError, requests.RequestException) as e:
            print(f"The channel could not be read at the end: {type(e).__name__}", flush=True)
        lab.slack.keep()
        lab.switch_off()
        lab.count()
        kind = "one test account of each" if lab.real else "simulated in this process"
        a.out.write_text(json.dumps({
            "date": datetime.now(timezone.utc).isoformat(timespec="seconds"), "commit": commit, "n8n": {"real": True, "version": a.n8n_version},
            "hubspot": {"real": lab.real}, "lemlist": {"real": lab.real}, "slack": {"real": lab.real}, "environment": kind,
            "verification": "after each scenario the contact with its tasks, the lead and the message were read. lemlist and Slack without Dexraflow's code",
            "made": {"contacts": len(lab.contacts), "tasks": len(set(lab.tasks)), "leads": len(lab.lemlist.made), "messages": len(lab.slack.made)},
            "facts": lab.facts, "scenarios": rows}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"{kind}: {len(lab.lemlist.made)} leads, {len(lab.slack.made)} messages. Written to {a.out}")
        print(f"What to remove afterwards: {lab.cleanup}, {lab.lemlist.note} and {lab.slack.note}", flush=True)
    return 1 if any(r["result"] == "fail" for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
