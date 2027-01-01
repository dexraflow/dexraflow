"""Which plans need a person: every row of up to four plans for one lead, against the principle said another way: a lead that a person has to look at is never missing on the overview.
`views.settled` asks of an old plan whether a newer one speaks for it. Here somebody goes through the plans from the oldest to the newest, and keeps for each change of the lead a
stack of the plans that still ask for a person. What each kind of plan does to that stack is written down in `DOES`, word by word, and not worked out. The rule behind it:

- What nobody knows about (`unresolved`) is listed until a look finds that very change right, or a person decides about a plan that holds it. That a plan only names it settles nothing.
- A plan that was closed before anybody approved it is listed only for what the policy that counts now still covers and may write. A person can put it away.
- A proposal that nobody approved within its hours, or before a newer one replaced it, is over. Nothing brings it back, also not that it was closed later.
- What was sent before the database was put back, and whose end is not known, is listed like everything that nobody knows about."""
import itertools
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
from dexraflow.recovery import ledger as L  # noqa: E402
from dexraflow.recovery.model import CONFLICTED, INCOMPLETE, OWNER, RECOVERED, TASK, UNKNOWN, UPDATE  # noqa: E402
from dexraflow.recovery.policy import PolicyError  # noqa: E402
from dexraflow.server import views  # noqa: E402

NOW = datetime(2026, 12, 1, 10, tzinfo=UTC)
YES = {"at": (NOW - timedelta(minutes=1)).isoformat(), "expires_at": (NOW + timedelta(minutes=29)).isoformat()}
LATE = {"at": (NOW - timedelta(hours=1)).isoformat(), "expires_at": (NOW - timedelta(minutes=30)).isoformat()}
# how it stands -> its approval, its age in hours, whether its policy only looks, why it ended, how long ago
WAITS, LOOKS, LAPSED, ONCE, RAN_OUT, CLOSED, OFF, PUT_AWAY = "waits", "only looks", "nobody came", "was approved", "ran out", "closed by a new version", "switched off", "put away"
LATE_CLOSED, REPLACED, SENT = "closed after its hours", "replaced", "sent before the database was put back"
ASKS, CHANGED = "approval_required", "its policy was changed"
# The policy that counts now -> what it may still write
ALL, NO_A, NOT_ON, READS = "covers all", "has no rule for a any more", "is switched off", "only looks now"
MAY = {ALL: "ab", NO_A: "b", NOT_ON: "", READS: ""}
KIND = {"a": OWNER, "b": TASK, "c": "another kind"}
HOW = {WAITS: (L.WAITING, None, 0, ASKS), LOOKS: (L.WAITING, None, 0, "read_only"), LAPSED: (L.WAITING, None, 48, ASKS), "expired": (L.EXPIRED, None, 48, ASKS),
       CLOSED: (L.INVALIDATED, None, 48, ASKS, CHANGED, 47), LATE_CLOSED: (L.INVALIDATED, None, 48, ASKS, CHANGED, 24), REPLACED: (L.INVALIDATED, None, 2, ASKS, "a newer plan replaced it", 1),
       PUT_AWAY: (L.REJECTED, None, 48, ASKS, "put away after it was closed: done by hand", 0), SENT: (L.UNRESOLVED, None, 1, ASKS, "the database was put back to an earlier state"),
       ONCE: (L.INVALIDATED, YES, 0, ASKS, CHANGED), RAN_OUT: (L.APPROVED, LATE, 1, ASKS), "expired late": (L.EXPIRED, LATE, 1, ASKS),
       "approved": (L.APPROVED, YES, 0, ASKS), **{s: (s, YES, 0, ASKS) for s in (L.APPLYING, L.DONE, L.NOT_NEEDED, L.FAILED, L.UNRESOLVED)}, L.REJECTED: (L.REJECTED, None, 0, ASKS), L.CANCELLED: (L.CANCELLED, YES, 0, ASKS, "not now"),
       OFF: (L.CANCELLED, None, 0, ASKS, "its policy was switched off"), "approved and switched off": (L.CANCELLED, YES, 0, ASKS, "its policy was switched off"), "put back": (L.CANCELLED, YES, 0, ASKS, "the database was put back to an earlier state"),
       "given up": (L.CANCELLED, YES, 0, ASKS, "nobody looked at it for 30 days. Whether it was written is not known")}
