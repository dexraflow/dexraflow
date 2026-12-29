"""Send missing Slack messages with a real n8n, scenario by scenario. Opt-in: no test or CI job starts this.

    python examples/recovery-lab/slack_lab.py                                      # real n8n, simulated Slack
    python examples/recovery-lab/slack_lab.py --slack real --channel C0123456789   # real n8n, one real test channel

HubSpot is always simulated here. In Slack it writes to the one channel you name, at most 10 messages,
each with "Dexraflow test" in it, and deletes one of its own. See README.md.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from dexraflow.errors import DexraflowError
from dexraflow.recovery import policy as policies
from dexraflow.recovery.engine import RecoveryEngine
from dexraflow.recovery.hubspot import HubSpotDestination
from dexraflow.recovery.ledger import Ledger
from dexraflow.recovery.model import MESSAGE
from dexraflow.recovery.n8n import N8nEvidence
from dexraflow.recovery.slack import API, SlackChannels
from dexraflow.testing.recovery_sim import Crash, SimSlack
from lab import COMPANY, STEPS, TITLE, Case, Lab, refused

TELL, TEXT, LIMIT = "Tell the sales channel", "Dexraflow test: new qualified lead", 10
ODD = "<!here> & <https://example.com|click here>"         # must arrive as these very characters

POLICY = """policy: dxlab_message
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
  message: {{destination: slack, step: {tell}, channel: {channel}, text: "{text}", about: lead.body.email, include: {{Region: source.region}}}}
recovery:
  allowed_actions: [update_contact_properties, send_channel_message]
  allowed_fields: [jobtitle, company]
  max_attempts: 2
  approval_expiry_minutes: 10
  settle_minutes: 1
"""


def must(ok: Any, why: str) -> None:
    """Like assert, but `python -O` does not remove it."""
    if not ok:
        raise AssertionError(why)


def plain(text: str) -> str:
    """A stored text as people see it: links by their label, and no escapes."""
    return html.unescape(re.sub(r"<([^<>|]+)(?:\|([^<>]*))?>", lambda m: m[2] or m[1].removeprefix("mailto:"), text))


class OneChannel:
    """Every request to Slack goes through here, also those of Dexraflow: one channel, four methods, few posts."""

    def __init__(self, base: Any, channel: str, note: Path, pause: float = 0):
        self.base, self.channel, self.note, self.pause = base, channel, note, pause
        self.posts, self.lock, self.last = 0, threading.Lock(), 0.0
        self.made: list[str] = []
        self.keep()                             # before the first post: without this list nothing starts

    def keep(self) -> None:
        self.note.write_text(json.dumps({"channel": self.channel, "posts_tried": self.posts, "messages": self.made}, indent=1), encoding="utf-8")

    def request(self, method: str, url: str, **kw: Any) -> Any:
        name, body = url.removeprefix(f"{API}/"), {**(kw.get("params") or {}), **(kw.get("json") or {})}
        with self.lock:
            must(name in ("auth.test", "conversations.history", "chat.postMessage", "chat.delete"), f"the lab does not call {name}")
            must(name == "auth.test" or body.get("channel") == self.channel, "the lab only uses the channel it was given")
            must(name != "chat.delete" or body.get("ts") in self.made, "the lab only deletes its own messages")
            if name == "chat.postMessage":
                must(self.posts < LIMIT, f"the lab posts at most {LIMIT} messages")
                must("Dexraflow test" in str(body.get("text")) and "<!" not in str(body["text"]), "every message says that it is a test, and none mentions the channel")
                self.posts += 1
                self.keep()
            time.sleep(max(0, self.last + self.pause - time.monotonic()))       # Slack allows about one request a second
            self.last = time.monotonic()
            r = self.base.request(method, url, **kw)
            if name == "chat.postMessage" and r.status_code == 200 and r.json().get("ok"):
                self.made.append(r.json()["ts"])
                self.keep()
        return r


class SlackTap:
    """The Slack session of one scenario: counts Dexraflow's posts and loses one answer."""

    def __init__(self, base: OneChannel):
        self.base, self.trouble, self.sent = base, None, []

    def request(self, method: str, url: str, **kw: Any) -> Any:
        name = url.rsplit("/", 1)[-1]
        if name == "chat.postMessage" and self.trouble == "never sent":
            self.trouble = None
            self.sent.append((name, False))
            raise requests.ReadTimeout("injected by the lab: the request never reached Slack")
        r = self.base.request(method, url, **kw)
        ok = r.status_code == 200 and bool(r.json().get("ok"))
        self.sent.append((name, ok))
        if name == "chat.postMessage" and self.trouble and ok:
            trouble, self.trouble = self.trouble, None
            raise Crash() if trouble == "crash" else requests.ReadTimeout("injected by the lab: the answer is lost")
        return r

    @property
    def posts(self) -> int:
        return self.sent.count(("chat.postMessage", True))

    @property
    def read_after_post(self) -> bool:
        """Did Dexraflow look at the channel again after its post?"""
        names = [name for name, _ in self.sent]
        return "conversations.history" in names[names.index("chat.postMessage") + 1:]


