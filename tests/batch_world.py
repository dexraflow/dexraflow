"""A made-up batch: one n8n execution about several leads, in the shape a real n8n 2.50.21 gives it."""
import re
from datetime import timedelta

from recovery_world import ERROR_429, T0, World

from dexraflow.recovery.batch import Batches

STEPS = ["Create contact", "Update qualification", "Assign owner", "Create follow-up task"]
NODES = ["Webhook", "Split leads", "Score lead", *STEPS]
REFUSED = ERROR_429["!error"]
TYPES = {"Webhook": "webhook", "Split leads": "splitOut", "Score lead": "set"}


def lead(i, **more):
    return {"email": f"lead{i}@example.com", "region": "emea", "qualification_score": 50 + i % 50, "status": "qualified", **more}


def contact(i, lead):
    """The contact of a lead is that of its address, whatever its place in the batch."""
    n = re.match(r"lead(\d+)@", (lead.get("email") or "").casefold())
    return str(1000 + int(n[1] if n else i))


class BatchWorld(World):
    def __init__(self, tmp_path, example="full-handoff.yaml", size=50):
        super().__init__(tmp_path, example)
        self.edit("max_batch_size: 1", f"max_batch_size: {size}")
        self.edit("lead: Webhook", "lead: Split leads")
        del self.hubspot.contacts["555"]
        self.said = []

    def batch(self, n=4, eid="7001", fails=(2,), at="Update qualification", error=REFUSED, goes_on=False, wrote=None, leads=None, started=T0, **more):
        """`n` leads. The step `at` fails for those in `fails` (from 1). Without `goes_on` n8n stops there and names only
        the first of them, and the requests of all others were sent all the same: `wrote` says which of those worked."""
        leads = leads or [lead(i) for i in range(1, n + 1)]
        wrote = [i for i in range(1, len(leads) + 1) if i not in fails] if wrote is None else wrote
        for i, x in enumerate(leads, 1):
            if contact(i, x) not in self.hubspot.contacts and x.get("email"):
                self.hubspot.add_contact(contact(i, x), started + timedelta(seconds=3), email=x["email"])
        data, items = {}, []

        def run(k, name, out, source, **row):
            data[name] = [{"startTime": int((started + timedelta(seconds=k)).timestamp() * 1000), "executionTime": 400, "executionIndex": k, "executionStatus": "success",
                           "source": [{"previousNode": source}] if source else [], **({"data": {"main": [out]}} if out is not None else {}), **row}]
        run(0, "Webhook", [{"json": {"body": {"leads": leads}}, "pairedItem": {"item": 0}}], None)
        run(1, "Split leads", [{"json": x, "pairedItem": {"item": 0}} for x in leads], "Webhook")
        run(2, "Score lead", [{"json": x, "pairedItem": {"item": i}} for i, x in enumerate(leads)], "Split leads")
        before = "Score lead"
        for k, step in enumerate(STEPS, 3):
            failed = step == at and fails
            items = [{"json": {"error": error} if failed and i in fails else {"id": contact(i, x)}, "pairedItem": {"item": i - 1}} for i, x in enumerate(leads, 1)]
            if failed and not goes_on:
                run(k, step, None, before, executionStatus="error", error={**error, "context": {"itemIndex": fails[0] - 1}})
                break
            run(k, step, items, before)
            before = step
        for i, x in enumerate(leads, 1):                       # every step that ran worked, but `at` only for those in `wrote`
            self.write(i, x, [s for s in STEPS[1:] if s in data and (s != at or not fails or i in wrote)])
        e = {"id": eid, "workflowId": "lead_qualification", "status": "success" if goes_on else "error", "finished": goes_on, "mode": "webhook", "retryOf": None, "retrySuccessId": None,
             "startedAt": started.isoformat(), "stoppedAt": (started + timedelta(seconds=8)).isoformat(), "workflowVersionId": "v1",
             "workflowData": {"id": "lead_qualification", "name": "Lead qualification",
                              "nodes": [{"name": x, "type": f"n8n-nodes-base.{TYPES.get(x, 'httpRequest')}", "typeVersion": 2, "parameters": {"method": "POST"}} for x in NODES],
                              "connections": {a: {"main": [[{"node": b, "type": "main", "index": 0}]]} for a, b in zip(NODES, NODES[1:])}},
             "data": {"resultData": {"runData": data}}, **more}
        self.n8n.executions[eid] = e
        return e

    def write(self, i, lead, steps):
        """What n8n's own requests did in HubSpot for this lead."""
        cid, at = contact(i, lead), T0 + timedelta(seconds=5)
        if cid not in self.hubspot.contacts:
            return
        if "Update qualification" in steps and lead.get("status"):
            self.hubspot.change(cid, "lead_score", str(lead["qualification_score"]), "INTEGRATION", at)
            self.hubspot.change(cid, "qualification_status", lead["status"], "INTEGRATION", at)
        if "Assign owner" in steps:
            self.hubspot.change(cid, "hubspot_owner_id", "101", "INTEGRATION", at)
        if "Create follow-up task" in steps:
            self.hubspot.add_task(cid, "Follow up with the new lead", at=at)

    def survey(self, eid="7001"):
        return self.engine(writes=False).survey(self.policy, eid)

    def batches(self, writes=True, ledger=None):
        return Batches(self.engine(writes, ledger))

    def proposed(self, eid="7001"):
        many = self.batches(writes=False)
        return many.propose(self.policy, many.engine.survey(self.policy, eid))[0]

    def approved_batch(self, eid="7001"):
        many, batch = self.batches(writes=False), self.proposed(eid)
        assert batch
        many.approve(batch["id"], "Sam Sample", many.code(batch)[0][:12])
        return batch

    def tasks_of(self, cid):
        return [t for t in self.hubspot.tasks.values() if t["contact"] == str(cid)]

    def whole(self, i):
        """Has this lead everything, once?"""
        cid = str(1000 + i)
        return (self.hubspot.value(cid, "lead_score"), self.hubspot.value(cid, "hubspot_owner_id"), len(self.tasks_of(cid))) == (str(50 + i % 50), "101", 1)


