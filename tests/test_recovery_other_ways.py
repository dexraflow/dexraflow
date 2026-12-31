"""A workflow that handles a failure itself, in the shapes that people build. Whoever got a task on such a way gets no second one from Dexraflow.
And the other way round: what only stands near a failure must not stop a recovery."""
import time

import pytest
from n8n_flow import NEW, ON, OUT, OWNER, REFUSES, STEPS, TASK_STEP, TASKS, UPDATE, Sim, qualification

from dexraflow.recovery.model import INCOMPLETE, TASK, UNKNOWN
from dexraflow.recovery.n8n import _instead, _links, _step, normalize

AI = "@n8n/n8n-nodes-langchain."
HOOK = {"method": "POST", "url": "https://hooks.example.com/x"}


def line(s, *more):
    return s.link("Score lead", *STEPS, *more)


def in_a_loop(s, *after):
    return s.node("Loop", "splitInBatches").link("Score lead", "Loop").link("Loop", NEW, out=1).link(*STEPS, *after)


def straight(s):
    line(s).link(TASK_STEP, "Fallback", out=1)


def loop(s):
    in_a_loop(s, "Loop").link(TASK_STEP, "Fallback", out=1).link("Fallback", "Loop")


def loop_with_a_step_of_its_own(s):
    in_a_loop(s, "Fine", "Loop").node("Fine", "set").link(TASK_STEP, "Fallback", out=1).link("Fallback", "Loop")


def loop_with_an_if(s):
    in_a_loop(s, "Failed?", "Fallback", "Loop").link("Failed?", "Loop", out=1)


def loop_with_a_dead_end(s):
    in_a_loop(s, "Failed?", "Fallback").link("Failed?", "Loop", out=1)


def one_handler_for_two_steps(s):
    line(s, "Notify", "Done").node("Notify", "httpRequest", None, HOOK, onError=OUT).node("Done", "set").link(TASK_STEP, "Fallback", out=1).link("Notify", "Fallback", out=1)


def one_handler_for_two_ifs(s):
    line(s, "Failed?", "Fallback").node("Hot?", "if").node("Tell", "set").link("Failed?", "Hot?", out=1).link("Hot?", "Tell").link("Hot?", "Fallback", out=1)


def a_merge_behind_both_ways(s):
    line(s, "End").node("End", "set").link(TASK_STEP, "Fallback", out=1).link("Fallback", "End")


def switch_and_wait(s):
    line(s, "Which?", "Fine").node("Which?", "switch", lambda i, item: (2 if item.get("error") else 0, item)).node("Fine", "set").node("Wait", "wait", None, {"amount": 1, "unit": "minutes"})
    s.link("Which?", "Wait", out=2).link("Wait", "Fallback")


def only_the_failed(s):
    line(s, "Only failed", "Fallback").node("Only failed", "filter", lambda i, item: (0, item) if item.get("error") else None)


def try_again_and_then(s):
    tries = []
    line(s).node("Tries?", "if", lambda i, item: (0 if len(tries) < 2 and not tries.append(1) else 1, item)).node("Wait", "wait", None, {"amount": 1, "unit": "minutes"})
    s.link(TASK_STEP, "Tries?", out=1).link("Tries?", "Wait", TASK_STEP).link("Tries?", "Fallback", out=1)


def a_code_node_between(s):
    line(s).node("Say", "code").link(TASK_STEP, "Say", out=1).link("Say", "Fallback")


def failures(i, item):
    return (0, item) if item.get("error") else None


def a_filter_behind_the_loop(s):
    in_a_loop(s, "Loop").node("Only failed", "filter", failures).link("Loop", "Only failed", "Fallback")


def an_if_behind_the_loop(s):
    in_a_loop(s, "Loop").link("Loop", "Failed?", "Fallback")


def back_into_the_loop_over_two_ways(s):
    an_if_behind_the_loop(s.node("Fine", "set"))
    s.links[TASK_STEP] = {"main": [[]]}
    s.link(TASK_STEP, "Fine", "Loop").link(TASK_STEP, "Loop", out=1)


