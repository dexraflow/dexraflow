"""Compare what should be true with what the destination shows. Reads only.

The rule throughout: only a direct read of the record proves that something is missing. An
error, a missing permission, a cut-off list, an empty search or a doubtful match is UNKNOWN.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..errors import mask
from . import classify as c
from .destinations import AUTH, PERMISSION, Destination, DestinationError
from .model import (COMPLETE, CONFLICTED, INCOMPLETE, NOT_EXECUTED, OUT_OF_SCOPE, OWNER, REPORTED_SUCCESS, TASK, UNKNOWN, UPDATE, Change, Execution,
                    FieldState, Finding, Snapshot, Step, operation_key)
from .policy import Policy, Ref, ValueProblem, checked, normalize, same

OWNER_FIELD = "hubspot_owner_id"
MAX_SHOWN = 1000                        # an approver has to be able to read every value whole
SKEW = timedelta(minutes=2)             # the two services' clocks may differ by this much
READ_CLASS = {AUTH: c.AUTHENTICATION, PERMISSION: c.PERMISSION}
LABEL = {UPDATE: "Update contact properties", OWNER: "Assign the owner", TASK: "Create the follow-up task"}


class Unresolved(Exception):
    def __init__(self, why: str, failure_class: str = c.INVALID_INPUT):
        super().__init__(why)
        self.why, self.failure_class = why, failure_class


@dataclass
class Reconciliation:
    execution: Execution
    findings: list[Finding] = field(default_factory=list)
    object_id: str | None = None
    owner_id: str | None = None                               # who has the contact now
    subject_problem: str = ""
    not_covered: list[str] = field(default_factory=list)      # steps that did not finish and no rule covers


def marker(key: str) -> str:
    """The text in a task's notes by which Dexraflow finds its own task again."""
    return f"Dexraflow recovery {key}"


def value_of(ref: Ref, policy: Policy, execution: Execution):
    """The authoritative value, from the one item the named step produced."""
    name = policy.sources[ref.source]
    step = execution.step(name)
    if name not in execution.known_steps:
        raise Unresolved(f"this version of the workflow has no step named {name!r}", c.UNSUPPORTED)
    if step.state != REPORTED_SUCCESS:
        raise Unresolved(f"the step {name!r}, which holds {ref.text()}, did not finish")
    if step.batch:
        raise Unresolved(f"the step {name!r} handled several items, so Dexraflow cannot tell which belongs to which record", c.UNSUPPORTED)
    if not step.items:
        raise Unresolved(f"the step {name!r} produced nothing")
    here = step.items[0]
    for part in ref.path:
        if isinstance(here, dict) and part in here:
            here = here[part]
        elif isinstance(here, list) and part.isdigit() and int(part) < len(here):
            here = here[int(part)]
        else:
            raise Unresolved(f"{ref.text()} is not in the output of {name!r}")
    if here is None or here == "" or isinstance(here, (dict, list)):
        raise Unresolved(f"{ref.text()} is empty" if here in (None, "") else f"{ref.text()} is not a single value")
    return here


def subject_of(policy: Policy, execution: Execution) -> str:
    return str(value_of(policy.subject_ref, policy, execution)).strip()


def expected_of(kind: str, policy: Policy, execution: Execution) -> dict[str, str]:
    """What should be true, from the policy and the execution alone. Only values that can be
    shown whole to the person who approves them."""
    out = _expected(kind, policy, execution)
    for name, value in out.items():
        if len(value) > MAX_SHOWN:
            raise Unresolved(f"the value for {name} is longer than {MAX_SHOWN} characters, too long to review")
        if mask(value) != value:
            raise Unresolved(f"the value for {name} looks like a password or key, and is not copied")
    return out


def _expected(kind: str, policy: Policy, execution: Execution) -> dict[str, str]:
    if kind == TASK:
        return {"subject": policy.task.subject, "body": policy.task.body}
    if kind == OWNER:
        raw = normalize(value_of(policy.owner.ref, policy, execution), "string")
        if policy.owner.routes:
            routes = dict(policy.owner.routes)
            if raw not in routes:
                raise Unresolved(f"the routing table has no owner for the value of {policy.owner.ref.text()}")
            raw = routes[raw]
        if not raw.isdigit():
            raise Unresolved(f"{policy.owner.ref.text()} is not a HubSpot owner id")
        return {OWNER_FIELD: raw}
    out = {}
    for rule in policy.fields:
        try:
            out[rule.name] = checked(value_of(rule.ref, policy, execution), rule)
        except ValueProblem as e:
            raise Unresolved(f"{rule.ref.text()} {e}") from None
    return out


def needed_fields(policy: Policy) -> list[str]:
    return list(dict.fromkeys([f.name for f in policy.fields] + ([OWNER_FIELD] if policy.owner or policy.task else [])
                              + [k for k, _ in policy.preconditions]))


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