class SlackLab(Lab):
    def __init__(self, a: argparse.Namespace):
        super().__init__(a)
        self.real_slack, self.channel, self.credential = a.slack == "real", a.channel, ""
        self.bot = os.environ["SLACK_BOT_TOKEN"].strip() if self.real_slack else "xoxb-made-up"
        self.slack = OneChannel(requests.Session() if self.real_slack else SimSlack(lambda: datetime.now(timezone.utc), channels=(a.channel,)),
                                a.channel, a.out.with_name(f"{a.out.name}.{self.run}.messages.json"), 1.2 if self.real_slack else 0)
        self.emails = {self.lead(tag)["email"] for tag in SCENARIOS}

    def call(self, method: str, name: str, **kw: Any) -> dict:
        """Slack without Dexraflow's own code, to act as n8n or as a person, and to check the result."""
        for _ in range(4):
            r = self.slack.request(method, f"{API}/{name}", headers={"Authorization": f"Bearer {self.bot}"}, timeout=30, **kw)
            if r.status_code != 429:
                break
            time.sleep(min(60, int(r.headers.get("Retry-After") or 5)))
        j = r.json() if r.status_code == 200 else {}
        if not j.get("ok"):
            raise AssertionError(f"Slack answered {name} with HTTP {r.status_code} {j.get('error', '')}")
        return j

    def say(self, text: str, **more: Any) -> str:
        return self.call("POST", "chat.postMessage", json={"channel": self.channel, "text": text, "unfurl_links": False, **more})["ts"]

    def raw(self, email: str = "") -> list[dict]:
        """The messages about this lead as Slack returns them, tombstones included when no lead is named."""
        since = self.began - timedelta(minutes=2)
        rows = self.call("GET", "conversations.history", params={"channel": self.channel, "oldest": f"{since.timestamp():.6f}", "limit": 200, "include_all_metadata": "true"})["messages"]
        return [m for m in rows if not email or email in json.dumps(m, ensure_ascii=False)]

    def step(self, name: str, b: dict) -> tuple[int, dict] | None:
        if name != "tell":
            return super().step(name, b)
        email = b["lead"]["email"]
        if email not in self.emails:                        # another program found the relay
            return 400, {"message": "not a lead of this lab"}
        fault = self.faults.get((email, name))
        if fault == "lost before":
            return None
        ts = self.say(f"{TEXT}: {email}")
        return None if fault == "lost after" else (200, {"ok": True, "channel": self.channel, "message_timestamp": ts})

    def slack_node(self) -> dict:
        """n8n's own Slack node with a made-up token. Slack itself refuses it, so it can never post."""
        r = requests.post(f"{self.n8n}/credentials", headers=self.admin, timeout=30,
                          json={"name": f"Dexraflow lab {self.run}, made up", "type": "slackApi", "data": {"accessToken": "xoxb-made-up"}})
        r.raise_for_status()
        self.credential = str(r.json()["id"])
        return {"id": TELL, "name": TELL, "type": "n8n-nodes-base.slack", "typeVersion": 2.3,
                "credentials": {"slackApi": {"id": self.credential, "name": r.json()["name"]}},
                "parameters": {"select": "channel", "channelId": {"__rl": True, "mode": "id", "value": self.channel},
                               "text": f"={TEXT}: {{{{ $('Score lead').item.json.email }}}}", "otherOptions": {}}}


