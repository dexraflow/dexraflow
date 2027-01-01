"""A recovery policy: which correction may be proposed for which workflow, and from which value.

A policy is separate from the reliability contracts (promises), which only read. It is data: it
holds no code, no expression and no template. Anything unknown, ambiguous or unsafe is refused
with its line, so a typing mistake can never widen what may be written.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import yaml

from ..config import ConfigError
from ..rules_check import Problem
from .model import ACTIONS, ENROLL, MESSAGE, OWNER, TASK, UPDATE, digest

NAME = re.compile(r"[a-z][a-z0-9_]{0,99}")
PATH = re.compile(r"([a-z][a-z0-9_]*)((?:\.[A-Za-z0-9_-]+(?: [A-Za-z0-9_][A-Za-z0-9_-]*)*)+)")          # a field of a form can have a name such as First name
SUBJECT_KEYS = ("hubspot_contact_id", "email", "contact_property")
MODES = ("approval_required", "read_only")
LEAVE_OUT, KEEP_THEIRS = "leave_out", "keep_theirs"
TYPES = ("string", "number", "boolean")
HOW = {"is": "is", "is_not": "is not", "one_of": "is one of", "at_least": "is at least", "at_most": "is at most", "filled": "is"}       # what `only_when` can ask -> in words
CHANNEL = re.compile(r"[CG][A-Z0-9]{7,20}")          # a Slack channel's id. Not a name, a person or a direct message
LABEL = re.compile(r"[^\W_][\w ./-]{0,39}")
CAMPAIGN = re.compile(r"cam_[A-Za-z0-9]{6,40}")      # a lemlist campaign's id, not its name
VARIABLE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}")
# What decides who a lead is, whose it is, or what lemlist keeps for itself. These are never set.
NOT_VARIABLES = {"email", "campaign", "campaignid", "contactid", "contactowner", "crmid", "linkedinurl", "salesnavurl", "linkedinurlsalesnav", "picture",
                 "ispaused", "state", "status", "dexraflowrecovery"}
MAX_WORDS, MAX_LINES = 200, 10
MOST_DAYS = 365                               # until a task is due
MOST_NESTED = 12                              # lists and settings inside of each other. A policy needs 5, and reading takes ever longer with each
LONGEST_NAME = 300                           # characters of the name of one setting. Each name holds those around it, so long ones take all the memory
MOST_PROBLEMS = 100                          # that are told about one text
MAX_BATCH = 1000                              # leads in one execution
# Never set by a recovery: identity, system fields, the owner (it has its own action), and the
# lifecycle stage, which HubSpot only lets an integration move forward.
RESERVED = {"email", "hs_object_id", "hubspot_owner_id", "createdate", "lastmodifieddate", "lifecyclestage",
            "hs_additional_emails", "hs_merged_object_ids"}
TOP = ("policy", "version", "mode", "workflow", "sources", "subject", "outcome", "preconditions", "recovery")


class PolicyError(ConfigError):
    code = "DX106"
    cause = fix = ""                          # empty: what the catalog says for the code


@dataclass(frozen=True)
class Ref:
    """`source.qualification_score`: a value in the output of a named step."""
    source: str
    path: tuple[str, ...]
    may_be_empty: bool = False                # `when_empty: leave_out`
    fixed: str = ""                           # `value`: the same words for every lead. Then there is no source

    def text(self) -> str:
        return "the fixed value" if self.fixed else ".".join((self.source, *self.path))


@dataclass(frozen=True)
class FieldRule:
    name: str
    ref: Ref
    type: str = "string"
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    one_of: tuple[str, ...] = ()
    keep_changed: bool = False                # `when_changed: keep_theirs`
    keep_filled: bool = False                 # `when_filled: keep_theirs`


@dataclass(frozen=True)
class Condition:
    """One line of `only_when`: a value of the lead, and what it has to be."""
    ref: Ref
    how: str                                  # one of HOW
    want: tuple[str | bool | Decimal, ...]    # several only for `one_of`

    def text(self) -> str:
        if self.how == "filled":
            return "is filled" if self.want[0] else "is empty"
        return f"{HOW[self.how]} " + ", ".join(str(x).lower() if isinstance(x, bool) else format(x, "f") if isinstance(x, Decimal) else x for x in self.want)


@dataclass(frozen=True)
class OnlyWhen:
    """The team's own rule for a step that is done only for some leads."""
    decided_at: tuple[str, ...]               # the steps of the workflow that decide it
    all: tuple[Condition, ...]                # each has to hold


@dataclass(frozen=True)
class OwnerRule:
    step: str
    ref: Ref                                  # the owner id itself, or the value to route by
    routes: tuple[tuple[str, str], ...] = ()  # value -> owner id; empty when ref is the owner id
    only_when: OnlyWhen | None = None
    otherwise: str = ""                       # the owner id for a value that no route names


@dataclass(frozen=True)
class TaskRule:
    step: str
    subject: str                              # fixed words, or "" with `parts`
    body: str = ""
    only_when: OnlyWhen | None = None
    parts: tuple[Ref, ...] = ()               # `subject_parts`: fixed words and values of the lead, in this order
    due_in_days: int | None = None            # counted from the moment it is made. None: the policy does not say, and it is due at once


