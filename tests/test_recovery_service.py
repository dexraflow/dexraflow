"""What a caller other than the command line needs from the recovery engine: an API or a worker."""
import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from batch_world import BatchWorld
from recovery_world import POSTGRES, World, sqlite_only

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


# ---------------------------------------------------------------- planning without being asked
def command(w, *words):
    said = []
    a = main_cli._parser().parse_args(["recovery", *words])
    return cli.run(a, out=said.append, engine=w.engine(writes=a.action == "apply" and not a.dry_run)), "\n".join(said)


def found(w, by="watcher"):
    s = service(w)
    return s.propose_found(w.policy, s.detect(w.policy), by)


def test_what_is_detected_gets_one_plan_and_nothing_is_approved_or_written(w):
    w.ran()
    assert [(x.id, x.new) for x in found(w)] == [("RP-1001", True)]
    w.now += timedelta(minutes=5)
    assert [(x.id, x.new) for x in found(w)] == [("RP-1001", False)]
    assert w.ledger.plan(1001)["status"] == L.WAITING and w.ledger.people(1001) == {"planned": "watcher"}
    assert not (w.hubspot.writes or w.slack.writes or w.lemlist.writes)


@pytest.mark.parametrize("decide", ["reject", "cancel", "approve"])
def test_what_a_person_decided_is_not_proposed_again_by_itself(w, decide):
    w.ran()
    p = found(w)[0]
    s = service(w)
    s.approve(p.id, BY, p.plan["digest"][:12]) if decide == "approve" else s.close(p.id, BY, cancel=decide == "cancel")
    before = w.ledger.plan(1001)["status"]
    w.edit("max_attempts: 2", "max_attempts: 1")              # also not when the plan would look different now
    assert found(w) == [] and w.ledger.plan(1001)["status"] == before and len(w.ledger.plans()) == 1
    if decide != "approve":                                     # who asks for a plan gets one
        assert service(w).plan(w.policy, "7001").id == "RP-1002"


def test_a_plan_nobody_looked_at_in_time_is_proposed_again(w):
    w.ran()
    found(w)
    w.now += timedelta(hours=22)
    w.ledger._c.execute("update recovery_plans set created_at=?", ((w.now - timedelta(hours=25)).isoformat(),))
    assert [(x.id, x.new) for x in found(w)] == [("RP-1002", True)] and w.ledger.plan(1001)["status"] == L.INVALIDATED


def test_a_batch_of_which_one_lead_was_decided_is_left_to_the_person(b):
    b.batch(3, wrote=[])
    p = found(b)[0]
    assert p.id == "RB-1" and len(p.batch["plans"]) == 3
    service(b).close(f"RP-{p.batch['plans'][1]}", BY, "not this one")
    assert found(b) == [] and len(b.ledger.plans()) == 3 and len(b.ledger.batches()) == 1


def test_a_fixed_execution_gets_no_plan(w):
    w.ran()
    n = w.approved()["id"]
    w.engine().apply(n)
    assert found(w) == [] and len(w.ledger.plans()) == 1


def test_detect_plan_on_the_command_line(w, monkeypatch):
    w.ran()
    sent = []

    class Channel:
        def send(self, text, card=None, to=None):
            sent.append(text)
            return True
    monkeypatch.setattr("dexraflow.notify.get_notifier", Channel)
    words = ("detect", "--policy", str(w.path), "--plan", "--notify")
    code, text = command(w, *words)
    assert code == 5 and "RP-1001 proposes a correction for 1 lead of execution 7001" in text and "Every plan needs an approval" in text
    code, text = command(w, *words, "--json")
    assert json.loads(text)["planned"] == [{"execution": "7001", "id": "RP-1001", "new": False, "held": []}]
    waiting = [x for x in sent if "RP-1001" in x]
    assert len(waiting) == 1 and "87" not in waiting[0] and "example.com" not in waiting[0]
    command(w, "reject", "RP-1001")
    assert "No plan was made" in command(w, *words)[1] and len(w.ledger.plans()) == 1 and not w.hubspot.writes


