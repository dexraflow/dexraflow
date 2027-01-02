"""`only_when`: the team's own rule for a step that is done only for some leads, next to what n8n's record shows."""
import json
from datetime import timedelta

import pytest
from batch_world import BatchWorld, Flow, lead
from recovery_world import ERROR_503, T0, World
from test_recovery_batches import run

from dexraflow.recovery import ledger as L
from dexraflow.recovery import policy as policies
from dexraflow.recovery.batch import Batches
from dexraflow.recovery.cli import EXIT_FOUND, EXIT_UNSURE
from dexraflow.recovery.engine import RECORD_CHANGED, RecoveryEngine, Refused
from dexraflow.recovery.model import COMPLETE, ENROLL, INCOMPLETE, MESSAGE, NONE, NOT_DUE, OWNER, TASK, UNKNOWN, UPDATE, digest
from dexraflow.recovery.policy import PolicyError
from dexraflow.testing.recovery_sim import AFTER, Fault

KINDS = (UPDATE, OWNER, TASK, ENROLL, MESSAGE)
ADA = {"email": "ada@example.com", "tier": "hot", "score": 87, "region": "emea"}
STEP = "Do it"
HOT = "{decided_at: ['Hot?'], all: [{value: source.tier, is: hot}]}"
OUTCOME = {
    UPDATE: "step: Do it\n  only_when: RULE\n  required_fields: {lead_score: {expected_from: source.score, type: number}}",
    OWNER: 'owner: {step: Do it, only_when: RULE, expected_from: source.region, route_by: , routes: }',
    TASK: "task: {step: Do it, only_when: RULE, subject: Call this lead}",
    ENROLL: "enrollment: {destination: lemlist, step: Do it, only_when: RULE, campaign: cam_A1B2C3D4E5F6G7H8I, email: lead.email}",
    MESSAGE: "message: {destination: slack, step: Do it, only_when: RULE, channel: C0123456789, text: A hot lead, about: lead.email}",
}
OUTCOME[OWNER] = 'owner: {step: Do it, only_when: RULE, route_by: source.region, routes: {emea: "101"}}'
NODE = {UPDATE: "hubspot", OWNER: "hubspot", TASK: "httpRequest", ENROLL: "lemlist", MESSAGE: "slack"}
WRITES = {UPDATE: {"resource": "contact", "operation": "upsert"}, OWNER: {"resource": "contact", "operation": "upsert"}, TASK: {"method": "POST", "url": "https://api.hubapi.com/crm/v3/objects/tasks"},
          ENROLL: {"resource": "lead", "operation": "create"}, MESSAGE: {"resource": "message", "operation": "post"}}
POLICY = """policy: hot_leads
version: 1
mode: approval_required
workflow: {connector: n8n, id: lead_qualification, check_successful: true}
sources: {lead: Webhook, source: Score lead}
subject: {key: email, from: lead.email, correlation: lead.email}
outcome:
  destination: hubspot
  object: contact
  OUTCOME
recovery:
  allowed_actions: [ACTIONS]
  allowed_fields: [FIELDS]
  max_attempts: 2
  approval_expiry_minutes: 30
"""


def text_of(*kinds, rule=HOT):
    return POLICY.replace("OUTCOME", "\n  ".join(OUTCOME[k] for k in kinds)).replace("RULE", rule).replace("ACTIONS", ", ".join(kinds)).replace("FIELDS", "lead_score" if UPDATE in kinds else "")


def rule_of(*conditions, at='["Hot?"]'):
    return f"{{decided_at: {at}, all: [{', '.join(conditions)}]}}"


def write(w, kind, cid="555", email=ADA["email"]):
    """What n8n's own step did."""
    at = T0 + timedelta(seconds=5)
    if kind == UPDATE:
        w.hubspot.change(cid, "lead_score", "87", "INTEGRATION", at)
    if kind == OWNER:
        w.hubspot.change(cid, "hubspot_owner_id", "101", "INTEGRATION", at)
    if kind == TASK:
        w.hubspot.add_task(cid, "Call this lead", at=at)
    if kind == ENROLL:
        w.lemlist.add("cam_A1B2C3D4E5F6G7H8I", email)
    if kind == MESSAGE:
        w.slack.add("C0123456789", f"A hot lead\nLead: {email}", at)


def flow(kind, way, item=None, chooser="if"):
    """Webhook -> Score lead -> Enrich -> Hot? -> (Do it) -> Log. `way`: hot and cold are complete runs, early stops before Hot?, late at the step itself."""
    item = {**ADA, **(item or {})}
    f = Flow(("Webhook", "webhook"), ("Score lead", "set"), ("Enrich", "httpRequest"), ("Hot?", chooser), (STEP, NODE[kind]), ("Log", "noOp"),
             Enrich={"parameters": {"method": "POST", "url": "https://api.example.com/company"}}, Do_it={"parameters": WRITES[kind]})
    f.link("Webhook", "Score lead", "Enrich", "Hot?", STEP, "Log")
    if chooser == "if":
        f.link("Hot?", "Log", output=1)
    f.ran("Webhook", [item]).ran("Score lead", [item], "Webhook")
    if way == "early":
        return f.fails("Enrich", "Score lead", 0, error=ERROR_503["!error"])
    f.ran("Enrich", [{"id": "555"}], "Score lead")
    if way == "cold":
        f.ran("Hot?", [{"id": "555"}] if chooser == "if" else [], "Enrich", on=1 if chooser == "if" else 0)
        return f.ran("Log", [{}], "Hot?", output=1) if chooser == "if" else f
    f.ran("Hot?", [{"id": "555"}], "Enrich")
    return f.fails(STEP, "Hot?", 0, error=ERROR_503["!error"]) if way == "late" else f.ran(STEP, [{"id": "1"}], "Hot?").ran("Log", [{}], STEP)


def world(tmp_path, kind=MESSAGE, way="early", item=None, rule=HOT, done=None, **more):
    w = World(tmp_path)
    w.path.write_text(text_of(kind, rule=rule), encoding="utf-8")
    w.n8n.executions["7001"] = flow(kind, way, item, **more).raw(status="error" if way in ("early", "late") else "success")
    if way == "hot" if done is None else done:
        write(w, kind)
    return w


def seen(w, kind=MESSAGE):
    return next(f for f in w.look() if f.kind == kind)


def after_it(w, tier):
    """Enrich fails. Behind it a task for every lead, then Hot? and the step for hot leads only, and a step for everybody again."""
    item = {**ADA, "tier": tier}
    f = Flow(("Webhook", "webhook"), ("Score lead", "set"), ("Enrich", "httpRequest"), ("Add task", "httpRequest"), ("Hot?", "if"), (STEP, "hubspot"), ("Log", "slack"), Add_task={"parameters": {"method": "POST", "url": "https://api.hubapi.com/crm/v3/objects/tasks"}},
             Do_it={"parameters": {"resource": "contact", "operation": "upsert"}})
    f.link("Webhook", "Score lead", "Enrich", "Add task", "Hot?", STEP).link("Add task", "Log").ran("Webhook", [item]).ran("Score lead", [item], "Webhook").fails("Enrich", "Score lead", 0)
    w.n8n.executions["7001"] = f.raw()
    return w.n8n.executions["7001"]["data"]["resultData"]["runData"]["Score lead"][0]["data"]["main"][0][0]["json"]


