"""Recover one n8n execution about many leads in HubSpot, lemlist and Slack at once. Opt-in: no test or CI job starts this.

    python examples/recovery-lab/batch_lab.py --size 10            # real n8n, the three services simulated
    python examples/recovery-lab/batch_lab.py --size 10 --real --account 1234 --owner 5678 --channel C0123456789 --campaign cam_XXXX

One execution is about 10, 25 or 100 made-up leads: some went well, some failed at one step, some lost an answer, one was
changed by a person, one opted out, and so on. Dexraflow runs on the command line, as a process of its own, and with 25 and
100 leads that process is killed (SIGKILL) in the middle of a write and started again. Every request it sends is noted by
counted.py. At the end batch_check.py, which uses none of this code, reads what the services hold.

With --real it writes to one HubSpot test account, one Slack channel and one lemlist campaign: at most one contact, task,
lead and message for each lead. The safeguards of the other labs apply. Who opts out is put on lemlist's unsubscribe list.
It removes nothing.
"""
from __future__ import annotations

import argparse
import base64
import collections
import json
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

import requests

import dexraflow
from dexraflow.crm.hubspot import API
from lab import COMPANY, STEPS, SUBJECT, TITLE, only_a_test_account
from lemlist_lab import ADD, LIST, LemlistLab, must, only_an_allowed_campaign
from slack_lab import TELL, TEXT, SlackLab, only_an_allowed_channel
from three_lab import EVERYTHING

HERE, FRONT = Path(__file__).resolve().parent, 5692
LONGEST = 1800                                      # seconds until a write at which the process is to be killed has to have come
BY_HAND = "Changed by hand"
EVERY = ("qualify", "owner", "task", "add", "tell")
REFUSED = dict.fromkeys(EVERY, 429)
# Two shapes. "goes on": every step is set to continue after a failure, so each lead fails by itself. "stops": n8n's
# default. The first refused update ends the execution for all leads, and n8n names one of those that failed.
# kind of lead: what goes wrong for it at which step, and how many there are
GOES_ON: dict[str, tuple[dict[str, Any], int, int]] = {     # of 10, of 100
    "all arrived": ({}, 2, 30),
    "all refused": (REFUSED, 2, 25),
    "update refused": ({"qualify": 429}, 0, 5),
    "owner refused": ({"owner": 503}, 0, 5),
    "task refused": ({"task": 429}, 0, 4),
    "lead refused": ({"add": 429}, 1, 5),
    "message refused": ({"tell": 429}, 0, 5),
    "update arrived, answer lost": ({"qualify": "lost after"}, 0, 1),
    "owner arrived, answer lost": ({"owner": "lost after"}, 0, 1),
    "task arrived, answer lost": ({"task": "lost after"}, 1, 2),
    "lead arrived, answer lost": ({"add": "lost after"}, 0, 2),
    "message arrived, answer lost": ({"tell": "lost after"}, 0, 2),
    "task never arrived": ({"task": "lost before"}, 0, 2),
    "lead never arrived": ({"add": "lost before"}, 0, 2),
    "message never arrived": ({"tell": "lost before"}, 1, 1),
    "changed by a person": (REFUSED, 1, 2),
    "changed after the approval": (REFUSED, 0, 2),
    "opted out": (REFUSED, 1, 1),
    "value not allowed": (REFUSED, 1, 1),
    "address twice": (REFUSED, 0, 2),
}
STOPS: dict[str, tuple[dict[str, Any], int]] = {            # of 25
    "update arrived": ({}, 9),
    "update refused": ({"qualify": 429}, 7),
    "update arrived, answer lost": ({"qualify": "lost after"}, 1),
    "update never arrived": ({"qualify": "lost before"}, 1),
    "changed by a person": ({"qualify": 429}, 1),
    "changed after the approval": ({"qualify": 429}, 1),
    "opted out": ({"qualify": 429}, 2),
    "value not allowed": ({"qualify": 429}, 1),
    "address twice": ({"qualify": 429}, 2),
}
SIZES = {10: ("goes on", GOES_ON, 1), 25: ("stops", STOPS, 1), 100: ("goes on", GOES_ON, 2)}
KILLS = {10: [], 25: ["update:2:after", "owner:3:after", "task:2:after", "lead:2:after", "message:2:after", "message:1:before"],
         100: ["task:5:after", "lead:6:after", "message:7:after", "task:2:before", "lead:2:before"]}


