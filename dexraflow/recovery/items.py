"""One lead's part of an n8n execution that handled several.

`split` gives each lead its own `Execution`, made from n8n's record with everything about the other
leads taken out, so the rest of the engine looks at one lead at a time. Seen on a real n8n 2.50.21
on 2026-12-30 (docs/recovery/validation.md), and handled here:
  - when one lead's request fails, the HTTP Request node has usually sent those of the others too, and
    keeps no answer of any. n8n names one failed lead. Of the others it is not known what happened
  - n8n's own nodes say which item came from which. After a Code node that changes the order, those
    links point to the wrong lead, and after one that drops items there are none

So a link is followed only through n8n's own nodes. Behind any other the item has to name its lead: it
holds the address of exactly one. What cannot be placed is not known, never "did not happen".
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Iterator

from .classify import answers, may_have_added
from .model import FAILED, UNKNOWN, Execution, Step, at_path, digest
from .n8n import _error, _kind, _links, normalize

# These say for each item which one it came from: read in n8n's source, and the first two rows seen on a real n8n.
_TELLS = ("set", "if", "switch", "filter", "httpRequest", "splitOut", "splitInBatches", "noOp", "wait", "sort", "limit", "removeDuplicates",
          "dateTime", "crypto", "renameKeys", "aggregate",
          "hubspot", "slack", "lemlist", "salesforce", "pipedrive", "emailSend", "respondToWebhook")
At = tuple[str, int, int, int]                  # node, run, output, item


@dataclass
class Split:
    leads: list[Execution] = field(default_factory=list)         # one for each lead that can be told from all others
    unclear: list[tuple[int, str]] = field(default_factory=list)  # (position, why) of those that cannot
    size: int = 0                                                 # how many items the step handed on
    problem: str = ""                                             # why it cannot be taken apart at all


def address_of(value: Any) -> str:
    """An email address, for comparing. "" when it is none."""
    text = str(value).strip().casefold() if isinstance(value, str) else ""
    name, _, domain = text.partition("@")
    return text if name and "." in domain and "@" not in domain and not any(x.isspace() for x in text) else ""


def addresses(execution: Execution, step: str, path: tuple[str, ...]) -> list[str] | None:
    """The addresses of all leads of an execution. None when that is not known for every one."""
    s = execution.steps.get(step)
    if not s or s.state != "EXECUTION_REPORTED_SUCCESS" or s.runs != 1 or not execution.readable or step in execution.looped or step not in execution.known_steps or not s.items or step in execution.cut:
        return None
    found = [address_of(at_path(i, path)) for i in s.items]
    return found if all(found) else None


def may_be_one(step: Step, campaign: str, email: str) -> bool:
    """A step that was given several leads failed. Can it have added this one? No, when n8n kept a result for each item, and each is a clear refusal or somebody else's."""
    if step.runs != 1 or not any(x.get("error") for x in step.items):
        return True
    return any(may_have_added(replace(step, items=[x], error=_error(x["error"]))) if x.get("error")
               else x.get("campaignId") in (None, campaign) and str(x.get("email") or "").strip().casefold() in ("", email) for x in answers(step.items, True))


def _strings(value: Any, depth: int = 0) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)) and depth < 12:
        for v in value.values() if isinstance(value, dict) else value:
            yield from _strings(v, depth + 1)


def _outputs(run: dict) -> list[list]:
    data = run.get("data")
    main = data.get("main") if isinstance(data, dict) else None
    return [o or [] for o in main] if isinstance(main, list) else []


def _failed(run: dict) -> Any:
    return run.get("error") or run.get("redactedError") or (run.get("executionStatus") in ("error", "crashed"))


