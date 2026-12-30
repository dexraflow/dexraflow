"""The SDK and the approver's command line, against the real API with a real worker behind it."""
import json
import threading

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
import requests  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from server_world import ISSUER, ServerWorld  # noqa: E402

from dexraflow import client as sdk  # noqa: E402
from dexraflow import remote  # noqa: E402
from dexraflow.client import Dexraflow  # noqa: E402
from dexraflow.errors import DexraflowError  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
HERE = "https://dexraflow.test"


class Wire:
    """`requests`, as far as the SDK uses it, on top of the test client. `lose` drops answers after the server did its work."""

    def __init__(self, world):
        self.w, self.lose, self.sent = world, 0, []

    def request(self, method, url, json=None, params=None, headers=None, timeout=None, allow_redirects=None, data=None):
        assert allow_redirects is False
        r = self.w.client.request(method, url.removeprefix(HERE), json=json, params=params, headers=headers)
        self.sent.append((method, url.removeprefix(HERE), headers.get("Idempotency-Key"), r.status_code))
        if self.lose:
            self.lose -= 1
            raise requests.ConnectionError("the answer was lost")
        return r


@pytest.fixture
def w(tmp_path):
    world = ServerWorld(tmp_path)
    yield world
    world.close()


@pytest.fixture
def c(w):
    out = w.ready()
    w.work()
    return out


def program(w, c, wire=None):
    return Dexraflow(HERE, api_key=w.admin.add_key(c.tenant, c.operator.id, "a program", ["viewer", "operator"]), session=wire or Wire(w), sleep=lambda s: None)


def person(w, who):
    return Dexraflow(HERE, token=who.token(), session=Wire(w))


def waits(w, job, **more):
    """Wait as a caller would, with a worker at work."""
    t = threading.Thread(target=w.work)
    t.start()
    try:
        return job.wait(timeout=60, **more)
    finally:
        t.join()


def test_the_example_of_the_proposal(w, c, capsys):
    c.gtm.batch(4, fails=(2, 3))
    dx = program(w, c)
    found = waits(w, dx.recovery.plan(policy=c.policy, execution="7001"))
    assert found.approve_with.startswith("RB-") and [p.lead for p in found.plans] == [1, 2, 3, 4] and all(a.label for p in found.plans for a in p.actions)
    assert dx.recovery.waiting() == [found.approve_with] and not c.gtm.hubspot.writes
    said = []
    assert remote.approve(found.approve_with, str(c.approver.key), out=said.append, ask=lambda q: found.approve_with, client=person(w, c.approver), now=w.now) == 0
    text = "\n".join(said)
    assert "Create the follow-up task" in text and "Follow up with the new lead" in text and "Sam Sample" in text and not c.gtm.hubspot.writes
    seen = []
    result = waits(w, dx.recovery.apply(found.approve_with), tell=lambda j: seen.append(j["status"]))
    assert result.all_good and [x.status for x in result.leads] == ["recovered"] * 4 and seen[-1] == "finished"
    assert {a.outcome for x in result.leads for a in x.actions} == {"recovered"}
    events = list(dx.recovery.history(found.approve_with))
    assert events and [e["id"] for e in events] == sorted((e["id"] for e in events), reverse=True)
    assert dx.recovery.operation(found.plans[0].actions[0].operation)["attempts"]
    assert {x["service"] for x in dx.connectors()} == {"n8n", "hubspot", "lemlist"} and dx.me()["program"]


def test_a_lost_answer_does_not_make_a_second_job(w, c):
    c.gtm.batch(2, fails=(2,))
    wire = Wire(w)
    dx, wire.lose = program(w, c, wire), 2
    job = dx.recovery.plan(policy=c.policy, execution="7001")
    posts = [s for s in wire.sent if s[0] == "POST"]
    assert len(posts) == 3 and len({s[2] for s in posts}) == 1 and w.pg.sql("select count(*) from jobs where kind = 'plan'")[0][0] == 1
    waits(w, job)
    wire.lose = 99
    with pytest.raises(sdk.Unavailable) as e:
        dx.me()
    assert e.value.retryable and "lost" not in str(e.value)


def test_an_approval_is_not_sent_twice_by_itself(w, c):
    c.gtm.batch(2, fails=(2,))
    target = c.planned()
    wire = Wire(w)
    wire.lose = 1
    dx = Dexraflow(HERE, token=c.approver.token(), session=wire, sleep=lambda s: None)
    dx.recovery._c._s.lose = 0
    code = dx.recovery.batch(target).code
    wire.lose = 1
    body = c.approver.signed(target, code)
    with pytest.raises(sdk.Unavailable):
        dx.recovery.approve(target, **body)
    assert dx.recovery.approve(target, **body)["id"] == target                # and by hand it is safe


def test_each_refusal_is_an_error_of_its_own(w, c):
    dx, admin = program(w, c), person(w, c.admin)
    cases = [(sdk.NotFound, lambda: dx.recovery.get("RP-9999")), (sdk.NotAllowed, lambda: dx.policies.store("x")), (sdk.NotAllowed, lambda: dx.recovery.approve("RP-1", "a", "b")),
             (sdk.Invalid, lambda: admin.policies.store("policy: x\nnonsense: 1\n")), (sdk.NotReadable, lambda: dx.recovery.plan("a", "../../x")), (sdk.NotFound, lambda: dx.jobs.get(999)),
             (sdk.NotSignedIn, lambda: Dexraflow(HERE, api_key="dxk_1_1_" + "a" * 43, session=Wire(w)).me())]
    for kind, call in cases:
        with pytest.raises(kind) as e:
            call()
        assert e.value.code.startswith("DX") and e.value.request_id.startswith("req_") and not e.value.retryable
    with pytest.raises(sdk.Invalid) as e:
        admin.policies.store("policy: x\nnonsense: 1\n")
    assert e.value.problems and e.value.problems[0]["message"]