@dataclass(frozen=True)
class MessageRule:
    step: str
    channel: str
    text: str                                 # fixed words, the first line of the message
    about: Ref                                # what tells which lead a message is about
    include: tuple[tuple[str, Ref], ...] = () # label -> value, one line each
    only_when: OnlyWhen | None = None


@dataclass(frozen=True)
class EnrollmentRule:
    step: str
    campaign: str
    email: Ref
    include: tuple[tuple[str, Ref], ...] = () # the campaign's variable -> value
    only_when: OnlyWhen | None = None


@dataclass(frozen=True)
class Policy:
    name: str
    version: int
    mode: str
    connector: str
    workflow_id: str
    fingerprint: str | None
    sources: dict[str, str]                   # name -> step
    subject_key: str
    subject_ref: Ref
    subject_property: str
    correlation: Ref | None
    update_step: str | None
    fields: tuple[FieldRule, ...]
    owner: OwnerRule | None
    task: TaskRule | None
    preconditions: tuple[tuple[str, str], ...]
    allowed_actions: tuple[str, ...]
    allowed_fields: tuple[str, ...]
    max_attempts: int
    approval_expiry_minutes: int
    settle_minutes: int
    correct_mapping: bool
    digest: str = ""
    path: str = field(default="", compare=False)
    message: MessageRule | None = None
    enrollment: EnrollmentRule | None = None
    check_successful: bool = False             # look also at executions that n8n calls successful: did they do what `outcome` says?
    max_batch_size: int = 1                   # how many leads one execution may have. 1: an execution with several is left to a person
    accept_failures_of: tuple[str, ...] = ()  # steps outside of `outcome` that may fail without anybody having to look, and without holding anything back
    only_when: OnlyWhen | None = None         # for `fields`. The others have their own
    expect_run_every_hours: int = 0           # the longest time the workflow may be quiet. 0: nothing is expected. See `lastrun`

    def kinds(self) -> list[str]:
        """In the order they are done. People are told last, when the record is right."""
        return [k for k, on in ((UPDATE, self.fields), (OWNER, self.owner), (TASK, self.task), (ENROLL, self.enrollment), (MESSAGE, self.message)) if on]

    def step_for(self, kind: str) -> str:
        return {UPDATE: self.update_step, OWNER: self.owner and self.owner.step, TASK: self.task and self.task.step,
                ENROLL: self.enrollment and self.enrollment.step, MESSAGE: self.message and self.message.step}[kind] or ""

    def only_when_for(self, kind: str) -> OnlyWhen | None:
        rule = {UPDATE: self, OWNER: self.owner, TASK: self.task, ENROLL: self.enrollment, MESSAGE: self.message}[kind]
        return rule.only_when if rule else None


# ---------------------------------------------------------------- reading
class _Loader(yaml.SafeLoader):
    """Safe YAML that refuses a key given twice: the last one would win silently."""


def _mapping(loader: _Loader, node: yaml.MappingNode, deep: bool = False) -> dict:
    seen = set()
    for key, _ in node.value:
        if key.value in seen:
            raise yaml.constructor.ConstructorError(None, None, f"`{key.value}` is given twice", key.start_mark)
        seen.add(key.value)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


class _Enough(Exception):
    """So many problems were found that no more are looked for."""


def _lines(node: Any, prefix: str = "") -> dict[str, int]:
    out: dict[str, int] = {}
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if not isinstance(key.value, str):
                raise TypeError("a list cannot be a name")
            if len(key.value) > LONGEST_NAME:
                raise yaml.constructor.ConstructorError(None, None, f"a name has more than {LONGEST_NAME} characters", key.start_mark)
            name = f"{prefix}{key.value}"
            out[name] = key.start_mark.line + 1
            out.update(_lines(value, name + "."))
    elif isinstance(node, yaml.SequenceNode):
        for i, value in enumerate(node.value, 1):
            if isinstance(value, yaml.MappingNode):
                out[f"{prefix}{i}"] = value.start_mark.line + 1
                out.update(_lines(value, f"{prefix}{i}."))
    return out


def problems(text: str) -> list[Problem]:
    return _read(text)[1]


@lru_cache(maxsize=256)         # over all customers of a server. An event asks for every policy of its customer
def parse(text: str, path: str = "policy.yaml") -> Policy:
    """The policy in this text. The same text is read once: a batch asks for it again for each lead."""
    policy, found = _read(text, path)
    if policy is None:
        more = f" (and {len(found) - 1} more)" if len(found) > 1 else ""
        err = PolicyError(found[0].text(path or "The policy") + more)
        err.problems = found
        raise err
    return policy


def load(path: Path | str) -> Policy:
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        gone = isinstance(e, FileNotFoundError)
        err = PolicyError(f"There is no recovery policy {path}" if gone else f"The recovery policy {path} cannot be read ({type(e).__name__})")
        err.cause = "No file has this name. A name without a folder is looked for in the folder you are in." if gone else "It is a folder, you may not open it, or it is not text in UTF-8."
        err.fix = ("Check the name and the folder. To write a policy, start from one of the examples in docs/recovery/README.md." if gone else
                   "Check that it is a text file in UTF-8 that you may read.")
        raise err from e
    return parse(text, str(path))


