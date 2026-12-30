"""Checks what HubSpot, lemlist and Slack hold after batch_lab.py. It only reads.

    python examples/recovery-lab/batch_check.py RESULTS.json.MMDDHHMMSS.manifest.json

It uses no code of Dexraflow and none of the lab. What each made-up lead has to look like is written here, by the kind of
failure it was given, and not taken from what Dexraflow said. HUBSPOT_ACCESS_TOKEN, SLACK_BOT_TOKEN and LEMLIST_API_KEY
have to be set. The result names leads by their number only.
"""
from __future__ import annotations

import argparse
import collections
import html
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

WORKFLOW, DEXRAFLOW, NOBODY = "workflow", "Dexraflow", "nobody"
SERVICES = {"hubspot": "https://api.hubapi.com", "slack": "https://slack.com", "lemlist": "https://api.lemlist.com"}

# kind of lead: who has to have made the fields, the owner, the task, the lead in the campaign, the message. As long as the
# fields are not right, or the lead may not be in the campaign, nobody is enrolled and nobody is told: docs/recovery/README.md
W, D, N, P = WORKFLOW, DEXRAFLOW, NOBODY, "person"
SHOULD = {
    # Every step went on after a failure, so only what failed for a lead is missing.
    "goes on": {
        "all arrived": (W, W, W, W, W),
        "all refused": (D, D, D, D, D),
        "update refused": (D, W, W, W, W),
        "owner refused": (W, D, W, W, W),
        "task refused": (W, W, D, W, W),
        "lead refused": (W, W, W, D, W),
        "message refused": (W, W, W, W, D),
        "update arrived, answer lost": (W, W, W, W, W),
        "owner arrived, answer lost": (W, W, W, W, W),
        "task arrived, answer lost": (W, W, W, W, W),
        "lead arrived, answer lost": (W, W, W, W, W),
        "message arrived, answer lost": (W, W, W, W, W),
        "task never arrived": (W, W, N, W, W),              # nobody can tell, so it is never sent again
        "lead never arrived": (W, W, W, D, W),              # lemlist refuses a second one, so it may be sent
        "message never arrived": (W, W, W, W, N),
        "changed by a person": (P, D, D, N, N),
        "changed after the approval": (P, D, D, N, N),
        "opted out": (D, D, D, N, N),                       # and nobody is told of a lead that is not there
        "value not allowed": (N, D, D, N, N),
        "address twice": (N, N, N, N, N),
    },
    # The update of one lead ended the execution for all, so nobody got an owner, a task, a place in the campaign or a message.
    "stops": {
        "update arrived": (W, D, D, D, D),
        "update refused": (D, D, D, D, D),
        "update arrived, answer lost": (W, D, D, D, D),
        "update never arrived": (D, D, D, D, D),
        "changed by a person": (P, D, D, N, N),
        "changed after the approval": (P, D, D, N, N),
        "opted out": (D, D, D, N, N),
        "value not allowed": (N, D, D, N, N),
        "address twice": (N, N, N, N, N),
    },
}


class Services:
    def __init__(self, at: str):
        self.base = {k: f"{at}/{k}" if at else v for k, v in SERVICES.items()}
        self.keys = {k: os.environ[v].strip() for k, v in (("hubspot", "HUBSPOT_ACCESS_TOKEN"), ("slack", "SLACK_BOT_TOKEN"), ("lemlist", "LEMLIST_API_KEY"))}
        self.real, self.calls = not at, collections.Counter()

    def ask(self, service: str, method: str, path: str, none: bool = False, **kw: Any) -> Any:
        how = {"auth": ("", self.keys[service])} if service == "lemlist" else {"headers": {"Authorization": f"Bearer {self.keys[service]}"}}
        for attempt in range(8):
            time.sleep({"hubspot": 0.12, "slack": 1.2, "lemlist": 0.12}[service] if self.real else 0)
            self.calls[service] += 1
            try:                                    # it only ever reads, so asking again is safe
                r = requests.request(method, self.base[service] + path, timeout=30, **how, **kw)
            except (requests.ConnectionError, requests.Timeout) as e:
                if attempt == 7:
                    raise SystemExit(f"{service} did not answer ({type(e).__name__}), so nothing can be said") from None
                time.sleep(1 + attempt)
                continue
            if r.status_code != 429 and r.status_code < 500:
                break
            time.sleep(min(60, int(r.headers.get("Retry-After") or 2 + attempt)))
        if none and r.status_code == 404:
            return None
        if r.status_code >= 300 or service == "slack" and not r.json().get("ok"):
            raise SystemExit(f"{service} answered {method} {re.sub(r'[^/]+@[^/]+', '*', path)} with HTTP {r.status_code}, so nothing can be said")
        return r.json()


