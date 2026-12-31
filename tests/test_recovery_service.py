"""What a caller other than the command line needs from the recovery engine: an API or a worker."""
import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from batch_world import BatchWorld
from recovery_world import World

import test_recovery_lemlist as lemlist_tests
import test_recovery_slack as slack_tests

from dexraflow import cli as main_cli
from dexraflow import errors
from dexraflow.recovery import batch as batch_module
from dexraflow.recovery import cli
from dexraflow.recovery import engine as engine_module
from dexraflow.recovery import ledger as L
from dexraflow.recovery import policy as policies
from dexraflow.recovery.engine import REASONS, Refused
from dexraflow.recovery.service import APPLY, LOOK, STORED, Planned, RecoveryService, from_env
from dexraflow.testing.recovery_sim import CRASH, Crash, Fault

BY = "Sam Sample"


@pytest.fixture(autouse=True)
def nothing_left_over(monkeypatch):
    monkeypatch.setattr(errors, "_GIVEN", set())
    monkeypatch.setattr("dexraflow.http.time.sleep", lambda s: None)


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


@pytest.fixture
def b(tmp_path):
    return BatchWorld(tmp_path)


# ---------------------------------------------------------------- reasons
def test_every_reason_is_declared_and_used():
    code = "".join(Path(m.__file__).read_text(encoding="utf-8") for m in (engine_module, batch_module))
    used = set(re.findall(r"reason=([A-Z_]+)", code)) | {"NOT_APPROVED", "CLOSED"}
    assert {getattr(engine_module, x) for x in used} == set(REASONS) and len(set(REASONS)) == len(REASONS)


def refused(call, *args, **kw):
    with pytest.raises(Refused) as e:
        call(*args, **kw)
    assert e.value.code == "DX303"
    return e.value.reason


def test_a_program_can_tell_refusals_apart(w):
    w.ran()
    plan = w.planned()
    engine, n, code = w.engine(), plan["id"], plan["digest"][:12]
    assert refused(engine.apply, n) == "not_approved"
    assert refused(engine.approve, n, BY, "0" * 12) == "wrong_code"
    engine.approve(n, BY, code)
    assert refused(engine.approve, n, BY, code) == "not_waiting"
    w.now += timedelta(minutes=31)
    assert refused(engine.apply, n) == "approval_expired"
    assert refused(engine.apply, n) == "closed"
    n = w.approved()["id"]
    w.edit("max_attempts: 2", "max_attempts: 1")
    assert refused(engine.apply, n) == "policy_changed"
    n = w.approved()["id"]
    w.hubspot.change("555", "lead_score", "12", "CRM_UI", w.now)
    assert refused(engine.apply, n) == "record_changed"
    assert not w.hubspot.writes


# ---------------------------------------------------------------- policies that are not files
class Stored:
    """The policies of one customer, as a database would hold them."""
    def __init__(self, *texts):
        self.texts, self.on = list(texts), True

    def store(self):
        return policies.PolicyVersions(lambda name: self.texts[-1] if self.on else None,
                                       lambda digest: next((t for t in self.texts if policies.parse(t, "").digest == digest), None))

    @property
    def policy(self):
        return policies.parse(self.texts[-1], "")


@pytest.fixture
def stored(w):
    return Stored(w.path.read_text(encoding="utf-8"))


def with_store(w, stored, **kw):
    engine = w.engine(**kw)
    engine.policy_store = stored.store()
    return engine


def test_a_stored_policy_plans_approves_and_applies_without_any_file(w, stored):
    w.ran()
    w.path.unlink()
    plan = with_store(w, stored, writes=False).plan(stored.policy, "7001")[0]
    assert plan["body"]["policy"]["path"] == "" and str(w.tmp) not in str(plan)
    engine = with_store(w, stored)
    engine.approve(plan["id"], BY, plan["digest"][:12])
    assert engine.apply(plan["id"])["status"] == L.DONE and w.hubspot.value("555", "lead_score") == "87"