def reconcile(policy: Policy, execution: Execution, destination: Destination, now: datetime) -> Reconciliation:
    """One finding per operation the policy describes."""
    out = Reconciliation(execution)
    kinds = policy.kinds()
    covered = {policy.step_for(k) for k in kinds}
    out.not_covered = [n for n in execution.known_steps if n not in covered and execution.step(n).state != REPORTED_SUCCESS] if execution.readable else []

    def finding(kind: str, state: str, why: str, cls: str = "", **kw) -> Finding:
        step = execution.step(policy.step_for(kind))
        known = c.CLASSES.get(cls)
        f = Finding(operation_key(destination.account_id, execution, policy.name, kind), kind, step.name, LABEL[kind], step.state, state, why,
                    cls, human_required=bool(known and known.human) and state != COMPLETE, **kw)
        f.recoverable = state == INCOMPLETE and bool(known and known.recoverable)
        if step.error:
            f.evidence.append(f"n8n: {step.name!r} failed: {step.error.message}" + (f" (HTTP {step.error.http_status})" if step.error.http_status else ""))
        else:
            f.evidence.append({"NOT_EXECUTED": f"n8n: {step.name!r} did not run", REPORTED_SUCCESS: f"n8n: {step.name!r} reported success"}
                              .get(step.state, f"n8n: no reliable record of {step.name!r}"))
        return f

    def all_unknown(why: str, cls: str = c.UNSUPPORTED, state: str = UNKNOWN, detail: str = "") -> Reconciliation:
        out.findings = [finding(k, state, why, cls, detail=detail) for k in kinds]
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

    # 2. Which record is it about?
    try:
        subject = subject_of(policy, execution)
        match = destination.find(policy.subject_key, subject, policy.subject_property)
        if match.state == "one":
            out.object_id = match.object_id
            snapshot = destination.read(match.object_id, needed_fields(policy))
        if match.state != "one" or snapshot is None:
            why = match.why or "HubSpot has no such contact"
            out.subject_problem = why
            many = match.state == "many"
            return all_unknown(why, c.DUPLICATE if many else c.UNSUPPORTED, CONFLICTED if many else UNKNOWN)
    except Unresolved as e:
        out.subject_problem = e.why
        return all_unknown(f"the contact cannot be identified: {e.why}", e.failure_class)
    except DestinationError as e:
        return all_unknown(f"HubSpot could not be read: {e}", READ_CLASS.get(e.kind, c.TRANSIENT), detail=e.detail)

    owner = snapshot.fields.get(OWNER_FIELD)
    out.owner_id = owner.value or None if owner else None

    # 3. One operation at a time.
    for kind in kinds:
        step = execution.step(policy.step_for(kind))
        if step.name not in execution.known_steps:
            out.findings.append(finding(kind, UNKNOWN, f"this version of the workflow has no step named {step.name!r}", c.UNSUPPORTED))
            continue
        if step.batch:
            out.findings.append(finding(kind, UNKNOWN, f"the step {step.name!r} handled several items. A partly finished batch needs a person", c.UNSUPPORTED))
            continue
        try:
            expected = expected_of(kind, policy, execution)
        except Unresolved as e:
            out.findings.append(finding(kind, UNKNOWN, f"what should be there is not known: {e.why}", e.failure_class))
            continue
        cls, ambiguous = c.classify_step(step)
        ambiguous |= execution.reuses_old_steps or any(c.classify_step(e.step(step.name))[1] for e in execution.earlier)     # a retry inherits every doubt
        ambiguous |= any(e.retry_success_id not in (None, execution.id) for e in (execution, *execution.earlier))     # n8n says another run finished it
        detail = ""
        try:
            state, why, cls2, changes = _judge(kind, policy, execution, step, expected, snapshot, destination,
                                               operation_key(destination.account_id, execution, policy.name, kind), ambiguous)
        except DestinationError as e:
            state, why, cls2, changes, detail = UNKNOWN, f"HubSpot could not be read: {e}", READ_CLASS.get(e.kind, c.TRANSIENT), [], e.detail
        cls = cls2 or ("" if state == COMPLETE else cls)
        f = finding(kind, state, why, cls, expected=expected, changes=changes if state == INCOMPLETE else [], detail=detail)
        f.human_required |= kind == TASK and state == UNKNOWN and ambiguous
        if state == INCOMPLETE:
            wrong = [k for k, v in policy.preconditions if snapshot.fields[k].value != v]
            settled = (step.ended_at or execution.stopped_at or execution.started_at) + timedelta(minutes=policy.settle_minutes)
            maybe = execution.likely.get(step.name, "") if kind != TASK and step.name not in execution.steps else ""
            if maybe:
                f.evidence.append(f"please check: {maybe!r} " + ("failed" if maybe in execution.steps else "comes before it and did not run") +
                                  ", and had it returned nothing, the workflow would have ended there without this step")
            if step.name not in execution.steps and step.name not in execution.due and not maybe:
                who = execution.blocked.get(step.name) or execution.likely.get(step.name)
                f.verification, f.recoverable, f.human_required, f.changes, f.failure_class = UNKNOWN, False, True, [], c.UNSUPPORTED
                f.reason = "HubSpot shows it is missing, but the workflow may have skipped this step on purpose: " + (
                    f"{who!r} ended the execution, and may have been meant to" if who and who == execution.ended_by else f"{who!r} comes before it, and can hand on nothing or go another way" if who else "nothing that failed leads straight to it")
            elif ambiguous and now < settled:
                f.verification, f.recoverable, f.wait_until, f.changes = UNKNOWN, False, settled, []
                f.reason = "the write may still be on its way. Look again after the settle time"
            elif not f.recoverable:
                f.reason += f". {c.CLASSES[cls].title}: {c.CLASSES[cls].strategy}"
            elif wrong:
                f.recoverable, f.human_required = False, True
                f.reason = f"HubSpot shows it is missing, but a precondition of the policy does not hold: {', '.join(wrong)}"
        out.findings.append(f)
    _task_owner(out, destination)
    return out


