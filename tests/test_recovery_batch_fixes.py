"""Regression tests for what the last review of the batches found."""
import argparse
import os
import sqlite3
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from batch_world import STEPS, BatchWorld, Flow, lead
from recovery_world import T0, sqlite_only

from dexraflow.errors import DexraflowError, mask
from dexraflow.recovery import cli, policy as policies
from dexraflow.recovery.ledger import Ledger
from dexraflow.recovery.model import COMPLETE, MESSAGE, OWNER, TASK, UNKNOWN, UPDATE
from dexraflow.recovery.n8n import EvidenceUnavailable
from dexraflow.testing.recovery_sim import Crash, Fault

NEW, UPD, OWN, TSK = STEPS
CH = "C0123456789"
FOUR = [lead(i) for i in range(1, 5)]
IDS = [{"id": str(1000 + i)} for i in range(1, 5)]
LIMITED = {"message": 'Slack error response: "ratelimited"', "httpCode": "429"}


@pytest.fixture
def w(tmp_path):
    return BatchWorld(tmp_path)


@pytest.fixture
def slack(tmp_path):
    w = BatchWorld(tmp_path, "slack-message.yaml")
    w.edit(f"step: {w.policy.message.step}", f"step: {TSK}")
    return w


def run(w, *args, ask=lambda q: "RB-1"):
    p, out = argparse.ArgumentParser(), []
    cli.add_arguments(p)
    a = p.parse_args([str(x) for x in args])
    return cli.run(a, out.append, ask, w.engine(a.action == "apply")), "\n".join(out)


def planned(w):
    return run(w, "plan", "--execution-id", "7001", "--policy", w.path)


def messages(w):
    return {r.execution.position: f for r in w.survey() for f in r.findings if f.kind == MESSAGE}


@pytest.mark.parametrize("recorded", [True, False])
def test_n8ns_message_about_one_lead_does_not_count_for_another_it_names(slack, recorded):
    w, text = slack, slack.policy.message.text
    e = w.batch(3, fails=(2,), at=TSK, goes_on=True, error=LIMITED)
    items = e["data"]["resultData"]["runData"][TSK][0]["data"]["main"][0]
    for i, more in ((1, "\nReferred by: lead2@example.com"), (3, "")):
        m = w.slack.add(CH, f"{text}\nlead{i}@example.com{more}", T0 + timedelta(seconds=6))
        items[i - 1]["json"] = {"ok": True, "channel": CH, "message_timestamp": m["ts"]} if recorded else {"ok": True}
    found = messages(w)
    assert (found[2].verification, found[2].recoverable, found[3].verification) == (UNKNOWN, False, COMPLETE)
    assert (found[1].verification == COMPLETE) is recorded
    assert "3 complete" not in planned(w)[1]


def test_the_own_message_of_a_lead_counts_once_when_another_names_it_too(slack):
    w, text = slack, slack.policy.message.text
    w.batch(2, fails=(), at=TSK, goes_on=True)
    w.slack.add(CH, f"{text}\nlead1@example.com\nReferred by: lead2@example.com", T0 + timedelta(seconds=6))
    w.slack.add(CH, f"{text}\nlead2@example.com", T0 + timedelta(seconds=6))
    assert messages(w)[2].verification == COMPLETE


def test_one_message_that_an_execute_once_step_sends_for_all_leads_tells_of_each(slack):
    w = slack
    e = w.batch(4, fails=(), goes_on=True)
    next(n for n in e["workflowData"]["nodes"] if n["name"] == TSK)["executeOnce"] = True
    e["data"]["resultData"]["runData"][TSK][0]["data"]["main"][0][1:] = []
    w.slack.add(CH, w.policy.message.text + "".join(f"\nlead{i}@example.com" for i in range(1, 5)), T0 + timedelta(seconds=6))
    assert [f.verification for f in messages(w).values()] == [COMPLETE] * 4


@pytest.mark.parametrize("name", ["Lead", "lead", "LEAD_"])
def test_no_included_value_can_stand_in_the_line_that_says_who_it_is_about(slack, name):
    slack.edit("include: {Score: source.qualification_score, Region: source.region}", f"include: {{{name}: source.region}}")
    with pytest.raises(policies.PolicyError) as e:
        policies.load(slack.path)
    assert any(x.field == f"outcome.message.include.{name}" for x in e.value.problems)


