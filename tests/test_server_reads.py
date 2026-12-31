"""What a person looks at before they decide: the review of a plan, the lists, and a policy's text and check."""
import json
import re
from datetime import timedelta

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
from batch_world import lead  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from server_world import ServerWorld  # noqa: E402

from dexraflow import ui  # noqa: E402
from dexraflow.recovery import cli  # noqa: E402
from dexraflow.recovery.batch import Batches  # noqa: E402
from dexraflow.recovery.ledger import APPROVED, WAITING  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
# What the command line calls each part. The console has its own headings, so only what comes after these has to be the same.
CALLED = ("Workflow", "Record", "Policy", "When planned", "Now", "Account", "Why it is needed", "What went wrong", "Side effects", "Reversible", "Outcome", "why", "not fixed", "It also requires", "Written all the same")


@pytest.fixture
def w(tmp_path):
    world = ServerWorld(tmp_path)
    yield world
    world.close()


@pytest.fixture
def c(w):
    return w.ready()


def get(who, path, status=200):
    r = who.call("GET", path)
    assert r.status_code == status, r.text
    return r.json()


def changed(text):
    return text.replace("max: 100", "max: 99")


def flat(x):
    """Every word in this answer, whatever it is in."""
    if isinstance(x, dict):
        return " | ".join(f"{k} {flat(v)}" for k, v in x.items())
    return " | ".join(map(flat, x)) if isinstance(x, (list, tuple)) else "" if x is None else str(x)


def left_out(lines, shown):
    """What the command line says here and `shown` does not."""
    shown, out = re.sub(r"\s+", " ", shown), []
    for line in lines:
        line = re.sub(r"\s+", " ", line).strip()
        label = next((x for x in CALLED if re.match(re.escape(x) + r"[: ]", line)), "")
        line = line[len(label):].lstrip(": ").strip()
        if line.rstrip(".") not in shown:
            out += [x for x in re.split(r"\. |; |: |, (?=lead )|(?<=\d), ", line) if x.strip(" .") and x.strip(" .") not in shown]
    return out


def said_by(lines):
    """The lines that carry something. A heading says only what comes below it, and the page has its own."""
    lines = [x for x in lines if x.strip()]
    heads = [x for x in lines if not x.startswith("  ")]
    return [x for x in lines if x not in heads] + [x for x in heads if x.startswith(("Dexraflow ", "Code of"))]


def shown_of(view):
    """What the console has to show: all but the raw body, which it does not read."""
    return flat({k: v for k, v in view.items() if k not in ("body", "batch", "plans")} | ({"plans": [{k: v for k, v in p.items() if k != "body"} for p in view["plans"]]} if "plans" in view else {}))


# ------------------------------------------------------------ the review
def test_a_plan_says_everything_that_the_command_line_shows(c):
    c.gtm.batch(1, fails=(1,), at="Update qualification")
    target = c.planned()
    view = get(c.approver, f"/v1/recovery/plans/{target}")
    p = c.ledger().plan(int(target[3:]))
    with ui.no_colour():
        lines = [x.replace("Code of exactly this plan: ", "") for x in said_by(cli.proposal(p))]
    assert len(lines) > 12 and not left_out(lines, shown_of(view))
    for gone in ("workflow", "record", "policy", "changes", "worked", "safe", "fix_in_n8n", "scope"):          # and the comparison sees each of them
        assert left_out(lines, shown_of(view | {"review": {k: v for k, v in view["review"].items() if k != gone}, "execution": ""})), gone
    for gone in ("writes", "why", "cause", "evidence", "side_effects", "reversible"):
        less = view["review"] | {"changes": [{k: v for k, v in x.items() if k != gone} for x in view["review"]["changes"]]}
        assert left_out(lines, shown_of(view | {"review": less})), gone


def test_a_batch_says_everything_that_the_command_line_shows(c):
    c.gtm.batch(5, fails=(2, 3, 5), leads=[lead(1), lead(2), lead(3, status="unheard of"), lead(4), lead(5, email="")])
    target = c.planned()
    view = get(c.approver, f"/v1/recovery/batches/{target}")
    ledger = c.ledger()
    many = Batches(type("Engine", (), {"ledger": ledger})())
    b = ledger.batch(int(target[3:]))
    plans = many.plans(b)
    with ui.no_colour():
        lines = [x.replace("Code of exactly these plans, those that wait: ", "") for x in said_by(cli.batch_proposal(b, plans, many.code(b)[0], many.written(plans)))]
    assert b["others"] and len(lines) > 20 and not left_out(lines, shown_of(view))
    for gone in ("workflow", "account", "when_planned", "now", "not_recovered", "safe", "fix_in_n8n", "scope"):       # `kinds` is at each change too
        assert left_out(lines, shown_of(view | {"review": {k: v for k, v in view["review"].items() if k != gone}, "execution": "", "counts": {}, "without_plan": []})), gone
    assert [p["review"]["changes"] for p in view["plans"]] and all("safe" not in p["review"] for p in view["plans"])            # what holds for all of them is said once


