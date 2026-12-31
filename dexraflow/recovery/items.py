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

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import timedelta
from itertools import permutations
from typing import Any, Callable, Iterator

from .classify import answers, may_have_added
from .model import FAILED, UNKNOWN, Execution, Step, at_path, digest
from .n8n import _ASKS, _error, _kind, _links, _parameters, _when, normalize

# These say for each item which one it came from: read in n8n's source, and the first two rows seen on a real n8n.
SAME_MOMENT = timedelta(seconds=1)       # an execution and its first step can be noted by two clocks
_TELLS = ("set", "if", "switch", "filter", "httpRequest", "splitOut", "splitInBatches", "noOp", "wait", "sort", "limit", "removeDuplicates",
          "dateTime", "crypto", "renameKeys", "aggregate",
          "hubspot", "slack", "lemlist", "salesforce", "pipedrive", "emailSend", "respondToWebhook")
At = tuple[str, int, int, int]                  # node, run, output, item


@dataclass
class Split:
    leads: list[Execution] = field(default_factory=list)         # one for each lead that can be told from all others
    unclear: list[tuple[int, str]] = field(default_factory=list)  # (position, why) of those that cannot
    size: int = 0                                                 # how many items the step handed on
    refused: dict[str, int] = field(default_factory=dict)         # step in front of the list -> items it refused that did not, as far as n8n shows, lead to one on the list
    problem: str = ""                                             # why it cannot be taken apart at all


def address_of(value: Any) -> str:
    """An email address, for comparing. "" when it is none."""
    text = str(value).strip().casefold() if isinstance(value, str) else ""
    name, _, domain = text.partition("@")
    return text if name and "." in domain and "@" not in domain and not any(x.isspace() for x in text) else ""


def _listed(step: Step) -> bool:
    """Did the step that lists the leads end well? A lead with a field called `error` is that lead's matter only."""
    return step.state == "EXECUTION_REPORTED_SUCCESS" or step.by_item