def test_a_purge_takes_the_reason_of_every_lead_without_a_plan(w):
    w.batch(leads=[lead(1), {"region": "emea"}, {"region": "emea"}, {"region": "emea"}], wrote=[], fails=(1,))
    w.proposed()
    assert sum("why" in x for x in w.ledger.batch(1)["others"]) == 3
    w.now += timedelta(days=100)
    w.ledger.purge(90)
    assert not any("why" in x for x in w.ledger.batch(1)["others"]) and not w.ledger.unclear() and w.ledger.purge(90) == 0


def test_leads_that_cannot_be_told_apart_are_in_the_report_until_they_can(w):
    w.batch(leads=[lead(1), lead(2), lead(2), lead(3, email="")], fails=(), goes_on=True)
    for _ in "ab":
        assert planned(w)[0] == 4
    said = run(w, "report")[1]
    assert said.count("execution 7001, lead") == 3 and "Leads not told apart     3" in run(w, "status")[1] and len(w.ledger.events_named("leads_unclear")) == 1
    w.batch(4, fails=(), goes_on=True)
    planned(w)
    assert "told apart" not in run(w, "report")[1]


@pytest.mark.parametrize("size", [2, 1])
def test_what_was_noted_before_the_limit_was_raised_does_not_stay_open(tmp_path, size):
    w = BatchWorld(tmp_path, size=size)
    w.batch(3, fails=(1,))
    assert planned(w)[0] == 4 and "contact unknown" in run(w, "report")[1]
    w.edit(f"max_batch_size: {size}", "max_batch_size: 50")
    w.batches().apply(w.approved_batch()["id"])
    assert planned(w)[0] == 0 and "contact unknown" not in run(w, "report")[1]


def test_apply_says_how_much_is_left_to_a_person_and_history_shows_all(w):
    w.batch(leads=[lead(1), lead(2, qualification_score=400), lead(3, email="")], fails=(1,))
    assert "1 of the plans can do only a part" in planned(w)[1]
    run(w, "approve", "RB-1")
    code, said = run(w, "apply", "RB-1")
    assert code == 0 and "Left to a person: something for 1 of the leads that were recovered and 1 lead without a plan" in said
    for _ in range(250):
        w.ledger.event("filler")
    assert "batch approved" in run(w, "history")[1]
    said = run(w, "history", "RB-1")[1]
    assert "batch approved" in said and "RP-1002" in said and "filler" not in said


def test_a_step_that_ran_once_for_all_leads_is_not_done_for_each(w):
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), *((s, "httpRequest") for s in STEPS), Assign_owner={"executeOnce": True})
    f.link("Webhook", "Split leads", "Score lead", *STEPS).ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Score lead", FOUR, "Split leads")
    f.ran(STEPS[0], IDS, "Score lead").ran(UPD, IDS, STEPS[0]).ran(OWN, IDS[:1], UPD).fails(TSK, OWN, 0).into(w)
    owners = [next(x for x in r.findings if x.kind == OWNER) for r in w.survey()]
    assert [(x.verification, x.recoverable) for x in owners] == [(UNKNOWN, False)] * 4 and "once for all leads" in owners[1].reason


# ---------------------------------------------------------------- a step the workflow never owed this lead
def http(*names):
    return [(n, "httpRequest") for n in names]


def offered(w, kind):
    """The leads (by place) for which this step would be written."""
    return [r.execution.position for r in w.survey() for f in r.findings if f.kind == kind and f.recoverable]


def applied(w):
    if w.proposed():
        w.batches().apply(w.approved_batch()["id"])


