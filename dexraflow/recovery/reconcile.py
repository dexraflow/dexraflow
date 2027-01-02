"""Compare what should be true with what the destination shows. Reads only.

The rule throughout: only a direct read of the record proves that something is missing. An
error, a missing permission, a cut-off list, an empty search or a doubtful match is UNKNOWN.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from ..errors import mask
from ..util import visible
from . import classify as c
from .destinations import AUTH, PERMISSION, Destination, DestinationError, MessageDestination, OutreachDestination
from .model import (AWAY, COMPLETE, CONFLICTED, CREATES, ENROLL, FAILED, GIVEN, HELD, INCOMPLETE, MESSAGE, NOT_DUE, NOT_EXECUTED, OPEN, OUT_OF_SCOPE, OWNER, PASSES, REPORTED_SUCCESS, SETTLED, TASK, UNCOVERED, UNKNOWN, UPDATE,
                    Change, Execution, FieldState, Finding, Message, Snapshot, Step, Task, at_path, operation_key, place)
from .policy import Condition, OnlyWhen, Policy, Ref, ValueProblem, checked, normalize, same

OWNER_FIELD = "hubspot_owner_id"
OPTED_OUT = "hs_email_optout"            # HubSpot: "Unsubscribed from all email"
MAX_SHOWN = 1000                        # an approver has to be able to read every value whole
SKEW = timedelta(minutes=2)             # the two services' clocks may differ by this much
READ_CLASS = {AUTH: c.AUTHENTICATION, PERMISSION: c.PERMISSION}
LABEL = {UPDATE: "Update contact properties", OWNER: "Assign the owner", TASK: "Create the follow-up task",
         ENROLL: "Add the lead to the lemlist campaign", MESSAGE: "Send the Slack message"}
TOO_OLD = timedelta(days=30)            # Slack can hide or delete old messages, and nobody needs that news, or a first email, any more
GOES_ON = ("running", "paused", "draft")          # a lemlist campaign that still takes leads
_EMAIL = re.compile(r"[^\s@/<>,;\"']+@[^\s@/<>,;\"']+\.[^\s@/<>,;\"'.]+")


# Why a field is left out. The first two are about the source, the others about HubSpot.
EMPTY, MISSING, CHANGED, FILLED, SEVERAL = "empty", "missing", "changed", "filled", "several"
RENAMED = ". That is not the same as empty: the value can have another name now"


class Unresolved(Exception):
    def __init__(self, why: str, failure_class: str = c.INVALID_INPUT, gap: str = ""):
        super().__init__(why)
        self.why, self.failure_class = why, failure_class
        self.gap = gap                       # EMPTY or MISSING: the step ended well, and has no value there. SEVERAL: a list or an object that is not empty


@dataclass
class Reconciliation:
    execution: Execution
    findings: list[Finding] = field(default_factory=list)
    object_id: str | None = None
    owner_id: str | None = None                               # who has the contact now
    task: Task | None = None                                  # the follow-up task, when it is on the contact
    subject_problem: str = ""
    unwritten: dict[str, str] = field(default_factory=dict)   # kind -> a write to a CRM before it that is not done and that no rule covers
    not_covered: list[str] = field(default_factory=list)      # steps that did not run, or not to their end, and no rule covers
    failed_elsewhere: list[dict[str, str]] = field(default_factory=list)            # those of them that failed: {step, error}. Without what the policy accepts

    @property
    def confirmed(self) -> bool:
        """Is all there that the policy asks for here, and did nothing else fail?"""
        return bool(self.findings) and all(f.verification in SETTLED for f in self.findings) and not self.failed_elsewhere

    @property
    def why_open(self) -> str:
        """The first reason why it is not."""
        return next((f.reason for f in self.findings if f.verification not in SETTLED), "") or \
            next((f"the step {x['step']!r}, which the policy does not cover, failed: {x['error']}" for x in self.failed_elsewhere), "")


def marker(key: str) -> str:
    """The text in a task's notes by which Dexraflow finds its own task again."""
    return f"Dexraflow recovery {key}"


def value_of(ref: Ref, policy: Policy, execution: Execution):
    """The authoritative value, from the one item the named step produced."""
    if ref.fixed:
        return ref.fixed
    name = policy.sources[ref.source]
    step = execution.step(name)
    if name not in execution.known_steps:
        raise Unresolved(f"this version of the workflow has no step named {name!r}", c.UNSUPPORTED)
    if step.state != REPORTED_SUCCESS:
        raise Unresolved(f"the step {name!r}, which holds {ref.text()}, did not finish", c.UNSUPPORTED)
    if step.batch:
        raise Unresolved(f"the step {name!r} handled several items, so Dexraflow cannot tell which belongs to which record" + (". The policy takes one lead in each execution (`max_batch_size: 1`)" if policy.max_batch_size == 1 else ""), c.UNSUPPORTED)
    if not step.items:
        raise Unresolved(f"the step {name!r} produced nothing")
    here = step.items[0]
    for i, part in enumerate(ref.path, 1):
        if isinstance(here, dict) and part in here:
            here = here[part]
        elif isinstance(here, list) and part.isdigit() and int(part) < len(here):
            if name in execution.common and len(here) > 1:
                raise Unresolved(f"{ref.text()} is one place in a list that is for several leads. Take the value from the step that lists the leads, or from one after it", c.UNSUPPORTED)
            here = here[int(part)]
        else:
            raise Unresolved(f"{ref.text()} is not in the output of {name!r}", gap=MISSING if isinstance(here, dict) and i == len(ref.path) else "")
    if here is None or here == "" or isinstance(here, (dict, list)):
        raise Unresolved(f"{ref.text()} is empty", gap=EMPTY) if here in (None, "") else Unresolved(f"{ref.text()} is not a single value", gap=SEVERAL if here else "")
    if any(at_path(item, ref.path) not in (None, "", here) for item in execution.twins.get(name, ())):
        raise Unresolved(f"the step {name!r} has another value of {ref.text()} that can be this lead's too", c.UNSUPPORTED)
    return here


def _or_none(ref: Ref, policy: Policy, execution: Execution, field: str, left: list[dict[str, str]]):
    """`value_of`, or None where the policy leaves the field out when the source has nothing. Then `left` says so. Only a
    step that ended well can have nothing. After a failure before it the value may exist, so it stays "not known"."""
    try:
        value = value_of(ref, policy, execution)
        if not ref.may_be_empty or _letters(str(value)):
            return value
        why, gap = f"{ref.text()} is empty", EMPTY
    except Unresolved as e:
        if not ref.may_be_empty or e.gap not in (EMPTY, MISSING):
            raise
        why, gap = e.why, e.gap
    name = policy.sources[ref.source]
    if any(at_path(item, ref.path) not in (None, "") for item in execution.twins.get(name, ())):
        raise Unresolved(f"the step {name!r} has another value of {ref.text()} that can be this lead's too", c.UNSUPPORTED)
    if step := _failed_before(execution, name):
        raise Unresolved(f"{why}, and that can be because the step {step!r} before it failed or may have failed", c.UNSUPPORTED)
    left.append({"field": field, "because": gap, "why": why + (RENAMED if gap == MISSING else "")})
    return None


def _order(execution: Execution) -> dict[str, tuple[float, int]]:
    return {n: (s.started_at.timestamp() if s.started_at else 0.0, i) for i, (n, s) in enumerate(execution.steps.items())}


def _failed_before(execution: Execution, name: str) -> str:
    """A step that began before this one and failed, or of which nobody knows whether it did."""
    order = _order(execution)
    return next((n for n, s in execution.steps.items() if order[n] < order[name] and (s.state == UNKNOWN or s.state == FAILED and not s.handed)), "")


def subject_of(policy: Policy, execution: Execution) -> str:
    return str(value_of(policy.subject_ref, policy, execution)).strip()


