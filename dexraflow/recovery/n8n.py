"""Evidence from n8n's public API. Reads only: there is no code here that can change n8n.

Vendor documentation, checked 2026-12-25:
  https://docs.n8n.io/api/authentication/         header X-N8N-API-KEY, scopes
  https://docs.n8n.io/api/pagination/             limit (at most 250) and nextCursor
  https://docs.n8n.io/hosting/scaling/execution-data/   what is saved, and pruning
  https://github.com/n8n-io/n8n/tree/master/packages/cli/src/public-api/v1/handlers/executions/spec/paths

Seen on a real n8n 2.50.21 on 2026-12-29 (docs/recovery/validation.md), and handled here:
  - the list leaves out executions that are running or queued, unless their status is asked for
  - after a crash without saved progress, every output is a placeholder (isArtificialRecoveredEventItem)
  - after a crash, the start of the interrupted node is in seconds, all others are in milliseconds

Scopes: execution:read, execution:list. Environment: N8N_API_URL (ends in /api/v1), N8N_API_KEY.
Redacted data is never asked to be revealed, and no payload is ever stored.
"""
from __future__ import annotations

import os
import re
from collections.abc import Collection, Iterable
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

import requests

from .. import http
from ..errors import DexraflowError, hide, mask
from .classify import CRASHED
from .model import AWAY, CREATES, ENROLL, FAILED, GIVEN, MESSAGE, OPEN, PASSES, REPORTED_SUCCESS, SHARED, TASK, UNKNOWN, Execution, Step, StepError, digest, when
from .sources import EvidenceSource, EvidenceUnavailable, Listing

PAGE = 100              # n8n allows up to 250
DETAIL_PAGE = 20        # with payloads, a page can be large
ERROR_CHARS = 300
STATUSES = ("canceled", "crashed", "error", "new", "running", "success", "unknown", "waiting")
_STATUS_IN_TEXT = re.compile(r"\b(?:status code|HTTP|code)\s*:?\s*([45]\d\d)\b", re.I)
# Nodes that may stop on purpose: what comes after them is not known to have been wanted.
_BRANCHES = ("if", "switch", "filter", "splitInBatches", "compareDatasets", "removeDuplicates", "limit", "itemLists", "stopAndError")
# Nodes that hand on an item whenever they get one, so what comes after them was wanted. Every other
# node may hand on nothing: a Code node, a search, a community node.
_PASS_ON = ("set", "noOp", "dateTime", "crypto", "renameKeys", "aggregate", "respondToWebhook", "emailSend")
# These do when they write. n8n leaves an operation out when it is the node's default: "" where that is a write.
_WRITERS = {"hubspot": True, "salesforce": True, "pipedrive": True, "zohoCrm": True, "slack": True, "gmail": True, "telegram": True, "twilio": True,
            "microsoftOutlook": True, "microsoftTeams": True, "discord": False, "googleSheets": False, "airtable": False, "notion": False, "sendGrid": False}
_WRITES = re.compile(r"^(create|update|upsert|append|add|insert|post|send|reply)", re.I)
# What the HubSpot node does when its operation is left out: for these records this, for every other one it creates. Read in n8n's source, 2027-01-01.
_HUBSPOT = {"contact": "upsert", "form": "getFields", "contactList": "add"}
# CRMs, by n8n's node and by the address of a request, and what only looks something up there.
_CRM = ("hubspot", "salesforce", "pipedrive", "zohoCrm", "copper", "freshworksCrm", "keap", "salesmate", "microsoftDynamicsCrm", "highLevel")
_CRM_AT = ("hubapi.com", "hubspot.com", "hsforms.com", "salesforce.com", "force.com", "pipedrive.com", "zohoapis.com", "zohoapis.eu", "zohoapis.in", "zohoapis.com.au", "zohoapis.jp",
           "dynamics.com", "copper.com", "myfreshworks.com", "infusionsoft.com", "leadconnectorhq.com", "attio.com", "close.com")
_READS = re.compile(r"^(get|search|list|read|query|lookup|find|count|download|export)", re.I)
_LOOKS_UP = re.compile(r"/(search|batch/read|query|coql|oauth2?|token|parameterizedSearch)\b", re.I)
_ASKS = re.compile(r"AndWait$", re.I)       # "send and wait for response": a person decides whether it goes on
_UNITS = {"seconds": 1, "minutes": 60, "hours": 3600, "days": 86400}
_SHORT_WAIT = 3600
# Nodes that can do several things before they fail.
_OPAQUE = ("executeWorkflow", "code", "aiTransform", "function", "functionItem", "executeCommand", "ssh")
# Nodes that only hand on data: an error in an item can be that of an earlier step, or a field of the lead.
_HANDS_ON = ("set", "noOp", "dateTime", "crypto", "renameKeys", "aggregate", "respondToWebhook", *_BRANCHES, "merge", "wait", "sort", "splitOut", "summarize", "code", "function", "functionItem")
_PLACEHOLDER = "isArtificialRecoveredEventItem"
_SECONDS = 100_000_000_000      # below this a number is seconds: as milliseconds it would be before 1974
_UNFINISHED = ("waiting", "new", "running")      # in the order an execution goes through them
_TESTS = ("manual", "retry", "evaluation")
MAX_PAGES = 1000
_CODES = ("ECONNABORTED", "ETIMEDOUT", "ESOCKETTIMEDOUT", "ECONNRESET", "ECONNREFUSED", "ENOTFOUND", "EAI_AGAIN", "EPIPE", "EHOSTUNREACH")


MOST_WORDS = 20_000


def _error(raw: Any) -> StepError:
    """An n8n error, cut down to what classification needs. Its text is data from outside."""
    if isinstance(raw, str):
        raw = {"message": raw}
    if not isinstance(raw, dict):
        return StepError("the step failed without a readable error")
    cause = raw.get("cause") if isinstance(raw.get("cause"), dict) else {}
    text = " ".join(str(x)[:MOST_WORDS] for x in (raw.get("message"), raw.get("description")) if x)      # cut before it is searched for keys, which takes long
    # The HTTP Request node, set to continue on fail, puts the status next to the message.
    plain = next((str(x) for x in (raw.get("status"), raw.get("statusCode")) if re.fullmatch(r"[45]\d\d", str(x))), None)
    status = raw.get("httpCode") or plain or cause.get("status") or cause.get("statusCode")
    code = str(raw.get("code") or cause.get("code") or "")
    if not str(status or "").isdigit():
        if code.isdigit():
            status = code
        else:
            found = _STATUS_IN_TEXT.search(text)
            status = found.group(1) if found else (raw["httpCode"] if str(raw.get("httpCode")).isdigit() else None)
    if not code or code.isdigit():
        code = next((c for c in _CODES if c in text or c == str(raw.get("httpCode"))), "")
    return StepError(mask(text, emails=True, paths=True).replace("\n", " ")[:ERROR_CHARS] or str(raw.get("type") or "error"),
                     int(status) if status else None, code)


