"""A competent recovery script of the kind an engineer writes for one workflow.

It is meant to be good, not a straw man: it reads HubSpot first, compares, respects values that
someone changed after the workflow ran, checks for the task before creating one, retries rate
limits, never blindly repeats a create, and reads its writes back. It is hard-wired to one
workflow and has no approvals or stored state.
"""
import time

ROUTES = {"emea": "101", "amer": "102"}
TASK = "Follow up with the new lead"
API = "https://api.hubapi.com"


class Failed(Exception):
    pass


def call(session, method, url, sleep=time.sleep, **kw):
    for attempt in range(4):
        r = session.request(method, url, timeout=30, **kw)
        if r.status_code != 429:
            break
        sleep(float(r.headers.get("Retry-After", 2 ** attempt)))
    if r.status_code >= 400:
        raise Failed(f"HTTP {r.status_code}")
    return r.json()


def output(execution, node):
    runs = execution["data"]["resultData"]["runData"].get(node)
    if not runs or runs[-1]["executionStatus"] != "success":
        raise Failed(f"no output of {node}")
    items = runs[-1]["data"]["main"][0]
    if len(items) != 1:
        raise Failed("more than one item")
    return items[0]["json"]


def contact_state(session, cid, sleep):
    names = "lead_score,qualification_status,hubspot_owner_id"
    row = call(session, "GET", f"{API}/crm/v3/objects/contacts/{cid}", sleep, params={"properties": names, "propertiesWithHistory": names})
    changed = {k: max((h["timestamp"] for h in v), default="") for k, v in row["propertiesWithHistory"].items()}
    return row["properties"], changed


def has_task(session, cid, sleep):
    links = call(session, "GET", f"{API}/crm/v4/objects/contacts/{cid}/associations/tasks", sleep)["results"]
    if not links:
        return False
    body = {"inputs": [{"id": str(x["toObjectId"])} for x in links], "properties": ["hs_task_subject"]}
    rows = call(session, "POST", f"{API}/crm/v3/objects/tasks/batch/read", sleep, json=body)["results"]
    return any(t["properties"]["hs_task_subject"] == TASK for t in rows)


def recover(n8n, hubspot, execution_id, sleep=time.sleep):
    execution = call(n8n, "GET", f"https://n8n.example.com/api/v1/executions/{execution_id}", sleep, params={"includeData": "true"})
    lead, cid = output(execution, "Score lead"), str(output(execution, "Create contact")["id"])
    want = {"lead_score": str(lead["qualification_score"]), "qualification_status": lead["status"], "hubspot_owner_id": ROUTES[lead["region"]]}
    for _ in range(3):
        now, changed = contact_state(hubspot, cid, sleep)
        todo = {k: v for k, v in want.items() if now.get(k) != v and changed.get(k, "") < execution["startedAt"]}
        if now.get("hubspot_owner_id"):
            todo.pop("hubspot_owner_id", None)
        if not todo:
            break
        try:
            call(hubspot, "PATCH", f"{API}/crm/v3/objects/contacts/{cid}", sleep, json={"properties": todo})
        except OSError:
            pass                                          # lost answer: the next round reads before it writes
    else:
        raise Failed("the contact could not be corrected")
    for _ in range(3):
        if has_task(hubspot, cid, sleep):
            return
        owner = contact_state(hubspot, cid, sleep)[0].get("hubspot_owner_id")
        try:
            call(hubspot, "POST", f"{API}/crm/v3/objects/tasks", sleep, json={
                "properties": {"hs_task_subject": TASK, "hs_task_status": "NOT_STARTED", "hubspot_owner_id": owner},
                "associations": [{"to": {"id": cid}, "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 204}]}]})
        except OSError:
            pass
    if not has_task(hubspot, cid, sleep):
        raise Failed("the task could not be confirmed")
