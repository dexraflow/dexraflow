"""Which plans need a person: rows of up to four plans for one lead, and every order in which things happened to them, against the rule said another way: a lead that a person has to look at is never missing on the overview.
`views.settled` asks of each plan who spoke for it since it ended. Here somebody lives through what happened, hour after hour, and keeps a list of who still asks for a person. What each kind of plan does to that list is
written down in `HOW` and `remembered`, from the rule and not from the code. The rule:

- What nobody knows about (`unresolved`) is listed until a look finds that very change right, or a person decides about a plan that holds it. That a plan only names it settles nothing.
- A decision counts from when it was made. Whoever refused a second plan for the same change before the first one was lost has said nothing about that. This goes by the time, whatever the numbers and the policies of the two plans are.
- A plan that was closed before anybody approved it is listed only for what the policy that counts now still covers and may write. A person can put it away, and with it only older ones of the same kind, and only for what it was listed for.
- A proposal that nobody approved within its hours, or before a newer one replaced it, is over. Nothing brings it back, also not that it was closed later.
- What was sent before the database was put back, and whose end is not known, is listed like everything that nobody knows about."""
import itertools
import json
import os
import random
import tracemalloc
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
from dexraflow.recovery import ledger as L  # noqa: E402
from dexraflow.recovery.model import CONFLICTED, INCOMPLETE, OWNER, RECOVERED, TASK, UNKNOWN, UPDATE  # noqa: E402
from dexraflow.recovery.policy import PolicyError  # noqa: E402
from dexraflow.server import views  # noqa: E402

NOW = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
# How a plan stands
WAITS, LOOKS, LAPSED, ONCE, RAN_OUT, CLOSED, OFF, PUT_AWAY = "waits", "only looks", "nobody came", "was approved", "ran out", "closed by a new version", "switched off", "put away"
LATE_CLOSED, REPLACED, SENT, UNSEEN, RAN_OUT_CLOSED, RAN_OUT_NOTED = "closed after its hours", "replaced", "sent before the database was put back", "put away when it was not listed", "ran out and was closed later", "ran out, and noted later"
ASKS, CHANGED = "approval_required", "its policy was changed"
# The policy that counts now -> what it may still write
ALL, NO_A, NOT_ON, READS = "covers all", "has no rule for a any more", "is switched off", "only looks now"
MAY = {ALL: "ab", NO_A: "b", NOT_ON: "", READS: ""}
KIND = {"a": OWNER, "b": TASK, "c": "another kind"}
# what happened to it, one after the other. `yes`: somebody approved it, `no`: refused it or took the approval back, `out`: the time of the approval was over
MADE, YES, NO, OUT, END, AWAY, LATER = "made", "yes", "no", "out", "end", "away", "noted later"
OFF_WHY, BACK_WHY, GIVEN_UP = "its policy was switched off", "the database was put back to an earlier state", "nobody looked at it for 30 days. Whether it was written is not known"
HOW = {WAITS: (L.WAITING, (MADE,), ""), LOOKS: (L.WAITING, (MADE,), ""), LAPSED: (L.WAITING, (MADE,), ""), "expired": (L.EXPIRED, (MADE, END), L.LAPSED), CLOSED: (L.INVALIDATED, (MADE, END), CHANGED),
       LATE_CLOSED: (L.INVALIDATED, (MADE, END), CHANGED), REPLACED: (L.INVALIDATED, (MADE, END), "a newer plan replaced it"), **dict.fromkeys((PUT_AWAY, UNSEEN), (L.REJECTED, (MADE, END, AWAY), "put away after it was closed: done by hand")),
       SENT: (L.UNRESOLVED, (MADE, END), BACK_WHY), ONCE: (L.INVALIDATED, (MADE, YES, END), CHANGED), RAN_OUT: (L.APPROVED, (MADE, YES, OUT), ""), RAN_OUT_NOTED: (L.EXPIRED, (MADE, YES, OUT, LATER), "the approval expired"),
       RAN_OUT_CLOSED: (L.INVALIDATED, (MADE, YES, OUT, LATER), CHANGED), "approved": (L.APPROVED, (MADE, YES), ""), L.APPLYING: (L.APPLYING, (MADE, YES, LATER), ""),
       **{s: (s, (MADE, YES, END), "") for s in (L.DONE, L.NOT_NEEDED, L.FAILED, L.UNRESOLVED)}, L.REJECTED: (L.REJECTED, (MADE, NO), "no"), L.CANCELLED: (L.CANCELLED, (MADE, YES, NO), "not now"),
       OFF: (L.CANCELLED, (MADE, END), OFF_WHY), **{k: (L.CANCELLED, (MADE, YES, END), why) for k, why in (("approved and switched off", OFF_WHY), ("put back", BACK_WHY), ("given up", GIVEN_UP))}}
