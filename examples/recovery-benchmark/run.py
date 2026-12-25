"""Compare ways to finish a half-finished n8n workflow, on simulated n8n and HubSpot servers.

    python examples/recovery-benchmark/run.py [--json]

Measured here: A, n8n's own retry from the failed node; C, a competent custom script
(custom_script.py); D, Dexraflow. B, a person working by hand, cannot be measured by a program:
only its steps are listed, and they are marked as an estimate. Everything is deterministic, uses
made-up data and no network, and takes a few seconds.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent.parent)]

import custom_script                                                             # noqa: E402

from dexraflow.crm.hubspot import HubSpotCRM                                     # noqa: E402
from dexraflow.errors import DexraflowError                                      # noqa: E402
from dexraflow.recovery import policy as policies                                # noqa: E402
from dexraflow.recovery.demo import NODES, POLICY                                # noqa: E402
from dexraflow.recovery.engine import RecoveryEngine                             # noqa: E402
from dexraflow.recovery.hubspot import HubSpotDestination                        # noqa: E402
from dexraflow.recovery.ledger import Ledger                                     # noqa: E402
from dexraflow.recovery.n8n import N8nEvidence                                   # noqa: E402
from dexraflow.testing.recovery_sim import AFTER, CRASH, Crash, Fault, SimHubSpot, SimN8n     # noqa: E402

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
LIMITED = {"!error": {"message": "Too many requests", "httpCode": "429"}}
TIMEOUT = {"!error": {"message": "timeout of 10000ms exceeded", "code": "ECONNABORTED"}}
DONE = {"id": "501"}
WANT = {"lead_score": "87", "qualification_status": "qualified", "hubspot_owner_id": "101"}
TASK = "Follow up with the new lead"
PATCH, TASKS = ("PATCH", "/contacts/501"), ("POST", "/objects/tasks")


class World:
    def __init__(self, folder: Path):
        self.now, self.folder = T0 + timedelta(minutes=30), folder
        self.hubspot, self.n8n = SimHubSpot(lambda: self.now), SimN8n(lambda: self.now)
        self.hubspot.defined |= {"lead_score", "qualification_status"}
        self.hubspot.add_contact("501", T0 + timedelta(seconds=3), email="ada@example.com")
        self.want, self.after = dict(WANT), lambda: None

    def ran(self, rest, eid="7001", at=T0, score=87):
        lead = {"email": "ada@example.com", "qualification_score": score, "status": "qualified", "region": "emea"}
        self.n8n.add(eid, "lead_qualification", NODES, {"Webhook": {"email": lead["email"]}, "Enrich lead": lead, "Score lead": lead,
                                                       "Create contact": DONE, **rest}, started=at)

    def wrote(self, *names, at=T0 + timedelta(seconds=6)):
        for n in names:
            self.hubspot.change("501", n, WANT[n], "INTEGRATION", at)

    def sleep(self, s):
        self.now += timedelta(seconds=s)


# ---------------------------------------------------------------- the situations
def rate_limited(w):
    w.ran({"Update qualification": LIMITED})


def lost_answer(w):
    w.ran({"Update qualification": TIMEOUT})
    w.wrote("lead_score", "qualification_status")


def slow_task(w):
    w.ran({"Update qualification": DONE, "Assign owner": DONE, "Create follow-up task": TIMEOUT})
    w.wrote(*WANT)
    w.after = lambda: w.hubspot.add_task("501", TASK)          # n8n's request does arrive, later


def human_edit(w):
    w.ran({"Update qualification": LIMITED})
    w.hubspot.change("501", "lead_score", "40", "CRM_UI", T0 + timedelta(minutes=10))
    w.want["lead_score"] = "40"


def newer_run(w):
    w.ran({"Update qualification": LIMITED})
    w.ran({"Update qualification": LIMITED}, "7002", T0 + timedelta(minutes=10), score=12)
    w.want["lead_score"] = "12"


def old_value(w):
    w.hubspot.change("501", "lead_score", "10", "INTEGRATION", T0 - timedelta(days=30))
    w.ran({"Update qualification": LIMITED})


def own_answer_lost(w):
    w.ran({"Update qualification": LIMITED})
    w.hubspot.faults.append(Fault(*TASKS, AFTER))


def killed(w):
    w.ran({"Update qualification": LIMITED})
    w.hubspot.faults.append(Fault(*TASKS, CRASH))


SITUATIONS = [("Rate limit, nothing written after it", rate_limited), ("Timeout, but the update had worked", lost_answer),
              ("Timeout, and the task arrives late", slow_task), ("A rep corrected the score since", human_edit),
              ("A later run has a newer score", newer_run), ("An old score is still there", old_value),
              ("The recovery's own answer is lost", own_answer_lost), ("The recovery is killed half-way, then rerun", killed)]


# ---------------------------------------------------------------- the ways to recover
def native(w):
    """n8n: retry from the failed node with the data it had, up to three times while it errors.
    Earlier nodes are not run again, so nothing is enriched twice."""
    runs = w.n8n.executions["7001"]["data"]["resultData"]["runData"]
    failed = next(n for n in NODES if runs.get(n, [{}])[0].get("executionStatus") != "success")
    lead = runs["Score lead"][0]["data"]["main"][0][0]["json"]
    api = custom_script.API
    steps = {"Update qualification": ("PATCH", f"{api}/crm/v3/objects/contacts/501", {"properties": {
                 "lead_score": str(lead["qualification_score"]), "qualification_status": lead["status"]}}),
             "Assign owner": ("PATCH", f"{api}/crm/v3/objects/contacts/501", {"properties": {"hubspot_owner_id": "101"}}),
             "Create follow-up task": ("POST", f"{api}/crm/v3/objects/tasks", {"properties": {"hs_task_subject": TASK}, "associations": [{"to": {"id": "501"}}]})}
    for node in NODES[NODES.index(failed):]:
        method, url, body = steps[node]
        for _ in range(3):
            try:
                if w.hubspot.request(method, url, json=body).status_code < 400:
                    break
            except OSError:
                continue


def script(w):
    try:
        custom_script.recover(w.n8n, w.hubspot, "7001", sleep=w.sleep)
    except custom_script.Failed:
        pass


def dexraflow(w):
    path = w.folder / "policy.yaml"
    path.write_text(POLICY, encoding="utf-8")
    ledger = Ledger(w.folder / "ledger.db", lambda: w.now)
    crm = HubSpotCRM("simulated", w.hubspot.portal, allowed_writes={w.hubspot.portal}, session=w.hubspot)
    engine = RecoveryEngine(N8nEvidence("https://n8n.example.com/api/v1", "simulated", session=w.n8n), HubSpotDestination(crm, read_only=False),
                            ledger, clock=lambda: w.now, sleep=w.sleep)
    waiting = [p for p in ledger.plans() if p["status"] == "applying"]
    try:
        plan = waiting[0] if waiting else engine.plan(policies.load(path), "7001")[0]
        if plan:
            if not waiting:
                engine.approve(plan["id"], "Sam Sample", plan["digest"][:12])
            engine.apply(plan["id"])
    except DexraflowError:
        pass
    finally:
        ledger.close()


WAYS = [("A. n8n retry", native), ("C. custom script", script), ("D. Dexraflow", dexraflow)]


def measure(arrange, way) -> dict:
    with tempfile.TemporaryDirectory(prefix="dexraflow-benchmark-") as tmp:
        w = World(Path(tmp))
        arrange(w)
        before = {k: w.hubspot.value("501", k) for k in WANT}
        n8n_calls = len(w.n8n.calls)
        for _ in range(2):                    # a killed run is started once more, by every way
            try:
                way(w)
                break
            except Crash:
                continue
        w.after()
        now = {k: w.hubspot.value("501", k) for k in WANT}
        tasks = sum(t["properties"]["hs_task_subject"] == TASK for t in w.hubspot.tasks.values())
        wrong = [k for k in WANT if now[k] != w.want[k] and now[k] != before[k]]
        repeats = sum(sum(a["value"] == b["value"] for a, b in zip(h, h[1:])) for h in w.hubspot.contacts["501"].values())
        if wrong or tasks > 1:
            outcome = "WRONG" if wrong else "DUPLICATE"
        else:
            outcome = "correct" if now == w.want and tasks == 1 else "left to a person"
        return {"outcome": outcome, "duplicate_tasks": max(0, tasks - 1), "writes": len(w.hubspot.writes), "values_rewritten": repeats,
                "requests": len(w.hubspot.calls) + len(w.n8n.calls) - n8n_calls, "enrichment_repeated": 0}


def lines_of(text: str) -> int:
    return sum(bool(x.strip()) and not x.strip().startswith("#") for x in text.splitlines())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    results = {name: {what: measure(arrange, way) for what, arrange in SITUATIONS} for name, way in WAYS}
    if a.json:
        print(json.dumps(results, indent=2))
        return 0
    print("Outcome in HubSpot (measured, simulated servers)\n")
    print("| Situation | " + " | ".join(results) + " |\n|" + "---|" * (len(results) + 1))
    for what, _ in SITUATIONS:
        print(f"| {what} | " + " | ".join(r[what]["outcome"] for r in results.values()) + " |")
    print("\nTotals over the situations above (measured)\n")
    print("| | " + " | ".join(results) + " |\n|" + "---|" * (len(results) + 1))
    total = lambda r, k: sum(x[k] for x in r.values())      # noqa: E731
    for label, f in (("Correct", lambda r: sum(x["outcome"] == "correct" for x in r.values())),
                     ("Left to a person, nothing damaged", lambda r: sum(x["outcome"] == "left to a person" for x in r.values())),
                     ("Wrong value or duplicate task", lambda r: sum(x["outcome"] in ("WRONG", "DUPLICATE") for x in r.values())),
                     ("Write requests", lambda r: total(r, "writes")), ("Values written again for nothing", lambda r: total(r, "values_rewritten")),
                     ("All API requests", lambda r: total(r, "requests"))):
        print(f"| {label} | " + " | ".join(str(f(r)) for r in results.values()) + " |")
    code = lines_of((HERE / "custom_script.py").read_text(encoding="utf-8"))
    print(f"\nSet up once per workflow (measured, lines without blanks and comments): n8n retry 0; custom script {code} lines of Python; "
          f"Dexraflow {lines_of(POLICY)} lines of YAML.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