def addresses(execution: Execution, step: str, path: tuple[str, ...]) -> list[str] | None:
    """The addresses of all leads of an execution. None when that is not known for every one."""
    s = execution.steps.get(step)
    if not s or not _listed(s) or s.runs != 1 or not execution.readable or step in execution.looped or step not in execution.known_steps or not s.items or step in execution.cut:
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
        for b, rows in self.runs.items():                       # and the ways that were taken, should a retry have been given other links
            for a in {str(s["previousNode"]) for run in rows for s in run.get("source") or [] if isinstance(s, dict) and s.get("previousNode")}:
                self.feeds.setdefault(b, set()).add(a)
        self.first: list[At] = [(root, r, o, i) for r, run in enumerate(self.runs[root]) for o, out in enumerate(_outputs(run)) for i in range(len(out))]
        self.position = {at: n for n, at in enumerate(self.first)}
        self.listed = [address_of(at_path((self.item(at) or {}).get("json"), path)) for at in self.first]
        self.known: dict[str, set[int]] = {}
        for n, a in enumerate(self.listed):
            if a:
                self.known.setdefault(a, set()).add(n)
        self.alone: dict[tuple[str, int], bool] = {}
        self.handed: dict[tuple[str, int], bool] = {}
        self.who: dict[At, Any] = {}             # the leads an item is about. None: not known. Empty: it comes from before the leads were told apart

    def item(self, at: At) -> dict | None:
        node, r, o, i = at
        rows = self.runs.get(node) or []
        outs = _outputs(rows[r]) if 0 <= r < len(rows) else []
        return outs[o][i] if 0 <= o < len(outs) and 0 <= i < len(outs[o]) and isinstance(outs[o][i], dict) else None

    def tells(self, node: str, r: int) -> bool:
        n = self.nodes.get(node, {})
        return bool(self.handed_on(node, r) if n.get("disabled") else _kind(n) in _TELLS) and not self.for_all(node, r)

    def handed_on(self, node: str, r: int) -> bool:
        """Did this run hand on each item as it was given? A switched-off node does, with what came over its first input. But it can
        have been switched off after it ran."""
        if (node, r) not in self.handed:
            first = next(iter(self.runs[node][r].get("source") or []), None)
            way = (str(first.get("previousNode")), int(first.get("previousNodeRun") or 0), int(first.get("previousNodeOutput") or 0)) if isinstance(first, dict) else None
            given = self.sources(node, r)
            self.handed[node, r] = given is not None and [(self.item(at) or {}).get("json") for at in given if at[:3] == way] == [
                it.get("json") if isinstance(it, dict) else None for out in _outputs(self.runs[node][r]) for it in out]
        return self.handed[node, r]

    def for_all(self, node: str, r: int) -> bool:
        """Did this run make one result of several items? n8n links it to the first of them, whoever it is about: with
        "Execute Once", after an answer that a Wait or a "send and wait" got, and after a Limit that lets one through."""
        n, run = self.nodes.get(node, {}), self.runs[node][r]
        given = 0
        for s in run.get("source") or []:
            if isinstance(s, dict) and s.get("previousNode"):
                rows, k, o = self.runs.get(str(s["previousNode"])) or [], int(s.get("previousNodeRun") or 0), int(s.get("previousNodeOutput") or 0)
                outs = _outputs(rows[k]) if 0 <= k < len(rows) else []
                given += len(outs[o]) if 0 <= o < len(outs) else 0
        if given < 2 or n.get("disabled"):
            return False
        asks = _kind(n) == "wait" and _parameters(n).get("resume", "timeInterval") not in ("timeInterval", "specificTime") or _ASKS.search(str(_parameters(n).get("operation") or ""))
        return bool(n.get("executeOnce") or (asks or _kind(n) == "limit") and sum(map(len, _outputs(run))) == 1)

    def left_over(self, at: At) -> bool:
        """Was the one item of this run left over from several? Then a script can have read the others too. A loop hands on the rest later."""
        up, seen = self.only(at), set()
        while up is not None and up not in seen and up not in self.position and _kind(self.nodes.get(up[0], {})) != "splitInBatches":
            seen.add(up)
            before = self.only(up)
            if before is None:
                return bool(self.runs[up[0]][up[1]].get("source"))
            up = before
        return False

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
            if at[1] and _kind(self.nodes.get(at[0], {})) == "splitInBatches":       # a loop hands on what it was given when it began, whatever starts its next round
                queue.append((at[0], at[1] - 1))
        return True

    def named(self, at: At) -> set[int]:
        """The leads whose address is in this item, as a whole value."""
        found: set[int] = set()
        for s in _strings((self.item(at) or {}).get("json")):
            if "@" in s:
                found |= self.known.get(address_of(s), set())
        return found

    def said(self, at: At) -> set[str]:
        """The addresses that stand where a lead's own address does. Under any other name it can be that of a referrer or a manager."""
        json = (self.item(at) or {}).get("json")
        return {address_of(at_path(json, p)) for p in (self.path, self.path[-1:], ("properties", "email"))} - {""}

    def own(self, at: At) -> set[int]:
        said = self.said(at)
        return set().union(*(self.known.get(a, set()) for a in said)) if len(said) == 1 else set()

    def place(self, start: At) -> Any:
        """Which leads an item is about. Without recursion: a long loop makes a long chain."""
        stack, begun = [start], set()                 # what only waits on the stack is no circle: two ways can lead back to one item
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
            begun.add(at)
            if todo and not set(todo) & begun:
                stack += todo
                continue
            before = [self.who.get(p) for p in up or []]
            linked = None if up is None or None in before else frozenset().union(*before)
            if linked is not None and not linked:
                self.who[at] = linked if self.one(at[0], at[1]) else None     # from before the leads were told apart. One of several is somebody's
                continue
            named = self.named(at)
            if linked is not None and not self.for_all(at[0], at[1]) and (self.tells(at[0], at[1]) or self.only(at) is not None and not self.left_over(at)):
                self.who[at] = None if named and not named & linked else linked       # it names another lead only: something is wrong
            else:
                own = self.own(at)
                self.who[at] = frozenset(own) if len(own) == 1 and named == own else None
        return self.who[start]

    def can_be_at(self, node: str) -> set[int]:
        """The leads of which this step can have been given an item. More than were, never fewer."""
        out: set[int] = set()
        queue, seen = [node], set()
        while queue:
            node = queue.pop()
            if node in seen:
                continue
            seen.add(node)
            for run in self.runs.get(node) or []:
                sources = [s for s in run.get("source") or [] if isinstance(s, dict) and s.get("previousNode")]
                if not sources and self.feeds.get(node):
                    return set(range(len(self.first)))
                for s in sources:
                    up, n, o = str(s["previousNode"]), int(s.get("previousNodeRun") or 0), int(s.get("previousNodeOutput") or 0)
                    rows = self.runs.get(up) or []
                    outs = _outputs(rows[n]) if 0 <= n < len(rows) else []
                    if not 0 <= o < len(outs):              # n8n kept nothing of it
                        return set(range(len(self.first)))
                    for i in range(len(outs[o])):
                        who = self.place((up, n, o, i))
                        out |= who or set()
                        queue += [up] if who is None else []
        return out

    def made_from(self, at: At) -> list[At] | None:
        """The items this one was made from. None when that is not known for sure."""
        up = self.parents(at)
        if up and not self.tells(at[0], at[1]) and (self.left_over(at) if self.only(at) is not None else sum(map(len, _outputs(self.runs[up[0][0]][up[0][1]]))) > 1):
            return None
        return up

    def sources(self, node: str, r: int) -> list[At] | None:
        """All items a run was given. None when n8n does not say."""
        out: list[At] = []
        for s in self.runs[node][r].get("source") or []:
            if isinstance(s, dict) and s.get("previousNode"):
                up = (str(s["previousNode"]), int(s.get("previousNodeRun") or 0), int(s.get("previousNodeOutput") or 0))
                rows = self.runs.get(up[0]) or []
                outs = _outputs(rows[up[1]]) if 0 <= up[1] < len(rows) else []
                if not 0 <= up[2] < len(outs):
                    return None
                out += [(*up, i) for i in range(len(outs[up[2]]))]
        return out or (None if self.feeds.get(node) else [])

    def joined(self) -> bool:
        """Did items come together on the way to the list: in a Merge, or in a loop that has two ways in or two ways back?"""
        queue, seen, came = [(self.root, 0)], set(), {}
        while queue:
            at = queue.pop()
            if at in seen or not 0 <= at[1] < len(self.runs.get(at[0]) or []):
                continue
            seen.add(at)
            sources = [s for s in self.runs[at[0]][at[1]].get("source") or [] if isinstance(s, dict) and s.get("previousNode")]
            loop = self.after(at[0]) if _kind(self.nodes.get(at[0], {})) == "splitInBatches" else set()
            ways = came.setdefault(at[0], set())                 # (step, output, whether it is a way back into the loop), over all rounds
            ways |= {(str(s["previousNode"]), int(s.get("previousNodeOutput") or 0), s["previousNode"] in loop) for s in sources}
            if len(sources) > 1 or len(ways) > len({back for *_, back in ways}):
                return True
            queue += [(str(s["previousNode"]), int(s.get("previousNodeRun") or 0)) for s in sources] + ([(at[0], r) for r in range(len(self.runs[at[0]]))] if loop else [])
        return False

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