class _Splitter:
    def __init__(self, raw: dict, root: str, path: tuple[str, ...]):
        self.raw, self.root, self.path = raw, root, path
        workflow = raw["workflowData"]
        self.runs: dict[str, list[dict]] = {str(k): list(v) for k, v in raw["data"]["resultData"]["runData"].items() if v}
        self.nodes = {str(n.get("name")): n for n in workflow.get("nodes") or [] if isinstance(n, dict)}
        self.feeds: dict[str, set[str]] = {}
        for a, outs in _links(workflow).items():
            for b in (b for out in outs for b in out):
                self.feeds.setdefault(b, set()).add(a)
        self.first: list[At] = [(root, r, o, i) for r, run in enumerate(self.runs[root]) for o, out in enumerate(_outputs(run)) for i in range(len(out))]
        self.position = {at: n for n, at in enumerate(self.first)}
        self.known: dict[str, set[int]] = {}
        self.alone: dict[tuple[str, int], bool] = {}
        self.who: dict[At, Any] = {}             # the leads an item is about. None: not known. Empty: it comes from before the leads were told apart

    def item(self, at: At) -> dict | None:
        node, r, o, i = at
        rows = self.runs.get(node) or []
        outs = _outputs(rows[r]) if 0 <= r < len(rows) else []
        return outs[o][i] if 0 <= o < len(outs) and 0 <= i < len(outs[o]) and isinstance(outs[o][i], dict) else None

    def tells(self, node: str) -> bool:
        n = self.nodes.get(node, {})
        return _kind(n) in _TELLS and not n.get("disabled")

    def only(self, at: At) -> At | None:
        """The item this one was made from, when its run was given no other. A loop's own output is of an earlier round."""
        sources = [s for s in self.runs[at[0]][at[1]].get("source") or [] if isinstance(s, dict) and s.get("previousNode")]
        if len(sources) != 1 or _kind(self.nodes.get(at[0], {})) == "splitInBatches":
            return None
        up = (str(sources[0]["previousNode"]), int(sources[0].get("previousNodeRun") or 0), int(sources[0].get("previousNodeOutput") or 0))
        rows = self.runs.get(up[0]) or []
        outs = _outputs(rows[up[1]]) if 0 <= up[1] < len(rows) else []
        return (*up, 0) if up[2] < len(outs) and len(outs[up[2]]) == 1 and isinstance(outs[up[2]][0], dict) else None

    def parents(self, at: At) -> list[At] | None:
        """The items this one was made from, as n8n says. None when it does not say, [] for the first node."""
        node, r, _, _ = at
        run = self.runs[node][r]
        sources = [s for s in run.get("source") or [] if isinstance(s, dict) and s.get("previousNode")]
        if not sources:
            return None if self.feeds.get(node) else []
        only = self.only(at)
        if only is not None:
            return [only]
        pair = (self.item(at) or {}).get("pairedItem")
        out: list[At] = []
        for p in pair if isinstance(pair, list) else [pair]:
            p = {"item": p} if isinstance(p, int) and not isinstance(p, bool) else p
            if not isinstance(p, dict) or not isinstance(p.get("item"), int):
                return None
            source, n = p.get("sourceOverwrite"), p.get("input") or 0
            if not isinstance(source, dict):
                source = (run.get("source") or [])[n] if isinstance(n, int) and 0 <= n < len(run["source"]) else None
            if not isinstance(source, dict) or not source.get("previousNode"):
                return None
            up = (str(source["previousNode"]), int(source.get("previousNodeRun") or 0), int(source.get("previousNodeOutput") or 0), p["item"])
            if self.item(up) is None:
                return None
            out.append(up)
        return out or None

    def one(self, node: str, r: int) -> bool:
        """Has nothing on the way to the end of this run had more than one item?"""
        if (node, r) not in self.alone:
            self.alone[node, r] = self._one(node, r)
        return self.alone[node, r]

    def _one(self, node: str, r: int) -> bool:
        queue, seen = [(node, r)], set()
        while queue:
            at = queue.pop()
            if at in seen:
                continue
            seen.add(at)
            rows = self.runs.get(at[0]) or []
            if not 0 <= at[1] < len(rows) or sum(map(len, _outputs(rows[at[1]]))) > 1:
                return False
            queue += [(str(s["previousNode"]), int(s.get("previousNodeRun") or 0)) for s in rows[at[1]].get("source") or [] if isinstance(s, dict) and s.get("previousNode")]
        return True

    def named(self, at: At) -> set[int]:
        """The leads whose address is in this item, as a whole value."""
        found: set[int] = set()
        for s in _strings((self.item(at) or {}).get("json")):
            if "@" in s:
                found |= self.known.get(address_of(s), set())
        return found

    def own(self, at: At) -> set[int]:
        """The lead whose address is where a lead's own address stands. Under any other name it can be that of a referrer or a manager."""
        json = (self.item(at) or {}).get("json")
        said = {address_of(at_path(json, p)) for p in (self.path, self.path[-1:], ("properties", "email"))} - {""}
        return set().union(*(self.known.get(a, set()) for a in said)) if len(said) == 1 else set()

    def place(self, start: At) -> Any:
        """Which leads an item is about. Without recursion: a long loop makes a long chain."""
        stack = [start]
        while stack:
            at = stack[-1]
            if at in self.who:
                stack.pop()
                continue
            if at in self.position:
                self.who[at] = frozenset((self.position[at],))
                continue
            up = self.parents(at)
            todo = [p for p in up or [] if p not in self.who]
            if todo and not set(todo) & set(stack):
                stack += todo
                continue
            before = [self.who.get(p) for p in up or []]
            linked = None if up is None or None in before else frozenset().union(*before)
            if linked is not None and not linked:
                self.who[at] = linked if self.one(at[0], at[1]) else None     # from before the leads were told apart. One of several is somebody's
                continue
            named = self.named(at)
            if linked is not None and (self.tells(at[0]) or self.only(at) is not None):
                self.who[at] = None if named and not named & linked else linked       # it names another lead only: something is wrong
            else:
                own = self.own(at)
                self.who[at] = frozenset(own) if len(own) == 1 and named == own else None
        return self.who[start]

    def ancestors(self, at: At) -> set[At] | None:
        out, queue = set(), [at]
        while queue:
            here = queue.pop()
            up = self.parents(here)
            if up is None or up and not self.tells(here[0]) and self.only(here) is None and sum(map(len, _outputs(self.runs[up[0][0]][up[0][1]]))) > 1:
                return None
            for p in up:
                if p not in out:
                    out.add(p)
                    queue.append(p)
        return out

    def given(self, name: str, run: dict) -> tuple[list[Any], bool]:
        """(whom each item a run was given is about, whether all of them are known)."""
        out, sure = [], True
        sources = [s for s in run.get("source") or [] if isinstance(s, dict) and s.get("previousNode")]
        if not sources:                              # after a crash n8n does not name it, but there is one way in
            into = [(a, i) for a, outs in _links(self.raw["workflowData"]).items() for i, nexts in enumerate(outs) for b in nexts if b == name]
            took = {int(s.get("previousNodeRun") or 0) for other in self.runs.get(name) or [] for s in other.get("source") or [] if isinstance(s, dict) and s.get("previousNode")}
            left = [r for a, i in into for r, before in enumerate(self.runs.get(a) or []) if r not in took and any(_outputs(before)[i:i + 1])]
            if len(into) == 1 and len(left) == 1:
                sources = [{"previousNode": into[0][0], "previousNodeOutput": into[0][1], "previousNodeRun": left[0]}]
        for s in sources:
            node, r, o = str(s["previousNode"]), int(s.get("previousNodeRun") or 0), int(s.get("previousNodeOutput") or 0)
            rows = self.runs.get(node) or []
            outs = _outputs(rows[r]) if 0 <= r < len(rows) else []
            if o >= len(outs):
                sure = False
                continue
            out += [self.place((node, r, o, i)) for i in range(len(outs[o]))]
        return out, sure and bool(sources) and None not in out

    def after(self, start: str = "") -> set[str]:
        """The root, and the steps the leads can have reached from it."""
        nexts: dict[str, set[str]] = {}
        for b, before in self.feeds.items():
            for a in before:
                nexts.setdefault(a, set()).add(b)
        seen, queue = {start or self.root}, [start or self.root]
        while queue:
            for b in nexts.get(queue.pop(), ()):
                if b not in seen:
                    seen.add(b)
                    queue.append(b)
        return seen

    def behind(self, start: set[str], known: set[str]) -> set[str]:
        """The steps in `start` and after them, up to those where it is known that the lead got there."""
        out, queue = set(), list(start)
        while queue:
            node = queue.pop()
            if node not in out and node not in known:
                out.add(node)
                queue += [b for b, before in self.feeds.items() if node in before]
        return out