def expected_of(kind: str, policy: Policy, execution: Execution, left: list[dict[str, str]] | None = None) -> dict[str, str]:
    """What should be true, from the policy and the execution alone. Only values that can be
    shown whole to the person who approves them. `left` gets what the policy leaves out because the source has nothing."""
    out = _expected(kind, policy, execution, [] if left is None else left)
    for name, value in out.items():
        if len(value) > MAX_SHOWN:
            raise Unresolved(f"the value for {name} is longer than {MAX_SHOWN} characters, too long to review")
        if mask(value) != value:
            raise Unresolved(f"the value for {name} looks like a password or key, and is not copied")
    return out


def _expected(kind: str, policy: Policy, execution: Execution, left: list[dict[str, str]]) -> dict[str, str]:
    if kind == TASK:
        task = policy.task
        due = {} if task.due_in_days is None else {"due_in_days": str(task.due_in_days)}
        if not task.parts:
            return {"subject": task.subject, "body": task.body, **due}
        found = [(r, _or_none(r, policy, execution, r.text(), left)) for r in task.parts]
        if blank := next((r for r, value in found if value is not None and not _letters(str(value))), None):
            raise Unresolved(f"{blank.text()} is empty")
        subject = _sentence([(" ".join(normalize(value, "string").split()), bool(r.fixed)) for r, value in found if value is not None])
        if not subject:
            raise Unresolved("no part of the task's subject has a value")
        return {"subject": subject, "body": task.body, "subject_parts": " + ".join(r.fixed or r.text() for r in task.parts), **due}
    if kind == MESSAGE:
        rule = policy.message
        about = " ".join(str(value_of(rule.about, policy, execution)).split())
        rest = [(name, _or_none(r, policy, execution, name, left)) for name, r in rule.include]
        if len(about) < 3:
            raise Unresolved(f"{rule.about.text()} is too short to tell which lead a message is about")
        lines = [rule.text, f"Lead: {about}", *(f"{name}: {' '.join(str(value).split())}" for name, value in rest if value is not None)]       # one line each
        return {"channel": rule.channel, "text": rule.text, "about": about, "message": "\n".join(lines)}
    if kind == ENROLL:
        plan = policy.enrollment
        email = str(value_of(plan.email, policy, execution)).strip()
        if not _EMAIL.fullmatch(email):
            raise Unresolved(f"{plan.email.text()} is not an email address")
        found = {name: _or_none(r, policy, execution, name, left) for name, r in plan.include}
        values = {name: normalize(value, "string") for name, value in found.items() if value is not None}
        for name, value in values.items():
            if not value:
                raise Unresolved(f"the value for {name} is empty")
            if "{{" in value or "{%" in value:          # lemlist would read it as a part of the email's template
                raise Unresolved(f"the value for {name} looks like a template")
        return {"campaign": plan.campaign, "email": email, **values}
    if kind == OWNER:
        raw = normalize(value_of(policy.owner.ref, policy, execution), "string")
        if policy.owner.routes:
            routes = dict(policy.owner.routes)
            if not _letters(raw):
                raise Unresolved(f"{policy.owner.ref.text()} is empty")
            if raw not in routes and not policy.owner.otherwise:
                raise Unresolved(f"the routing table has no owner for the value of {policy.owner.ref.text()}")
            if raw not in routes and any(_equals(raw, x) is None for x in routes):
                raise Unresolved(f"the value of {policy.owner.ref.text()} is almost one that the routing table names, so n8n can have taken it for the same or not")
            raw = routes.get(raw, policy.owner.otherwise)
        if not raw.isdigit():
            raise Unresolved(f"{policy.owner.ref.text()} is not a HubSpot owner id")
        return {OWNER_FIELD: raw}
    out = {}
    for rule in policy.fields:
        try:
            value = _or_none(rule.ref, policy, execution, rule.name, left)
            if value is not None:
                out[rule.name] = checked(value, rule)
        except ValueProblem as e:
            raise Unresolved(f"{rule.ref.text()} {e}") from None
    if not out:                              # a step that gives nothing at all is more likely broken than right
        raise Unresolved("there is no value for any of the fields: " + ", ".join(x["why"].removesuffix(RENAMED) for x in left))
    return out


def _sentence(parts: list[tuple[str, bool]]) -> str:
    """(text, is it a fixed one) in one line, with a space between them. None after a fixed text that opens a bracket, and none
    before one that closes it or ends something. A name such as .NET Example is not such a text."""
    out, opened = "", False
    for part, is_fixed in parts:
        out += ("" if not out or opened or is_fixed and part[:1] in ")],.:;!?'\u2019" else " ") + part
        opened = is_fixed and part[-1:] in "(["
    return out


def needed_fields(policy: Policy, one_of_many: bool = False) -> list[str]:
    return list(dict.fromkeys((["email"] if one_of_many else []) + [f.name for f in policy.fields] + ([OWNER_FIELD] if policy.owner or policy.task else [])
                              + (["email", OPTED_OUT] if policy.enrollment else [])
                              + [k for k, _ in policy.preconditions]))


@dataclass
class Asked:
    """What the policy's `only_when` says about one step for this lead, next to what n8n's record shows."""
    answer: bool | None                      # None: not known
    why: str
    seen: dict[str, Any]
    failure_class: str = ""
    conflict: bool = False                   # the policy says no, and n8n's record does not
    lifts: bool = False                      # the step did not run because something failed before the steps that decide it, and the policy names every one of them
    against: str = ""                        # a step the policy names that ran and handed on nothing towards it
    unnamed: list[str] = field(default_factory=list)          # steps that could have kept the workflow from it and that the policy does not name


def _letters(x: str) -> str:
    """What a person sees of it, without spaces and without capitals. "" when that is nothing."""
    return "".join(y for y in unicodedata.normalize("NFKC", x) if not y.isspace() and visible(y)).casefold()


def _equals(value: Any, want: str | bool | Decimal) -> bool | None:
    """Exactly the same, or clearly not. None for what n8n may take for the same: other capitals or spaces, 7 and "007", or another kind of value."""
    if isinstance(want, bool) or isinstance(value, bool):
        a, b = (str(x).lower() if isinstance(x, bool) else str(x) for x in (value, want))
        return a == b if {a, b} <= {"true", "false"} else None
    if isinstance(want, Decimal):
        try:
            return Decimal(normalize(value, "number")) == want
        except ValueProblem:
            return None
    return True if str(value) == want else None if _letters(str(value)) == _letters(want) or same(value, want, "number") else False


def _holds(cond: Condition, policy: Policy, execution: Execution) -> tuple[bool | None, str, str]:
    """(does it hold, the value, why that is not known)"""
    name = cond.ref.text()
    try:
        value = value_of(cond.ref, policy, execution)
    except Unresolved as e:
        source = policy.sources[cond.ref.source]
        if cond.how == "filled" and e.gap == SEVERAL and all(at_path(item, cond.ref.path) for item in execution.twins.get(source, ())):
            return cond.want[0] is True, "a list or an object", ""
        if cond.how != "filled" or e.gap != EMPTY:
            return None, "", e.why
        if step := _failed_before(execution, source):
            return None, "", f"{e.why}, and that can be because the step {step!r} before it failed or may have failed"
        if any(at_path(item, cond.ref.path) not in (None, "") for item in execution.twins.get(source, ())):
            return None, "", f"the step {source!r} has another value of {name} that can be this lead's too"
        return not cond.want[0], "", ""
    saw = str(value).lower() if isinstance(value, bool) else str(value)
    if len(saw) > MAX_SHOWN or mask(saw) != saw:
        return None, "", f"{name} is too long to review, or looks like a password or key"
    if not saw.strip():
        return None, saw, f"{name} has only spaces"
    if cond.how == "filled":
        return cond.want[0] is True, saw, ""
    if cond.how in ("at_least", "at_most"):
        try:
            n = Decimal(normalize(value, "number"))
        except ValueProblem as e:
            return None, saw, f"{name} {e}"
        return n >= cond.want[0] if cond.how == "at_least" else n <= cond.want[0], saw, ""
    each = [_equals(value, want) for want in cond.want]
    found = True if True in each else None if None in each else False
    if found is None:
        return None, saw, f"{name} is almost what the policy names, or another kind of value, so n8n can have taken it for the same or not"
    return found != (cond.how == "is_not"), saw, ""


