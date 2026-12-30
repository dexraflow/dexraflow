"""A small n8n for tests: it runs a graph item by item, with loops, branches and error outputs, and leaves the record that n8n would."""
from collections import deque
from datetime import timedelta
from typing import Any, Callable

from batch_world import REFUSED, BatchWorld, lead
from recovery_world import T0

NEW, UPDATE, OWNER, TASK_STEP = STEPS = ("Create contact", "Update qualification", "Assign owner", "Create follow-up task")
TASKS = {"method": "POST", "url": "https://api.hubapi.com/crm/v3/objects/tasks"}
ON, OUT = "continueRegularOutput", "continueErrorOutput"
REFUSES = object()


class Sim:
    """A step is given (number of the lead, item) and returns (output, item), several of these, None, or REFUSES, which stops the workflow."""

    def __init__(self) -> None:
        self.nodes, self.links, self.does, self.data = [], {}, {}, {}

    def node(self, name: str, kind: str, does: Callable | None = None, parameters: dict | None = None, **more: Any) -> "Sim":
        self.nodes.append({"name": name, "type": kind if "." in kind else f"n8n-nodes-base.{kind}", "typeVersion": 3, "parameters": parameters or {}, **more})
        self.does[name] = does or (lambda i, item: (0, item))
        return self

    def link(self, *names: str, out: int = 0) -> "Sim":
        for a, b in zip(names, names[1:]):
            ways = self.links.setdefault(a, {"main": []})["main"]
            ways += [[] for _ in range(out + 1 - len(ways))]
            ways[out].append({"node": b, "type": "main", "index": 0})
        return self

    def run(self, items: list, status: str = "success") -> dict:
        kinds, loops, clock = {n["name"]: n["type"].rpartition(".")[2] for n in self.nodes}, {}, 0
        queue = deque([("Webhook", items, None)])
        while queue and status == "success":
            assert clock < 500, "it never ends"
            name, given, source = queue.popleft()
            rows = self.data.setdefault(name, [])
            row = {"startTime": int((T0 + timedelta(milliseconds=10 * clock)).timestamp() * 1000), "executionTime": 4, "executionIndex": clock, "executionStatus": "success", "source": [source] if source else []}
            rows.append(row)
            clock, outs = clock + 1, {}
            if kinds[name] == "splitInBatches":
                if name not in loops:
                    loops[name] = [(i, j, {"item": k, "sourceOverwrite": {"previousNode": source["previousNode"]}}) for k, (i, j) in enumerate(given)], []
                else:
                    loops[name][1].extend((i, j, {"item": k, "sourceOverwrite": source}) for k, (i, j) in enumerate(given))
                left, done = loops[name]
                outs = {1: [left.pop(0)]} if left else {0: done}
            else:
                for k, (i, item) in enumerate(given):
                    said = self.does[name](i, item)
                    if said is REFUSES:
                        row.update(executionStatus="error", error={**REFUSED, "context": {"itemIndex": k}})
                        status = "error"
                        break
                    for n, (o, x) in enumerate([] if said is None else said if isinstance(said, list) else [said]):
                        outs.setdefault(o, []).append((n + 1 if kinds[name] == "splitOut" else i, x, {"item": k}))
            if status != "success":
                break
            ways = self.links.get(name, {"main": []})["main"]
            row["data"] = {"main": [[{"json": x, "pairedItem": p} for _, x, p in outs.get(o, [])] for o in range(max(len(ways), 1, *(o + 1 for o in outs)))]}
            queue.extendleft(reversed([(x["node"], [(i, j) for i, j, _ in outs[o]], {"previousNode": name, "previousNodeOutput": o, "previousNodeRun": len(rows) - 1})
                                       for o, nexts in enumerate(ways) if outs.get(o) for x in nexts]))
        return {"id": "7001", "workflowId": "lead_qualification", "status": status, "finished": status == "success", "mode": "webhook", "retryOf": None, "retrySuccessId": None,
                "startedAt": T0.isoformat(), "stoppedAt": (T0 + timedelta(seconds=8)).isoformat(), "workflowVersionId": "v1",
                "workflowData": {"id": "lead_qualification", "name": "Lead qualification", "nodes": self.nodes, "connections": self.links}, "data": {"resultData": {"runData": self.data}}}


def qualification(tmp_path, build: Callable[[Sim], Any], on: str = OUT, bad: tuple = (2,), several: bool = True, fallback: dict = TASKS) -> BatchWorld:
    """Contact, update, owner and task for two leads, or for one with a policy for one. HubSpot refuses the task of the leads in `bad`.
    `build` links the steps, `Failed?` and `Fallback`, which makes a task in other words."""
    w, s, n = BatchWorld(tmp_path), Sim(), 2 if several else 1
    w.edit("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    for i in range(1, n + 1):
        w.hubspot.add_contact(str(1000 + i), T0 + timedelta(seconds=3), email=f"lead{i}@example.com")

    def step(name: str) -> Callable:
        def does(i: int, item: dict) -> Any:
            if name == TASK_STEP and i in bad:
                return (1 if on == OUT else 0, {"error": REFUSED}) if on else REFUSES
            w.write(i, lead(i), [name])
            return 0, {"id": str(1000 + i)}
        return does

    def other(i: int, item: dict) -> Any:
        w.hubspot.add_task(str(1000 + i), "Call this new lead today", at=T0 + timedelta(seconds=5))
        return 0, {"id": f"9{i}"}
    s.node("Webhook", "webhook")
    if several:
        s.node("Split leads", "splitOut", lambda i, item: [(0, x) for x in item["leads"]]).node("Score lead", "set").link("Webhook", "Split leads", "Score lead")
    else:
        w.edit("max_batch_size: 50", "max_batch_size: 1")
        w.edit("lead: Split leads", "lead: Webhook")
        s.node("Score lead", "set").link("Webhook", "Score lead")
    for name in STEPS:
        s.node(name, "httpRequest", step(name), TASKS if name == TASK_STEP else {"method": "POST", "url": "https://api.hubapi.com/crm/v3/objects/contacts"}, **({"onError": on} if name == TASK_STEP and on else {}))
    s.node("Fallback", "httpRequest", other, fallback).node("Failed?", "if", lambda i, item: (0 if item.get("error") else 1, item))
    build(s)
    w.n8n.executions["7001"] = s.run([(0, {"leads": [lead(i) for i in range(1, n + 1)]})] if several else [(1, lead(1))])
    return w