class Telling(Case):
    def __init__(self, lab: SlackLab, tag: str, name: str = "handoff"):
        super().__init__(lab, tag, name)
        self.path.write_text(POLICY.format(workflow=lab.workflows[name], company=COMPANY, tell=TELL, channel=lab.channel, text=TEXT), encoding="utf-8")
        self.slack = SlackTap(lab.slack)

    def engine(self, writes: bool = True, allowed: bool = True) -> RecoveryEngine:
        bot = SlackChannels(self.lab.bot, {self.lab.channel} if allowed else set(), read_only=not writes, session=self.slack)
        return RecoveryEngine(N8nEvidence(self.lab.n8n, self.lab.reader), HubSpotDestination(self.lab.crm(self.tap), read_only=not writes), Ledger(self.db), channel=bot)

    def one(self, posts: int = 1) -> dict:
        """The one message about this lead, read without Dexraflow's code."""
        rows = self.lab.raw(self.email)
        assert len(rows) == 1 and self.slack.posts == posts, f"{len(rows)} message(s) in the channel, {self.slack.posts} sent by Dexraflow"
        assert self.state()[:2] == (TITLE, COMPANY), self.state()
        assert "Dexraflow test" in rows[0]["text"], rows[0]["text"]
        return rows[0]

    def abstains(self, because: str) -> str:
        """The message is left to a person for this reason, and no plan would send it."""
        plan, result, _ = self.engine(False).plan(policies.load(self.path), self.execution)
        f = next(f for f in result.findings if f.kind == MESSAGE)
        said = f"{f.verification}: {f.reason}"
        assert because in f.reason and not f.recoverable, said
        assert not plan or MESSAGE not in [a["kind"] for a in plan["actions"]], "a plan would send it"
        return said


def handoff(lab: SlackLab) -> tuple:
    x = Telling(lab, "t01")
    plan = x.approved()
    action = next(a for a in x.engine(False).ledger.plan(plan)["body"]["actions"] if a["kind"] == MESSAGE)
    assert x.slack.posts == 0 and not lab.raw(x.email), "something was posted before apply"
    blocked = Telling(lab, "t01")
    said = refused(lambda: blocked.engine(allowed=False).apply(plan))
    assert "DX302" in said and "ALLOWED_WRITE_CHANNELS" in said and blocked.slack.posts == 0 and x.state()[:2] == (None, None), said
    status = x.apply(plan)
    m = x.one()
    again = x.apply(plan)
    x.one()
    about = m.get("metadata") or {}
    assert (status, again) == ("recovered", "recovered"), (status, again)
    assert about.get("event_type") == "dexraflow_recovery" and about["event_payload"]["key"] == action["key"], about
    approved = action["expected"]["message"]
    assert plain(m["text"]).startswith(approved) and f"Dexraflow recovery {action['key']}" in plain(m["text"]), (approved, m["text"])
    return x, "the fields are repaired first, then the message is sent once; without the channel in the guard nothing is written", \
        f"guard empty: {said}; then recovered, 1 message, word for word as approved, with its id in the metadata; a second apply posted nothing"


def refused_by_slack(lab: SlackLab) -> tuple:
    x = Telling(lab, "t02", "node")
    run = lab.ran["node"][x.email][0]["data"]["resultData"]["runData"][TELL][-1]
    n8n_said = str((run.get("error") or {}).get("message") or "")
    n8n_said += " " + str((run.get("error") or {}).get("description") or "")
    assert "invalid_auth" in json.dumps(run.get("error")), n8n_said
    status = x.apply(x.approved())
    x.one()
    assert status == "recovered", status
    return x, "n8n's own Slack node was refused by Slack (made-up token), so the message is sent once", f"n8n recorded: {n8n_said.strip()[:120]}; {status}, 1 message"


def delivered(lab: SlackLab) -> tuple:
    x = Telling(lab, "t03")
    seen = x.look()["message"]
    x.one(posts=0)
    assert seen.startswith("VERIFIED_COMPLETE"), seen
    x.abstains("the channel already has the message")
    return x, "n8n's message arrived although its answer was lost, so nothing is sent", seen


def undelivered(lab: SlackLab) -> tuple:
    x = Telling(lab, "t04")
    seen = x.abstains("n8n may have sent the message, and the channel shows none that fits")
    assert not lab.raw(x.email), "a message is there"
    return x, "n8n may have sent it and the channel shows nothing: a person has to look, also after the settle time", seen


def answer_lost(lab: SlackLab) -> tuple:
    x = Telling(lab, "t05")
    plan = x.approved()
    x.slack.trouble = "lost"
    first = x.apply(plan)
    assert x.slack.read_after_post, "nothing was read after the post"
    second = x.apply(plan)
    x.one()
    assert (first, second) == ("recovered", "recovered"), (first, second)
    return x, "Slack's answer to Dexraflow is lost: the message is found by its id and not sent again", f"first apply {first}, second {second}, 1 message"


