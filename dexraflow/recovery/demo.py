"""`dexraflow recovery demo`: detect, approve, repair and verify, on simulated n8n and HubSpot servers.

No accounts, no keys, no network. The policy, engine, ledger and both adapters are the real
ones; only the two servers behind them are simulated. All data is made up.
"""
from __future__ import annotations

import shutil
import tempfile
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from ..demo import HEADER, Pacer, fitted, should_pace, terminal_width

POLICY = """\
policy: recover_lead_handoff
version: 1
mode: approval_required
workflow: {connector: n8n, id: lead_qualification}
sources: {lead: Webhook, source: Score lead, contact: Create contact}
subject: {key: hubspot_contact_id, from: contact.id, correlation: lead.email}
outcome:
  destination: hubspot
  object: contact
  step: Update qualification
  required_fields:
    lead_score: {expected_from: source.qualification_score, type: number, min: 0, max: 100}
    qualification_status: {expected_from: source.status, one_of: [qualified, unqualified]}
  owner: {step: Assign owner, route_by: source.region, routes: {emea: "101", amer: "102"}}
  task: {step: Create follow-up task, subject: Follow up with the new lead, body: Reply within one business day.}
recovery:
  allowed_actions: [update_contact_properties, assign_contact_owner, create_follow_up_task]
  allowed_fields: [lead_score, qualification_status]
  max_attempts: 2
  max_batch_size: 1
  approval_expiry_minutes: 30
  on_conflict: escalate
  on_unknown: abstain
  verification_required: true
"""
NODES = ["Webhook", "Enrich lead", "Score lead", "Create contact", "Update qualification", "Assign owner", "Create follow-up task"]
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
RATE_LIMITED = {"!error": {"message": "The service is receiving too many requests from you", "httpCode": "429"}}
TIMED_OUT = {"!error": {"message": "timeout of 10000ms exceeded", "code": "ECONNABORTED"}}