def test_detect_without_plan_proposes_nothing(w):
    w.ran()
    assert "planned" not in json.loads(command(w, "detect", "--policy", str(w.path), "--json")[1]) and w.ledger.plans() == []


def test_a_round_that_cannot_plan_does_not_end_the_watching(w, monkeypatch):
    w.ran()
    waits, real = [], RecoveryService.propose_found

    def sleep(s):
        waits.append(s)
        if len(waits) == 3:
            raise KeyboardInterrupt

    def once_down(self, *a):
        if len(waits) == 1:
            raise errors.DexraflowError("DX502", "the ledger is busy")
        return real(self, *a)
    monkeypatch.setattr("dexraflow.recovery.cli.time.sleep", sleep)
    monkeypatch.setattr(RecoveryService, "propose_found", once_down)
    with pytest.raises(KeyboardInterrupt):
        command(w, "detect", "--policy", str(w.path), "--plan", "--every", "5")
    assert waits == [300] * 3 and [p["id"] for p in w.ledger.plans()] == [1001]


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
    p = found(b)[0]
    return p.plan if p.plan else b.ledger.plan(p.batch["plans"][0])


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


# ---- planning by itself gives way to people
@pytest.fixture(params=["hubspot", "slack", "lemlist"])
def outage(request, tmp_path):
    """(world, the service that stops answering, the read that fails)"""
    if request.param == "hubspot":
        b = BatchWorld(tmp_path)
        b.batch(1, wrote=[])
        return b, b.hubspot, "/associations/tasks"
    if request.param == "slack":
        x = World(tmp_path, "slack-message.yaml")
        slack_tests.ran(x)
        return x, x.slack, "conversations.history"
    x = World(tmp_path, "lemlist-enrollment.yaml")
    lemlist_tests.ran(x)
    return x, x.lemlist, "/leads"


def test_a_short_outage_of_one_read_does_not_replace_the_complete_plan(outage):
    x, sim, path = outage
    whole = one(x)
    assert len(whole["body"]["actions"]) > 1
    method = next(m for m, p in sim.calls if path in p)
    sim.faults.append(Fault(method, path, 503, times=99))
    x.now += timedelta(minutes=5)
    s = service(x)
    d = s.detect(x.policy)
    assert s.propose_found(x.policy, d, "watcher") == [] and d.left == [("7001", "unsettled")]
    assert x.ledger.plan(whole["id"])["status"] == L.WAITING and len(x.ledger.plans()) == 1
    sim.faults.clear()
    x.now += timedelta(minutes=5)
    assert one(x)["id"] == whole["id"]


def test_a_key_that_stays_wrong_for_one_tool_does_not_stop_the_planning_for_the_others(tmp_path):
    x = World(tmp_path, "slack-message.yaml")
    slack_tests.ran(x)
    x.slack.faults.append(Fault("GET", "conversations.history", {"ok": False, "error": "missing_scope"}, times=99))
    x.now -= timedelta(minutes=5)
    assert found(x) == []                                       # perhaps it works again soon
    x.now += timedelta(minutes=5)
    assert [a["kind"] for a in one(x)["body"]["actions"]] == ["update_contact_properties"]


def test_a_new_message_about_the_lead_makes_a_new_plan_because_the_old_one_could_not_be_applied(tmp_path):
    x = World(tmp_path, "slack-message.yaml")
    slack_tests.ran(x)
    assert found(x)[0].id == "RP-1001"
    x.slack.add(slack_tests.CHANNEL, "Has anyone called ada@example.com?", x.now)
    x.now += timedelta(minutes=5)
    assert [(p.id, p.new) for p in found(x)] == [("RP-1002", True)]