@pytest.mark.parametrize("change, reason", [(lambda s: s.texts.append(s.texts[0].replace("max_attempts: 2", "max_attempts: 1")), "policy_changed"),
                                            (lambda s: setattr(s, "on", False), "policy_unreadable")])
@pytest.mark.parametrize("approved", [False, True])
def test_only_the_newest_version_of_a_stored_policy_counts(w, stored, change, reason, approved):
    w.ran()
    engine = with_store(w, stored)
    plan = engine.plan(stored.policy, "7001")[0]
    if approved:
        engine.approve(plan["id"], BY, plan["digest"][:12])
    change(stored)
    assert refused(engine.apply, plan["id"]) == reason if approved else refused(engine.approve, plan["id"], BY, plan["digest"][:12]) == reason
    assert w.ledger.plan(plan["id"])["status"] == L.INVALIDATED and not w.hubspot.writes


@pytest.mark.parametrize("change", [lambda s: s.texts.append(s.texts[0].replace("max_attempts: 2", "max_attempts: 1")), lambda s: setattr(s, "on", False)])
def test_an_interrupted_plan_is_looked_at_with_the_version_it_was_made_with(w, stored, change):
    w.ran()
    engine = with_store(w, stored)
    plan = engine.plan(stored.policy, "7001")[0]
    engine.approve(plan["id"], BY, plan["digest"][:12])
    w.hubspot.faults.append(Fault("PATCH", "/contacts/555", CRASH))
    with pytest.raises(Crash):
        engine.apply(plan["id"])
    w.ledger._c.execute("delete from recovery_claims")          # the process is gone
    change(stored)
    writes = len(w.hubspot.writes)
    assert with_store(w, stored).apply(plan["id"])["status"] == L.DONE and len(w.hubspot.writes) == writes


# ---------------------------------------------------------------- an approval that is checked by the worker itself
def test_an_approval_that_does_not_count_writes_nothing_and_closes_the_plan(w):
    w.ran()
    n = w.approved()["id"]
    engine = w.engine()
    engine.genuine = lambda plan: "nobody signed it"
    assert engine.check_apply(n)[2] == "its approval does not count: nobody signed it"
    assert refused(engine.apply, n) == "approval_not_genuine"
    assert not w.hubspot.writes and w.ledger.plan(n)["status"] == L.INVALIDATED


def test_when_the_check_of_an_approval_is_down_nothing_is_written_and_the_approval_stands(w):
    w.ran()
    n = w.approved()["id"]
    engine = w.engine()

    def down(plan):
        raise errors.DexraflowError("DX501", "The list of cancelled approvals cannot be read")
    engine.genuine = down
    with pytest.raises(errors.DexraflowError, match="cannot be read"):
        engine.apply(n)
    assert not w.hubspot.writes and w.ledger.plan(n)["status"] == L.APPROVED
    engine.genuine = lambda plan: ""
    assert engine.apply(n)["status"] == L.DONE


def test_the_check_sees_the_plan_and_the_approval_as_they_are_right_before_the_write(w):
    w.ran()
    n = w.approved()["id"]
    seen = []
    engine = w.engine()
    engine.genuine = lambda plan: seen.append((plan["id"], plan["digest"], plan["approval"]["by"], plan["status"], len(w.hubspot.writes))) or ""
    engine.apply(n)
    assert seen == [(n, w.ledger.plan(n)["digest"], BY, L.APPROVED, 0)] * 2      # before it starts, and right before the write


# ---------------------------------------------------------------- who, and how it ended
def test_who_planned_approved_and_applied_is_kept_and_does_not_change_the_plan(w):
    w.ran()
    engine = w.engine()
    plan, _, new = engine.plan(w.policy, "7001", by="Ada Example")
    same = engine.plan(w.policy, "7001", by="Someone Else")
    assert new and same[0]["id"] == plan["id"] and not same[2] and "Ada" not in str(plan)
    engine.approve(plan["id"], BY, plan["digest"][:12])
    engine.apply(plan["id"], by="Night worker")
    assert w.ledger.people(plan["id"]) == {"planned": "Ada Example", "approved": BY, "applied": "Night worker"}


