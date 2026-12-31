"""One made-up lead, simulated n8n, HubSpot, lemlist and Slack, and the real recovery engine and adapters."""
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dexraflow import http
from dexraflow.crm.hubspot import HubSpotCRM
from dexraflow.recovery import policy as policies
from dexraflow.recovery.engine import RecoveryEngine
from dexraflow.recovery.hubspot import HubSpotDestination
from dexraflow.recovery.ledger import Ledger
from dexraflow.recovery.lemlist import LemlistCampaigns
from dexraflow.recovery.n8n import N8nEvidence
from dexraflow.recovery.slack import SlackChannels
from dexraflow.recovery.together import at_once, in_turn
from dexraflow.testing.recovery_sim import SimHubSpot, SimLemlist, SimN8n, SimSlack

# Every recovery test can also run with the questions of one look sent together: DEXRAFLOW_TEST_READS=together, or =turn for the same without threads.
TOGETHER = {"together": at_once, "turn": in_turn}.get(os.environ.get("DEXRAFLOW_TEST_READS", ""))

EXAMPLES = Path(__file__).resolve().parent.parent / "examples" / "recovery"
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
NODES = ["Webhook", "Enrich", "Score lead", "Create contact", "Update qualification", "Assign owner", "Create follow-up task"]
LEAD = {"email": "ada@example.com", "qualification_score": 87, "status": "qualified", "region": "emea"}
ERROR_503 = {"!error": {"message": "Service unavailable", "httpCode": "503"}}
ERROR_429 = {"!error": {"message": "Too many requests", "httpCode": "429"}}
ERROR_401 = {"!error": {"message": "Authentication expired", "httpCode": "401"}}
TIMEOUT = {"!error": {"message": "timeout of 10000ms exceeded", "code": "ECONNABORTED"}}

POSTGRES = os.environ.get("DEXRAFLOW_TEST_LEDGER") == "postgres"
sqlite_only = pytest.mark.skipif(POSTGRES, reason="about SQLite's file, or about claims by process number. The server's counterpart is in test_server_ledger.py")


def stored(world):
    """Everything that is kept, as one text."""
    if POSTGRES:
        tables = ("operations", "plans", "attempts", "claims", "batches", "events")
        return "\n".join(str(x) for name in tables for x in world.ledger._c.execute(f"select * from recovery_{name}"))
    with open(world.db, "rb") as raw:
        return "\n".join(sqlite3.connect(world.db).iterdump()) + raw.read().decode("latin-1")


class World:
    def __init__(self, tmp_path, example="qualification.yaml", allowed=("4242",)):
        self.together, http.limited_at = TOGETHER, None          # a limit that an earlier test met is not this one's
        self.now, self.slept, self.tmp = T0 + timedelta(hours=1), [], tmp_path
        self.hubspot, self.n8n = SimHubSpot(lambda: self.now), SimN8n(lambda: self.now)
        self.slack, self.channels = SimSlack(lambda: self.now), {"C0123456789"}
        self.lemlist, self.campaigns = SimLemlist(lambda: self.now), {"cam_A1B2C3D4E5F6G7H8I"}
        self.path = tmp_path / "policy.yaml"
        self.path.write_text((EXAMPLES / example).read_text(encoding="utf-8"), encoding="utf-8")
        self.allowed, self.db = set(allowed), tmp_path / "ledger.db"
        self.ledger = Ledger(self.db, lambda: self.now)
        self.hubspot.add_contact("555", T0 + timedelta(seconds=3), email=LEAD["email"])

    @property
    def policy(self):
        return policies.load(self.path)

    def edit(self, old, new):
        text = self.path.read_text(encoding="utf-8")
        assert old in text
        self.path.write_text(text.replace(old, new), encoding="utf-8")

    def ran(self, eid="7001", failing=ERROR_429, started=T0, lead=None, contact="555", nodes=None, **more):
        """An execution that created the contact and then failed to update it."""
        lead = {**LEAD, **(lead or {})}
        runs = {"Webhook": {"email": lead["email"]}, "Enrich": {"email": lead["email"]}, "Score lead": lead, "Create contact": {"id": contact}}
        if failing is not None:
            runs["Update qualification"] = failing
        return self.n8n.add(eid, "lead_qualification", nodes or NODES, runs, started=started, **more)

    def engine(self, writes=True, ledger=None):
        def sleep(s):
            self.slept.append(s)
            self.now += timedelta(seconds=s)
        crm = HubSpotCRM("made-up", "4242", allowed_writes=self.allowed, session=self.hubspot)
        return RecoveryEngine(N8nEvidence("https://n8n.example.com/api/v1", "made-up", session=self.n8n),
                              HubSpotDestination(crm, read_only=not writes), ledger or self.ledger, clock=lambda: self.now, sleep=sleep,
                              channel=SlackChannels("xoxb-made-up", self.channels if writes else set(), read_only=not writes, session=self.slack),
                              outreach=LemlistCampaigns("made-up-key", self.campaigns if writes else set(), read_only=not writes, session=self.lemlist), together=self.together)

    def look(self, eid="7001"):
        return self.engine(writes=False).inspect(self.policy, eid).findings

    def planned(self, eid="7001"):
        plan, result, _ = self.engine(writes=False).plan(self.policy, eid)
        assert plan, [(f.verification, f.reason) for f in result.findings]
        return plan

    def approved(self, eid="7001"):
        plan = self.planned(eid)
        return self.engine(writes=False).approve(plan["id"], "Sam Sample", plan["digest"][:12])