def _ways(execution: Execution, step: str) -> tuple[dict[str, str], dict[str, str]]:
    """Of a step that did not run: every step that could have kept the workflow from it -> AWAY, OPEN or SHARED. The second one has only
    those on the ways that were still open when the workflow failed, and is empty when there was none."""
    back = [step]
    for b in back:                              # it grows
        back += [a for a, _ in dict(execution.feeds.get(b, ())).items() if a not in execution.steps and a not in back]
    live: set[str] = set()
    while more := {b for b in back if b not in live and any(says == GIVEN or says in (OPEN, PASSES) and (a in execution.steps or a in live) for a, says in execution.feeds.get(b, ()))}:
        live |= more
    every = {a: says for b in back for a, says in execution.feeds.get(b, ()) if says not in (GIVEN, PASSES)}
    still = {a: says for b in back if step in live and b in live for a, says in execution.feeds.get(b, ()) if says == OPEN and (a in execution.steps or a in live)}
    return every, still


def _asked(kind: str, policy: Policy, execution: Execution) -> Asked | None:
    """Was this step due for this lead? n8n's own decision, where there is one, is never overruled: when the two differ, that is said, and nothing is done."""
    rule = policy.only_when_for(kind)
    if not rule:
        return None
    step, rows = execution.step(policy.step_for(kind)), [(x, *_holds(x, policy, execution)) for x in rule.all]
    seen = {"decided_at": list(rule.decided_at), "all": [{"value": x.ref.text(), "rule": x.text(), "saw": saw} for x, _, saw, _ in rows]}
    if gone := [n for n in rule.decided_at if n not in execution.known_steps]:
        return Asked(None, f"this version of the workflow has no step named {gone[0]!r}, which `only_when.decided_at` names", seen, c.UNSUPPORTED)
    no = next((x for x, holds, _, _ in rows if holds is False), None)
    if not no and (why := next((why for _, holds, _, why in rows if holds is None), "")):
        return Asked(None, f"whether this was due for this lead is not known: {why}", seen, c.UNSUPPORTED)
    every, still = _ways(execution, step.name)
    if no:
        says = f"the policy asks for this only when {no.ref.text()} {no.text()}, and it is not"
        if any(step.name in e.steps for e in (execution, *execution.earlier)):
            return Asked(None, f"{says}, but the workflow came to this step. So the rule of the policy and the one in n8n are not the same. A person has to look which one is right", seen, c.UNSUPPORTED, True)
        if step.state != NOT_EXECUTED:
            return Asked(None, f"{says}, but n8n has no reliable record of whether this step ran", seen, c.UNSUPPORTED, True)
        if step.name in execution.due or not set(every) & set(rule.decided_at):
            return Asked(None, f"{says}, but no step that `only_when.decided_at` names kept the workflow from it. So the rule of the policy and the one in n8n may not be the same", seen, c.UNSUPPORTED, True)
        undecided = [n for n in rule.decided_at if n in every]
        failed = "the workflow failed" if execution.status != "success" else _off_the_way(undecided, execution)          # a run that ended well was sent another way on purpose
        if failed and AWAY not in [every.get(n) for n in rule.decided_at] and (passed := _let_on(rule, rows, policy, execution, every)):
            return Asked(None, f"{says}, but {passed!r} had this value and let the lead go on, and {failed} before {undecided[0]!r} could decide. "
                               "So the rule of the policy and the one in n8n may not be the same. A person has to look", seen, c.UNSUPPORTED, True)
        return Asked(False, f"{says}. The workflow did not do it either", seen)
    unnamed = [n for n in still or every if n not in rule.decided_at]
    against = next((n for n, says in every.items() if says == AWAY and n in rule.decided_at), "") if step.name not in execution.due else ""
    lifts = bool(still) and not unnamed and not against and execution.status != "success" and not execution.rerouted and not execution.ended_by
    return Asked(True, "", seen, lifts=lifts, against=against, unnamed=unnamed)


def _off_the_way(undecided: list[str], execution: Execution) -> str:
    """Of a run that n8n calls successful: did a step fail from which one of `undecided` can be reached? Then the lead may have gone another way because of that. A failure
    that leads to none of them, such as that of a last note, decided nothing."""
    for name, step in execution.steps.items():
        if step.state not in (FAILED, UNKNOWN) and name not in execution.sent_back:
            continue
        reached, queue = set(), [name]
        while queue:
            n = queue.pop()
            if n not in reached:
                reached.add(n)
                queue += execution.leads_to.get(n, ())
        if reached & set(undecided) or name not in execution.leads_to or execution.rerouted:          # the last two: the ways of today's workflow are not those it took
            return f"{name!r} failed, or may have failed,"
    return ""


def _let_on(rule: OnlyWhen, rows: list, policy: Policy, execution: Execution, every: dict[str, str]) -> str:
    """A step that decides, that had the value the policy says no to, and that let the lead go on all the same."""
    order = _order(execution)
    return next((n for n in rule.decided_at if n not in every and n in order and execution.step(n).state == REPORTED_SUCCESS
                 and any(holds is False and order.get(policy.sources[x.ref.source], order[n]) <= order[n] for x, holds, _, _ in rows)), "")


def changed_since(fs: FieldState, execution: Execution) -> bool:
    return bool(fs.changed_at and execution.baseline and fs.changed_at >= execution.baseline - SKEW)


def _wrote_it(step: Step, name: str, fs: FieldState) -> bool:
    """Did this very step write the value HubSpot holds now? Only its own answer from HubSpot,
    at the right moment and not by a person, proves it."""
    if step.state != REPORTED_SUCCESS or step.batch or not step.items or not fs.changed_at or not step.started_at or not step.ended_at:
        return False
    sent = step.items[0].get("properties")
    return (isinstance(sent, dict) and sent.get(name) is not None and str(sent[name]) == fs.value and fs.changed_by == "INTEGRATION"
            and step.started_at - SKEW <= fs.changed_at <= step.ended_at + SKEW)


def _says(step: Step) -> str:
    """n8n's error, without keys and addresses."""
    e = step.error
    return (e.message + (f" (HTTP {e.http_status})" if e.http_status else "")) if e else "n8n does not say why"


def _not_done(execution: Execution, name: str, wanted: bool = False) -> bool:
    """It failed, nobody knows whether it worked, or it was wanted and never ran. Not when the workflow may have left it out on purpose.
    `wanted`: the policy's own rule says that the workflow would have gone on here."""
    if name in execution.steps:
        return execution.step(name).state in (FAILED, UNKNOWN)
    if wanted and (_ways(execution, name)[1] or name in execution.due):
        return True
    every = execution.whole if name in execution.once and execution.whole else execution           # for all leads together
    return name in every.due or name in every.likely


def _failed(execution: Execution, name: str) -> str:
    """n8n's error of a step that failed, "" when it did not. Of a batch n8n can know only that it failed, and not for which lead."""
    if execution.retry_success_id not in (None, execution.id):           # n8n's own retry finished it
        return ""
    step, all_ = execution.step(name), execution.whole.step(name) if execution.whole else None
    if step.state == FAILED and not step.handed:
        return _says(step)
    if step.state == UNKNOWN and all_ and all_.state == FAILED and not all_.handed:
        return f"{_says(all_)}. n8n does not say for which leads"
    return ""