class PolicyElsewhere(PolicyError):
    """The plan was made with a policy that is not a file, such as one in a server's database."""


class PolicyFiles:
    """Where the policy of a plan is found again when it is approved and applied: in its file. A plan holds the path."""

    def newest(self, meant: dict) -> Policy:
        """The policy as it stands now. The caller compares it with `meant["digest"]`: a changed one stops the plan."""
        if not meant["path"]:
            raise PolicyElsewhere(f"The recovery policy {meant['name']} is not in a file here")
        return load(meant["path"])

    def used(self, meant: dict) -> Policy:
        """The policy a plan was made with, only to look at what an interrupted plan did. A file holds no older version."""
        return self.newest(meant)


class PolicyVersions(PolicyFiles):
    """Policies that are texts, not files, such as in a database. `newest_text` gives the newest version of a policy by
    its name, or None when it is switched off. `text_of` gives any version by its digest, or None."""

    def __init__(self, newest_text: Callable[[str], str | None], text_of: Callable[[str], str | None]):
        self._newest, self._text_of = newest_text, text_of

    def newest(self, meant: dict) -> Policy:
        return self._parse(self._newest(meant["name"]), meant, "is switched off")

    def used(self, meant: dict) -> Policy:
        return self._parse(self._text_of(meant["digest"]), meant, "is not stored any more")

    @staticmethod
    def _parse(text: str | None, meant: dict, gone: str) -> Policy:
        if text is None:
            raise PolicyError(f"The recovery policy {meant['name']} {gone}")
        return parse(text, "")


def _read(text: str, path: str = "") -> tuple[Policy | None, list[Problem]]:
    try:
        return _read_policy(text, path)
    except (RecursionError, ValueError, TypeError, OverflowError):
        return None, [Problem(None, "", "the file cannot be read (nested too deeply, or a number is too large)")]


def _read_policy(text: str, path: str) -> tuple[Policy | None, list[Problem]]:
    out: list[Problem] = []
    try:
        return _checked(text, path, out)
    except _Enough:
        return None, sorted(out, key=lambda p: (p.line or 0, p.field))