def test_how_each_change_ended_is_kept_with_its_plan_also_after_a_later_plan(w):
    w.ran()
    first = w.approved()
    w.hubspot.faults.append(Fault("PATCH", "/contacts/555", 400))
    key = first["body"]["actions"][0]["key"]
    assert w.ledger.outcomes(first["id"]) == {}
    assert w.engine().apply(first["id"])["status"] == L.FAILED
    second = w.approved()
    assert w.engine().apply(second["id"])["status"] == L.DONE
    assert w.ledger.outcomes(first["id"]) == {key: "failed"} and w.ledger.outcomes(second["id"]) == {key: "recovered"}
    w.now += timedelta(days=100)
    w.ledger.purge(90)
    assert w.ledger.outcomes(first["id"]) == {key: "failed"}


# ---------------------------------------------------------------- batches
def test_a_batch_stops_between_two_leads_and_goes_on_later(b):
    b.batch(4, wrote=[])
    batch = b.approved_batch()
    rows = []
    r = b.batches().apply(batch["id"], tell=rows.append, by="Worker 1", stop=lambda: "the job was cancelled" if len(rows) == 2 else "")
    assert [x["status"] for x in r["rows"]] == [L.DONE] * 2 and r["stopped"] == "the job was cancelled" and r["left"] == 2
    assert [b.whole(i) for i in range(1, 5)] == [True, True, False, False]
    r = b.batches().apply(batch["id"])
    assert not r["stopped"] and all(b.whole(i) for i in range(1, 5))


def test_a_stop_from_the_start_writes_nothing(b):
    b.batch(2, wrote=[])
    r = b.batches().apply(b.approved_batch()["id"], stop=lambda: "the key was turned off")
    assert r == {"rows": [], "stopped": "the key was turned off", "left": 2} and not b.hubspot.writes


def test_a_batch_names_every_lead_also_the_complete_ones(b):
    b.batch(4, fails=(2, 3), wrote=[1, 4])
    results = b.survey()
    batch = b.batches(writes=False).propose(b.policy, results)[0]
    named = [x["lead"] for x in batch["complete"] + batch["others"]] + [b.ledger.plan(n)["body"]["workflow"]["lead"] for n in batch["plans"]]
    assert sorted(named) == [1, 2, 3, 4]


# ---------------------------------------------------------------- the layer every caller goes through
def service(w, used=None):
    def connect(use):
        if used is not None:
            used.append(use)
        engine = w.engine(writes=use == APPLY)
        if use == STORED:
            engine.source = engine.destination = engine.channel = engine.outreach = None
        return engine
    return RecoveryService(connect)


def test_only_applying_gets_a_connection_that_can_write_and_deciding_gets_none(w):
    w.ran()
    used = []
    p = service(w, used).plan(w.policy, "7001", by="Ada Example")
    assert p.id == "RP-1001" and used == [LOOK]
    s = service(w, used := [])
    s.approve("RP-1001", BY, p.plan["digest"][:12].upper() + " ")
    s.history("RP-1001")
    assert used == [STORED]
    s = service(w, used := [])
    assert s.check(1001)[2] == "" and used == [LOOK] and not w.hubspot.writes
    s = service(w, used := [])
    assert s.apply(1001, by="Worker")["status"] == L.DONE and used == [APPLY]
    assert s.ledger.people(1001) == {"planned": "Ada Example", "approved": BY, "applied": "Worker"}


def test_a_batch_is_never_taken_for_one_lead(b):
    b.batch(3, wrote=[])
    p = service(b).plan(b.policy, "7001")
    assert p.several and p.plan is None and p.id == "RB-1" and len(p.batch["plans"]) == 3
    s = service(b)
    s.approve("RB-1", BY, s.batches().code(p.batch)[0][:12])
    r = service(b).apply_batch(1, by="Worker")
    assert [x["status"] for x in r["rows"]] == [L.DONE] * 3 and s.ledger.people(p.batch["plans"][0])["applied"] == "Worker"