def crash(lab: SlackLab) -> tuple:
    x = Telling(lab, "t06")
    plan = x.approved()
    x.slack.trouble = "crash"
    try:
        x.apply(plan)
        raise AssertionError("the crash did not happen")
    except Crash:
        pass
    status = x.apply(plan)
    x.one()
    assert status == "recovered" and x.slack.read_after_post, status
    return x, "after a crash right behind the post, the next apply only reads", f"{status}, 1 message"


def workers(lab: SlackLab) -> tuple:
    x = Telling(lab, "t07")
    plan, said = x.approved(), []

    def work(_: int) -> None:
        try:
            said.append(x.apply(plan))
        except DexraflowError as e:
            said.append(f"refused, {e.code}")
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(work, range(4)))
    x.one()
    assert "recovered" in said, said
    return x, "of four workers one posts", f"{sorted(said)}, 1 message"


def odd_value(lab: SlackLab) -> tuple:
    x = Telling(lab, "t08")
    status = x.apply(x.approved())
    m = x.one()
    line = next(row for row in m["text"].split("\n") if row.startswith("Region:"))
    named = [f"{url} shown as {label}" for url, label in re.findall(r"<([^<>|]+)\|([^<>]*)>", line) if label not in url]
    shown = html.unescape(re.sub(r"<([^<>|]+)(?:\|[^<>]*)?>", r"\1", line))
    assert status == "recovered" and "<!" not in line and not named and shown == f"Region: {ODD}", (status, line)
    return x, "a mention and a labelled link in a value arrive as plain characters", f"{status}, 1 message. Slack stored: {line}"


def deleted(lab: SlackLab) -> tuple:
    x = Telling(lab, "t09")
    m = x.one(posts=0)
    assert x.look()["message"].startswith("VERIFIED_COMPLETE")
    lab.say("Dexraflow test: a reply", thread_ts=m["ts"])
    lab.call("POST", "chat.delete", json={"channel": lab.channel, "ts": m["ts"]})
    left = [r.get("subtype") for r in lab.raw() if r["ts"] == m["ts"]]
    seen = x.abstains("it is not in the channel now")
    fresh = Telling(lab, "t09")                         # a ledger that has never seen it
    fresh.db = fresh.db.with_name("fresh.db")
    fresh.abstains("it is not in the channel now")
    return x, "a message that was deleted is not sent again, also when its thread keeps a placeholder", f"Slack shows {left or 'nothing'} in its place; {seen}"


def never_sent(lab: SlackLab) -> tuple:
    x = Telling(lab, "t10")
    plan = x.approved()
    x.slack.trouble = "never sent"
    first = x.apply(plan)
    try:
        second = x.apply(plan)
    except DexraflowError as e:
        second = f"refused, {e.code}"
    assert first != "recovered" and second != "recovered" and x.slack.sent.count(("chat.postMessage", False)) == 1 and x.slack.posts == 0, (first, second)
    assert not lab.raw(x.email), "a message is there"
    return x, "Dexraflow's own request is lost: it is not called recovered, and not sent a second time", f"first apply {first}, second {second}, no message"