def writes(w):
    return [*w.hubspot.writes, *w.lemlist.writes, *w.slack.writes]


def cli(w, action, *more):
    return run(w, action, "--policy", w.path, *(() if action == "detect" else ("--execution-id", "7001")), *more)


# ---------------------------------------------------------------- what it lets a team do
@pytest.mark.parametrize("kind", KINDS)
def test_a_step_that_was_due_is_recovered_although_the_step_that_decides_never_ran(tmp_path, kind):
    w = world(tmp_path, kind)
    f = seen(w, kind)
    assert (f.verification, f.recoverable) == (INCOMPLETE, True), f.reason
    plan = w.approved()
    a = plan["body"]["actions"][0]
    assert a["only_when"] == {"decided_at": ["Hot?"], "all": [{"value": "source.tier", "rule": "is hot", "saw": "hot"}]}
    assert any("the workflow failed before 'Hot?' could decide about this step" in x for x in a["evidence"])
    said = run(w, "show", f"RP-{plan['id']}")[1]
    assert "For this lead      only when source.tier is hot (here: \"hot\"). Decided in n8n at 'Hot?'." in said, said
    assert w.engine().apply(plan["id"])["status"] == L.DONE and len(writes(w)) == 1
    assert seen(w, kind).verification == COMPLETE


@pytest.mark.parametrize("kind", KINDS)
def test_without_the_rule_it_stays_with_a_person_and_the_words_to_add_are_named(tmp_path, kind):
    w = world(tmp_path, kind)
    w.edit(f"only_when: {HOT}, " if kind != UPDATE else f"  only_when: {HOT}\n", "")
    f = seen(w, kind)
    assert f.verification == UNKNOWN and "may have skipped this step on purpose: 'Hot?' comes before it" in f.reason and f.could_stop == ["Hot?"] and not f.only_when
    code, said = cli(w, "inspect")
    assert code == EXIT_UNSURE and 'with `only_when` and `decided_at: ["Hot?"]`' in said, said


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("way", ["cold", "early"])
def test_a_step_that_is_not_due_is_a_clear_answer_and_no_alarm(tmp_path, kind, way):
    w = world(tmp_path, kind, way, {"tier": "warm"})
    f = seen(w, kind)
    assert (f.verification, f.recoverable, f.human_required, f.failure_class, f.changes) == (NOT_DUE, False, False, "", [])
    assert f.reason == "the policy asks for this only when source.tier is hot, and it is not. The workflow did not do it either"
    code, said = cli(w, "inspect")
    assert "NOT DUE" in said and 'only when source.tier is hot (here: "warm")' in said
    assert code == (0 if way == "cold" else EXIT_UNSURE)         # the failed step that no rule covers is still said
    if way == "cold":
        code, said = cli(w, "detect")
        assert code == 0 and "1 execution looked at" in said and "0 not confirmed complete" in said
        code, said = cli(w, "plan")
        assert code == 0 and w.ledger.plans() == []
    assert not [x for x in w.hubspot.calls if "/crm/" in x[1]], "a lead that is left out may have no contact at all, so none is asked for"


@pytest.mark.parametrize("kind", KINDS)
def test_a_healthy_run_of_the_hot_way_is_complete(tmp_path, kind):
    w = world(tmp_path, kind, "hot")
    assert seen(w, kind).verification == COMPLETE and cli(w, "detect")[0] == 0
    w = world(tmp_path, kind, "hot", done=False)                  # n8n says it worked, and it is not there
    assert seen(w, kind).verification in (INCOMPLETE, UNKNOWN) and cli(w, "detect")[0] in (EXIT_FOUND, EXIT_UNSURE)


@pytest.mark.parametrize("kind", KINDS)
def test_ten_healthy_runs_of_both_ways_raise_no_alarm(tmp_path, kind):
    """Three hot leads and seven others, as in most workflows that tell sales about the hot ones only."""
    w = world(tmp_path, kind)
    w.n8n.executions.clear()
    for i in range(10):
        email, cid, hot = f"lead{i}@example.com", str(600 + i), i in (1, 4, 8)
        w.hubspot.add_contact(cid, T0 + timedelta(seconds=3), email=email)
        w.n8n.executions[str(7001 + i)] = flow(kind, "hot" if hot else "cold", {"email": email, "tier": "hot" if hot else ("warm", "cold")[i % 2]}).raw(eid=str(7001 + i), status="success")
        if hot:
            write(w, kind, cid, email)
    code, said = cli(w, "detect", "--plan")
    assert code == 0 and "10 executions looked at in the last 24 hours, 0 not confirmed complete" in said, said
    body = json.loads(run(w, "report", "--json")[1])
    assert body["still_open"] == [] and w.ledger.plans() == [] and not writes(w)
    assert json.loads(run(w, "status", "--json")[1])["verification"] == {COMPLETE: 3, NOT_DUE: 7}


# ---------------------------------------------------------------- the two rules do not agree
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("way", ["hot", "late"])
def test_the_rule_says_no_but_the_step_ran_or_failed(tmp_path, kind, way):
    w = world(tmp_path, kind, way, {"tier": "warm"})
    f = seen(w, kind)
    assert (f.verification, f.recoverable, f.human_required) == (UNKNOWN, False, True)
    assert "only when source.tier is hot, and it is not, but the workflow came to this step. So the rule of the policy and the one in n8n are not the same" in f.reason
    assert cli(w, "detect")[0] == EXIT_UNSURE and cli(w, "plan")[0] == EXIT_UNSURE and w.ledger.plans() == []


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("chooser", ["if", "filter", "code"])
def test_the_rule_says_yes_but_n8n_decided_no(tmp_path, kind, chooser):
    w = world(tmp_path, kind, "cold", chooser=chooser)
    f = seen(w, kind)
    assert (f.verification, f.recoverable, f.human_required) == (UNKNOWN, False, True)
    assert "by `only_when` in the policy it was due, but 'Hot?' ran and handed on nothing towards it. So the rule of the policy and the one in n8n are not the same" in f.reason
    assert cli(w, "plan")[0] == EXIT_UNSURE and w.ledger.plans() == []


def test_the_rule_says_no_and_n8n_was_already_past_what_decides(tmp_path):
    w = world(tmp_path, MESSAGE, "early", {"tier": "warm"})
    f = Flow(("Webhook", "webhook"), ("Score lead", "set"), ("Hot?", "if"), ("Look up", "code"), (STEP, "slack")).link("Webhook", "Score lead", "Hot?", "Look up", STEP)
    item = {**ADA, "tier": "warm"}
    f.ran("Webhook", [item]).ran("Score lead", [item], "Webhook").ran("Hot?", [item], "Score lead").fails("Look up", "Hot?", 0)
    w.n8n.executions["7001"] = f.raw()
    assert seen(w).verification == UNKNOWN and "no step that `only_when.decided_at` names kept the workflow from it" in seen(w).reason