def test_numbers_have_limits_and_words_are_cleaned_whoever_calls(w):
    w.ran()
    s = service(w)
    p = s.plan(w.policy, "7001")
    for call in (lambda: s.detect(w.policy, lookback_hours=337), lambda: s.detect(w.policy, limit=0), lambda: s.purge(0)):
        with pytest.raises(errors.DexraflowError, match="must be"):
            call()
    s.close(p.id, BY, "not\u202e now\n\x1b[31m" + "x" * 500)
    said = s.ledger.plan(p.plan["id"])["result"]
    assert said.startswith("not  now [31mxx") and len(said) == 160


def test_without_settings_nothing_is_made(tmp_path, monkeypatch):
    for name in ("N8N_API_URL", "N8N_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEXRAFLOW_DB", str(tmp_path / "x.db"))
    with pytest.raises(errors.DexraflowError):
        from_env(LOOK)
    assert not (tmp_path / "x.db").exists()


# ---------------------------------------------------------------- from the independent review
def copied(w, n):
    """Somebody who can write to the database copies the row of plan `n`, with its approval, to another number."""
    w.ledger._c.execute("insert into recovery_plans select ?, 'approved', digest, same_as, created_at, updated_at, data, approval, result from recovery_plans where id=?", (n + 50, n))
    return n + 50


def test_a_withdrawn_plan_copied_to_another_number_is_not_written(w):
    w.ran()
    n = w.approved()["id"]
    service(w).close(f"RP-{n}", BY, "withdrawn", cancel=True)
    engine = w.engine()
    engine.genuine = lambda plan: "it was withdrawn" if plan["body"]["id"] == n and plan["id"] == n else ""        # the signature of the copy is right
    copy = copied(w, n)
    assert engine.check_apply(copy)[2] == "it was changed after it was made"
    assert refused(engine.apply, copy) == "plan_changed" and not w.hubspot.writes


@pytest.mark.parametrize("answer", [None, False, 0, True])
def test_a_check_that_gives_no_clear_answer_is_not_a_yes(w, answer):
    w.ran()
    n = w.approved()["id"]
    engine = w.engine()
    engine.genuine = lambda plan: answer
    for call in (engine.check_apply, engine.apply):
        with pytest.raises(errors.DexraflowError, match="gave no answer"):
            call(n)
    assert not w.hubspot.writes and w.ledger.plan(n)["status"] == L.APPROVED


def test_a_check_that_breaks_writes_nothing_and_the_approval_stands(w):
    w.ran()
    n = w.approved()["id"]
    engine = w.engine()
    engine.genuine = lambda plan: {}["signature"]
    with pytest.raises(errors.DexraflowError, match="could not be checked: KeyError"):
        engine.apply(n)
    assert not w.hubspot.writes and w.ledger.plan(n)["status"] == L.APPROVED


@pytest.fixture
def full(tmp_path):
    """One lead whose three changes are all missing: the contact, the lemlist lead and the Slack message."""
    b = BatchWorld(tmp_path)
    b.batch(1, wrote=[])
    return b


def one(b):
    return service(b).plan(b.policy, "7001", BY).plan


@pytest.mark.parametrize("late", ["withdrawn", "down"])
def test_an_approval_withdrawn_between_two_changes_stops_the_second(full, late):
    plan = one(full)
    assert len(plan["body"]["actions"]) > 1
    full.engine(writes=False).approve(plan["id"], BY, plan["digest"][:12])
    engine = full.engine()

    def genuine(p):
        if not full.hubspot.writes:
            return ""
        if late == "down":
            raise errors.DexraflowError("DX501", "The list of cancelled approvals cannot be read")
        return "it was withdrawn"
    engine.genuine = genuine
    r = engine.apply(plan["id"])
    assert [x["outcome"] for x in r["results"]][:2] == ["recovered", "failed"] and r["results"][1]["wrote"] is False
    assert len(full.hubspot.writes) == 1 and not full.slack.writes and not full.lemlist.writes and full.ledger.plan(plan["id"])["status"] == L.FAILED


