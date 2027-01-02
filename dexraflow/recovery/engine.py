"""Detect, collect evidence, reconcile, classify, plan, approve, revalidate, execute, verify, record.

`inspect`, `detect` and `plan` only read. `apply` is the one place that writes, and it needs a
plan a person approved. It repairs the CRM outcome. It never resumes or retries the n8n execution.
"""
from __future__ import annotations

import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Collection, Iterator

from ..errors import DexraflowError, mask
from ..util import parse_ts, utcnow
from . import classify as c
from . import ledger as L
from . import policy as policies
from .destinations import EXISTS, NOT_SENT, RATE_LIMITED, UNAVAILABLE, Destination, DestinationError, MessageDestination, OutreachDestination
from .model import (APPROVED, AWAITING, COMPLETE, CONFLICTED, CREATES, ENROLL, FAILED, HELD, INCOMPLETE, LOOK_AT, MESSAGE, NONE, NOT_DUE, OWNER, RECOVERED, RECOVERING, RECOVERY_FAILED,
                    OUT_OF_SCOPE, REJECTED, REPORTED_SUCCESS, SETTLED, SIDE_EFFECTS, TASK, UNCOVERED, UNKNOWN, UPDATE, Execution, Finding, at_path, digest, operation_key, place, target_of, words_of)
from .policy import Policy
from .reconcile import OWNER_FIELD, SKEW, Reconciliation, Unresolved, _about, _asked, _plain, expected_of, hold, marker, needed_fields, reconcile, subject_of, value_of
from .items import Split, address_of, addresses, may_be_one, rerouted, split
from .sources import EvidenceSource, EvidenceUnavailable, Listing
from .together import Look

EARLIER = timedelta(days=30)    # how far back other runs are searched for one that added the same lead
NEWER_LIMIT = 1000             # later executions read to make sure none is about the same record
VERIFY_WAITS = (1.0, 3.0)      # seconds between the reads that check a write
SLOWER = (5.0,)                # and one more when each look is faster, so that a list that lags gets as long as before
MAX_WAIT = 30.0
FRESH = timedelta(seconds=10)     # a write is sent only on a look at HubSpot that is not older than this,
LISTED = timedelta(minutes=2)     # and on a list of n8n's executions that is not older than this
LOOKS = 3
PATIENCE = (2.0, 4.0, 8.0, 16.0)  # seconds before it looks again when only this run may still use the approval, and something that has to be asked before a write gave no answer
LATE = timedelta(seconds=20)      # from the beginning of that look until the request leaves: the notes in between may not take longer
RETRY_CHAIN = 10
NOT_OURS = "nothing shows that Dexraflow wrote it"
WAS_THERE = "was there when this began, and is not listed now. Someone may have deleted it"
WAS_SEEN = "at an earlier look, and is not listed now. Someone may have deleted it, so Dexraflow does not make it again"
REPLACED = "was closed or taken over while this command was suspended, so it stopped"
MAY_ARRIVE = "it is there, but nothing shows that Dexraflow made it, and its request may still be on its way. Run this again after the settle time"
NOT_ALONE = {TASK: "Dexraflow's task is in HubSpot, but please look at the contact", ENROLL: "Dexraflow added the lead to the campaign, but please look there",
             MESSAGE: "Dexraflow's message is in the channel, but please look there"}
NOT_KNOWN = "How the contact stands now is not known"
THING, WHERE = {TASK: "the task", ENROLL: "the lead", MESSAGE: "the message"}, {TASK: "HubSpot", ENROLL: "the campaign", MESSAGE: "the channel"}
MAYBE_DONE = {TASK: "an earlier attempt may have created the task. Creating it again could make a second one",
              ENROLL: "an earlier attempt may have added the lead. If someone removed it since, adding it again would be wrong",
              MESSAGE: "an earlier attempt may have sent the message. Sending it again could tell people twice"}

EFFECTS = {
    UPDATE: ("The contact's update time changes. HubSpot workflows that watch these properties can start.",
             "Yes, by hand: the earlier values are in this plan. Dexraflow does not undo it."),
    OWNER: ("The new owner can get a HubSpot notification. HubSpot workflows that watch the owner can start.",
            "Yes, by hand: clear the owner. Dexraflow does not undo it."),
    TASK: ("The owner sees a new task and can get a reminder.", "Yes, by hand: delete the task."),
    ENROLL: ("lemlist can start to email this person: now, or when someone launches the lead there. It makes a contact with these values, or fills "
             "the empty fields of the one it has. A value whose name starts with company also goes to the company's record, which its other leads share.",
             "Only in part: remove the lead from the campaign in lemlist. An email that was sent stays sent."),
    MESSAGE: ("Everyone in the channel sees the message and can get a notification.",
              "No. An admin can delete the message in Slack, but people may have read it."),
}


SEE_HISTORY = "See what happened with `dexraflow recovery history`."
STANDS = "Nothing was written, and the approval still stands until it expires. Try again shortly, or fix what is named above."


SIGNED = "Sent by Dexraflow, because the workflow did not send it."


class _Once:
    """A service of which some reads are made once and kept, while the leads of a batch are looked at. Never while anything is written."""

    def __init__(self, service: Any, *names: str):
        self._service, self._names, self._known = service, names, {}

    def __getattr__(self, name: str) -> Any:
        real = getattr(self._service, name)
        if name not in self._names:
            return real

        def read(*args: Any) -> Any:
            if (name, args) not in self._known:
                self._known[name, args] = real(*args)
            return self._known[name, args]
        return read


def to_look_at(results: list[dict]) -> str:
    """What was recovered, but leaves something for a person to look at: the first reason."""
    return next((r["why"] for r in results if r["outcome"] == "recovered" and (NOT_KNOWN in r["why"] or r["why"].startswith(tuple(NOT_ALONE.values())))), "")


class _NotNow(Exception):
    """The last look before a write did not give a clear answer, and nothing was sent. `again`: see `NotSent`. `wait`: not before so many seconds."""

    def __init__(self, why: str, again: bool = False, wait: float = 0.0):
        super().__init__(why)
        self.again, self.wait = again, wait


class NotSent(DexraflowError):
    """From whoever is asked right before a write. `over`: the approval was taken back in this moment. `again`: something gave no answer, which can
    be over in a minute, and it is certain that nothing was noted. So whoever runs this tries the plan again, as after a silence of the database."""

    def __init__(self, why: str, over: bool = False, again: bool = False, reason: str = ""):
        super().__init__("DX502", why, "Nothing was written.", "Try again.", reason)
        self.over, self.again = over, again


# Why something was refused, for a program. The words for a person can change, these do not.
PURGED, PLAN_CHANGED, READ_ONLY, NOT_WAITING, WRONG_CODE = "values_removed", "plan_changed", "policy_read_only", "not_waiting", "wrong_code"
PLAN_EXPIRED, DECIDED, POLICY_UNREADABLE, POLICY_CHANGED = "plan_expired", "already_decided", "policy_unreadable", "policy_changed"
NOT_APPROVED, CLOSED, OTHER_ACCOUNT, NOT_CONFIRMED, RECORD_CHANGED = "not_approved", "closed", "other_account", "not_confirmed", "record_changed"
WORKER_REPLACED, OTHER_APPROVAL, APPROVAL_EXPIRED, NOT_GENUINE = "worker_replaced", "approval_for_another_version", "approval_expired", "approval_not_genuine"
# With these three, something was written, or may have been. With all others this command wrote nothing. An earlier one may have, when the plan
# had ended or was interrupted before: CLOSED, PLAN_CHANGED, PURGED and NOT_WAITING. The history says so
REPLACED_LATE, POLICY_CHANGED_LATE, INTERRUPTED = "worker_replaced_after_a_write", "policy_changed_while_applying", "interrupted_before"
POLICY_ELSEWHERE, TOO_OLD = "policy_elsewhere", "too_old"
ACCOUNT_SILENT = "account_silent"          # not a refusal: HubSpot was busy or away when it was asked whose the token is. That comes before everything else, and can be over in a minute
REASONS = (PURGED, PLAN_CHANGED, READ_ONLY, NOT_WAITING, WRONG_CODE, PLAN_EXPIRED, DECIDED, POLICY_UNREADABLE, POLICY_CHANGED, NOT_APPROVED, CLOSED,
           OTHER_ACCOUNT, NOT_CONFIRMED, RECORD_CHANGED, WORKER_REPLACED, OTHER_APPROVAL, APPROVAL_EXPIRED, NOT_GENUINE,
           REPLACED_LATE, POLICY_CHANGED_LATE, INTERRUPTED, POLICY_ELSEWHERE, TOO_OLD)


class Refused(DexraflowError):
    """Not applied, because something the approval relied on is no longer so. `reason` is one of REASONS."""

    def __init__(self, what: str, fix: str = "This command wrote nothing. Run `dexraflow recovery plan` again and review the new proposal.", *, reason: str):
        super().__init__("DX303", what, "An approval covers one exact plan, for a limited time, on an unchanged record.", fix, reason)


def not_said(e: DestinationError) -> DexraflowError:
    """When HubSpot was asked whose the token is. A token of another account, or one that is refused, is an answer, and no silence. When there was
    no token to ask with, whoever gives them knows why."""
    none = getattr(e.__cause__, "__cause__", None)
    silent = none.reason == ACCOUNT_SILENT if isinstance(none, DexraflowError) else e.kind in (RATE_LIMITED, UNAVAILABLE)
    return DexraflowError(e.code, str(e)[:1].upper() + str(e)[1:], None, None, ACCOUNT_SILENT if silent else "")


def _left_out(result: Reconciliation) -> list[dict[str, str]]:
    """What the policy does not write, of everything that is right or can be made right."""
    return [{"kind": f.kind, **x} for f in result.findings if f.recoverable or f.verification == COMPLETE for x in f.left_out]


def _not_due(result: Reconciliation) -> list[dict[str, Any]]:
    """What the policy's `only_when` leaves out for this lead, and by which values."""
    return [{"kind": f.kind, **f.only_when} for f in result.findings if f.verification == NOT_DUE]