class _Before:
    """What n8n's links say about the items in front of the list. Each is looked at once, however many leads were made from it."""
    def __init__(self, x: _Splitter, many: set[str], links: Callable[[At], list[At] | None]):
        every = [(node, r, o, i) for node in [n for n in x.runs if n in many] for r, run in enumerate(x.runs[node]) for o, items in enumerate(_outputs(run)) for i in range(len(items))]
        self.up = up = {}                                        # item -> those it was made from, back to the first node. These come first. Without the items for which that is not known
        done, begun = set(), set()
        stack = [*every, *x.first]
        while stack:
            at = stack[-1]
            made_from = None if at in done else links(at)
            todo = [p for p in made_from or [] if p not in done]
            if todo and not set(todo) & begun:
                begun.add(at)
                stack += todo
                continue
            if made_from is not None and all(p in up for p in made_from):
                up[at] = made_from
            done.add(stack.pop())
        self.kids = kids = {}                                    # item -> what each step made of it
        for at, before in up.items():
            for p in before:
                kids.setdefault(p, {}).setdefault(at[:3], []).append(at)
        self.leads: dict[At, set[int]] = {at: {n} for n, at in enumerate(x.first) if at in up}      # item -> the leads on the list that were made from it
        listed: set[At] = set()                                  # items that were taken apart into several, of which not all have to be on the list
        for at in reversed(up):
            who = self.leads.get(at)
            if who:
                if any(len(made) > 1 and any(c in self.leads for c in made) for made in kids.get(at, {}).values()):
                    listed.add(at)
                for p in up[at]:
                    self.leads[p] = who | self.leads[p] if p in self.leads and self.leads[p] is not who else who
                    listed |= {p} if at in listed else set()
        self.given: dict[tuple[str, int, int], set[int]] = {}    # output of a step -> the leads made from its items
        self.lists: dict[str, set[int]] = {}                     # step -> the leads whose item there is about others too
        self.shared: dict[str, set[int]] = {}                    # step -> the leads whose item there is that of another lead on the list as well
        self.own: dict[str, set[int]] = {}                       # step -> the leads whose item there is about them alone, also when a list was made of it later
        self.twice: dict[str, set[int]] = {}                     # step -> the leads it worked on once more, with an item that did not get to the list
        for at, who in self.leads.items():
            self.given.setdefault(at[:3], set()).update(who)
            if at[0] not in many:
                continue
            if at in listed or len(who) > 1:
                self.lists.setdefault(at[0], set()).update(who)
            if len(who) > 1:
                self.shared.setdefault(at[0], set()).update(who)
            elif at in listed:
                here = at                                        # its own address says so, or that of the one item it was made from
                while not x.said(here) and len(up[here]) == 1 and len(kids[up[here][0]][here[:3]]) == 1:
                    here = up[here][0]
                if x.said(here) == {x.listed[n] for n in who} and x.named(here) == who:
                    self.own.setdefault(at[0], set()).update(who)
        self.of = of = {}                                        # item that did not get to the list -> the leads it is about all the same
        for at, before in up.items():
            if at not in self.leads:
                alone = {p: self.leads[p] for p in before if p[0] in many and len(self.leads.get(p, ())) == 1}
                apart = {n for p, who in alone.items() if any(c in self.leads for c in kids[p][at[:3]]) for n in who}     # it stood next to the lead in a list
                mine = set().union(*alone.values(), *(of.get(p, set()) for p in before))
                of[at] = {n for n in mine if n in x.named(at) or n not in apart and not x.said(at)} if mine else mine
                self.twice.setdefault(at[0], set()).update(of[at])
        self.same = same = {}                                    # item -> the leads on the list whose address is in it, or in the row it was made from. A row can be there twice
        self.other: dict[str, set[int]] = {}                     # step -> the leads whose address it had in a row that did not get to the list
        lists: dict[tuple[At, tuple[str, int, int]], bool] = {}                   # (item, output of a step) -> did the step take a list of leads apart
        for at, before in up.items():
            if at[0] in many or at in x.position:
                said = x.said(at)
                for p in () if said else before:
                    if (p, at[:3]) not in lists:
                        lists[p, at[:3]] = any(x.said(c) for c in kids[p][at[:3]])
                same[at] = {n for a in said for n in x.known.get(a, ())} if said else set().union(*(same.get(p, ()) for p in before if not lists[p, at[:3]]))
                if at not in self.leads:
                    self.other.setdefault(at[0], set()).update(same[at])