def test_a_withdrawal_right_before_the_first_write_writes_nothing(w):
    w.ran()
    n = w.approved()["id"]
    engine, asked = w.engine(), []
    engine.genuine = lambda plan: asked.append(1) or ("it was withdrawn" if len(asked) > 1 else "")
    assert engine.apply(n)["results"][0]["why"].endswith("it was withdrawn") and not w.hubspot.writes
    engine, asked = w.engine(), []

    def down(plan):
        asked.append(1)
        if len(asked) > 1:
            raise errors.DexraflowError("DX501", "cannot be read")
        return ""
    engine.genuine = down
    n = w.approved()["id"]
    assert refused(engine.apply, n) == "not_confirmed" and not w.hubspot.writes and w.ledger.plan(n)["status"] == L.APPROVED


def test_a_reason_tells_nothing_was_written_from_it_may_have_been(w):
    w.ran()
    n = w.approved()["id"]
    w.hubspot.faults.append(Fault("PATCH", "/contacts/555", CRASH))
    with pytest.raises(Crash):
        w.engine().apply(n)
    w.edit("max_attempts: 2", "max_attempts: 1")
    w.now += timedelta(hours=1)
    assert refused(w.engine().apply, n) == "policy_changed_while_applying"


def test_an_interrupted_plan_closed_by_hand_says_how_each_change_stands(w):
    w.ran()
    plan = w.approved()
    w.hubspot.faults.append(Fault("PATCH", "/contacts/555", CRASH))
    with pytest.raises(Crash):
        w.engine().apply(plan["id"])
    w.now += timedelta(hours=1)
    service(w).close(f"RP-{plan['id']}", BY, cancel=True)
    assert w.ledger.plan(plan["id"])["status"] == L.UNRESOLVED
    assert w.ledger.outcomes(plan["id"]) == {plan["body"]["actions"][0]["key"]: "unresolved"}


def test_a_program_without_the_stored_policy_leaves_the_plan_to_the_one_that_has_it(w, stored):
    w.ran()
    engine = with_store(w, stored)
    plan = engine.plan(engine.policy_store.load("p1") if hasattr(engine.policy_store, "load") else stored.policy, "7001")[0]
    engine.approve(plan["id"], BY, plan["digest"][:12])
    assert refused(w.engine().apply, plan["id"]) == "policy_elsewhere"
    assert w.ledger.plan(plan["id"])["status"] == L.APPROVED and not w.hubspot.writes
    assert with_store(w, stored).apply(plan["id"])["status"] == L.DONE


def test_refusals_in_a_batch_carry_their_reason(b):
    b.batch(2, wrote=[])
    batch = b.approved_batch()
    b.now += timedelta(hours=25)
    assert {x["reason"] for x in b.batches().apply(batch["id"])["rows"]} == {"approval_expired"}


def test_the_last_run_names_who_applied_also_when_it_gives_no_name(w):
    w.ran()
    n = w.approved()["id"]
    w.hubspot.faults.append(Fault("PATCH", "/contacts/555", 503, times=9))
    for by in ("Worker 1", ""):
        w.ledger.event(f"plan_{L.APPLYING}", n, **({"by": by} if by else {}))
    assert "applied" not in w.ledger.people(n)


def test_names_are_cleaned_and_short_and_never_empty(w):
    w.ran()
    s, odd = service(w), "Eve\u202e\n\x1b[31m" + "x" * 300
    p = s.plan(w.policy, "7001", by=odd)
    s.approve(p.id, odd, p.plan["digest"][:12])
    s.apply(p.plan["id"], by=odd)
    for who in w.ledger.people(1001).values():
        assert len(who) <= 100 and not re.search(r"[\u202e\n\x1b]", who)
    for close in (False, True):
        with pytest.raises(errors.DexraflowError, match="needs a name"):
            s.close("RP-1001", " \u202e ", cancel=close)