class Flow:
    """An execution of any workflow, step by step, for shapes that a straight line of steps does not have."""
    def __init__(self, *nodes, **settings):
        self.nodes, self.links, self.data, self.k = [], {}, {}, 0
        for name, kind in nodes:
            more = settings.get(name.replace(" ", "_").replace("-", "_"), {})
            self.nodes.append({"name": name, "type": f"n8n-nodes-base.{kind}", "typeVersion": 3, "parameters": {"method": "POST"} if kind == "httpRequest" else {}, **more})

    def link(self, *names, output=0):
        for a, b in zip(names, names[1:]):
            outs = self.links.setdefault(a, {"main": []})["main"]
            outs += [[] for _ in range(output + 1 - len(outs))]
            outs[output].append({"node": b, "type": "main", "index": 0})
        return self

    def ran(self, name, items, source=None, run=0, output=0, pairs=None, on=0, **row):
        """`items` were handed on over the output `on`, item i made from item i of `source`, or as `pairs` say."""
        out = None if items is None else [{"json": x, **({} if pairs == "none" else {"pairedItem": pairs[i] if pairs else {"item": i}})} for i, x in enumerate(items)]
        self.data.setdefault(name, []).append({
            "startTime": int((T0 + timedelta(seconds=self.k / 100)).timestamp() * 1000), "executionTime": 4, "executionIndex": self.k, "executionStatus": "success",
            "source": [{"previousNode": source, "previousNodeRun": run, "previousNodeOutput": output}] if source else [],
            **({} if out is None else {"data": {"main": [[] for _ in range(on)] + [out]}}), **row})
        self.k += 1
        return self

    def fails(self, name, source, item, run=0, output=0, error=REFUSED):
        return self.ran(name, None, source, run, output, executionStatus="error", error={**error, "context": {"itemIndex": item}})

    def raw(self, eid="7001", status="error"):
        return {"id": eid, "workflowId": "lead_qualification", "status": status, "finished": status == "success", "mode": "webhook", "retryOf": None, "retrySuccessId": None,
                "startedAt": T0.isoformat(), "stoppedAt": (T0 + timedelta(seconds=8)).isoformat(), "workflowVersionId": "v1",
                "workflowData": {"id": "lead_qualification", "name": "Lead qualification", "nodes": self.nodes, "connections": self.links}, "data": {"resultData": {"runData": self.data}}}

    def into(self, world, n=4):
        for i in range(1, n + 1):
            world.hubspot.add_contact(str(1000 + i), T0 + timedelta(seconds=3), email=f"lead{i}@example.com")
        world.n8n.executions["7001"] = self.raw()
        return world


def refused_in_front(world, status="error"):
    """Four leads. A step in front of the list refuses the third, which goes out over its error output. The others are
    complete. The policy has to say `lead: Score lead`."""
    four, good = [lead(i) for i in range(1, 5)], [0, 1, 3]
    steps = ("Create contact", "Update qualification", "Assign owner", "Create follow-up task")
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Enrich", "httpRequest"), ("Score lead", "set"), *((s, "httpRequest") for s in steps), Enrich={"onError": "continueErrorOutput"})
    f.link("Webhook", "Split leads", "Enrich", "Score lead", *steps)
    f.ran("Webhook", [{"body": {"leads": four}}]).ran("Split leads", four, "Webhook", pairs=[{"item": 0}] * 4).ran("Enrich", [four[i] for i in good], "Split leads", pairs=[{"item": i} for i in good])
    f.data["Enrich"][0]["data"]["main"].append([{"json": {**four[2], "error": REFUSED}, "pairedItem": {"item": 2}}])
    f.ran("Score lead", [four[i] for i in good], "Enrich").ran("Create contact", [{"id": str(1001 + i)} for i in good], "Score lead")
    for before, s in zip(steps, steps[1:]):
        f.ran(s, [{"id": str(1001 + i)} for i in good], before)
    f.into(world, 4)
    world.n8n.executions["7001"] = f.raw(status=status)
    for i in good:
        world.write(i + 1, four[i], list(steps[1:]))
    return world
