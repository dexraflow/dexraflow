"""`workflow.expect_run_every_hours` on the server: its look says it too, and a policy never holds a line that nobody checks."""
import json
from datetime import timedelta

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
from pg_server import owner_dsn  # noqa: E402
from server_world import ServerWorld  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")


@pytest.fixture
def w(tmp_path):
    world = ServerWorld(tmp_path)
    yield world
    world.close()


def test_the_look_of_the_server_says_that_the_workflow_did_not_run(w):
    c = w.ready()
    c.gtm.edit("  connector: n8n\n", "  connector: n8n\n  expect_run_every_hours: 24\n")
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()}).status_code == 201

    def look():
        w.pg.sql("update jobs set not_before = clock_timestamp()")
        w.work()
        return next(p["last_look"] for p in c.operator.call("GET", "/v1/policies").json()["policies"] if p["last_look"])
    assert "cannot be told" in look()["quiet"] and look()["problem"] == ""            # the look itself went well
    c.gtm.batch(2)
    run = c.gtm.n8n.executions["7001"]
    run.update(status="success", finished=True)
    assert look()["quiet"] == look()["problem"] == ""
    run["startedAt"] = (c.gtm.now - timedelta(hours=30)).isoformat()
    said = look()["quiet"]
    assert said.startswith("No run started in the last 24 hours") and "example.com" not in json.dumps(said)


def test_the_look_of_the_server_says_that_n8n_knows_no_run_of_the_workflow(w):
    """Most often a wrong `workflow.id`. An empty look would read as "nothing was found undone"."""
    c = w.ready()
    c.gtm.batch(2)
    text = c.gtm.path.read_text(encoding="utf-8")

    def look(policy):
        assert c.admin.call("POST", "/v1/policies", {"text": policy}).status_code == 201
        w.pg.sql("update jobs set not_before = clock_timestamp()")
        while w.work():
            pass
        return next(p["last_look"] for p in c.operator.call("GET", "/v1/policies").json()["policies"] if p["last_look"])
    wrong = look(text.replace("id: lead_qualification", "id: lead_qualfication"))
    assert wrong["problem"] == "" and "no execution of a workflow with the id lead_qualfication" in wrong["quiet"] and "So nothing was checked" in wrong["quiet"]
    assert look(text + "# the right id again\n")["quiet"] == ""
