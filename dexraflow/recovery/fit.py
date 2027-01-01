"""Does a policy fit one real run? For `validate --execution-id`. It only reads, it makes no plan, and it stores nothing.

One run that fits does not prove the next one. So nothing here says that a policy is right."""
from __future__ import annotations

from dataclasses import dataclass
from difflib import get_close_matches
from functools import partial
from typing import Any, Callable, Iterable, Iterator

from .. import ui
from ..crm.base import CRMError
from ..errors import mask
from . import ledger as L
from .destinations import NOT_FOUND, PERMISSION, DestinationError
from .engine import RecoveryEngine
from .items import address_of
from .model import AWAY, ENROLL, MESSAGE, NOT_EXECUTED, OWNER, REPORTED_SUCCESS, TASK, UPDATE, Execution
from .n8n import _READS, _WRITERS, _kind, _parameters, _writes, N8nEvidence
from .policy import Condition, FieldRule, OnlyWhen, Policy, Ref, ValueProblem, checked
from .reconcile import EMPTY, MISSING, OWNER_FIELD, RENAMED, SEVERAL, Unresolved, _asked, _or_none, _ways, expected_of, needed_fields, subject_of, value_of
from .sources import EvidenceUnavailable

FITS, WRONG, NOT_CHECKED, LOOK_AT = "fits", "wrong", "not checked", "look at"
CONTACTS = 5                                 # of a batch: how many leads are looked up until one contact is found
DEPTH = 4


@dataclass(frozen=True)
class Check:
    state: str
    about: str                               # workflow, run, step, value, property, owner, channel, campaign
    said: str                                # names and types. Never a value of a lead


def engine_for(given: RecoveryEngine | None = None) -> RecoveryEngine:
    """An engine that can only look, with a ledger in memory. A service without its keys is None: what it knows is then not checked."""
    if given:
        return RecoveryEngine(given.source, given.destination, L.Ledger(":memory:"), clock=given.clock, channel=given.channel, outreach=given.outreach)
    from .hubspot import HubSpotDestination
    from .lemlist import LemlistCampaigns
    from .slack import SlackChannels
    source, hubspot = N8nEvidence.from_env(), None
    try:
        hubspot = HubSpotDestination.from_env()
    except CRMError as e:
        if e.code != "DX102":
            raise
    nothing: Any = None
    return RecoveryEngine(source, hubspot or nothing, L.Ledger(":memory:"), channel=SlackChannels.from_env(), outreach=LemlistCampaigns.from_env())


def check(policy: Policy, execution_id: str, engine: RecoveryEngine) -> list[Check]:
    return [Check(c.state, c.about, mask(c.said, emails=True)) for c in _checks(policy, execution_id, engine)]


def verdict(checks: list[Check]) -> str:
    """WRONG, NOT_CHECKED or FITS, for the whole."""
    return next((s for s in (WRONG, NOT_CHECKED) if any(c.state == s for c in checks)), FITS)


def _checks(policy: Policy, execution_id: str, engine: RecoveryEngine) -> Iterator[Check]:
    try:
        run = engine.evidence(execution_id)
    except EvidenceUnavailable as e:
        yield Check(NOT_CHECKED, "run", f"n8n could not show this run: {e}")
        return
    if run.workflow_id != policy.workflow_id:
        yield Check(WRONG, "workflow", f"the run is of the workflow {run.workflow_name!r} with the id {run.workflow_id}, and the policy is for {policy.workflow_id}. Nothing else was checked")
        return
    yield Check(FITS, "workflow", f"the run is of this workflow, {run.workflow_name or run.workflow_id!r}")
    if run.known_steps:
        yield from _steps(policy, run)
    else:
        yield Check(NOT_CHECKED, "step", "n8n did not show the steps of this run")
    leads: list[Execution] = []
    if not run.readable or not run.finished:
        yield Check(NOT_CHECKED, "value", f"the values: {run.why_unreadable or 'the run has not ended'}. Choose another run")
    else:
        split = engine.split(policy, run)
        leads = split.leads if split else [run]
        if split and (split.problem or not leads):
            yield Check(WRONG, "value", f"the leads of this run cannot be told apart: {split.problem or 'none of them has an address of its own'}")
        elif split and split.unclear:
            yield Check(LOOK_AT, "value", f"{ui.plural(len(split.unclear), 'lead')} of {split.size} cannot be told from the others. A person has to look at those")
        if leads:
            yield from _values(policy, leads)
            yield from _rules(policy, leads)
            yield from _due(policy, leads)
    yield from _hubspot(policy, leads, engine)
    if policy.message:
        channel = policy.message.channel
        yield from _place("channel", f"the Slack channel {channel}", engine.channel, lambda s: s.can_read(channel))
    if policy.enrollment:
        campaign = policy.enrollment.campaign
        yield from _place("campaign", f"the lemlist campaign {campaign}", engine.outreach, lambda s: "its name is {0.name!r}, and it is {0.status}".format(s.campaign(campaign)))