def _not_saved(execution: Execution) -> tuple[str, str]:
    """HubSpot has no contact with this address: did this execution fail to make it? (why, its class). Empty when it may have made one."""
    if any(execution.step(n).state in (REPORTED_SUCCESS, UNKNOWN) for n in execution.saves):
        return "", ""
    for name, again in execution.saves.items():
        if why := _failed(execution, name):
            step = execution.step(name) if execution.step(name).error or not execution.whole else execution.whole.step(name)
            return (f"HubSpot has no such contact. This execution did not save it: the step {name!r} failed. n8n says: {why.rstrip('.')}" + (
                ". You can retry this execution in n8n (https://docs.n8n.io/workflows/executions/all-executions/), because the step creates or updates, and n8n shows no write before it"
                if again and not execution.item else "")), c.classify_step(step)[0]
        if execution.retry_success_id in (None, execution.id) and (name in execution.due or name in execution.likely):
            return f"HubSpot has no such contact. This execution did not save it: the step {name!r} never ran", c.UNSUPPORTED
    return "", ""


def reconcile(policy: Policy, execution: Execution, destination: Destination, now: datetime, channel: MessageDestination | None = None,
              skip: tuple[str, ...] = (), outreach: OutreachDestination | None = None, ours: Collection[str] = ()) -> Reconciliation:
    """One finding per operation the policy describes, except those in `skip`. `ours`: the fields that an approved plan
    writes. Another value there is then not kept but a conflict."""
    out = Reconciliation(execution)
    kinds = [k for k in policy.kinds() if k not in skip]
    covered = {policy.step_for(k) for k in policy.kinds()}
    out.not_covered = [n for n in execution.known_steps if n not in covered and execution.step(n).state != REPORTED_SUCCESS] if execution.readable else []
    out.failed_elsewhere = [{"step": n, "error": why} for n in out.not_covered if n not in policy.accept_failures_of and (why := _failed(execution, n))]

    asked: dict[str, Asked] = {}
    no_need: dict[str, Finding] = {}            # what the policy's own rule decides without a look at the destination

    def before(kind: str, crm: bool) -> list[str]:
        wanted = kind in asked and asked[kind].lifts
        return [n for n, x in execution.before.get(policy.step_for(kind), {}).items() if x == crm and n not in covered and n not in policy.accept_failures_of and _not_done(execution, n, wanted)]

    def finding(kind: str, state: str, why: str, cls: str = "", **kw) -> Finding:
        step = execution.step(policy.step_for(kind))
        known = c.CLASSES.get(cls)
        f = Finding(operation_key(destination.account_id, execution, policy.name, kind), kind, step.name, LABEL[kind], step.state, state, why,
                    cls, human_required=bool(known and known.human) and state != COMPLETE, **kw)
        f.recoverable = state == INCOMPLETE and bool(known and known.recoverable)
        f.only_when = asked[kind].seen if kind in asked else {}
        if step.error:
            f.evidence.append(f"n8n: {step.name!r} failed: {_says(step)}")
        elif step.state == UNKNOWN and execution.whole and execution.whole.step(step.name).state == FAILED:
            f.evidence.append(f"n8n: {step.name!r} failed at another lead of the batch, and n8n does not say what became of this one")
        else:
            f.evidence.append({"NOT_EXECUTED": f"n8n: {step.name!r} did not run", REPORTED_SUCCESS: f"n8n: {step.name!r} reported success"}
                              .get(step.state, f"n8n: no reliable record of {step.name!r}"))
        return f

    def all_unknown(why: str, cls: str = c.UNSUPPORTED, state: str = UNKNOWN, detail: str = "", unread: bool = False) -> Reconciliation:
        out.findings = [no_need.get(k) or finding(k, state, why, cls, detail=detail, unread=unread) for k in kinds]
        return out

    # 1. Is this evidence something to build on?
    if execution.workflow_id != policy.workflow_id:
        return all_unknown(f"the execution belongs to workflow {execution.workflow_id}, not to {policy.workflow_id}", state=OUT_OF_SCOPE)
    if not execution.finished:
        return all_unknown(f"the execution is not finished (n8n says {execution.status})")
    if not execution.readable:
        return all_unknown(execution.why_unreadable)
    if policy.fingerprint and policy.fingerprint != execution.fingerprint:
        return all_unknown("the workflow is not the version this policy was written for", state=OUT_OF_SCOPE)
    if execution.started_at is None:
        return all_unknown("n8n does not say when the execution started, so later changes cannot be recognised")

    # For whom is each step done at all? That needs no look at the contact, which a lead that is left out may not even have.
    asked.update({k: x for k in kinds if (x := _asked(k, policy, execution))})
    for kind, x in asked.items():
        step = execution.step(policy.step_for(kind))
        if x.answer is False and step.name in execution.known_steps and not step.batch:
            no_need[kind] = finding(kind, NOT_DUE, x.why)
    for kind in HELD:
        for n in before(kind, True)[:1] if kind in kinds else []:
            out.unwritten[kind] = f"the step {n!r} before it " + {FAILED: "failed", NOT_EXECUTED: "never ran"}.get(execution.step(n).state, "may not have worked")
    if kinds and len(no_need) == len(kinds):
        out.findings = [no_need[k] for k in kinds]
        return out

    # 2. Which record is it about?
    try:
        subject = subject_of(policy, execution)
        match = destination.find(policy.subject_key, subject, policy.subject_property)
        if match.state == "one":
            out.object_id = match.object_id
            snapshot = destination.read(match.object_id, needed_fields(policy, bool(execution.item)))
        if match.state != "one" or snapshot is None:
            why, cls = _not_saved(execution) if policy.subject_key == "email" and match.state == "none" else ("", "")
            out.subject_problem = why = why or match.why or "HubSpot has no such contact"
            many = match.state == "many"
            all_unknown(why, c.DUPLICATE if many else cls or c.UNSUPPORTED, CONFLICTED if many else UNKNOWN)
            for f in out.findings:
                f.human_required |= f.verification != NOT_DUE
            return out
    except Unresolved as e:
        out.subject_problem = e.why
        return all_unknown(f"the contact cannot be identified: {e.why}", e.failure_class)
    except DestinationError as e:
        return all_unknown(f"HubSpot could not be read: {e}", READ_CLASS.get(e.kind, c.TRANSIENT), detail=e.detail, unread=True)

    if execution.item and (snapshot.fields["email"].value or "").strip().casefold() != execution.address:       # n8n's links can be wrong. This is the proof
        out.object_id, out.subject_problem = None, "the contact that n8n's record leads to has another email address in HubSpot than this lead"
        return all_unknown(out.subject_problem)

    if execution.same_contact:
        return all_unknown("another lead of the batch leads to the same contact, so it is not clear which values it should have")

    owner = snapshot.fields.get(OWNER_FIELD)
    out.owner_id = owner.value or None if owner else None

    # 3. One operation at a time.
    for kind in kinds:
        step = execution.step(policy.step_for(kind))
        if step.name not in execution.known_steps:
            out.findings.append(finding(kind, UNKNOWN, f"this version of the workflow has no step named {step.name!r}", c.UNSUPPORTED))
            continue
        if step.batch:
            again = step.runs > 1 and not step.several and len(step.items) <= step.runs         # one item each time: whether it was the same lead is not known
            why = f"the step {step.name!r} ran {step.runs} times, for one lead again or for several. A person has to look" if again else f"the step {step.name!r} handled several items. A partly finished batch needs a person" + (". The policy takes one lead in each execution (`max_batch_size: 1`)" if policy.max_batch_size == 1 else "")
            out.findings.append(finding(kind, UNKNOWN, why, c.UNSUPPORTED))
            continue
        if kind in no_need:
            out.findings.append(no_need[kind])
            continue
        rule = asked.get(kind)
        left: list[dict[str, str]] = []
        try:
            expected = expected_of(kind, policy, execution, left)
        except Unresolved as e:
            out.findings.append(finding(kind, UNKNOWN, f"what should be there is not known: {e.why}", e.failure_class))
            continue
        if kind == MESSAGE and execution.same_about:
            out.findings.append(finding(kind, UNKNOWN, "another lead of the batch has the same `message.about`, so no message can say which of them it is about", c.UNSUPPORTED, expected=expected))
            continue
        cls, ambiguous = c.classify_step(step, kind)
        ambiguous |= execution.reuses_old_steps or any(
            c.classify_step(e.step(step.name), kind)[1] or e.step(step.name).batch and e.step(step.name).state == FAILED for e in execution.earlier)     # a retry inherits every doubt, and an error of several items is about one of them
        ambiguous |= any(e.retry_success_id not in (None, execution.id) for e in (execution, *execution.earlier))     # n8n says another run finished it
        detail, unread = "", False
        others: list[Task] = []
        try:
            key = operation_key(destination.account_id, execution, policy.name, kind)
            state, why, cls2, changes = (_judge_message(execution, step, expected, channel, key, ambiguous, _addresses(policy, execution)) if kind == MESSAGE else
                                         _judge_enrollment(execution, step, expected, snapshot, outreach, ambiguous) if kind == ENROLL else
                                         _judge_task(out, step, expected, snapshot, destination, key, ambiguous, others) if kind == TASK else
                                         _judge(kind, policy, execution, step, expected, snapshot, destination, left, ours))
        except DestinationError as e:
            unread = True
            state, why, cls2, changes, detail = UNKNOWN, f"{place(kind)} could not be read: {e}", READ_CLASS.get(e.kind, c.TRANSIENT), [], e.detail
        cls = cls2 or ("" if state == COMPLETE else cls)
        if rule and rule.answer is None and not unread and (state != COMPLETE or rule.conflict):
            state, why, cls, changes = UNKNOWN, rule.why, rule.failure_class, []
        f = finding(kind, state, why, cls, expected=expected, changes=changes if state == INCOMPLETE else [], detail=detail, unread=unread, left_out=[x for x in left if state in (COMPLETE, INCOMPLETE) or x["because"] in (EMPTY, MISSING)])
        f.human_required |= kind in CREATES and state == UNKNOWN and ambiguous or bool(rule and rule.conflict)
        if state == INCOMPLETE:
            f.other_tasks = [t.created_at for t in others if t.created_at and marker("") not in t.body]
            if others:
                f.evidence.append(f"please check: {_others(others)}, with another title. It can be for the same work")
            if kind == OWNER and policy.owner.routes and (region := normalize(value_of(policy.owner.ref, policy, execution), "string")) not in dict(policy.owner.routes):
                f.evidence.append(f"no route in the policy names {mask(region)[:80]!r}, so this is the owner for all other values")
            wrong = [k for k, v in policy.preconditions if snapshot.fields[k].value != v]
            settled = (step.ended_at or execution.stopped_at or execution.started_at) + timedelta(minutes=policy.settle_minutes)
            maybe = execution.likely.get(step.name, "") if kind not in CREATES and step.name not in execution.steps else ""
            if maybe:
                f.evidence.append(f"please check: {maybe!r} " + ("failed" if maybe in execution.steps else "comes before it and did not run") +
                                  ", and had it returned nothing, the workflow would have ended there without this step")
            handled = _handled(kind, step.name, covered, execution) if kind in CREATES else []
            sure = [n for n, makes in handled if kind in makes]
            said = _said(kind, step.name, expected, covered, execution) if kind in CREATES else ""
            if kind in CREATES and (beside := _beside(kind, step.name, covered, execution)):
                f.evidence.append(f"please check: {_or(beside)} ran for this lead too, and can have done the same in another way")
            if kind in CREATES and any(e.on_error for e in (execution, *execution.earlier)):
                f.evidence.append("please check: n8n started this workflow's error workflow after the failure, and Dexraflow does not see what that did")
            if kind in HELD and (other := before(kind, False)):
                f.evidence.append(f"please check: {_or(other)} comes before it and failed, did not run, or is not known to have worked{UNCOVERED}")
            if handled and not sure:
                f.evidence.append(f"please check: the workflow has another way after a failure, and went there, or may have: {', '.join(repr(n) for n, _ in handled[:3])}")
            together = (step.name in execution.once and step.state in (NOT_EXECUTED, UNKNOWN)       # also when it ran: n8n does not show for whom
                        or kind in CREATES and step.name in execution.common - execution.own)   # one message for several leads was refused
            if rule and rule.lifts and not together:
                f.evidence.append(f"please check: the workflow failed before {_or(rule.seen['decided_at'])} could decide about this step. Only `only_when` in the policy says that it was due")
            elif rule and rule.against and not together:
                f.verification, f.recoverable, f.human_required, f.changes, f.failure_class = UNKNOWN, False, True, [], c.UNSUPPORTED
                f.reason = (f"{place(kind)} shows it is missing, and by `only_when` in the policy it was due, but {rule.against!r} ran and handed on nothing towards it. "
                            "So the rule of the policy and the one in n8n are not the same. A person has to look which one is right")
            if f.verification == UNKNOWN:
                pass
            elif kind == MESSAGE and step.name in execution.asks:
                f.verification, f.recoverable, f.human_required, f.changes, f.failure_class = UNKNOWN, False, True, [], c.UNSUPPORTED
                f.reason = (f"{place(kind)} shows it is missing, but {step.name!r} asks a question and waits for the answer. A message from Dexraflow has no buttons, "
                            "and the workflow would not go on after it. Run the workflow again in n8n, after a look at what it did already")
            elif together or step.name not in execution.steps and step.name not in execution.due and not maybe and not (rule and rule.lifts):
                who = execution.blocked.get(step.name) or execution.likely.get(step.name)
                f.verification, f.recoverable, f.human_required, f.changes, f.failure_class = UNKNOWN, False, True, [], c.UNSUPPORTED
                f.reason = f"{place(kind)} shows it is missing, but the workflow does this step once for all leads together, not for each" if together else f"{place(kind)} shows it is missing, but the workflow may have skipped this step on purpose: " + (
                    f"it is a retry, and what comes after the step {execution.rerouted!r} was changed after it ran" if execution.rerouted else
                    f"{who!r} ended the execution, and may have been meant to" if who and who == execution.ended_by else f"{who!r} comes before it, and can hand on nothing or go another way" if who else "nothing that failed leads straight to it")
                if not rule and not together and not execution.rerouted and not execution.ended_by:
                    f.could_stop = list(dict.fromkeys(x for ways in reversed(_ways(execution, step.name)) for x in ways))
                if rule and rule.unnamed and not together:
                    f.reason += f". `only_when.decided_at` does not name {_or(rule.unnamed)}"
            elif said:
                f.verification, f.recoverable, f.human_required, f.changes, f.failure_class = UNKNOWN, False, True, [], c.UNSUPPORTED
                f.reason = f"n8n's record says that another step, {said!r}, did it, and {place(kind)} does not show it now. Someone may have removed it"
            elif sure:
                f.verification, f.recoverable, f.human_required, f.changes, f.failure_class = UNKNOWN, False, True, [], c.UNSUPPORTED
                f.reason = (f"{place(kind)} shows it is missing, but after a failure the workflow went on to {sure[0]!r}, which can have done it in another way. "
                            "Doing it now could make a second one, or bring back what somebody removed, so a person has to look")
            elif ambiguous and now < settled:
                f.verification, f.recoverable, f.wait_until, f.changes = UNKNOWN, False, settled, []
                f.reason = "the write may still be on its way. Look again after the settle time"
            elif kind in HELD and now - execution.baseline > TOO_OLD:
                f.verification, f.recoverable, f.human_required, f.changes, f.failure_class = UNKNOWN, False, True, [], c.UNSUPPORTED
                f.reason = f"the execution is more than {TOO_OLD.days} days old, " + ("and Slack may no longer show a message from then" if kind == MESSAGE else "and a person has to say whether to start writing to this lead now")
            elif not f.recoverable:
                f.reason += f". {c.CLASSES[cls].title}: {c.CLASSES[cls].strategy.removeprefix('None. ')}"
            elif wrong:
                f.recoverable, f.human_required = False, True
                f.reason = f"{place(kind)} shows it is missing, but a precondition of the policy does not hold: {', '.join(wrong)}"
        out.findings.append(f)
    _task_owner(out, destination)
    _task_without_owner(out, asked.get(OWNER))
    hold(out)
    return out