def _blamed(run: dict, given: list[Any], tells: bool) -> Any:
    """The lead that n8n names for a failed run, or None."""
    if len(given) == 1:
        return given[0]
    if not tells:
        return None
    error = run.get("error")
    context = error.get("context") if isinstance(error, dict) else None
    i = context.get("itemIndex") if isinstance(context, dict) else None
    # The place in what the run was given. With several inputs it would not say which one is meant.
    return given[i] if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(given) and len(run.get("source") or []) == 1 else None


def split(execution: Execution, step: str, path: tuple[str, ...]) -> Split:
    """The execution as each of its leads saw it. `step` is the one that hands on one item for each
    lead, and `path` where the lead's address is in it."""
    raw, s = execution.raw, execution.steps.get(step)
    if not execution.readable or not raw or not s:
        return Split(problem=execution.why_unreadable or f"the step {step!r}, which lists the leads, did not run")
    if s.state != "EXECUTION_REPORTED_SUCCESS":
        return Split(problem=f"the step {step!r}, which lists the leads, did not finish")
    if len(s.items) <= 1 and step not in execution.cut:
        return Split(size=len(s.items))
    if s.runs != 1 or step in execution.looped:
        return Split(size=len(s.items), problem=f"the step {step!r} is in a loop, so leads that did not get there would be missing. Point `subject.correlation` at the step before the loop")
    if step in execution.cut:
        return Split(size=len(s.items), problem=f"it stopped before all leads got to the step {step!r}, so some would be missing. Point `subject.correlation` at an earlier step")
    try:
        return _split(execution, _Splitter(raw, step, path), path)
    except (TypeError, ValueError, AttributeError, KeyError, IndexError, OverflowError):
        return Split(size=len(s.items), problem="n8n's record of what belongs to which lead is not in a shape that is known")