def _items(run: dict) -> list[dict]:
    """Every output item of one run, on every output (a node can send failures to its own output)."""
    out = []
    data = run.get("data")
    for branch in ((data.get("main") or []) if isinstance(data, dict) else []):
        out += [i["json"] if isinstance(i, dict) and isinstance(i.get("json"), dict) else {} for i in branch or []]
    return out


def _when(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < _SECONDS:
        value = value * 1000
    return when(value)


def _kind(node: dict) -> str:
    """The type of one of n8n's own nodes. Of any other nothing is known, whatever its name."""
    own, _, kind = str(node.get("type", "")).rpartition(".")
    return kind if own == "n8n-nodes-base" else ""


def _parameters(node: dict) -> dict:
    return node["parameters"] if isinstance(node.get("parameters"), dict) else {}


def _fetches(node: dict) -> bool:
    p = _parameters(node)
    return _kind(node) == "httpRequest" and str(p.get("method") or p.get("requestMethod") or "GET").upper() == "GET"


def _does(node: dict) -> tuple[str, str]:
    """(resource, operation). n8n leaves out what is a node's default. Only the HubSpot node's are filled in here."""
    p = _parameters(node)
    what, how = str(p.get("resource") or ""), str(p.get("operation") or "")
    if _kind(node) == "hubspot":
        what = what or ("deal" if node.get("typeVersion") == 1 else "contact")
        how = how or _HUBSPOT.get(what, "create")
    return what, how


def _address(node: dict) -> tuple[str, str] | None:
    """(host, path) of a request. Each expression in the path is one sign, and what is behind the path is left out. None: the host cannot be read."""
    url = re.match(r"=?\s*https?://([^/{}\s?#]+)([/?#].*|$)", str(_parameters(node).get("url") or ""), re.I | re.S)
    if not url:
        return None
    return url[1].rpartition("@")[2].partition(":")[0].lower(), re.split(r"[?#]", re.sub(r"\{\{.*?\}\}", "\0", url[2], flags=re.S))[0]


def _at(host: str, names: Iterable[str]) -> bool:
    return any(host == x or host.endswith("." + x) for x in names)


def _writes(node: dict) -> bool | None:
    """Can this node write? True: a record of a CRM. False: something else, or nobody can tell what. None: it only reads, or hands on, as far as can be seen."""
    kind, (what, how) = _kind(node), _does(node)
    if kind == "httpRequest":
        at = _address(node)
        if _fetches(node) or at and _LOOKS_UP.search(at[1]):
            return None
        return bool(at and _at(at[0], _CRM_AT) and "graphql" not in at[1].lower())
    if kind in _CRM:
        return None if _READS.match(how) or what == "search" else True
    if kind in ("executeWorkflow", "executeCommand", "ssh", "emailSend"):
        return False
    if kind in _HANDS_ON:
        return None
    return False if (_WRITES.match(how) or how == "executeQuery" if how else _WRITERS.get(kind)) or _makes(node) else None


def _saves_contact(node: dict) -> str:
    """Can this node make a contact in HubSpot? "", "create", or "upsert", which makes no second one when it is sent again."""
    if _kind(node) == "hubspot":
        return "upsert" if _does(node) == ("contact", "upsert") else ""
    at, p = _address(node) if _kind(node) == "httpRequest" else None, _parameters(node)
    if not at or not _at(at[0], ("hubapi.com",)) or str(p.get("method") or p.get("requestMethod") or "").upper() != "POST":
        return ""
    way = re.fullmatch(r"/(?:crm/v\d+/objects/(?:contacts|0-1)(/batch/create|/batch/upsert)?|contacts/v1/contact(/createOrUpdate/.+)?)/?", at[1])
    return "" if not way else "upsert" if way[2] or way[1] == "/batch/upsert" else "create"


def _starts(node: dict) -> bool:
    kind = str(node.get("type") or "").rpartition(".")[2]
    return kind == "webhook" or kind.endswith("Trigger")


def _passes_on(node: dict) -> bool:
    """Does this node always hand on an item, and soon, so that what follows it was meant to run?"""
    kind, p = _kind(node), _parameters(node)
    if kind in _BRANCHES or node.get("onError") == "continueErrorOutput" or _ASKS.search(str(p.get("operation") or "")):
        return False
    if kind == "wait":                      # for an approval, a form or a far date is not "goes on"
        amount = p.get("amount", 1)
        return p.get("resume", "timeInterval") == "timeInterval" and isinstance(amount, (int, float)) and amount * _UNITS.get(p.get("unit", "hours"), 86400) <= _SHORT_WAIT
    if node.get("alwaysOutputData") or kind in _PASS_ON:
        return True
    if kind == "httpRequest":
        return not _fetches(node)
    if kind == "merge":
        return p.get("mode") == "append"
    if kind == "lemlist":                   # its default is to list activities, but for a lead it is to create one
        return p.get("resource") == "lead" and p.get("operation", "create") == "create"
    if kind not in _WRITERS:
        return False
    how = _does(node)[1]
    return bool(_WRITES.match(how)) if how else _WRITERS[kind] and not p.get("resource")


def _links(workflow: dict) -> dict[str, list[list[str]]]:
    """node -> for each of its outputs, the nodes that follow."""
    links = workflow.get("connections")
    return {str(a): [[str(x["node"]) for x in out or []] for out in ((c or {}).get("main") or [])]
            for a, c in links.items()} if isinstance(links, dict) else {}


def _put_out(runs: dict, name: str, output: int, run: int | None = None) -> int | None:
    """The most items a node handed on over one output. None when there is no record of it."""
    counts = []
    for r in (runs.get(name) or []) if run is None else (runs.get(name) or [])[run:run + 1]:
        data = r.get("data")
        main = data.get("main") if isinstance(data, dict) else None
        if isinstance(main, list):
            counts.append(len(main[output] or []) if output < len(main) else 0)
    return max(counts, default=None)


def _gave(runs: dict, name: str, output: int) -> int | None:
    """What a node that ended well handed on over one output. A Wait node that is still waiting, or
    was cancelled while it did, shows its input there: that is not handed on."""
    ended = [r for r in runs.get(name) or [] if r.get("executionStatus", "success") == "success"]
    return _put_out({name: ended}, name, output)


def _handed(runs: dict, run: dict, feeds: list[tuple[str, int]]) -> int | None:
    """How many items a run was given. After a crash n8n does not name where they came from: then
    what the nodes before it put out. None when that is not known either."""
    named = [s for s in run.get("source") or [] if isinstance(s, dict) and s.get("previousNode")]
    counts = [_put_out(runs, str(s["previousNode"]), int(s.get("previousNodeOutput") or 0), int(s.get("previousNodeRun") or 0)) for s in named]
    if not named or None in counts:
        counts += [_put_out(runs, a, i) for a, i in feeds]
    return max((n for n in counts if n is not None), default=None)


def _looped(links: dict[str, list[list[str]]]) -> set[str]:
    """The nodes that lead back to themselves."""
    after = {a: {b for out in outs for b in out} for a, outs in links.items()}

    def reach(start: str) -> set[str]:
        seen, queue = set(), list(after.get(start, ()))
        while queue:
            n = queue.pop()
            if n not in seen:
                seen.add(n)
                queue += after.get(n, ())
        return seen
    return {n for n in after if n in reach(n)}


def _behind(links: dict[str, list[list[str]]], start: Iterable[str]) -> set[str]:
    seen, queue = set(), list(start)
    while queue:
        n = queue.pop()
        if n not in seen:
            seen.add(n)
            queue += [x for nexts in links.get(n, []) for x in nexts]
    return seen


def _owner_field(node: dict) -> str | None:
    """What is filled in as the owner of the task that n8n's HubSpot node makes, "" when nothing is. None for any other node.
    The field is `ownerId` from version 2.2 on, and `ownerIds` before."""
    p = _parameters(node)
    if _kind(node) != "hubspot" or p.get("resource") != "engagement" or p.get("type") != "task":
        return None
    more = p.get("additionalFields")
    to = more.get("associations") if isinstance(more, dict) else None
    return next((str(x) for k in ("ownerId", "ownerIds") if isinstance(to, dict) and (x := to.get(k)) and re.sub(r"[\s={}]", "", str(x)) not in ("", "0")), "")      # an expression without anything in it names nobody


def _gives_owner(node: dict) -> str | None:
    """Does n8n's HubSpot node name an owner for the task it makes? "" when it names none, else how this node can lose it. None for any other node."""
    given = _owner_field(node)
    if not given:
        return given
    version = node.get("typeVersion")
    if isinstance(version, (int, float)) and version < 2.2:
        return "A node older than version 2.2 does not send it as the owner of the task. Use a newer one"
    if "Number(" in given:
        return "That node leaves it out without an error when the id is empty. Look where the id comes from"
    return "That node leaves it out without an error when the id is text or empty. Put Number(...) around the id"


# Where a request can make it, and what its path then has. A path with an expression in it can be any.
_MADE_AT = ((TASK, "hubapi.com", "task|0-27|engagement|automation|webhook"), (TASK, "hubspot.com", "task|engagement|automation|webhook"), (MESSAGE, "slack.com", "chat|services|triggers|workflows|files"), (ENROLL, "lemlist.com", "lead"))


# HubSpot's own records, where only the number of one is an expression, and who is on a list.
_NO_TASK = re.compile(r"/crm/v\d+/(objects/(contacts|companies|deals|tickets)(/[\w\0-]+)?|lists/[\w\0-]+/memberships(/[a-z-]+)*)/?")
_ONLY_TEXT = ("chainllm", "chainsummarization", "chainretrievalqa", "informationextractor", "textclassifier", "sentimentanalysis")        # a model without tools
_PART_OF_IT = ("lm", "outputparser", "memory", "embeddings", "textsplitter", "document", "reranker")          # the model of an agent, and what reads or keeps its text. Not its tools


def _makes(node: dict) -> frozenset[str]:
    """Which of the things that are never made twice this node can make. Where that cannot be read: all of them."""
    kind, p, every = _kind(node), _parameters(node), frozenset(CREATES)
    what, how = str(p.get("resource") or ""), str(p.get("operation") or "")
    if kind == "hubspot":
        sort = str(p.get("type") or "")                 # of an engagement: a call, an email and a meeting are no task
        return frozenset({TASK}) if what == "task" or what == "engagement" and (sort in ("", "task") or sort.startswith("=")) or what.startswith("=") else frozenset()
    if kind == "slack":
        return frozenset({MESSAGE}) if what in ("", "message") and how not in ("search", "getPermalink", "delete") or what.startswith("=") else frozenset()
    if kind == "lemlist":
        return frozenset({ENROLL}) if what == "lead" or what.startswith("=") else frozenset()
    if kind == "httpRequest":
        if _fetches(node):
            return frozenset()
        at = _address(node)
        if not at:
            return every
        name, plain = at
        any_ = "\0" in plain or "{{" in plain
        return frozenset(made for made, of, words in _MADE_AT if _at(name, (of,)) and (re.search(words, plain, re.I) or any_ and not _NO_TASK.fullmatch(plain)))
    if kind in ("executeWorkflow", "executeCommand", "ssh"):
        return every
    own = str(node.get("type", "")).lower()             # a community node, or an agent with tools
    if own.startswith("@n8n/n8n-nodes-langchain.") and own.rpartition(".")[2].startswith(_PART_OF_IT) or own.rpartition(".")[2] in _ONLY_TEXT and "langchain" in own:
        return frozenset()
    return every if "langchain" in own else frozenset(made for made, of in ((TASK, "hubspot"), (MESSAGE, "slack"), (ENROLL, "lemlist")) if of in own) if not kind else frozenset()


def _error_way(node: dict, ways: list[list[str]]) -> int | None:
    """The output for what failed. It is the last one."""
    own = node.get("onError") == "continueErrorOutput" or _kind(node) in ("httpRequest", *_WRITERS, "lemlist", *_OPAQUE)       # these have one output of their own
    return len(ways) - 1 if len(ways) > 1 and own else None


def _chooses(node: dict, ways: list[list[str]]) -> bool:
    """Does it hand an item on over one of its outputs only? `ways` without that for errors."""
    return _kind(node) in ("if", "switch", "filter") or sum(bool(w) for w in ways) > 1 and _kind(node) != "splitInBatches"


def _before(nodes: dict[str, dict], links: dict[str, list[list[str]]]) -> dict[str, dict[str, bool]]:
    """See `Execution.before`. What a step leads to only over its own output for errors is there because it failed, so the step does not stand before that."""
    out: dict[str, dict[str, bool]] = {}
    for name, node in nodes.items():
        crm = _writes(node)
        if crm is None:
            continue
        ways = links.get(name, [])
        bad, known = _error_way(node, ways), dict(links)
        for loop in [n for n, x in nodes.items() if _kind(x) == "splitInBatches"]:          # inside a round, what follows is the rest of the round and the end of the loop, not the next round
            rounds = 1 if (nodes[loop].get("typeVersion") or 3) >= 3 else 0
            outs = links.get(loop, [])
            if name in _behind({**links, loop: []}, outs[rounds] if len(outs) > rounds else []):
                known[loop] = [x for i, x in enumerate(outs) if i != rounds]
        for after in _behind(known, [x for i, way in enumerate(ways) if i != bad for x in way]) - {name}:
            out.setdefault(after, {})[name] = crm
    return out


def _always(nodes: dict[str, dict], normal: dict[str, list[list[str]]], quiet: Collection[str] = ()) -> dict[str, set[str]]:
    """node -> what follows it when nothing fails, whichever way an item takes there. Behind one of `quiet` nothing does for sure."""
    names = sorted({*normal, *(x for ways in normal.values() for w in ways for x in w)})
    bit = {n: 1 << i for i, n in enumerate(names)}
    after, changed = dict.fromkeys(names, 0), True
    while changed:
        changed = False
        for n in reversed(names):
            each = [0] * sum(bool(w) for w in normal.get(n, ()))
            for i, w in enumerate(w for w in normal.get(n, ()) if w):
                for x in w:
                    each[i] |= bit[x] | after[x]
            new = 0
            if n in quiet or _chooses(nodes.get(n, {}), normal.get(n, [])):
                new = each[0] if len(each) > 1 else 0
                for e in each[1:]:
                    new &= e
            else:
                for e in each:
                    new |= e
            if new != after[n]:
                after[n], changed = new, True
    return {n: {m for m in names if after[n] & bit[m]} for n in names}


def _taken(links: dict[str, list[list[str]]], runs: dict) -> dict[tuple[str, int], list[tuple[int, tuple[str, int]]]]:
    """run -> the runs that got something from it, and over which output, as n8n noted it."""
    out: dict[tuple[str, int], list[tuple[int, tuple[str, int]]]] = {}
    feeds: dict[str, list[tuple[str, int]]] = {}
    for a, ways in links.items():
        for o, w in enumerate(ways):
            for b in w:
                feeds.setdefault(b, []).append((a, o))
    for b, rows in runs.items():
        for r, run in enumerate(rows or []):
            named = [(str(s["previousNode"]), int(s.get("previousNodeOutput") or 0), s.get("previousNodeRun")) for s in run.get("source") or [] if isinstance(s, dict) and s.get("previousNode")]
            for a, o, n in named or [(a, o, None) for a, o in feeds.get(b, [])]:                 # after a crash n8n does not name it: any that leads there
                before = runs.get(a) or []
                for k in [n] if isinstance(n, int) and 0 <= n < len(before) else range(len(before)):
                    if _put_out({a: [before[k]]}, a, o) != 0:
                        out.setdefault((a, k), []).append((o, (b, r)))
    return out


Ways = dict[str, dict[str, frozenset[str]]]


def _instead(nodes: dict[str, dict], links: dict[str, list[list[str]]], runs: dict, steps: dict[str, Step], stopped: bool = False) -> tuple[Ways, Ways]:
    """step -> the steps that the workflow went to instead of it, because something failed. Such a way can have made the task, or sent the
    message, in other words than the policy says. It begins at an error output, or at one output of an IF behind a failure.

    By the way that n8n noted, and not by the drawing alone: in a loop, and with one handler for several steps, everything leads everywhere.

    And step -> the steps of which that is not known, for a person to look at: beside it, or behind a node that may have let only failures through."""
    failed = [n for n, s in steps.items() if n in nodes and s.state != REPORTED_SUCCESS]
    if not failed and not stopped:                  # `stopped`: it did not end well, perhaps because of another lead
        return {}, {}
    taken = _taken(links, runs)
    for loop in [n for n, node in nodes.items() if _kind(node) == "splitInBatches" and len(runs.get(n) or ()) == 1]:
        # Of one lead, the rounds of a loop and its end are one run. Whoever went round once and came back went on over the end only.
        done = 0 if (nodes[loop].get("typeVersion") or 3) >= 3 else 1
        rounds = [o for o in range(len(links.get(loop, []))) if o != done]
        inside = _behind({**links, loop: []}, [x for o in rounds for x in links[loop][o]])
        back = [x for x, to in taken.items() if x[0] in inside and any(y == (loop, 0) for _, y in to)]
        if back and sum(_put_out(runs, loop, o) or 0 for o in rounds) <= 1:
            for x in back:
                taken[x] = [(o, (loop, -1) if y == (loop, 0) else y) for o, y in taken[x]]
            both = taken.get((loop, 0), [])
            taken[loop, 0], taken[loop, -1] = [t for t in both if t[0] != done], [t for t in both if t[0] == done]
    normal = {n: [w for i, w in enumerate(ways) if i != _error_way(nodes.get(n, {}), ways)] for n, ways in links.items()}
    may_drop = {n for n in nodes if _may_drop(nodes[n])}

    gave = {x: [y for _, y in to] for x, to in taken.items()}
    got: dict[tuple[str, int], list[tuple[str, int]]] = {}
    for x, to in gave.items():
        for y in to:
            got.setdefault(y, []).append(x)

    def reached(start: Iterable[tuple[str, int]], along: dict[tuple[str, int], list[tuple[str, int]]]) -> set[str]:
        seen, queue = set(), list(start)
        while queue:
            x = queue.pop()
            if x not in seen:
                seen.add(x)
                queue += along.get(x, ())
        return {n for n, _ in seen}

    def way(at: str, output: int) -> set[str]:
        return reached([y for r in range(len(runs.get(at) or ())) for o, y in taken.get((at, r), ()) if o == output], gave)

    def next_to(n: str, along: dict[tuple[str, int], list[tuple[str, int]]]) -> list[tuple[str, int]]:
        return [y for r in range(len(runs.get(n) or ())) for y in along.get((n, r), ())]

    behind = {n: reached(next_to(n, gave), gave) for n in failed}

    def other_ways(always: dict[str, set[str]]) -> dict[str, set[str]]:
        """Where such a way begins -> the steps on it that this did not go to anyway."""
        begins: dict[str, set[str]] = {}
        for n in failed:
            error = _error_way(nodes[n], links.get(n, []))
            if error is not None:
                begins[n] = way(n, error) - {x for w in normal[n] for y in w for x in (y, *always[y])} - {n}
        for b in set().union(*behind.values()) & set(nodes):
            if _chooses(nodes[b], normal.get(b, [])):
                begins[b] = begins.get(b, set()) | set().union(*(way(b, o) for o in range(len(links.get(b, []))))) - always.get(b, set()) - {b}
        return begins
    begins = other_ways(_always(nodes, normal))
    doubtful = other_ways(_always(nodes, normal, may_drop)) if may_drop else begins         # those that come anyway only if nothing is dropped on the way
    can = {n: made for n in steps if n in nodes and (made := _makes(nodes[n]))}
    makes = {n: _makes(nodes[n]) for on in begins.values() for n in on if n in nodes}
    later: dict[str, set[str]] = {}                 # a way that would have come to a step later stands in front of it, and is not instead of it
    for n in makes:
        led = reached(next_to(n, got), got) - {n}   # not once more through what led here: that is the next round of a loop
        later[n] = _behind({a: w for a, w in normal.items() if a not in led}, [x for w in normal.get(n, []) for x in w])
    out: dict[str, dict[str, frozenset[str]]] = {}
    for f in failed:
        others = {n for b, on in begins.items() if b == f or b in behind[f] for n in on if n in makes and n != f}
        if others:
            out.setdefault(f, {}).update({n: makes[n] for n in others})
        missed = _behind(links, [x for w in links.get(f, []) for x in w]) - set(steps) if others else set()
        for n in others:
            for s in missed - later[n]:
                out.setdefault(s, {})[n] = makes[n]
    beside: Ways = {}
    for f in failed:
        led = reached(next_to(f, got), got)
        surely = reached(next_to(f, gave), {x: to for x, to in gave.items() if x[0] not in may_drop}) if may_drop & behind[f] else behind[f]
        surely = surely - {n for b, on in doubtful.items() if b == f or b in behind[f] for n in on}
        beside[f] = {n: made for n, made in can.items() if n != f and n not in led and n not in surely and n not in out.get(f, {})}
    ends = {n: 0 if (node.get("typeVersion") or 3) >= 3 else 1 for n, node in nodes.items() if _kind(node) == "splitInBatches"}
    leads = {}                                      # what each stands in front of. What led to it comes again in the next round only, but a loop also ends
    for n in can:
        led = reached(got.get((n, 0), []), got)
        leads[n] = _behind({a: [w for o, w in enumerate(ways) if a not in led or o == ends.get(a)] for a, ways in links.items()}, [x for w in links.get(n, []) for x in w])
    for s in nodes.keys() - steps.keys():
        beside[s] = {n: made for n, made in can.items() if s not in leads[n] and n not in out.get(s, {})}
    return out, {s: ways for s, ways in beside.items() if ways}


def _may_drop(node: dict) -> bool:
    """Can it hand on some of its items only, without being drawn as a branch? n8n's record of one lead does not tell."""
    kind, own = _kind(node), str(node.get("type", "")).lower()
    if not kind:
        last = own.rpartition(".")[2]
        return "langchain" not in own or last in ("code", "textclassifier", "sentimentanalysis", "guardrails") or last.startswith("vectorstore") and _parameters(node).get("mode") == "load"
    if kind in ("if", "filter", "splitInBatches", "stopAndError"):      # drawn as a branch, so the record tells
        return False
    # n8n adds the empty item of "always output data" only when no lead at all had a result.
    return kind in _BRANCHES or not _passes_on({**node, "onError": "", "alwaysOutputData": False})     # a Switch hands on nothing when no rule fits, a lookup when it finds nothing


def _leads(links: dict[str, list[list[str]]], start: str, end: str) -> bool:
    seen, queue = set(), [start]
    while queue:
        n = queue.pop()
        if n not in seen:
            seen.add(n)
            queue += [x for nexts in links.get(n, []) for x in nexts]
    return end in seen


def _cut(links: dict[str, list[list[str]]], runs: dict, nodes: dict[str, dict]) -> set[str]:
    """The steps that something was still on its way to when the execution stopped. One error ends all of n8n's branches."""
    feeds = [(b, a, i) for a, outs in links.items() for i, out in enumerate(outs) for b in out]
    took = set()
    for b, rows in runs.items():
        for r in rows or []:
            named = [s for s in r.get("source") or [] if isinstance(s, dict) and s.get("previousNode")]
            took |= {(b, str(s["previousNode"]), int(s.get("previousNodeOutput") or 0), int(s.get("previousNodeRun") or 0)) for s in named}
            into = [] if named else [(a, i) for x, a, i in feeds if x == b]
            if len(into) == 1:                      # after a crash n8n does not name it, but there is one way in
                took |= {(b, *into[0], n) for n in range(len(runs.get(into[0][0]) or ()))}
    way = {(b, a) for b, a, _ in feeds}
    moved = {(b, a) for b, a, _, _ in took if (b, a) not in way}          # a retry with a workflow that was changed since: the runs are from before
    new = {(b, a) for b, a in way if b not in runs and any(a == before and _leads(links, b, x) for x, before in moved)}
    queue = [b for b, a, i in feeds if (b, a) not in new for n, r in enumerate(runs.get(a) or []) if (b, a, i, n) not in took and _put_out({a: [r]}, a, i) != 0]

    def empty(name: str, output: int) -> bool:
        """Has this loop handed on all it was given, so that no other round comes?"""
        rows = runs.get(name) or []
        if not rows or _loops(nodes.get(name, {}), output, 1):
            return False
        given = _handed(runs, rows[0], [])
        return given is not None and sum(_put_out({name: [r]}, name, output) or 0 for r in rows) >= given

    out: set[str] = set()
    while queue:
        b = queue.pop()
        if b not in out:
            out.add(b)
            queue += [x for i, nexts in enumerate(links.get(b, [])) if not empty(b, i) for x in nexts]
    return out


def _several(workflow: dict, runs: dict, one: bool = False) -> set[str]:
    """The steps that work on more than one record. `one`: these are the runs of a single lead, so a loop is no sign of others. One that failed has no output to count, and in
    the first round of a loop every step has one item, so its own output does not tell."""
    links = _links(workflow)
    after = {a: {b for out in outs for b in out} for a, outs in links.items()}
    feeds: dict[str, list[tuple[str, int]]] = {}
    for a, outs in links.items():
        for i, out in enumerate(outs):
            for b in out:
                feeds.setdefault(b, []).append((a, i))

    inside = _looped(links)
    entries = [_handed(runs, r, feeds.get(n, [])) for n in inside for r in (runs.get(n) or [])[:1]
               if not any(isinstance(s, dict) and s.get("previousNode") in inside for s in r.get("source") or [])]
    loops = {str(n.get("name")) for n in workflow.get("nodes") or [] if isinstance(n, dict) and _kind(n) == "splitInBatches"}
    out = set() if one or entries and all(n == 1 for n in entries) else set(inside)      # a loop over one record is one record
    for name, rows in runs.items():
        for r in rows:
            outside = [s for s in r.get("source") or [] if isinstance(s, dict) and s.get("previousNode") not in inside] if one and name in loops else []
            n = _handed(runs, {**r, "source": outside} if outside else r, feeds.get(name, []))       # what one lead brought back into a loop is no second lead
            if n is None and feeds.get(name) and not r.get("data") or (n or 0) > 1:      # unknown, and it left nothing to count
                out.add(str(name))
    out |= {n for n, before in feeds.items() if n not in runs and any((_put_out(runs, a, i) or 0) > 1 for a, i in before)}
    nodes = {str(n.get("name")): n for n in workflow.get("nodes") or [] if isinstance(n, dict)}
    kinds = {name: _kind(n) for name, n in nodes.items()}
    for loop in [n for n in inside & out if kinds.get(n) == "splitInBatches"]:      # each round, whether or not it leads back to the loop
        done, outs = 0 if (nodes[loop].get("typeVersion") or 3) >= 3 else 1, links.get(loop, [])
        queue, seen = [b for i, nexts in enumerate(outs) if i != done for b in nexts], {loop}
        while queue:
            n = queue.pop()
            if n not in seen:
                seen.add(n)
                out.add(n)
                queue += () if kinds.get(n) == "aggregate" else after.get(n, ())
    queue = [n for n in out if kinds.get(n) != "aggregate"]
    while queue:                    # what did not run because of one of them would have been handed as many
        a = queue.pop()
        counted = set() if a in inside else {b for i, nexts in enumerate(links.get(a, [])) if _gave(runs, a, i) is not None for b in nexts}
        for b in after.get(a, set()) - counted:         # where n8n shows what it put out, that was counted above
            if b not in runs and b not in out:
                out.add(b)
                if kinds.get(b) != "aggregate":
                    queue.append(b)
    return out


def _step(name: str, runs: list[dict]) -> Step:
    items = [i for r in runs for i in _items(r)]
    starts = [t for t in (_when(r.get("startTime")) for r in runs) if t]
    ends = [t + timedelta(milliseconds=float(r.get("executionTime") or 0)) for t, r in ((_when(r.get("startTime")), r) for r in runs) if t]
    step = Step(name, REPORTED_SUCCESS, len(runs), items, None, min(starts, default=None), max(ends, default=None))
    for r in runs:
        status, raw = r.get("executionStatus"), r.get("error") or r.get("redactedError")
        if raw or status in ("error", "crashed"):
            step.state, step.error = FAILED, _error(raw)
            if status == "crashed" or isinstance(raw, dict) and raw.get("name") == "NodeCrashedError":
                step.error.code = CRASHED
        elif status in ("running", "new", "waiting", "unknown", "canceled") and step.state != FAILED:
            step.state = UNKNOWN
    # "Continue on fail" reports success and puts the error in the output.
    failed = next((i["error"] for i in items if i.get("error")), None)
    if failed and step.state == REPORTED_SUCCESS:
        step.state, step.error, step.by_item = FAILED, _error(failed), True
    return step


def _ended_by(nodes: dict[str, dict], runs: dict, steps: dict[str, Step]) -> str:
    """The step that ended the execution, if that can have been its purpose. One error ends all of
    n8n's branches, so a "Stop and Error" on one of them decides for the others too."""
    for name, step in steps.items():
        node = nodes.get(name, {})
        ended = any((r.get("error") or r.get("redactedError") or r.get("executionStatus") == "error") and not r.get("data") for r in runs.get(name) or [])
        if ended and not (step.error and step.error.code == CRASHED) and \
                (_kind(node) in ("stopAndError", *_OPAQUE) or not _kind(node)):            # of a node that is not n8n's own nothing is known
            return name
    return ""


def _loops(node: dict, output: int, else_: int) -> int:
    """A loop hands every item it is given on to its rounds. When it ends, or whether it starts over, is another matter."""
    if _kind(node) != "splitInBatches" or (_parameters(node).get("options") or {}).get("reset"):
        return else_
    return 0 if output == (1 if (node.get("typeVersion") or 3) >= 3 else 0) else else_


def _hands_on(node: dict, outputs: list[list[str]], output: int, one: bool) -> int:
    """Of a node that did not run, or did not end well: would it have handed on an item there? 0: for sure, 1: unless a request returned nothing, 2: it can choose not to."""
    if one and node.get("alwaysOutputData"):
        node = {**node, "alwaysOutputData": False}
    if node.get("disabled"):                    # n8n hands everything straight through, on the first output
        return 0
    likely = 2 if any(outputs[1:]) else 0 if _passes_on(node) else 1 if _fetches(node) and node.get("onError") != "continueErrorOutput" else 2
    return _loops(node, output, likely) if one else likely


def _feeds(workflow: dict, runs: dict, steps: dict[str, Step], one: bool, joins: Collection[tuple[str, str]]) -> dict[str, list[tuple[str, str]]]:
    """See `Execution.feeds`. Unlike `_due` it keeps every step that could choose, not one of them, and it looks at successful executions too."""
    nodes = {str(n.get("name")): n for n in workflow.get("nodes") or [] if isinstance(n, dict)}
    out: dict[str, list[tuple[str, str]]] = {}
    for name, outputs in _links(workflow).items():
        node = nodes.get(name, {})
        for i, nexts in enumerate(outputs[:1] if node.get("disabled") else outputs):
            gave = _gave(runs, name, i)
            says = (GIVEN if gave else AWAY) if gave is not None else OPEN if _hands_on(node, outputs, i, one) else PASSES
            for after in nexts:
                if after not in steps:
                    out.setdefault(after, []).append((name, SHARED if (name, after) in joins else says))
    return out


def _due(workflow: dict, runs: dict, steps: dict[str, Step], status: str, one: bool = False,
         joins: Collection[tuple[str, str]] = ()) -> tuple[set[str], dict[str, str], dict[str, str]]:
    """The nodes that did not run although the workflow was on its way to them when it stopped.
    Three groups: those certainly wanted; those behind a request that could also have returned
    nothing (with its name); and those behind a node that can choose not to go on, or did (with its
    name). An execution that ended well skipped its nodes on purpose.

    A node that ended well shows what it handed on, output by output: what follows an output with an
    item was next in line, what follows an empty one was not wanted. Of a node that failed or never
    ran only its type tells. After one that may have ended the execution on purpose nothing was.

    `one`: these are the runs of one lead of a batch. A loop hands each of its items on, and "always
    output data" says nothing: n8n adds the empty item only when no lead at all had a result.
    `joins`: links over which one item for all leads comes to a step. They do not tell that it was wanted for this one."""
    if status == "success":
        return set(), {}, {}
    links = _links(workflow)
    nodes = {str(n.get("name")): n for n in workflow.get("nodes") or [] if isinstance(n, dict)}
    stop = _ended_by(nodes, runs, steps)
    if stop:
        return set(), {}, {n: stop for n in nodes if n not in steps and not nodes[n].get("disabled")}
    found: dict[str, tuple[int, str]] = {}
    queues: tuple[list, list, list] = ([(name, "") for name in steps], [], [])
    for rank, queue in enumerate(queues):               # the certain ones first: a node reached twice counts as those
        while queue:
            name, culprit = queue.pop()
            node, outputs = nodes.get(name, {}), links.get(name) or []
            for i, nexts in enumerate(outputs[:1] if node.get("disabled") else outputs):
                gave = _gave(runs, name, i)
                now = max(rank, _hands_on(node, outputs, i, one) if gave is None else 0 if gave else 2)
                for after in nexts:
                    if (name, after) not in joins and after not in steps and (after not in found or now < found[after][0]):
                        found[after] = now, name if now > rank else culprit
                        queues[now].append((after, found[after][1]))
    found = {n: x for n, x in found.items() if not nodes.get(n, {}).get("disabled")}
    return {n for n, (r, _) in found.items() if r == 0}, {n: who for n, (r, who) in found.items() if r == 1}, {n: who for n, (r, who) in found.items() if r == 2}


def normalize(raw: dict, instance: str, one: bool = False, joins: Collection[tuple[str, str]] = ()) -> Execution:
    """One execution as the public API returns it -> `Execution`. One that is not in the
    documented shape is unreadable, which is never the same as "nothing happened"."""
    try:
        return _normalize(raw, instance, one, joins)
    except (TypeError, ValueError, AttributeError, KeyError, IndexError, OverflowError):
        try:
            started = when(raw.get("startedAt"))
        except ValueError:
            started = None
        return Execution("n8n", instance, str(raw.get("id") or ""), str(raw.get("workflowId") or ""), status="unknown", started_at=started,
                         retry_of=str(raw["retryOf"]) if raw.get("retryOf") else None, readable=False, why_unreadable="n8n sent it in a shape that is not the documented one")


def _normalize(raw: dict, instance: str, one: bool, joins: Collection[tuple[str, str]]) -> Execution:
    workflow = raw.get("workflowData") if isinstance(raw.get("workflowData"), dict) else {}
    nodes = [n for n in workflow.get("nodes") or [] if isinstance(n, dict) and not n.get("disabled")
             and not str(n.get("type", "")).endswith(".stickyNote")]
    status = raw.get("status") if raw.get("status") in STATUSES else "unknown"
    ex = Execution(connector="n8n", instance=instance, id=str(raw.get("id") or ""), workflow_id=str(raw.get("workflowId") or ""),
                   workflow_name=str(workflow.get("name") or ""), workflow_version=str(raw.get("workflowVersionId") or ""),
                   fingerprint=digest([[[n.get("name"), n.get("type"), n.get("parameters")] for n in nodes], workflow.get("connections")])[:16] if nodes else "",
                   status=status, created_at=when(raw.get("createdAt")), started_at=when(raw.get("startedAt")), stopped_at=when(raw.get("stoppedAt")),
                   retry_of=str(raw["retryOf"]) if raw.get("retryOf") else None,
                   retry_success_id=str(raw["retrySuccessId"]) if raw.get("retrySuccessId") else None,
                   known_steps=[str(n.get("name")) for n in nodes], raw=raw)
    settings = workflow.get("settings") if isinstance(workflow.get("settings"), dict) else {}
    ex.unsaved = " and ".join(word for word, key in (("successful", "saveDataSuccessExecution"), ("failed", "saveDataErrorExecution")) if settings.get(key) == "none")

    def unreadable(why: str) -> Execution:
        ex.readable, ex.why_unreadable = False, why
        return ex

    data = raw.get("data")
    result = data.get("resultData") if isinstance(data, dict) else None
    runs = result.get("runData") if isinstance(result, dict) else None
    if isinstance(runs, dict):
        ex.steps = {str(k): _step(str(k), list(v)) for k, v in runs.items() if v}
        ex.due, ex.likely, ex.blocked = _due(workflow, runs, ex.steps, status, one, joins)
        ex.feeds = _feeds(workflow, runs, ex.steps, one, joins)
        ex.leads_to = {str(n.get("name")): set() for n in workflow.get("nodes") or [] if isinstance(n, dict)}
        for name, outputs in _links(workflow).items():
            ex.leads_to.setdefault(name, set()).update(x for nexts in outputs for x in nexts)
        ex.ended_by = "" if status == "success" else _ended_by({str(n.get("name")): n for n in nodes}, runs, ex.steps)
        ex.several = _several(workflow, runs, one)
        ex.cut = set() if status == "success" else _cut(_links(workflow), runs, {str(n.get("name")): n for n in nodes})
        ex.looped = _looped(_links(workflow))
        ex.makes = {str(n.get("name")): made for n in nodes if (made := _makes(n))}
        ex.gives_owner = {str(n.get("name")): gives for n in nodes if (gives := _gives_owner(n)) is not None}
        ex.looks_up_owner = {n for n in ex.gives_owner if "{{" in (_owner_field(next(x for x in nodes if str(x.get("name")) == n)) or "")}
        ex.asks = {str(n.get("name")) for n in nodes if _ASKS.search(str(_parameters(n).get("operation") or ""))}
        ex.instead, ex.beside = _instead({str(n.get("name")): n for n in nodes}, _links(workflow), runs, ex.steps, status != "success")
        by_name = {str(n.get("name")): n for n in nodes}
        ex.sent_back = {n for n in ex.steps if by_name.get(n, {}).get("onError") == "continueErrorOutput" and any(
            len(main) > 1 and main[-1] for r in runs[n] if isinstance(main := (r.get("data") or {}).get("main"), list))}          # that output is the last one
        ex.before = _before(by_name, _links(workflow))
        wrote = {n for n in ex.steps if n in by_name and (_writes(by_name[n]) is not None or _makes(by_name[n]))}
        ex.saves = {n: way == "upsert" and not wrote - {n} for n, x in by_name.items() if (way := _saves_contact(x))}
        ex.on_error = status in ("error", "crashed") and bool(settings.get("errorWorkflow"))
        for name in ex.several & set(ex.steps):
            ex.steps[name].several = True
        for n in nodes:
            if str(n.get("name")) in ex.steps and (_kind(n) in _OPAQUE or "langchain" in str(n.get("type"))):
                ex.steps[str(n.get("name"))].opaque = True
            # A disabled step, and a "send and wait" one whose time ran out, hand on what they were given. An error in it
            # may be that of an earlier step, so it does not say that this one did nothing.
            if (n.get("disabled") or str(n.get("name")) in ex.asks) and str(n.get("name")) in ex.steps \
                    and not any(r.get("error") or r.get("redactedError") for r in runs[str(n.get("name"))]):
                ex.steps[str(n.get("name"))].opaque = True
            s = ex.steps.get(str(n.get("name")))
            if s and s.by_item and (not _kind(n) or len(ex.makes.get(s.name, ())) == len(CREATES)):       # it may hand back what it was given, and an older error in it
                s.passes = any(x is not s and x.error == s.error and x.started_at and s.started_at and x.started_at <= s.started_at for x in ex.steps.values())
            if s and s.by_item and (_kind(n) in _HANDS_ON or _starts(n)):
                s.handed = _starts(n) or not (n.get("continueOnFail") or str(n.get("onError", "")).startswith("continue")) or any(
                    x is not s and x.error and s.error and s.error.message in x.error.message and x.started_at and s.started_at and x.started_at <= s.started_at for x in ex.steps.values())
            if n.get("retryOnFail") and str(n.get("name")) in ex.steps:
                ex.steps[str(n.get("name"))].retried = True
    if raw.get("dataTooLargeToDisplay"):
        return unreadable("n8n left the detail out because it is larger than EXECUTIONS_DATA_MAX_DISPLAY_SIZE")
    if isinstance(data, dict) and (data.get("redactionInfo") or {}).get("isRedacted"):
        return unreadable("n8n redacted the detail (the workflow's redaction policy)")
    if not isinstance(runs, dict):
        return unreadable("n8n has no saved detail for it (check the workflow's save settings)")
    if not nodes:
        return unreadable("n8n did not return the workflow it ran")
    if status == "error" and not ex.steps:
        return unreadable("n8n says it failed, but kept no record of any step")
    if any(i == {_PLACEHOLDER: True} for s in ex.steps.values() for i in s.items):
        return unreadable("n8n crashed, and kept only placeholders for what the steps produced "
                          "(turn on `Save execution progress` in the workflow's settings)")
    start = data.get("startData") if isinstance(data.get("startData"), dict) else {}
    if start.get("destinationNode") or start.get("runNodeFilter"):
        return unreadable("it ran only a part of the workflow, from the editor, so what is missing does not say that anything went wrong")
    pinned = result.get("pinData") or (workflow.get("pinData") if raw.get("mode") in _TESTS else None)
    if isinstance(pinned, dict) and any(pinned.values()):
        ex.pinned = True
        return unreadable("it is a test run from the editor with pinned data, which is not what the steps really produced")
    return ex


class N8nEvidence(EvidenceSource):
    name = "n8n"

    def __init__(self, base_url: str, api_key: str, session: Any = None, timeout: int = 30):
        self.base = base_url.rstrip("/")
        try:
            parts = urlsplit(self.base)
            usable = parts.scheme in ("http", "https") and parts.hostname and "@" not in parts.netloc and not parts.query and parts.port != 0
        except ValueError:
            usable = False
        if not usable:
            raise DexraflowError("DX102", "N8N_API_URL is not a web address such as https://n8n.example.com/api/v1")
        if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise DexraflowError("DX102", "N8N_API_URL must start with https://, so that the API key is not sent in the open")
        self.instance = parts.netloc
        self._timeout, self._s = timeout, session or http.own_session()
        self._s.headers.update({"X-N8N-API-KEY": hide(api_key), "Accept": "application/json"})

    @classmethod
    def from_env(cls) -> "N8nEvidence":
        url, key = os.environ.get("N8N_API_URL", "").strip(), os.environ.get("N8N_API_KEY", "").strip()
        if not url or not key:
            raise DexraflowError("DX102", "Set N8N_API_URL and N8N_API_KEY in .env (see docs/recovery/README.md)",
                                 fix="Create an n8n API key with the scopes execution:read and execution:list. "
                                     "To see the whole flow without an account, run `dexraflow recovery demo`.")
        return cls(url, key)

    def _get(self, path: str, params: dict) -> dict:
        try:                                            # a redirect could carry the key to another server
            r = http.send(lambda: self._s.request("GET", f"{self.base}{path}", params=params, timeout=self._timeout, allow_redirects=False))
        except http.Unreachable as e:
            raise EvidenceUnavailable(f"Could not reach n8n at {self.instance} ({e.reason})", "DX501") from e
        except requests.RequestException as e:          # the answer broke off half-way
            raise EvidenceUnavailable(f"The answer of n8n at {self.instance} did not arrive whole", "DX501") from e
        if r.status_code in (401, 403):
            why = "rejected the API key" if r.status_code == 401 else "says the API key lacks a permission"
            raise EvidenceUnavailable(f"n8n {why} (HTTP {r.status_code})", "DX206")
        if r.status_code == 404:
            raise EvidenceUnavailable("n8n does not have that execution. It may have been pruned, never saved, or belong to another project",
                                      cause="n8n deletes finished executions after 14 days by default, and a workflow can be set not to save them.",
                                      fix="Check the id in n8n. Without the execution there is no evidence, so nothing can be recovered from it.")
        if r.status_code == 429:
            raise EvidenceUnavailable("n8n is limiting requests and kept doing so", "DX401")
        if r.status_code == 400 and {"startedAfter", "status"} & set(params):
            raise EvidenceUnavailable("n8n refused to list executions by their start time or state (HTTP 400)", "DX603",
                                      fix="Update n8n: older versions do not have these filters in their API. Tested with 2.50.21.")
        if r.status_code != 200:
            raise EvidenceUnavailable(f"n8n answered HTTP {r.status_code}", "DX501" if r.status_code >= 500 else "DX603")
        try:
            body = http.answer(r)
        except ValueError:
            body = None
        except RecursionError as e:                     # Python 3.10 and 3.11 stop at about 1,000 levels
            raise EvidenceUnavailable("n8n sent an execution whose data is nested too deep to be read") from e
        if not isinstance(body, dict):
            raise EvidenceUnavailable("n8n sent an answer that is not the documented JSON. Check that N8N_API_URL ends in /api/v1")
        return body

    def check(self) -> None:
        """Raises when this key does not open this n8n."""
        if not isinstance(self._get("/executions", {"limit": 1, "includeData": "false"}).get("data"), list):
            raise EvidenceUnavailable("n8n sent a list of executions without its rows")

    def execution(self, execution_id: str) -> Execution:
        if not str(execution_id).isdigit():
            raise DexraflowError("DX602", f"{str(execution_id)[:40]!r} is not an n8n execution id. It is a number, shown in the execution's address")
        body = self._get(f"/executions/{execution_id}", {"includeData": "true"})
        if str(body.get("id")) != str(execution_id):
            raise EvidenceUnavailable("n8n answered with another execution than the one asked for")
        return normalize(body, self.instance)

    def executions(self, workflow_id: str, since: datetime, limit: int, detail: bool = False) -> Listing:
        """The executions since then, newest first. n8n's list leaves out what is running. An
        execution can move on between two requests, so they are made in the order it moves: waiting,
        queued, running, and the list last. It is then in at least one of the answers."""
        after = {"startedAfter": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")}
        lists = [self._page_through({"workflowId": workflow_id, "status": status, **({} if status == "new" else after)}, limit, detail)
                 for status in _UNFINISHED]                 # one that is queued has no start yet
        going = [e for x in lists for e in x.executions if e.started_at is None or e.started_at >= since]
        out = self._page_through({"workflowId": workflow_id, **after}, limit, detail)
        out.complete = out.complete and all(x.complete for x in lists)
        there = {e.id for e in out.executions}
        out.executions = [e for e in {e.id: e for e in going}.values() if e.id not in there] + out.executions
        return out

    def _page_through(self, only: dict, limit: int, detail: bool) -> Listing:
        out, cursor, size, seen = Listing(), None, DETAIL_PAGE if detail else PAGE, set()
        while True:
            params = {**only, "limit": min(size, limit), "includeData": "true" if detail else "false"}
            if cursor:
                params["cursor"] = cursor
            body = self._get("/executions", params)
            rows = body.get("data")
            if not isinstance(rows, list):
                raise EvidenceUnavailable("n8n sent a list of executions without its rows")
            if not all(isinstance(r, dict) and str(r.get("id")).isdigit() for r in rows):
                raise EvidenceUnavailable("n8n sent a list of executions with unreadable rows")
            for r in rows:
                e = normalize(r, self.instance)
                e.raw = e.raw if e.retry_of else {}          # only the retries of one run are taken apart from a list. Up to 1,000 whole records would fill the memory
                out.executions.append(e)
            cursor = body.get("nextCursor")
            if cursor and (cursor in seen or len(seen) >= MAX_PAGES):
                raise EvidenceUnavailable("n8n repeated a page of the list of executions, or never ended it")
            seen.add(cursor)
            if len(out.executions) >= limit:
                out.complete = not cursor and len(out.executions) <= limit
                out.executions = out.executions[:limit]
                return out
            if not cursor:
                return out