NOT_A_WORD = (LOOKS, LAPSED, "expired", LATE_CLOSED, REPLACED, OFF, "approved and switched off", "put back", "given up")       # nobody said a word about the lead, or it does not count any more
SHOWN = (WAITS, "approved", L.APPLYING)                       # it is on the overview as what it is
NEEDS = (CLOSED, SENT, ONCE, RAN_OUT, RAN_OUT_NOTED, RAN_OUT_CLOSED, L.FAILED, L.UNRESOLVED)       # asks for a person itself
UNCERTAIN, PUT = (SENT, L.UNRESOLVED), (PUT_AWAY, UNSEEN)
TELLS = (*SHOWN, SENT, L.DONE, L.NOT_NEEDED, L.FAILED, L.UNRESOLVED)       # what it says about a conflict is still its word
assert HOW[REPLACED][2] == L.REPLACED and HOW[PUT_AWAY][2].startswith(views.PUT_AWAY) and not {*NOT_A_WORD} & {*SHOWN, *NEEDS, *TELLS}
WHAT = ("a", "b", "ab", "b, not a")             # the last one names a under "Not fixed by this plan" as in conflict
BODY = {}
MOST = 20                                       # so many things can happen in one row, each an hour after the one before


def plan(n, how, ops, policy="one", execution="7001", item="", workflow="w", key=None, purged=False, also="", hours=None, contact="1001", account="4242"):
    """`hours` says in which hour each thing happened to it. Without it everything about it came after everything about the plans before it."""
    (status, steps, why), (ops, *left) = HOW[how], ops.split(", not ")
    hours = dict(zip(steps, hours or range(4 * n - 3, 4 * n + 1)))
    at = lambda hour: (NOW - timedelta(hours=MOST - hour)).isoformat()      # noqa: E731
    made = at(-28) if how in (LAPSED, "expired", LATE_CLOSED) else at(hours[MADE])
    given = {"at": at(hours[YES]), "expires_at": at(hours[OUT] if OUT in hours else MOST + 1)} if YES in hours else None
    last = max(x for step, x in hours.items() if step != OUT)
    actions = [{"key": f"{key or policy} {o}", "kind": KIND[o], "label": f"Change {o}", **({} if purged else {"step": o, "expected": {o: also}})} for o in ops]
    body = {"workflow": {"id": workflow, "execution_id": execution, "item": item}, "record": {"account": account, "id": contact}, "policy": {"name": policy, "mode": "read_only" if how == LOOKS else ASKS}, "actions": actions,
            **({"purged": True} if purged else {"remaining": [{"label": f"Change {o}", "state": CONFLICTED if o == "a" else UNKNOWN, "why": "made up"} for o in [*left, "c"]]})}
    events = {"plan_created": (hours[MADE], {}), **({"plan_approved": (hours[YES], {})} if YES in hours else {}), **({"plan_invalidated": (hours[END], {})} if how in PUT else {}),
              **({f"plan_{status}": (last, {"listed": [a["key"] for a in actions]} if how == PUT_AWAY else {"listed": []} if how == UNSEEN else {})} if last not in (hours[MADE], hours.get(YES)) else {})}
    return {"id": n, "status": status, "created_at": made, "updated_at": at(last), "approval": given, "body": body, "result": why or None, "events": events}


def engine(now=ALL, fields=(), workflow="w"):
    """With the policy as it counts now. `PolicyError` is how the store says that it is switched off."""
    def newest(meant):
        if now == NOT_ON:
            raise PolicyError("It is switched off")
        return SimpleNamespace(mode="read_only" if now == READS else ASKS, workflow_id=workflow, fields=[SimpleNamespace(name=f) for f in fields],
                               kinds=lambda: [UPDATE] * bool(fields) + [KIND[o] for o in ("ab" if now == READS else MAY[now]) + "c"])
    return SimpleNamespace(clock=lambda: NOW, policy_store=SimpleNamespace(newest=newest))


ENGINES = {now: engine(now) for now in MAY}


