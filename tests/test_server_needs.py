"""Which plans need a person: every row of up to four plans for one lead, against the principle said another way: a lead that a person has to look at is never missing on the overview.
`views.settled` asks of an old plan whether a newer one speaks for it. Here somebody goes through the plans from the oldest to the newest, and keeps for each change of the lead a
stack of the plans that still ask for a person. What each kind of plan does to that stack is written down in `DOES`, word by word, and not worked out."""
import itertools
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
from dexraflow.recovery import ledger as L  # noqa: E402
from dexraflow.recovery.model import CONFLICTED, INCOMPLETE, RECOVERED, UNKNOWN  # noqa: E402
from dexraflow.server import views  # noqa: E402

NOW = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
YES = {"at": (NOW - timedelta(minutes=1)).isoformat(), "expires_at": (NOW + timedelta(minutes=29)).isoformat()}
LATE = {"at": (NOW - timedelta(hours=1)).isoformat(), "expires_at": (NOW - timedelta(minutes=30)).isoformat()}
ENGINE = SimpleNamespace(clock=lambda: NOW)
# how it stands -> its approval, its age in hours, whether its policy only looks, why it ended
WAITS, LOOKS, LAPSED, ONCE, RAN_OUT, CLOSED, OFF = "waits", "only looks", "nobody came", "was approved", "ran out", "closed by a new version", "switched off"
ASKS = "approval_required"
HOW = {WAITS: (L.WAITING, None, 0, ASKS), LOOKS: (L.WAITING, None, 0, "read_only"), LAPSED: (L.WAITING, None, 48, ASKS), "expired": (L.EXPIRED, None, 48, ASKS),
       CLOSED: (L.INVALIDATED, None, 0, ASKS), ONCE: (L.INVALIDATED, YES, 0, ASKS), RAN_OUT: (L.APPROVED, LATE, 1, ASKS), "expired late": (L.EXPIRED, LATE, 1, ASKS),
       "approved": (L.APPROVED, YES, 0, ASKS), **{s: (s, YES, 0, ASKS) for s in (L.APPLYING, L.DONE, L.NOT_NEEDED, L.FAILED, L.UNRESOLVED)}, L.REJECTED: (L.REJECTED, None, 0, ASKS), L.CANCELLED: (L.CANCELLED, YES, 0, ASKS, "not now"),
       OFF: (L.CANCELLED, None, 0, ASKS, "its policy was switched off"), "approved and switched off": (L.CANCELLED, YES, 0, ASKS, "its policy was switched off"), "put back": (L.CANCELLED, YES, 0, ASKS, "the database was put back to an earlier state"),
       "given up": (L.CANCELLED, YES, 0, ASKS, "nobody looked at it for 30 days. Whether it was written is not known")}
# For a change that it holds: does it take the place of the plans before it, also of an uncertain one, and does it ask for a person itself? And does what it says about a conflict count?
DOES = {**dict.fromkeys((LOOKS, LAPSED, "expired", OFF, "approved and switched off", "put back", "given up"), (False, False, False, False)),      # nobody said a word about the lead
        WAITS: (True, False, False, True),                      # the overview shows that it waits. Nobody decided yet, so what is uncertain stays uncertain
        CLOSED: (True, False, True, False),                     # it is on the overview itself, for what it holds
        **dict.fromkeys((ONCE, RAN_OUT, "expired late"), (True, True, True, False)),
        **dict.fromkeys(("approved", L.APPLYING, L.DONE, L.NOT_NEEDED), (True, True, False, True)), **dict.fromkeys((L.FAILED, L.UNRESOLVED), (True, True, True, True)),
        **dict.fromkeys((L.REJECTED, L.CANCELLED), (True, True, False, False))}      # a no is one to what it was asked
assert DOES.keys() == HOW.keys()
NEEDS = tuple(x for x, (_, _, asks, _) in DOES.items() if asks)
WHAT = ("a", "b", "ab", "b, not a")             # the last one names a under "Not fixed by this plan" as in conflict
BODY = {}