def test_the_warning_about_the_last_moment_is_there(c):
    c.gtm.batch(1, fails=(1,))
    r = get(c.approver, f"/v1/recovery/plans/{c.planned()}")["review"]
    assert "HubSpot has no conditional write, so a change in the moment between that last check and the write would not be seen." in r["safe"]
    assert r["writes_to"] == ["HubSpot"] and "does not resume or change the n8n workflow" in r["scope"] and r["fix_in_n8n"] and r["changes"][0]["cause"]


def test_until_when_a_plan_waits(w, c):
    c.gtm.batch(1, fails=(1,))
    target = c.planned()
    made = get(c.approver, f"/v1/recovery/plans/{target}")
    assert made["status"] == WAITING and made["expires_at"] == (c.gtm.now + timedelta(hours=24)).isoformat() and made["expired"] is False
    c.gtm.now += timedelta(hours=25)
    late = get(c.approver, f"/v1/recovery/plans/{target}")
    assert late["status"] == WAITING and late["expired"] is True                # the ledger notes it only when somebody tries, and the page must not say that it still waits
    assert get(c.approver, "/v1/recovery/plans")["plans"][0]["expired"] is True


def test_an_approval_ends_when_the_approver_said(c):
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    assert c.approver.approve(target, minutes=30).status_code == 200
    view = get(c.approver, f"/v1/recovery/batches/{target}")
    p = view["plans"][0]
    assert p["status"] == APPROVED and p["expires_at"] == p["approval"]["expires_at"] and not p["expired"] and view["expires_at"] is None and view["code"] == ""
    c.gtm.now += timedelta(minutes=31)
    assert get(c.approver, f"/v1/recovery/batches/{target}")["plans"][0]["expired"] is True


def test_a_purged_plan_still_has_an_answer(w, c):
    from dexraflow.server import worker as W
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    c.approver.call("POST", f"/v1/recovery/batches/{target}/reject", {"why": "made-up"})
    assert W.purge(w.pg.worker, w.pg.schema, c.tenant, 90, lambda: c.gtm.now + timedelta(days=200)) > 0
    view = get(c.approver, f"/v1/recovery/batches/{target}")
    assert [p["review"]["purged"] for p in view["plans"]] == [True] * 3 and "@example.com" not in json.dumps(view)
    assert get(c.approver, f"/v1/recovery/plans/{view['plans'][0]['id']}")["review"] == {"purged": True, "changes": [], "not_fixed": []}


# ------------------------------------------------------------ the lists
def test_the_list_of_batches_has_pages(c):
    for eid in ("7001", "7002", "7003"):
        c.gtm.batch(3, eid=eid, fails=(2, 3), leads=[lead(int(f"{eid[-1]}{i}")) for i in range(1, 4)])
        c.planned(eid)
    first = get(c.operator, "/v1/recovery/batches?limit=2")
    assert [b["id"] for b in first["batches"]] == ["RB-3", "RB-2"] and first["next"] == 2
    rest = get(c.operator, f"/v1/recovery/batches?limit=2&before={first['next']}")
    assert [b["id"] for b in rest["batches"]] == ["RB-1"] and rest["next"] is None
    assert get(c.operator, "/v1/recovery/batches?limit=3")["next"] is None      # exactly full is not more
    one = first["batches"][0]
    assert one["waiting"] == 3 and one["progress"] == {WAITING: 3} and one["leads"] == 3 and one["execution"] == "7003" and one["expires_at"]
    c.approver.call("POST", "/v1/recovery/batches/RB-3/reject", {})
    assert [b["id"] for b in get(c.operator, "/v1/recovery/batches?waiting=true")["batches"]] == ["RB-2", "RB-1"]
    c.gtm.now += timedelta(hours=25)                                            # nobody can approve them any more
    assert get(c.operator, "/v1/recovery/batches?waiting=true")["batches"] == []
    assert get(c.operator, "/v1/recovery/batches")["batches"][1]["progress"] == {"expired": 3}


def test_plans_without_a_batch_can_be_listed_alone(c):
    c.gtm.batch(3, fails=(2, 3))
    c.planned()
    c.gtm.batch(1, eid="7002", fails=(1,), leads=[lead(9)])
    single = c.planned("7002")
    assert [p["id"] for p in get(c.operator, "/v1/recovery/plans?alone=true")["plans"]] == [single] and len(get(c.operator, "/v1/recovery/plans")["plans"]) == 4


def test_a_job_is_found_again_without_its_number(c):
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    c.approver.approve(target)
    done = c.apply(target)
    found = get(c.operator, f"/v1/jobs?kind=apply&target={target}")["jobs"]
    assert [j["id"] for j in found] == [done["id"]] and "leads" not in found[0] and found[0]["status"] == "finished"
    assert all(j["kind"] == "plan" for j in get(c.operator, "/v1/jobs?kind=plan")["jobs"]) and get(c.operator, "/v1/jobs?status=failed")["jobs"] == []
    every = get(c.operator, "/v1/jobs")
    first = get(c.operator, "/v1/jobs?limit=1")
    assert first["next"] == first["jobs"][0]["id"] and every["next"] is None
    assert [j["id"] for j in get(c.operator, f"/v1/jobs?limit=200&before={first['next']}")["jobs"]] == [j["id"] for j in every["jobs"]][1:]