def two_gates(tmp_path, item, way="late", late_score=False):
    """Hot? and Enough? both decide, with Look up between them. It fails, or `way` is the step that sends the lead away. `late_score`: the score is only there after Hot?."""
    source = "looked" if late_score else "source"
    w = world(tmp_path, rule=rule_of("{value: source.tier, is: hot}", f"{{value: {source}.score, at_least: 80}}", at='["Hot?", "Enough?"]'))
    w.edit("source: Score lead}", "source: Score lead, looked: Score again}")
    w.edit("check_successful: true}", "check_successful: true, accept_failures_of: [Look up]}")
    item = {**ADA, **item}
    first = ["Hot?", "Score again"] if late_score else ["Score again", "Hot?"]
    f = Flow(("Webhook", "webhook"), ("Score lead", "set"), ("Score again", "set"), ("Hot?", "if"), ("Look up", "httpRequest"), ("Enough?", "if"), (STEP, "slack"), ("Log", "noOp"), Do_it={"parameters": WRITES[MESSAGE]},
             Look_up={"parameters": {"method": "GET", "url": "https://api.example.com/x"}})
    f.link("Webhook", "Score lead", *first, "Look up", "Enough?", STEP, "Log").link("Hot?", "Log", output=1).link("Enough?", "Log", output=1).ran("Webhook", [item]).ran("Score lead", [item], "Webhook")
    before = "Score lead"
    for n in first:
        f.ran(n, [item], before, on=int(n == way))
        if n == way:
            w.n8n.executions["7001"] = f.ran("Log", [{}], n, output=1).raw(status="success")
            return w
        before = n
    if way == "late":
        f.fails("Look up", before, 0, error=ERROR_503["!error"])
    else:
        f.ran("Look up", [{}], before).ran("Enough?", [{}], "Look up", on=1).ran("Log", [{}], "Enough?", output=1)
    w.n8n.executions["7001"] = f.raw(status="error" if way == "late" else "success")
    return w


@pytest.mark.parametrize("item", [{"tier": "warm", "score": 90}, {"tier": "hot", "score": 50}])
def test_the_rule_says_no_but_one_of_two_steps_that_decide_let_the_lead_go_on(tmp_path, item):
    """The rule in n8n may be another one. Which step asks for what is not in the policy, so neither is "not due"."""
    w = two_gates(tmp_path, item)
    f = seen(w)
    assert (f.verification, f.recoverable, f.human_required) == (UNKNOWN, False, True), f.reason
    assert "'Hot?' had this value and let the lead go on, and the workflow failed before 'Enough?' could decide" in f.reason
    assert cli(w, "detect")[0] == cli(w, "plan")[0] == EXIT_UNSURE and w.ledger.plans() == []


@pytest.mark.parametrize("item, way, late_score", [({"tier": "warm", "score": 90}, "Hot?", False), ({"tier": "hot", "score": 50}, "Enough?", False), ({"tier": "hot", "score": 50}, "late", True)])
def test_it_stays_not_due_when_one_of_them_said_no_or_the_first_could_not_know(tmp_path, item, way, late_score):
    w = two_gates(tmp_path, item, way, late_score)
    assert seen(w).verification == NOT_DUE and cli(w, "detect")[0] == 0, seen(w).reason


@pytest.mark.parametrize("looked, status, done", [("sent away", "success", True), ("sent away", "error", False), ("went on", "success", False)])
def test_a_run_that_ended_well_before_the_second_of_two_steps_is_not_due(tmp_path, looked, status, done):
    """A third step between them, which decided_at does not name, sent the lead away. Nothing failed before Enough?, so nothing is in doubt. When something did fail on the way, it stays not known."""
    w = two_gates(tmp_path, {"tier": "hot", "score": 50})
    e = w.n8n.executions["7001"]
    runs = e["data"]["resultData"]["runData"]
    if looked == "sent away":
        runs["Look up"][0].pop("error")
        runs["Look up"][0].update(executionStatus="success", data={"main": [[]]})
    e.update(status=status, finished=status == "success")
    f = seen(w)
    assert (f.verification, cli(w, "detect")[0]) == ((NOT_DUE, 0) if done else (UNKNOWN, EXIT_UNSURE)), f.reason


ANSWER = {"statusCode": 503, "statusMessage": "Service Unavailable"}


@pytest.mark.parametrize("looked, item, done", [
    ("over its error output", {"email": "ada@example.com", "error": "503"}, False), ("over its error output", {"email": "ada@example.com"}, False),
    ("as if nothing happened", {"error": "503"}, False), ("well", {"ok": 1}, True), ("well", ANSWER, True)])
def test_a_failure_that_n8n_calls_a_success_keeps_it_not_known_until_the_second_step_decided(tmp_path, looked, item, done):
    """Found? between the two sends the lead away, perhaps only because Look up failed. An item on the output for errors does not always hold the error.
    A step that is told never to fail answers as one that worked, and n8n's record does not tell them apart."""
    w = two_gates(tmp_path, {"tier": "hot", "score": 50})
    back = looked == "over its error output"
    lead = {**ADA, "tier": "hot", "score": 50}
    f = Flow(("Webhook", "webhook"), ("Score lead", "set"), ("Hot?", "if"), ("Look up", "httpRequest"), ("Found?", "if"), ("Enough?", "if"), (STEP, "slack"), ("Log", "noOp"), Do_it={"parameters": WRITES[MESSAGE]},
             Look_up={"parameters": {"method": "GET", "url": "https://api.example.com/x"}, "onError": "continueErrorOutput" if back else "continueRegularOutput"})
    f.link("Webhook", "Score lead", "Hot?", "Look up", "Found?", "Enough?", STEP).link("Found?", "Log", output=1)
    f.ran("Webhook", [lead]).ran("Score lead", [lead], "Webhook").ran("Hot?", [lead], "Score lead")
    if back:
        f.link("Look up", "Log", output=1).ran("Look up", [item], "Hot?", on=1).ran("Log", [item], "Look up", output=1)
    else:
        f.ran("Look up", [item], "Hot?").ran("Found?", [item], "Look up", on=1).ran("Log", [item], "Found?", output=1)
    w.n8n.executions["7001"] = f.raw(status="success")
    w.edit("looked: Score again", "looked: Score lead")
    x = seen(w)
    assert (x.verification, cli(w, "detect")[0]) == ((NOT_DUE, 0) if done else (UNKNOWN, EXIT_UNSURE)), x.reason
    assert done or "'Look up' failed, or may have failed, before 'Enough?' could decide" in x.reason