def plan(n, how, ops, policy="one", execution="7001", item="", workflow="w", key=None, purged=False, also=""):
    (status, given, age, mode, *why), (ops, *left) = HOW[how], ops.split(", not ")
    actions = [{"key": f"{key or policy} {o}", "kind": "contact_properties", "label": f"Change {o}", **({} if purged else {"step": o, "expected": {o: also}})} for o in ops]
    body = {"workflow": {"id": workflow, "execution_id": execution, "item": item}, "policy": {"name": policy, "mode": mode}, "actions": actions, **({"purged": True} if purged else {"remaining": [{"label": f"Change {o}", "state": CONFLICTED if o == "a" else UNKNOWN, "why": "made up"} for o in [*left, "c"]]})}
    return {"id": n, "status": status, "created_at": (NOW - timedelta(hours=age)).isoformat(), "approval": given, "body": body, "result": (why or [None])[0]}


def needs(plans, right=(), changed=()):
    """What the page lists of them, with a store that answers the two questions as PostgreSQL does."""
    def rows(sql, args):
        if "recovery_operations" in sql:
            return [(k, RECOVERED if k in right else None, CONFLICTED if k in changed else INCOMPLETE, '"7001"') for k in args[0]]
        return [(p["id"], p["status"], p["created_at"], text(p["body"]), text(p["approval"]), p["result"]) for p in plans if p["id"] > args[0] and json.dumps(p["body"]["workflow"]["execution_id"]) in args[1]]
    done = views.settled(ENGINE, rows, plans)
    return [p["id"] for p in plans if p["id"] not in done and (p["approval"] or p["status"] == L.INVALIDATED) and views.stand(ENGINE, p)["status"] in (L.FAILED, L.UNRESOLVED, L.EXPIRED, L.INVALIDATED)]


def text(x):
    return BODY.setdefault(id(x), (x, json.dumps(x)))[1] if x is not None else None


def still_asking(row, right, changed):
    stack = {"a": [], "b": []}
    for n, (how, what) in enumerate(row, 1):
        replaces, also_uncertain, asks, tells = DOES[how]
        holds, *names = what.split(", not ")
        for o, before in stack.items():
            if o in holds and replaces or o in names and tells and f"one {o}" in changed:
                before[:] = [] if also_uncertain else [x for x in before if x[1] == L.UNRESOLVED]
            if o in holds and asks:
                before.append((n, how))
    return sorted({n for o, before in stack.items() for n, _ in before if f"one {o}" not in right})


@pytest.mark.parametrize("many, hows", [(1, tuple(HOW)), (2, tuple(HOW)), (3, (WAITS, OFF, CLOSED, RAN_OUT, L.DONE, L.UNRESOLVED, L.REJECTED)), (4, (WAITS, L.DONE, L.UNRESOLVED))])
@pytest.mark.parametrize("right, changed", [((), ()), (("one a",), ()), ((), ("one a",)), (("one a", "one b"), ())])
def test_a_lead_that_needs_a_person_is_listed(many, hows, right, changed):
    made = {(n, how, what): plan(n, how, what) for n in range(1, many + 1) for how in hows for what in WHAT}
    n = 0
    for row in itertools.product(itertools.product(hows, WHAT), repeat=many):
        assert needs([made[(i, *x)] for i, x in enumerate(row, 1)], right, changed) == still_asking(row, right, changed), row
        n += 1
    assert n == (len(WHAT) * len(hows)) ** many


@pytest.mark.parametrize("how", [WAITS, L.DONE, L.REJECTED, L.CANCELLED, OFF, "put back", "given up", CLOSED, ONCE, LAPSED])
def test_a_plan_says_nothing_about_a_change_that_it_does_not_hold(how):
    """The case of the review: the answer to a new task was lost, and the next plan held only the owner. Whatever became of that one, nobody said a word about the task."""
    for old in (L.UNRESOLVED, L.FAILED, ONCE, RAN_OUT, CLOSED):
        assert 1 in needs([plan(1, old, "ab"), plan(2, how, "b")]) and 1 in needs([plan(1, old, "ab"), plan(2, how, "b")], changed=("one a",))      # also when a look finds a conflict later, that no plan named
    assert needs([plan(1, L.UNRESOLVED, "bc"), plan(2, L.DONE, "b")], changed=("one c",)) == [1]          # nor one that said only that it is not known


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
    assert needs([plan(1, how, "ab", purged=True) for how in NEEDS]) == [] and needs([plan(1, ONCE, "ab"), plan(2, RAN_OUT, "ab", "another", purged=True)]) == [1]