def needs(plans, right=(), changed=(), now=ALL, noted=True, seen_in=None, page=None):
    """What the page lists of them, with a store that answers the questions as PostgreSQL does. Without `noted` the history has nothing about what happened when.
    `seen_in`: the execution in which a change was looked at last, when that is another one. `page`: the store knows all of them, and is asked about this one only."""
    engine = now if isinstance(now, SimpleNamespace) else ENGINES[now]
    def rows(sql, args):
        if "recovery_operations" in sql:
            return [(k, RECOVERED if k in right else None, CONFLICTED if k in changed else INCOMPLETE, json.dumps((seen_in or {}).get(k, "7001"))) for k in args[0]]
        if "recovery_events" in sql:
            return [(p["id"], event, number, text(detail)) for p in plans if p["id"] in args[0] for event, (number, detail) in p["events"].items() if noted or detail]
        return [(p["id"], p["status"], p["created_at"], p["updated_at"], text(p["body"]), text(p["approval"]), p["result"]) for p in plans if json.dumps(p["body"]["workflow"]["execution_id"]) in args[0]]
    shown = [p for p in plans if page in (None, p["id"])]
    done = views.settled(engine, rows, shown)
    return [p["id"] for p in shown if p["id"] not in done and (p["approval"] or p["status"] in (L.INVALIDATED, L.UNRESOLVED)) and views.stand(engine, p)["status"] in (L.FAILED, L.UNRESOLVED, L.EXPIRED, L.INVALIDATED)]


def text(x):
    return BODY.setdefault(id(x), (x, json.dumps(x)))[1] if x is not None else None


def remembered(row, hours, right=(), changed=(), now=ALL, names=("one",) * 4):
    """Somebody who lived through it: [(how, what)] and the hours in which it happened to each of them -> who asks for a person in the end."""
    asks, ever, made, ended = {"a": {}, "b": {}}, {"a": {}, "b": {}}, {}, {}        # for each change who asks now, and who ever did -> how. And since when there is, and is over, a plan
    holds, named = {n: what.split(", not ")[0] for n, (_, what) in enumerate(row, 1)}, {n: what.split(", not ")[1:] for n, (_, what) in enumerate(row, 1)}
    def gone(o, which):
        for n in [n for n, how in asks[o].items() if which(n, how)]:
            del asks[o][n]
    def meant(o, n, m):
        """Does m name the change of n? A policy knows only its own words, but the plan that took the place of n can be of that one."""
        return n < m and any(names[k - 1] == names[m - 1] and how not in UNCERTAIN for k, how in ever[o].items() if n <= k < m)
    for hour, n, step in sorted((hour, n, step) for n, ((how, _), when) in enumerate(zip(row, hours), 1) for step, hour in zip(HOW[how][1], when)):
        how = row[n - 1][0]
        made.setdefault(n, hour)
        if how in NOT_A_WORD:
            continue
        for o in holds[n]:
            if step in (YES, NO):                       # a person decided: whoever asks by now got an answer
                gone(o, lambda m, _: True)
            elif step == END and how in (L.DONE, L.NOT_NEEDED):
                gone(o, lambda m, x: x not in UNCERTAIN)
            elif step == AWAY and how == PUT_AWAY:
                gone(o, lambda m, x: m < n and x == CLOSED)
            elif step in (OUT, END) and how in NEEDS and not (how == CLOSED and o not in MAY[now]):
                asks[o][n], ever[o][n], ended[n] = how, how, hour
        for o in named[n]:
            if step == YES and how in TELLS and f"{names[n - 1]} {o}" in changed:        # whoever approved it read that somebody else changed this one
                gone(o, lambda m, x: x not in UNCERTAIN and meant(o, m, n))
    out = set()
    for n in range(len(row), 0, -1):                    # the newest first: is an older one shown by a newer one, or named by one that is shown?
        how = row[n - 1][0]
        for o in holds[n]:
            newer, mine = range(n + 1, len(row) + 1), f"{names[n - 1]} {o}"
            instead = lambda m: row[m - 1][0] in SHOWN and o in holds[m] or (m, o) in out        # noqa: E731, B023
            found = lambda m: m in ever[o] and f"{names[m - 1]} {o}" in right and made[m] > ended[n]        # noqa: E731, B023  it was not right when m was made
            told = lambda m: o in named[m] and row[m - 1][0] in TELLS and f"{names[m - 1]} {o}" in changed and meant(o, n, m) and (row[m - 1][0] in SHOWN or {(m, 'a'), (m, 'b')} & out)        # noqa: E731, B023
            if n in asks[o] and mine not in right and (how in UNCERTAIN or not any(instead(m) or found(m) or told(m) for m in newer)):
                out.add((n, o))
    return sorted({n for n, _ in out})