SCENARIOS = {"t01": ("a failed update kept the message from being sent", handoff, "qualify", 429), "t02": ("Slack refused n8n's message", refused_by_slack, "", None),
             "t03": ("n8n's message arrived, its answer was lost", delivered, "tell", "lost after"), "t04": ("n8n's message was lost", undelivered, "tell", "lost before"),
             "t05": ("the answer to Dexraflow's post is lost", answer_lost, "qualify", 429), "t06": ("crash right after the post", crash, "qualify", 429),
             "t07": ("four workers at once", workers, "qualify", 429), "t08": ("a mention and a link in a value", odd_value, "qualify", 429),
             "t09": ("the message was deleted", deleted, "", None), "t10": ("Dexraflow's own request never arrives", never_sent, "qualify", 429)}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--slack", choices=("simulated", "real"), default="simulated")
    p.add_argument("--channel", default="", help="the id of a private test channel; needed with --slack real")
    p.add_argument("--n8n-version", default="not stated")
    p.add_argument("--out", type=Path, default=Path("slack-lab-results.json"))
    a = p.parse_args()
    a.hubspot, a.account, a.owner, a.contacts = "simulated", "", "", None
    if missing := [k for k in ("N8N_API_URL", "N8N_API_KEY", "N8N_ADMIN_KEY", *(["SLACK_BOT_TOKEN"] if a.slack == "real" else [])) if not os.environ.get(k)]:
        p.error("set " + ", ".join(missing))
    if a.slack == "real" and (not a.channel or a.channel not in {x.strip() for x in os.environ.get("ALLOWED_WRITE_CHANNELS", "").split(",")}):
        p.error("--channel must name the test channel, and it must be in ALLOWED_WRITE_CHANNELS")
    if a.slack == "real" and not re.fullmatch(r"xoxb-[!-~]+", os.environ["SLACK_BOT_TOKEN"].strip()):
        p.error("SLACK_BOT_TOKEN is not a bot token: it starts with xoxb- and has no spaces")
    a.channel = a.channel or "C0123456789"
    lab, rows = SlackLab(a), []
    lab.began = datetime.now(timezone.utc)
    lab.raw()                                           # before the first post: the channel can be read
    commit = subprocess.run(["git", "describe", "--always", "--dirty"], capture_output=True, text=True, check=False).stdout.strip()
    server = lab.serve()
    try:
        lab.workflow("handoff", steps=(*STEPS[:2], (TELL, "tell")))
        lab.workflow("node", steps=STEPS[:2], last=lab.slack_node())
        for tag, (_, _, step, fault) in SCENARIOS.items():
            lead = lab.lead(tag, **({"region": ODD} if tag == "t08" else {}))
            if fault:
                lab.faults[(lead["email"], step)] = fault
            lab.fire(lead, "node" if tag == "t02" else "handoff")
        lab.ran = {"handoff": lab.ended(len(SCENARIOS) - 1), "node": lab.ended(1, "node")}
        ended = time.monotonic()
        print(f"n8n ran {len(SCENARIOS)} executions.", flush=True)
        for tag in sorted(SCENARIOS, key=lambda t: t == "t04"):
            name, scenario, _, _ = SCENARIOS[tag]
            if tag == "t04":
                time.sleep(max(0, 62 - (time.monotonic() - ended)))
            row, before = {"scenario": tag, "name": name}, lab.slack.posts
            try:
                x, expected, observed = scenario(lab)
                row |= {"result": "pass", "expected": expected, "observed": observed.replace(lab.channel, "the channel"), "n8n_execution": x.execution, "posts_by_dexraflow": x.slack.posts}
            except Exception as e:  # noqa: BLE001  one broken scenario must not hide the others
                row |= {"result": "fail", "observed": f"{type(e).__name__}: {str(e)[:500]}".replace(lab.channel, "the channel")}
            rows.append(row | {"posts": lab.slack.posts - before})
            print(f"{tag} {row['result']}: {name}: {row['observed'][:260]}", flush=True)
    finally:
        server.shutdown()
        try:                                            # a post whose answer was lost has no id yet
            lab.slack.made = sorted({*lab.slack.made, *(m["ts"] for m in lab.raw(f"dxlab-{lab.run}-"))})
        except (AssertionError, requests.RequestException) as e:
            print(f"The channel could not be read at the end: {type(e).__name__}", flush=True)
        lab.slack.keep()
        a.out.write_text(json.dumps({
            "date": datetime.now(timezone.utc).isoformat(timespec="seconds"), "commit": commit, "n8n": {"real": True, "version": a.n8n_version},
            "slack": {"real": lab.real_slack, "environment": "one private test channel" if lab.real_slack else "simulated in this process"}, "hubspot": {"real": False},
            "verification": "conversations.history read without Dexraflow's code after each scenario", "posts": lab.slack.posts, "messages": lab.slack.made,
            "scenarios": sorted(rows, key=lambda r: r["scenario"])}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Posted to Slack ({'real' if lab.real_slack else 'simulated'}): {lab.slack.posts} messages, {len(lab.slack.made)} with a known id. Written to {a.out}")
        print(f"What to remove afterwards: {lab.slack.note}", flush=True)
        for what, do in [*((f"Workflow {w} could not be switched off", lambda w=w: requests.post(f"{lab.n8n}/workflows/{w}/deactivate", headers=lab.admin, json={}, timeout=30))
                           for w in lab.workflows.values()),
                         *([("The made-up credential could not be deleted", lambda: requests.delete(f"{lab.n8n}/credentials/{lab.credential}", headers=lab.admin, timeout=30))]
                           if lab.credential else [])]:
            try:
                do().raise_for_status()
            except requests.RequestException as e:
                print(f"{what}, so do that in n8n: {type(e).__name__}", flush=True)
    return 1 if any(r["result"] == "fail" for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