def test_an_approval_that_ran_out_or_was_overtaken_still_is_a_decision(w):
    w.ran()
    p = found(w)[0]
    s = service(w)
    s.approve(p.id, BY, p.plan["digest"][:12])
    w.now += timedelta(hours=3)
    assert refused(w.engine().apply, 1001) == "approval_expired"
    d = s.detect(w.policy)
    assert s.propose_found(w.policy, d, "watcher") == [] and d.left == [("7001", "decided")]


def test_a_rejected_correction_stays_rejected_when_the_policy_gets_another_name(w):
    w.ran()
    s = service(w)
    s.close(found(w)[0].id, BY, "never")
    name = w.policy.name
    w.edit(f"policy: {name}", f"policy: {name}_2")
    assert found(w) == [] and len(w.ledger.plans()) == 1
    w.now += timedelta(days=100)
    w.ledger.purge(90)                                          # what is left of the plan is enough
    assert w.ledger.decisions("lead_qualification").about([("another key", w.ledger.plan(1001)["body"]["actions"][0]["kind"], "Update qualification", "")], {"7001"})


def test_the_same_change_in_other_words_does_not_replace_the_waiting_plan(w):
    w.ran()
    s = service(w)
    p = s.propose_found(w.policy, d := s.detect(w.policy), "watcher")[0]
    w.now += timedelta(minutes=5)
    d = s.detect(w.policy)
    for f in d.results[0].findings:
        f.reason += ", said in other words"
    assert [(x.id, x.new) for x in s.propose_found(w.policy, d, "watcher")] == [(p.id, False)]


def test_a_decision_or_a_plan_made_since_the_look_wins(w):
    w.ran()
    s = service(w)
    d = s.detect(w.policy)
    w.now += timedelta(seconds=5)
    w.edit("max_attempts: 2", "max_attempts: 1")
    asked = service(w).plan(w.policy, "7001", by=BY)            # a person, with the policy as it is now
    w.edit("max_attempts: 1", "max_attempts: 2")
    assert s.propose_found(w.policy, d, "watcher") == [] and d.left == [("7001", "in_use")] and w.ledger.plan(asked.plan["id"])["status"] == L.WAITING


def test_a_decision_in_the_middle_of_planning_is_not_undone(w, monkeypatch):
    w.ran()
    s = service(w)
    p = found(w)[0]
    w.edit("max_attempts: 2", "max_attempts: 1")
    d, real = s.detect(w.policy), RecoveryService._propose

    def slow(self, *a):
        w.engine(writes=False).reject(p.plan["id"], BY, "no")
        return real(self, *a)
    monkeypatch.setattr(RecoveryService, "_propose", slow)
    assert s.propose_found(w.policy, d, "watcher") == [] and d.left == [("7001", "in_use")] and len(w.ledger.plans()) == 1


class Channel:
    def __init__(self, monkeypatch, *answers):
        self.sent, self.answers = [], list(answers)
        monkeypatch.setattr("dexraflow.notify.get_notifier", lambda: self)

    def send(self, text, card=None, to=None):
        self.sent.append(text)
        return self.answers.pop(0) if self.answers else True


def test_a_message_that_could_not_be_sent_is_sent_at_the_next_look_and_then_never_again(w, monkeypatch, capsys):
    w.ran()
    channel = Channel(monkeypatch, False)
    words = ("detect", "--policy", str(w.path), "--plan", "--notify")
    command(w, *words)
    assert "The next look tries again" in capsys.readouterr().err
    command(w, *words)
    command(w, *words)
    assert len([x for x in channel.sent if "RP-1001" in x]) == 2


def test_what_was_left_to_a_person_is_named(w):
    w.ran()
    command(w, "detect", "--policy", str(w.path), "--plan")
    command(w, "reject", "RP-1001")
    said = command(w, "detect", "--policy", str(w.path), "--plan")[1]
    assert "Execution 7001 got no plan: a person decided about it before" in said and "recovery plan --execution-id 7001" in said
    out = json.loads(command(w, "detect", "--policy", str(w.path), "--plan", "--json")[1])
    assert out["planned"] == [] and out["left"] == [{"execution": "7001", "reason": "decided"}]