def orders(hows):
    """Every order in which what happened to these plans can have happened. They are made in the order of their numbers."""
    def go(left, hour, so_far):
        if not any(left):
            yield so_far
        for i, n in enumerate(left):
            if n and not (n == len(HOW[hows[i]][1]) and any(left[j] == len(HOW[hows[j]][1]) for j in range(i))):
                yield from go([x - (i == j) for j, x in enumerate(left)], hour + 1, tuple((*x, hour) if i == j else x for j, x in enumerate(so_far)))
    return list(go([len(HOW[x][1]) for x in hows], 1, ((),) * len(hows)))


SAID = [((), ()), (("one a",), ()), ((), ("one a",)), (("one a", "one b"), ())]           # what a look found last: right, and in conflict


@pytest.mark.parametrize("names", [("one", "one"), ("one", "two"), ("two", "one")], ids=" ".join)
@pytest.mark.parametrize("now", [ALL, NO_A])
def test_only_what_was_said_later_counts(now, names):
    """Two plans for the same change, of one policy or of two, in every order."""
    n = 0
    for hows in itertools.product(HOW, repeat=2):
        for hours in orders(hows):
            for what in (("a", "a"), ("a", "b, not a")):
                row = list(zip(hows, what))
                plans = [plan(i, *x, name, hours=when) for i, (x, name, when) in enumerate(zip(row, names, hours), 1)]
                for right, changed in SAID[:3]:
                    expected = remembered(row, hours, right, changed, now, names)
                    assert needs(plans, right, changed, now) == expected, (row, hours, right, changed)
                    n += 1
                assert needs(plans, now=now, noted=False) == remembered(row, hours, now=now, names=names), (row, hours)          # without the history the clock says it
        BODY.clear()
    assert n > 25_000


@pytest.mark.parametrize("now, many, hows", [*((now, many, tuple(HOW)) for now in MAY for many in (1, 2)), *((now, *x) for now in (ALL, NO_A) for x in ((3, (WAITS, OFF, CLOSED, RAN_OUT, L.DONE, L.UNRESOLVED, L.REJECTED, PUT_AWAY)), (4, (WAITS, L.DONE, L.UNRESOLVED))))])
@pytest.mark.parametrize("right, changed", SAID)
def test_a_lead_that_needs_a_person_is_listed(now, many, hows, right, changed):
    """One after the other, as the plans of one policy are."""
    made = {(n, how, what): plan(n, how, what) for n in range(1, many + 1) for how in hows for what in WHAT}
    hours = [[range(4 * n - 3, 4 * n + 1)] for n in range(1, many + 1)]
    n = 0
    for row in itertools.product(itertools.product(hows, WHAT), repeat=many):
        assert needs([made[(i, *x)] for i, x in enumerate(row, 1)], right, changed, now) == remembered(row, [x[0] for x in hours], right, changed, now), row
        n += 1
    assert n == (len(WHAT) * len(hows)) ** many


def test_three_and_four_plans_of_two_policies_in_any_order():
    r = random.Random(int(os.environ.get("SEED", 1)))
    for _ in range(int(os.environ.get("ROWS", 15_000))):
        row = [(r.choice([*NEEDS, *HOW]), r.choice(WHAT)) for _ in range(r.choice((3, 4)))]
        names, left, hours = [r.choice(("one", "two")) for _ in row], [len(HOW[how][1]) for how, _ in row], [[] for _ in row]
        for hour in range(1, sum(left) + 1):
            i = r.choice([i for i, n in enumerate(left) if n and (hours[i] or all(hours[:i]))])
            hours[i].append(hour)
            left[i] -= 1
        (right, changed), now = r.choice(SAID), r.choice((ALL, ALL, NO_A, READS))
        plans = [plan(i, *x, name, hours=when) for i, (x, name, when) in enumerate(zip(row, names, hours), 1)]
        assert needs(plans, right, changed, now) == remembered(row, hours, right, changed, now, names), (row, names, hours, right, changed, now)
        BODY.clear()