SHAPES = [(straight, OUT), (loop, OUT), (loop_with_a_step_of_its_own, OUT), (loop_with_an_if, ON), (loop_with_a_dead_end, ON), (one_handler_for_two_steps, OUT), (one_handler_for_two_ifs, ON),
          (a_merge_behind_both_ways, OUT), (switch_and_wait, ON), (only_the_failed, ON), (try_again_and_then, OUT), (a_code_node_between, OUT)]
BEHIND_THE_LOOP = [(a_filter_behind_the_loop, ON), (an_if_behind_the_loop, ON), (back_into_the_loop_over_two_ways, OUT)]


def tasks(w, position=None):
    return [f for r in w.survey() for f in r.findings if f.kind == TASK and position in (None, r.execution.position or 1)]


def propose(w):
    many = w.batches(writes=False)
    rows = many.engine.survey(w.policy, "7001")
    return many.propose(w.policy, rows)[0] if len(rows) > 1 else many.engine.plan(w.policy, "7001")[0]


@pytest.mark.parametrize("several", [True, False])
@pytest.mark.parametrize("build, on", SHAPES, ids=lambda x: getattr(x, "__name__", ""))
def test_who_got_a_task_on_another_way_gets_no_second_one(tmp_path, build, on, several):
    lead = 2 if several else 1
    w = qualification(tmp_path, build, on, bad=(lead,), several=several)
    assert len(w.hubspot.tasks) == lead
    f, = tasks(w, lead)
    assert f.verification == UNKNOWN and f.human_required and not f.recoverable
    assert "'Fallback'" in f.reason or build is try_again_and_then            # there it is told before that the step ran several times
    assert not propose(w)


@pytest.mark.parametrize("lead", [1, 2])
@pytest.mark.parametrize("build, on", BEHIND_THE_LOOP, ids=lambda x: getattr(x, "__name__", ""))
def test_a_loop_that_ends_before_it_looks_who_failed(tmp_path, build, on, lead):
    """The end of the loop hands on all leads at once, and what came back into it in an earlier round counts as well."""
    w = qualification(tmp_path, build, on, bad=(lead,))
    assert len(w.hubspot.tasks) == 2
    f, = tasks(w, lead)
    assert not f.recoverable and "'Fallback'" in f.reason and not propose(w)


def a_code_node_that_drops(s):
    line(s, "Only failed", "Fallback").node("Only failed", "code", failures)


def a_code_node_in_the_loop(s):
    in_a_loop(s, "Only failed", "Fallback").node("Only failed", "code", failures).link(TASK_STEP, "Loop")


def a_model_that_sorts(s):
    line(s, "Sort").node("Sort", AI + "textClassifier", lambda i, item: (1 if item.get("error") else 0, item)).link("Sort", "Fallback", out=1)


def beside_the_step(s):
    line(s).node("Wait", "wait", None, {"amount": 1, "unit": "minutes"}).node("None yet?", "filter").link(OWNER, "Wait", "None yet?", "Fallback")


def a_code_node_and_back_into_the_loop(s):
    in_a_loop(s, "Only failed", "Fallback", "Loop").node("Only failed", "code", failures).link(TASK_STEP, "Loop")


def beside_the_step_and_back_into_the_loop(s):
    in_a_loop(s).node("None yet?", "filter").link(OWNER, "None yet?", "Fallback", "Loop")


def in_the_loop_and_behind_it(s):
    in_a_loop(s, "Failed?", "Fallback", "Loop").link("Failed?", "Loop", out=1).node("Only failed", "code", failures).link("Loop", "Only failed", "Fallback")


def drops(kind, parameters=None):
    def build(s):
        line(s, "Only failed", "Fallback").node("Only failed", kind, failures, parameters)
    build.__name__ = kind
    return build