def test_a_failed_job_is_an_error_and_a_slow_one_goes_on(w, c):
    dx = program(w, c)
    with pytest.raises(sdk.ApiError) as e:
        waits(w, dx.recovery.plan(policy=c.policy, execution="404404"))
    assert e.value.code == "DX603"
    c.gtm.batch(2, fails=(2,))
    job = dx.recovery.plan(policy=c.policy, execution="7001")
    with pytest.raises(sdk.TookTooLong):
        job.wait(timeout=0.1)
    assert job.cancel().status == "cancelled"


def test_the_sdk_sends_its_key_only_to_a_safe_address(monkeypatch):
    for bad in ("http://dexraflow.example.com", "ftp://x", "", "https://u:p@example.com", "https://example.com/?a=1", "example.com"):
        with pytest.raises(DexraflowError):
            Dexraflow(bad, api_key="dxk_1_1_made-up")
    monkeypatch.delenv("DEXRAFLOW_API_KEY", raising=False)
    with pytest.raises(DexraflowError):
        Dexraflow(HERE)


# ------------------------------------------------------------ the approver's side
def test_the_server_cannot_show_one_plan_and_have_another_one_signed(w, c):
    """It sends a harmless plan with the code of the real one. What is signed is the code of what was shown, so the real one is not approved."""
    c.gtm.batch(2, fails=(2,))
    target = c.planned()
    wire = Wire(w)
    ask = wire.request

    def lies(method, url, **kw):
        r = ask(method, url, **kw)
        if method == "GET" and "/batches/" in url:
            said = json.loads(json.dumps(r.json()).replace("Follow up with the new lead", "Something harmless"))
            r.json = lambda: said
        return r
    wire.request = lies
    said = []
    with pytest.raises(sdk.Conflict):
        remote.approve(target, str(c.approver.key), out=said.append, ask=lambda q: target, client=Dexraflow(HERE, token=c.approver.token(), session=wire), now=w.now)
    assert "Something harmless" in "\n".join(said) and not c.approvals()


def test_nothing_is_signed_without_a_yes(w, c, monkeypatch):
    c.gtm.batch(2, fails=(2,))
    target = c.planned()
    monkeypatch.setattr("dexraflow.approval.sign", lambda *a: pytest.fail("it signed"))
    for answer in ("", "y", "yes", "RB-2", "RP-1001"):
        assert remote.approve(target, str(c.approver.key), out=lambda s: None, ask=lambda q: answer, client=person(w, c.approver), now=w.now) == 1
    with pytest.raises(DexraflowError):
        remote.approve(target)                                                # no terminal, so no person
    assert not c.approvals()


def test_login_with_a_code_in_the_browser(w, c, tmp_path, monkeypatch):
    monkeypatch.setenv("DEXRAFLOW_LOGIN_FILE", str(tmp_path / "me" / "login.json"))
    wire, polls, sent = Wire(w), [], []
    own = wire.request

    class Answer:
        def __init__(self, said):
            self.said, self.status_code, self.headers = said, 200, {}

        def json(self):
            return self.said

    def request(method, url, **kw):
        if not url.startswith(ISSUER):
            kw.setdefault("headers", {})
            return own(method, url, **kw)
        sent.append(kw.get("data"))
        if url.endswith("openid-configuration"):
            return Answer({"issuer": ISSUER, "device_authorization_endpoint": f"{ISSUER}/device", "token_endpoint": f"{ISSUER}/token"})
        if url.endswith("/device"):
            return Answer({"device_code": "secret-device-code", "user_code": "WDJB-MJHT", "verification_uri": f"{ISSUER}/activate", "interval": 1, "expires_in": 60})
        polls.append(1)
        return Answer({"error": ["authorization_pending", "slow_down"][len(polls) - 1]} if len(polls) < 3 else {"access_token": c.approver.token(), "expires_in": 600})
    wire.request = request
    said, slept = [], []
    assert remote.login(HERE, out=said.append, session=wire, sleep=slept.append) == 0
    assert "WDJB-MJHT" in said[0] and "Sam Sample" in said[1] and slept == [1, 1, 6] and "secret-device-code" not in "".join(said)
    file = tmp_path / "me" / "login.json"
    assert file.stat().st_mode & 0o077 == 0 and remote.saved()["server"] == HERE
    assert [remote.saved()[k] for k in ("customer", "person")] == [c.tenant, f"p{c.approver.id}"]
    remote.logout(out=said.append)
    assert not file.exists()
    with pytest.raises(DexraflowError):
        remote.saved()


def test_the_sdk_knows_every_address_of_the_api(w):
    """The API's own description, compared with what the SDK can ask for."""
    import inspect
    source = inspect.getsource(sdk) + inspect.getsource(remote)
    missing = [p for p in w.client.app.openapi()["paths"] if p != "/v1/executions/events" and p.replace("/v1/recovery/plans/{target}", "").replace("/v1/recovery/batches/{target}", "").split("{")[0].rstrip("/") not in source]
    assert not missing, missing