def _checked(text: str, path: str, out: list[Problem]) -> tuple[Policy | None, list[Problem]]:
    try:
        nested = 0
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            nested += isinstance(event, yaml.CollectionStartEvent) - isinstance(event, yaml.CollectionEndEvent)
            if nested > MOST_NESTED:                       # thousands of open brackets would take minutes
                return None, [Problem(event.start_mark.line + 1, "", "the file cannot be read (nested too deeply)")]
            if isinstance(event, yaml.AliasEvent):         # a few lines of these can grow without end
                return None, [Problem(event.start_mark.line + 1, "", "references (* and &) are not supported. Write the value out")]
        lines = _lines(yaml.compose(text, Loader=yaml.SafeLoader))
        data = yaml.load(text, Loader=_Loader)      # noqa: S506 - a SafeLoader that also refuses double keys
    except (yaml.YAMLError, TypeError, ValueError) as e:
        mark, why = getattr(e, "problem_mark", None), getattr(e, "problem", None) or "not valid YAML"
        return None, [Problem(mark.line + 1 if mark else None, "", f"the file cannot be read ({why})" + (". Put the name in quotes" if "got '?'" in why else ""))]
    if not isinstance(data, dict):
        return None, [Problem(1, "", "the file must be a list of `name: value` settings")]

    def bad(name: str, message: str) -> None:
        at, part = None, name
        while part and at is None:                  # its own line, or that of what it belongs to
            at = lines.get(part)
            part = part.rpartition(".")[0]
        out.append(Problem(at, name, message))
        if len(out) >= MOST_PROBLEMS:
            raise _Enough

    def keys(d: Any, prefix: str = "") -> None:
        for k, v in d.items() if isinstance(d, dict) else ():
            if not isinstance(k, str):         # YAML reads 1 as a number, and no and on as true or false
                bad(prefix.rstrip("."), f"the name {k!r} must be in quotes")
            keys(v, f"{prefix}{k}.")

    keys(data)
    if out:
        return None, out

    def section(where: str, known: tuple[str, ...], required: tuple[str, ...] = (), source: Any = None) -> dict:
        d = data if where == "" else source
        dot = where + "." if where else ""
        if not isinstance(d, dict):
            bad(where, "must be a list of `name: value` settings, indented")
            return {}
        for k in d:
            if k not in known:
                close = difflib.get_close_matches(str(k), known, n=1)
                bad(f"{dot}{k}", "this is not a policy setting Dexraflow knows." + (f" Did you mean `{close[0]}`?" if close else ""))
        for k in required:
            if d.get(k) in (None, "", [], {}):
                bad(f"{dot}{k}", "is required")
        return d

    def words(where: str, v: Any) -> str:
        if isinstance(v, bool) or not isinstance(v, (str, int)) or not str(v).strip():
            bad(where, f"must be text, not {v!r}")
            return ""
        return str(v).strip()

    def whole(where: str, v: Any, lo: int, hi: int, default: int) -> int:
        if v is None:
            return default
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            bad(where, f"must be a whole number from {lo} to {hi}, not {v!r}")
            return default
        return v

    top = section("", TOP, ("policy", "version", "mode", "workflow", "sources", "subject", "outcome", "recovery"))
    name = str(top.get("policy") or "")
    if name and not NAME.fullmatch(name):
        bad("policy", "must be lower case letters, digits and underscores")
    version = whole("version", top.get("version"), 1, 10**6, 1)
    mode = top.get("mode")
    if mode is not None and mode not in MODES:
        bad("mode", f"must be {' or '.join(MODES)}. Unattended writing does not exist")

    wf = section("workflow", ("connector", "id", "fingerprint", "check_successful", "accept_failures_of", "expect_run_every_hours"), ("connector", "id"), top.get("workflow") or {})
    also = wf.get("check_successful", False)
    if not isinstance(also, bool):
        bad("workflow.check_successful", "must be true or false")
    quiet = whole("workflow.expect_run_every_hours", wf["expect_run_every_hours"] or 0, 1, 336, 0) if "expect_run_every_hours" in wf else 0
    if wf.get("connector") and wf["connector"] != "n8n":
        bad("workflow.connector", f"`{wf['connector']}` is not supported. Only n8n is")
    workflow_id = words("workflow.id", wf["id"]) if wf.get("id") else ""

    sources: dict[str, str] = {}
    raw = top.get("sources")
    for k, v in (raw if isinstance(raw, dict) else {}).items():
        if not NAME.fullmatch(str(k)):
            bad(f"sources.{k}", "a source name must be lower case letters, digits and underscores")
            continue
        sources[str(k)] = words(f"sources.{k}", v)
    if raw is not None and not isinstance(raw, dict):
        bad("sources", "must name the step each value comes from, such as `source: Score lead`")

    def ref(where: str, v: Any) -> Ref:
        m = PATH.fullmatch(v) if isinstance(v, str) else None
        if not m:
            bad(where, f"must be a source and a field, such as source.score, not {v!r}. Expressions are not supported")
            return Ref("", ("",))
        if m.group(1) not in sources:
            bad(where, f"`{m.group(1)}` is not listed under `sources`")
        path = tuple(m.group(2)[1:].split("."))
        if any(" " in x and x.split(" ")[-1] in sources for x in path[:-1]):           # lead.mobile or lead.phone
            bad(where, f"must be one source and one field, not {v!r}. Expressions are not supported")
        return Ref(m.group(1), path)

    def chosen(where: str, v: Any, word: str) -> bool:
        """A setting that has one word for an answer. Is it given?"""
        if v is not None and v != word:
            bad(where, f"can only be {word}, not {v!r}. Leave the setting out for anything else")
        return v == word

    def fixed(where: str, v: Any, kind: str = "string") -> str:
        """The same value for every lead. YAML reads 007 as 7 and yes as true, so words have to be in quotes."""
        if not isinstance(v, {"string": str, "number": (str, int, float), "boolean": (str, bool)}[kind]) or kind == "number" and isinstance(v, bool) or not str(v).strip():
            bad(where, f"must be {'text in quotes' if kind == 'string' else 'a ' + kind}, not {v!r}")
        elif "{{" in str(v) or "{%" in str(v):
            bad(where, "must be a fixed value: templates and expressions are not supported. Use a source for a value of the lead")
        elif len(str(v)) > MAX_WORDS:
            bad(where, f"must be at most {MAX_WORDS} characters")
        else:
            return str(v).strip()
        return ""

    def names(where: str, v: Any, known: tuple[str, ...] | None) -> list[str]:
        if v is None:
            return []
        if not isinstance(v, list) or any(not isinstance(x, str) for x in v):
            bad(where, "must be a list of names")
            return []
        for x in v:
            if known is not None and x not in known:
                bad(where, f"`{x}` is not an action that exists. Available: {', '.join(known)}")
        if len(set(v)) != len(v):
            bad(where, "names the same thing twice")
        return v

    def wanted_value(where: str, v: Any, how: str) -> str | bool | Decimal | None:
        """What a value is compared with. YAML reads 007 as 7 and yes as true: `_holds` then never takes another kind of value for a no."""
        number = isinstance(v, (int, float)) and not isinstance(v, bool)
        if how == "filled":
            if isinstance(v, bool):
                return v
            bad(where, "must be true or false")
        elif number and Decimal(str(v)).is_finite():
            return Decimal(str(v))
        elif how in ("at_least", "at_most"):
            bad(where, f"must be a number, not {v!r}")
        elif isinstance(v, bool):
            return v
        elif not isinstance(v, str) or not v.strip():
            bad(where, f"must be text in quotes, a number, true or false, not {v!r}" + (". For an empty value use `filled: false`" if v in (None, "") else ""))
        elif "{{" in v or "{%" in v:
            bad(where, "must be a fixed value: templates and expressions are not supported")
        elif v != v.strip() or len(v) > MAX_WORDS:
            bad(where, f"must be at most {MAX_WORDS} characters, without spaces at its start or end")
        else:
            return v
        return None

    def only_when(where: str, of: dict) -> OnlyWhen | None:
        """For whom the step is done. Not a formula: a list of plain comparisons, and every one has to hold."""
        if "only_when" not in of:
            return None
        where += ".only_when"
        w = section(where, ("decided_at", "all"), ("decided_at", "all"), of["only_when"])
        at = [x.strip() for x in names(f"{where}.decided_at", w.get("decided_at"), None)]
        if not all(at):
            bad(f"{where}.decided_at", "has an empty name")
        if str(of.get("step") or "").strip() in at:
            bad(f"{where}.decided_at", "names the step itself. Name the steps before it that decide whether it runs")
        rows, conditions = w.get("all"), []
        if rows and (not isinstance(rows, list) or len(rows) > MAX_LINES):
            bad(f"{where}.all", f"must be a list of at most {MAX_LINES} lines, such as - {{value: source.score, at_least: 80}}")
            rows = []
        for i, row in enumerate(rows or (), 1):
            line = f"{where}.all.{i}"
            x = section(line, ("value", *HOW), ("value",), row)
            how = [k for k in HOW if k in x]
            if len(how) != 1:
                bad(line, f"needs exactly one of {', '.join(HOW)}" + (". Write a second line for the second one" if how else ""))
                continue
            v = x[how[0]]
            if how[0] == "one_of" and (not isinstance(v, list) or not v):
                bad(f"{line}.one_of", "must be a list of the values that count")
                continue
            want = [wanted_value(f"{line}.{how[0]}", y, how[0]) for y in (v if how[0] == "one_of" else [v])]
            conditions.append(Condition(ref(f"{line}.value", x["value"]) if x.get("value") else Ref("", ("",)), how[0], tuple(y for y in want if y is not None)))
        return OnlyWhen(tuple(at), tuple(conditions))

    sub = section("subject", ("key", "from", "property", "correlation"), ("key", "from"), top.get("subject") or {})
    if sub.get("key") and sub["key"] not in SUBJECT_KEYS:
        bad("subject.key", f"must be one of {', '.join(SUBJECT_KEYS)}")
    if sub.get("key") == "contact_property" and not sub.get("property"):
        bad("subject.property", "is required with `key: contact_property`: the HubSpot property that holds your id")
    if sub.get("property") and sub.get("key") != "contact_property":
        bad("subject.property", "is only used with `key: contact_property`")
    if sub.get("property") and not NAME.fullmatch(str(sub["property"])):
        bad("subject.property", "is not a HubSpot property name")
    subject_ref = ref("subject.from", sub.get("from")) if sub.get("from") else Ref("", ("",))
    correlation = ref("subject.correlation", sub["correlation"]) if sub.get("correlation") else None

    o = section("outcome", ("destination", "object", "step", "only_when", "required_fields", "owner", "task", "enrollment", "message"), ("destination", "object"),
                top.get("outcome") or {})
    if o.get("destination") and o["destination"] != "hubspot":
        bad("outcome.destination", f"`{o['destination']}` is not supported. Only hubspot is")
    if o.get("object") and o["object"] != "contact":
        bad("outcome.object", f"`{o['object']}` is not supported. Only contact is")
    fields: list[FieldRule] = []
    rf = o.get("required_fields")
    if rf is not None and not isinstance(rf, dict):
        bad("outcome.required_fields", "must be a list of HubSpot properties, each with `expected_from`")
    for k, v in (rf if isinstance(rf, dict) else {}).items():
        where = f"outcome.required_fields.{k}"
        is_fixed = isinstance(v, dict) and "value" in v
        spec = section(where, ("expected_from", "value", "when_empty", "when_changed", "when_filled", "type", "min", "max", "one_of"), () if is_fixed else ("expected_from",), v)
        if not NAME.fullmatch(str(k)):
            bad(where, "is not a HubSpot property name")
        elif k in RESERVED or (str(k).startswith("hs_") and k != "hs_lead_status"):
            bad(where, f"`{k}` may not be set by a recovery" + (". Use `outcome.owner`" if k == "hubspot_owner_id" else ""))
        kind = spec.get("type", "string")
        if kind not in TYPES:
            bad(f"{where}.type", f"must be one of {', '.join(TYPES)}")
        limits: dict[str, Decimal | None] = {"min": None, "max": None}
        for side in limits:
            if spec.get(side) is not None:
                if kind != "number" or isinstance(spec[side], bool) or not isinstance(spec[side], (int, float)) or not Decimal(str(spec[side])).is_finite():
                    bad(f"{where}.{side}", "must be a number, and needs `type: number`")
                else:
                    limits[side] = Decimal(str(spec[side]))
        one = spec.get("one_of")
        if one is not None and (not isinstance(one, list) or not one or any(isinstance(x, (dict, list, bool)) or x is None for x in one)):
            bad(f"{where}.one_of", "must be a list of the values that are allowed")
            one = None
        allowed_values = []
        for x in one or ():
            try:
                allowed_values.append(normalize(x, str(kind)))         # so that 87.0 here allows 87
            except ValueProblem as e:
                bad(f"{where}.one_of", f"{str(x)[:40]!r} {e}")
        leave = chosen(f"{where}.when_empty", spec.get("when_empty"), LEAVE_OUT)
        keep = [chosen(f"{where}.{w}", spec.get(w), KEEP_THEIRS) for w in ("when_changed", "when_filled")]
        if is_fixed and spec.get("expected_from"):
            bad(where, "needs either `expected_from` or `value`, not both")
        if is_fixed and leave:
            bad(f"{where}.when_empty", "is only used with `expected_from`: a fixed value is never empty")
        source = Ref("", (), fixed=fixed(f"{where}.value", spec["value"], kind if kind in TYPES else "string")) if is_fixed else None
        if not is_fixed and spec.get("expected_from"):
            source = replace(ref(f"{where}.expected_from", spec["expected_from"]), may_be_empty=leave)
        if source:
            fields.append(FieldRule(str(k), source, str(kind), limits["min"], limits["max"], tuple(allowed_values), *keep))
            if source.fixed and kind in TYPES:
                try:
                    checked(source.fixed, fields[-1])
                except ValueProblem as e:
                    bad(f"{where}.value", str(e))
    if fields and not o.get("step"):
        bad("outcome.step", "is required with `required_fields`: the n8n node that should have written them")
    if o.get("step") and not rf:
        bad("outcome.step", "is only used with `required_fields`")
    if "only_when" in o and not rf:
        bad("outcome.only_when", "is only used with `required_fields`. An owner, a task, an enrollment and a message each have their own")
    fields_when = only_when("outcome", o)

    owner = None
    if o.get("owner") is not None:
        w = section("outcome.owner", ("step", "only_when", "expected_from", "route_by", "routes", "otherwise"), ("step",), o["owner"])
        if bool(w.get("expected_from")) == bool(w.get("route_by")):
            bad("outcome.owner", "needs either `expected_from` (the owner id) or `route_by` with `routes`, not both")
        routes: list[tuple[str, str]] = []
        if w.get("route_by"):
            if not isinstance(w.get("routes"), dict) or not w["routes"]:
                bad("outcome.owner.routes", "must list each value with one HubSpot owner id")
            else:
                routes = [(str(a), words(f"outcome.owner.routes.{a}", b)) for a, b in w["routes"].items()]
        elif w.get("routes"):
            bad("outcome.owner.routes", "is only used with `route_by`")
        otherwise = words("outcome.owner.otherwise", w["otherwise"]) if "otherwise" in w else ""
        if "otherwise" in w and not w.get("route_by"):
            bad("outcome.owner.otherwise", "is only used with `route_by`")
        elif otherwise and not otherwise.isdigit():
            bad("outcome.owner.otherwise", "must be one HubSpot owner id, such as \"103\"")
        src = w.get("expected_from") or w.get("route_by")
        if src and w.get("step"):
            owner = OwnerRule(words("outcome.owner.step", w["step"]), ref("outcome.owner.route_by" if routes else "outcome.owner.expected_from", src), tuple(routes), only_when("outcome.owner", w), otherwise)

    def included(where: str, v: Any, name: re.Pattern, what: str) -> list[tuple[str, Ref]]:
        if v is not None and (not isinstance(v, dict) or len(v) > MAX_LINES):
            bad(where, f"must be a list of at most {MAX_LINES} names, each with a value such as source.score")
            return []
        for k in v or {}:
            if not name.fullmatch(str(k)):
                bad(f"{where}.{k}", what)
        return [(str(k), entry(f"{where}.{k}", x)) for k, x in (v or {}).items()]

    def entry(where: str, v: Any) -> Ref:
        """`source.field`, or the longer way to write it, which can say more."""
        if not isinstance(v, dict):
            return ref(where, v)
        spec = section(where, ("from", "value", "when_empty"), () if "value" in v else ("from",), v)
        leave = chosen(f"{where}.when_empty", spec.get("when_empty"), LEAVE_OUT)
        if "value" not in v:
            return replace(ref(f"{where}.from", v["from"]), may_be_empty=leave) if v.get("from") else Ref("", ("",))
        for k in ("from", "when_empty"):
            if k in v:
                bad(f"{where}.{k}", "is not used together with `value`, which is the same for every lead")
        return Ref("", (), fixed=fixed(f"{where}.value", v["value"]))

    task = None
    if o.get("task") is not None:
        in_parts = isinstance(o["task"], dict) and "subject_parts" in o["task"]
        t = section("outcome.task", ("step", "only_when", "subject", "subject_parts", "body", "due_in_days"), ("step", "subject_parts" if in_parts else "subject"), o["task"])
        if in_parts and "subject" in t:
            bad("outcome.task.subject", "needs either `subject` or `subject_parts`, not both")
        rows, parts = t.get("subject_parts"), []
        if in_parts and (not isinstance(rows, list) or not 1 <= len(rows) <= MAX_LINES):
            bad("outcome.task.subject_parts", f"must be a list of 1 to {MAX_LINES} parts, such as - {{text: Follow up with}} or - {{from: lead.name}}")
            rows = []
        for i, row in enumerate(rows or (), 1):
            where = f"outcome.task.subject_parts.{i}"
            if isinstance(row, dict) and "text" in row:
                section(where, ("text",), (), row)
                parts.append(Ref("", (), fixed=fixed(f"{where}.text", row["text"])))
            else:
                spec = section(where, ("text", "from", "when_empty"), ("from",), row)
                parts.append(entry(where, spec) if spec.get("from") else Ref("", ("",)))
        if t.get("step") and (t.get("subject") or parts):
            if "{{" in str(t.get("subject", "")) + str(t.get("body", "")):
                bad("outcome.task.subject", "must be fixed text: templates and expressions are not supported. For a value of the lead use `subject_parts`")
            task = TaskRule(words("outcome.task.step", t["step"]), "" if in_parts else words("outcome.task.subject", t["subject"]), str(t.get("body") or ""), only_when("outcome.task", t),
                            tuple(parts), whole("outcome.task.due_in_days", t["due_in_days"], 0, MOST_DAYS, 0) if t.get("due_in_days") is not None else None)

    def steps(*of: str) -> set[str]:
        """The steps named so far: one step cannot be the one that does two different things in two services."""
        return {str(x).strip() for x in (o.get("step"), *(o[k].get("step") for k in of if isinstance(o.get(k), dict))) if x}

    enrollment = None
    if o.get("enrollment") is not None:
        e = section("outcome.enrollment", ("destination", "step", "only_when", "campaign", "email", "include"), ("destination", "step", "campaign", "email"), o["enrollment"])
        if e.get("destination") not in (None, "", "lemlist"):
            bad("outcome.enrollment.destination", f"`{e['destination']}` is not supported. Only lemlist is")
        if e.get("campaign") not in (None, "") and not CAMPAIGN.fullmatch(str(e["campaign"])):
            bad("outcome.enrollment.campaign", "must be the campaign's id, such as cam_A1B2C3D4E5F6G7H8I. It is in the campaign's address in lemlist")
        values = included("outcome.enrollment.include", e.get("include"), VARIABLE, "is not a variable name: use letters, digits and _, at most 40")
        for k, _ in values:
            if k.casefold() in NOT_VARIABLES:
                bad(f"outcome.enrollment.include.{k}", f"`{k}` may not be set by a recovery")
        if e.get("step") and str(e["step"]).strip() in steps("owner", "task"):
            bad("outcome.enrollment.step", "is a step that writes to HubSpot. Name the n8n node that adds the lead to the campaign")
        if e.get("step") and e.get("email"):
            enrollment = EnrollmentRule(words("outcome.enrollment.step", e["step"]), str(e.get("campaign") or ""), ref("outcome.enrollment.email", e["email"]), tuple(values), only_when("outcome.enrollment", e))

    message, own_line = None, []
    if o.get("message") is not None:
        m = section("outcome.message", ("destination", "step", "only_when", "channel", "text", "about", "include"), ("destination", "step", "channel", "text", "about"), o["message"])
        if m.get("destination") not in (None, "", "slack"):
            bad("outcome.message.destination", f"`{m['destination']}` is not supported. Only slack is")
        if m.get("channel") not in (None, "") and not CHANNEL.fullmatch(str(m["channel"])):
            bad("outcome.message.channel", "must be the channel's id, such as C0123456789. Slack shows it at the end of the channel's details")
        say = " ".join(words("outcome.message.text", m["text"]).split()) if m.get("text") not in (None, "") else ""
        if say and not any(x.isalnum() for x in say):
            bad("outcome.message.text", "must have a word in it")
        if "{{" in say:
            bad("outcome.message.text", "must be fixed text: templates and expressions are not supported. Put values under `include`")
        if len(say) > MAX_WORDS:
            bad("outcome.message.text", f"must be at most {MAX_WORDS} characters")
        if any(unicodedata.category(x) in ("So", "Sk", "Cs", "Co", "Cn") for x in say):
            bad("outcome.message.text", "must have no emoji: Slack stores them in another way, so the message could not be recognised")
        rows = included("outcome.message.include", m.get("include"), LABEL, "is not a name: use letters, digits and spaces, at most 40")
        if m.get("step") and str(m["step"]).strip() in steps("owner", "task", "enrollment"):
            bad("outcome.message.step", "is a step that writes to HubSpot or lemlist. Name the n8n node that sends the Slack message")
        if m.get("step") and m.get("about"):
            message = MessageRule(words("outcome.message.step", m["step"]), str(m.get("channel") or ""), say, ref("outcome.message.about", m["about"]), tuple(rows), only_when("outcome.message", m))
        own_line = [k for k, _ in rows if k.strip(" _").casefold() == "lead"]
    if not (rf or o.get("owner") or o.get("task") or o.get("enrollment") or o.get("message")) and o:
        bad("outcome", "names nothing to recover: add `required_fields`, `owner`, `task`, `enrollment` or `message`")

    pre: list[tuple[str, str]] = []
    if top.get("preconditions") is not None:
        if not isinstance(top["preconditions"], dict):
            bad("preconditions", "must list HubSpot properties with the value each must have")
        else:
            for k, v in top["preconditions"].items():
                if not re.fullmatch(r"[a-z][a-z0-9_]*", str(k)):
                    bad(f"preconditions.{k}", "is not a HubSpot property name")
                pre.append((str(k), str(v).lower() if isinstance(v, bool) else words(f"preconditions.{k}", v)))

    r = section("recovery", ("allowed_actions", "forbidden_actions", "allowed_fields", "max_attempts", "max_batch_size",
                             "approval_expiry_minutes", "settle_minutes", "on_conflict", "on_unknown", "verification_required",
                             "correct_mapping"),
                ("allowed_actions", "approval_expiry_minutes", "max_attempts"), top.get("recovery") or {})

    accepted = [x.strip() for x in names("workflow.accept_failures_of", wf.get("accept_failures_of"), None)]
    for x in sorted(steps("owner", "task", "enrollment", "message") & set(accepted)):
        bad("workflow.accept_failures_of", f"`{x}` is a step that `outcome` describes, so its failure cannot be accepted")
    allowed = names("recovery.allowed_actions", r.get("allowed_actions"), ACTIONS)
    forbidden = names("recovery.forbidden_actions", r.get("forbidden_actions"), ACTIONS)
    for x in sorted(set(allowed) & set(forbidden)):
        bad("recovery.forbidden_actions", f"`{x}` is both allowed and forbidden")
    allowed_fields = names("recovery.allowed_fields", r.get("allowed_fields"), None)
    wanted = {f.name for f in fields}
    if set(allowed_fields) != wanted:
        diff = sorted(set(allowed_fields) ^ wanted)
        bad("recovery.allowed_fields", f"must name exactly the fields in `required_fields`. Different: {', '.join(diff)}")
    for k, _ in pre:
        if k in wanted and (owner or task or enrollment or message):
            bad(f"preconditions.{k}", "cannot be a precondition here: the plan sets it first, and would then stop itself before the owner, the task, the enrollment or the message")
    for kind, on in ((UPDATE, fields), (OWNER, owner), (TASK, task), (ENROLL, enrollment), (MESSAGE, message)):
        if on and kind not in allowed:
            bad("recovery.allowed_actions", f"must include {kind}, because `outcome` asks for it")
        if not on and kind in allowed:
            bad("recovery.allowed_actions", f"includes {kind}, but `outcome` has nothing for it")
    max_attempts = whole("recovery.max_attempts", r.get("max_attempts"), 1, 5, 1)
    max_batch = whole("recovery.max_batch_size", r.get("max_batch_size"), 1, MAX_BATCH, 1)
    if max_batch > 1 and not correlation:
        bad("subject.correlation", "is needed when `recovery.max_batch_size` is more than 1: the email address of each lead, in the step that hands on one item for each lead")
    for k in own_line if max_batch > 1 else ():            # in a batch, that line says which lead the message is about
        bad(f"outcome.message.include.{k}", "is the name of the line that Dexraflow writes itself. With several leads, choose another")
    expiry = whole("recovery.approval_expiry_minutes", r.get("approval_expiry_minutes"), 1, 1440, 30)
    settle = whole("recovery.settle_minutes", r.get("settle_minutes"), 1, 1440, 5)
    for k, only in (("on_conflict", "escalate"), ("on_unknown", "abstain")):
        if r.get(k, only) != only:
            bad(f"recovery.{k}", f"must be {only}: nothing else is safe")
    if r.get("verification_required", True) is not True:
        bad("recovery.verification_required", "must be true: a write is always read back")
    fix = r.get("correct_mapping", False)
    if not isinstance(fix, bool):
        bad("recovery.correct_mapping", "must be true or false")

    if out:
        return None, sorted(out, key=lambda p: (p.line or 0, p.field))
    return Policy(name, version, mode, wf["connector"], workflow_id, str(wf["fingerprint"]) if wf.get("fingerprint") else None, sources,
                  sub["key"], subject_ref, str(sub.get("property") or ""), correlation, str(o["step"]).strip() if fields else None,
                  tuple(fields), owner, task, tuple(pre), tuple(allowed), tuple(allowed_fields), max_attempts, expiry, settle, fix,
                  digest(data), path, message, enrollment, also, max_batch, tuple(accepted), fields_when, quiet), []