# ------------------------------------------------------------ the workflow
def _nodes(run: Execution) -> list[dict]:
    workflow = run.raw.get("workflowData")
    nodes = workflow.get("nodes") if isinstance(workflow, dict) else None
    return [n for n in nodes if isinstance(n, dict) and n.get("name")] if isinstance(nodes, list) else []


def _steps(policy: Policy, run: Execution) -> Iterator[Check]:
    nodes = {str(n["name"]): n for n in _nodes(run)}
    covered = [policy.step_for(k) for k in policy.kinds()]
    deciding = [n for k in policy.kinds() if (rule := policy.only_when_for(k)) for n in rule.decided_at]
    for name in dict.fromkeys((*policy.sources.values(), *covered, *deciding, *policy.accept_failures_of)):
        if name in run.known_steps:
            yield Check(FITS, "step", f"{name!r} is in the workflow")
        elif name in nodes:
            yield Check(WRONG, "step", f"{name!r} is switched off in the workflow")
        else:
            yield Check(WRONG, "step", f"the workflow has no step named {name!r}{_near(name, run.known_steps)}")
    for name in dict.fromkeys(covered):
        node = nodes.get(name, {})
        if not policy.check_successful and name in run.known_steps and (node.get("onError") in ("continueRegularOutput", "continueErrorOutput") or node.get("continueOnFail") is True):
            yield Check(LOOK_AT, "step", f"{name!r} goes on after an error, and `workflow.check_successful` is off. When it fails, n8n can still call the run successful, and `detect` does not look at it")
    if policy.message and policy.message.step in run.asks:
        yield Check(LOOK_AT, "step", f"{policy.message.step!r} asks a question and waits for the answer. Dexraflow can say that it is missing, but does not send it: its message has no buttons")
    others = [name for name, n in nodes.items() if name in run.known_steps and name not in covered and name not in policy.accept_failures_of and _can_write(n)]
    if others:
        yield Check(LOOK_AT, "step", f"not covered by this policy, and can write: {', '.join(map(repr, others))}. Dexraflow does not check what they did")


def _can_write(node: dict) -> bool:
    """As far as the settings of the step tell. What the code in a step does is not known here."""
    how = str(_parameters(node).get("operation") or "")
    return _writes(node) is not None or _kind(node) in (*_WRITERS, "lemlist") and bool(how) and not _READS.match(how)


def _near(name: str, names: Iterable[str]) -> str:
    plain = {" ".join(n.split()).casefold(): n for n in names}
    found = [plain[x] for x in get_close_matches(" ".join(name.split()).casefold(), plain, 3, 0.6)]
    return f". Did you mean {' or '.join(map(repr, found))}?" if found else ""


# ------------------------------------------------------------ the values
def _taken(policy: Policy) -> dict[str, list[Ref]]:
    """What each change takes from the run. Which contact it is about is needed by all of them."""
    out: dict[str, list[Any]] = {UPDATE: [f.ref for f in policy.fields], OWNER: [policy.owner and policy.owner.ref], TASK: [*(policy.task.parts if policy.task else ())],
                                 ENROLL: [policy.enrollment.email, *(r for _, r in policy.enrollment.include)] if policy.enrollment else [],
                                 MESSAGE: [policy.message.about, *(r for _, r in policy.message.include)] if policy.message else []}
    return {k: [r for r in (policy.subject_ref, policy.correlation, *out[k]) if r and not r.fixed] for k in policy.kinds()}