def test_the_object_that_applied_decides_without_a_connection_that_can_write(w):
    w.ran()
    n, used = w.approved()["id"], []
    s = service(w, used)
    s.apply(n)
    assert s.engine(STORED) is not s.engine(APPLY) and used == [APPLY, STORED]


# ---------------------------------------------------------------- from the check of those corrections
@pytest.mark.parametrize("slow, ends", [(11, L.FAILED), (3600, L.FAILED)])
def test_a_slow_check_of_the_approval_does_not_lead_to_a_write_on_an_old_look(w, slow, ends):
    w.ran()
    n = w.approved()["id"]
    engine, asked = w.engine(), []

    def genuine(plan):
        asked.append(1)
        if len(asked) == 2:
            w.now += timedelta(seconds=slow)
            if slow < 60:
                w.hubspot.change("555", "lead_score", "12", at=w.now)
        return ""
    engine.genuine = genuine
    assert engine.apply(n)["status"] == ends and not w.hubspot.writes


def test_what_the_check_says_is_masked_and_short_in_the_ledger(w, monkeypatch):
    monkeypatch.setenv("SIGNING_TOKEN", "sig-abcdef-123456")
    w.ran()
    engine, asked = w.engine(), []

    def genuine(plan):
        asked.append(1)
        if len(asked) == 2:
            raise ConnectionError("token=sig-abcdef-123456 for ada@example.com " + "x" * 900)
        return ""
    engine.genuine = genuine
    n = w.approved()["id"]
    refused(engine.apply, n)
    engine.genuine = lambda plan: "sig-abcdef-123456 of ada@example.com " + "y" * 900
    refused(engine.apply, n)
    kept = json.dumps([w.ledger.events(n), w.ledger.plan(n)["result"]])
    assert "sig-abcdef" not in kept and "ada@example.com" not in kept and "x" * 300 not in kept and "y" * 300 not in kept


def interrupted(w):
    plan = w.approved()
    w.hubspot.faults.append(Fault("PATCH", "/contacts/555", CRASH))
    with pytest.raises(Crash):
        w.engine().apply(plan["id"])
    w.now += timedelta(hours=1)
    return plan["id"]


def test_a_refusal_of_an_interrupted_plan_never_says_that_nothing_was_written(w):
    w.ran()
    n = interrupted(w)
    engine = w.engine()
    engine.destination.account_id = "9999"
    with pytest.raises(Refused) as e:
        engine.apply(n)
    assert e.value.reason == "interrupted_before" and "Nothing was written" not in str(e.value.fix) and f"cancel RP-{n}" in e.value.fix
    w.ledger._c.execute("update recovery_plans set data=replace(data, '87', '88') where id=?", (n,))
    assert refused(w.engine().apply, n) == "interrupted_before"


def test_a_worker_that_was_replaced_says_whether_something_was_sent(w):
    w.ran()
    engine = w.engine()
    plan = w.approved()
    assert engine._replaced(plan).reason == "worker_replaced"
    engine.apply(plan["id"])
    assert engine._replaced(plan).reason == "worker_replaced_after_a_write"


@pytest.mark.parametrize("approval", [None, "{}", '{"expires_at": null}', '{"expires_at": "soon"}'])
def test_one_broken_approval_does_not_stop_the_other_leads(b, approval):
    b.batch(3, wrote=[])
    batch = b.approved_batch()
    broken = batch["plans"][0]
    if approval:
        approval = json.dumps({**json.loads(approval), **({"digest": b.ledger.plan(broken)["digest"]} if "expires_at" in approval else {})})
    b.ledger._c.execute("update recovery_plans set approval=? where id=?", (approval, broken))
    assert b.engine().check_apply(broken)[2] == "it was changed after it was made"
    rows = {x["plan"]: x for x in b.batches().apply(batch["id"])["rows"]}
    assert rows[broken]["reason"] == "approval_for_another_version" and [x["status"] for x in rows.values()].count(L.DONE) == 2