def _again(x: _Splitter, many: set[str]) -> set[int]:
    """The leads that can be on the list a second time, without an address. For a doubt, a link that can be wrong is enough."""
    said, out, sure = x.listed, set(), set()
    way = _Before(x, many, x.parents)
    for made in way.kids.values():                               # two steps worked on one item. One step that made several items of it took a list apart
        ways = [w for w in (set().union(*(way.leads.get(c, set()) for c in of)) for of in made.values()) if w] if len(made) > 1 else []
        one = len({said[n] for w in ways for n in w} - {""}) == 1
        for a, b in permutations(ways, 2):
            rest = {said[m] for m in (b if one else b - a)}      # with addresses of its own only, that way is another list
            if "" in rest and (one or rest == {""} or rest & {said[n] for n in a - b}):
                out |= a if one else a - b
    for at, before in way.up.items():
        if all(p in sure for p in before) and (_kind(x.nodes.get(at[0], {})) == "merge" or x.made_from(at) is not None):
            sure.add(at)
    lost = {n for n, at in enumerate(x.first) if at not in sure}
    for n, at in enumerate(x.first):                             # the row it was made from has the address of a lead that is on the list too
        out |= way.same.get(at, set()) if not said[n] and n not in lost else set()
    if any(not said[n] for n in lost):                           # or it can be any of those that a step in front of the list had twice
        front = {node for node in many if x.root in x.after(node)}
        had = Counter((at[:3], n) for at in way.up if at[0] in front and x.said(at) for n in way.same[at])
        out |= {n for (_, n), k in had.items() if k > 1}
    if lost and x.joined():                                      # and where ways came together, one that is not known can be any
        out |= lost if all(said[n] for n in lost) else set(range(len(said)))
    return {n for n in out if said[n]}


def _maybe(x: _Splitter, many: set[str], front: _Before) -> dict[str, set[int]]:
    """Step in front of the list -> the leads it can have worked on once more, with an item of which n8n does not say for sure whose it is."""
    out: dict[str, set[int]] = {}
    for node in many:
        ats = [(node, r, o, i) for r, run in enumerate(x.runs[node]) for o, items in enumerate(_outputs(run)) for i in range(len(items))]
        if not any(at in front.leads for at in ats):             # nothing is known of any lead there
            continue
        who, queue, seen = set(), [at for at in ats if at not in front.up], set()
        while queue:
            at = queue.pop()
            said = x.said(at)
            if at in front.up or said:                           # an address of its own says whose it is
                who |= {n for n, a in enumerate(x.listed) if a in said} if said else front.leads.get(at, set()) | front.of.get(at, set()) | front.same.get(at, set())
                continue
            before = x.parents(at) if _kind(x.nodes.get(at[0], {})) == "merge" else x.made_from(at)
            if before is None and at[:2] not in seen:            # any of those that its run was given
                seen.add(at[:2])
                before = x.sources(*at[:2])
                if before is None:
                    who = set(range(len(x.first)))
                    break
            queue += [p for p in before or [] if p not in seen]
            seen.update(before or [])
        out[node] = who
    return out