# For a change that it holds: does it take the place of the plans before it, also of an uncertain one, and does it ask for a person itself? And does what it says about a conflict count? That never settles an uncertain one.
DOES = {**dict.fromkeys((LOOKS, LAPSED, "expired", LATE_CLOSED, REPLACED, OFF, "approved and switched off", "put back", "given up"), (False, False, False, False)),      # nobody said a word about the lead
        WAITS: (True, False, False, True),                      # the overview shows that it waits. Nobody decided yet, so what is uncertain stays uncertain
        CLOSED: (True, False, True, False),                     # it is on the overview itself, for what it holds and the policy still covers. For the rest it is as if it were not there
        PUT_AWAY: (True, False, False, False),                  # somebody saw it. It was never open to them as a proposal, so this is no word about what is uncertain
        SENT: (True, False, True, True),                        # the database knows of no approval
        **dict.fromkeys((ONCE, RAN_OUT, "expired late"), (True, True, True, False)),
        **dict.fromkeys(("approved", L.APPLYING, L.DONE, L.NOT_NEEDED), (True, True, False, True)), **dict.fromkeys((L.FAILED, L.UNRESOLVED), (True, True, True, True)),
        **dict.fromkeys((L.REJECTED, L.CANCELLED), (True, True, False, False))}      # a no is one to what it was asked
assert DOES.keys() == HOW.keys() and HOW[REPLACED][4] == L.REPLACED and HOW[PUT_AWAY][4].startswith(views.PUT_AWAY)
NEEDS = tuple(x for x, (_, _, asks, _) in DOES.items() if asks)
WHAT = ("a", "b", "ab", "b, not a")             # the last one names a under "Not fixed by this plan" as in conflict
BODY = {}


def plan(n, how, ops, policy="one", execution="7001", item="", workflow="w", key=None, purged=False, also=""):
    (status, given, age, mode, *rest), (ops, *left) = HOW[how], ops.split(", not ")
    why, ended = [*rest, *(None, 0)[len(rest):]]
    actions = [{"key": f"{key or policy} {o}", "kind": KIND[o], "label": f"Change {o}", **({} if purged else {"step": o, "expected": {o: also}})} for o in ops]
    body = {"workflow": {"id": workflow, "execution_id": execution, "item": item}, "policy": {"name": policy, "mode": mode}, "actions": actions, **({"purged": True} if purged else {"remaining": [{"label": f"Change {o}", "state": CONFLICTED if o == "a" else UNKNOWN, "why": "made up"} for o in [*left, "c"]]})}
    return {"id": n, "status": status, "created_at": (NOW - timedelta(hours=age)).isoformat(), "updated_at": (NOW - timedelta(hours=ended)).isoformat(), "approval": given, "body": body, "result": why}


def engine(now=ALL, fields=(), workflow="w"):
    """With the policy as it counts now. `PolicyError` is how the store says that it is switched off."""
    def newest(meant):
        if now == NOT_ON:
            raise PolicyError("It is switched off")
        return SimpleNamespace(mode="read_only" if now == READS else ASKS, workflow_id=workflow, fields=[SimpleNamespace(name=f) for f in fields],
                               kinds=lambda: [UPDATE] * bool(fields) + [KIND[o] for o in ("ab" if now == READS else MAY[now]) + "c"])
    return SimpleNamespace(clock=lambda: NOW, policy_store=SimpleNamespace(newest=newest))


ENGINES = {now: engine(now) for now in MAY}