def test_closing_by_hand_keeps_what_was_known_not_to_be_needed(full):
    plan = one(full)
    full.engine(writes=False).approve(plan["id"], BY, plan["digest"][:12])
    first = plan["body"]["actions"][0]
    for change in first["changes"]:
        full.hubspot.change(plan["body"]["record"]["id"], change["field"], change["after"], at=full.now)
    full.hubspot.faults.append(Fault("PATCH", "/contacts/", CRASH))
    with pytest.raises(Crash):
        full.engine().apply(plan["id"])
    full.now += timedelta(hours=1)
    service(full).close(f"RP-{plan['id']}", BY, cancel=True)
    assert list(full.ledger.outcomes(plan["id"]).values())[:2] == ["not_needed", "unresolved"]


# ---------------------------------------------------------------- from the last check
def slow_look(engine, w, service_name, seconds):
    """The first read of the last look before the write takes that long. Returns when it began."""
    server, look, began = getattr(w, service_name), engine._last_look, []
    real = server.request

    def last_look(*args):
        waiting = [1] if not began else []

        def request(method, url, **kw):
            if waiting:
                waiting.clear()
                began.append(w.now)
                w.now += timedelta(seconds=seconds)
            return real(method, url, **kw)
        server.request = request
        return look(*args)
    engine._last_look = last_look
    return began


@pytest.mark.parametrize("seconds", [31, 90, 600])
def test_an_approval_that_is_withdrawn_during_a_slow_look_writes_nothing(w, seconds):
    w.ran()
    n = w.approved()["id"]
    engine = w.engine()
    began = slow_look(engine, w, "hubspot", seconds)
    engine.genuine = lambda plan: "withdrawn" if began and w.now >= began[0] + timedelta(seconds=5) else ""
    assert engine.apply(n)["status"] == L.FAILED and began and not w.hubspot.writes


@pytest.mark.parametrize("with_check", [False, True])
def test_one_slow_look_alone_does_not_stop_the_recovery(w, with_check):
    w.ran()
    n = w.approved()["id"]
    engine = w.engine()
    began = slow_look(engine, w, "hubspot", 31)
    if with_check:
        engine.genuine = lambda plan: ""
    assert engine.apply(n)["status"] == L.DONE and began and len(w.hubspot.writes) == 1


def test_a_worker_that_wakes_up_before_its_first_write_says_that_another_one_wrote(w):
    w.ran()
    n = w.approved()["id"]
    first, inspect = w.engine(), None
    inspect = first.inspect

    def suspended(*args):
        seen = inspect(*args)
        w.ledger._c.execute("update recovery_plans set approval=json_set(approval, '$.expires_at', ?) where id=?", ((w.now + timedelta(hours=9)).isoformat(), n))
        w.now += timedelta(hours=3)
        assert w.engine().apply(n)["status"] == L.DONE
        return seen
    first.inspect = suspended
    assert refused(first.apply, n) == "worker_replaced_after_a_write" and len(w.hubspot.writes) == 1


def test_a_refusal_speaks_only_of_this_command(w):
    w.ran()
    n = w.approved()["id"]
    w.engine().apply(n)
    w.now += timedelta(days=100)
    w.ledger.purge(90)
    with pytest.raises(Refused) as e:
        w.engine().apply(n)
    assert e.value.fix.startswith("This command wrote nothing") and "Nothing was written" not in str(e.value)


@pytest.mark.parametrize("ends", ["1" * 25, 10 ** 30, None, "soon"])
def test_an_approval_time_out_of_range_blocks_neither_the_batch_nor_planning(b, ends):
    b.batch(3, wrote=[])
    batch = b.approved_batch()
    broken = batch["plans"][0]
    approval = {**b.ledger.plan(broken)["approval"], "expires_at": ends}
    b.ledger._c.execute("update recovery_plans set approval=? where id=?", (json.dumps(approval), broken))
    assert [x["status"] for x in b.batches().apply(batch["id"])["rows"]].count(L.DONE) == 2
    b.edit("max_attempts: 2", "max_attempts: 1")
    assert service(b).plan(b.policy, "7001", BY).id