def test_watching_reads_the_policy_again_and_survives_a_half_saved_one(w, monkeypatch, capsys):
    w.ran()
    good, rounds = w.path.read_text(encoding="utf-8"), []

    def between(s):
        rounds.append(s)
        w.path.write_text({1: good.replace("max_attempts: 2", "max_attempts: 1"), 2: "policy: ["}.get(len(rounds), good), encoding="utf-8")
        if len(rounds) == 4:
            raise KeyboardInterrupt
    monkeypatch.setattr("dexraflow.recovery.cli.time.sleep", between)
    with pytest.raises(KeyboardInterrupt):
        command(w, "detect", "--policy", str(w.path), "--plan", "--every", "5")
    assert "This round failed" in capsys.readouterr().err
    assert [p["id"] for p in w.ledger.plans()] == [1003, 1002, 1001]
    newest = w.ledger.plan(1003)
    assert w.engine(writes=False).approve(1003, BY, newest["digest"][:12])["status"] == L.APPROVED


def test_a_message_says_which_plan_it_replaces(w, monkeypatch):
    w.ran()
    channel = Channel(monkeypatch)
    words = ("detect", "--policy", str(w.path), "--plan", "--notify")
    command(w, *words)
    w.edit("max_attempts: 2", "max_attempts: 1")
    command(w, *words)
    assert "It replaces RP-1001" in channel.sent[-1] and "RP-1002" in channel.sent[-1]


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


def test_after_a_retry_in_n8n_that_failed_too_the_waiting_plan_is_replaced(w):
    w.ran()
    assert found(w)[0].id == "RP-1001"
    w.now += timedelta(minutes=5)
    w.ran("7002", started=w.now, retryOf="7001")
    w.now += timedelta(minutes=5)
    p = found(w)[0]
    assert (p.id, p.new) == ("RP-1002", True)
    service(w).approve(p.id, BY, p.plan["digest"][:12])
    assert w.engine().apply(1002)["status"] == L.DONE


def test_a_policy_that_moved_gets_a_plan_that_can_be_approved(w):
    w.ran()
    found(w)
    w.path = w.path.rename(w.path.with_name("moved.yaml"))
    p = found(w)[0]
    assert p.id == "RP-1002" and service(w).approve(p.id, BY, p.plan["digest"][:12])


def test_when_the_owners_cannot_be_read_the_complete_plan_stays(full):
    whole = one(full)
    full.hubspot.faults.append(Fault("GET", "/crm/v3/owners", 503, times=99))
    s = service(full)
    d = s.detect(full.policy)
    assert s.propose_found(full.policy, d, "watcher") == [] and full.ledger.plan(whole["id"])["status"] == L.WAITING


def test_when_no_plan_waits_what_can_be_read_is_proposed_after_an_hour(full):
    full.hubspot.faults.append(Fault("GET", "/associations/tasks", 503, times=99))
    full.now -= timedelta(minutes=5)
    assert found(full) == []
    full.now += timedelta(minutes=5)
    plan = one(full)
    assert "create_follow_up_task" not in [a["kind"] for a in plan["body"]["actions"]] and plan["body"]["remaining"]


def test_what_was_decided_is_found_fast_for_many_leads_and_an_unusable_ledger_is_an_ordinary_error(w):
    many = [(f"key {n}", "create_follow_up_task", "Create task", f"lead {n}") for n in range(2000)]
    assert not w.ledger.decisions("lead_qualification").about(many, {"7001"})
    if POSTGRES:
        w.ledger._c.close()
        w.ledger._c._dsn = "host=/nowhere"
    else:
        w.ledger._c.execute("drop table recovery_plans")
    with pytest.raises(errors.DexraflowError):
        w.ledger.decisions("lead_qualification")