@pytest.mark.parametrize("how, hours", [(RAN_OUT, (1, 2, 4)), (RAN_OUT_NOTED, (1, 2, 4, 12)), (RAN_OUT_CLOSED, (1, 2, 4, 12))])
def test_an_approval_does_not_run_out_while_a_worker_is_at_it(how, hours):
    """It began in time, in hour 3, and stopped in hour 8 before the first request. Until then the plan was being applied, whatever the time of the approval."""
    for policy in ("one", "two"):
        for no, listed in ((6, [1]), (9, [])):
            first = plan(1, how, "a", hours=hours)
            first["events"].update(plan_applying=(3, {}), apply_stopped=(8, {}))
            assert needs([first, plan(2, L.REJECTED, "a", policy, hours=(5, no))]) == listed, (policy, no)


@pytest.mark.parametrize("how, end", [(CLOSED, CLOSED), (CLOSED, PUT_AWAY), (RAN_OUT_NOTED, L.REJECTED)])
def test_many_plans_for_one_lead_take_no_more_than_their_share(how, end):
    """Somebody tries out a policy, and each new version closes the plan that the last look made. What was said about the newest must not be handed down twice as often with each plan: at 30 of them the page took a minute and all memory."""
    for many in range(4, 31, 2):                    # step by step, so that it fails before it takes the memory
        plans = [*(plan(n, how, "ab") for n in range(1, many)), plan(many, end, "ab")]
        needs(plans)                                # so that only what it remembers itself is measured
        tracemalloc.start()
        try:
            listed = needs(plans)
            most = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert listed == ([many] if end == CLOSED else []) and most < 20_000 * many, (many, most)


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


def test_the_same_execution_number_in_another_n8n_is_another_lead():
    """The workflow was moved with its id, and the new n8n counts from the beginning. A no to the lead of number 7001 there, or what was in conflict for that one, is no word about the lead that was lost here."""
    for old in NEEDS:
        for new in (L.REJECTED, L.DONE, WAITS, "approved"):
            assert 1 in needs([plan(1, old, "a"), plan(2, new, "a", key="other n8n", contact="1002")]), (old, new)
            assert 1 in needs([plan(1, old, "a"), plan(2, new, "b, not a", key="other n8n", contact="1002")], changed=("one a",)), (old, new)


@pytest.mark.parametrize("how", [LAPSED, "expired", LATE_CLOSED, REPLACED])
def test_nothing_brings_a_proposal_back_that_nobody_approved_in_time(how):
    assert needs([plan(1, how, "a")]) == [] and needs([plan(1, L.FAILED, "a"), plan(2, how, "a")]) == [1]
    assert needs([plan(1, CLOSED, "a")]) == [1]             # this one was still within its hours when it was closed


def test_what_was_put_away_speaks_only_for_older_proposals_that_nobody_approved():
    for old in NEEDS:
        listed = [] if old == CLOSED else [1]
        assert needs([plan(1, old, "a"), plan(2, PUT_AWAY, "a")]) == listed and needs([plan(1, old, "a"), plan(2, CLOSED, "a"), plan(3, PUT_AWAY, "a")]) == listed, old
        assert needs([plan(1, old, "a"), plan(2, UNSEEN, "a")]) == [1], old                  # it was not listed itself
    assert needs([plan(1, CLOSED, "ab"), plan(2, PUT_AWAY, "b")]) == [1]                      # nor for a
    assert needs([plan(1, PUT_AWAY, "a", hours=(1, 2, 5)), plan(2, CLOSED, "a", "two", hours=(3, 4))]) == [2]       # only for older ones


OLD = plan(1, ONCE, "ab")


@pytest.mark.parametrize("newer, listed", [
    (plan(2, L.DONE, "ab", "renamed"), []),                              # the policy got another name, so the keys are others
    (plan(2, L.DONE, "a", "renamed"), [1]),
    (plan(2, L.DONE, "ab", "renamed", also="x"), [1]),                   # and wants something else there
    (plan(2, L.REJECTED, "c", "another"), [1]),                          # a no to one policy is none to the other
    (plan(2, L.REJECTED, "c"), [1]), (plan(2, L.REJECTED, "ab"), []),     # a no is one to what was asked
    (plan(2, L.DONE, "b, not a", "another"), [1]),
    (plan(2, L.REJECTED, "ab", item="2", key="other lead"), [1]), (plan(2, L.DONE, "ab", execution="7002", key="other lead"), [1]), (plan(2, L.DONE, "ab", workflow="v", key="other lead"), [1]),
    (plan(2, L.REJECTED, "ab", "renamed"), []),
    (plan(2, L.REJECTED, "ab", key="other n8n", contact="1002"), [1]), (plan(2, L.REJECTED, "ab", key="other account", account="4343"), [1]),        # the same numbers in another n8n, or the same contact number in another account
    (plan(2, L.DONE, "ab", purged=True), []),                            # what was removed still has its keys
])
def test_what_belongs_to_the_same_lead(newer, listed):
    assert needs([OLD, newer]) == listed