def _handled(kind: str, step: str, covered: set[str], execution: Execution) -> list[tuple[str, frozenset[str]]]:
    """The steps that the workflow went to for this lead only because something failed, and that did, or may have done, their work."""
    out: dict[str, frozenset[str]] = {}
    for e in (execution, *execution.earlier):
        for n, makes in sorted(e.instead.get(step, {}).items()):
            if n not in covered and _may_have_done(kind, n, e):
                out[n] = out.get(n, frozenset()) | makes
    return list(out.items())


def _may_have_done(kind: str, step: str, e: Execution) -> bool:
    s = e.step(step)
    return step in e.steps and (s.state != FAILED or c.classify_step(s, kind)[1] or s.batch or s.passes)


def _beside(kind: str, step: str, covered: set[str], execution: Execution) -> list[str]:
    """Other steps that ran for this lead and can have done this, of which nothing says that it was instead of this one."""
    return sorted({n for e in (execution, *execution.earlier) for n, makes in e.beside.get(step, {}).items() if kind in makes and n not in covered and _may_have_done(kind, n, e)})


def _or(names: list[str]) -> str:
    return " or ".join(repr(n) for n in names[:3]) + (f" or {len(names) - 3} more" if names[3:] else "")


def _said(kind: str, step: str, expected: dict[str, str], covered: set[str], execution: Execution) -> str:
    """Another step, whatever its place in the workflow, with the service's own answer that it made this for the lead. For lemlist
    `classify.lead_in` asks the same."""
    for e in (execution, *execution.earlier):
        for n in sorted(e.makes):
            if n == step or n in covered or kind not in e.makes[n]:
                continue
            for x in [y for y in e.step(n).items for y in (y, y.get("body")) if isinstance(y, dict)]:
                if kind == TASK:
                    old = x.get("metadata") if isinstance(x.get("engagement"), dict) else None                 # as HubSpot's older API and n8n's own node have it
                    values = old if isinstance(old, dict) else x.get("properties") if x.get("id") and isinstance(x.get("properties"), dict) else {}
                    if _title(str(values.get("subject" if values is old else "hs_task_subject") or "")) == _title(expected["subject"]):
                        return n
                if kind == MESSAGE and (x.get("ts") or x.get("message_timestamp")) and x.get("channel") in (None, expected["channel"]) and isinstance(x.get("message"), dict) \
                        and _about(_plain(str(x["message"].get("text") or "")), _plain(expected["about"])):
                    return n
    return ""


