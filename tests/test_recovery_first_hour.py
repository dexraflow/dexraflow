"""What a person meets in the first hour: n8n's own words for a refusal, a policy file that is not there, two policies, a wrong workflow id."""
import pytest
from recovery_world import NODES, T0, World

from dexraflow.recovery import classify as c
from dexraflow.recovery.model import INCOMPLETE, TASK, UPDATE
from dexraflow.recovery.n8n import normalize

TOO_MANY = "The service is receiving too many requests from you"


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


# ---------------------------------------------------------------- n8n's sentence for HTTP 429
@pytest.mark.parametrize("error", [{"!error": {"message": TOO_MANY}}, {"error": TOO_MANY}, {"error": {"message": TOO_MANY, "description": "You have reached your secondly limit."}}])
@pytest.mark.parametrize("kind", ["", UPDATE, TASK])
def test_hubspots_refusal_is_known_by_n8ns_sentence(w, error, kind):
    step = normalize(w.ran(failing=error), "n8n.example.com").step("Update qualification")
    assert step.error.http_status is None and c.classify_step(step, kind) == (c.RATE_LIMIT, False)


def test_a_run_that_went_on_after_hubspots_refusal_is_repaired(w):
    w.edit("  connector: n8n\n", "  connector: n8n\n  check_successful: true\n")
    w.ran(failing={"error": TOO_MANY}, status="success")
    (r,), _ = w.engine(writes=False).detect(w.policy, 24, 50, True)
    assert {(f.verification, f.failure_class, f.recoverable) for f in r.findings} == {(INCOMPLETE, c.RATE_LIMIT, True)}


def test_a_doubt_stays_when_n8n_tried_more_than_once_or_says_more_than_the_sentence(w):
    e = w.ran(failing={"!error": {"message": TOO_MANY}})
    next(n for n in e["workflowData"]["nodes"] if n["name"] == NODES[4])["retryOnFail"] = True
    assert c.classify_step(normalize(e, "n8n.example.com").step(NODES[4]), TASK) == (c.RATE_LIMIT, True)
    for said, status in ((f"Script stopped. {TOO_MANY}", None), (TOO_MANY, "502")):
        e = w.ran(failing={"!error": {"message": said, **({"httpCode": status} if status else {})}}, started=T0)
        assert c.classify_step(normalize(e, "n8n.example.com").step(NODES[4]), TASK)[1]