def test_a_plan_whose_values_were_removed_is_not_listed_for_good():
    assert needs([plan(1, how, "ab", purged=True) for how in NEEDS]) == [] and needs([plan(1, ONCE, "a"), plan(2, CLOSED, "a", purged=True)]) == [1] and needs([plan(1, ONCE, "ab"), plan(2, RAN_OUT, "ab", "another", purged=True)]) == [1]


def test_the_same_moment_is_no_later_one():
    """Without the history only the clock can say it. When that says the same for both, the lead stays listed."""
    for old in NEEDS:
        for no, hours in ((L.REJECTED, (1, 4)), (L.CANCELLED, (1, 2, 4)), (L.DONE, (1, 2, 4))):
            first = lambda: plan(1, old, "a", hours=dict(zip(HOW[old][1], range(4 - len([x for x in HOW[old][1] if x != LATER]) + 1, 6))).values())      # noqa: E731, B023
            same, later = [first(), plan(2, no, "a", "two", hours=hours)], [first(), plan(2, no, "a", "two", hours=(*hours[:-1], 6))]
            assert needs(same, noted=False) == [1] and (1 in needs(later, noted=False)) is (old in UNCERTAIN and no == L.DONE), (old, no)


@pytest.mark.parametrize("ahead", [-10, 10])
def test_the_order_of_the_history_counts_and_not_two_clocks(ahead):
    """The API decides and the worker writes, each by a clock of its own. Here that of the API is ten hours wrong."""
    for old, no in itertools.product((L.UNRESOLVED, L.FAILED, SENT), (L.REJECTED, L.CANCELLED)):
        for hours, listed in (((1, 2, 3)[:len(HOW[no][1])], [1]), ((1, 9, 10)[:len(HOW[no][1])], [])):
            second = plan(2, no, "a", "two", hours=hours)
            second["updated_at"] = (datetime.fromisoformat(second["updated_at"]) + timedelta(hours=ahead)).isoformat()
            if second["approval"]:
                second["approval"] = {k: (datetime.fromisoformat(v) + timedelta(hours=ahead)).isoformat() for k, v in second["approval"].items()}
            assert needs([plan(1, old, "a", hours=(4, 5, 6)[:len(HOW[old][1])]), second]) == listed, (old, no, hours)


def test_who_decides_about_what_ran_out_is_heard_from_that_moment_on():
    """The note that it ran out comes only when somebody tries, and a new version can close it later still. Neither takes back what a person said in between."""
    for how in (RAN_OUT, RAN_OUT_NOTED, RAN_OUT_CLOSED):
        hours = (1, 2, 5, 9)[:len(HOW[how][1])]
        assert needs([plan(1, how, "a", hours=hours), plan(2, L.REJECTED, "a", "two", hours=(3, 6))]) == [] and needs([plan(1, how, "a", hours=hours), plan(2, L.REJECTED, "a", "two", hours=(3, 4))]) == [1]


def test_a_word_about_a_retry_is_found_by_way_of_another_policy():
    """What n8n tried again was looked at by one policy only, so the plan of the other one does not name that execution. The newer plan is settled by what was said there, and that was before the older one was lost."""
    plans = [plan(1, RAN_OUT, "a", hours=(1, 2, 9)), plan(2, CLOSED, "a", "two", hours=(3, 4)), plan(3, L.REJECTED, "a", "two", execution="7002", hours=(5, 6))]
    assert needs(plans, seen_in={"two a": "7002"}) == needs(plans, seen_in={"two a": "7002"}, page=1) == [1]


def test_a_cancelled_plan_without_its_reason_is_no_word_of_a_person():
    """The reason goes with the values. It can have been that the policy was switched off."""
    for how in (OFF, "approved and switched off", L.CANCELLED, PUT_AWAY):
        gone = plan(2, how, "a", "one", hours=(4, 5, 6)[:len(HOW[how][1])], purged=True)
        gone["result"] = None
        assert needs([plan(1, RAN_OUT_NOTED, "a", hours=(1, 2, 3, 9)), gone]) == [1], how