@pytest.mark.parametrize("beside", [TSK, OWN])
def test_a_branch_the_lead_never_took_is_not_done_for_it(w, beside):
    """Leads 1 and 2 take the way with the list, 3 and 4 the other one, where a step fails for lead 3."""
    f = Flow(("Webhook", "webhook"), ("Leads", "splitOut"), ("Region", "if"), ("Split leads", "set"), ("Score lead", "set"), ("Hot", "filter"), *http("Research", *STEPS))
    f.link("Webhook", "Leads", "Region", "Split leads", "Score lead", NEW, UPD).link("Region", "Research" if beside == TSK else OWN, output=1)
    f.ran("Webhook", [{}]).ran("Leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Region", FOUR[:2], "Leads")
    f.data["Region"][0]["data"]["main"].append([{"json": x, "pairedItem": {"item": i}} for i, x in enumerate(FOUR[2:], 2)])
    f.ran("Split leads", FOUR[:2], "Region").ran("Score lead", FOUR[:2], "Split leads").ran(NEW, IDS[:2], "Score lead").ran(UPD, IDS[:2], NEW)
    if beside == TSK:           # "Hot" lets only lead 1 through, on purpose
        f.link(UPD, OWN, "Hot", TSK).link("Research", TSK)
        f.ran(OWN, IDS[:2], UPD).ran("Hot", IDS[:1], OWN).ran(TSK, [{"id": "t1"}], "Hot").fails("Research", "Region", 0, output=1)
    else:
        f.link(UPD, TSK).ran(TSK, [{"id": "t1"}, {"id": "t2"}], UPD).fails(OWN, "Region", 0, output=1)
    f.into(w)
    w.write(1, FOUR[0], [UPD, TSK] + ([OWN] if beside == TSK else []))
    w.write(2, FOUR[1], [UPD] + ([OWN] if beside == TSK else [TSK]))
    assert offered(w, TASK if beside == TSK else OWNER) == []
    applied(w)
    assert (len(w.tasks_of("1002")), w.hubspot.value("1002", "hubspot_owner_id")) == ((0, "101") if beside == TSK else (1, None))


def test_one_notice_for_the_whole_import_is_not_made_for_each_lead(w):
    f = Flow(("Webhook", "webhook"), ("Leads", "splitOut"), ("Split leads", "set"), ("Score lead", "set"), ("Is new", "filter"), *http(*STEPS))
    f.link("Webhook", "Leads", "Split leads", "Score lead", NEW, UPD, OWN).link("Leads", "Is new", TSK).link("Webhook", TSK)
    f.ran("Webhook", [{}]).ran("Leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Split leads", FOUR, "Leads").ran("Score lead", FOUR, "Split leads")
    f.ran(NEW, IDS, "Score lead").fails(UPD, NEW, 0).into(w)
    assert offered(w, TASK) == [] and offered(w, UPDATE) == [1, 2, 3, 4]
    applied(w)
    assert not w.hubspot.tasks and w.hubspot.value("1004", "lead_score") == "54"


@pytest.mark.parametrize("ended", [True, False])
def test_a_loop_that_has_ended_owes_no_lead_a_round(w, ended):
    """In round 2 "Find deal" finds nothing, so n8n does not go back to the loop. Otherwise the loop itself failed in round 2."""
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), ("Loop", "splitInBatches"), *http("Find deal", *STEPS), Find_deal={"parameters": {"method": "GET"}})
    f.link("Webhook", "Split leads", "Score lead", NEW, "Loop").link("Loop", OWN, output=1).link(OWN, "Find deal", "Loop").link(NEW, UPD, TSK)
    f.ran("Webhook", [{}]).ran("Split leads", FOUR, "Webhook", pairs=[{"item": 0}] * 4).ran("Score lead", FOUR, "Split leads").ran(NEW, IDS, "Score lead")

    def of(i):
        return [{"item": i, "sourceOverwrite": {"previousNode": NEW}}]
    f.ran("Loop", IDS[:1], NEW, on=1, pairs=of(0)).ran(OWN, IDS[:1], "Loop", 0, 1).ran("Find deal", [{"deal": 1}], OWN).ran("Loop", IDS[1:2], "Find deal", on=1, pairs=of(1))
    if ended:
        f.ran(OWN, IDS[1:2], "Loop", 1, 1).ran("Find deal", [], OWN, 1).fails(UPD, NEW, 0)
    else:
        f.fails(OWN, "Loop", 0, 1, 1)
    f.into(w)
    for i in (1, 2) if ended else (1,):
        w.write(i, FOUR[i - 1], [OWN])
    assert offered(w, OWNER) == ([] if ended else [2, 3, 4])


# ---------------------------------------------------------------- approvals, limits and the ledger
def test_a_plan_is_the_same_in_every_process(tmp_path):
    """The order of a set changes with each process. In a plan it would withdraw every approval at the next `plan`."""
    code = """if True:
        import sys; sys.path[:0] = sys.argv[2:]
        from pathlib import Path
        from batch_world import BatchWorld
        w = BatchWorld(Path(sys.argv[1])); w.batch(3, goes_on=True); w.proposed()
        print([(p["digest"], p["body"]["succeeded"]) for p in w.engine().ledger.plans()])"""
    here, seen = Path(__file__).resolve().parent, set()
    for seed in range(4):
        env = {**os.environ, "PYTHONHASHSEED": str(seed)}
        r = subprocess.run([sys.executable, "-c", code, str(tmp_path), str(here), str(here.parent)], env=env, capture_output=True, text=True, check=True)
        (tmp_path / "ledger.db").unlink(missing_ok=True)
        seen.add(r.stdout)
    assert len(seen) == 1 and "Score lead" in seen.pop()