@pytest.mark.parametrize("again", [False, True])
def test_a_failure_that_leads_to_no_step_that_decides_changes_nothing(tmp_path, again):
    """Found? sent the lead away, and only then the last note failed. `again`: the note leads back to where it is decided, so it can have mattered."""
    w = two_gates(tmp_path, {"tier": "hot", "score": 50})
    w.edit("[Look up]", "[Log]")
    lead = {**ADA, "tier": "hot", "score": 50}
    f = Flow(("Webhook", "webhook"), ("Score lead", "set"), ("Hot?", "if"), ("Found?", "if"), ("Enough?", "if"), (STEP, "slack"), ("Log", "httpRequest"), Do_it={"parameters": WRITES[MESSAGE]},
             Log={"parameters": {"method": "GET", "url": "https://api.example.com/x"}, "onError": "continueRegularOutput"})
    f.link("Webhook", "Score lead", "Hot?", "Found?", "Enough?", STEP, "Log").link("Found?", "Log", output=1)
    if again:
        f.link("Log", "Enough?")
    f.ran("Webhook", [lead]).ran("Score lead", [lead], "Webhook").ran("Hot?", [lead], "Score lead").ran("Found?", [lead], "Hot?", on=1).ran("Log", [{"error": "down"}], "Found?", output=1)
    w.n8n.executions["7001"] = f.raw(status="success")
    x = seen(w)
    assert x.verification == (UNKNOWN if again else NOT_DUE), x.reason
    assert again or cli(w, "detect")[0] == 0


def test_in_a_batch_only_the_lead_that_left_over_the_error_output_is_not_known(tmp_path):
    """Look up sent the second of three leads over its output for errors, without the error in the item. The third one has no high score either, and was asked by Enough?."""
    w = BatchWorld(tmp_path)
    text = text_of(MESSAGE, rule=rule_of("{value: source.tier, is: hot}", "{value: source.score, at_least: 80}", at='["Hot?", "Enough?"]')).replace("lead: Webhook", "lead: Split leads")
    w.path.write_text(text.replace("max_attempts: 2", "max_attempts: 2\n  max_batch_size: 50"), encoding="utf-8")
    leads = [lead(n, tier="hot", score=90 if n == 1 else 50) for n in (1, 2, 3)]
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Score lead", "set"), ("Hot?", "if"), ("Look up", "httpRequest"), ("Enough?", "if"), (STEP, "slack"), ("Log", "noOp"),
             Do_it={"parameters": WRITES[MESSAGE]}, Look_up={"parameters": {"method": "GET", "url": "https://api.example.com/x"}, "onError": "continueErrorOutput"})
    f.link("Webhook", "Split leads", "Score lead", "Hot?", "Look up", "Enough?", STEP).link("Look up", "Log", output=1).link("Enough?", "Log", output=1)
    f.ran("Webhook", [{"leads": leads}]).ran("Split leads", leads, "Webhook", pairs=[{"item": 0}] * 3).ran("Score lead", leads, "Split leads").ran("Hot?", leads, "Score lead")
    f.ran("Look up", [{"ok": 1}, {"ok": 3}], "Hot?", pairs=[{"item": 0}, {"item": 2}]).ran("Enough?", [{"ok": 1}], "Look up").ran(STEP, [{"ok": 1}], "Enough?")
    f.data["Look up"][0]["data"]["main"].append([{"json": {"email": "lead2@example.com"}, "pairedItem": {"item": 1}}])
    f.data["Enough?"][0]["data"]["main"].append([{"json": {"ok": 3}, "pairedItem": {"item": 1}}])
    f.ran("Log", [{"email": "lead2@example.com"}], "Look up", output=1).into(w, 3)
    w.n8n.executions["7001"] = f.raw(status="success")
    write(w, MESSAGE, email="lead1@example.com")
    assert [r.findings[0].verification for r in w.survey()] == [COMPLETE, UNKNOWN, NOT_DUE] and cli(w, "detect")[0] == EXIT_UNSURE


# ---------------------------------------------------------------- every step that decides has to be named
def two(tmp_path, at, way="early"):
    w = world(tmp_path, rule=rule_of("{value: source.tier, is: hot}", at=at))
    f = Flow(("Webhook", "webhook"), ("Score lead", "set"), ("Enrich", "httpRequest"), ("Hot?", "if"), ("Has a phone?", "filter"), (STEP, "slack"))
    f.link("Webhook", "Score lead", "Enrich", "Hot?", "Has a phone?", STEP).ran("Webhook", [ADA]).ran("Score lead", [ADA], "Webhook")
    if way == "early":
        f.fails("Enrich", "Score lead", 0)
    else:
        f.ran("Enrich", [{"id": "555"}], "Score lead").ran("Hot?", [{}], "Enrich").ran("Has a phone?", [], "Hot?")
    w.n8n.executions["7001"] = f.raw(status="error" if way == "early" else "success")
    return w


@pytest.mark.parametrize("way", ["early", "stopped"])
def test_a_second_step_that_decides_and_is_not_named_keeps_the_hold(tmp_path, way):
    w = two(tmp_path, '["Hot?"]', way)
    f = seen(w)
    assert f.verification == UNKNOWN and "may have skipped this step on purpose" in f.reason and "`only_when.decided_at` does not name 'Has a phone?'" in f.reason
    w = two(tmp_path, '["Hot?", "Has a phone?"]', way)
    assert (seen(w).verification, "handed on nothing towards it" in seen(w).reason) == ((INCOMPLETE, False) if way == "early" else (UNKNOWN, True))


def test_a_name_that_the_workflow_does_not_have_is_not_known_and_never_not_due(tmp_path):
    for tier in ("hot", "warm"):
        w = world(tmp_path, item={"tier": tier}, rule=rule_of("{value: source.tier, is: hot}", at='[Hot, "Hot?"]'))
        assert seen(w).verification == UNKNOWN and "no step named 'Hot', which `only_when.decided_at` names" in seen(w).reason


@pytest.mark.parametrize("kind", ["code", "httpRequest", "googleSheets", "merge", "switch", "filter"])
def test_any_step_that_can_hand_on_nothing_can_be_the_one_that_decides(tmp_path, kind):
    w = world(tmp_path, chooser=kind)
    if kind == "httpRequest":
        next(n for n in w.n8n.executions["7001"]["workflowData"]["nodes"] if n["name"] == "Hot?")["parameters"] = {"method": "GET"}
    assert seen(w).verification == INCOMPLETE and seen(w).recoverable