# ---------------------------------------------------------------- values
class ValueProblem(ValueError):
    """The authoritative value is missing or does not pass the policy's own limits."""


def normalize(value: Any, kind: str) -> str:
    """The text HubSpot stores for a value, so that 87, 87.0 and "87" compare as equal."""
    if kind == "boolean":
        if isinstance(value, bool) or str(value).strip().lower() in ("true", "false"):
            return str(value).strip().lower()
        raise ValueProblem("is not true or false")
    if isinstance(value, (dict, list)) or value is None:
        raise ValueProblem("is not a single value")
    if kind == "number":
        if isinstance(value, bool):
            raise ValueProblem("is not a number")
        try:
            n = Decimal(str(value).strip())
        except InvalidOperation:
            raise ValueProblem("is not a number") from None
        if not n.is_finite():
            raise ValueProblem("is not a number")
        if abs(n.adjusted()) > 50 or len(n.as_tuple().digits) > 50:         # 1e999999999 would fill the memory
            raise ValueProblem("is not a usable number")
        text = format(n, "f")
        return (text.rstrip("0").rstrip(".") if "." in text else text) or "0"
    return str(value).lower() if isinstance(value, bool) else str(value).strip()


def same(a: Any, b: Any, kind: str) -> bool:
    try:
        return normalize(a, kind) == normalize(b, kind)
    except ValueProblem:
        return False


def checked(value: Any, rule: FieldRule) -> str:
    text = normalize(value, rule.type)
    if not text:
        raise ValueProblem("is empty")
    if rule.type == "number":
        n = Decimal(text)
        if (rule.minimum is not None and n < rule.minimum) or (rule.maximum is not None and n > rule.maximum):
            raise ValueProblem("is outside the limits set in the policy")
    if rule.one_of and text not in rule.one_of:
        raise ValueProblem("is not one of the values the policy allows")
    return text