def _nature(node: dict | None) -> tuple:
    """What about a step decides whose its results are. How often it tries, and what happens after a failure, does not."""
    if node is None:
        return ()
    p = _parameters(node)
    options = p.get("options") if isinstance(p.get("options"), dict) else {}
    return (_kind(node), bool(node.get("disabled")), bool(node.get("executeOnce")), str(p.get("operation") or ""), str(p.get("resume") or ""), bool(options.get("reset")))


def _changed(execution: Execution, before: list[Execution]) -> str:
    """Why the results that this execution took over from another one cannot be read with its workflow, "" when they can. n8n keeps
    them next to the workflow of today. When a step was changed since, they can be another lead's, in this step and in all behind it."""
    def steps(e: Execution) -> tuple[dict, dict, dict]:
        workflow = e.raw.get("workflowData") or {}
        data = e.raw.get("data")
        nodes = {str(n.get("name")): n for n in workflow.get("nodes") or [] if isinstance(n, dict)}
        into: dict[str, set] = {}
        for a, outs in _links(workflow).items():
            for o, nexts in enumerate(outs):
                for b in nexts:
                    into.setdefault(b, set()).add((a, o))
        rows = ((data.get("resultData") or {}).get("runData") or {}) if isinstance(data, dict) else {}
        return nodes, into, {str(name): {r.get("startTime") for r in runs or []} for name, runs in rows.items()}
    nodes, into, ran = steps(execution)
    older = [steps(e) for e in before]
    for name, times in ran.items():
        for at in times:
            made = [x for x in older if at in x[2].get(name, ())]
            for was, led, then in made:                         # a link from a step that never ran says nothing about these results
                if _nature(was.get(name)) != _nature(nodes.get(name)) or {x for x in led.get(name, ()) if x[0] in ran or x[0] in then} != {x for x in into.get(name, ()) if x[0] in ran or x[0] in then}:
                    return f"it is a retry, and the step {name!r}, or what leads into it, was changed after it ran"
            late, start = (_when(at) or execution.started_at), execution.started_at
            if not made and late and start and late < start - (SAME_MOMENT if all(x[2] for x in older) else timedelta(0)):
                return f"the results of the step {name!r} are from another execution, which n8n does not name or shows nothing of"
    return ""


def _runs(e: Execution) -> dict[str, list[dict]]:
    data = e.raw.get("data")
    rows = ((data.get("resultData") or {}).get("runData") or {}) if isinstance(data, dict) else {}
    return {str(name): [r for r in runs or [] if isinstance(r, dict)] for name, runs in rows.items()}


def rerouted(execution: Execution, before: list[Execution]) -> str:
    """A step that ran before this retry, and whose results would go to another step in the workflow of today, "" when there is none.
    n8n does not run it again, so they went the ways it had then: a lead that an IF sent elsewhere stays there. Such a new way, also
    one through steps that are new, does not make the step at its end a missing one. A step that was only put in between changes nothing.
    One that was taken out changes nothing where it had handed the results on: an IF that is gone still says which way it had sent them."""
    def ways(links: dict[str, list[list[str]]], name: str, output: int, both: set[str], ran: dict[str, list[dict]]) -> set[str]:
        found, seen, queue = set(), set(), list((links.get(name) or [])[output:output + 1] and links[name][output])
        while queue:
            b = queue.pop()
            if b in both:
                found.add(b)
            elif b not in seen:
                seen.add(b)
                queue += [x for o, nexts in enumerate(links.get(b) or []) if b not in ran or any(any(_outputs(r)[o:o + 1]) for r in ran[b]) for x in nexts]
        return found

    def nodes(e: Execution) -> set[str]:
        return {str(n.get("name")) for n in (e.raw.get("workflowData") or {}).get("nodes") or [] if isinstance(n, dict)}
    try:
        now, there, older = _links(execution.raw.get("workflowData") or {}), nodes(execution), [(e, _runs(e)) for e in before]
        for name, runs in _runs(execution).items():
            for r in runs:
                for e, rows in older:
                    if not any(x.get("startTime") == r.get("startTime") for x in rows.get(name, [])):
                        continue
                    then, both = _links(e.raw.get("workflowData") or {}), there & nodes(e)
                    if any(items and ways(now, name, o, both, {}) - ways(then, name, o, both, rows) for o, items in enumerate(_outputs(r))):
                        return name
    except (TypeError, ValueError, AttributeError, KeyError, IndexError):
        return "a step"                          # a record that cannot be read says nothing about the ways
    return ""