def a_switch_with_two_rules(s):
    """Both lead to the same step, and what worked fits no rule."""
    line(s, "Which error?").node("Which error?", "switch", lambda i, item: (i % 2, item) if item.get("error") else None)
    s.link("Which error?", "Fallback").link("Which error?", "Fallback", out=1)


def a_switch_in_the_loop(s):
    in_a_loop(s, "Which error?").node("Which error?", "switch", lambda i, item: (i % 2, item) if item.get("error") else (2, item))
    s.link("Which error?", "Fallback", "Loop").link("Which error?", "Fallback", out=1).link("Which error?", "Loop", out=2)


@pytest.mark.parametrize("lead", [1, 2])
@pytest.mark.parametrize("build", [a_code_node_that_drops, a_code_node_in_the_loop, a_model_that_sorts, beside_the_step, a_code_node_and_back_into_the_loop, beside_the_step_and_back_into_the_loop, in_the_loop_and_behind_it,
                                   drops("merge", {"mode": "combine"}), drops("removeDuplicates"), drops("limit"), drops("splitOut"), drops("executeWorkflow"), drops(AI + "code"),
                                   drops("n8n-nodes-other.keepFailed"), drops("dataTable", {"operation": "rowNotExists"}), drops("postgres", {"operation": "executeQuery", "query": "select 1"}),
                                   drops("googleSheets", {"operation": "read"}), drops("httpRequest", {"method": "GET", "url": "https://x.example.com/failed"}),
                                   drops("hubspot", {"resource": "contact", "operation": "search"}), drops("airtable", {"operation": "search"}), drops(AI + "guardrails"), drops(AI + "vectorStoreQdrant", {"mode": "load"}),
                                   a_switch_with_two_rules], ids=lambda x: x.__name__)
def test_a_step_that_may_have_made_it_is_named(tmp_path, build, lead):
    """n8n's record does not tell whether that was instead of the step. So the plan says where a person has to look."""
    f, = tasks(qualification(tmp_path, build, ON, bad=(lead,)), lead)
    assert f.recoverable and any(e.startswith("please check: 'Fallback' ran for this lead too") for e in f.evidence)


def an_inner_loop_that_looks_who_failed(s):
    s.node("Outer", "splitInBatches").node("Inner", "splitInBatches").link("Score lead", "Outer").link("Outer", NEW, out=1).link(*STEPS, "Inner").link("Inner", "Failed?", out=1).link("Failed?", "Fallback", "Inner").link("Failed?", "Inner", out=1).link("Inner", "Outer")


def the_failed_lead_goes_round_again(s):
    s.node("Loop", "splitInBatches", None, {"options": {"reset": "={{ $prevNode.name === 'Again' }}"}}).node("Again", "filter", failures)
    s.link("Score lead", "Loop").link("Loop", "Failed?", out=1).link("Failed?", "Fallback").link("Failed?", NEW, out=1).link(*STEPS, "Again", "Loop")


@pytest.mark.parametrize("build", [an_inner_loop_that_looks_who_failed, the_failed_lead_goes_round_again], ids=lambda x: x.__name__)
def test_a_lead_that_got_its_task_in_another_loop_gets_no_second_one(tmp_path, build):
    w = qualification(tmp_path, build, ON, bad=(1,))
    assert not w.tasks_of("1001") or not tasks(w, 1)[0].recoverable


@pytest.mark.parametrize("lead", [1, 2])
@pytest.mark.parametrize("on", [ON, OUT])
@pytest.mark.parametrize("kind, parameters", [("executeWorkflow", {}), (AI + "agent", {}), ("httpRequest", {"method": "POST", "url": "={{ $env.API }}/score"}), ("set", {})])
def test_in_a_loop_too_what_stands_in_front_of_the_step_is_not_instead_of_it(tmp_path, kind, parameters, on, lead):
    def build(s):
        s.node("Loop", "splitInBatches").node("Big company?", "if").node("Write the opener", kind, None, parameters).link("Score lead", "Loop").link("Loop", "Big company?", out=1)
        s.link("Big company?", "Write the opener", *STEPS, "Loop").link("Big company?", NEW, out=1)
        if on == OUT:
            s.link(TASK_STEP, "Loop", out=1)
    f, = tasks(qualification(tmp_path, build, on, bad=(lead,)), lead)
    assert f.recoverable and not any("another way" in e for e in f.evidence)