@pytest.mark.parametrize("change", ["stop", "beside", "crash", "rerouted"])
def test_it_lifts_nothing_where_n8ns_record_is_no_proof(tmp_path, change):
    w = world(tmp_path)
    e = w.n8n.executions["7001"]
    if change == "stop":                 # the step that ended it can have been meant to
        e["workflowData"]["nodes"][2]["type"] = "n8n-nodes-base.stopAndError"
    elif change == "crash":
        e["status"] = "crashed"
    elif change == "beside":             # so can one on another branch, which ended this one before it began
        assert seen(w).recoverable
        e["workflowData"]["nodes"].append({"name": "Not a lead", "type": "n8n-nodes-base.stopAndError", "parameters": {}})
        e["workflowData"]["connections"]["Score lead"]["main"][0].insert(0, {"node": "Not a lead", "type": "main", "index": 0})
        runs = e["data"]["resultData"]["runData"]
        runs["Not a lead"] = runs.pop("Enrich")
        e["data"]["resultData"]["lastNodeExecuted"] = "Not a lead"
    else:
        again = json.loads(json.dumps(e))
        again.update(id="7002", retryOf="7001", startedAt=(T0 + timedelta(minutes=1)).isoformat())
        again["workflowData"]["connections"]["Score lead"]["main"][0][0]["node"] = "Hot?"
        again["data"]["resultData"]["runData"].pop("Enrich")
        again["data"]["resultData"]["runData"]["Hot?"] = [{**e["data"]["resultData"]["runData"]["Enrich"][0], "source": [{"previousNode": "Score lead"}]}]
        w.n8n.executions["7002"] = again
        f = next(iter(w.look("7002")))
        assert not f.recoverable
        return
    assert not seen(w).recoverable and seen(w).verification == UNKNOWN


# ---------------------------------------------------------------- what is compared, and how exactly
ASK = "{value: source.v, %s}"
GONE = object()


@pytest.mark.parametrize("how, value, state", [
    ("is: hot", "hot", INCOMPLETE), ("is: hot", "warm", NOT_DUE), ("is: hot", "Hot", UNKNOWN), ("is: hot", "hot ", UNKNOWN), ("is: hot", "h ot", UNKNOWN), ("is: hot", "", UNKNOWN), ("is: hot", None, UNKNOWN),
    ("is: hot", "  ", UNKNOWN), ("is: hot", GONE, UNKNOWN), ("is: hot", ["hot"], UNKNOWN), ("is: hot", {"a": 1}, UNKNOWN), ("is: hot", True, UNKNOWN), ("is: hot", 7, NOT_DUE),
    ("is: 7", 7, INCOMPLETE), ("is: 7", 7.0, INCOMPLETE), ("is: 7", "7", INCOMPLETE), ("is: 7", 8, NOT_DUE), ("is: 7", "seven", UNKNOWN), ("is: 7", True, UNKNOWN), ('is: "007"', "007", INCOMPLETE), ('is: "007"', 7, UNKNOWN),
    ("is: true", True, INCOMPLETE), ("is: true", "true", INCOMPLETE), ("is: true", False, NOT_DUE), ("is: true", "TRUE", UNKNOWN), ("is: yes", "yes", UNKNOWN), ("is: yes", "no", UNKNOWN), ('is: "yes"', "no", NOT_DUE), ("is: true", 1, UNKNOWN),
    ("is_not: cold", "hot", INCOMPLETE), ("is_not: cold", "cold", NOT_DUE), ("is_not: cold", "Cold", UNKNOWN), ("is_not: cold", "", UNKNOWN), ("is_not: cold", GONE, UNKNOWN), ("is_not: 7", 7, NOT_DUE), ("is_not: 7", 8, INCOMPLETE),
    ("one_of: [hot, 7]", "hot", INCOMPLETE), ("one_of: [hot, 7]", 7, INCOMPLETE), ("one_of: [hot, burning]", "warm", NOT_DUE), ("one_of: [hot, burning]", "BURNING", UNKNOWN), ("one_of: [hot, burning]", "", UNKNOWN), ("one_of: [hot, burning]", GONE, UNKNOWN),
    ("at_least: 80", 80, INCOMPLETE), ("at_least: 80", "80.0", INCOMPLETE), ("at_least: 80", 79.9, NOT_DUE), ("at_least: 80", "80%", UNKNOWN), ("at_least: 80", "", UNKNOWN), ("at_least: 80", GONE, UNKNOWN), ("at_least: 80", True, UNKNOWN), ("at_least: 80", "nan", UNKNOWN),
    ("at_most: 80", 80, INCOMPLETE), ("at_most: 80", 81, NOT_DUE), ("at_most: 80", "many", UNKNOWN), ("at_most: 80", "", UNKNOWN), ("at_most: 80", GONE, UNKNOWN),
    ("filled: true", "x", INCOMPLETE), ("filled: true", 0, INCOMPLETE), ("filled: true", False, INCOMPLETE), ("filled: true", "", NOT_DUE), ("filled: true", None, NOT_DUE), ("filled: true", " ", UNKNOWN), ("filled: true", GONE, UNKNOWN), ("filled: true", [], UNKNOWN), ("filled: true", {}, UNKNOWN), ("filled: true", {"name": "Ada"}, INCOMPLETE), ("filled: false", ["x"], NOT_DUE),
    ("filled: false", "", INCOMPLETE), ("filled: false", None, INCOMPLETE), ("filled: false", "x", NOT_DUE), ("filled: false", GONE, UNKNOWN),
    ("is: hot", "pat-na1-" + "0a1b2c3d-" * 4, UNKNOWN), ("is_not: hot", "x" * 1001, UNKNOWN)])
def test_each_comparison(tmp_path, how, value, state):
    w = world(tmp_path, item={} if value is GONE else {"v": value}, rule=rule_of(ASK % how))
    f = seen(w)
    assert f.verification == state, f.reason
    if state == UNKNOWN:
        assert "whether this was due for this lead is not known: " in f.reason and "0a1b2c3d" not in str(vars(f)) and w.engine(writes=False).plan(w.policy, "7001")[0] is None


@pytest.mark.parametrize("tier, score, state", [("hot", 87, INCOMPLETE), ("hot", 12, NOT_DUE), ("warm", 87, NOT_DUE), ("warm", "", NOT_DUE), ("", 12, NOT_DUE), ("hot", "", UNKNOWN), ("Hot", 87, UNKNOWN)])
def test_every_line_has_to_hold_and_one_clear_no_is_enough(tmp_path, tier, score, state):
    w = world(tmp_path, item={"tier": tier, "score": score}, rule=rule_of("{value: source.tier, is: hot}", "{value: source.score, at_least: 80}"))
    assert seen(w).verification == state


def test_a_value_of_a_step_that_failed_or_came_after_a_failure_is_not_known(tmp_path):
    w = world(tmp_path, rule=rule_of(ASK % "filled: true"))
    f = Flow(("Webhook", "webhook"), ("Look up", "httpRequest"), ("Score lead", "set"), ("Enrich", "httpRequest"), ("Hot?", "if"), (STEP, "slack"), Look_up={"onError": "continueRegularOutput", "parameters": {"method": "POST"}})
    f.link("Webhook", "Look up", "Score lead", "Enrich", "Hot?", STEP).ran("Webhook", [ADA]).ran("Look up", [{"error": {"message": "No such company", "httpCode": "404"}}], "Webhook")
    f.ran("Score lead", [{**ADA, "v": ""}], "Look up").fails("Enrich", "Score lead", 0)
    w.n8n.executions["7001"] = f.raw()
    assert seen(w).verification == UNKNOWN and "can be because the step 'Look up' before it failed" in seen(w).reason
    w = world(tmp_path)
    w.edit("source.tier", "after.tier")
    w.edit("source: Score lead}", "source: Score lead, after: Log}")
    assert seen(w).verification == UNKNOWN and "the step 'Log', which holds after.tier, did not finish" in seen(w).reason