def split(execution: Execution, step: str, path: tuple[str, ...], before: list[Execution] = []) -> Split:       # noqa: B006  only read
    """The execution as each of its leads saw it. `step` is the one that hands on one item for each lead, and `path` where the
    lead's address is in it. `before`: for a retry, the executions that ran before it."""
    raw, s = execution.raw, execution.steps.get(step)
    if not execution.readable or not raw or not s:
        return Split(problem=execution.why_unreadable or f"the step {step!r}, which lists the leads, did not run")
    if not _listed(s):
        return Split(problem=f"the step {step!r}, which lists the leads, did not finish")
    if len(s.items) <= 1 and step not in execution.cut:
        try:
            refused = _refused(_Splitter(raw, step, path))
        except (TypeError, ValueError, AttributeError, KeyError, IndexError, OverflowError):
            refused = {}
        for e in before:                         # today's workflow may not show who was refused. The one that listed the leads does
            try:
                if e.step(step).started_at == s.started_at and e.raw and _changed(execution, before):
                    refused = {**_refused(_Splitter(e.raw, step, path)), **refused}
            except (TypeError, ValueError, AttributeError, KeyError, IndexError, OverflowError):
                pass                             # this one cannot be read. What the others say still counts
        return Split(size=len(s.items), refused=refused)
    if s.runs != 1 or step in execution.looped:
        return Split(size=len(s.items), problem=f"the step {step!r} is in a loop, so leads that did not get there would be missing. Point `subject.correlation` at the step before the loop")
    if step in execution.cut:
        return Split(size=len(s.items), problem=f"it stopped before all leads got to the step {step!r}, so some would be missing. Point `subject.correlation` at an earlier step")
    try:
        changed = _changed(execution, before)
        if not changed and (name := rerouted(execution, before)):
            changed = f"it is a retry, and what comes after the step {name!r} was changed after it ran"
        if changed:
            return Split(size=len(s.items), problem=f"{changed}. So it cannot be told which of its results belongs to which lead")
        return _split(execution, _Splitter(raw, step, path))
    except (TypeError, ValueError, AttributeError, KeyError, IndexError, OverflowError):
        return Split(size=len(s.items), problem="n8n's record of what belongs to which lead is not in a shape that is known")


def _refused(x: _Splitter, front: _Before | None = None) -> dict[str, int]:
    """What `Split.refused` says. It needs no list of several: the others can all have been refused."""
    out, after = {}, x.after()
    front = front or _Before(x, set(), x.made_from)
    ats = {node: [(node, r, o, i) for r, run in enumerate(x.runs[node]) for o, items in enumerate(_outputs(run)) for i in range(len(items))] for node in x.runs if node not in after and x.root in x.after(node)}
    up = {at: x.made_from(at) or [] for of in ats.values() for at in of}
    made = Counter((p, at[:3]) for at, before in up.items() for p in before)

    def error(at: At) -> bool:
        return bool(((x.item(at) or {}).get("json") or {}).get("error"))

    def listed(at: At) -> bool:
        """Is its lead on the list? Its own address says so, or that of the one item it was made from. Another one in it can be that of a referrer."""
        here, seen = at, set()
        while here not in seen:
            seen.add(here)
            said, before = x.said(here), up.get(here, [])
            if said:
                return said <= set(x.known)
            if len(before) == 1 and made[before[0], here[:3]] == 1:
                here = before[0]
        return bool(x.named(at))
    for node, of in ats.items():
        # What was refused before and only handed on is counted where it was refused.
        n = sum(error(at) and at not in front.leads and not (len(up[at]) == 1 and error(up[at][0]) and made[up[at][0], at[:3]] == 1) and not listed(at) for at in of)
        if n:
            out[node] = n
    return out