class Front:
    """The three simulated services at an address, so that a process of its own can reach them."""

    def __init__(self, hubspot: Any, slack: Any, lemlist: Any):
        services, lock = {"hubspot": hubspot, "slack": slack, "lemlist": lemlist}, threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a: Any) -> None:
                pass

            def answer(self) -> None:
                url, raw = urlsplit(self.path), self.rfile.read(int(self.headers.get("content-length") or 0))
                _, name, rest = url.path.split("/", 2)
                kw: dict[str, Any] = {"params": dict(parse_qsl(url.query)), "headers": dict(self.headers.items())}
                if raw:
                    kw["json"] = json.loads(raw)
                if name == "lemlist":
                    kw["auth"] = tuple(base64.b64decode(self.headers["authorization"].removeprefix("Basic ")).decode().split(":", 1))
                with lock:
                    r = services[name].request(self.command, f"https://simulated/{rest}", **kw)
                body = r.text.encode()
                self.send_response(r.status_code)
                for k, v in {**r.headers, "content-type": "application/json", "content-length": str(len(body))}.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)
            do_GET = do_POST = do_PATCH = answer
        self.server = ThreadingHTTPServer(("127.0.0.1", FRONT), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class BatchLab(SlackLab, LemlistLab):
    def __init__(self, a: argparse.Namespace):
        super().__init__(a)
        self.shape, table, column = SIZES[a.size]
        kinds = [k for k, row in table.items() for _ in range(row[column])]
        must(len(kinds) == a.size, f"{len(kinds)} leads are planned")
        random.Random(a.size).shuffle(kinds)
        self.batch, twice = [], ""
        for n, kind in enumerate(kinds, 1):
            # Values of its own for each lead, so that one that went to another lead is seen
            lead = self.lead(f"n{n:03}", title=f"{TITLE} {n:03}", region=f"emea-{n:03}", **({"company": "Not on the list"} if kind == "value not allowed" else {}))
            if kind == "address twice":
                lead["email"] = twice = twice or lead["email"]
            self.faults |= {(lead["email"], step): fault for step, fault in table[kind][0].items()}
            self.batch.append({"lead": n, "kind": kind, **lead})
        self.emails = self.leads_of_the_run = {x["email"] for x in self.batch}
        self.lemlist.most, self.slack.most = a.size, a.size
        if not self.real:
            self.lemlist.base.ignores_capitals = True
            self.front = Front(self.base, self.slack.base, self.lemlist.base)
        folder = self.tmp / "batch"
        folder.mkdir()
        self.path, self.db, self.log = folder / "policy.yaml", folder / "ledger.db", a.out.resolve().with_name(f"{a.out.name}.{self.run}.requests.jsonl")      # whole: counted.py runs in another folder
        self.making, self.phases, self.stopped = threading.Lock(), [], {}

    def of(self, *kinds: str) -> list[dict]:
        return [x for x in self.batch if x["kind"] in kinds]

    # -- what the workflow and a person do -------------------------------------------
    def contact(self, email: str) -> str:
        with self.making:                           # the same address can be asked for twice at once
            return super().contact(email)

    def add(self, email: str) -> str:
        region = next(x["region"] for x in self.batch if x["email"] == email)
        return self.ask_lemlist("POST", f"/campaigns/{self.campaign}/leads/", params={"deduplicate": "true"}, json={"email": email, "region": region})["_id"]

    def adopt(self) -> None:
        """Note what Dexraflow made, as its process does not go through the lab's sessions."""
        try:
            for email in sorted(self.emails):
                if ids := [x["_id"] for x in self.enrolled(email) if x["campaign"]["id"] == self.campaign]:
                    self.lemlist.made |= dict.fromkeys(ids, email)
                    self.lemlist.emails.add(email)
            self.lemlist.keep()
            self.slack.made = sorted({*self.slack.made, *(m["ts"] for m in self.messages() if f"dxlab-{self.run}-" in json.dumps(m))})
            self.slack.keep()
        except Exception as e:  # noqa: BLE001  the rest of the report is worth keeping
            print(f"The lists of leads and messages may lack some that Dexraflow made: {tidy(self, f'{type(e).__name__}: {e}')}", flush=True)

    def step(self, name: str, b: dict) -> tuple[int, dict] | None:
        fault = self.faults.get((b["lead"]["email"], name))
        if name == "tell" and isinstance(fault, int) and b["lead"]["email"] in self.emails:
            return fault, {"ok": False, "error": f"injected by the lab: {fault}"}
        return super().step(name, b)

    def safe_with_leftovers(self) -> int:
        """Like `safe`, but leads of earlier runs of the lab may be there. Returns how many."""
        here = f"/campaigns/{self.campaign}"
        steps = self.ask_lemlist("GET", f"{here}/sequences")
        must(isinstance(steps, dict) and steps and all(isinstance(s, dict) and s.get("steps") == [] for s in steps.values()), "the campaign has steps. Use one without any")
        must(self.ask_lemlist("GET", f"{here}/settings")["automation"]["autoReview"] is False, "the campaign launches new leads by itself. Switch that off")
        there = self.ask_lemlist("GET", f"{here}/leads/")
        known = {i for f in self.a.earlier for i in json.loads(f.read_text(encoding="utf-8"))["leads"]}
        must({x["_id"] for x in there} <= known, "the campaign has leads that are not in the .leads.json files given with --earlier")
        self.lemlist.open = True
        self.lemlist.keep()
        return len(there)

    def opt_out(self, email: str) -> None:
        """They are on lemlist's unsubscribe list before the workflow runs. Nothing is made or removed for that."""
        self.ask_lemlist("POST", f"{LIST}{quote(email, safe='')}")

    def by_hand(self, *kinds: str) -> None:
        for x in self.of(*kinds):
            self.relay_crm.write("PATCH", f"{API}/crm/v3/objects/contacts/{self.contacts[x['email']]}", action="lab", json={"properties": {"jobtitle": BY_HAND}})

    # -- Dexraflow, as a process of its own ------------------------------------------
    def command(self, *words: str, hold: str = "") -> tuple[int, dict | str]:
        """`dexraflow recovery ...`. With `hold` it is killed at that write, and the answer is what was held."""
        keys = {"HUBSPOT_ACCESS_TOKEN": self.token, "SLACK_BOT_TOKEN": self.bot, "LEMLIST_API_KEY": self.key}
        only = {"contacts": sorted(self.contacts.values()), "emails": sorted(self.emails), "campaign": self.campaign, "channel": self.channel, "most": 5 * self.a.size}
        env = {**{k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}, **keys, "PYTHONPATH": str(Path(dexraflow.__file__).parents[1]), "PYTHONDONTWRITEBYTECODE": "1",
               "N8N_API_URL": self.n8n, "N8N_API_KEY": self.reader, "HUBSPOT_PORTAL_ID": self.portal, "DEXRAFLOW_DB": str(self.db),
               "ALLOWED_WRITE_PORTALS": self.portal, "ALLOWED_WRITE_CAMPAIGNS": self.campaign, "ALLOWED_WRITE_CHANNELS": self.channel,
               "DXLAB_LOG": str(self.log), "DXLAB_ONLY": json.dumps(only), "DXLAB_HOLD": hold, "DXLAB_SIMULATED": "" if self.real else f"http://127.0.0.1:{FRONT}",
               "DEXRAFLOW_READ_TOGETHER": os.environ.get("DEXRAFLOW_READ_TOGETHER", "")}
        began, start = time.time(), self.log.stat().st_size if self.log.exists() else 0
        p = subprocess.Popen([sys.executable, str(HERE / "counted.py"), "recovery", *words, "--json"], cwd=self.path.parent, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        killed: dict = {}
        if hold:
            while p.poll() is None and not killed and time.time() - began < LONGEST:
                time.sleep(0.05)
                killed = next((x for x in self.noted(start) if x["event"] == "held"), {})
            p.kill()                                # also when that write never came: it would wait for ever
        out, err = p.communicate(timeout=3600)
        must(self.log.exists(), f"no request was noted in {self.log.name}, so nothing can be counted: {err[-600:]}")
        rows = self.noted(start)
        self.phases.append({"what": " ".join(w for w in words if not w.startswith(("/", "--"))).split(" ")[0] + (" --dry-run" if "--dry-run" in words else ""), "exit code": p.returncode,
                            "seconds": round(time.time() - began, 1), **measured(rows), **({"killed": f"{killed['kind']}, {hold.split(':')[2]}"} if killed else {})})
        tried = next((x for x in rows if x["event"] == "refused by the lab"), None)
        must(not tried, f"Dexraflow tried to send what it may not send: {tried and tried['method']} {tried and tried['path']}. The lab stopped it")
        if hold:
            must(killed and p.returncode == -signal.SIGKILL, f"the process was to be killed at {hold}, and ended with {p.returncode}: {(out or err)[-600:]}")
            lead = next(x for x in self.batch if killed["about"] in (x["email"], self.contacts.get(x["email"])))
            self.stopped[str(lead["lead"])] = {"kind": killed["kind"], "when": hold.split(":")[2]}
            return p.returncode, killed
        try:
            return p.returncode, json.loads(out)
        except ValueError:
            return p.returncode, (out + err)[-1500:]

    def noted(self, start: int = 0) -> list[dict]:
        if not self.log.exists():
            return []
        with self.log.open("rb") as f:
            f.seek(start)
            return [json.loads(x) for x in f.read().splitlines(keepends=True) if x.endswith(b"\n")]


def measured(rows: list[dict]) -> dict:
    """What a list of noted requests comes to."""
    sent = [x for x in rows if x["event"] == "sent"]
    answers = [x for x in rows if x["event"] == "answered"]
    good = [x for x in answers if x["kind"] and x["status"] < 300]
    left = [x["left"] for x in answers if "left" in x]
    return {"requests": dict(collections.Counter(x["service"] for x in sent)), "writes accepted": dict(collections.Counter(x["kind"] for x in good)),
            "refused for too many requests": sum(x["status"] == 429 for x in answers), "without an answer": sum(x["event"] == "no answer" for x in rows),
            **({"HubSpot's own count": left[0] - left[-1] + 1} if left else {})}


def repeated(rows: list[dict]) -> dict:
    """Writes that were sent more than once for the same record: the same words again, or another try."""
    writes = [x for x in rows if x["event"] == "answered" and x["kind"] and x["status"] < 300]
    each = collections.Counter((x["kind"], x["about"]) for x in writes)
    return {"writes accepted": len(writes), "the same kind twice for one lead": sum(n - 1 for n in each.values())}


def find(lab: BatchLab) -> dict:
    """Nobody says which execution it is. Dexraflow gets the policy only, finds the run and proposes the plans. It writes nothing."""
    code, got = lab.command("detect", "--policy", str(lab.path), "--plan", "--lookback-hours", "1")
    must(isinstance(got, dict), got)
    must(not measured(lab.noted())["writes accepted"], "the search wrote something")
    mine = [x for x in got["planned"] if str(x["execution"]) == str(lab.execution)]
    must(len(mine) == 1 and mine[0]["new"], f"it proposed {len(mine)} batches for the execution, and not one")
    return {"n8n called the execution": lab.ended(1, "batch")["batch"][0]["status"], "proposed": str(mine[0]["id"]), "exit code": code}


def rounds(lab: BatchLab) -> dict:
    """Plan, approve, apply with interruptions, and again for what an interruption left. Then once more, when nothing is left."""
    facts: dict[str, Any] = {"found by itself": find(lab)} if lab.a.find else {}
    for turn in range(1, 6):
        code, got = lab.command("plan", "--execution-id", str(lab.execution), "--policy", str(lab.path))
        must(isinstance(got, dict), got)
        must(sorted(r["lead"] for r in got["records"]) == [x["lead"] for x in lab.batch], f"the answer is about {len(got['records'])} leads, and not about each of the {len(lab.batch)} once")
        if turn == 1:
            must(not lab.a.find or got["batch"] and f"RB-{got['batch']['id']}" == facts["found by itself"]["proposed"], "asked about the execution, it proposed another batch than before")
            facts["found at first"] = got["counts"]
            facts["of each kind"] = states(lab, got)
        if not got["batch"]:
            facts["rounds"] = turn - 1
            facts["found in the end"] = got["counts"]
            lab.said = {str(r.get("lead")): r["state"] for r in got["records"]}
            facts["left to a person"] = sorted({(next(x["kind"] for x in lab.batch if x["lead"] == r["lead"]), o["label"], o["verification"], tidy(lab, o["reason"]))
                                                for r in got["records"] if r["state"] != "complete" for o in r["operations"] if o["verification"] != "VERIFIED_COMPLETE"})
            return facts
        rb = f"RB-{got['batch']['id']}"
        must(lab.command("apply", rb)[0] != 0 or turn > 1, "it was applied without an approval")
        code, said = lab.command("approve", rb, "--by", "Lab", "--confirm", got["batch"]["code"][:12])
        must(code == 0, said)
        if turn == 1:
            lab.by_hand("changed after the approval")
            for hold in KILLS[lab.a.size]:
                lab.command("apply", rb, hold=hold)
                print(f"  killed at {hold}", flush=True)
        for again in range(5):
            if again:                               # what was interrupted is only read, until the settle time is over
                time.sleep(62)
            code, r = lab.command("apply", rb)
            must(isinstance(r, dict), r)
            print(f"  {rb}: exit code {code}, {r['progress']}" + (f", stopped: {tidy(lab, r['stopped'])}" if r["stopped"] else ""), flush=True)
            if not r["left"]:
                break
        facts.setdefault("batches", []).append({"leads": len(got["plans"]), "ended": r["progress"], "exit code": code})
        for x in r["rows"]:
            if x["status"] not in ("recovered", "not_needed"):
                facts.setdefault("not done at once", []).append([next(y["kind"] for y in lab.batch if y["lead"] == x["lead"]), x["status"], tidy(lab, x["why"])])
        before = len([x for x in lab.noted() if x["event"] == "sent" and x["kind"]])
        _, r = lab.command("apply", rb)
        must(isinstance(r, dict), r)
        must(len([x for x in lab.noted() if x["event"] == "sent" and x["kind"]]) == before, "a further apply wrote something")
    raise AssertionError("after five rounds there is still something to recover")


def tidy(lab: BatchLab, text: str) -> str:
    """Without the ids and addresses of the test accounts."""
    for word, name in {lab.campaign: "the campaign", lab.channel: "the channel", lab.portal: "the account", lab.owner: "the owner"}.items():
        text = re.sub(rf"\b{re.escape(word)}\b", name, text)
    return re.sub(r"\b\d{9,}(\.\d+)?\b", "…", re.sub(r"[\w.+*-]+@[\w.-]+\w", "the address", text))[:400]


def states(lab: BatchLab, got: dict) -> dict[str, list[str]]:
    out: dict[str, set] = collections.defaultdict(set)
    for r in got["records"]:
        out[next(x["kind"] for x in lab.batch if x["lead"] == r["lead"])].add(r["state"])
    return {k: sorted(v) for k, v in sorted(out.items())}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--size", type=int, choices=sorted(SIZES), default=10, help="leads in the one execution")
    p.add_argument("--real", action="store_true", help="use the real HubSpot, lemlist and Slack; needs the four options below")
    p.add_argument("--find", action="store_true", help="let Dexraflow find the run by itself, also when n8n calls it successful")
    p.add_argument("--account", default="", help="the HubSpot test account to write to")
    p.add_argument("--owner", default="", help="the HubSpot owner id the test contacts get. That person can be notified")
    p.add_argument("--channel", default="", help="the id of a private Slack test channel")
    p.add_argument("--campaign", default="", help="the id of a lemlist test campaign without steps")
    p.add_argument("--earlier", type=Path, nargs="*", default=[], metavar="FILE", help="the .leads.json files of earlier runs whose leads are still in the campaign")
    p.add_argument("--n8n-version", default="not stated")
    p.add_argument("--out", type=Path, default=Path("batch-lab-results.json"))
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
    a.out.parent.mkdir(parents=True, exist_ok=True)
    lab = BatchLab(a)
    lab.began = datetime.now(timezone.utc)
    try:                                            # before the first write: everything can be read, and the lists can be kept
        lab.messages()
        lab.safe_with_leftovers()
        lab.note()
    except (AssertionError, KeyError, TypeError, OSError) as e:
        print(f"Nothing was written. {e if isinstance(e, (AssertionError, OSError)) else 'lemlist sent settings that cannot be read'}")
        return 2
    commit = subprocess.run(["git", "describe", "--always", "--dirty"], capture_output=True, text=True, check=False).stdout.strip()
    report: dict[str, Any] = {"date": lab.began.isoformat(timespec="seconds"), "commit": commit, "n8n": {"real": True, "version": a.n8n_version},
                              "environment": "one test account of each service" if a.real else "the three services simulated in the lab's process", "real services": a.real, "leads": a.size,
                              "reads together": os.environ.get("DEXRAFLOW_READ_TOGETHER", "") == "1",
                              "after a failed request the workflow": lab.shape,
                              "kinds of lead": dict(collections.Counter(x["kind"] for x in lab.batch)), "result": "fail"}
    server, clock = lab.serve(), time.monotonic()
    manifest = a.out.with_name(f"{a.out.name}.{lab.run}.manifest.json")
    try:
        lab.workflow("batch", batch=True, steps=(*STEPS, (ADD, "add"), (TELL, "tell")), go_on=lab.shape == "goes on")
        text = EVERYTHING.format(workflow=lab.workflows["batch"], owner=lab.owner, company=COMPANY, add=ADD, campaign=lab.campaign, tell=TELL, channel=lab.channel, text=TEXT)
        lab.path.write_text(text.replace("lead: Webhook", "lead: Score lead").replace("lead.body.email", "lead.email").replace("expiry_minutes: 10", "expiry_minutes: 240")
                            .replace(f'emea: "{lab.owner}"', ", ".join(f'{x["region"]}: "{lab.owner}"' for x in lab.batch))
                            .replace("max_attempts", f"max_batch_size: {a.size}\n  max_attempts")
                            .replace("connector: n8n,", "connector: n8n, check_successful: true," if a.find else "connector: n8n,"), encoding="utf-8")
        for x in lab.of("opted out"):
            lab.opt_out(x["email"])
        lab.fire({"leads": [{k: x[k] for k in ("email", "title", "company", "region")} for x in lab.batch]}, "batch")
        lab.execution = lab.ended(1, "batch", minutes=20)["batch"][0]["id"]
        report["seconds until n8n was done"] = round(time.monotonic() - clock, 1)
        print(f"n8n ran one execution about {a.size} leads in {report['seconds until n8n was done']} s. Waiting out the settle time ...", flush=True)
        lab.by_hand("changed by a person")
        time.sleep(62)
        began = time.monotonic()
        report |= rounds(lab)
        report["seconds from the first plan to nothing left"] = round(time.monotonic() - began, 1)
        report["result"] = "pass"
    except Exception as e:  # noqa: BLE001  what was measured until then is worth keeping, and the check below tells what is there
        report["broke off"] = tidy(lab, f"{type(e).__name__}: {e}")
        print(f"FAILED: {report['broke off']}", flush=True)
    finally:
        server.shutdown()
        server.server_close()
        lab.switch_off()
        lab.count()
        lab.adopt()
    manifest.write_text(json.dumps({"run": lab.run, "shape": lab.shape, "since": f"{lab.began.timestamp() - 120:.6f}", "campaign": lab.campaign, "channel": lab.channel, "owner": lab.owner, "company": COMPANY,
                                    "by hand": BY_HAND, "subject": SUBJECT, "text": TEXT, "stopped": lab.stopped, "said": getattr(lab, "said", {}),
                                    "leads": [{"lead": x["lead"], "kind": x["kind"], "email": x["email"], "title": x["title"], "region": x["region"], "contact": lab.contacts.get(x["email"], "")} for x in lab.batch]}, indent=1), encoding="utf-8")
    seen = a.out.with_name(f"{a.out.name}.{lab.run}.check.json")
    keys = {"HUBSPOT_ACCESS_TOKEN": lab.token, "SLACK_BOT_TOKEN": lab.bot, "LEMLIST_API_KEY": lab.key}
    looked = subprocess.run([sys.executable, str(HERE / "batch_check.py"), str(manifest), "--out", str(seen), *([] if a.real else ["--simulated", f"http://127.0.0.1:{FRONT}"])], env={**os.environ, **keys}, check=False, stderr=subprocess.PIPE, text=True)
    if looked.stderr:
        report["the check said"] = tidy(lab, looked.stderr[-600:])
        print(report["the check said"], flush=True)
    rows = lab.noted()
    report["check without Dexraflow's code"] = json.loads(seen.read_text(encoding="utf-8")) if seen.exists() else "it did not end"
    if report["check without Dexraflow's code"] == "it did not end" or report["check without Dexraflow's code"]["wrong"] or report["check without Dexraflow's code"]["messages that belong to no lead"]:
        report["result"] = "fail"
    report |= {"processes killed": [x["killed"] for x in lab.phases if "killed" in x], "all requests of Dexraflow": measured(rows), "repeated": repeated(rows), "commands": lab.phases}
    a.out.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{report['result'].upper()}. {time.monotonic() - clock:.0f} seconds. Written to {a.out}\nWhat it made: {lab.cleanup}, {lab.lemlist.note} and {lab.slack.note}")
    return report["result"] != "pass"


if __name__ == "__main__":
    sys.exit(main())