@pytest.mark.parametrize("lead", [1, 2])
def test_a_step_that_brings_two_things_back_into_the_loop_does_not_hide_a_lead(tmp_path, lead):
    def build(s):
        in_a_loop(s, "Deals", "Loop").node("Deals", "httpRequest", lambda i, item: [(0, {"deal": 1}), (0, {"deal": 2})], {"method": "GET", "url": "https://api.hubapi.com/crm/v3/objects/deals"})
    w = qualification(tmp_path, build, ON, bad=(lead,))
    assert tasks(w, lead)[0].recoverable and tasks(w, 3 - lead)[0].verification == "VERIFIED_COMPLETE"


@pytest.mark.parametrize("lead", [1, 2])
def test_a_switch_that_shows_where_the_others_go_is_a_branch(tmp_path, lead):
    f, = tasks(qualification(tmp_path, a_switch_in_the_loop, ON, bad=(lead,)), lead)
    assert not f.recoverable and "'Fallback', which can have done it in another way" in f.reason


@pytest.mark.parametrize("kind, parameters", [("set", {}), ("wait", {"amount": 1, "unit": "minutes"}), ("merge", {"mode": "append"}), ("hubspot", {"resource": "contact", "operation": "upsert"}),
                                              ("googleSheets", {"operation": "append"}), (AI + "chainLlm", {})])
def test_behind_a_step_that_always_hands_on_nothing_is_named(tmp_path, kind, parameters):
    def build(s):
        line(s, "Mid", "Report").node("Mid", kind, None, parameters).node("Report", "executeWorkflow")
    f, = tasks(qualification(tmp_path, build, ON, bad=(1,)), 1)
    assert f.recoverable and not any("please check" in e for e in f.evidence)


def test_what_comes_anyway_or_makes_no_task_is_not_named(tmp_path):
    w = qualification(tmp_path, lambda s: line(s, "Shape", "Tell").node("Shape", "set").node("Tell", "slack").node("Report", "executeWorkflow").link("Tell", "Report"), ON, bad=(1,))
    f, = tasks(w, 1)
    assert f.recoverable and not any("please check" in e for e in f.evidence)


def test_a_side_branch_is_named_for_a_step_that_did_not_run(tmp_path):
    def build(s):
        line(s).node("Side", "executeWorkflow", lambda i, item: (0, {"ok": True})).link("Score lead", "Side")
        s.links["Score lead"]["main"][0].reverse()
        s.does[OWNER] = lambda i, item: REFUSES
    f, = tasks(qualification(tmp_path, build, on="", bad=(), several=False))
    assert f.recoverable and any("'Side' ran for this lead too" in e for e in f.evidence)


HUBSPOT = "https://api.hubapi.com/crm/v3/"


@pytest.mark.parametrize("method, url, no_task", [
    ("PATCH", HUBSPOT + "objects/contacts/{{ $json.id }}", True), ("PATCH", HUBSPOT + "objects/contacts/{{ $json.a ? '1/2' : $json.id }}?idProperty=email", True),
    ("PATCH", HUBSPOT + "objects/contacts/{{ $('Webhook').item.json.id }}", True), ("PATCH", HUBSPOT + "objects/contacts/{{ $('Create follow-up task').item.json.contact }}", True),
    ("POST", HUBSPOT + "objects/tickets?x={{ $json.id }}", True), ("PUT", HUBSPOT + "lists/12/memberships/add?c={{ $json.id }}", True), ("PUT", HUBSPOT + "lists/{{ $json.list }}/memberships/add", True),
    ("POST", "https://api.hubapi.com/{{ $json.path }}", False), ("POST", HUBSPOT + "{{ $json.path }}", False), ("POST", HUBSPOT + "objects{{ $json.path }}", False),
    ("POST", HUBSPOT + "objects/{{ $json.kind }}", False), ("POST", HUBSPOT + "objects/tasks?x={{ $json.id }}", False), ("POST", HUBSPOT + "objects/contacts{{ $json.rest }}", False)])