def people_see(text: str) -> str:
    return html.unescape(re.sub(r"<([^<>|]+)(?:\|([^<>]*))?>", lambda m: m[2] or m[1].removeprefix("mailto:"), text))


def in_hubspot(s: Services, m: dict, lead: dict) -> dict:
    fields = ["email", "jobtitle", "company", "hubspot_owner_id"]
    c = s.ask("hubspot", "GET", f"/crm/v3/objects/contacts/{lead['contact']}", params={"properties": ",".join(fields), "propertiesWithHistory": "jobtitle,company,hubspot_owner_id"})
    same = s.ask("hubspot", "POST", "/crm/v3/objects/contacts/search", json={
        "filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": lead["email"]}]}], "properties": ["email"], "limit": 10})
    ids = [str(x["toObjectId"]) for x in s.ask("hubspot", "GET", f"/crm/v4/objects/contacts/{lead['contact']}/associations/tasks", params={"limit": 500})["results"]]
    tasks = s.ask("hubspot", "POST", "/crm/v3/objects/tasks/batch/read", json={
        "inputs": [{"id": i} for i in ids], "properties": ["hs_task_subject", "hs_task_body", "hubspot_owner_id"]})["results"] if ids else []
    p, past = c["properties"], c["propertiesWithHistory"]
    return {"email": (p.get("email") or "").lower(), "title": p.get("jobtitle") or None, "company": p.get("company") or None, "owner": p.get("hubspot_owner_id") or None,
            "contacts": same["total"], "tasks": [t["properties"] for t in tasks],
            # HubSpot keeps every value a field was set to: one that was written twice with another value shows here
            "times set": {k: len([v for v in past.get(k) or [] if v.get("value")]) for k in ("jobtitle", "company", "hubspot_owner_id")}}


def in_lemlist(s: Services, m: dict, email: str) -> list[dict]:
    return s.ask("lemlist", "GET", f"/api/leads/{quote(email, safe='')}", none=True, params={"version": "v2"}) or []


def in_slack(s: Services, m: dict) -> list[dict]:
    out, cursor = [], ""
    while True:
        j = s.ask("slack", "GET", "/api/conversations.history", params={"channel": m["channel"], "oldest": m["since"], "limit": 200, "include_all_metadata": "true", **({"cursor": cursor} if cursor else {})})
        out += j["messages"]
        cursor = (j.get("response_metadata") or {}).get("next_cursor") or ""
        if not cursor:
            return out


def look(m: dict, lead: dict, hub: dict, leads: list[dict], messages: list[dict]) -> dict[str, Any]:
    """Who made what, as the services show it. Anything that fits nobody is called by what it is."""
    fields = (hub["title"], hub["company"])
    ours = [bool((x.get("variables") or {}).get("dexraflowRecovery")) for x in leads]
    marked = [(x.get("metadata") or {}).get("event_type") == "dexraflow_recovery" for x in messages]
    by_us = ["Dexraflow recovery " in (t.get("hs_task_body") or "") for t in hub["tasks"]]
    good = {"tasks": all(t["hs_task_subject"] == m["subject"] and t["hubspot_owner_id"] == m["owner"] for t in hub["tasks"]),
            "leads": all(x["campaign"]["id"] == m["campaign"] and x["variables"].get("region") == lead["region"] for x in leads),
            "messages": all(people_see(x["text"]).startswith(f"{m['text']}\nLead: {lead['email']}\nRegion: {lead['region']}" if d else f"{m['text']}: {lead['email']}") for x, d in zip(messages, marked))}

    def one(n: int, by: list[bool], right: bool) -> str:
        return NOBODY if not n else f"{n} times" if n > 1 else "wrong content" if not right else DEXRAFLOW if by[0] else WORKFLOW
    return {"fields": NOBODY if fields == (None, None) else "right" if fields == (lead["title"], m["company"]) else "person" if fields[0] == m["by hand"] and not fields[1] else "wrong content",
            "owner": NOBODY if not hub["owner"] else "right" if hub["owner"] == m["owner"] else "wrong content",
            "task": one(len(by_us), by_us, good["tasks"]), "lead": one(len(ours), ours, good["leads"]), "message": one(len(marked), marked, good["messages"])}