def test_a_rule_that_cannot_be_answered_does_not_hide_what_is_there(tmp_path):
    w = world(tmp_path, way="hot", item={"tier": "HOT"})
    assert seen(w).verification == COMPLETE and cli(w, "detect")[0] == 0
    w = world(tmp_path, way="cold", item={"tier": "HOT"})
    assert seen(w).verification == UNKNOWN and cli(w, "detect")[0] == EXIT_UNSURE
    w = world(tmp_path, way="late", item={"tier": "HOT"})
    assert seen(w).verification == UNKNOWN and not seen(w).recoverable


# ---------------------------------------------------------------- the plan: everything it depends on is approved, and read again
@pytest.mark.parametrize("change, why", [({"tier": "warm"}, "it is not due any more: the policy asks for this only when source.tier is hot, and it is not"),
                                         ({"score": 90}, "the values by which `only_when` in the policy decides are not what they were when the plan was made")])
def test_a_value_that_changes_after_the_approval_stops_the_plan(tmp_path, change, why):
    w = world(tmp_path, rule=rule_of("{value: source.tier, is: hot}", "{value: source.score, at_least: 80}"))
    plan = w.approved()
    w.n8n.executions["7001"]["data"]["resultData"]["runData"]["Score lead"][0]["data"]["main"][0][0]["json"].update(change)
    assert why in run(w, "apply", f"RP-{plan['id']}", "--dry-run")[1]
    with pytest.raises(Refused, match="no longer fits") as e:
        w.engine().apply(plan["id"])
    assert why in str(e.value) and e.value.reason == RECORD_CHANGED and "another record" not in str(e.value) and not writes(w)
    assert w.ledger.plan(plan["id"])["status"] == L.INVALIDATED


def test_a_value_that_can_no_longer_be_judged_leaves_the_approval_standing(tmp_path):
    w = world(tmp_path)
    plan = w.approved()
    w.n8n.executions["7001"]["data"]["resultData"]["runData"]["Score lead"][0]["data"]["main"][0][0]["json"]["tier"] = "Hot"
    with pytest.raises(Refused, match="could not be confirmed"):
        w.engine().apply(plan["id"])
    assert not writes(w) and w.ledger.plan(plan["id"])["status"] == L.APPROVED


def test_another_value_is_another_plan_and_what_is_not_due_is_part_of_it(tmp_path):
    w = world(tmp_path)
    row = task_and_message(w, "warm")
    plan = w.approved()
    assert [a["kind"] for a in plan["body"]["actions"]] == [TASK] and "only_when" not in plan["body"]["actions"][0] and plan["body"]["remaining"] == []
    assert plan["body"]["not_due"] == [{"kind": MESSAGE, "decided_at": ["Hot?"], "all": [{"value": "source.tier", "rule": "is hot", "saw": "warm"}]}]
    said = run(w, "show", f"RP-{plan['id']}")[1]
    assert 'Send the Slack message: only when source.tier is hot (here: "warm"). Decided in n8n at \'Hot?\'.' in said.split("Not due for this lead, so not done")[1] and "Not fixed by this plan" not in said.split("Not due")[1]
    row["tier"] = "hot"                                 # now it is
    with pytest.raises(Refused, match="no longer fits"):
        w.engine().apply(plan["id"])
    again = w.planned()
    assert again["id"] != plan["id"] and [a["kind"] for a in again["body"]["actions"]] == [TASK, MESSAGE] and "not_due" not in again["body"]
    row["tier"] = "cold"
    w.now += timedelta(minutes=1)
    third = w.planned()
    row["tier"] = "warm"
    assert L._writes(third["body"]) != L._writes(w.planned()["body"])
    assert w.engine().apply(w.approved()["id"])["status"] == L.DONE and w.slack.writes == []


def task_and_message(w, tier):
    """A task for every lead, and a message for the hot ones only."""
    w.path.write_text(text_of(TASK, MESSAGE).replace(f"only_when: {HOT}, subject", "subject").replace("step: Do it, subject", "step: Add task, subject"), encoding="utf-8")
    return after_it(w, tier)


def score_and_task(w, tier):
    """The score for every lead, and a task for the hot ones only. Needs nothing but HubSpot."""
    w.path.write_text(text_of(UPDATE, TASK).replace(f"step: Do it\n  only_when: {HOT}", "step: Add task"), encoding="utf-8")
    after_it(w, tier)
    if "555" not in w.hubspot.contacts:
        w.hubspot.add_contact("555", T0 + timedelta(seconds=3), email=ADA["email"])


# ---------------------------------------------------------------- nobody is told before the record is right
def behind(tmp_path, tier="hot"):
    """Enrich fails. Behind Hot?: a write to the CRM that no rule covers, and then the message."""
    w = world(tmp_path, item={"tier": tier})
    item = {**ADA, "tier": tier}
    f = Flow(("Webhook", "webhook"), ("Score lead", "set"), ("Enrich", "httpRequest"), ("Hot?", "if"), ("Make a deal", "hubspot"), (STEP, "slack"), Make_a_deal={"parameters": {"resource": "deal", "operation": "create"}})
    f.link("Webhook", "Score lead", "Enrich", "Hot?", "Make a deal", STEP).ran("Webhook", [item]).ran("Score lead", [item], "Webhook").fails("Enrich", "Score lead", 0)
    w.n8n.executions["7001"] = f.raw()
    return w


def test_the_hold_still_sees_an_uncovered_write_behind_the_same_branch(tmp_path):
    w = behind(tmp_path)
    f = seen(w)
    assert (f.verification, f.held) == (UNKNOWN, True) and "nobody is told yet, because the step 'Make a deal' before it never ran, and the policy does not cover it" in f.reason
    w.edit("check_successful: true}", "check_successful: true, accept_failures_of: [Make a deal]}")
    assert seen(w).recoverable
    assert seen(behind(tmp_path, tier="warm")).verification == NOT_DUE


def test_what_is_not_due_holds_nothing_back(tmp_path):
    """The owner is for hot leads only. The task is for everybody, and so is the message."""
    w = world(tmp_path)
    w.path.write_text(text_of(OWNER, TASK, MESSAGE).replace(f"step: Do it, only_when: {HOT}, subject", "step: Add task, subject").replace(f"step: Do it, only_when: {HOT}, channel", "step: Log, channel"), encoding="utf-8")
    after_it(w, "warm")
    w.hubspot.change("555", "hubspot_owner_id", "102", "CRM_UI", T0 - timedelta(days=3))
    states = {f.kind: (f.verification, f.recoverable) for f in w.look()}
    assert states == {OWNER: (NOT_DUE, False), TASK: (INCOMPLETE, True), MESSAGE: (INCOMPLETE, True)}
    plan = w.approved()
    assert plan["body"]["actions"][0]["task_owner"] == "102" and w.engine().apply(plan["id"])["status"] == L.DONE
    assert w.hubspot.value("555", "hubspot_owner_id") == "102"