def _split(execution: Execution, x: _Splitter, path: tuple[str, ...]) -> Split:
    out = Split(size=len(x.first))
    said = [address_of(at_path((x.item(at) or {}).get("json"), path)) for at in x.first]
    for n, a in enumerate(said):
        if a:
            x.known.setdefault(a, set()).add(n)
    after = x.after()
    rows: dict[str, dict[int, list[dict]]] = {}                  # step -> lead -> its runs. What is not known counts for every lead
    everyone = range(len(x.first))
    unsure: set[str] = set()                                     # steps that were given items of which it is not known whose they are
    doubt: dict[int, set[str]] = {}                              # lead -> steps that n8n does not say it ever got to
    seen: dict[int, set[str]] = {}                               # lead -> steps where one of its items was
    for node in after:
        loop = _kind(x.nodes.get(node, {})) == "splitInBatches"
        for r, run in enumerate(x.runs.get(node) or []):
            outs, failed = _outputs(run), _failed(run)
            whom = [[x.place((node, r, o, i)) for i in range(len(items))] for o, items in enumerate(outs)]
            lost = any(w is None or len(w) > 1 for o in whom for w in o)
            given, sure = ([], True) if node == x.root else x.given(node, run)
            unsure |= set() if sure else {node}
            blamed = _blamed(run, given, x.tells(node)) if failed else None
            here = {n for w in given if w for n in w} if sure else set(everyone)
            here |= {n for o in whom for w in o if w for n in w} | (set(everyone) if not all(given) and any(w is None for o in whom for w in o) else set())     # it is about no lead that it was not given
            for n in here:
                there = any(w and n in w for w in (*given, *(w for o in whom for w in o)))
                if there or not sure:
                    (seen if there else doubt).setdefault(n, set()).add(node)
                mine = [[it for it, w in zip(items, ws) if w == {n}] for items, ws in zip(outs, whom)]
                if loop and sure and not (failed or lost or any(mine)):
                    continue                                     # it holds this lead for a later round
                source = [{k: v for k, v in src.items() if k != "previousNodeRun"} if isinstance(src, dict) else src for src in run.get("source") or []]
                row = {**{k: v for k, v in run.items() if k not in ("data", "error", "redactedError")}, "source": source}
                if failed and (blamed != {n} or not sure or sum(n in w for w in given) > 1):
                    row["executionStatus"] = "unknown"           # it failed at another lead, or n8n does not say at which, or another request was, or may be, this lead's too
                else:
                    row.update({k: run[k] for k in ("error", "redactedError") if k in run})
                    if not failed and not any(mine) and (lost or not sure or x.nodes.get(node, {}).get("executeOnce")):
                        row["executionStatus"] = "unknown"
                if any(mine) or outs and row.get("executionStatus") != "unknown" and not failed:
                    row["data"] = {"main": mine}
                rows.setdefault(node, {}).setdefault(n, []).append(row)
    for node, by in rows.items():
        if _kind(x.nodes.get(node, {})) == "splitInBatches":       # its rounds and its end are one step for a lead
            for n, runs in by.items():
                by[n] = [_merged(runs)]
    shared = {node: runs for node, runs in x.runs.items() if node not in after}
    many = {node for node, runs in shared.items() if len(runs) > 1 or not x.one(node, 0)}
    data = x.raw["data"]
    once = {b for name, node in x.nodes.items() if name in after and name != x.root and not node.get("disabled")
            and (node.get("executeOnce") or _kind(node) in ("aggregate", "summarize")) for b in x.after(name)}
    whole = set(x.nodes) - after - {x.root} - {b for node in many for b in x.after(node)}         # one item for all leads
    single = whole - {name for name in x.nodes if x.root in x.after(name)}
    beside = {b for name, node in x.nodes.items() if name not in after and x.root not in x.after(name) and not node.get("disabled")
              and (node.get("executeOnce") or _kind(node) in ("aggregate", "summarize")) for b in x.after(name)} - after
    joins = {(a, b) for b in after for a in x.feeds.get(b, ()) if a in whole | beside}
    once |= single | beside                                      # on a way beside the list, where the leads were not, or no longer, apart
    for node in single & set(shared):
        if _failed(shared[node][0]):                             # one failure for all of them is not that of each
            shared[node] = [{**{k: v for k, v in shared[node][0].items() if k not in ("data", "error", "redactedError")}, "executionStatus": "unknown"}]
    for n, a in enumerate(said):
        if not a or len(x.known[a]) > 1:
            out.unclear.append((n + 1, "it has no email address where `subject.correlation` points" if not a else "the batch has this lead more than once"))
            continue
        before = x.ancestors(x.first[n]) if many else set()
        mine = {}
        for node, runs in shared.items():
            if node not in many:
                mine[node] = runs
            else:                                               # only what this lead was made from, if n8n says so for sure
                kept = [[[it for i, it in enumerate(o) if (node, r, k, i) in (before or ())] for k, o in enumerate(_outputs(run))] for r, run in enumerate(runs)]
                full = [(run, k) for run, k in zip(runs, kept) if any(k)]
                mine[node] = [{**full[0][0], "data": {"main": full[0][1]}}] if len(full) == 1 else [{**{k: v for k, v in runs[0].items() if k not in ("data", "error", "redactedError")}, "executionStatus": "unknown"}]
        mine |= {node: by[n] for node, by in rows.items() if n in by}
        lead = normalize({**x.raw, "data": {**data, "resultData": {**data["resultData"], "runData": mine}}}, execution.instance, one=True, joins=joins)
        lead.raw = {}
        for name in x.behind(doubt.get(n, set()), seen.get(n, set()) | {x.root}):
            lead.several.add(name)
            if name in lead.steps:
                lead.steps[name].several = True
        for name in unsure & set(lead.steps):
            if lead.steps[name].state == FAILED:                # one of them can have been this lead's too, and have worked
                lead.steps[name].state, lead.steps[name].error = UNKNOWN, None
        lead.once = once
        lead.due -= once
        lead.likely = {name: who for name, who in lead.likely.items() if name not in once}
        if execution.ended_by:                                  # it may have ended on purpose, for every lead
            lead.due, lead.likely, lead.ended_by = set(), {}, execution.ended_by
            lead.blocked = {name: execution.ended_by for name in lead.known_steps if name not in lead.steps}
        lead.root_id, lead.root_known = execution.root_id, execution.root_known
        lead.address, lead.item, lead.position, lead.of, lead.whole = a, digest([a])[:24], n + 1, len(x.first), execution
        out.leads.append(lead)
    return out


def _merged(runs: list[dict]) -> dict:
    width = max((len(_outputs(r)) for r in runs), default=0)
    main = [[it for r in runs for it in (_outputs(r)[k] if k < len(_outputs(r)) else [])] for k in range(width)]
    worst = next((r for r in runs if _failed(r)), None) or next((r for r in runs if r.get("executionStatus") == "unknown"), runs[0])
    # The end of a loop hands on the leads once more. One item on each output is one lead.
    return {**worst, "source": runs[0].get("source"), "startTime": runs[0].get("startTime"), **({"data": {"main": main}} if any("data" in r for r in runs) else {})}