def test_a_waiting_plan_is_told_also_when_another_lead_was_decided(b, monkeypatch):
    b.batch(3, wrote=[])
    channel = Channel(monkeypatch, False)
    words = ("detect", "--policy", str(b.path), "--plan", "--notify")
    command(b, *words)
    service(b).close("RP-1002", BY, "not this one")
    for _ in range(2):
        command(b, *words)
    assert len([x for x in channel.sent if "RB-1" in x]) == 2


def test_two_watchers_send_one_message(w):
    w.ran()
    p = found(w)[0]
    s, sent = service(w), []

    def send():
        assert service(w).tell(p, lambda: sent.append("second") or True) is None
        sent.append("first")
        return True
    assert s.tell(p, send) is True and s.tell(p, send) is None and sent == ["first"]


def test_a_message_that_was_cut_off_is_sent_again_later(w):
    w.ran()
    p = found(w)[0]
    w.ledger.start_telling([1001])
    assert service(w).tell(p, lambda: True) is None
    w.now += timedelta(minutes=11)
    assert service(w).tell(p, lambda: True) is True


def test_a_busy_ledger_while_telling_does_not_end_the_watching(w, monkeypatch, capsys):
    w.ran()
    Channel(monkeypatch)

    def busy(self, plans):
        raise errors.DexraflowError("DX502", "the ledger is busy")
    monkeypatch.setattr(type(w.ledger), "start_telling", busy)
    assert command(w, "detect", "--policy", str(w.path), "--plan", "--notify")[0] == 5 and "The next look tries again" in capsys.readouterr().err


def test_a_batch_of_plans_that_were_all_told_about_makes_no_second_message(b):
    b.batch(3, wrote=[])
    s, p = service(b), found(b)[0]
    assert s.tell(p, lambda: True) is True
    fewer = b.ledger.add_batch({**p.batch, "plans": p.batch["plans"][1:]})[0]         # one lead was fixed by hand
    assert fewer["id"] == 2 and s.tell(Planned([], batch=fewer), lambda: True) is None


def test_a_plan_made_while_the_clock_was_ahead_does_not_block_a_new_one(w):
    w.ran()
    w.now += timedelta(hours=3)
    found(w)
    w.now -= timedelta(hours=3)
    w.edit("max_attempts: 2", "max_attempts: 1")
    assert found(w)[0].id == "RP-1002"


def test_a_decision_holds_for_a_later_retry_also_after_the_policy_was_renamed(w):
    w.ran()
    for eid, before in (("7002", "7001"), ("7003", "7002"), ("7004", "7003")):
        w.now += timedelta(minutes=5)
        w.ran(eid, started=w.now, retryOf=before)
        if eid == "7002":
            service(w).close(found(w)[0].id, BY, "never")
    w.edit(f"policy: {w.policy.name}", f"policy: {w.policy.name}_2")
    assert found(w) == [] and len(w.ledger.plans()) == 1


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


@sqlite_only
def test_a_worker_that_wakes_up_before_its_first_write_says_that_another_one_wrote(w):
    w.ran()
    n = w.approved()["id"]
    first, inspect = w.engine(), None
    inspect = first.inspect

    def suspended(*args):
        seen = inspect(*args)
        w.ledger._c.execute("update recovery_plans set approval=? where id=?", (json.dumps({**w.ledger.plan(n)["approval"], "expires_at": (w.now + timedelta(hours=9)).isoformat()}), n))
        w.now += timedelta(hours=3)
        assert w.engine().apply(n)["status"] == L.DONE
        return seen
    first.inspect = suspended
    assert refused(first.apply, n) == "worker_replaced_after_a_write" and len(w.hubspot.writes) == 1


@pytest.mark.parametrize("old, whole", [('{"id": "RP-1001"}', False), ('{"id": "RB-1", "batch": 1}', True)])
def test_a_message_noted_in_the_older_form_still_counts(w, b, old, whole):
    x = b if whole else w
    x.batch(3, wrote=[]) if whole else x.ran()
    p, s = found(x)[0], service(x)
    x.ledger.event(L.TOLD, None if whole else 1001, **json.loads(old))
    assert s.tell(p, lambda: pytest.fail("told twice")) is None