def test_an_address_with_an_expression_counts_unless_what_it_changes_is_known(tmp_path, method, url, no_task):
    w = qualification(tmp_path, lambda s: line(s).node("Mark", "httpRequest", lambda i, item: (0, {"id": "9"}), {"method": method, "url": "=" + url}).link(TASK_STEP, "Mark", out=1), bad=(1,), several=False)
    assert tasks(w)[0].recoverable is no_task


def test_an_error_workflow_is_named(tmp_path):
    w = qualification(tmp_path, line, on="", bad=(1,), several=False)
    assert not any("error workflow" in e for e in tasks(w)[0].evidence)
    w.n8n.executions["7001"]["workflowData"]["settings"] = {"errorWorkflow": "wf_failed_leads"}
    f, = tasks(w)
    assert f.recoverable and any("error workflow" in e for e in f.evidence)


@pytest.mark.parametrize("kind, parameters", [("httpRequest", {"method": "POST", "url": "={{ $env.HOOK }}"}), ("n8n-nodes-other.hubspotPlus", {})])
def test_a_fallback_that_hands_back_the_error_it_was_given_may_have_worked(tmp_path, kind, parameters):
    def build(s):
        straight(s)
        node = next(n for n in s.nodes if n["name"] == "Fallback")
        node.update(type=kind if "." in kind else f"n8n-nodes-base.{kind}", parameters=parameters, onError=ON)
        made = s.does["Fallback"]
        s.does["Fallback"] = lambda i, item: made(i, item) and (0, item)
    w = qualification(tmp_path, build, bad=(1,), several=False)
    f, = tasks(w)
    assert len(w.hubspot.tasks) == 1 and not f.recoverable and "'Fallback'" in f.reason


def test_a_fallback_that_hubspot_refused_too_made_nothing(tmp_path):
    def build(s):
        straight(s)
        next(n for n in s.nodes if n["name"] == "Fallback")["onError"] = ON
        s.does["Fallback"] = lambda i, item: (0, {"error": item["error"]})
    assert tasks(qualification(tmp_path, build, bad=(1,), several=False))[0].recoverable


@pytest.mark.parametrize("url", ["https://api.hubapi.com/crm/v3/objects/0-27", "https://api-na1.hubapi.com/automation/v4/webhook-triggers/4242/abc", "https://api.hubapi.com/crm/v3/objects/tasks/batch/create"])
def test_every_address_that_makes_a_task_counts(tmp_path, url):
    assert not tasks(qualification(tmp_path, straight, fallback={"method": "POST", "url": url}), 2)[0].recoverable


@pytest.mark.parametrize("kind, parameters", [
    ("set", {}), (AI + "chainLlm", {}), (AI + "openAi", {"resource": "text"}), (AI + "agent", {}), (AI + "informationExtractor", {}), ("executeWorkflow", {}),
    ("hubspot", {"resource": "engagement", "type": "call"}), ("httpRequest", {"method": "POST", "url": "={{ $env.API }}/score"})])
def test_what_stands_in_front_of_the_step_is_not_instead_of_it(tmp_path, kind, parameters):
    """The enrichment found nothing, the lead was qualified all the same, and then HubSpot refused the task. Nothing else can have made it."""
    def build(s):
        s.node("Enrich", "httpRequest", lambda i, item: (0, {**item, "error": {"message": "Not found", "httpCode": "404"}}), {"method": "GET", "url": "https://enrich.example.com"}, onError=ON)
        s.node("Qualified?", "if").node("Write the opener", kind, None, parameters).link("Score lead", "Enrich", "Qualified?", "Write the opener", *STEPS)
    w = qualification(tmp_path, build, on="", bad=(1,), several=False)
    f, = tasks(w)
    assert f.verification == INCOMPLETE and f.recoverable and not any("another way" in e for e in f.evidence)