def test_a_limit_that_was_waited_out_does_not_stop_the_leads_that_follow(w):
    """HubSpot limits the first write once. Then a person gives that contact another owner, which is about that lead only."""
    w.batch(4, fails=(1, 2, 3, 4), wrote=(), at=UPD)
    batch = w.approved_batch()
    w.hubspot.faults.append(Fault("PATCH", "contacts", 429))
    many = w.batches()
    real = many.engine._verify

    def then_a_person(a, plan, *rest, **kw):
        out = real(a, plan, *rest, **kw)
        if plan["body"]["record"]["id"] == "1001" and a["kind"] == UPDATE:
            w.hubspot.change("1001", "hubspot_owner_id", "102", "CRM_UI")
        return out
    many.engine._verify = then_a_person
    r = many.apply(batch["id"])
    assert [x["status"] for x in r["rows"]] == ["failed", "recovered", "recovered", "recovered"] and not r["stopped"] and many.engine.refused == ""


@sqlite_only
def test_a_blocked_commit_leaves_the_ledger_usable(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db")
    ledger._c.execute("pragma busy_timeout=50")
    reader = sqlite3.connect(tmp_path / "ledger.db", isolation_level=None)
    reader.execute("begin")
    reader.execute("select count(*) from recovery_events").fetchone()
    with pytest.raises(DexraflowError) as e:
        ledger.event("one")
    assert e.value.code == "DX502" and "No change was made" not in str(e.value.fix)
    reader.execute("rollback")
    ledger.event("two")
    assert [x["event"] for x in ledger.events()] == ["two"]


@pytest.mark.parametrize("address", ["jos\u00e9@example.com", "jose\u0301.lopez@example.com", "\u7530\u4e2d@example.jp", "ada@ex\u00e4mple.de"])
def test_an_address_in_any_script_is_masked(address):
    said = mask(f"Contact {address} has an invalid value", emails=True)
    assert address.split("@")[0] not in said and "@" not in said and "invalid value" in said


def test_data_nested_too_deep_is_no_crash(w):
    """Python 3.10 and 3.11 cannot read about 1,000 levels."""
    w.batch(2, goes_on=True)
    real = w.n8n.request

    def request(*a, **kw):
        r = real(*a, **kw)
        r.json = lambda: (_ for _ in ()).throw(RecursionError())
        return r
    w.n8n.request = request
    with pytest.raises(EvidenceUnavailable, match="nested too deep"):
        w.survey()


@sqlite_only
def test_a_restarted_container_takes_over_the_claim_of_the_one_before(tmp_path, monkeypatch):
    """It has the same host name and process id. A live claim of this process still keeps others out."""
    from dexraflow.recovery import ledger as module
    ledger = Ledger(tmp_path / "ledger.db")
    held = ledger.claim("hubspot/1/contact/1001", 1001)
    held.__enter__()
    with pytest.raises(DexraflowError, match="Another process"), ledger.claim("hubspot/1/contact/1001", 1001):
        pass
    monkeypatch.setattr(module, "SELF", "another start of the program")
    with ledger.claim("hubspot/1/contact/1001", 1001):
        pass


def test_a_slow_approver_does_not_take_back_what_was_recovered_meanwhile(w):
    """A worker applies the plan as soon as it is approved, before the approver has gone on."""
    w.batch(2, fails=(1, 2), wrote=(), at=UPD)
    many, batch = w.batches(writes=False), w.proposed()
    move = many.engine.ledger.move

    def and_apply(plan_id, to, *a, **kw):
        done = move(plan_id, to, *a, **kw)
        if to == "approved":
            w.engine().apply(plan_id)
        return done
    many.engine.ledger.move = and_apply
    many.approve(batch["id"], "Sam Sample", many.code(batch)[0][:12])
    ops = w.engine().ledger.operations()
    assert ops and {o["recovery"] for o in ops if o["kind"] != "create_contact"} == {"RECOVERED"}


def test_a_message_that_never_left_does_not_wait_for_ever_for_what_a_person_changed(slack):
    """The worker dies right before it sends the message. Then a person changes the score, so the message would be held back."""
    w = slack

    def dies():
        raise Crash
    w.batch(2, fails=(1,), at=TSK, goes_on=True, error=LIMITED)
    batch = w.approved_batch()
    w.slack.faults.append(Fault("POST", "chat.postMessage", 500, then=dies))
    with pytest.raises(Crash):
        w.batches().apply(batch["id"])
    sent = len(w.slack.channels[CH])
    w.hubspot.change("1001", "lead_score", "7")
    w.now += timedelta(hours=1)
    many = w.batches()
    many.apply(batch["id"])
    assert [p["status"] for p in many.plans(batch)] == ["unresolved"] and len(w.slack.channels[CH]) == sent


@pytest.mark.parametrize("arrived, changed, ends", [(False, "owner", "unresolved"), (False, "email", "unresolved"), (True, "email", "recovered")])
def test_an_interrupted_task_does_not_wait_for_ever_for_what_a_person_changed(w, arrived, changed, ends):
    w.batch(2, fails=(1,), at=TSK, goes_on=True)
    batch, real = w.approved_batch(), w.hubspot.request

    def dies(method, url, **kw):
        if method == "POST" and url.endswith("/tasks"):
            if arrived:
                real(method, url, **kw)
            raise Crash
        return real(method, url, **kw)
    w.hubspot.request = dies
    with pytest.raises(Crash):
        w.batches().apply(batch["id"])
    w.hubspot.request = real
    if changed == "owner":
        w.hubspot.owner_ids = ("102",)
    else:
        w.hubspot.change("1001", "email", "other@example.com")
    w.now += timedelta(minutes=1)
    w.batches().apply(batch["id"])
    assert w.ledger.plan(1001)["status"] == ("recovered" if arrived else "applying")      # a lost one may still be on its way
    w.now += timedelta(hours=1)
    w.batches().apply(batch["id"])
    task = next(o for o in w.ledger.operations(TASK) if w.ledger.attempts(o["key"]))
    assert w.ledger.plan(1001)["status"] == ends and task["verification"] == UNKNOWN
    planned(w)
    assert len(w.tasks_of(1001)) == arrived and not any(p["status"] == "awaiting_approval" for p in w.ledger.plans())


def test_a_message_that_arrived_is_found_by_its_mark_after_a_person_changed_the_address(slack):
    w = slack
    w.batch(2, fails=(1,), at=TSK, goes_on=True, error=LIMITED)
    batch, real = w.approved_batch(), w.slack.request

    def dies(method, url, **kw):
        r = real(method, url, **kw)
        if url.endswith("chat.postMessage"):
            raise Crash
        return r
    w.slack.request = dies
    with pytest.raises(Crash):
        w.batches().apply(batch["id"])
    w.slack.request, sent = real, len(w.slack.channels[CH])
    w.hubspot.change("1001", "email", "other@example.com")
    w.now += timedelta(hours=1)
    w.batches().apply(batch["id"])
    assert w.ledger.plan(1001)["status"] == "recovered" and len(w.slack.channels[CH]) == sent


def test_an_update_that_cannot_be_checked_any_more_names_the_way_out(w):
    w.batch(2, fails=(1,), at=UPD, goes_on=True)
    batch, real = w.approved_batch(), w.hubspot.request

    def dies(method, url, **kw):
        if method == "PATCH":
            raise Crash
        return real(method, url, **kw)
    w.hubspot.request = dies
    with pytest.raises(Crash):
        w.batches().apply(batch["id"])
    w.hubspot.request = real
    w.hubspot.change("1001", "email", "other@example.com")
    w.now += timedelta(hours=1)
    code, said = run(w, "apply", "RB-1")
    assert code == 4 and "UNCERTAIN  RP-1001" in said and "dexraflow recovery cancel RP-1001" in said
    run(w, "cancel", "RP-1001", "--by", "Sam Sample")
    assert w.ledger.plan(1001)["status"] == "unresolved"


@sqlite_only
def test_a_ledger_that_cannot_be_read_after_a_write_does_not_hide_the_lead(w):
    """A VACUUM or a backup holds the file for itself alone, so that reads fail as well."""
    w.batch(2, fails=(1, 2), at=UPD, wrote=())
    w.approved_batch()
    w.ledger._c.execute("pragma busy_timeout=1")
    other, real, out = sqlite3.connect(w.ledger.path, isolation_level=None), w.hubspot.request, []

    def held(method, url, **kw):
        r = real(method, url, **kw)
        if method == "PATCH":
            other.execute("begin exclusive")
        return r
    w.hubspot.request = held
    p = argparse.ArgumentParser()
    cli.add_arguments(p)
    with pytest.raises(DexraflowError) as e:
        cli.run(p.parse_args(["apply", "RB-1"]), out.append, None, w.engine())
    assert e.value.code == "DX502" and "something may have been written" in e.value.fix
    assert "UNCERTAIN  RP-1001" in "\n".join(out)
    for read in (w.ledger.plans, w.ledger.operations, w.ledger.events, lambda: w.ledger.attempts("x"), lambda: w.ledger.holds((1001, "x"))):
        with pytest.raises(DexraflowError, match="not available"):
            read()
    other.execute("rollback")
    assert w.ledger.plan(1001)["status"] == "applying" and w.ledger.plan(1002)["status"] == "approved"


@sqlite_only
def test_a_disk_that_is_full_after_a_write_does_not_hide_the_lead(w):
    """SQLite ends a transaction by itself when the disk is full, so there is nothing to roll back."""
    w.batch(2, fails=(1, 2), at=UPD, wrote=())
    w.approved_batch()
    db, real, out = w.ledger._c, w.hubspot.request, []

    def full(method, url, **kw):
        r = real(method, url, **kw)
        if method == "PATCH":
            db.execute(f"pragma max_page_count={db.execute('pragma page_count').fetchone()[0]}")
            for size in (300, 30, 0):           # also the last bytes of a page: a short note would still fit there
                with pytest.raises(sqlite3.Error):
                    while True:
                        db.execute("insert into recovery_events (at, event, detail) values ('', 'fill', ?)", ("x" * size,))
        return r
    w.hubspot.request = full
    p = argparse.ArgumentParser()
    cli.add_arguments(p)
    with pytest.raises(DexraflowError, match="disk is full") as e:
        cli.run(p.parse_args(["apply", "RB-1"]), out.append, None, w.engine())
    assert e.value.code == "DX502" and "something may have been written" in e.value.fix
    assert "UNCERTAIN  RP-1001" in "\n".join(out)
    assert w.ledger.plan(1001)["status"] == "applying" and w.ledger.plan(1002)["status"] == "approved"


@pytest.mark.parametrize("change, why", [
    (lambda w: w.hubspot.contacts.pop("1001"), "not known: HubSpot has no such contact"),
    (lambda w: w.hubspot.change("1001", "email", "other@example.com"), "not known: the contact that n8n's record leads to has another email"),
    (lambda w: w.slack.add("C0123456789", w.slack.channels["C0123456789"][0]["text"].split("\nSent by")[0]), "please look there: the channel has 2")])
@pytest.mark.parametrize("target", ["RB-1", "RP-1001"])
def test_what_is_left_to_look_at_after_an_interruption_is_said(slack, target, change, why):
    w = slack
    w.batch(2, fails=(1, 2), at=TSK, goes_on=True, error=LIMITED, wrote=())
    batch, real = w.approved_batch(), w.slack.request

    def dies(method, url, **kw):
        r = real(method, url, **kw)
        if url.endswith("chat.postMessage"):
            raise Crash
        return r
    w.slack.request = dies
    with pytest.raises(Crash):
        w.batches().apply(batch["id"])
    w.slack.request = real
    w.now += timedelta(minutes=10)
    change(w)
    code, said = run(w, "apply", target)
    line = next(x for x in said.splitlines() if "RECOVERED" in x)
    assert code == 0 and why in line, said
    if "not known" in why:
        assert "verified in" not in said and why in run(w, "show", target)[1]
    assert len(w.slack.writes) == (2 if target == "RB-1" else 1)


def test_a_lead_that_was_not_finished_keeps_that_as_its_outcome(w):
    """The task was made, the contact is gone, and what came after it was not reached."""
    results = [{"label": "a", "outcome": "recovered", "why": "found in HubSpot after an interruption. How the contact stands now is not known: x", "wrote": False},
               {"label": "b", "outcome": "not_attempted", "why": "the earlier run stopped before this correction", "wrote": False}]
    w.batch(1, fails=(1,), at=UPD, wrote=())
    n = w.approved_batch()["plans"][0]
    engine, plan = w.engine(), w.ledger.plan(n)
    with w.ledger.claim(engine._record(plan), n) as token:
        assert w.ledger.move(n, "applying", ("approved",), held=(n, token))
        assert engine._settle({**plan, "body": {**plan["body"], "actions": []}}, results, token)["status"] == "failed"
    assert w.ledger.plan(n)["result"] == "the earlier run stopped before this correction"