def test_a_failed_message_is_sent_later_also_when_no_look_lists_the_execution(w, monkeypatch):
    w.ran()
    channel = Channel(monkeypatch, False)
    words = ("detect", "--policy", str(w.path), "--plan", "--notify", "--lookback-hours", "1")
    w.now -= timedelta(minutes=30)
    command(w, *words)
    w.now += timedelta(hours=2)
    assert not service(w).detect(w.policy, lookback_hours=1).results
    command(w, *words)
    command(w, *words)
    assert len(channel.sent) == 2


@pytest.mark.parametrize("what", ["policy", "retry"])
def test_a_plan_that_can_no_longer_be_applied_is_replaced_also_while_a_part_cannot_be_read(full, what):
    one(full)
    full.hubspot.faults.append(Fault("GET", "/associations/tasks", 403, times=99))
    if what == "policy":
        full.edit("max_attempts: 2", "max_attempts: 1")
    else:
        full.now += timedelta(minutes=5)
        full.batch(1, eid="7002", wrote=[], started=full.now, retryOf="7001")
        full.now += timedelta(hours=2)
    s = service(full)
    plans = s.propose_found(full.policy, s.detect(full.policy), "watcher")
    assert [p.id for p in plans] == ["RP-1002"]
    s.approve("RP-1002", BY, plans[0].plan["digest"][:12])
    assert s.check(1002)[2] == ""


def test_without_slack_the_message_does_not_disturb_the_json(w, monkeypatch, capsys):
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    w.ran()
    a = main_cli._parser().parse_args(["recovery", "detect", "--policy", str(w.path), "--plan", "--notify", "--json"])
    cli.run(a, engine=w.engine(writes=False))
    streams = capsys.readouterr()
    assert json.loads(streams.out)["planned"] and "RP-1001" in streams.err


def test_two_copies_of_a_policy_do_not_take_turns_in_replacing_the_plan(w):
    w.ran()
    first, copy = w.path, w.path.with_name("copy.yaml")
    copy.write_text(first.read_text())
    ids = []
    for n in range(4):
        w.path = (first, copy)[n % 2]
        w.now += timedelta(minutes=5)
        ids += [p.id for p in found(w)]
    assert ids == ["RP-1001"] * 4


@pytest.mark.parametrize("hours, minutes, plans", [(24, 60, 0), (1, 60, 1), (1, 5, 0)])
def test_waiting_for_the_rest_ends_before_the_execution_leaves_the_list(full, hours, minutes, plans):
    full.hubspot.faults.append(Fault("GET", "/associations/tasks", 403, times=99))
    s = service(full)
    full.now = s.detect(full.policy).results[0].execution.started_at + timedelta(minutes=20)
    d = s.detect(full.policy, lookback_hours=hours)
    assert len(s.propose_found(full.policy, d, "watcher", timedelta(minutes=minutes))) == plans


def test_a_cut_off_message_from_a_clock_that_was_ahead_does_not_block(w):
    w.ran()
    p = found(w)[0]
    w.now += timedelta(hours=20)
    w.ledger.start_telling([1001])
    w.now -= timedelta(hours=20)
    assert service(w).tell(p, lambda: True) is True


def test_an_owner_list_without_results_is_no_answer(full):
    whole = one(full)
    full.hubspot.faults.append(Fault("GET", "/crm/v3/owners", {}, times=99))
    s = service(full)
    s.propose_found(full.policy, s.detect(full.policy), "watcher")
    assert full.ledger.plan(whole["id"])["status"] == L.WAITING and len(full.ledger.plans()) == 1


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
    s = service(b)
    assert s.propose_found(b.policy, s.detect(b.policy), "watcher") == []          # it was approved once, so a person decides
    assert s.plan(b.policy, "7001", BY).id