def test_the_list_of_jobs_holds_no_value_of_a_lead(c):
    c.gtm.batch(3, fails=(2, 3))
    looked = c.job(c.operator, "/v1/recovery/inspect", {"policy": c.policy, "execution": "7001"})
    assert looked["result"]["leads"]
    (listed,) = get(c.operator, "/v1/jobs?kind=inspect")["jobs"]
    assert "leads" not in listed["result"] and "example.com" not in json.dumps(listed)


@pytest.mark.parametrize("path", ["/v1/jobs?status=made-up", "/v1/jobs?limit=0", "/v1/jobs?limit=201", "/v1/jobs?before=0", "/v1/jobs?kind=DROP%20TABLE", "/v1/recovery/batches?limit=1000", "/v1/recovery/batches?before=x"])
def test_a_list_refuses_what_it_does_not_know(c, path):
    assert get(c.operator, path, 400)["reason"] == "not_readable"


@pytest.mark.parametrize("target", ["RB-99", "RP-99", "x", "RB-1' or 1=1"])
def test_jobs_of_something_that_is_not_there(c, target):
    get(c.operator, f"/v1/jobs?target={target}", 404)


# ------------------------------------------------------------ a policy
def test_a_policy_with_its_text_and_versions(c):
    text = c.gtm.path.read_text()
    now = get(c.operator, f"/v1/policies/{c.policy}")
    assert now["text"] == text and now["enabled"] and len(now["versions"]) == 1 and now["versions"][0]["by"].startswith("Al Invented") and now["open_plans"] == 0
    c.gtm.batch(3, fails=(2, 3))
    c.planned()
    assert get(c.operator, f"/v1/policies/{c.policy}")["open_plans"] == 3
    c.admin.call("POST", "/v1/policies", {"text": changed(text)})
    c.admin.call("POST", f"/v1/policies/{c.policy}/disable")
    after = get(c.operator, f"/v1/policies/{c.policy}")
    assert [v["enabled"] for v in after["versions"]][0] is False and not after["enabled"] and after["version"] == after["versions"][0]["version"] and after["versions"][-1]["version"] == now["version"]
    get(c.operator, "/v1/policies/not_there", 404)


def test_a_check_says_what_storing_would_do_and_stores_nothing(w, c):
    text = c.gtm.path.read_text()
    c.gtm.batch(3, fails=(2, 3))
    c.planned()

    def rows():
        return w.pg.sql("select (select count(*) from policy_versions), (select count(*) from audit_log), (select count(*) from jobs)")

    def check(t):
        return c.admin.call("POST", "/v1/policies/check", {"text": t}).json()
    before = rows()
    assert check(text) == {"ok": True, "name": c.policy, "problems": [], "open_plans": 0}               # the same text is no new version
    assert check(changed(text))["open_plans"] == 3
    wrong = check(text.replace("mode: approval_required", "mode: by_itself"))
    assert not wrong["ok"] and wrong["problems"][0]["field"] == "mode" and text.splitlines()[wrong["problems"][0]["line"] - 1].startswith("mode") and wrong["problems"][0]["message"]
    assert check("[" * 5000)["problems"]
    assert rows() == before and get(c.operator, f"/v1/policies/{c.policy}")["open_plans"] == 3


def test_a_check_costs_as_much_as_storing(w, c):
    big = "# " + "x" * 60_000
    w.settings.a_minute = 100
    w.settings._seen.clear()
    seen = [c.admin.call("POST", "/v1/policies/check", {"text": big}).status_code for _ in range(4)]
    assert seen[0] == 200 and seen[-1] == 429
    assert c.admin.call("GET", "/v1/me").headers["Retry-After"] == "2"


def test_a_check_has_the_size_limit_of_a_policy(c):
    r = c.admin.call("POST", "/v1/policies/check", {"text": "#" + "\u00e9" * 40_000})          # under it in characters, over it in bytes
    assert r.status_code == 413 and r.json()["reason"] == "too_large"


def test_who_may_look_and_who_may_check(c):
    for who in (c.operator, c.approver):
        assert who.call("POST", "/v1/policies/check", {"text": "x"}).status_code == 403
    for path in ("/v1/jobs", "/v1/recovery/batches", f"/v1/policies/{c.policy}"):
        assert c.world.call(None, "GET", path).status_code == 401
        assert c.world.call(c.operator.token(), "GET", path).status_code == 200


def test_another_customer_sees_nothing_of_it(w, c):
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    other = w.ready("Another made-up customer", ("policy: ", "policy: other_"))
    assert get(other.operator, "/v1/recovery/batches")["batches"] == [] and all(j["request"].get("policy") != c.policy for j in get(other.operator, "/v1/jobs")["jobs"])
    get(other.operator, f"/v1/policies/{c.policy}", 404)
    get(other.operator, f"/v1/jobs?target={target}", 404)
    assert other.admin.call("POST", "/v1/policies/check", {"text": c.gtm.path.read_text()}).json()["open_plans"] == 0        # not a word about the plans of somebody else