@pytest.mark.parametrize("kind", [AI + "chainLlm", AI + "textClassifier", AI + "informationExtractor"])
def test_a_model_without_tools_makes_no_task(tmp_path, kind):
    w = qualification(tmp_path, lambda s: line(s).node("Explain", kind).link(TASK_STEP, "Explain", out=1))
    assert tasks(w, 2)[0].recoverable


def test_a_call_that_is_logged_is_no_task(tmp_path):
    w = qualification(tmp_path, lambda s: line(s).node("Log a call", "hubspot", None, {"resource": "engagement", "type": "call"}).link(TASK_STEP, "Log a call", out=1))
    assert tasks(w, 2)[0].recoverable


def test_the_steps_after_a_failure_that_come_anyway_are_not_another_way(tmp_path):
    """Whatever the IF says, both of its ways lead to the sub-workflow."""
    def build(s):
        line(s, "Failed?", "Log", "Report").node("Log", "set", lambda i, item: (0, {"text": "noted"})).node("Report", "executeWorkflow").link("Failed?", "Report", out=1)
    f, = tasks(qualification(tmp_path, build, ON), 2)
    assert f.recoverable and any("'Log'" in e and "'Report'" not in e for e in f.evidence)


def test_a_large_workflow_in_which_all_failed_is_read_in_seconds():
    s = Sim()
    names = [f"n{i}" for i in range(300)]
    for i, name in enumerate(names):
        s.node(name, "if" if i % 3 == 0 else "httpRequest", None, TASKS, onError=ON)
    for i, name in enumerate(names):
        s.link(name, names[(i + 1) % 300], names[(i * 7) % 300])
        s.link(name, names[(i * 13 + 5) % 300], names[i // 2], out=1)
    runs = {b: [{"executionStatus": "error", "error": {"message": "no"}, "startTime": 1, "source": [{"previousNode": a, "previousNodeOutput": o, "previousNodeRun": 0}], "data": {"main": [[{"json": {}}]] * 2}}]
            for a in names for o, w in enumerate(s.links[a]["main"]) for b in (x["node"] for x in w)}
    began = time.monotonic()
    assert _instead({n["name"]: n for n in s.nodes}, _links({"connections": s.links}), runs, {n: _step(n, r) for n, r in runs.items()})[0]
    assert time.monotonic() - began < 8


@pytest.mark.parametrize("source", [[], [None], [{}], [{"previousNode": "gone"}], [{"previousNode": TASK_STEP, "previousNodeRun": 99}]])
def test_a_record_that_does_not_say_where_it_came_from(tmp_path, source):
    """After a crash n8n leaves it out. Then every way that leads there counts."""
    w = qualification(tmp_path, straight, bad=(1,), several=False)
    raw = w.n8n.executions["7001"]
    raw["data"]["resultData"]["runData"]["Fallback"][0]["source"] = source
    e = normalize(raw, "n8n.example.com", one=True)
    assert e.readable and (source not in ([], [None], [{}]) or set(e.instead[TASK_STEP]) == {"Fallback"})


@pytest.mark.parametrize("lead", [1, 2])
@pytest.mark.parametrize("kind, parameters", [("code", {}), ("executeWorkflow", {}), ("splitOut", {}), ("googleSheets", {"operation": "read"})])
def test_always_output_data_does_not_hide_a_step_that_may_have_made_it(tmp_path, kind, parameters, lead):
    """n8n adds the empty item only when no lead at all had a result, so in a batch the node still keeps back who is fine."""
    def build(s):
        line(s, "Only failed", "Fallback").node("Only failed", kind, failures, parameters, alwaysOutputData=True)
    f, = tasks(qualification(tmp_path, build, ON, bad=(lead,)), lead)
    assert f.recoverable and any(e.startswith("please check: 'Fallback' ran for this lead too") for e in f.evidence)


@pytest.mark.parametrize("several", [True, False])
def test_in_a_loop_too_a_side_branch_is_named_for_a_step_that_did_not_run(tmp_path, several):
    def build(s):
        in_a_loop(s, "Loop").node("None yet?", "if").link(NEW, "None yet?", "Fallback", "Loop").link("None yet?", "Loop", out=1)
        s.links[NEW]["main"][0].reverse()
        s.does[OWNER] = lambda i, item: REFUSES
    for f in tasks(qualification(tmp_path, build, on="", bad=(), several=several)):
        assert f.recoverable and any("'Fallback' ran for this lead too" in e for e in f.evidence)


@pytest.mark.parametrize("rounds", [0, 1, 2])
@pytest.mark.parametrize("shape", ["asks again", "one round for each", "in the round"])
def test_what_runs_in_front_of_a_step_that_did_not_run_is_not_named(tmp_path, shape, rounds):
    def build(s):
        asked = []
        s.node("Enrich", "executeWorkflow").does[OWNER] = lambda i, item: REFUSES
        if shape == "asks again":
            s.node("Ready?", "if", lambda i, item: (0 if len(asked) >= rounds else asked.append(1) or 1, item)).node("Wait", "wait", None, {"amount": 1, "unit": "minutes"})
            s.link("Score lead", "Enrich", "Ready?", *STEPS).link("Ready?", "Wait", out=1).link("Wait", "Enrich")
        else:
            s.node("Loop", "splitInBatches").link("Score lead", "Loop").link("Loop", "Enrich", out=1).link("Enrich", *(["Loop"] if shape == "one round for each" else STEPS))
            s.link("Loop" if shape == "one round for each" else TASK_STEP, *(STEPS if shape == "one round for each" else ["Loop"]))
    f, = tasks(qualification(tmp_path, build, on="", bad=(), several=False))
    assert f.recoverable and not any("please check" in e for e in f.evidence)


def test_a_side_branch_is_named_also_when_only_another_lead_failed(tmp_path):
    """The partner is told about lead 2 only, and refuses. That stops the run for lead 1 too, for whom nothing failed."""
    def build(s):
        s.node("None yet?", "if").node("Hot?", "if", lambda i, item: (0 if i == 2 else 1, item)).node("Tell partner", "httpRequest", lambda i, item: REFUSES, HOOK)
        s.link("Score lead", NEW, "None yet?", "Fallback").link(NEW, "Hot?", "Tell partner").link(*STEPS)
    w = qualification(tmp_path, build, on="", bad=())
    for lead in (1, 2):
        f, = tasks(w, lead)
        assert len(w.tasks_of(1000 + lead)) == 1 and f.recoverable and any("'Fallback' ran for this lead too" in e for e in f.evidence)


@pytest.mark.parametrize("several", [True, False])
@pytest.mark.parametrize("refusals", [1, 2])
def test_a_step_that_was_tried_again_is_left_to_a_person_with_the_right_reason(tmp_path, refusals, several):
    lead = 2 if several else 1

    def build(s):
        tries, makes = [], s.does[TASK_STEP]
        s.does[TASK_STEP] = lambda i, item: (1, {"error": "HTTP 429"}) if i == lead and len(tries) < refusals and not tries.append(1) else makes(i, item)
        line(s).node("Wait", "wait", None, {"amount": 1, "unit": "minutes"}).link(TASK_STEP, "Wait", out=1).link("Wait", TASK_STEP)
    f, = tasks(qualification(tmp_path, build, bad=(), several=several), lead)
    assert not f.recoverable and f.human_required and f.verification == UNKNOWN and f"ran {refusals + 1} times" in f.reason