# ---------------------------------------------------------------- what was noted before
def test_an_open_row_of_before_the_rule_is_closed_by_the_next_look(tmp_path):
    w = world(tmp_path, way="cold", item={"tier": "warm"})
    after = w.path.read_text()
    w.edit(f"only_when: {HOT}, ", "")
    assert cli(w, "detect")[0] == EXIT_UNSURE and "may have skipped this step on purpose" in run(w, "report")[1]
    w.path.write_text(after, encoding="utf-8")
    assert cli(w, "detect")[0] == 0
    key = seen(w).key
    op = w.ledger.operation(key)
    assert (op["verification"], op["recovery"], op["failure_class"]) == (NOT_DUE, NONE, None)
    body = json.loads(run(w, "report", "--json")[1])
    assert body["still_open"] == [] and body["workflow_defects"] == []
    said = run(w, "status")[1]
    assert "Not due                  1" in said and "Unknown or conflicting   0" in said
    assert json.loads(run(w, "status", "--json")[1])["verification"] == {NOT_DUE: 1}


def test_a_message_that_dexraflow_may_have_sent_is_not_closed_by_a_new_rule(tmp_path):
    w = world(tmp_path)
    rule = f"only_when: {HOT}"
    plan = w.approved()
    w.slack.faults.append(Fault("POST", "chat.postMessage", AFTER))
    w.slack.shows = lambda m: False
    assert w.engine().apply(plan["id"])["status"] != L.DONE and len(w.slack.writes) == 1
    w.edit(rule, rule.replace("is: hot", "is: burning"))
    f = seen(w)
    assert (f.verification, f.recoverable, f.human_required) == (UNKNOWN, False, True) and "an earlier write by Dexraflow may have done it" in f.reason


def test_after_a_message_was_sent_not_due_any_more_is_not_known(tmp_path):
    """Nobody may close a plan as "nothing was written" when its message may be in the channel."""
    w = world(tmp_path)
    action, plan = w.planned()["body"]["actions"][0], {"body": {"record": {"id": "555"}}}
    w.edit("is: hot", "is: burning")
    fresh = w.engine(writes=False).inspect(w.policy, "7001")
    fresh.findings[0].key, fresh.object_id = action["key"], "555"
    assert fresh.findings[0].verification == NOT_DUE
    assert [RecoveryEngine._compare(action, plan, fresh, sent=sent)[0] for sent in (False, True)] == ["changed", "unknown"]


def test_nothing_to_recover_says_that_not_every_outcome_was_due(tmp_path):
    w = world(tmp_path, way="cold", item={"tier": "warm"})
    said = cli(w, "plan")[1]
    assert "Nothing to recover: nothing that the policy describes was due for this lead." in said and "every outcome" not in said and "(here: \"warm\")" in said
    w = world(tmp_path, way="cold", item={"tier": "warm"})
    w.path.write_text(text_of(UPDATE, MESSAGE).replace("  step: Do it\n  only_when: " + HOT, "  step: Enrich"), encoding="utf-8")
    w.hubspot.change("555", "lead_score", "87", "INTEGRATION", T0 + timedelta(seconds=5))
    code, said = cli(w, "plan")
    assert code == 0 and "Nothing to recover: HubSpot and Slack show every outcome that was due." in said, said


def test_the_rule_is_not_repeated_where_it_decided_nothing(tmp_path):
    w = world(tmp_path)
    assert "only when source.tier is hot" in cli(w, "inspect")[1]
    w.hubspot.contacts.clear()
    said = cli(w, "inspect")[1]
    assert "no such contact" in said and "only when source.tier" not in said


def test_a_program_gets_the_rule_and_the_values(tmp_path):
    w = world(tmp_path, way="cold", item={"tier": "warm"})
    op = json.loads(cli(w, "inspect", "--json")[1])["operations"][0]
    assert op["verification"] == NOT_DUE and op["only_when"]["all"] == [{"value": "source.tier", "rule": "is hot", "saw": "warm"}] and "could_stop" not in op


# ---------------------------------------------------------------- several leads in one run
def list_policy(kind=MESSAGE, rule=HOT):
    return text_of(kind, rule=rule).replace("max_attempts: 2", "max_attempts: 2\n  max_batch_size: 50").replace("{lead: Webhook, source: Score lead}", "{lead: Split leads, source: Split leads}")


def hot_list(w, tiers, way, kind=MESSAGE):
    """Split leads -> Enrich -> Hot? -> the step. Each lead has its own answer."""
    leads = [lead(i, tier=t) for i, t in enumerate(tiers, 1)]
    hot = [i for i, t in enumerate(tiers) if t == "hot"]
    f = Flow(("Webhook", "webhook"), ("Split leads", "splitOut"), ("Enrich", "httpRequest"), ("Hot?", "if"), (STEP, NODE[kind]), ("Log", "noOp"), Do_it={"parameters": WRITES[kind]})
    f.link("Webhook", "Split leads", "Enrich", "Hot?", STEP, "Log").link("Hot?", "Log", output=1)
    f.ran("Webhook", [{"leads": leads}]).ran("Split leads", leads, "Webhook", pairs=[{"item": 0}] * len(leads))
    for i in range(1, len(leads) + 1):
        w.hubspot.add_contact(str(1000 + i), T0 + timedelta(seconds=3), email=f"lead{i}@example.com")
    if way == "early":
        f.fails("Enrich", "Split leads", 0)
    else:
        f.ran("Enrich", [{"id": i} for i, _ in enumerate(leads)], "Split leads").ran("Hot?", [], "Enrich")
        f.data["Hot?"][0]["data"] = {"main": [[{"json": {"id": i}, "pairedItem": {"item": i}} for i in range(len(tiers)) if (i in hot) == yes] for yes in (True, False)]}
        if hot:
            f.ran(STEP, [{"ok": True}] * len(hot), "Hot?")
        for i in hot:
            write(w, kind, str(1001 + i), leads[i]["email"])
    w.n8n.executions["7001"] = f.raw(status="error" if way == "early" else "success")


def batch(tmp_path, tiers, way):
    w = World(tmp_path)
    w.path.write_text(list_policy(), encoding="utf-8")
    hot_list(w, tiers, way)
    return w


def test_a_healthy_list_of_hot_and_cold_leads_is_confirmed(tmp_path):
    w = batch(tmp_path, ["hot", "warm", "hot", "cold"], "healthy")
    assert [r.findings[0].verification for r in w.engine(writes=False).survey(w.policy, "7001")] == [COMPLETE, NOT_DUE, COMPLETE, NOT_DUE]
    code, said = cli(w, "inspect")
    assert code == 0 and "handled 4 leads: 2 complete, 2 not due." in said and "\nLead " not in said, said
    assert json.loads(cli(w, "inspect", "--json")[1])["counts"] == {"complete": 2, "recoverable": 0, "invalid_data": 0, "conflict": 0, "unknown": 0, "not_due": 2}
    assert cli(w, "detect")[0] == 0 and cli(w, "plan")[0] == 0