def needs(plans, right=(), changed=(), now=ALL):
    """What the page lists of them, with a store that answers the two questions as PostgreSQL does."""
    engine = now if isinstance(now, SimpleNamespace) else ENGINES[now]
    def rows(sql, args):
        if "recovery_operations" in sql:
            return [(k, RECOVERED if k in right else None, CONFLICTED if k in changed else INCOMPLETE, '"7001"') for k in args[0]]
        return [(p["id"], p["status"], p["created_at"], p["updated_at"], text(p["body"]), text(p["approval"]), p["result"]) for p in plans if p["id"] > args[0] and json.dumps(p["body"]["workflow"]["execution_id"]) in args[1]]
    done = views.settled(engine, rows, plans)
    return [p["id"] for p in plans if p["id"] not in done and (p["approval"] or p["status"] in (L.INVALIDATED, L.UNRESOLVED)) and views.stand(engine, p)["status"] in (L.FAILED, L.UNRESOLVED, L.EXPIRED, L.INVALIDATED)]


def text(x):
    return BODY.setdefault(id(x), (x, json.dumps(x)))[1] if x is not None else None


def still_asking(row, right, changed, now):
    stack = {"a": [], "b": []}
    for n, (how, what) in enumerate(row, 1):
        replaces, also_uncertain, asks, tells = DOES[how]
        holds, *names = what.split(", not ")
        if how == CLOSED:
            holds = "".join(o for o in holds if o in MAY[now])
        for o, before in stack.items():
            if o in holds and replaces or o in names and tells and f"one {o}" in changed:
                before[:] = [] if also_uncertain and o in holds else [x for x in before if x[1] in (L.UNRESOLVED, SENT)]
            if o in holds and asks:
                before.append((n, how))
    return sorted({n for o, before in stack.items() for n, _ in before if f"one {o}" not in right})


@pytest.mark.parametrize("now, many, hows", [*((now, many, tuple(HOW)) for now in MAY for many in (1, 2)), *((now, *x) for now in (ALL, NO_A) for x in ((3, (WAITS, OFF, CLOSED, RAN_OUT, L.DONE, L.UNRESOLVED, L.REJECTED, PUT_AWAY)), (4, (WAITS, L.DONE, L.UNRESOLVED))))])
@pytest.mark.parametrize("right, changed", [((), ()), (("one a",), ()), ((), ("one a",)), (("one a", "one b"), ())])
def test_a_lead_that_needs_a_person_is_listed(now, many, hows, right, changed):
    made = {(n, how, what): plan(n, how, what) for n in range(1, many + 1) for how in hows for what in WHAT}
    n = 0
    for row in itertools.product(itertools.product(hows, WHAT), repeat=many):
        assert needs([made[(i, *x)] for i, x in enumerate(row, 1)], right, changed, now) == still_asking(row, right, changed, now), row
        n += 1
    assert n == (len(WHAT) * len(hows)) ** many


@pytest.mark.parametrize("how", [WAITS, L.DONE, L.REJECTED, L.CANCELLED, OFF, "put back", "given up", CLOSED, ONCE, LAPSED])
def test_a_plan_says_nothing_about_a_change_that_it_does_not_hold(how):
    """The case of the review: the answer to a new task was lost, and the next plan held only the owner. Whatever became of that one, nobody said a word about the task."""
    for old in (L.UNRESOLVED, L.FAILED, ONCE, RAN_OUT, CLOSED):
        assert 1 in needs([plan(1, old, "ab"), plan(2, how, "b")]) and 1 in needs([plan(1, old, "ab"), plan(2, how, "b")], changed=("one a",))      # also when a look finds a conflict later, that no plan named
    assert needs([plan(1, L.UNRESOLVED, "bc"), plan(2, L.DONE, "b")], changed=("one c",)) == [1]          # nor one that said only that it is not known


@pytest.mark.parametrize("newer", [WAITS, L.DONE, L.FAILED, "approved"])
def test_a_plan_that_only_names_what_nobody_knows_about_settles_nothing(newer):
    """It was made for the other change, and says that a rep did something to this one. Whether the lost request arrived too, nobody knows."""
    assert 1 in needs([plan(1, L.UNRESOLVED, "a"), plan(2, newer, "b, not a")], changed=("one a",)) and 1 not in needs([plan(1, L.FAILED, "a"), plan(2, newer, "b, not a")], changed=("one a",))
    assert 1 not in needs([plan(1, L.UNRESOLVED, "a"), plan(2, newer, "b, not a")], right=("one a",), changed=("one a",))