def _refs(policy: Policy) -> dict[str, Ref]:
    """Every value the policy takes from the run, once. One that is needed in one place is needed."""
    found = [r for refs in _taken(policy).values() for r in refs]
    needed = {r.text() for r in found if not r.may_be_empty}
    return {r.text(): r for r in found if not r.may_be_empty or r.text() not in needed}


def _conditions(policy: Policy) -> list[Condition]:
    return [x for k in policy.kinds() if (rule := policy.only_when_for(k)) for x in rule.all]


def _wanted(kind: str, policy: Policy, lead: Execution) -> bool:
    """Not when the policy's rule and n8n's own decision both say that it was not due. Then nobody misses its values."""
    asked, rule = _asked(kind, policy, lead), policy.only_when_for(kind)
    return not asked or not rule or asked.answer is not False or not any(n in lead.steps for n in rule.decided_at)


def _values(policy: Policy, leads: list[Execution]) -> Iterator[Check]:
    refs, conditions, taken = _refs(policy), _conditions(policy), _taken(policy)
    rules, wanted = {x.ref.text() for x in conditions}, [{r.text() for k in taken if _wanted(k, policy, lead) for r in taken[k]} for lead in leads]
    for ref in (refs | {x.ref.text(): refs.get(x.ref.text(), x.ref) for x in conditions}).values():
        name, kinds, missing, renamed, empty, doubt = policy.sources[ref.source], [], [], [], 0, ""
        spare: list[str] = []
        if name not in leads[0].known_steps:             # said already
            continue
        for lead, needs in zip(leads, wanted):
            step, idle = lead.step(name), ref.text() not in needs and ref.text() not in rules
            if step.state != REPORTED_SUCCESS:
                spare += [f"{ref.text()}: the step {name!r} {'never ran' if step.state == NOT_EXECUTED else 'did not finish'}"] if idle else []
                continue
            try:
                kinds.append(_type(value_of(ref, policy, lead)))
            except Unresolved as e:
                if idle and not ref.may_be_empty:
                    spare.append(str(e))
                elif e.gap == EMPTY:
                    empty += 1
                    doubt = doubt or ref.may_be_empty and _refused(_or_none, ref, policy, lead, ref.text(), [])
                elif e.gap == SEVERAL and ref.text() not in refs and all(x.how == "filled" for x in conditions if x.ref == ref):
                    kinds.append("a list or an object")
                else:
                    where = f"{e}{_elsewhere({} if step.batch or not step.items else step.items[0], ref.path)}"
                    (renamed if ref.may_be_empty and e.gap == MISSING else missing).append(where)

        def of(n: int) -> str:
            return f" for {n} of {len(leads)} leads" if len(leads) > 1 else ""
        if renamed:
            yield Check(LOOK_AT, "value", f"{renamed[0]}{of(len(renamed))}{RENAMED}. The policy leaves it out")
        if missing:
            yield Check(WRONG, "value", missing[0] + of(len(missing)))
        elif doubt:
            yield Check(NOT_CHECKED, "value", doubt)
        elif kinds:
            yield Check(FITS, "value", f"{ref.text()} is there{of(len(kinds))}: {' or '.join(sorted(set(kinds)))}" + (f". It is empty{of(empty)}" if empty else ""))
        elif empty and ref.may_be_empty:
            yield Check(FITS, "value", f"{ref.text()} is empty in this run, and the policy leaves it out")
        elif empty and ref.text() in refs:               # `_due` says what an empty one means for a condition
            yield Check(NOT_CHECKED, "value", f"{ref.text()} is there, but empty in this run")
        elif spare and not renamed:
            yield Check(LOOK_AT, "value", f"{spare[0]}{of(len(spare))}. Nothing that was due in this run needs it. Compare a run in which it was due too")
        elif not renamed and not empty:
            yield Check(NOT_CHECKED, "value", f"{ref.text()}: the step {name!r} {'never ran' if all(x.step(name).state == NOT_EXECUTED for x in leads) else 'did not finish'} in this run. Choose a run in which it did")


def _type(value: Any) -> str:
    return "true or false" if isinstance(value, bool) else "a number" if isinstance(value, (int, float)) else "an email address" if address_of(value) else "text"


