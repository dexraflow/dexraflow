"""The states and records of the recovery engine. Nothing here knows n8n or HubSpot."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..util import parse_ts

# What the workflow tool says about a step
NOT_EXECUTED, REPORTED_SUCCESS, FAILED, UNKNOWN = "NOT_EXECUTED", "EXECUTION_REPORTED_SUCCESS", "FAILED", "UNKNOWN"
EXECUTION_STATES = (NOT_EXECUTED, REPORTED_SUCCESS, FAILED, UNKNOWN)
# What the destination shows. A reported success is never a verified completion.
COMPLETE, INCOMPLETE, CONFLICTED, OUT_OF_SCOPE = "VERIFIED_COMPLETE", "VERIFIED_INCOMPLETE", "CONFLICTED", "OUT_OF_SCOPE"
NOT_DUE = "NOT_DUE"                  # the policy's `only_when` says no for this lead, and the step did not run
VERIFICATION_STATES = (COMPLETE, INCOMPLETE, CONFLICTED, UNKNOWN, OUT_OF_SCOPE, NOT_DUE)
SETTLED = (COMPLETE, NOT_DUE)        # nothing is left to do, and nobody has to look
# What Dexraflow did about it
NONE, AWAITING, APPROVED, RECOVERING = "NONE", "AWAITING_APPROVAL", "APPROVED", "RECOVERING"
RECOVERED, RECOVERY_FAILED, REJECTED = "RECOVERED", "RECOVERY_FAILED", "REJECTED"
RECOVERY_STATES = (NONE, AWAITING, APPROVED, RECOVERING, RECOVERED, RECOVERY_FAILED, REJECTED)

# The five corrections that exist
UPDATE, OWNER, TASK = "update_contact_properties", "assign_contact_owner", "create_follow_up_task"
ENROLL, MESSAGE = "enroll_in_campaign", "send_channel_message"
ACTIONS = (UPDATE, OWNER, TASK, ENROLL, MESSAGE)           # in the order they are done
SIDE_EFFECTS = {UPDATE: "idempotent", OWNER: "idempotent", TASK: "creates a record", ENROLL: "creates a record", MESSAGE: "creates a record"}
CREATES = (TASK, ENROLL, MESSAGE)    # never sent again: they would be there twice, or back after a person removed them
HELD = (ENROLL, MESSAGE)             # these reach people, so they wait until everything before them is right
PLACE = {ENROLL: "lemlist", MESSAGE: "Slack"}           # where the outcome of an action is seen. HubSpot for all the others

LOOK_AT = {"HubSpot": "the contact in HubSpot", "lemlist": "the campaign in lemlist", "Slack": "the channel in Slack"}


# What a step that leads to one that did not run says about it: it handed something on to it, it handed on nothing that way, it
# did not get so far but always hands on, or it did not and could hand on nothing. Or it was one item for several leads.
GIVEN, AWAY, PASSES, OPEN, SHARED = "given", "away", "passes", "open", "shared"


UNCOVERED = ", and the policy does not cover that"            # the end of the line about such a step in a plan


def place(kind: str) -> str:
    return PLACE.get(kind, "HubSpot")


def words_of(expected: dict) -> tuple[str, ...]:
    """The fixed words by which a task or a message is recognised: its subject, or its first line. For an enrollment the campaign.
    A subject with values of the lead is also known by what it is made of: a retry can have the name in another spelling."""
    first = expected.get("campaign") or expected.get("subject_parts") or expected.get("subject") or expected.get("text")
    return tuple(dict.fromkeys(str(x) for x in (first, expected.get("subject_parts") and expected.get("subject")) if x))


def target_of(kind: str, expected: dict) -> tuple:
    """Where a create goes and whom it is about: two with the same words and the same target are the same one, whatever the policy or the step is called."""
    return tuple(expected.get(k) for k in (("email",) if kind == ENROLL else ("channel", "about")))


_FRACTION = re.compile(r"\.(\d{1,9})(?=$|[Zz+-])")


def when(value: Any) -> datetime | None:
    """A time as an outside service sent it, or None when there is none. ValueError when it cannot
    be read. Python 3.10 accepts only 3 or 6 digits of a second, so the rest is filled up."""
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("not a time")
    if isinstance(value, str):
        value = _FRACTION.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), value.strip())
    try:
        at = parse_ts(value)
    except (OverflowError, OSError) as e:
        raise ValueError("not a time") from e
    if at and not 1970 <= at.year <= 2200:
        raise ValueError("not a plausible time")
    return at


def at_path(value: Any, path: tuple[str, ...]) -> Any:
    """What is there, or None."""
    for part in path:
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return None
    return value


def canonical(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def digest(data: Any) -> str:
    return hashlib.sha256(canonical(data).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- evidence
@dataclass
class StepError:
    message: str = ""
    http_status: int | None = None
    code: str = ""                       # a network code such as ETIMEDOUT


@dataclass
class Step:
    """One step (n8n: node) of one execution."""
    name: str
    state: str                           # one of EXECUTION_STATES
    runs: int = 0
    items: list[dict] = field(default_factory=list)       # its output, in memory only, never stored
    error: StepError | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    credential_kind: str = ""
    retried: bool = False                # the tool may have tried it several times and kept only the last result
    several: bool = False                # it was handed several items, or is part of a loop, whatever its own output shows
    by_item: bool = False                # FAILED only because an item it handed on has a field `error`: a request that failed, or a lead's own data
    passes: bool = False                 # `by_item`, but the error can be the one it was given: its own answer cannot be judged
    handed: bool = False                 # `by_item`, and the error is in the data that it only hands on: this step did not fail
    opaque: bool = False                 # it can do several things inside, such as a sub-workflow: a failure does not say none was done

    @property
    def batch(self) -> bool:
        return self.several or self.runs > 1 or len(self.items) > 1


@dataclass
class Execution:
    """One run of a workflow, in terms that do not depend on the tool."""
    connector: str
    instance: str                        # which server, without any key
    id: str
    workflow_id: str
    workflow_name: str = ""
    workflow_version: str = ""
    fingerprint: str = ""
    status: str = ""                     # success, error, crashed, canceled, running, waiting, unknown
    created_at: datetime | None = None
    started_at: datetime | None = None
    stopped_at: datetime | None = None
    retry_of: str | None = None
    retry_success_id: str | None = None
    root_id: str = ""                    # the first execution of a chain of retries
    root_known: bool = True             # False: the first execution of its retries could not be found
    earlier: list["Execution"] = field(default_factory=list)  # the executions this one retries, and their other retries before it
    due: set[str] = field(default_factory=set)                # steps that did not run only because an earlier one failed
    likely: dict[str, str] = field(default_factory=dict)      # as `due`, but behind this failed request, which could also have returned nothing
    blocked: dict[str, str] = field(default_factory=dict)     # behind this step, which can choose not to go on
    feeds: dict[str, list[tuple[str, str]]] = field(default_factory=dict, repr=False)        # step that did not run -> each step that leads straight to it, and what that says: GIVEN and so on
    leads_to: dict[str, set[str]] = field(default_factory=dict, repr=False)                  # every step of the workflow as it ran -> the steps it leads straight to, over any output
    sent_back: set[str] = field(default_factory=set)          # steps that handed an item on over their output for errors. The item does not always hold the error
    rerouted: str = ""                   # a step that ran before a retry, and whose results would go another way in the workflow of today: see `items.rerouted`
    cut: set[str] = field(default_factory=set)                # steps that something was still on its way to when it stopped
    looped: set[str] = field(default_factory=set)             # steps that lead back to themselves
    makes: dict[str, frozenset[str]] = field(default_factory=dict)                   # step -> which of CREATES it can make
    gives_owner: dict[str, str] = field(default_factory=dict)                        # steps that are n8n's own HubSpot node and make a task -> how the owner it names can get lost, "" when it names none
    looks_up_owner: set[str] = field(default_factory=set)     # those of them that take the owner from the data of the run, where there may be none
    instead: dict[str, dict[str, frozenset[str]]] = field(default_factory=dict)      # step -> the steps that the workflow goes to only after a failure there or before it -> what each can have made instead
    beside: dict[str, dict[str, frozenset[str]]] = field(default_factory=dict)       # step -> other steps that ran, are not known to be another way for it, and may be -> what each can have made
    before: dict[str, dict[str, bool]] = field(default_factory=dict)                 # step -> the steps before it that write -> is it a record of a CRM?
    saves: dict[str, bool] = field(default_factory=dict)                             # steps that can make a contact in HubSpot -> can it be sent again: it creates or updates in one, and no other step that writes ran
    asks: set[str] = field(default_factory=set)               # steps that ask somebody and wait for the answer: "send and wait for response"
    on_error: bool = False               # it failed, and the tool then started another workflow, whose record is not read
    ended_by: str = ""                   # the step that ended it, where that can have been the purpose: "stop and error", or code that throws
    several: set[str] = field(default_factory=set)            # steps in a loop, or behind one that was handed several items
    unsaved: str = ""                    # which executions of this workflow the tool was told not to keep, if any
    steps: dict[str, Step] = field(default_factory=dict)
    known_steps: list[str] = field(default_factory=list)      # every enabled step of the workflow as it ran
    readable: bool = True                # False: the detail is redacted, too large, or not saved
    why_unreadable: str = ""
    pinned: bool = False                 # a test run: some output was typed in by hand
    fetched: bool = True                 # False: the tool did not hand out the detail this time, which says nothing about the workflow
    raw: dict = field(default_factory=dict, repr=False, compare=False)        # the tool's own record, in memory only, to tell the leads of a batch apart
    # For one lead of an execution that handled several. The other fields are then as that lead alone saw them.
    item: str = ""                       # which lead: a digest of the address, never the address itself
    address: str = ""                    # in memory only
    position: int = 0                    # its place in the batch, from 1
    once: set[str] = field(default_factory=set)               # steps the workflow does one time for all leads together
    common: set[str] = field(default_factory=set)             # steps whose item is for several leads: a place in a list of theirs is not this lead's
    own: set[str] = field(default_factory=set)                # those of them whose item has the address of this lead alone: only a list that was made of it later has more
    twins: dict[str, list[dict]] = field(default_factory=dict, repr=False)    # step -> items without a known lead, one of which can be a second one of this lead
    same_contact: bool = False           # another lead of the batch leads to the same contact
    same_about: bool = False             # a message could not say which of two leads it is about
    told_apart: set[str] = field(default_factory=set, repr=False)             # the line that says who a message is about, for every lead of the batch
    of: int = 0                          # how many leads the batch has
    whole: "Execution | None" = field(default=None, repr=False, compare=False)
    leads: Any = field(default=None, repr=False, compare=False)               # of the whole execution: what `items.split` made of it
    refused: dict[str, int] = field(default_factory=dict, repr=False, compare=False)     # of the whole execution, with a policy for batches: `Split.refused`, also when one lead or none is on the list

    @property
    def baseline(self) -> datetime | None:
        """When the business operation began: a retry works with the data of the first execution,
        and a run from the editor can reuse the output of steps that ran long before."""
        every = (self, *self.earlier)
        return min((t for e in every for t in (e.started_at, *(s.started_at for s in e.steps.values())) if t), default=None)

    @property
    def reuses_old_steps(self) -> bool:
        """Some output comes from another execution, which this one does not name. A retry copies the
        steps that worked, with their old times: those are known from the execution that ran them."""
        def ran(e: Execution, s: Step) -> bool:
            return bool(e.started_at and s.started_at and s.started_at >= e.started_at - timedelta(seconds=1))
        known = {(n, s.started_at) for e in self.earlier for n, s in e.steps.items() if ran(e, s)}
        return bool(self.started_at) and any(s.started_at and s.started_at < self.started_at - timedelta(seconds=1) and (n, s.started_at) not in known
                                             for n, s in self.steps.items())

    @property
    def finished(self) -> bool:
        return self.status in ("success", "error", "crashed", "canceled")

    def step(self, name: str) -> Step:
        """The step, or why there is no record of it. Absence proves something only when the
        execution came to an end by itself and its detail can be read."""
        if name in self.steps:
            return self.steps[name]
        sure = self.readable and self.status in ("success", "error") and name in self.known_steps
        return Step(name, NOT_EXECUTED if sure else UNKNOWN, several=name in self.several)


# ---------------------------------------------------------------- destination
@dataclass
class FieldState:
    defined: bool                        # False: the destination does not know this property
    value: str | None = None
    changed_at: datetime | None = None   # when the current value was set, if known
    changed_by: str = ""                 # the kind of source, such as CRM_UI or INTEGRATION
    history_known: bool = True

    @property
    def empty(self) -> bool:
        return self.value in (None, "")

    def seen(self) -> dict:
        return {"value": self.value, "changed_at": self.changed_at.isoformat() if self.changed_at else None}


@dataclass
class Snapshot:
    object_id: str
    fields: dict[str, FieldState]
    read_at: datetime | None = None


@dataclass
class Task:
    id: str
    subject: str
    body: str = ""
    created_at: datetime | None = None
    status: str = ""
    owner: str | None = None             # "": it has none. None: the destination did not say


@dataclass
class Message:
    """One message of a channel, as plain text, whoever sent it."""
    id: str
    text: str                            # one line per part, so that what is not said together does not look so
    key: str = ""                        # the operation Dexraflow sent it for
    by_app: bool = True                  # False: a person typed it
    quoted: str = ""                     # the text of an older message that this one only shows


# ---------------------------------------------------------------- operations and plans
@dataclass
class Change:
    field: str
    before: str | None
    after: str
    before_changed_at: str | None = None


@dataclass
class Finding:
    """One operation after reconciliation and classification."""
    key: str
    kind: str                            # one of ACTIONS
    step: str
    label: str
    execution_state: str
    verification: str
    reason: str
    failure_class: str = ""
    recoverable: bool = False
    human_required: bool = False
    changes: list[Change] = field(default_factory=list)
    expected: dict[str, Any] = field(default_factory=dict)
    evidence: list[str] = field(default_factory=list)
    recovery: str = NONE
    wait_until: datetime | None = None
    detail: str = ""                     # the destination's own words about a failed read: shown, never stored
    unread: bool = False                 # it could not be looked at now, so more can be known later
    held: bool = False                   # it could be done, but waits for an earlier one that is not settled
    only_when: dict[str, Any] = field(default_factory=dict)                  # the policy's `only_when` and what it saw: {decided_at, all: [{value, rule, saw}]}
    could_stop: list[str] = field(default_factory=list)                      # the workflow may have skipped it on purpose: the steps that can have decided that, for `only_when.decided_at`
    left_out: list[dict[str, str]] = field(default_factory=list)             # what the policy does not write here: {field, because, why}. Without the value
    other_tasks: list[datetime] = field(default_factory=list)                # when each task with another title was made on the contact since the execution began. Without Dexraflow's own


def operation_key(account: str, execution: Execution, policy_name: str, kind: str) -> str:
    """The same business operation always gets the same key: an execution seen twice, or its
    n8n retry, is not a second operation. In a batch each lead has its own, wherever it stands in the list."""
    root = execution.root_id or execution.retry_of or execution.id
    return digest([account, execution.connector, execution.instance, execution.workflow_id, root, policy_name, kind, *([execution.item] if execution.item else [])])[:24]