def _split(execution: Execution, x: _Splitter) -> Split:
    out, said, after = Split(size=len(x.first)), x.listed, x.after()
    rows: dict[str, dict[int, list[dict]]] = {}                  # step -> lead -> its runs. What is not known counts for every lead
    everyone = range(len(x.first))
    unsure: set[str] = set()                                     # steps that were given items of which it is not known whose they are
    doubt: dict[int, set[str]] = {}                              # lead -> steps that n8n does not say it ever got to
    seen: dict[int, set[str]] = {}                               # lead -> steps where one of its items was
    first: dict[str, set[int]] = {}                              # loop -> the leads it was given when it began. It hands on no other, unless it is reset
    placed: dict[str, set[int]] = {}                             # step -> the leads that have an item there
    loose: dict[str, list[dict]] = {}                            # step -> its items of which it is not known whose they are
    came: dict[tuple[str, int], list[Any]] = {}                  # loop, lead -> where the loop was given it from, over all rounds
    for node in after:
        loop = _kind(x.nodes.get(node, {})) == "splitInBatches"
        for r, run in enumerate(x.runs.get(node) or []):
            outs, failed = _outputs(run), _failed(run)
            whom = [[x.place((node, r, o, i)) for i in range(len(items))] for o, items in enumerate(outs)]
            lost = any(w is None or len(w) > 1 for o in whom for w in o)
            placed.setdefault(node, set()).update(n for o in whom for w in o if w for n in w)
            loose.setdefault(node, []).extend((x.item((node, r, o, i)) or {}).get("json") or {} for o, ws in enumerate(whom) for i, w in enumerate(ws) if w is None)
            given, sure = ([], True) if node == x.root else x.given(node, run)
            unsure |= set() if sure else {node}
            if loop and not r:
                first[node] = {n for w in given if w for n in w} if sure else set(everyone)
            blamed = _blamed(run, given, x.tells(node, r)) if failed else None
            here = {n for w in given if w for n in w} if sure else set(everyone)
            here |= {n for o in whom for w in o if w for n in w} | (set(everyone) if not all(given) and any(w is None for o in whom for w in o) else set())     # it is about no lead that it was not given
            for n in here:
                there = any(w and n in w for w in (*given, *(w for o in whom for w in o)))
                if there or not sure:
                    (seen if there else doubt).setdefault(n, set()).add(node)
                mine = [[it for it, w in zip(items, ws) if w == {n}] for items, ws in zip(outs, whom)]
                source = [{k: v for k, v in src.items() if k != "previousNodeRun"} if isinstance(src, dict) else src for src in run.get("source") or []]
                if loop:
                    came.setdefault((node, n), []).extend(src for src in source if src not in came.get((node, n), ()))
                if loop and sure and not (failed or lost or any(mine)):
                    continue                                     # it holds this lead for a later round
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
    # More items without a lead than leads that they can be of and that have none: a lead has two there, and can have two in every step behind it.
    twice = {b for node, items in loose.items() if items and len(items) > len(x.can_be_at(node) - placed[node]) and _kind(x.nodes.get(node, {})) != "splitInBatches" for b in x.after(node)}
    for node, by in rows.items():
        if _kind(x.nodes.get(node, {})) == "splitInBatches":       # its rounds and its end are one step for a lead
            for n, runs in by.items():
                by[n] = [{**_merged(runs), "source": came[node, n]}]          # the way back into it as well, which its end goes on from
    shared = {node: runs for node, runs in x.runs.items() if node not in after}
    many = {node for node, runs in shared.items() if len(runs) > 1 or not x.one(node, 0)}
    data = x.raw["data"]
    once = {b for name, node in x.nodes.items() if name in after and name != x.root and not node.get("disabled")
            and (node.get("executeOnce") or _kind(node) in ("aggregate", "summarize")) for b in x.after(name)}
    whole = set(x.nodes) - after - {x.root} - {b for node in many for b in x.after(node)}         # one item for all leads
    single = whole - {name for name in x.nodes if x.root in x.after(name)}
    beside = {b for name, node in x.nodes.items() if name not in after and x.root not in x.after(name) and not node.get("disabled")
              and (node.get("executeOnce") or _kind(node) in ("aggregate", "summarize")) for b in x.after(name)} - after
    joins = {(a, b) for b, before_b in x.feeds.items() for a in before_b & (whole | beside)}
    once |= single | beside                                      # on a way beside the list, where the leads were not, or no longer, apart
    for node in (single | beside) & set(shared):
        if _failed(shared[node][0]):                             # one failure for all of them is not that of each
            shared[node] = [{**{k: v for k, v in shared[node][0].items() if k not in ("data", "error", "redactedError")}, "executionStatus": "unknown"}]
    front = _Before(x, many, x.made_from)
    again = _again(x, many) if not all(said) else set()
    maybe = _maybe(x, many, front)
    for n, a in enumerate(said):
        if not a or len(x.known[a]) > 1 or n in again:
            out.unclear.append((n + 1, "it has no email address where `subject.correlation` points" if not a else
                                "the batch has this lead more than once" if len(x.known[a]) > 1 else "the batch may have this lead a second time, without its address"))
            continue
        mine, apart = {}, set()                                  # apart: steps beside the list that n8n does not show to have been given this lead
        for node, runs in shared.items():
            if node not in many:
                mine[node] = runs
            else:                                               # only what this lead was made from, if n8n says so for sure
                kept = [[[it for i, it in enumerate(o) if n in front.leads.get((node, r, k, i), ())] for k, o in enumerate(_outputs(run))] for r, run in enumerate(runs)]
                full = [(run, k) for run, k in zip(runs, kept) if any(k)]
                took = {(str(s.get("previousNode")), int(s.get("previousNodeRun") or 0), int(s.get("previousNodeOutput") or 0)) for run in runs for s in run.get("source") or [] if isinstance(s, dict)}
                apart |= set() if len(full) == 1 or any(n in front.given.get(t, ()) for t in took) else {node}
                also = n in front.twice.get(node, ()) or n in maybe.get(node, ())
                # It was refused, and the same lead's other row was not, or that is not looked at. What worked for it is not missing.
                also = also or n in front.other.get(node, ()) and any((it.get("json") or {}).get("error") for _, k in full for o in k for it in o if isinstance(it, dict))
                mine[node] = [{**full[0][0], "data": {"main": full[0][1]}}] if len(full) == 1 and not also else [{**{k: v for k, v in runs[0].items() if k not in ("data", "error", "redactedError")}, "executionStatus": "unknown"}]
        mine |= {node: by[n] for node, by in rows.items() if n in by}
        mine = {node: mine[node] for node in x.runs if node in mine}      # n8n's order. That of a set differs from one process to the next, and the plan with it
        several = {(a, b) for b, before_b in x.feeds.items() for a in before_b if n in front.shared.get(a, ())}           # over these a step gets one item for several leads
        lead = normalize({**x.raw, "data": {**data, "resultData": {**data["resultData"], "runData": mine}}}, execution.instance, one=True,
                         joins=joins | several | {(a, b) for b, before_b in x.feeds.items() for a in before_b if a in apart or
                                        a in first and all(r.get("executionStatus") != "success" for r in rows.get(a, {}).get(n, ())) and (n not in first[a] or a not in execution.cut) and not (_parameters(x.nodes[a]).get("options") or {}).get("reset")})
        lead.raw = {}
        for name in x.behind(doubt.get(n, set()), seen.get(n, set()) | {x.root}) | apart:
            lead.several.add(name)
            if name in lead.steps:
                lead.steps[name].several = True
        for name in unsure & set(lead.steps):
            if lead.steps[name].state == FAILED:                # one of them can have been this lead's too, and have worked
                lead.steps[name].state, lead.steps[name].error = UNKNOWN, None
        lead.once = once | {c for _, b in several if x.root not in x.after(b) for c in x.after(b)} - after
        lead.common = {node for node in shared if node not in many or n in front.lists.get(node, ())}
        lead.own = {node for node in many if n in front.own.get(node, ())}
        lead.twins = {node: loose[node] for node in twice if loose.get(node) and n in placed[node]}
        lead.due -= lead.once
        lead.likely = {name: who for name, who in lead.likely.items() if name not in lead.once}
        if execution.ended_by:                                  # it may have ended on purpose, for every lead
            lead.due, lead.likely, lead.ended_by = set(), {}, execution.ended_by
            lead.blocked = {name: execution.ended_by for name in lead.known_steps if name not in lead.steps}
        lead.root_id, lead.root_known = execution.root_id, execution.root_known
        lead.address, lead.item, lead.position, lead.of, lead.whole = a, digest([a])[:24], n + 1, len(x.first), execution
        out.leads.append(lead)
    out.refused = _refused(x, front)
    return out


def _merged(runs: list[dict]) -> dict:
    width = max((len(_outputs(r)) for r in runs), default=0)
    main = [[it for r in runs for it in (_outputs(r)[k] if k < len(_outputs(r)) else [])] for k in range(width)]
    worst = next((r for r in runs if _failed(r)), None) or next((r for r in runs if r.get("executionStatus") == "unknown"), runs[0])
    # The end of a loop hands on the leads once more. One item on each output is one lead.
    return {**worst, "source": runs[0].get("source"), "startTime": runs[0].get("startTime"), **({"data": {"main": main}} if any("data" in r for r in runs) else {})}