def test_a_closed_proposal_is_listed_only_while_the_policy_may_still_write_it():
    for how, listed in ((CLOSED, {ALL: [1], NO_A: [], NOT_ON: [], READS: []}), *((x, dict.fromkeys(MAY, [1])) for x in (ONCE, RAN_OUT, L.FAILED, L.UNRESOLVED, SENT))):
        for now, expected in listed.items():
            assert needs([plan(1, how, "a")], now=now) == expected, (how, now)
    assert needs([plan(1, CLOSED, "ab")], now=NO_A) == [1] and needs([plan(1, CLOSED, "ab")], right=("one b",), now=NO_A) == []
    assert needs([plan(1, L.FAILED, "a"), plan(2, CLOSED, "a")], now=NO_A) == [1]           # one that is not listed itself takes no place
    assert needs([plan(1, CLOSED, "a")], now=engine(workflow="v")) == []                     # the policy is for another workflow by now
    unreadable = PolicyError("made up")
    unreadable.problems = ["a word that this version does not know"]
    assert needs([plan(1, CLOSED, "a")], now=SimpleNamespace(clock=lambda: NOW, policy_store=SimpleNamespace(newest=lambda meant: (_ for _ in ()).throw(unreadable)))) == [1]       # nobody knows what it covers


def test_the_fields_of_a_closed_proposal_are_covered_one_by_one():
    p = plan(1, CLOSED, "a")
    p["body"]["actions"][0].update(kind=UPDATE, changes=[{"field": "lead_score"}, {"field": "qualification_status"}])
    for fields, listed in ((("lead_score",), [1]), (("qualification_status", "another"), [1]), (("another",), []), ((), [])):
        assert needs([p], now=engine(fields=fields)) == listed, fields


@pytest.mark.parametrize("how", [LAPSED, "expired", LATE_CLOSED, REPLACED])
def test_nothing_brings_a_proposal_back_that_nobody_approved_in_time(how):
    assert needs([plan(1, how, "a")]) == [] and needs([plan(1, L.FAILED, "a"), plan(2, how, "a")]) == [1]
    assert needs([plan(1, CLOSED, "a")]) == [1]             # this one was still within its hours when it was closed


def test_what_was_put_away_settles_what_was_only_closed_or_failed_and_nothing_uncertain():
    assert [needs([plan(1, old, "a"), plan(2, PUT_AWAY, "a")]) for old in (CLOSED, L.FAILED, L.UNRESOLVED, SENT)] == [[], [], [1], [1]]


OLD = plan(1, ONCE, "ab")


@pytest.mark.parametrize("newer, listed", [
    (plan(2, L.DONE, "ab", "renamed"), []),                              # the policy got another name, so the keys are others
    (plan(2, L.DONE, "a", "renamed"), [1]),
    (plan(2, L.DONE, "ab", "renamed", also="x"), [1]),                   # and wants something else there
    (plan(2, L.REJECTED, "c", "another"), [1]),                          # a no to one policy is none to the other
    (plan(2, L.REJECTED, "c"), [1]), (plan(2, L.REJECTED, "ab"), []),     # a no is one to what was asked
    (plan(2, L.DONE, "b, not a", "another"), [1]),
    (plan(2, L.REJECTED, "ab", item="2", key="other lead"), [1]), (plan(2, L.DONE, "ab", execution="7002", key="other lead"), [1]), (plan(2, L.DONE, "ab", workflow="v", key="other lead"), [1]),
    (plan(2, L.DONE, "ab", purged=True), []),                            # what was removed still has its keys
])
def test_what_belongs_to_the_same_lead(newer, listed):
    assert needs([OLD, newer]) == listed


def test_a_plan_whose_values_were_removed_is_not_listed_for_good():
    assert needs([plan(1, how, "ab", purged=True) for how in NEEDS]) == [] and needs([plan(1, ONCE, "a"), plan(2, CLOSED, "a", purged=True)]) == [1] and needs([plan(1, ONCE, "ab"), plan(2, RAN_OUT, "ab", "another", purged=True)]) == [1]