def hold(out: Reconciliation) -> None:
    """The lead is written to, and people are told, only when everything before that is right, or the same plan puts it right first."""
    for i, f in enumerate(out.findings):
        other = next((x for x in out.findings[:i] if x.verification not in SETTLED and not x.recoverable), None)
        not_yet = "nobody is told yet" if f.kind == MESSAGE else "the lead is not added yet"
        if f.kind in HELD and f.recoverable and (why := out.unwritten.get(f.kind)):
            f.verification, f.reason, f.failure_class = UNKNOWN, f"{not_yet}, because {why}, and the policy does not cover it. Look at it first. If it does not matter, name it in `workflow.accept_failures_of`", c.UNSUPPORTED
            f.recoverable, f.human_required, f.changes, f.held = False, True, [], True
        elif f.kind in HELD and f.recoverable and other:
            f.verification, f.reason, f.failure_class = UNKNOWN, f"{not_yet}, because this is not settled: {other.label}. {other.reason}", other.failure_class
            f.recoverable, f.human_required, f.changes, f.wait_until, f.held = False, other.human_required, [], other.wait_until, True


def _task_owner(out: Reconciliation, destination: Destination) -> None:
    """A follow-up task that nobody will see is not a recovery."""
    task = next((f for f in out.findings if f.kind == TASK and f.recoverable), None)
    if not task:
        return
    rule = next((f for f in out.findings if f.kind == OWNER and f.verification != NOT_DUE), None)
    known = rule and (rule.recoverable or rule.verification == COMPLETE)
    who, why, cls = rule.expected.get(OWNER_FIELD) if rule and known else out.owner_id, "", c.INVALID_INPUT
    if rule and not known and not who:
        why = "it is not known who should own the task: " + rule.reason
    elif who and not (rule and rule.recoverable):           # one that is about to be assigned was checked already
        try:
            if who not in destination.active_owners():
                why = f"the contact's owner {who} is not an active HubSpot owner, so nobody would see the task"
        except DestinationError as e:
            why, cls = f"HubSpot could not say whether the contact's owner is active: {e}", READ_CLASS.get(e.kind, c.TRANSIENT)
            task.unread = True
    if why:
        task.verification, task.reason, task.failure_class, task.recoverable, task.human_required, task.changes = UNKNOWN, why, cls, False, c.CLASSES[cls].human, []


def _task_without_owner(out: Reconciliation, asked: Asked | None) -> None:
    """A task that is there and belongs to nobody is in nobody's own list. That is not done when the policy has an owner for this lead, or the step in
    n8n named one. Who it belongs to is not compared: a colleague may have taken it. Neither is it asked of a finished task."""
    f, task = next((x for x in out.findings if x.kind == TASK and x.verification == COMPLETE), None), out.task
    if not f or not task or task.owner or task.status == "COMPLETED":
        return
    rule = next((x for x in out.findings if x.kind == OWNER and x.verification != NOT_DUE), None)
    ours, gives = marker("") in task.body, out.execution.gives_owner.get(f.step)
    named = bool(gives) and not ours
    if not rule and not named:                  # on purpose, as far as anybody can tell: nobody asked for an owner
        f.reason += "" if task.owner is None else ". It has no owner, and the policy names none for this lead"
        return
    f.verification, f.human_required, f.failure_class = UNKNOWN, True, c.UNSUPPORTED
    if task.owner is None:
        f.reason += ", but HubSpot did not say whether it has an owner"
    elif rule and not named and rule.verification != COMPLETE and asked and asked.answer is None:
        f.reason += f", but it has no owner, and it is not known that it should have one. {asked.why[:1].upper()}{asked.why[1:]}"
    elif not rule and not out.owner_id and f.step in out.execution.looks_up_owner:          # perhaps the contact's owner, and then there was nothing to lose
        f.reason += (f", but it has no owner, and it is not known that it should have one. The HubSpot node {f.step!r} in n8n takes the owner from the data of the run, and the contact has no owner either. "
                     f"If the task should have one, give it one in HubSpot. {gives}")
    else:
        by_n8n = not ours and f.execution_state == REPORTED_SUCCESS
        where = ("" if not by_n8n else f"The HubSpot node {f.step!r} in n8n names an owner. {gives}" if gives else
                 f"The HubSpot node {f.step!r} in n8n names no owner" if gives == "" else f"Look at the owner that {f.step!r} sends in n8n")
        f.verification, f.failure_class = CONFLICTED, c.INVALID_MAPPING if by_n8n else c.UNSUPPORTED
        f.reason = ("Dexraflow made the task, but it has no owner now" if ours else "the contact has the task, but it has no owner") + ", so it is in nobody's own list. Give it one in HubSpot" + (f". {where}" if where else "")


