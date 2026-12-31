"""What began before a certain moment is not repaired: the rule that a server sets after its records were put back, or an account was connected."""
from datetime import timedelta

import pytest
from recovery_world import T0, World
from test_recovery_lemlist import ran

from dexraflow.recovery.engine import Refused
from dexraflow.recovery.model import ENROLL, UNKNOWN

LATER = T0 + timedelta(minutes=1)


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def engine(w, connected=None, restored=None, **more):
    e = w.engine(**more)
    e.start = lambda policy: (connected, restored)
    return e


def made(w, eid="7001", **moments):
    plan, result, _ = engine(w, writes=False, **moments).plan(w.policy, eid)
    return plan, result.findings


@pytest.mark.parametrize("which", ["connected", "restored"])
def test_what_began_before_is_shown_and_not_proposed(w, which):
    w.ran()
    plan, found = made(w, **{which: LATER})
    f = next(x for x in found if "began before" in x.reason)
    assert plan is None and (f.verification, f.recoverable) == (UNKNOWN, False) and "A person has to look" in f.reason
    assert made(w, **{which: T0})[0]                       # from that moment on it is
    assert made(w)[0]


def test_a_retry_counts_by_its_first_execution(w):
    w.ran("7001")
    w.ran("7002", started=T0 + timedelta(minutes=5), mode="retry", retryOf="7001")
    plan, found = made(w, "7002", restored=LATER)
    assert plan is None and any("began before" in f.reason for f in found)
    assert made(w, "7002", restored=T0)[0]


def test_a_retry_whose_first_execution_is_gone_is_too_old(w):
    w.ran("7002", started=T0 + timedelta(minutes=5), mode="retry", retryOf="6999")
    plan, _ = made(w, "7002", restored=LATER)
    assert plan is None


def test_an_approved_plan_is_not_applied_after_a_restore(w):
    w.ran()
    plan = w.approved()
    with pytest.raises(Refused) as e:
        engine(w, restored=LATER).apply(plan["id"])
    assert e.value.reason == "too_old" and not w.hubspot.writes and w.ledger.plan(plan["id"])["status"] == "invalidated"


def test_a_key_that_was_exchanged_does_not_end_an_approved_plan(w):
    w.ran()
    plan = w.approved()
    assert engine(w, connected=LATER).apply(plan["id"])["status"] == "recovered" and w.hubspot.writes


def test_nobody_whom_hubspot_knew_before_is_added_to_a_campaign(tmp_path):
    w = World(tmp_path, "lemlist-enrollment.yaml")
    w.hubspot.defined.add("createdate")
    ran(w)
    w.hubspot.change("555", "createdate", (T0 + timedelta(seconds=3)).isoformat(), "INTEGRATION", T0 + timedelta(seconds=3))

    def enroll(**moments):
        return next(f for f in engine(w, writes=False, **moments).inspect(w.policy, "7001").findings if f.kind == ENROLL)
    assert enroll(restored=T0).recoverable and enroll().recoverable
    w.hubspot.contacts["555"]["createdate"][0]["value"] = (T0 - timedelta(days=2)).isoformat()        # it was there before the restore, and nobody knows what was done with it
    f = enroll(restored=T0)
    assert not f.recoverable and "may have been in the campaign" in f.reason and enroll().recoverable
    del w.hubspot.contacts["555"]["createdate"]                                     # what is not known is not new
    assert not enroll(restored=T0).recoverable