def expected(shape: str, lead: dict, stopped: dict) -> dict[str, str]:
    fields, owner, task, there, message = SHOULD[shape][lead["kind"]]
    want = {"fields": {W: "right", D: "right"}.get(fields, fields), "owner": "right" if owner in (W, D) else owner, "task": task, "lead": there, "message": message}
    # Killed just before a request left, Dexraflow cannot know that it did not. So it never sends a task, a lead or a message
    # again by itself, and what comes after it waits for a person.
    after = ("task", "lead", "message")
    if stopped and stopped["when"] == "before" and stopped["kind"] in after:
        want |= dict.fromkeys(after[after.index(stopped["kind"]):], NOBODY)
    return want


def check(m: dict, at: str = "") -> dict:
    s, wrong, seen, counted = Services(at), [], [], collections.Counter()
    everything = in_slack(s, m)
    here = {lead["email"]: [x for x in everything if lead["email"] in json.dumps(x).lower() and x.get("subtype") != "tombstone"] for lead in m["leads"]}
    done: dict[str, dict] = {}
    for lead in m["leads"]:
        n, stopped = lead["lead"], m["stopped"].get(str(lead["lead"]), {})
        if lead["email"] not in done:
            hub = in_hubspot(s, m, lead)
            done[lead["email"]] = {"hub": hub, "leads": in_lemlist(s, m, lead["email"]), **{"got": None}}
            done[lead["email"]]["got"] = look(m, lead, hub, done[lead["email"]]["leads"], here[lead["email"]])
            counted.update(tasks=len(hub["tasks"]), leads=len(done[lead["email"]]["leads"]), messages=len(here[lead["email"]]), contacts=1)
        hub, got, want = done[lead["email"]]["hub"], done[lead["email"]]["got"], expected(m["shape"], lead, stopped)
        problems = [f"{k}: {got[k]}, and it should be {want[k]}" for k in want if got[k] != want[k]]
        if hub["email"] != lead["email"] or hub["contacts"] != 1:
            problems.append(f"{hub['contacts']} contacts with this address")
        most = {"jobtitle": 2 if got["fields"] == "person" else 1, "company": 1, "hubspot_owner_id": 1}
        problems += [f"{k} was set {v} times" for k, v in hub["times set"].items() if v > most[k]]
        # What Dexraflow says in the end, against what is there
        whole = got["fields"] == got["owner"] == "right" and NOBODY not in (got["task"], got["lead"], got["message"])
        said = m["said"].get(str(n))
        if said == "complete" and not whole:
            problems.append("Dexraflow calls it complete, and something is missing")
        if said is None:
            problems.append("Dexraflow says nothing about this lead")
        elif whole and said != "complete":
            problems.append(f"everything is there, and Dexraflow calls it {said}")
        seen.append({"number": n, "kind": lead["kind"], **got, "Dexraflow says": said, **({"killed at": f"{stopped['kind']}, {stopped['when']} the answer" if stopped["when"] == "after" else f"{stopped['kind']}, before it was sent"} if stopped else {})})
        if problems:
            wrong.append({"number": n, "kind": lead["kind"], "problems": problems})
    strangers = [x for x in everything if f"dxlab-{m['run']}-" in json.dumps(x).lower() and not any(x in v for v in here.values())]
    return {"leads": len(m["leads"]), "as expected": len(m["leads"]) - len(wrong), "wrong": wrong, "messages that belong to no lead": len(strangers), "there": dict(counted),
            "made twice": sum(isinstance(v, str) and v.endswith(" times") for x in seen for v in x.values()), "requests of this check": dict(s.calls), "seen": seen}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("manifest", type=Path)
    p.add_argument("--simulated", default="", help="the address of the lab's stand-ins, given by the lab itself")
    p.add_argument("--out", type=Path)
    a = p.parse_args()
    got = check(json.loads(a.manifest.read_text(encoding="utf-8")), a.simulated)
    if a.out:
        a.out.write_text(json.dumps(got, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in got.items() if k != "seen"}, indent=1))
    return 1 if got["wrong"] or got["messages that belong to no lead"] else 0


if __name__ == "__main__":
    sys.exit(main())
