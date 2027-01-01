"""Which plans need a person: every row of up to four plans for one lead, against the rule said another way. `views.settled` asks of an old plan whether a newer one
speaks for it. Here somebody goes through the plans from the oldest to the newest, and remembers for each change of the lead who spoke of it last."""
import itertools
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
from dexraflow.recovery import ledger as L  # noqa: E402
from dexraflow.recovery.model import CONFLICTED, INCOMPLETE, RECOVERED  # noqa: E402
from dexraflow.server import views  # noqa: E402

NOW = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
YES = {"at": (NOW - timedelta(minutes=1)).isoformat(), "expires_at": (NOW + timedelta(minutes=29)).isoformat()}
LATE = {"at": (NOW - timedelta(hours=1)).isoformat(), "expires_at": (NOW - timedelta(minutes=30)).isoformat()}
ENGINE = SimpleNamespace(clock=lambda: NOW)
# how it stands -> its approval, its age in hours, whether its policy only looks
WAITS, LOOKS, LAPSED, ONCE, RAN_OUT = "waits", "only looks", "nobody came", "was approved", "ran out"
HOW = {WAITS: (L.WAITING, None, 0, "approval_required"), LOOKS: (L.WAITING, None, 0, "read_only"), LAPSED: (L.WAITING, None, 48, "approval_required"), "expired": (L.EXPIRED, None, 48, "approval_required"),
       "replaced": (L.INVALIDATED, None, 0, "approval_required"), ONCE: (L.INVALIDATED, YES, 0, "approval_required"), RAN_OUT: (L.APPROVED, LATE, 1, "approval_required"), "expired late": (L.EXPIRED, LATE, 1, "approval_required"),
       "approved": (L.APPROVED, YES, 0, "approval_required"), **{s: (s, YES, 0, "approval_required") for s in (L.APPLYING, L.DONE, L.NOT_NEEDED, L.FAILED, L.UNRESOLVED, L.CANCELLED)}, L.REJECTED: (L.REJECTED, None, 0, "approval_required")}
SILENT, NO, NEEDS = (LOOKS, LAPSED, "expired", "replaced"), (L.REJECTED, L.CANCELLED), (ONCE, RAN_OUT, "expired late", L.FAILED, L.UNRESOLVED)
BODY = {}


def plan(n, how, ops, policy="one", execution="7001", item="", workflow="w", key=None, purged=False, also=""):
    status, given, age, mode = HOW[how]
    actions = [{"key": f"{key or policy} {o}", "kind": "contact_properties", **({} if purged else {"step": o, "expected": {o: also}})} for o in ops]
    body = {"workflow": {"id": workflow, "execution_id": execution, "item": item}, "policy": {"name": policy, "mode": mode}, "actions": actions, **({"purged": True} if purged else {})}
    return {"id": n, "status": status, "created_at": (NOW - timedelta(hours=age)).isoformat(), "approval": given, "body": body}


def needs(plans, right=(), changed=()):
    """What the page lists of them, with a store that answers the two questions as PostgreSQL does."""
    def rows(sql, args):
        if "recovery_operations" in sql:
            return [(k, RECOVERED if k in right else None, CONFLICTED if k in changed else INCOMPLETE, '"7001"') for k in args[0]]
        return [(p["id"], p["status"], p["created_at"], text(p["body"]), text(p["approval"])) for p in plans if p["id"] > args[0] and json.dumps(p["body"]["workflow"]["execution_id"]) in args[1]]
    done = views.settled(ENGINE, rows, plans)
    return [p["id"] for p in plans if p["id"] not in done and p["approval"] and views.stand(ENGINE, p)["status"] in (L.FAILED, L.UNRESOLVED, L.EXPIRED, L.INVALIDATED)]


def text(x):
    return BODY.setdefault(id(x), (x, json.dumps(x)))[1] if x is not None else None


def spoke_last(row, right, changed):
    last = {}
    for n, (how, ops) in enumerate(row, 1):
        if how not in SILENT:
            for o in list(last):
                if how in NO or f"one {o}" in changed:
                    del last[o]                 # a person decided about the lead, or this plan says that somebody changed it
            if how not in NO:
                last.update(dict.fromkeys(ops, (n, how)))
    return sorted({n for o, (n, how) in last.items() if how in NEEDS and f"one {o}" not in right})


@pytest.mark.parametrize("many, hows", [(1, tuple(HOW)), (2, tuple(HOW)), (3, (WAITS, "replaced", ONCE, RAN_OUT, L.APPLYING, L.DONE, L.UNRESOLVED, L.REJECTED)), (4, ("replaced", ONCE, L.DONE, L.REJECTED))])
@pytest.mark.parametrize("right, changed", [((), ()), (("one a",), ()), ((), ("one a",)), (("one a", "one b"), ())])
def test_a_lead_is_listed_by_what_was_said_of_it_last(many, hows, right, changed):
    made = {(n, how, ops): plan(n, how, ops) for n in range(1, many + 1) for how in hows for ops in ("a", "b", "ab")}
    n = 0
    for row in itertools.product(itertools.product(hows, ("a", "b", "ab")), repeat=many):
        assert needs([made[(i, *x)] for i, x in enumerate(row, 1)], right, changed) == spoke_last(row, right, changed), row
        n += 1
    assert n == (3 * len(hows)) ** many


OLD = plan(1, ONCE, "ab")


@pytest.mark.parametrize("newer, listed", [
    (plan(2, L.DONE, "ab", "renamed"), []),                              # the policy got another name, so the keys are others
    (plan(2, L.DONE, "a", "renamed"), [1]),
    (plan(2, L.DONE, "ab", "renamed", also="x"), [1]),                   # and wants something else there
    (plan(2, L.REJECTED, "c", "another"), [1]),                          # a no to one policy is none to the other
    (plan(2, L.REJECTED, "ab", item="2", key="other lead"), [1]), (plan(2, L.DONE, "ab", execution="7002", key="other lead"), [1]), (plan(2, L.DONE, "ab", workflow="v", key="other lead"), [1]),
    (plan(2, L.DONE, "ab", purged=True), []),                            # what was removed still has its keys
])
def test_what_belongs_to_the_same_lead(newer, listed):
    assert needs([OLD, newer]) == listed


def test_a_plan_whose_values_were_removed_is_not_listed_for_good():
    assert needs([plan(1, how, "ab", purged=True) for how in NEEDS]) == [] and needs([plan(1, ONCE, "ab"), plan(2, RAN_OUT, "ab", "another", purged=True)]) == [1]