def test_of_a_list_that_failed_only_the_leads_that_are_due_get_a_plan(tmp_path):
    w = batch(tmp_path, ["hot", "warm", "Hot", "hot"], "early")
    w.edit("check_successful: true}", "check_successful: true, accept_failures_of: [Enrich]}")         # else its failure stays open for each of them
    states = [r.findings[0].verification for r in w.engine(writes=False).survey(w.policy, "7001")]
    assert states == [INCOMPLETE, NOT_DUE, UNKNOWN, INCOMPLETE], [r.findings[0].reason for r in w.engine(writes=False).survey(w.policy, "7001")]
    code, said = cli(w, "plan")
    b = w.ledger.batch(1)
    assert code == 0 and len(b["plans"]) == 2 and [x["lead"] for x in b["others"]] == [3] and [x["lead"] for x in b["not_due"]] == [2] and "1 not due" in said
    assert "not due" in run(w, "show", "RB-1")[1]
    many = Batches(w.engine())
    many.approve(1, "Sam Sample", many.code(many.ledger.batch(1))[0][:12])
    many.apply(1)
    assert sorted(m["text"].split("lead")[-1][:1] for m in w.slack.channels["C0123456789"]) == ["1", "4"] and len(w.slack.writes) == 2


# ---------------------------------------------------------------- what the policy may say
@pytest.mark.parametrize("rule, line", [
    ("{all: [{value: source.tier, is: hot}]}", "outcome.message.only_when.decided_at: is required"), ("{decided_at: ['Hot?']}", "only_when.all: is required"), ("{decided_at: [], all: []}", "decided_at: is required"),
    ("{decided_at: Hot, all: [{value: source.tier, is: hot}]}", "must be a list of names"), ("{decided_at: [Do it], all: [{value: source.tier, is: hot}]}", "names the step itself"),
    ("{decided_at: [Hot, Hot], all: [{value: source.tier, is: hot}]}", "names the same thing twice"), ("{decided_at: ['  '], all: [{value: source.tier, is: hot}]}", "has an empty name"),
    ("{decided_at: ['Hot?'], any: [{value: source.tier, is: hot}]}", "only_when.any: this is not a policy setting"), ("{decided_at: ['Hot?'], all: {value: source.tier, is: hot}}", "must be a list of at most"),
    (rule_of("{value: source.tier}"), "all.1: needs exactly one of"), (rule_of("{value: source.tier, is: hot, is_not: cold}"), "Write a second line for the second one"), (rule_of("{is: hot}"), "all.1.value: is required"),
    (rule_of("{value: source.tier, equals: hot}"), "is not a policy setting"), (rule_of("{value: source.tier, at_leest: 3}"), "Did you mean `at_least`?"), (rule_of("{value: other.tier, is: hot}"), "`other` is not listed under `sources`"),
    (rule_of("{value: '{{ $json.tier }}', is: hot}"), "Expressions are not supported"), (rule_of("{value: source.tier, is: '{{ $json.x }}'}"), "templates and expressions are not supported"),
    (rule_of("{value: source.tier, is: ''}"), "For an empty value use `filled: false`"), (rule_of("{value: source.tier, is: }"), "For an empty value use `filled: false`"), (rule_of("{value: source.tier, is: 2026-01-01}"), "must be text in quotes"),
    (rule_of("{value: source.tier, is: 'hot '}"), "without spaces at its start or end"), (rule_of("{value: source.tier, is: [hot]}"), "must be text in quotes"), (rule_of("{value: source.tier, one_of: hot}"), "must be a list of the values that count"),
    (rule_of("{value: source.tier, one_of: []}"), "must be a list of the values that count"), (rule_of("{value: source.tier, one_of: [hot, '']}"), "one_of: must be text in quotes"), (rule_of("{value: source.tier, at_least: many}"), "must be a number"),
    (rule_of("{value: source.tier, at_least: true}"), "must be a number"), (rule_of("{value: source.tier, at_most: .inf}"), "must be a number"), (rule_of("{value: source.tier, filled: 1}"), "must be true or false"),
    (rule_of("hot"), "must be a list of `name: value` settings"), (rule_of("{all: [{value: source.tier, is: hot}]}"), "is not a policy setting"), ("", "must be a list of `name: value` settings"), ("true", "must be a list of `name: value` settings"),
    (rule_of(*["{value: source.tier, is: hot}"] * 11), "must be a list of at most 10 lines")])
def test_a_rule_that_cannot_be_meant_is_refused(rule, line):
    found = policies.problems(text_of(MESSAGE, rule=rule))
    assert found and any(line in p.text("policy.yaml").replace("`: ", ": ") for p in found), [p.text("policy.yaml") for p in found]
    with pytest.raises(PolicyError):
        policies.parse(text_of(MESSAGE, rule=rule))


def test_a_mistake_is_shown_at_its_own_line():
    rule = "\n    decided_at: ['Hot?']\n    all:\n      - {value: source.tier, is: hot}\n      - value: source.score\n        at_least: many"
    text = text_of(UPDATE).replace(f"only_when: {HOT}", f"only_when:{rule}")
    found = policies.problems(text)
    assert [(p.line, p.field) for p in found] == [(text.split("\n").index("        at_least: many") + 1, "outcome.only_when.all.2.at_least")]


def test_a_name_that_yaml_cannot_read_gets_an_answer_that_helps():
    found = policies.problems(text_of(MESSAGE).replace("['Hot?']", "[Hot?]").replace('["Hot?"]', "[Hot?]"))
    assert len(found) == 1 and "Put the name in quotes" in found[0].message


def test_the_rule_of_the_properties_needs_properties():
    assert any("is only used with `required_fields`" in p.message for p in policies.problems(text_of(MESSAGE).replace("  object: contact\n", f"  object: contact\n  only_when: {HOT}\n")))


def test_a_batch_without_a_rule_has_the_plans_it_had(tmp_path):
    """Written down with the code of 4fc1654. The path of the policy is left out. Single plans: test_recovery_fields."""
    w = BatchWorld(tmp_path)
    w.batch(3, fails=(1, 2, 3))
    b = w.proposed()
    bodies = [w.ledger.plan(n)["body"] for n in b["plans"]]
    assert "not_due" not in b and [digest({**x, "policy": {**x["policy"], "path": ""}})[:16] for x in bodies] == ["f065694956778595", "9f6cb2b2d180d952", "8a24cd3f82b3961a"]


def test_a_rule_is_part_of_the_policys_digest():
    a, b = policies.parse(text_of(MESSAGE)), policies.parse(text_of(MESSAGE).replace("is: hot", "is: warm"))
    assert a.digest != b.digest and a.message.only_when.decided_at == ("Hot?",) and a.only_when_for(MESSAGE) is a.message.only_when and a.only_when_for(UPDATE) is None