def _judge(kind: str, policy: Policy, execution: Execution, step: Step, expected: dict[str, str], snapshot: Snapshot,
           destination: Destination, left: list[dict[str, str]], ours: Collection[str]) -> tuple[str, str, str, list[Change]]:
    """(verification, reason, class or "", changes). `left` gets the fields whose value in HubSpot the policy keeps."""
    changes, corrected = [], False
    rules = {f.name: f for f in policy.fields}
    for name, want in expected.items():
        fs, rule = snapshot.fields[name], rules.get(name) if kind == UPDATE else None
        keep = rule if name not in ours else None
        if not fs.defined:
            return UNKNOWN, f"HubSpot has no contact property named {name}", c.UNSUPPORTED, []
        if same(fs.value, want, rule.type if rule else "string") and not fs.empty:
            continue
        if keep and keep.keep_filled and not fs.empty:
            left.append({"field": name, "because": FILLED, "why": "HubSpot has a value already, and the policy keeps it"})
            continue
        if not fs.history_known:
            return UNKNOWN, f"HubSpot did not show when {name} was last changed", c.UNSUPPORTED, []
        if keep and keep.keep_changed and changed_since(fs, execution):
            left.append({"field": name, "because": CHANGED, "why": f"it was {'cleared' if fs.empty else 'changed'} in HubSpot after the execution started{_by(fs)}, and the policy keeps that"})
            continue
        if kind == OWNER and not fs.empty:
            return CONFLICTED, "the contact already has another owner. It is left alone", c.CONCURRENT, []
        if changed_since(fs, execution):
            if not (policy.correct_mapping and kind == UPDATE and _wrote_it(step, name, fs)):
                return CONFLICTED, f"{name} was changed in HubSpot after the execution started{_by(fs)}. The newer value is kept", c.CONCURRENT, []
            corrected = True
        changes.append(Change(name, fs.value, want, fs.changed_at.isoformat() if fs.changed_at else None))
    if not changes:
        every = "every expected value" + (", apart from what the policy leaves as it is" if left else "")
        return COMPLETE, "HubSpot already has " + ("the expected owner" if kind == OWNER else every), "", []
    if kind == OWNER and expected[OWNER_FIELD] not in destination.active_owners():
        return UNKNOWN, f"owner {expected[OWNER_FIELD]} is not an active HubSpot owner", c.INVALID_INPUT, []
    names = ", ".join(x.field for x in changes)
    if corrected:
        return INCOMPLETE, f"the workflow wrote another value than its own source says: {names}", c.INVALID_MAPPING, changes
    return INCOMPLETE, f"HubSpot shows this was never written: {names}", "", changes


def _by(fs: FieldState) -> str:
    return f" ({fs.changed_by})" if fs.changed_by else ""


def _title(text: str) -> str:
    """For comparing only: without case, with one space between two words, and with one kind of apostrophe."""
    return " ".join(unicodedata.normalize("NFKC", text).replace("\u2019", "'").replace("\u2018", "'").split()).casefold()


def _task_ids(execution: Execution, step: str) -> set[str]:
    """The ids that HubSpot gave this step for what it made, as n8n kept its answer: also from HubSpot's older API, which n8n's own node uses.
    Of a batch those of every lead: which contact a task belongs to is for HubSpot to say."""
    out = set()
    for e in (execution, *execution.earlier):
        for item in (e.whole or e).step(step).items:
            for x in (item, item.get("body")):
                if isinstance(x, dict) and not x.get("error"):
                    old = x.get("engagement")
                    out.add(str((old if isinstance(old, dict) else x).get("id") or ""))
    return out - {""}


def _others(tasks: list[Task]) -> str:
    n = len(tasks)
    return f"the contact has {n} other task{'s' if n > 1 else ''} from after this execution began"


def _judge_task(out: Reconciliation, step: Step, expected: dict[str, str], snapshot: Snapshot, destination: Destination, key: str,
                ambiguous: bool, others: list[Task]) -> tuple[str, str, str, list[Change]]:
    """`others` gets the tasks that were made since the execution began, and that nothing shows to be this one. `out.task` gets this one."""
    execution = out.execution
    tasks, named, since = destination.tasks(snapshot.object_id), _task_ids(execution, step.name), execution.baseline - SKEW
    ours = [t for t in tasks if marker(key) in t.body]
    fits = [t for t in tasks if t not in ours and (t.id in named or _title(t.subject) == _title(expected["subject"]))]
    if any(t.created_at is None for t in fits):
        return UNKNOWN, "HubSpot did not say when a task with this subject was created", c.UNSUPPORTED, []
    recent = ours + [t for t in fits if t.created_at >= since]
    if len(recent) > 1:
        return CONFLICTED, f"the contact has {len(recent)} such tasks already", c.DUPLICATE, []
    if recent:
        out.task = recent[0]
        return COMPLETE, "the contact already has the task" + ("" if recent == ours or _title(recent[0].subject) == _title(expected["subject"]) else
                                                              ", by the id in n8n's record. Its title is not the one in the policy"), "", []
    others += [t for t in tasks if t.created_at is None or t.created_at >= since]
    if ambiguous:
        gone = execution.whole is None and named and not any(t.id in named for t in tasks)         # of a batch the ids are also those of other leads
        return UNKNOWN, (("n8n's record has the id of the task, and the contact has no such task now. Someone may have deleted it, or it was never linked to the contact. " if gone else
                          "n8n may have created the task, and HubSpot shows none on the contact. ") + (f"Please check: {_others(others)}, with another title. " if others else "") +
                         "Creating it could make a second one, so a person has to look"), c.AMBIGUOUS, []
    return INCOMPLETE, "the contact has no such task, and the step of the workflow did not create it", "", [Change("task", None, expected["subject"])]


def _judge_enrollment(execution: Execution, step: Step, expected: dict[str, str], snapshot: Snapshot, outreach: OutreachDestination | None,
                      ambiguous: bool) -> tuple[str, str, str, list[Change]]:
    if outreach is None:
        return UNKNOWN, "no lemlist connection is set up here", c.UNSUPPORTED, []
    campaign, email = expected["campaign"], expected["email"]
    there = outreach.enrollments(email)
    if any(e.campaign == campaign for e in there):
        return COMPLETE, "the lead is in the campaign", "", []
    if step.state == REPORTED_SUCCESS:
        said = step.items[0] if len(step.items) == 1 else {}
        if said.get("campaignId") not in (None, campaign):
            return UNKNOWN, f"n8n added the lead to the campaign {str(said['campaignId'])[:40]}, which is not the one in the policy", c.UNSUPPORTED, []
    if there:                               # two campaigns would write to the same person at the same time
        names = ", ".join(sorted({e.campaign_name[:60] or e.campaign for e in there}))
        return CONFLICTED, f"the lead is already in another lemlist campaign: {names}. A person has to decide", c.UNSUPPORTED, []
    # A lost answer is no obstacle, because lemlist refuses a second one. A run that did add the lead is: then someone removed it.
    runs = (execution, *execution.earlier)
    chain = [e.step(step.name) for e in runs]
    if execution.reuses_old_steps or any(c.added_lead(s) for s in chain) or any(c.lead_in(e.whole or e, campaign, email) for e in runs) or any(e.retry_success_id not in (None, execution.id) for e in runs):
        return UNKNOWN, "n8n's record says that the lead was added, and it is not in the campaign now. Someone may have removed it", c.UNSUPPORTED, []
    if any(c.classify_step(s, ENROLL)[0] == c.DUPLICATE for s in chain):
        return UNKNOWN, "lemlist refused n8n's request, because the address was in use there already. A person has to look", c.DUPLICATE, []
    has, out = snapshot.fields["email"], snapshot.fields[OPTED_OUT]
    if (has.value or "").strip().casefold() != email.casefold():
        return CONFLICTED, "the contact has another email address in HubSpot than the one the workflow used", c.UNSUPPORTED, []
    if not out.defined:
        return UNKNOWN, "HubSpot does not show whether the contact opted out of email", c.UNSUPPORTED, []
    why, known = outreach.standing(email)
    if (out.value or "").strip().lower() not in ("", "false"):
        why = "the contact has opted out of email in HubSpot"
    if why:                                 # clearly read, so this is not "unknown": an approved plan ends here
        return CONFLICTED, f"{why}, so the lead is not added", c.UNSUPPORTED, []
    try:
        now = outreach.campaign(campaign)
    except DestinationError as e:
        if e.code != "DX602":               # another 404 says nothing about the campaign
            raise
        return UNKNOWN, f"{e}. Check the id {campaign} in the policy", c.INVALID_INPUT, []
    if now.status not in GOES_ON:
        return CONFLICTED, f"the lemlist campaign is not going on (its status is {now.status[:20]})", c.UNSUPPORTED, []
    # All of this is part of what is approved: a campaign that is started or set to launch by itself afterwards stops the plan.
    only = f" when their email status is {' or '.join(now.only)}. Any other lead waits for a review. Emails" if now.only else ", so emails"
    starts = {True: f"launches new leads by itself{only} to this person can start at once", False: "keeps a new lead for review, until someone launches it in lemlist",
              None: "may launch new leads by itself: lemlist did not say. Expect emails to this person to start at once"}[now.launches]
    doubt = (". n8n got no clear answer when it tried" if ambiguous else "") + (
        ". lemlist knows this person already, so please check that nobody removed them from the campaign on purpose" if known else "")
    return INCOMPLETE, f"the lead is in no lemlist campaign. The campaign {now.name[:80]!r} has the status {now.status}, and {starts}{doubt}", "", [Change("campaign", None, campaign)]