def _task_owner(out: Reconciliation, destination: Destination) -> None:
    """A follow-up task that nobody will see is not a recovery."""
    task = next((f for f in out.findings if f.kind == TASK and f.recoverable), None)
    if not task:
        return
    rule = next((f for f in out.findings if f.kind == OWNER), None)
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
    if why:
        task.verification, task.reason, task.failure_class, task.recoverable, task.human_required, task.changes = UNKNOWN, why, cls, False, c.CLASSES[cls].human, []


def _judge(kind: str, policy: Policy, execution: Execution, step: Step, expected: dict[str, str], snapshot: Snapshot,
           destination: Destination, key: str, ambiguous: bool) -> tuple[str, str, str, list[Change]]:
    """(verification, reason, class or "", changes)."""
    if kind == TASK:
        return _judge_task(execution, expected, snapshot, destination, key, ambiguous)
    changes, corrected = [], False
    types = {f.name: f.type for f in policy.fields}
    for name, want in expected.items():
        fs = snapshot.fields[name]
        if not fs.defined:
            return UNKNOWN, f"HubSpot has no contact property named {name}", c.UNSUPPORTED, []
        if same(fs.value, want, types.get(name, "string")) and not fs.empty:
            continue
        if not fs.history_known:
            return UNKNOWN, f"HubSpot did not show when {name} was last changed", c.UNSUPPORTED, []
        if kind == OWNER and not fs.empty:
            return CONFLICTED, "the contact already has another owner. It is left alone", c.CONCURRENT, []
        if changed_since(fs, execution):
            if not (policy.correct_mapping and kind == UPDATE and _wrote_it(step, name, fs)):
                who = f" ({fs.changed_by})" if fs.changed_by else ""
                return CONFLICTED, f"{name} was changed in HubSpot after the execution started{who}. The newer value is kept", c.CONCURRENT, []
            corrected = True
        changes.append(Change(name, fs.value, want, fs.changed_at.isoformat() if fs.changed_at else None))
    if not changes:
        return COMPLETE, "HubSpot already has " + ("the expected owner" if kind == OWNER else "every expected value"), "", []
    if kind == OWNER and expected[OWNER_FIELD] not in destination.active_owners():
        return UNKNOWN, f"owner {expected[OWNER_FIELD]} is not an active HubSpot owner", c.INVALID_INPUT, []
    names = ", ".join(x.field for x in changes)
    if corrected:
        return INCOMPLETE, f"the workflow wrote another value than its own source says: {names}", c.INVALID_MAPPING, changes
    return INCOMPLETE, f"HubSpot shows this was never written: {names}", "", changes


def _judge_task(execution: Execution, expected: dict[str, str], snapshot: Snapshot, destination: Destination, key: str,
                ambiguous: bool) -> tuple[str, str, str, list[Change]]:
    tasks = destination.tasks(snapshot.object_id)
    ours = [t for t in tasks if marker(key) in t.body]
    alike = [t for t in tasks if t not in ours and t.subject.strip().casefold() == expected["subject"].strip().casefold()]
    if any(t.created_at is None for t in alike):
        return UNKNOWN, "HubSpot did not say when a task with this subject was created", c.UNSUPPORTED, []
    recent = ours + [t for t in alike if t.created_at >= execution.baseline - SKEW]
    if len(recent) > 1:
        return CONFLICTED, f"the contact has {len(recent)} such tasks already", c.DUPLICATE, []
    if recent:
        return COMPLETE, "the contact already has the task", "", []
    if ambiguous:
        return UNKNOWN, ("n8n may have created the task, and HubSpot shows none on the contact. "
                         "Creating it could make a second one, so a person has to look"), c.AMBIGUOUS, []
    return INCOMPLETE, "the contact has no such task, and n8n never got to create it", "", [Change("task", None, expected["subject"])]