class RecoveryEngine:
    def __init__(self, source: EvidenceSource, destination: Destination, ledger: L.Ledger, *,
                 clock: Callable[[], datetime] = utcnow, sleep: Callable[[float], None] = time.sleep, channel: MessageDestination | None = None,
                 outreach: OutreachDestination | None = None, policy_store: policies.PolicyFiles | None = None,
                 genuine: Callable[[dict], str] | None = None, together: Callable[[list[Callable[[], Any]]], None] | None = None,
                 spent: Callable[[int], bool] | None = None, still: Callable[[int], str] | None = None,
                 start: Callable[[Policy], tuple[datetime | None, datetime | None]] | None = None):
        """`genuine` looks at an approved plan before it is applied, and again right before each write. It says why the
        approval does not count, or "" when it does. Any other answer, or an error, writes nothing and leaves the approval as
        it is. It is for a worker that must not trust the database alone. Without it, the approval in the ledger is enough.

        `spent` says whether the approval of a plan was used up by a request, also by one that the service refused. Such a plan
        does not go back to "approved": it could never be applied.

        `still` is asked in the last moment, after everything was noted: why the approval of this plan does not count any more, or "".

        `start` gives two moments for a policy, or None for each: when the newest of its accounts was connected, and when the ledger was last put
        back to an earlier state. What began before either is not proposed, because nobody here knows what was done about it. Before the second one it
        is not carried out either, and nobody whom HubSpot already knew then is added to a campaign: what says that they were in it before may be lost.

        `together` sends the questions of one look at the same time (`together.at_once`). Without it they go out one after the other."""
        self.source, self.destination, self.ledger, self.clock, self.sleep, self.channel = source, destination, ledger, clock, sleep, channel
        self.outreach, self.policy_store, self.genuine, self.together, self.spent, self.still = outreach, policy_store or policies.PolicyFiles(), genuine, together, spent, still
        self.start = start
        self._account_ok = False
        self.listed: set[str] = set()                # the executions that the last `detect` found in the list
        self.unfinished = 0                          # how many executions the last `detect` left out because they had not ended
        self.refused = ""                            # what kind of failure the last write met, if it did
        self._looked, self._said = clock(), ""      # when n8n was last asked for later executions; HubSpot's words about a refusal
        self._recent: tuple[str, datetime, datetime, list[Execution]] | None = None     # read once per `detect`, and per look at a batch
        self._read_at = clock()                      # when that list was read
        self._kept: dict[str, Execution] | None = None                                  # while a batch is applied: its execution, which has ended and stays as it is
        self._history: tuple[str, datetime, Listing] | None = None                      # the runs of the last month, for a lead
        self._begun: dict[str, tuple[datetime | None, str | None]] = {}                  # when an execution started, and what it retries

    # ------------------------------------------------------------ looking
    def evidence(self, execution_id: str) -> Execution:
        if self._kept is None:
            return self._evidence(execution_id)
        if execution_id not in self._kept:
            found = self._evidence(execution_id)
            if not found.readable:                  # n8n may answer again for the next lead
                return found
            self._kept[execution_id] = found
        return self._kept[execution_id]

    def split(self, policy: Policy, execution: Execution) -> Split | None:
        """The leads of an execution that handled several, each with what its retries show of it. None when it had one, or the policy is for one."""
        if policy.max_batch_size == 1 or not policy.correlation or execution.workflow_id != policy.workflow_id or not execution.finished:
            return None
        if execution.leads is not None:
            return execution.leads
        step, path = policy.sources[policy.correlation.source], policy.correlation.path
        size = len(execution.step(step).items)
        out = split(execution, step, path, execution.earlier) if size <= policy.max_batch_size else Split(size=size)
        execution.refused = out.refused
        if out.size <= 1 and not (out.size and out.problem):
            return None
        if out.size > policy.max_batch_size:
            out = Split(size=out.size, problem=f"it handled {out.size} leads, and the policy allows {policy.max_batch_size} (`recovery.max_batch_size`)")
        for e in execution.earlier if out.leads else []:
            before = split(e, step, path, [x for x in execution.earlier if x is not e and x.started_at and e.started_at and x.started_at <= e.started_at])
            by = {x.item: x for x in before.leads}
            for lead in out.leads:
                if lead.item in by:
                    lead.earlier.append(by[lead.item])
                elif not before.size:               # it did not get as far as the list of leads, or n8n does not show it
                    lead.earlier.append(e)
                else:
                    lead.readable, lead.why_unreadable = False, f"it is a retry, and what execution {e.id} did for this lead cannot be told"
        self._mark_the_same(policy, execution, out)
        execution.leads = out
        return out

    @staticmethod
    def _mark_the_same(policy: Policy, execution: Execution, out: Split) -> None:
        """Two leads can lead to one contact, by a second address of it, and a message can name only their company."""
        plain = lambda value: " ".join(str(value).split()).casefold()     # noqa: E731
        listed = lambda ref: Counter(plain(at_path(i, ref.path)) for i in execution.step(policy.sources[ref.source]).items)     # noqa: E731
        contacts, told = listed(policy.subject_ref), Counter()             # of all items, also those whose lead is not clear
        around = listed(policy.message.about) if policy.message else Counter()
        about: list[tuple[Execution, str]] = []
        for lead in out.leads:
            try:
                lead.same_contact = contacts[plain(subject_of(policy, lead))] > 1
            except Unresolved:
                pass
            try:
                if policy.message:
                    about.append((lead, plain(value_of(policy.message.about, policy, lead))))
                    told[about[-1][1]] += 1
            except Unresolved:
                pass
        mine = {w: _plain(w) for w in {*told, *around}}           # as the message is looked for: a message that names the other one would count as sent for this one
        batch = {_plain(f"Lead: {w}") for w in {*mine, *(x.address for x in out.leads)}} if policy.message else set()
        for lead, words in about:
            lead.told_apart = batch
            lead.same_about = max(told[words], around[words]) > 1 or any(mine[words] in x and _about(x, mine[words]) == "yes" for w, x in mine.items() if w != words)

    def lead(self, policy: Policy, execution: Execution, item: str) -> Execution:
        """The part of the execution that is about this lead."""
        found = self.split(policy, execution) if item else None
        if not item:
            return execution
        mine = next((x for x in found.leads if x.item == item), None) if found and execution.readable else None
        return mine or replace(
            execution, item=item, readable=False, why_unreadable=execution.why_unreadable or found and found.problem or "it does not show this lead any more")

    def _evidence(self, execution_id: str) -> Execution:
        ex = self.source.execution(execution_id)
        at, ex.root_id = ex, ex.id

        def unreadable(why: str) -> Execution:
            ex.readable, ex.why_unreadable = False, why
            return ex
        for _ in range(RETRY_CHAIN):            # an n8n retry belongs to the operation of the first execution
            if not at.retry_of:
                break
            ex.root_id, ex.root_known = at.retry_of, False
            try:
                at = self.source.execution(at.retry_of)
            except EvidenceUnavailable:
                return unreadable("it is a retry, and the execution it retries cannot be read")
            ex.earlier.append(at)
            if at.pinned:
                return unreadable("it is a retry of a test run with pinned data")
            if at.started_at is None or at.workflow_id != ex.workflow_id:
                return unreadable("it is a retry, and the execution it retries cannot be understood")
            ex.root_known = not at.retry_of
        else:
            return unreadable("its chain of retries is too long to follow")
        if ex.earlier and ex.started_at:         # other retries of the same execution, made before this one
            try:
                found = self._since(ex.workflow_id, ex.baseline - timedelta(seconds=1))
            except EvidenceUnavailable as e:
                return unreadable(f"it is a retry, and the other retries could not be read: {e}")
            if not found.complete:
                return unreadable("it is a retry, and there are too many executions to find the other retries")
            family = {ex.id, *(e.id for e in ex.earlier)}
            for e in self._in_order(found.executions):
                if e.id not in family and e.retry_of in family:
                    family.add(e.id)
                    if e.started_at is None or e.started_at <= ex.started_at:
                        ex.earlier.append(e)
            ex.rerouted = rerouted(ex, ex.earlier)
            if ex.rerouted:                      # which steps were still to come is worked out with the workflow of today
                ex.due, ex.likely, ex.blocked = set(), {}, {}
        return ex

    def _since(self, workflow_id: str, start: datetime) -> Listing:
        """Every execution of the workflow since `start`, with its detail."""
        if self._kept is not None and not (self._recent and self._recent[0] == workflow_id and start >= self._recent[1] and self.clock() - self._read_at <= FRESH):
            self._read_ahead(workflow_id, start)
        if self._recent and self._recent[0] == workflow_id and start >= self._recent[1]:
            _, _, complete_from, rows = self._recent
            return Listing([e for e in rows if e.started_at is None or e.started_at >= start], start >= complete_from)
        return self.source.executions(workflow_id, start, NEWER_LIMIT, detail=True)

    def _read_ahead(self, workflow_id: str, start: datetime) -> None:
        """Read the list once for a whole `detect`, instead of once for each execution."""
        self._recent, self._read_at = None, self.clock()
        try:
            found = self.source.executions(workflow_id, start, NEWER_LIMIT, detail=True)
        except EvidenceUnavailable:
            return                              # each execution then asks, and reports, for itself
        times = [e.started_at for e in found.executions]
        if found.complete:
            self._recent = (workflow_id, start, start, found.executions)
        elif None not in times and times == sorted(times, reverse=True):       # the newest came first: complete back to the oldest one read
            self._recent = (workflow_id, start, times[-1] + timedelta(seconds=1), found.executions)

    @staticmethod
    def _in_order(executions: list[Execution]) -> list[Execution]:
        return sorted(executions, key=lambda e: (e.started_at is None, e.started_at.timestamp() if e.started_at else 0, e.id.zfill(20)))

    def inspect(self, policy: Policy, execution_id: str, item: str = "", approved: bool = False) -> Reconciliation:
        """What succeeded, what did not, and what HubSpot, lemlist and Slack show. Writes only to the local ledger.
        `item` names one lead of a batch. `approved`: it is for a plan that a person approved, so a key that was exchanged since does not end it."""
        return self.examine(policy, self.lead(policy, self.evidence(execution_id), item), approved)

    def examine(self, policy: Policy, execution: Execution, approved: bool = False) -> Reconciliation:
        self._check_account()
        for kind in HELD:
            if kind in policy.kinds():
                self._check_other(kind)
        result = self._reconcile(policy, execution)
        newer: tuple[str, str, str] | None = None
        for f in result.findings:
            if f.kind in HELD:                  # those before it are decided by now
                hold(result)
            if f.verification == NOT_DUE and (self.ledger.operation(f.key) or {}).get("recovery") != RECOVERED and any(x["result"] != L.NOT_APPLIED for x in self.ledger.attempts(f.key)):
                f.verification, f.reason, f.failure_class, f.human_required = UNKNOWN, f"{f.reason}. But an earlier write by Dexraflow may have done it. A person has to look", c.UNSUPPORTED, True
            if f.verification == INCOMPLETE and f.recoverable:
                old = self._too_old(policy, execution, result.object_id, f.kind, approved)
                stop = (UNKNOWN, old, c.UNSUPPORTED) if old else self._already_tried(f, policy, execution)
                if stop is None:
                    newer = newer or self._newer(policy, execution)
                    stop = newer if newer[0] else self._enrolled_before(f, policy, execution, result.object_id) if f.kind == ENROLL else None
                if stop:
                    f.verification, f.reason, f.failure_class = stop
                    f.recoverable, f.human_required, f.changes, f.unread = False, c.CLASSES[f.failure_class].human, [], f.failure_class == c.TRANSIENT
                    if f.kind == OWNER and not result.owner_id:
                        for t in (x for x in result.findings if x.kind == TASK and x.recoverable):      # it would belong to nobody
                            t.verification, t.reason, t.failure_class, t.wait_until = UNKNOWN, "it is not known who should own the task: " + f.reason, f.failure_class, f.wait_until
                            t.recoverable, t.human_required, t.changes, t.unread = False, f.human_required, [], f.unread
            if not execution.root_known:        # under the wrong key it would stay open for good
                continue
            self.ledger.record(f, execution_id=execution.id, execution_started=execution.started_at.isoformat() if execution.started_at else "", workflow_id=execution.workflow_id, policy=policy.name, policy_version=policy.version,
                               policy_digest=policy.digest, connector=execution.connector, destination=(self._other(f.kind) or self.destination).name,
                               account=self.destination.account_id, object="contact", object_id=result.object_id, **({"item": execution.item} if execution.item else {}), root_id=execution.root_id or execution.id, side_effect=SIDE_EFFECTS[f.kind])
        return result

    def _reconcile(self, policy: Policy, execution: Execution, skip: tuple[str, ...] = (), missing: tuple[str, ...] | None = None, last: str = "", ours: Collection[str] = ()) -> Reconciliation:
        """Compare with HubSpot, lemlist and Slack now, and remember what is there of a kind that is created:
        when a later look does not list it, a person deleted it or the list lags, and neither is a reason to make it.
        `missing`: the kinds that are not done yet, as far as known. `last`: the kind that is about to be written.
        `ours`: see `reconcile`."""
        with self._one_look(policy, execution, skip, missing, last):
            result = reconcile(policy, execution, self.destination, self.clock(), self.channel, skip, self.outreach, ours)
        for f in result.findings:
            if f.kind in CREATES and execution.root_known and f.expected and (f.verification == COMPLETE or f.verification == CONFLICTED and f.failure_class == c.DUPLICATE or f.kind == TASK and result.task):
                self.ledger.saw(f.key, words_of(f.expected), f.kind)
        return result

    @contextmanager
    def _one_look(self, policy: Policy, execution: Execution, skip: tuple[str, ...], missing: tuple[str, ...] | None, last: str) -> Iterator[None]:
        """Within it no question is sent twice, and those that `reconcile` will ask are sent at the same time. It decides nothing:
        a question too many costs a request, and one too few is asked when it is needed."""
        if self.together is None:
            yield
            return
        look, services = Look(), [getattr(s, "_service", s) for s in (self.destination, self.channel, self.outreach) if s]
        look.fields = needed_fields(policy, bool(execution.item))
        for s in services:
            s.look = look
        try:
            ahead = self._questions(policy, execution, skip, missing, last)
            if ahead:
                self.together(ahead)
            yield
        finally:
            for s in services:
                s.look = None

    def _questions(self, policy: Policy, execution: Execution, skip: tuple[str, ...], missing: tuple[str, ...] | None, last: str) -> list[Callable[[], Any]]:
        if execution.workflow_id != policy.workflow_id or not execution.finished or not execution.readable or execution.started_at is None:
            return []
        try:
            who = subject_of(policy, execution)
        except Unresolved:
            return []
        kinds = [k for k in policy.kinds() if k not in skip]
        steps = {k: execution.step(policy.step_for(k)) for k in kinds}
        kinds = [k for k in kinds if steps[k].name in execution.known_steps and not steps[k].batch]
        if kinds and not (kinds := [k for k in kinds if not (x := _asked(k, policy, execution)) or x.answer is not False]):
            return []
        if execution.same_contact:
            kinds = []
        todo = [k for k in kinds if (k in missing if missing is not None else steps[k].state != REPORTED_SUCCESS)]
        # What a batch keeps for all its leads while it is looked at is not asked again for each.
        kept = lambda service, name: name in getattr(service, "_names", ())     # noqa: E731
        # `last` is what is written next. What decides about that write is not asked ahead but when it is needed, so that its answer is as new as it can be.
        out = self.destination.questions(policy.subject_key, who, TASK in kinds and last != TASK, last != TASK and bool({OWNER, TASK} & {*todo}) and not kept(self.destination, "active_owners"))
        for kind, service in ((ENROLL, self.outreach), (MESSAGE, self.channel)):
            if kind not in kinds or service is None or kind == last:
                continue
            try:
                want = expected_of(kind, policy, execution)
            except Unresolved:
                continue
            if kind == ENROLL:
                out += service.questions(want["email"], want["campaign"] if ENROLL in todo and not kept(service, "campaign") else "")
            elif not execution.same_about and not kept(service, "messages"):
                out += service.questions(want["channel"], execution.baseline - SKEW)
        return out

    def _check_account(self) -> None:
        if not self._account_ok:
            try:
                self.destination.check_account()
            except DestinationError as e:
                raise not_said(e) from e
            self._account_ok = True

    def _other(self, kind: str) -> OutreachDestination | MessageDestination | None:
        """The service besides HubSpot that this kind of action writes to."""
        return self.outreach if kind == ENROLL else self.channel if kind == MESSAGE else None

    def _check_other(self, kind: str, must_answer: bool = False) -> None:
        """A missing or refused key stops everything. An outage of lemlist or Slack leaves only what waits for it open."""
        service = self._other(kind)
        if service is None:
            return
        try:
            service.check_account()
        except DestinationError as e:
            if must_answer or e.kind not in (RATE_LIMITED, UNAVAILABLE):
                raise DexraflowError(e.code, str(e)[:1].upper() + str(e)[1:]) from e

    def _already_tried(self, f: Finding, policy: Policy, execution: Execution) -> tuple[str, str, str] | None:
        """A finished operation is never repeated, and a create that may have worked never sent again."""
        tried, known = self.ledger.attempts(f.key), self.ledger.operation(f.key) or {}
        if known.get("recovery") == RECOVERED:
            done = {x["field"] for t in tried if t["result"] != L.NOT_APPLIED for x in self.ledger.attempted(t, f.key).get("changes", [])}
            new = [x.field for x in f.changes if x.field not in done]
            left = {x["field"] for t in tried for x in self.ledger.plan(t["plan"])["body"].get("left_out", []) if x["kind"] == f.kind}
            if done and new and len(new) == len(f.changes):
                return UNKNOWN, (f"Dexraflow already recovered this once, {'and left out' if left & {*new} else 'before the policy asked for'} {', '.join(new)}. A finished recovery is not reopened. "
                                 "Set it by hand, or describe it in a policy with another name"), c.UNSUPPORTED
            return CONFLICTED, f"Dexraflow already recovered this once, and {place(f.kind)} was changed since. It is not repeated", c.CONCURRENT
        if f.kind in CREATES:
            words = words_of(f.expected)
            family = {execution.root_id or execution.id, execution.id, *(e.id for e in execution.earlier)}
            if any(a["result"] != L.NOT_APPLIED for a in (*tried, *self.ledger.task_attempts(self.destination.account_id, execution.workflow_id, family, f.step, words, f.kind,
                                                                                                 target_of(f.kind, f.expected), execution.item))):
                return UNKNOWN, MAYBE_DONE[f.kind], c.UNSUPPORTED
            if known.get("verification") == COMPLETE and set(words_of(known.get("expected") or {}) or words) & set(words):
                self.ledger.saw(f.key, words, f.kind)        # an older version noted only the state, which this look replaces
            if self.ledger.seen(f.key, words, (f.kind, f.step, self.destination.account_id, execution.workflow_id, family, execution.item)):
                return UNKNOWN, f"{THING[f.kind]} was in {WHERE[f.kind]} {WAS_SEEN}", c.UNSUPPORTED
        if tried and tried[-1]["result"] in (L.INTENT, L.UNCERTAIN):
            until = parse_ts(tried[-1]["started_at"]) + timedelta(minutes=policy.settle_minutes)
            if self.clock() < until:
                f.wait_until = until
                return UNKNOWN, "an earlier write by Dexraflow may still be on its way. Look again after the settle time", c.TRANSIENT
        if self.ledger.used_up(tried) >= policy.max_attempts:
            return UNKNOWN, f"the policy allows {policy.max_attempts} attempt(s), and they are used up", c.UNSUPPORTED
        return None

    def _too_old(self, policy: Policy, execution: Execution, object_id: str | None, kind: str, approved: bool) -> str:
        """Why this is from before the moments that `start` gives, or "". A retry counts by its first execution."""
        connected, restored = self.start(policy) if self.start else (None, None)
        for at, what in ((restored, "Dexraflow's records were put back to an earlier state"), (None if approved else connected, "the account was connected")):
            if at and (not execution.root_known or execution.baseline is None or execution.baseline < at):
                return f"the execution began before {what} ({at:%Y-%m-%d %H:%M %Z}), so Dexraflow cannot know what was done about it since. A person has to look"
        if restored and kind == ENROLL and object_id:
            try:
                found = self.destination.read(object_id, ["createdate"])
                made = parse_ts(found.fields["createdate"].value or "") if found else None
            except (DestinationError, ValueError, TypeError):
                made = None
            if made is None or made < restored:
                return f"nothing shows that the contact is newer than {restored:%Y-%m-%d %H:%M %Z}, so this lead may have been in the campaign before. A person has to look"
        return ""

    def _enrolled_before(self, f: Finding, policy: Policy, execution: Execution, object_id: str) -> tuple[str, str, str] | None:
        """Another run about the same person can have added the lead. If the lead is gone since, a person removed it."""
        gone = "and the lead is not in the campaign now. Someone may have removed it"
        if self.ledger.enrolled(self.destination.account_id, object_id, f.expected["email"], f.expected["campaign"]):
            return UNKNOWN, f"Dexraflow saw this lead in the campaign before, or may have added it, {gone}", c.UNSUPPORTED
        now = self.clock()
        if not self._history or self._history[0] != policy.workflow_id or now - self._history[1] > LISTED:
            try:
                self._history = policy.workflow_id, now, self.source.executions(policy.workflow_id, now - EARLIER, NEWER_LIMIT, detail=True)
            except EvidenceUnavailable as e:
                return UNKNOWN, f"earlier executions could not be checked for this lead: {e}", c.TRANSIENT
        found, family, us = self._history[2], {execution.id, *(e.id for e in execution.earlier)}, f.expected["email"].casefold()
        doubt = []
        for e in found.executions:
            if e.id in family:
                continue
            there = UNKNOWN, f"execution {e.id} added this lead, {gone}", c.UNSUPPORTED
            if c.lead_in(e, f.expected["campaign"], us, policy.max_batch_size > 1):        # that is proof also in a run that is no evidence otherwise
                return there
            step, ours = e.step(f.step), self._same_lead(policy, execution, e)
            if ours is False or f.step in e.steps and f.step not in e.known_steps:
                continue                        # someone else, or the step was switched off
            if not e.readable:
                if not (e.steps and e.status in ("success", "error") and f.step in e.known_steps and f.step not in e.steps):     # it ended before the step
                    doubt.append(e.id)
                continue
            added = c.added_lead(step)
            if not added and not c.may_have_added(step) and not (policy.max_batch_size > 1 and step.batch and step.state == FAILED and may_be_one(step, f.expected["campaign"], us)):
                continue                        # it never ran, or was clearly refused. An error of several items is about one of them
            if step.state == REPORTED_SUCCESS and step.items:
                here = [x for x in c.answers(step.items, policy.max_batch_size > 1) if x.get("campaignId") in (None, f.expected["campaign"])]
                whom = {str(x.get("email") or "").strip().casefold() for x in here}
                if us in whom:
                    return there
                if "" not in whom:              # other people, or another campaign
                    continue
            if ours and added and (step.state == REPORTED_SUCCESS or not step.batch):       # else it can be another item's
                return there
            doubt.append(e.id)
        if doubt:
            f.evidence.append(f"please check: {'executions' if doubt[1:] else 'execution'} {', '.join(doubt[:5])}{f' and {len(doubt) - 5} more' if doubt[5:] else ''} "
                              "may have added this lead before, n8n's record does not say")
        if not found.complete:
            f.evidence.append("please check: not all runs of the last 30 days were read, because there are too many, and one of them may have added this lead before")
        return None

    @staticmethod
    def _same_lead(policy: Policy, mine: Execution, other: Execution) -> bool | None:
        """Is the other run about the same person? By the address alone: the other values may be missing there."""
        if mine.item:
            return RecoveryEngine._has_lead(policy, mine, other)
        if RecoveryEngine._several(policy, other):
            return RecoveryEngine._among(policy, mine, other)
        for ref in (policy.enrollment.email, policy.correlation):
            try:
                if ref:
                    return str(value_of(ref, policy, mine)).strip().casefold() == str(value_of(ref, policy, other)).strip().casefold()
            except Unresolved:
                pass
        return RecoveryEngine._among(policy, mine, other)

    @staticmethod
    def _several(policy: Policy, other: Execution) -> bool:
        """Did the other run have a list of leads, or could it have, so that one item of a later step is only one of them?"""
        if policy.max_batch_size == 1 or not policy.correlation:
            return False
        step = other.step(policy.sources[policy.correlation.source])
        return step.batch or step.name in other.cut and step.name in other.steps

    @staticmethod
    def _among(policy: Policy, mine: Execution, other: Execution) -> bool | None:
        """Is this run's one lead in the list of the other run?"""
        if policy.max_batch_size == 1 or not policy.correlation:
            return None
        found = addresses(other, policy.sources[policy.correlation.source], policy.correlation.path)
        try:
            us = address_of(value_of(policy.correlation, policy, mine))
        except Unresolved:
            return None
        return us in found if us and found is not None else None

    @staticmethod
    def _has_lead(policy: Policy, lead: Execution, other: Execution) -> bool | None:
        """Is this lead among those of the other run? None when not all of them are known."""
        found = addresses(other, policy.sources[policy.correlation.source], policy.correlation.path)
        return None if found is None else lead.address in found

    def _newer(self, policy: Policy, execution: Execution) -> tuple[str, str, str]:
        """("", "", "") when no later execution is about the same record, else the state and why."""
        try:
            found = self._since(policy.workflow_id, execution.baseline - timedelta(seconds=1))
        except EvidenceUnavailable as e:
            return UNKNOWN, f"later executions could not be checked: {e}", c.TRANSIENT
        if not found.complete:
            return UNKNOWN, f"there are more than {NEWER_LIMIT} later executions, too many to rule out a newer value", c.UNSUPPORTED
        unsaved = next((e.unsaved for e in (*found.executions, execution) if e.unsaved), "")
        if unsaved:
            return UNKNOWN, (f"n8n is told not to save the {unsaved} executions of this workflow, so a later one about this contact "
                             "cannot be ruled out. Save them in the workflow's settings"), c.UNSUPPORTED
        subject = subject_of(policy, execution)
        family, doubt = {execution.id, *(e.id for e in execution.earlier)}, None
        known = set(family)
        for e in reversed(self._in_order(found.executions)):         # the newest decides
            if e.id in known or (e.started_at and (e.started_at < execution.baseline or self._lent_steps(e, execution))):
                continue
            same = True if e.retry_of in family else self._same_subject(policy, execution, subject, e)
            if same is not False and e.retry_of and e.retry_of not in family:
                begun = self._first_start(e, found.executions)
                if begun and begun < execution.baseline:
                    if not e.finished:
                        doubt = doubt or (UNKNOWN, f"execution {e.id} is a retry of an older one and has not finished, so it may still write older data", c.TRANSIENT)
                    continue                    # it carries older data. What it wrote is seen in HubSpot
                if begun is None:
                    doubt = doubt or (UNKNOWN, f"execution {e.id} is a retry, and the execution it retries cannot be read, so its data may be newer", c.TRANSIENT)
                    continue
            if same:
                return CONFLICTED, f"execution {e.id} is later and about the same contact. Look at that one instead", c.CONCURRENT
            if same is None and e.status == "new" and e.created_at and e.created_at < execution.baseline:
                doubt = doubt or (UNKNOWN, f"execution {e.id} has been queued in n8n since {e.created_at:%Y-%m-%d %H:%M} UTC and may still run with older data. "
                                  "Delete it in n8n if it is stuck", c.TRANSIENT)
            if same is None and doubt is None:
                doubt = UNKNOWN, f"execution {e.id} is later, and it is not clear which contact it is about: {self._why_unclear(policy, execution, e)}", c.UNSUPPORTED
        return doubt or ("", "", "")

    def _first_start(self, execution: Execution, listed: list[Execution]) -> datetime | None:
        """When the first execution of a retry chain started. None when that cannot be found out."""
        rows = {e.id: (e.started_at, e.retry_of) for e in listed}
        started, before = execution.started_at, execution.retry_of
        for _ in range(RETRY_CHAIN):
            if not before:
                return started
            if before not in rows and before not in self._begun:
                try:
                    e = self.source.execution(before)
                except EvidenceUnavailable:
                    return None
                if e.started_at is None or e.workflow_id != execution.workflow_id:
                    return None
                self._begun[before] = (e.started_at, e.retry_of)
            started, before = rows.get(before) or self._begun[before]
        return None

    @staticmethod
    def _why_unclear(policy: Policy, execution: Execution, other: Execution) -> str:
        if not other.finished:
            return f"it has not finished (n8n says {other.status})"
        if not other.readable:
            return other.why_unreadable
        if not policy.correlation:
            return "setting `subject.correlation` in the policy helps to tell"
        name = policy.sources[policy.correlation.source]
        if name in other.known_steps and name not in other.steps:
            return f"it did not get to {name!r}, where `subject.correlation` points. Point it at the first step. If it began at another trigger of this workflow, a person has to look"
        if policy.max_batch_size > 1 and name in other.cut and name in other.steps:
            return f"it stopped before all leads got to the step {name!r}. Point `subject.correlation` at an earlier step"
        if execution.item and name in other.steps:
            return f"not every item of its step {name!r} has an email address where `subject.correlation` points"
        for e, which in ((other, ""), (execution, f"in execution {execution.id}, ")):
            try:
                value_of(policy.correlation, policy, e)
            except Unresolved as why:
                return which + str(why)
        return "its contact cannot be read"

    @staticmethod
    def _lent_steps(other: Execution, execution: Execution) -> bool:
        """`other` came first, and this execution reuses the output of its steps."""
        return bool(execution.reuses_old_steps and other.started_at < execution.started_at and any(
            s.started_at and n in other.steps and other.steps[n].started_at == s.started_at for n, s in execution.steps.items()))

    @staticmethod
    def _same_subject(policy: Policy, execution: Execution, subject: str, other: Execution) -> bool | None:
        if policy.max_batch_size > 1:           # a contact can have several addresses
            ref = policy.subject_ref
            if subject.casefold() in {str(at_path(i, ref.path)).strip().casefold() for i in other.step(policy.sources[ref.source]).items}:
                return True
        if execution.item:
            return RecoveryEngine._has_lead(policy, execution, other)
        if RecoveryEngine._several(policy, other):      # the one contact it shows can be that of another of its leads
            return RecoveryEngine._among(policy, execution, other)
        try:
            return subject_of(policy, other).casefold() == subject.casefold()
        except Unresolved:
            pass
        if policy.correlation:
            try:
                mine, theirs = (str(value_of(policy.correlation, policy, e)).strip().casefold() for e in (execution, other))
                return mine == theirs
            except Unresolved:
                pass
        return RecoveryEngine._among(policy, execution, other)

    def detect(self, policy: Policy, lookback_hours: int, limit: int, include_success: bool = False, confirmed: Collection[str] = ()) -> tuple[list[Reconciliation], bool]:
        """Every unfinished outcome among recent executions, and whether the list was complete. `confirmed`: successful ones that an earlier look
        found complete. They are not read again: what changed since was changed by somebody else."""
        start = self.clock() - timedelta(hours=lookback_hours)
        found = self.source.executions(policy.workflow_id, start, limit)
        out = []
        self.unfinished = sum(e.status in ("new", "running", "waiting") for e in found.executions)
        self.listed = {e.id for e in found.executions}
        todo = [e for e in found.executions if e.status not in ("new", "running", "waiting") and (e.status != "success" or include_success and e.id not in confirmed)]
        if len(todo) > 1:
            self._read_ahead(policy.workflow_id, start)
        try:
            rows, seen = {e.id: e for e in found.executions}, set()

            def first(e: Execution) -> str:
                for _ in range(RETRY_CHAIN):
                    e = rows.get(e.retry_of or "", e)
                return e.retry_of or e.id
            ended = {first(e): rows[e.retry_success_id] for e in self._in_order(found.executions) if e.retry_success_id in rows}
            for e in todo:
                done = ended.get(first(e))      # n8n notes a success only on the execution it retried, not on the others of the chain
                if done and e.id != done.id and not e.retry_success_id and e.started_at and done.started_at and e.started_at <= done.started_at:
                    e.retry_success_id = done.id
                if e.id in seen:
                    continue
                if e.retry_success_id:          # n8n's own retry finished it: that one says how it ended
                    if e.retry_success_id in seen:
                        continue
                    try:
                        out += self.survey(policy, e.retry_success_id)
                        seen.add(e.retry_success_id)
                        continue
                    except EvidenceUnavailable:
                        pass
                seen.add(e.id)
                try:
                    out += self.survey(policy, e.id)
                except EvidenceUnavailable as why:
                    e.readable, e.why_unreadable, e.fetched = False, str(why), False
                    e.root_id = first(e)
                    e.root_known = e.root_id in rows
                    out.append(self.examine(policy, e))
        finally:
            self._recent = None
        return out, found.complete

    def survey(self, policy: Policy, execution_id: str) -> list[Reconciliation]:
        """`inspect` for every lead of an execution: one result, or for a batch one for each lead, in its order."""
        execution = self.evidence(execution_id)
        found = self.split(policy, execution)
        if found is None:
            return [self.examine(policy, execution)]
        if found.problem:
            return [self.examine(policy, replace(execution, readable=False, why_unreadable=found.problem))]
        self.ledger.note_unclear(execution.root_id or execution.id, found.unclear)
        for kind in policy.kinds():         # what was noted while it could not be taken apart is replaced by what is found for each lead
            old = self.ledger.operation(operation_key(self.destination.account_id, execution, policy.name, kind)) or {}
            if old.get("verification") in (UNKNOWN, CONFLICTED) and old["recovery"] == NONE and not self.ledger.attempts(old["key"]):
                self.ledger.set_recovery(old["key"], NONE, OUT_OF_SCOPE, "looked at lead by lead since")
        services, before = (self.destination, self.channel, self.outreach), self._recent
        start = execution.baseline - timedelta(seconds=1) if execution.baseline else None
        if start and (before is None or before[0] == policy.workflow_id and start < before[1]):      # a retry can be of a run from before the list of `detect`
            self._read_ahead(policy.workflow_id, start)
        # What is the same for every lead is read once. `apply` reads it again, for each lead.
        once: Any = _Once
        self.destination, self.channel, self.outreach = (once(self.destination, "active_owners"), self.channel and once(self.channel, "messages"),
                                                         self.outreach and once(self.outreach, "campaign"))
        try:
            # Those that cannot be told apart have no identity, so nothing about them is noted in the ledger.
            rows = found.leads + [replace(execution, item=f"unclear {n}", position=n, of=found.size, readable=False, why_unreadable=why, root_known=False, whole=execution)
                                  for n, why in found.unclear]
            return [self.examine(policy, x) for x in sorted(rows, key=lambda x: x.position)]
        finally:
            self.destination, self.channel, self.outreach = services
            self._recent = before

    # ------------------------------------------------------------ proposing
    def plan(self, policy: Policy, execution_id: str, by: str = "") -> tuple[dict | None, Reconciliation, bool]:
        """(the plan or None, what was found, whether the plan is new). For an execution about one lead."""
        return self.propose(policy, self.inspect(policy, execution_id), by)

    def propose(self, policy: Policy, result: Reconciliation, by: str = "", looked_at: datetime | None = None) -> tuple[dict | None, Reconciliation, bool]:
        """`by` is who asked for the plan. It is kept in the history, not in the plan, so that the same plan stays the same.
        `looked_at` is for a plan that no person asked for, and says when `result` was read: see `Ledger.add_plan`."""
        todo = [f for f in result.findings if f.recoverable]
        if not todo:
            return None, result, False
        ex = result.execution
        owner = next((f.expected.get(OWNER_FIELD) for f in result.findings if f.kind == OWNER and (f.recoverable or f.verification == COMPLETE)), None)
        actions = []
        for f in todo:
            cls = c.CLASSES[f.failure_class]
            a: dict[str, Any] = {"key": f.key, **({"only_when": f.only_when} if f.only_when else {}), "kind": f.kind, "label": f.label, "step": f.step, "expected": f.expected,
                                 "changes": [vars(x) for x in f.changes], "failure_class": f.failure_class, "explanation": f.reason,
                                 "strategy": cls.strategy, "evidence": f.evidence, "side_effects": EFFECTS[f.kind][0], "reversible": EFFECTS[f.kind][1]}
            if f.kind == TASK:
                a["task_owner"], a["owner_before"] = owner or result.owner_id, result.owner_id
            actions.append(a)
        left = _left_out(result)
        body = {
            "policy": {"name": policy.name, "version": policy.version, "digest": policy.digest, "path": str(Path(policy.path).resolve()) if policy.path else "", "mode": policy.mode},
            "workflow": {"connector": ex.connector, "id": ex.workflow_id, "name": ex.workflow_name, "version": ex.workflow_version, "fingerprint": ex.fingerprint,
                         "execution_id": ex.id, "status": ex.status, "started_at": ex.started_at.isoformat(),
                         **({"item": ex.item, "lead": ex.position, "of": ex.of} if ex.item else {})},
            "record": {"destination": self.destination.name, "account": self.destination.account_id, "object": "contact", "id": result.object_id},
            "succeeded": [s.name for s in ex.steps.values() if s.state == REPORTED_SUCCESS] + [f"{f.label} (verified in {place(f.kind)})" for f in result.findings if f.verification == COMPLETE],
            "remaining": [{"label": f.label, "state": f.verification, "why": f.reason} for f in result.findings if not f.recoverable and f.verification not in SETTLED],
            "not_covered": result.not_covered, "actions": actions, "preconditions": [list(p) for p in policy.preconditions],
            "approval_expiry_minutes": policy.approval_expiry_minutes,
            **({"failed_elsewhere": result.failed_elsewhere} if result.failed_elsewhere else {}),
            **({"left_out": left} if left else {}),          # approved too: when the plan is done, nobody comes back for these
            **({"not_due": not_due} if (not_due := _not_due(result)) else {}),
            **({"refused_before_the_list": ex.refused} if ex.refused else {}),      # the one lead on the list: whoever decides has to know that there were others
        }
        if self.channel and policy.message and any(f.kind == MESSAGE for f in todo):
            body["channel"] = {"destination": self.channel.name, "account": self.channel.account_id, "id": policy.message.channel}
        if self.outreach and policy.enrollment and any(f.kind == ENROLL for f in todo):
            body["outreach"] = {"destination": self.outreach.name, "account": self.outreach.account_id, "id": policy.enrollment.campaign}
        plan, new = self.ledger.add_plan(body, **({"by": by} if by else {}), **({"looked_at": looked_at, "usable": self._usable} if looked_at else {}))
        for f in todo:
            f.recovery = AWAITING if plan["status"] == L.WAITING else APPROVED
        return plan, result, new

    def _usable(self, meant: dict) -> bool:
        """Can a plan that names this policy still be approved? The same file can lie at two places."""
        try:
            return self.policy_store.newest(meant).digest == meant["digest"]
        except policies.PolicyError:
            return False

    # ------------------------------------------------------------ deciding
    @staticmethod
    def _altered(plan: dict) -> bool:
        """Its own number is part of what was approved: a copy of the row under another number is another plan."""
        return digest(plan["body"]) != plan["digest"] or plan["body"]["id"] != plan["id"]

    @staticmethod
    def _stop(plan: dict, what: str, reason: str) -> Refused:
        """A refusal before anything is written by this command. A plan that was interrupted may have been written before."""
        if plan["status"] != L.APPLYING:
            return Refused(what, reason=reason)
        return Refused(what, f"It was interrupted before, and may have been written then. Put back what changed and run this again: it only reads. Or look at the record, then close "
                       f"the plan with `dexraflow recovery cancel RP-{plan['id']}`.", reason=INTERRUPTED)

    def _intact(self, plan: dict) -> dict:
        if plan["body"].get("purged"):
            raise Refused(f"The details of RP-{plan['id']} were removed by `recovery purge`", reason=PURGED)
        if self._altered(plan):
            self.ledger.move(plan["id"], L.INVALIDATED, (L.WAITING, L.APPROVED), "its content no longer matches its digest")
            raise self._stop(plan, f"RP-{plan['id']} was changed after it was made", reason=PLAN_CHANGED)
        return plan

    def approve(self, plan_id: int, by: str, seen_digest: str, proof: dict | None = None, until: datetime | None = None) -> dict:
        """Record that `by` approved exactly the plan with this digest. Writes nothing to HubSpot.
        `proof` is kept with the approval, for `genuine`. With `until` it ends then, if that is earlier than the policy says."""
        plan = self._intact(self.ledger.plan(plan_id))
        if not by.strip():
            raise DexraflowError("DX602", "An approval needs a name")
        if plan["body"]["policy"]["mode"] != "approval_required":
            raise Refused(f"RP-{plan_id} comes from a read-only policy, so it cannot be approved", "Change `mode` in the policy to approval_required and plan again.", reason=READ_ONLY)
        if plan["status"] != L.WAITING:
            raise Refused(f"RP-{plan_id} is {plan['status'].replace('_', ' ')}, so it cannot be approved", reason=NOT_WAITING)
        if len(seen_digest) < 12 or not plan["digest"].startswith(seen_digest):
            raise Refused(f"The code given does not belong to RP-{plan_id} as it is now", "Look at it with `dexraflow recovery show` and use the code printed there.", reason=WRONG_CODE)
        now = self.clock()
        if now - parse_ts(plan["created_at"]) > timedelta(hours=L.PLAN_HOURS):
            self._close(plan, L.EXPIRED, L.LAPSED, NONE)
            raise Refused(f"RP-{plan_id} is more than {L.PLAN_HOURS} hours old", reason=PLAN_EXPIRED)
        self._same_policy(plan)
        ends = now + timedelta(minutes=plan["body"]["approval_expiry_minutes"])
        approval = {"by": by.strip()[:100], "at": now.isoformat(), "digest": plan["digest"], "expires_at": (min(ends, until) if until else ends).isoformat(), **({"proof": proof} if proof else {})}
        if not self.ledger.move(plan_id, L.APPROVED, (L.WAITING,), approval=approval, operations=APPROVED, by=approval["by"], digest=plan["digest"]):
            raise Refused(f"RP-{plan_id} was decided by someone else in the meantime", reason=DECIDED)
        return self.ledger.plan(plan_id)

    def reject(self, plan_id: int, by: str, why: str = "", cancel: bool = False, started: bool = True) -> dict:
        """Reject a proposal, or cancel an approval that was not applied yet. `started`: also close one that was interrupted."""
        plan = self.ledger.plan(plan_id)
        if cancel and started and plan["status"] == L.APPLYING:
            return self._give_up(plan, by, why)
        to, start = (L.CANCELLED, (L.WAITING, L.APPROVED)) if cancel else (L.REJECTED, (L.WAITING,))
        if not self.ledger.move(plan_id, to, start, why or ("cancelled" if cancel else "rejected"), operations=NONE if cancel else REJECTED, by=by):
            raise DexraflowError("DX602", f"RP-{plan_id} is {plan['status'].replace('_', ' ')}, so it cannot be {to}",
                                 fix="An approved plan can be cancelled until it is applied." if not cancel else None)
        return self.ledger.plan(plan_id)

    def _give_up(self, plan: dict, by: str, why: str) -> dict:
        """Close a plan that was interrupted and cannot be checked any more. What it did stays unknown."""
        with self.ledger.claim(self._record(plan), plan["id"]):
            if self.ledger.move(plan["id"], L.UNRESOLVED, (L.APPLYING,), why or "closed by hand. Whether it was written is not known", by=by, outcomes=self._known(plan)):
                for a in plan["body"]["actions"]:
                    if (self.ledger.operation(a["key"]) or {}).get("recovery") != RECOVERED:
                        self.ledger.set_recovery(a["key"], RECOVERY_FAILED if self.ledger.attempts(a["key"]) else NONE)
        return self.ledger.plan(plan["id"])

    def _known(self, plan: dict) -> dict[str, str]:
        """How each change of an interrupted plan stands, as far as the ledger knows."""
        out, noted = {}, self.ledger.outcomes(plan["id"])
        for a in plan["body"]["actions"]:
            sent = any(x["plan"] == plan["id"] and x["result"] != L.NOT_APPLIED for x in self.ledger.attempts(a["key"]))
            op = self.ledger.operation(a["key"]) or {}
            there = op.get("recovery") == RECOVERED
            right = there or noted.get(a["key"]) == "not_needed" or op.get("recovery") == NONE and op.get("verification") in SETTLED
            out[a["key"]] = "recovered" if sent and there else "unresolved" if sent else "not_needed" if right else "not_attempted"
        return out

    @staticmethod
    def _record(plan: dict) -> str:
        return "/".join(str(plan["body"]["record"][k]) for k in ("destination", "account", "object", "id"))

    def _same_policy(self, plan: dict) -> Policy:
        meant = plan["body"]["policy"]
        try:
            policy = self.policy_store.newest(meant)
        except policies.PolicyElsewhere as e:                   # another program's plan. It is not for this one to close it
            raise Refused(f"RP-{plan['id']} was made by another program: {e}", "Decide and apply it there.", reason=POLICY_ELSEWHERE) from e
        except policies.PolicyError as e:
            self._close(plan, L.INVALIDATED, "its policy can no longer be read", NONE)
            raise Refused(f"The policy of RP-{plan['id']} can no longer be read: {e}", reason=POLICY_UNREADABLE) from e
        if policy.digest != meant["digest"]:
            self._close(plan, L.INVALIDATED, "its policy was changed", NONE)
            raise Refused(f"The policy {meant['name']} was changed after RP-{plan['id']} was made", reason=POLICY_CHANGED)
        return policy

    def _close(self, plan: dict, status: str, why: str, state: str) -> None:
        self.ledger.move(plan["id"], status, (L.WAITING, L.APPROVED), why, operations=state)

    # ------------------------------------------------------------ writing
    def check_apply(self, plan_id: int) -> tuple[dict, list[dict], str]:
        """What `apply` would do now (`apply --dry-run`): the plan, each action, and what stands in
        the way ("" when nothing does). Changes neither HubSpot, lemlist, Slack nor the plan."""
        plan = self.ledger.plan(plan_id)
        body = plan["body"]
        if plan["status"] != L.APPROVED:
            return plan, [], {L.WAITING: "it has not been approved", L.APPLYING: "it was started before, so `apply` would only read and check it"}.get(
                plan["status"], f"it is {plan['status'].replace('_', ' ')}")
        ends = self._ends(plan)
        if self._altered(plan) or ends is None:
            return plan, [], "it was changed after it was made"
        if self.clock() >= ends:
            return plan, [], "its approval has expired"
        if why := self._doubt(plan):
            return plan, [], f"its approval does not count: {why}"
        try:
            policy = self.policy_store.newest(body["policy"])
        except policies.PolicyError as e:
            return plan, [], f"its policy cannot be read: {e}"
        if policy.digest != body["policy"]["digest"]:
            return plan, [], "its policy was changed"
        fresh = self.inspect(policy, body["workflow"]["execution_id"], body["workflow"].get("item", ""), True)
        rows = [{"label": a["label"], "state": state, "why": why + self._words(a, fresh)} for a in body["actions"] for state, why in [self._compare(a, plan, fresh)]]
        return plan, rows, next((r["why"] for r in rows if r["state"] not in ("ready", "done")), "")

    @staticmethod
    def _words(action: dict, fresh: Reconciliation) -> str:
        """The destination's own words about a failed read, for the screen. They are never stored."""
        said = next((f.detail for f in fresh.findings if f.key == action["key"]), "")
        return f". {place(action['kind'])} said: {said}" if said else ""

    def apply(self, plan_id: int, by: str = "") -> dict:
        """Make the approved correction, once, and read it back. Returns {status, results}. `by` is who started it, for the history."""
        plan = self._intact(self.ledger.plan(plan_id))
        finished = {"results": [], "note": "It was finished earlier. Nothing was written now."}
        if plan["status"] in (L.DONE, L.NOT_NEEDED):
            return {"status": plan["status"], **finished}
        if plan["status"] not in (L.APPROVED, L.APPLYING):
            what = "has not been approved" if plan["status"] == L.WAITING else f"is {plan['status'].replace('_', ' ')}"
            raise Refused(f"RP-{plan_id} {what}, so this writes nothing",
                          f"Review and approve it first: dexraflow recovery approve RP-{plan_id}" if plan["status"] == L.WAITING else
                          "Run `dexraflow recovery plan` again and review the new proposal.", reason=NOT_APPROVED if plan["status"] == L.WAITING else CLOSED)
        if plan["body"]["record"]["account"] != self.destination.account_id:
            raise self._stop(plan, f"RP-{plan_id} is for another HubSpot account", reason=OTHER_ACCOUNT)
        self._check_account()
        for kind, meant, what in ((ENROLL, plan["body"].get("outreach"), "lemlist team"), (MESSAGE, plan["body"].get("channel"), "Slack workspace")):
            service = self._other(kind)
            if meant and service:
                self._check_other(kind, must_answer=True)
                if meant["account"] != service.account_id:
                    raise self._stop(plan, f"RP-{plan_id} is for another {what}", reason=OTHER_ACCOUNT)
        with self.ledger.claim(self._record(plan), plan_id) as token:
            plan = self._intact(self.ledger.plan(plan_id))          # read again: now nobody else can move it on
            if plan["status"] == L.APPLYING:
                return self._after_crash(plan, token)
            if plan["status"] in (L.DONE, L.NOT_NEEDED):
                return {"status": plan["status"], **finished}
            if plan["status"] != L.APPROVED:
                raise Refused(f"RP-{plan_id} is {plan['status'].replace('_', ' ')}, so this writes nothing", reason=CLOSED)
            self._still_approved(plan)
            policy = self._same_policy(plan)
            for a in plan["body"]["actions"]:                       # the guard first: a refused write is not an attempt
                try:
                    if a["kind"] == MESSAGE:
                        self._channel().check_writable(MESSAGE, a["expected"]["channel"])
                    elif a["kind"] == ENROLL:
                        self._outreach().check_writable(ENROLL, a["expected"]["campaign"])
                    else:
                        self.destination.check_writable(a["kind"])          # and this may ask HubSpot the same
                except DestinationError as e:
                    raise not_said(e) if a["kind"] not in HELD else DexraflowError(e.code, str(e)[:1].upper() + str(e)[1:]) from e
            self._looked = self.clock()
            fresh = self.inspect(policy, plan["body"]["workflow"]["execution_id"], plan["body"]["workflow"].get("item", ""), True)
            if self._kept is not None:
                self._looked = min(self._looked, self._read_at)        # the list can be some seconds old, from the lead before
            if self.ledger.plan(plan_id)["status"] != L.APPROVED:       # this command was suspended, and another one went on
                raise self._replaced(plan)
            there = set()
            if why := next((x for a in plan["body"]["actions"] if (x := self._too_old(policy, fresh.execution, fresh.object_id, a["kind"], True))), ""):
                self._close(plan, L.INVALIDATED, why, NONE)
                raise Refused(f"RP-{plan_id} is too old: {why}", "This command wrote nothing.", reason=TOO_OLD)
            for a in plan["body"]["actions"]:
                state, why = self._compare(a, plan, fresh)
                if state == "done":
                    there.add(a["key"])
                if state == "unknown":
                    raise Refused(f"The current state could not be confirmed: {why}{self._words(a, fresh)}", STANDS, reason=NOT_CONFIRMED)
                if state == "changed":
                    self._close(plan, L.INVALIDATED, why, NONE)
                    raise Refused(f"RP-{plan_id} no longer fits: {why}", reason=RECORD_CHANGED)
            if not self.ledger.move(plan_id, L.APPLYING, (L.APPROVED,), held=(plan_id, token), **({"by": by} if by else {})):
                raise self._replaced(plan)
            return self._execute(plan, policy, fresh.execution, token, there)

    def _channel(self) -> MessageDestination:
        if self.channel is None:
            raise DestinationError(UNAVAILABLE, "no Slack connection is set up here", code="DX102")
        return self.channel

    def _outreach(self) -> OutreachDestination:
        if self.outreach is None:
            raise DestinationError(UNAVAILABLE, "no lemlist connection is set up here", code="DX102")
        return self.outreach

    @staticmethod
    def _ends(plan: dict) -> datetime | None:
        """When the approval of this plan as it is ends. None when there is no such approval, or it cannot be read."""
        try:
            return parse_ts(plan["approval"]["expires_at"]) if plan["approval"]["digest"] == plan["digest"] else None
        except (TypeError, KeyError, ValueError, AttributeError, OverflowError, OSError):
            return None

    def _still_approved(self, plan: dict) -> None:
        ends = self._ends(plan)
        if ends is None:
            self._close(plan, L.INVALIDATED, "the approval is for another version of the plan", NONE)
            raise Refused(f"The approval does not belong to RP-{plan['id']} as it is now", reason=OTHER_APPROVAL)
        if self.clock() >= ends:
            self._close(plan, L.EXPIRED, "the approval expired", NONE)
            raise Refused(f"The approval of RP-{plan['id']} has expired", reason=APPROVAL_EXPIRED)
        if why := self._doubt(plan):
            self._close(plan, L.INVALIDATED, f"its approval does not count: {why}", NONE)
            raise Refused(f"The approval of RP-{plan['id']} does not count: {why}", reason=NOT_GENUINE)

    def _doubt(self, plan: dict) -> str:
        """Why the approval does not count, or "". An answer that is not a text is no answer: "not sure" is never a yes."""
        if self.genuine is None:
            return ""
        try:
            why = self.genuine(plan)
        except DexraflowError:
            raise
        except Exception as e:
            raise DexraflowError("DX603", f"The approval of RP-{plan['id']} could not be checked: {type(e).__name__}: {mask(e, emails=True)[:200]}", fix="Nothing was written. Try again.") from e
        if not isinstance(why, str):
            raise DexraflowError("DX603", f"The approval of RP-{plan['id']} could not be checked: the check gave no answer", fix="Nothing was written. Try again.")
        return mask(why, emails=True)[:200]

    @staticmethod
    def _compare(action: dict, plan: dict, fresh: Reconciliation, strict: bool = False, sent: bool = False) -> tuple[str, str]:
        """Is the record still as it was when the plan was made? done, ready, changed or unknown."""
        f = next((x for x in fresh.findings if x.key == action["key"]), None)
        if f is None or (fresh.object_id and fresh.object_id != plan["body"]["record"]["id"]):
            return "changed", "the execution now points to another record"
        kept = {x["field"]: x["why"] for x in f.left_out}
        if f.verification == COMPLETE:
            theirs = next((x["field"] for x in action["changes"] if x["field"] in kept), None)
            task = fresh.task if sent and f.kind == TASK and action.get("task_owner") else None
            if task and marker(action["key"]) in task.body and not task.owner and task.status != "COMPLETED":         # without an owner in the policy `reconcile` does not ask for one
                return "changed", f"it was made for owner {action['task_owner']}, and HubSpot " + ("does not say who has it" if task.owner is None else "shows no owner of it")
            return ("done", f.reason) if theirs is None else ("changed", f"{theirs}: {kept[theirs]}")
        if f.verification == NOT_DUE:
            return "unknown" if sent else "changed", f"it is not due any more: {f.reason}"
        before = fresh.findings[:fresh.findings.index(f)]
        if f.held and not sent and any(x.verification == CONFLICTED for x in before):
            return "changed", f.reason             # it waits for something that was clearly read, and that a person changed
        if f.verification == UNKNOWN:              # not known is not "changed": the approval stands
            return "unknown", f.reason
        if not f.recoverable:
            return "changed", f.reason
        if f.expected != action["expected"] or [vars(x) for x in f.changes] != action["changes"]:
            return "changed", f"{place(f.kind)} or the source value is not what it was when the plan was made"
        kinds = {x.kind for x in fresh.findings}
        if not sent and (f.only_when != action.get("only_when", {}) or [x for x in plan["body"].get("not_due", []) if x["kind"] in kinds and x not in _not_due(fresh)]):
            return "changed", "the values by which `only_when` in the policy decides are not what they were when the plan was made"
        seen = {x.kind for x in fresh.findings if x.recoverable or x.verification == COMPLETE}
        was, now = ({(x["kind"], x["field"], x["because"]) for x in rows if x["kind"] in seen} for rows in (plan["body"].get("left_out", []), _left_out(fresh)))
        if not sent and was != now:
            return "changed", "what the policy leaves out is not the same as when the plan was made"
        if f.kind in HELD and f.reason != action["explanation"]:
            return "changed", f"{WHERE[f.kind]} is not as it was when the plan was made: {f.reason}"
        if f.kind in HELD and not sent and (unsaid := [x for x in f.evidence if x.endswith(UNCOVERED) and x not in action["evidence"]]):       # approved with a version that did not know it
            return "changed", f"the plan does not say that {unsaid[0].removeprefix('please check: ')}"
        if f.kind == TASK and fresh.owner_id not in (action["task_owner"], *(() if strict else (action["owner_before"],))):
            return "changed", "the contact has another owner than the one the task is planned for"
        if f.kind == TASK and not strict and not sent and any(at > parse_ts(plan["created_at"]) for at in f.other_tasks):        # only before the first write, which can make HubSpot itself add a task
            return "changed", "another task was made on the contact after the plan was made. Look at it first: it can be for the same work"
        return "ready", ""

    def _look(self, action: dict, plan: dict, policy: Policy, execution: Execution, strict: bool = False) -> tuple[str, str]:
        """Read the destination again, just before or just after a write."""
        kind, order = action["kind"], [a["kind"] for a in plan["body"]["actions"]]
        # Here the approved value is wanted, also where the policy keeps what somebody changed: before the write their value stops the plan, and after it the plan did not do what was approved.
        ours = {x["field"] for a in plan["body"]["actions"] if a["kind"] == UPDATE for x in a["changes"]}
        now = self._reconcile(policy, execution, HELD[HELD.index(kind) + 1:] if kind in HELD else HELD, tuple(order[order.index(kind) + (not strict):]), kind if strict else "", ours)
        if strict and action["kind"] in HELD:       # what comes before it in the plan is done by now, and has to be there still
            other = next((f for f in now.findings if f.key != action["key"] and f.verification not in SETTLED), None)
            if other:
                return "changed" if other.verification == CONFLICTED else "unknown", f"this is not right any more: {other.label}. {other.reason}"
        return self._compare(action, plan, now, strict, sent=not strict)

    def _replaced(self, plan: dict) -> Refused:
        """Somebody else has the plan now. Did this or an earlier run send anything for it?"""
        return Refused(f"RP-{plan['id']} {REPLACED}", SEE_HISTORY, reason=WORKER_REPLACED if not self.ledger.sent(plan) else REPLACED_LATE)

    def _mark(self, plan: dict, token: str, key: str, *state: Any) -> None:
        if not self.ledger.set_recovery(key, *state, held=(plan["id"], token)):
            raise self._replaced(plan)

    def _execute(self, plan: dict, policy: Policy, execution: Execution, token: str, there: set[str]) -> dict:
        """`there` holds what HubSpot already had when this began."""
        results: list[dict] = []
        for a in plan["body"]["actions"]:
            self._said = self.refused = ""
            try:
                outcome, why, wrote = self._perform(a, plan, policy, execution, token, a["key"] in there)
            except _NotNow as e:
                spent = bool(self.spent and self.spent(plan["id"]))
                if not any(r["wrote"] for r in results) and not spent and self.ledger.move(plan["id"], L.APPROVED, (L.APPLYING,), event="apply_stopped",
                                                                                      held=(plan["id"], token), operations=APPROVED, why=str(e)):
                    if e.again:
                        raise DexraflowError("DX502", f"The current state could not be confirmed: {e}", fix=STANDS, reason=NOT_CONFIRMED) from e
                    raise Refused(f"The current state could not be confirmed: {e}", STANDS, reason=NOT_CONFIRMED) from e
                outcome, why, wrote = "failed", f"stopped before writing: {e}" + (". The approval is used up, so it takes a new plan" if spent else ""), False
            results.append({"label": a["label"], "outcome": outcome, "why": why, "wrote": wrote, **({"detail": self._said, "place": place(a["kind"])} if self._said else {})})
            state = {"recovered": RECOVERED, "not_needed": NONE, "unverified": RECOVERING}.get(outcome, RECOVERY_FAILED)
            wrote_late = wrote and not self.ledger.holds((plan["id"], token))
            if wrote_late:
                raise Refused(f"RP-{plan['id']} {REPLACED}. The request for {a['label']!r} had been sent by then, so it may have been written on top of what came after", SEE_HISTORY, reason=REPLACED_LATE)
            self._mark(plan, token, a["key"], state, CONFLICTED if why.startswith(tuple(NOT_ALONE.values())) else COMPLETE if outcome in ("recovered", "not_needed") else
                                     UNKNOWN if outcome in ("unverified", "unresolved") or why.endswith((WAS_THERE, WAS_SEEN)) else None, why)
            if outcome not in ("recovered", "not_needed"):
                break                      # the rest was approved as part of this plan, in this order
        return self._settle(plan, results, token)

    def _settle(self, plan: dict, results: list[dict], token: str) -> dict:
        outcomes = [r["outcome"] for r in results]
        for a in plan["body"]["actions"][len(results):]:
            results.append({"label": a["label"], "outcome": "not_attempted", "why": "an earlier correction in this plan did not finish", "wrote": False})
            self._mark(plan, token, a["key"], NONE)
        # With the plan's end, in one step: an operation is shared with later plans, so its state says nothing about this one.
        ends = {a["key"]: r["outcome"] for a, r in zip(plan["body"]["actions"], results)}
        if "unverified" in outcomes:
            status = L.APPLYING             # not over: the next `apply` only reads
            self.ledger.event(L.OUTCOMES, plan["id"], outcomes=ends)
        else:
            status = (L.UNRESOLVED if "unresolved" in outcomes else L.FAILED if "failed" in outcomes else
                      L.FAILED if "not_attempted" in outcomes else L.DONE if "recovered" in outcomes else L.NOT_NEEDED)
            why = next((r["why"] for r in results if r["outcome"] in ("unresolved", "failed", "not_attempted")), None) or next((r["why"] for r in results if NOT_KNOWN in r["why"]), None)
            if not self.ledger.move(plan["id"], status, (L.APPLYING,), why, held=(plan["id"], token), outcomes=ends):
                status = self.ledger.plan(plan["id"])["status"]           # someone closed it in the meantime
        return {"status": status, "results": results}

    def _last_look(self, a: dict, plan: dict, policy: Policy, execution: Execution) -> tuple[str, str]:
        """What HubSpot shows right before a write. Waiting out a rate limit can take minutes, and a
        person or a newer execution can change the contact in that time, so an old answer is not used.
        What the write itself needs to know is asked before the look. When the look made that old, there is another one."""
        service = self._other(a["kind"]) or self.destination
        for _ in range(LOOKS):
            self._prepare(service)
            if self.clock() - self._looked > FRESH:
                self._looked = self.clock()
                state, why, _ = self._newer(policy, execution)
                if self._kept is not None:
                    self._looked = min(self._looked, self._read_at)
                if state:
                    return "changed" if state == CONFLICTED else "unknown", why
            before = self._seen = self.clock()
            state, why = self._look(a, plan, policy, execution, strict=True)
            if state != "ready" or self.clock() - before <= FRESH and self.clock() - self._looked <= LISTED and not self._prepare(service):
                return state, why
        other = f" or {place(a['kind'])}" if a["kind"] in HELD else ""
        return "unknown", f"n8n, HubSpot{other} answered too slowly to be sure that nothing changed in the meantime"

    def _prepare(self, service: Destination | MessageDestination | OutreachDestination) -> bool:
        try:
            return service.prepare()
        except DestinationError as e:
            self.refused = e.kind
            raise _NotNow(mask(str(e), emails=True)[:200], e.kind in (RATE_LIMITED, UNAVAILABLE), min(MAX_WAIT, e.wait or 0.0)) from e

    def _once_more(self, e: _NotNow, plan: dict, times: int) -> None:
        """Nothing was sent, because somebody who has to be asked first gave no answer. The next run can try again, but not when the approval is noted as used:
        then only this one may go on with it, so it waits a while itself. It comes back when everything is to be looked at once more."""
        if not e.again or times > len(PATIENCE) or not (self.spent and self.spent(plan["id"])):
            raise e
        self.sleep(max(PATIENCE[times - 1], e.wait))

    def _doubt_now(self, plan: dict) -> str:
        """`_doubt` for a plan that is being applied: no answer stops it before the next write. It only reads, so after a silence it can be asked again."""
        try:
            return self._doubt(plan)
        except DexraflowError as e:
            raise _NotNow(mask(e, emails=True)[:300], e.code == "DX502") from e

    def _perform(self, a: dict, plan: dict, policy: Policy, execution: Execution, token: str, was_there: bool) -> tuple[str, str, bool]:
        """One correction: (outcome, why, whether a request was sent). It comes back to the top only
        after a request that was refused, or that never left, so stopping there leaves nothing half-done."""
        wrote, silent, unprepared = False, 0, 0             # `silent` counts whoever gave no answer: together they get the time of PATIENCE, once for each change
        while True:
            try:
                doubt = self._doubt_now(plan)               # it can have been withdrawn during a wait, or since the last change
                answered = self.clock()
                for _ in range(LOOKS):
                    state, why = self._last_look(a, plan, policy, execution)
                    if self.genuine is None or state != "ready" or doubt or self.clock() - answered <= FRESH:
                        break
                    doubt = self._doubt_now(plan)           # or during a slow look
                    answered = self.clock()
                    if doubt or answered - self._seen <= FRESH:
                        break
                else:
                    raise _NotNow("the services and the check of the approval answered too slowly to be sure that nothing changed in the meantime")
            except _NotNow as e:
                silent += 1
                self._once_more(e, plan, silent)
                continue
            if state == "unknown":
                raise _NotNow(why)
            self.refused = ""                               # the service answers again: what stops this lead now is its own
            if state == "done":
                return "not_needed", why, wrote         # only refused tries came before, so someone else did it
            if state != "ready":
                return "failed", f"stopped before writing: {why}", wrote
            if was_there and a["kind"] in CREATES:      # a list that lags, or a person who deleted it
                return "failed", f"stopped before writing: {THING[a['kind']]} {WAS_THERE}", wrote
            if a["kind"] in CREATES and self.ledger.seen(a["key"], words_of(a["expected"])):       # it came after this began, and is gone again
                return "failed", f"stopped before writing: {THING[a['kind']]} was in {WHERE[a['kind']]} {WAS_SEEN}", wrote
            if self.clock() >= parse_ts(plan["approval"]["expires_at"]):
                return "failed", "the approval expired before it was written", wrote
            if doubt:
                return "failed", f"stopped before writing: its approval does not count any more: {doubt}", wrote
            tried = self.ledger.used_up(self.ledger.attempts(a["key"]))
            if tried >= policy.max_attempts:
                return "failed", f"the policy allows {policy.max_attempts} attempt(s), and they are used up", wrote
            try:
                attempt = self.ledger.start_attempt(a["key"], plan["id"], a["kind"], token)
            except NotSent as e:
                if e.over:
                    return "failed", f"stopped before writing: its approval does not count any more: {e}", wrote
                silent += 1
                self._once_more(_NotNow(str(e), e.again), plan, silent)
                continue
            if attempt is None:
                raise self._replaced(plan)
            self._mark(plan, token, a["key"], RECOVERING)
            try:                                            # the notes can have taken seconds, and somebody can have cancelled it in them
                over = self.still(plan["id"]) if self.still else ""
            except DexraflowError as e:
                self.ledger.finish_attempt(attempt, L.NOT_APPLIED, L.NEVER_LEFT, why="the approval could not be checked in the last moment, so it was not sent")
                silent += 1
                self._once_more(_NotNow(str(e), e.code == "DX502"), plan, silent)       # it only reads, too
                continue
            if over:
                self.ledger.finish_attempt(attempt, L.NOT_APPLIED, L.NEVER_LEFT, why=f"not sent: {over}")
                return "failed", f"stopped before writing: its approval does not count any more: {over}", wrote
            now = self.clock()                              # a slow disk, or a computer that slept: what was seen may be old by now
            if now - self._seen > LATE or now >= parse_ts(plan["approval"]["expires_at"]):
                late = "too much time went by between the last look and the request, so it was not sent"
                self.ledger.finish_attempt(attempt, L.NOT_APPLIED, L.NEVER_LEFT, why=late)
                raise _NotNow(late)
            before, wrote, reference = wrote, True, ""      # nothing is asked and nothing waits from here on until the request leaves
            try:
                if a["kind"] == TASK:
                    body = "\n\n".join(x for x in (a["expected"]["body"], marker(a["key"])) if x)
                    due = {"due": now + timedelta(days=int(a["expected"]["due_in_days"]))} if "due_in_days" in a["expected"] else {}
                    reference = self.destination.create_task(plan["body"]["record"]["id"], a.get("task_owner"), a["expected"]["subject"], body, **due)
                elif a["kind"] == ENROLL:
                    values = {k: v for k, v in a["expected"].items() if k not in ("campaign", "email")}
                    reference = self._outreach().enroll(a["expected"]["campaign"], a["expected"]["email"], values, a["key"])
                elif a["kind"] == MESSAGE:
                    reference = self._channel().post(a["expected"]["channel"], f"{a['expected']['message']}\n{SIGNED} {marker(a['key'])}", a["key"])
                else:
                    self.destination.set_fields(plan["body"]["record"]["id"], {x["field"]: x["after"] for x in a["changes"]})
            except DestinationError as e:
                said, self._said = mask(str(e), emails=True)[:200], e.detail       # the detail is shown, never stored
                if e.kind == NOT_SENT:                  # something would have had to be asked first. It looks again, and that asks
                    self.ledger.finish_attempt(attempt, L.NOT_APPLIED, L.NEVER_LEFT, why=said)
                    wrote, unprepared = before, unprepared + 1
                    if unprepared >= LOOKS:
                        raise _NotNow(said) from e
                    continue
                self.refused = e.kind
                if e.ambiguous:
                    self.ledger.finish_attempt(attempt, L.UNCERTAIN, why=said)
                    return (*self._verify(a, plan, policy, execution, sure=False), True)
                self.ledger.finish_attempt(attempt, L.NOT_APPLIED, why=said)
                if e.kind == EXISTS:                    # n8n's request, or a person, was faster. Ours changed nothing
                    self.ledger.saw(a["key"], words_of(a["expected"]), a["kind"])
                    return "not_needed", f"{place(a['kind'])} said that {said}", True
                if e.kind in (RATE_LIMITED, UNAVAILABLE) and tried + 1 < policy.max_attempts:
                    self.sleep(min(MAX_WAIT, e.wait if e.wait is not None else 2.0 ** (tried + 1)))
                    continue
                return "failed", f"{place(a['kind'])} did not accept it: {said}", True
            self.ledger.finish_attempt(attempt, L.ACCEPTED, reference)
            return (*self._verify(a, plan, policy, execution, sure=True), True)

    def _verify(self, a: dict, plan: dict, policy: Policy, execution: Execution, sure: bool) -> tuple[str, str]:
        """Read it back. An accepted request is not yet a recovery, and without an answer the
        value may be someone else's."""
        at, once = place(a["kind"]), a["kind"] in CREATES
        for wait in (0.0, *VERIFY_WAITS, *(SLOWER if self.together else ())):
            if wait:
                self.sleep(wait)
            state, why = self._look(a, plan, policy, execution)
            ours = sure or self._ours(a, plan) if state == "done" else False
            if ours:
                return "recovered", f"read back from {at}"
            if state == "changed" and a["kind"] != ENROLL:     # lemlist can show the new contact before it lists the lead
                break
        if state == "changed" and once and self._ours(a, plan):
            return "recovered", f"{NOT_ALONE[a['kind']]}: {why}"
        if state == "done" and ours is False and once:
            return "unverified", MAY_ARRIVE
        if state == "done":
            return ("not_needed", f"it is in {at} now, but {NOT_OURS}") if ours is False else ("unverified", f"it is in {at}, but who wrote it could not be read")
        if state == "unknown":
            return "unverified", f"the write was sent, but {at} could not be read back: {why}"
        if sure and once:                       # creating it again is the one thing that must not happen
            return "unverified", f"{at} accepted {THING[a['kind']]}, but does not list it yet. Run this again after the settle time: it only looks"
        if sure and state == "changed":
            return "failed", f"{at} accepted the write, but shows something else now: {why}"
        if sure:
            return "failed", f"{at} accepted the write, but it does not show"
        return "unresolved", f"no answer came back, and {at} does not show the change. This plan does not send it again"

    def _ours(self, a: dict, plan: dict) -> bool | None:
        """Does the destination show that our request, whose answer is not known, made this change? None when
        that cannot be read. It tells Dexraflow from a person, not from another integration."""
        record, sent = plan["body"]["record"]["id"], parse_ts(self.ledger.attempts(a["key"])[-1]["started_at"])
        try:
            if a["kind"] == TASK:
                return any(marker(a["key"]) in t.body for t in self.destination.tasks(record))
            if a["kind"] == MESSAGE:
                since = parse_ts(plan["body"]["workflow"]["started_at"]) - SKEW
                return any(m.key == a["key"] or marker(a["key"]) in m.text for m in self._channel().messages(a["expected"]["channel"], since))
            if a["kind"] == ENROLL:
                return any(e.campaign == a["expected"]["campaign"] and e.key == a["key"] for e in self._outreach().enrollments(a["expected"]["email"]))
            now = self.destination.read(record, [x["field"] for x in a["changes"]])
        except DestinationError:
            return None
        if now is None or not all(f.history_known for f in now.fields.values()):
            return None
        return all(f.changed_by == "INTEGRATION" and f.changed_at and f.changed_at >= sent - SKEW for f in now.fields.values())

    def _after_crash(self, plan: dict, token: str) -> dict:
        """The last `apply` stopped half-way. Find out what is true. Never write again here."""
        by_hand = f"Look at {' and '.join(LOOK_AT[x] for x in dict.fromkeys(('HubSpot', *(place(a['kind']) for a in plan['body']['actions']))))}, then close the plan with `dexraflow recovery cancel RP-{plan['id']}`."
        try:
            policy = self.policy_store.used(plan["body"]["policy"])
            execution = self.lead(policy, self.evidence(plan["body"]["workflow"]["execution_id"]), plan["body"]["workflow"].get("item", ""))
        except (policies.PolicyError, EvidenceUnavailable) as e:
            raise DexraflowError(e.code, f"RP-{plan['id']} was interrupted, and it cannot be checked now: {e}", fix="Try again. If this stays so: " + by_hand) from e
        if policy.digest != plan["body"]["policy"]["digest"]:
            raise Refused(f"The policy was changed while RP-{plan['id']} was being applied", "Put the policy back as it was, then run this again. It only reads. Or: " + by_hand, reason=POLICY_CHANGED_LATE)
        if not execution.readable:
            raise DexraflowError("DX603", f"RP-{plan['id']} was interrupted, and it cannot be checked now: {execution.why_unreadable}", fix="Try again. If this stays so: " + by_hand)
        self.ledger.event("checking_after_interruption", plan["id"])
        results = []
        for a in plan["body"]["actions"]:
            at, once = place(a["kind"]), a["kind"] in CREATES
            mine = [x for x in self.ledger.attempts(a["key"]) if x["plan"] == plan["id"] and x["result"] != L.NOT_APPLIED]
            if mine and (self.ledger.operation(a["key"]) or {}).get("recovery") == RECOVERED:
                results.append({"label": a["label"], "outcome": "recovered", "why": f"read back from {at} before the interruption", "wrote": False})
                continue
            state, why = self._look(a, plan, policy, execution)
            settled = not mine or self.clock() >= parse_ts(mine[-1]["started_at"]) + timedelta(minutes=policy.settle_minutes)
            if state == "done" and mine:
                ours = mine[-1]["result"] == L.ACCEPTED or self._ours(a, plan)
                outcome, why = (("recovered", f"found in {at} after an interruption") if ours else
                                ("unverified", f"it is in {at}, but who wrote it could not be read") if ours is None else
                                ("not_needed", f"it is in {at} now, but {NOT_OURS}") if settled or not once else
                                ("unverified", MAY_ARRIVE))
            elif state == "done":
                outcome = "not_needed"
            elif not mine:
                outcome, why = "not_attempted", "the earlier run stopped before this correction. Plan again for what is left"
            elif state == "unknown":                # it can stay so for ever, after what a person changed. Our own mark still tells
                ours = self._ours(a, plan) if once else None
                outcome, why = (("recovered", f"found in {at} after an interruption. {NOT_KNOWN}: {why}") if ours else
                                ("unresolved", f"the earlier run was interrupted, and {at} does not show the change") if ours is False and settled else
                                ("unverified", why))
            elif state == "changed" and once and self._ours(a, plan):
                outcome, why = "recovered", f"{NOT_ALONE[a['kind']]}: {why}"
            elif not settled:
                outcome, why = "unverified", "the write may still be on its way. Run this again after the settle time"
            else:
                outcome = "unresolved" if once else "failed"
                why = "the earlier run was interrupted, and " + (f"{at} shows something else now: {why}" if state == "changed" else f"{at} does not show the change")
                if not once and mine[-1]["result"] == L.INTENT:
                    self.ledger.finish_attempt(mine[-1]["id"], L.UNCERTAIN, why="interrupted")
            if outcome == "recovered" and mine[-1]["result"] == L.INTENT:
                self.ledger.finish_attempt(mine[-1]["id"], L.ACCEPTED, why="confirmed after an interruption")
            results.append({"label": a["label"], "outcome": outcome, "why": why + (f". If this stays so: {by_hand}" if outcome == "unverified" and settled else ""), "wrote": False})
            self._mark(plan, token, a["key"], {"recovered": RECOVERED, "not_needed": NONE, "not_attempted": NONE, "unverified": RECOVERING}.get(outcome, RECOVERY_FAILED),
                                     CONFLICTED if why.startswith(tuple(NOT_ALONE.values())) else None if outcome == "not_attempted" else
                                     COMPLETE if outcome in ("recovered", "not_needed") and state != "unknown" else UNKNOWN, "" if outcome == "not_attempted" else why)
        return self._settle(plan, results, token)