def _plain(text: str) -> str:
    """For comparing only: without Slack's marks for bold, italics and so on, without case, and with one kind of apostrophe."""
    text = unicodedata.normalize("NFC", text).replace("\u2019", "'").replace("\u2018", "'")
    text = re.sub(r"(?<!\w)[*_~`]+|(?<![*_~`])[*_~`]+(?!\w)", "", text)
    return "\n".join(" ".join(line.split()) for line in text.splitlines()).casefold()


def _mentions(says: str, value: str) -> bool:
    """`value` as a whole: 555 is not in 15550, nor ada@example.com in ada@example.com.au."""
    words = r"\s+".join(re.escape(w) for w in value.split())
    return bool(re.search(r"(?<![\w.%+@/-])(?<!\w')" + words + r"(?![\w@-]|[./]\w)", says))


def _about(says: str, value: str) -> str:
    """Is this lead meant? "yes", "maybe" or "". An address is exact, except inside a path. A name is not: "Ann Lee"
    can be a part of "Ann Lee Smith", "Smith" of "Smith & Sons", and some scripts put no space between words."""
    if "@" in value:
        return "yes" if _mentions(says, value) else "maybe" if _mentions(says.replace("/", " "), value) else ""
    if value not in " ".join(says.split()):
        return ""
    joined = "".join("x" if unicodedata.category(x)[0] == "M" else x for x in says)            # \w leaves out vowel signs
    alone = any(not re.search(r"[\w&] ?\Z", joined[max(0, m.start() - 2):m.start()]) and not re.match(r" ?[\w&]", joined[m.end():m.end() + 2])
                for m in re.finditer(re.escape(value), says))
    return "yes" if alone and _mentions(says, value) else "maybe"


def _is_it(m: Message, expected: dict[str, str], key: str, others: set[str] | frozenset[str] = frozenset()) -> str:
    """Is this the message? "yes", "maybe" (a person has to look) or "". Only an app's message can be a "yes" by its
    words: a person who writes the same ones may as well be asking where it is. One that also names one of `others`, the
    other leads of the batch, can be about that one."""
    if m.key == key or marker(key) in m.text:
        return "yes"
    says, text, about = _plain(m.text), _plain(expected["text"]), _plain(expected["about"])
    if text not in " ".join(says.split()):
        return ""
    if m.key or marker("") in m.text:        # Dexraflow's own, under another key: only its own line says who it is about
        return "yes" if _plain(f"Lead: {expected['about']}") == _own_line(says, text) else ""
    rest = re.sub(r"\s+".join(re.escape(w) for w in text.split()), "|", says)
    told = _about(rest, about)
    if told == "yes" and any(x in rest and _about(rest, x) == "yes" for x in others):
        told = "maybe"
    return "yes" if told == "yes" and m.by_app and _mentions(says, text) else "maybe" if told else ""


def _own_line(says: str, text: str) -> str:
    """The line in which Dexraflow says who its message is about: the first one after the policy's text. A policy can add another called Lead."""
    lines = [x for x in says.split("\n") if x.startswith("lead: ")][sum(x.startswith("lead: ") for x in text.split("\n")):]
    return lines[0] if lines else ""


def _of_another(m: Message, expected: dict[str, str], execution: Execution) -> bool:
    """Did Dexraflow send this about another lead of this batch? Its own line says who it is about."""
    line, mine = _own_line(_plain(m.text), _plain(expected["text"])), {_plain(f"Lead: {x}") for x in (expected["about"], execution.address)}
    return bool(m.key or marker("") in m.text) and line not in mine and line in execution.told_apart


def _addresses(policy: Policy, execution: Execution) -> set[str]:
    """The email addresses by which this lead is known, as `_plain` writes them."""
    out = {execution.address}
    for r in (policy.subject_ref if policy.subject_key == "email" else None, policy.correlation):
        try:
            out.add(str(value_of(r, policy, execution)) if r else "")
        except Unresolved:
            pass
    return {_plain(x.strip()) for x in out if _EMAIL.search(x)}


def _judge_message(execution: Execution, step: Step, expected: dict[str, str], channel: MessageDestination | None, key: str,
                   ambiguous: bool, addresses: set[str]) -> tuple[str, str, str, list[Change]]:
    if channel is None:
        return UNKNOWN, "no Slack connection is set up here", c.UNSUPPORTED, []
    messages = channel.messages(expected["channel"], execution.baseline - SKEW)
    # What Slack told n8n, when this step says so: n8n's own node calls the id `message_timestamp`.
    said = step.items[0] if step.state == REPORTED_SUCCESS and len(step.items) == 1 else {}
    sent, where = str(said.get("message_timestamp") or said.get("ts") or ""), said.get("channel")
    # One message that the workflow sends for all leads together names them all, and tells of each.
    others = set() if step.name in execution.once else {x.removeprefix("lead: ") for x in execution.told_apart} - {_plain(expected["about"]), _plain(execution.address)}
    two = step.name in execution.twins                       # then the one id that is known can be that of another message about this lead
    about = _plain(expected["about"])
    exact = any(_mentions(about, x) for x in addresses) if addresses else bool(_EMAIL.search(about))         # a name, a company or a deal can be another lead's too
    fits = [m for m in messages if _is_it(m, expected, key, others) == "yes"]
    there = [m for m in messages if m in fits and (exact or m.key == key or marker(key) in m.text) or (sent and not two and m.id == sent and where in (None, expected["channel"]))]
    if len(there) > 1:
        return CONFLICTED, f"the channel has {len(there)} such messages already", c.DUPLICATE, []
    if there:
        return COMPLETE, "the channel already has the message", "", []
    if fits:
        return UNKNOWN, "a message in the channel has these words, but `message.about` is not the lead's email address, so it can be about another lead. A person has to look", c.UNSUPPORTED, []
    if sent and isinstance(where, str) and where != expected["channel"]:
        return UNKNOWN, f"n8n sent a message to the channel {where[:30]}, which is not the one in the policy", c.UNSUPPORTED, []
    if sent and two:
        return UNKNOWN, "n8n sent a message about this lead, but this step had several items, so it can have been another message. A person has to look", c.UNSUPPORTED, []
    if sent:
        return UNKNOWN, "n8n sent the message, and it is not in the channel now. Someone may have deleted it", c.UNSUPPORTED, []
    if ambiguous:
        return UNKNOWN, ("n8n may have sent the message, and the channel shows none that fits. "
                         "Sending it could tell people twice, so a person has to look"), c.AMBIGUOUS, []
    if any(_is_it(m, expected, key, others) for m in messages):
        return UNKNOWN, "a message in the channel may already tell it, or be about another lead. A person has to look", c.UNSUPPORTED, []
    # Counted, because the approver has to know: one more of them after the approval stops the plan.
    # Not those Dexraflow sent about another lead of a batch: applying one lead would stop the approved plan of the next.
    near = sum(bool(_about(_plain(f"{m.text}\n{m.quoted}"), _plain(expected["about"]))) for m in messages if not (execution.item and _of_another(m, expected, execution)))
    return INCOMPLETE, ("the channel has no such message, and the step of the workflow did not send it"
                        + (f". Please check: {near} other message{'s' if near > 1 else ''} there mention{'' if near > 1 else 's'} this lead" if near else "")), "", [Change("message", None, expected["message"])]