def _elsewhere(item: Any, path: tuple[str, ...]) -> str:
    """Where a value of that name, or of a name like it, is instead. A Webhook step puts what it was sent under `body`."""
    def paths(here: Any, at: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
        for key, value in here.items():
            yield (*at, str(key))
            if isinstance(value, dict) and len(at) < DEPTH:
                yield from paths(value, (*at, str(key)))
    there = list(paths(item)) if isinstance(item, dict) else []
    same = [".".join(p) for p in there if p[-1].casefold() == path[-1].casefold()][:3]
    return f". It has {' and '.join(map(repr, same))}" if same else _near(".".join(path), (".".join(p) for p in there))


def _rules(policy: Policy, leads: list[Execution]) -> Iterator[Check]:
    """What the policy itself asks of the values: limits, routes, an address. Only what does not pass is said."""
    asked: list[tuple[str, list[Ref], Callable[[Execution], object]]] = [(UPDATE, [f.ref], partial(_field, f, policy)) for f in policy.fields if not f.ref.fixed]
    asked += [(k, refs, partial(expected_of, k, policy)) for k, refs in _taken(policy).items() if k != UPDATE]
    for kind, refs, ask in asked:
        there = [x for x in leads if _wanted(kind, policy, x) and not any(_refused(_or_none, r, policy, x, "", []) for r in refs)]       # of the others it was said already
        whys = [why for x in there if (why := _refused(ask, x))]
        if whys:
            yield Check(WRONG, "value", whys[0] + (f" ({len(whys)} of {len(leads)} leads)" if len(leads) > 1 else ""))
    if policy.fields and all(f.ref.may_be_empty for f in policy.fields):
        for lead in leads:
            left: list[dict[str, str]] = []
            if _refused(expected_of, UPDATE, policy, lead, left) and len(left) == len(policy.fields):
                yield Check(NOT_CHECKED, "value", "the run has no value for any of the fields. Then nothing is left out: a person has to look")
                return


def _due(policy: Policy, leads: list[Execution]) -> Iterator[Check]:
    """Does each `only_when` say what n8n did? And which steps are done only for some leads, and have none."""
    rules: dict[tuple[str, OnlyWhen | None], str] = {}
    for kind in policy.kinds():
        rules.setdefault((policy.step_for(kind), policy.only_when_for(kind)), kind)
    for (name, rule), kind in rules.items():
        if not {name, *(rule.decided_at if rule else ())} <= set(leads[0].known_steps):          # said already
            continue
        found: dict[tuple[str, str], int] = {}
        beside: list[str] = []
        for lead in leads:
            every = _ways(lead, name)[0] if name not in lead.steps else {}
            if rule:
                state, text = _agrees(kind, policy, lead)
                found[state, text] = found.get((state, text), 0) + 1
                beside += [n for n in every if n not in rule.decided_at]
            else:
                beside += [n for n, says in every.items() if says == AWAY]
        for (state, text), n in found.items():
            yield Check(state, "only_when", f"{name!r}: {text}" + (f" ({n} of {len(leads)} leads)" if len(leads) > 1 else ""))
        also = " and ".join(map(repr, dict.fromkeys(beside)))
        if also and rule:
            yield Check(LOOK_AT, "only_when", f"{also} can keep the workflow from {name!r} too, and `decided_at` does not say so. Until it does, a lead that stopped before that is left to a person")
        elif also:
            yield Check(LOOK_AT, "only_when", f"{also} kept the workflow from {name!r} in this run. If that step is only for some leads, say for which with `only_when`")


def _agrees(kind: str, policy: Policy, lead: Execution) -> tuple[str, str]:
    asked, rule = _asked(kind, policy, lead), policy.only_when_for(kind)
    if not asked or not rule or asked.answer is None:
        return (WRONG if asked and asked.conflict else NOT_CHECKED), asked.why if asked else ""
    if not asked.answer:
        if any(n in lead.steps for n in rule.decided_at):
            return FITS, "not due by its `only_when`, and n8n did not do it"
        return NOT_CHECKED, "not due by its `only_when`, but this run stopped before n8n decided. Choose a run that did not fail"
    if policy.step_for(kind) in lead.steps:
        return FITS, "due by its `only_when`, and n8n came to it"
    if asked.against:
        return WRONG, f"due by its `only_when`, but {asked.against!r} kept the workflow from it. So the rule of the policy and the one in n8n are not the same"
    return NOT_CHECKED, "due by its `only_when`, but n8n did not come to it in this run. Choose a run that did not fail"


def _field(rule: FieldRule, policy: Policy, lead: Execution) -> None:
    value = _or_none(rule.ref, policy, lead, rule.name, [])
    try:
        if value is not None:
            checked(value, rule)
    except ValueProblem as e:
        raise Unresolved(f"{rule.ref.text()} {e}, so {rule.name} cannot be set from it") from None


def _refused(ask: Callable[..., object], *about: Any) -> str:
    try:
        ask(*about)
    except Unresolved as e:
        return str(e)
    return ""


# ------------------------------------------------------------ the services
def _hubspot(policy: Policy, leads: list[Execution], engine: RecoveryEngine) -> Iterator[Check]:
    hubspot, names = engine.destination, needed_fields(policy)
    if policy.subject_property:
        names = [*dict.fromkeys((*names, policy.subject_property))]
    owners = {o for o in (*(x for _, x in policy.owner.routes), policy.owner.otherwise) if o} if policy.owner else set()
    if policy.owner and not owners:
        for lead in leads:
            try:
                owners.add(expected_of(OWNER, policy, lead)[OWNER_FIELD])
            except Unresolved:                           # said already
                continue
    properties = f"the HubSpot properties {', '.join(names)}" if names else "the contact in HubSpot"
    problem = _account(hubspot, "HUBSPOT_ACCESS_TOKEN and HUBSPOT_PORTAL_ID are not set")
    if problem:
        yield Check(NOT_CHECKED, "property", f"{properties}: {problem}")
        if policy.owner:
            yield Check(NOT_CHECKED, "owner", f"the HubSpot owners: {problem}")
        return
    yield from _properties(policy, leads, engine, names, properties)
    if policy.owner and not owners:
        yield Check(NOT_CHECKED, "owner", "the HubSpot owner: this run does not name one")
    elif policy.owner:
        try:
            active = hubspot.active_owners()
        except DestinationError as e:
            yield Check(NOT_CHECKED, "owner", f"the HubSpot owners: {e}")
            return
        for owner in sorted(owners):
            yield Check(FITS, "owner", f"{owner} is an active HubSpot owner") if owner in active else Check(WRONG, "owner", f"{owner} is not an active HubSpot owner. See `dexraflow owners`")


def _properties(policy: Policy, leads: list[Execution], engine: RecoveryEngine, names: list[str], properties: str) -> Iterator[Check]:
    why = "the run does not name its contact"
    for lead in leads[:CONTACTS]:
        try:
            subject = subject_of(policy, lead)
        except Unresolved:                               # said already
            continue
        try:
            match = engine.destination.find(policy.subject_key, subject, policy.subject_property)
            record = engine.destination.read(match.object_id, names) if match.state == "one" and match.object_id else None
        except DestinationError as e:
            why = str(e)
            break
        if record:
            if not names:
                yield Check(FITS, "property", "the contact of this run is in HubSpot")
            for name in names:
                yield Check(FITS, "property", f"{name} is a contact property in HubSpot") if record.fields[name].defined else Check(
                    WRONG, "property", f"HubSpot has no contact property {name}. Use the internal name, which can differ from the label")
            return
        why = match.why or "the contact was not found"
    yield Check(NOT_CHECKED, "property", f"{properties}: {why}")


def _account(service: Any, unset: str) -> str:
    """Why nothing that this service says would count: no key, or the key of another account."""
    if service is None:
        return unset
    try:
        service.check_account()
    except DestinationError as e:
        return str(e)
    return ""


def _place(about: str, what: str, service: Any, ask: Callable[[Any], object]) -> Iterator[Check]:
    problem = _account(service, "there is no key for it")
    if problem:
        yield Check(NOT_CHECKED, about, f"{what}: {problem}")
        return
    try:
        seen = ask(service)
    except DestinationError as e:
        yield Check(WRONG if e.kind in (NOT_FOUND, PERMISSION) else NOT_CHECKED, about, f"{what} cannot be read: {e}")
    else:
        yield Check(FITS, about, f"{what} can be read" + (f" ({seen})" if seen else ""))