class Stage:
    """The simulated servers with three leads, and the real engine in front of them."""

    def __init__(self, folder: Path):
        from ..crm.hubspot import HubSpotCRM
        from ..testing.recovery_sim import SimHubSpot, SimN8n
        from .engine import RecoveryEngine
        from .hubspot import HubSpotDestination
        from .ledger import Ledger
        from .n8n import N8nEvidence
        self.now = T0 + timedelta(minutes=30)
        self.policy = folder / "policy.yaml"
        self.policy.write_text(POLICY, encoding="utf-8")
        self.hubspot, self.n8n = SimHubSpot(lambda: self.now), SimN8n(lambda: self.now)
        crm = HubSpotCRM("simulated", self.hubspot.portal, allowed_writes={self.hubspot.portal}, session=self.hubspot)
        self.ledger = Ledger(folder / "demo.db", lambda: self.now)
        self.engine = RecoveryEngine(N8nEvidence("https://n8n.example.com/api/v1", "simulated", session=self.n8n), HubSpotDestination(crm, read_only=False),
                                     self.ledger, clock=lambda: self.now, sleep=self._sleep)
        done = {"id": "0", "ok": True}
        self._lead("7001", "501", "ada@example.com", T0, {"Update qualification": RATE_LIMITED})
        self._lead("7002", "502", "grace@example.com", T0 + timedelta(minutes=2), {"Update qualification": TIMED_OUT})
        self._written("502", T0 + timedelta(minutes=2, seconds=6), owner="101", task=True)
        self._lead("7003", "503", "alan@example.com", T0 + timedelta(minutes=4),
                   {"Update qualification": done, "Assign owner": done, "Create follow-up task": TIMED_OUT})
        self._written("503", T0 + timedelta(minutes=4, seconds=6), owner="101", task=False)

    def _sleep(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    def _lead(self, eid: str, contact: str, email: str, at: datetime, rest: dict[str, Any]) -> None:
        self.hubspot.add_contact(contact, at + timedelta(seconds=3), email=email)
        self.n8n.add(eid, "lead_qualification", NODES, {
            "Webhook": {"email": email}, "Enrich lead": {"email": email, "company": "Example Ltd"},
            "Score lead": {"email": email, "qualification_score": 87, "status": "qualified", "region": "emea"},
            "Create contact": {"id": contact}, **rest}, started=at)

    def _written(self, contact: str, at: datetime, owner: str, task: bool) -> None:
        for name, value in (("lead_score", "87"), ("qualification_status", "qualified"), ("hubspot_owner_id", owner)):
            self.hubspot.change(contact, name, value, "INTEGRATION", at)
        if task:
            self.hubspot.add_task(contact, "Follow up with the new lead", at=at)


def run_demo(out: Callable[[str], None] = print, pace: bool = True, width: int | None = None) -> int:
    from . import cli
    folder = Path(tempfile.mkdtemp(prefix="dexraflow-recovery-demo-"))
    said = fitted(out, width if width is not None else terminal_width())
    say: Any = Pacer(said) if pace and should_pace() else said
    try:
        stage = Stage(folder)
        parser_defaults = dict(target=None, execution_id=None, policy=None, by="Sam Sample", confirm=None, reason=None, dry_run=False, max_leads=None, lookback_hours=24,
                               limit=50, include_success=False, every=None, remote=False, signing_key="", notify=False, alert_after=None, days=90, json=False, no_delay=True)

        def show(text: str) -> None:
            for line in str(text).replace(str(stage.policy), "policy.yaml").split("\n"):
                say("  " + line if line else "")

        def command(typed: str, action: str, **given: Any) -> int:
            say(f"\n$ dexraflow recovery {typed}")
            return cli.run(Namespace(action=action, **{**parser_defaults, **given}), out=show, engine=stage.engine)

        policy = str(stage.policy)
        writes = lambda: len(stage.hubspot.writes)      # noqa: E731
        say("Dexraflow recovery demo. Simulated n8n and HubSpot servers, made-up data, no network.")
        say("The policy, the engine, the ledger and both adapters are the real ones.")
        say(HEADER + "\n1. An n8n workflow stopped half-way: the contact exists, the rest is missing")
        command("inspect --execution-id 7001 --policy policy.yaml", "inspect", execution_id="7001", policy=policy)
        say(HEADER + "\n2. Dexraflow proposes the smallest correction. Nothing is written yet")
        command("plan --execution-id 7001 --policy policy.yaml", "plan", execution_id="7001", policy=policy)
        say(HEADER + "\n3. A person approves exactly this plan. Still nothing is written")
        command("approve RP-1001 --confirm " + stage.ledger.plan(1001)["digest"][:12], "approve", target="RP-1001", confirm=stage.ledger.plan(1001)["digest"][:12])
        say(f"\n  Writes to HubSpot so far: {writes()}")
        say(HEADER + "\n4. HubSpot is read again, corrected, and read back")
        command("apply RP-1001", "apply", target="RP-1001")
        first = writes()
        say(f"\n  Writes to HubSpot so far: {first}")
        say(HEADER + "\n5. The same commands a second time do nothing")
        command("apply RP-1001", "apply", target="RP-1001")
        command("plan --execution-id 7001 --policy policy.yaml", "plan", execution_id="7001", policy=policy)
        say(f"\n  Additional writes: {writes() - first}")
        say(HEADER + "\n6. A timeout, but the write had worked. A blind retry would repeat it")
        command("plan --execution-id 7002 --policy policy.yaml", "plan", execution_id="7002", policy=policy)
        say(f"\n  Additional writes: {writes() - first}")
        say(HEADER + "\n7. A timeout while creating a task, and no task to be seen. Dexraflow does not guess")
        command("plan --execution-id 7003 --policy policy.yaml", "plan", execution_id="7003", policy=policy)
        say(f"\n  Additional writes: {writes() - first}")
        say(HEADER + "\n8. What was repaired, what is open, and what to fix in n8n")
        command("report", "report")
        say("\nEnd of the demo. Set it up for your own workflow: docs/recovery/README.md")
        stage.ledger.close()
        return 0
    finally:
        shutil.rmtree(folder, ignore_errors=True)
