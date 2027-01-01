"""The SDK and the approver's command line, against the real API with a real worker behind it."""
import json
import os
import threading

import pytest

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
import requests  # noqa: E402
from batch_world import lead  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from server_world import ISSUER, ServerWorld, ssh_key  # noqa: E402
from test_recovery_only_when import score_and_task  # noqa: E402

from dexraflow import client as sdk  # noqa: E402
from dexraflow import remote  # noqa: E402
from dexraflow.client import Dexraflow  # noqa: E402
from dexraflow.errors import DexraflowError, render  # noqa: E402
from dexraflow.server import db  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
HERE = "https://dexraflow.test"


class Wire:
    """`requests`, as far as the SDK uses it, on top of the test client. `lose` drops answers after the server did its work."""

    def __init__(self, world):
        self.w, self.lose, self.sent = world, 0, []

    def request(self, method, url, json=None, params=None, headers=None, timeout=None, allow_redirects=None, data=None, auth=None):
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


def test_a_program_sees_which_fields_a_plan_leaves_as_they_are(w):
    c = w.ready()
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text().replace("{expected_from: source.status", "{expected_from: source.status, when_empty: leave_out")}).status_code == 201
    c.gtm.batch(2, fails=(1, 2), leads=[lead(1), lead(2, status=None)])
    w.work()
    plans = [program(w, c).recovery.get(f"RP-{p['id']}") for p in c.ledger().plans()]
    assert {p.lead: p.left_out for p in plans} == {1: [], 2: ["qualification_status"]}


def test_a_program_sees_what_is_not_due_for_a_lead(w):
    c = w.ready()
    score_and_task(c.gtm, "warm")
    assert c.admin.call("POST", "/v1/policies", {"text": c.gtm.path.read_text()}).status_code == 201
    job = c.job(c.operator, "/v1/recovery/plans", {"policy": "hot_leads", "execution": "7001"})
    p = program(w, c).recovery.get(job["result"]["approve_with"])
    assert p.not_due == ["Create the follow-up task"] and p.not_fixed == [] and "not_due" in sdk.GOOD
    assert p.raw["review"]["not_due"] == [{"label": "Create the follow-up task", "why": "only when source.tier is hot (here: \"warm\"). Decided in n8n at 'Hot?'."}]


def test_the_command_that_the_console_shows_finds_the_key_of_the_guide(w, monkeypatch, tmp_path):
    """docs/recovery/onboarding.md makes ~/.ssh/dexraflow_approver, and the approver can have a key for other things too."""
    c = w.ready(edit=("approval_expiry_minutes: 30", "approval_expiry_minutes: 120"))
    w.work()
    c.gtm.batch(2, fails=(2,))
    target = waits(w, program(w, c).recovery.plan(policy=c.policy, execution="7001")).approve_with
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    ssh = tmp_path / "home" / ".ssh"
    ssh.mkdir(parents=True)
    ssh_key(ssh, "id_ed25519").rename(ssh / "id_ed25519")
    (ssh / "id_ed25519.key.pub").rename(ssh / "id_ed25519.pub")
    said = []

    def approve(**more):
        return remote.approve(target, out=said.append, ask=lambda q: (said.append(q), target)[1], client=person(w, c.approver), now=w.now, **more)
    with pytest.raises(DexraflowError, match="not one of the key"):
        approve()
    (ssh / "dexraflow_approver").write_bytes(c.approver.key.read_bytes())
    (ssh / "dexraflow_approver").chmod(0o600)
    (ssh / "dexraflow_approver.pub").write_bytes(c.approver.key.with_name(c.approver.key.name + ".pub").read_bytes())
    said.clear()
    assert approve() == 0 and sum("for 120 minutes" in x for x in said) == 2                 # as long as the policy says, and not 30 for everybody
    assert w.pg.sql("select count(*) from recovery_plans where status = 'approved'")[0][0] == 2                 # one for each lead


def test_the_command_says_which_key_it_signs_with(w, monkeypatch, tmp_path):
    """An approver of two servers has the key of the guide for one of them, and ~/.ssh/id_ed25519 is registered at the other. They were told only that the key is wrong."""
    c = w.ready()
    w.work()
    c.gtm.batch(1, fails=(1,))
    target = waits(w, program(w, c).recovery.plan(policy=c.policy, execution="7001")).approve_with
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    ssh = tmp_path / "home" / ".ssh"
    ssh.mkdir(parents=True)
    ssh_key(ssh, "other").rename(ssh / "dexraflow_approver")
    said = []

    def approve(key=""):
        said.clear()
        return remote.approve(target, key, out=said.append, ask=lambda q: (said.append(q), target)[1], client=person(w, c.approver), now=w.now)
    with pytest.raises(DexraflowError, match="not one of the key") as e:
        approve()
    assert e.value.reason == "wrong_signature" and str(ssh / "dexraflow_approver") in e.value.fix and "--signing-key" in e.value.fix
    for key, file in (("", ssh / "dexraflow_approver"), (str(c.approver.key), c.approver.key)):
        if key:
            assert approve(key) == 0
        assert next(i for i, x in enumerate(said) if str(file) in x) < next(i for i, x in enumerate(said) if x.startswith("Approve exactly this"))


@pytest.mark.parametrize("leads", [1, 2])
def test_approving_again_after_the_audit_log_failed_leaves_its_line(w, c, monkeypatch, leads):
    """The approval was stored without it. The command then found nothing that waits, and sent nothing: no line, for good."""
    c.gtm.batch(leads, fails=range(1, leads + 1))
    target = waits(w, program(w, c).recovery.plan(policy=c.policy, execution="7001")).approve_with
    run, left = db.Connection._run, [1]

    def broken(self, sql, args=()):
        if left and "insert into audit_log" in sql:
            left.pop()
            raise psycopg2.OperationalError("made up")
        return run(self, sql, args)
    monkeypatch.setattr(db.Connection, "_run", broken)

    def approve():
        return remote.approve(target, str(c.approver.key), out=lambda s: None, ask=lambda q: target, client=person(w, c.approver), now=w.now)

    def noted():
        return w.pg.sql("select who, about from audit_log where what = 'approved'")
    with pytest.raises(sdk.Unavailable):
        approve()
    assert not left and noted() == [] and {p["status"] for p in c.ledger().plans()} == {"awaiting_approval"}
    assert approve() == 0 and noted() == [(f"{c.approver.name} [p{c.approver.id}]", target)] and {p["status"] for p in c.ledger().plans()} == {"approved"}


@pytest.mark.parametrize("name, shown", [("odd\x1b[2J\x1b[Hname\u202e\nApproved", r"odd\x1b[2J\x1b[Hname\u202e\nApproved"), (os.fsdecode(b"odd\xff"), r"odd\udcff")])
def test_the_name_of_the_key_file_cannot_act_on_the_terminal(w, c, tmp_path, monkeypatch, name, shown):
    """It stands between the plan and the question. And a name that is no text ended the command there."""
    c.gtm.batch(1, fails=(1,))
    target, said = waits(w, program(w, c).recovery.plan(policy=c.policy, execution="7001")).approve_with, []
    monkeypatch.setattr(remote.approval, "sign", lambda text, file, sign=remote.approval.sign: sign(text, other) if file == tmp_path / name else 1 / 0)        # not every disk takes such a name
    other = ssh_key(tmp_path, "other")
    with pytest.raises(DexraflowError, match="not one of the key") as e:
        remote.approve(target, str(tmp_path / name), out=said.append, ask=lambda q: target, client=person(w, c.approver), now=w.now)
    assert f"  with the key {tmp_path}/{shown}" in said and f"{tmp_path}/{shown}. Name" in e.value.fix
    "".join([*said, render(e.value)]).encode()                  # it can be printed


@pytest.mark.parametrize("name, shown", [("odd\x1b[2J\u202e\nRP-1001 is approved by Sam Sample.", r"odd\x1b[2J\u202e\nRP-1001 is approved by Sam Sample."), (os.fsdecode(b"odd\xff"), r"odd\udcff")])
def test_the_name_of_a_key_file_that_cannot_sign_is_spelled_out_too(tmp_path, name, shown):
    """There is no such file. With a line break in its name the error looked like a success."""
    with pytest.raises(DexraflowError) as e:
        remote.approval.sign("made up", tmp_path / name)
    assert f"could not be signed with {tmp_path}/{shown}" in render(e.value) and render(e.value).encode()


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
    with pytest.raises(DexraflowError):
        remote.login("http://dexraflow.test")

    # Later another server answers at the same address. A logout does not make this one forget which it was.
    from dexraflow import approval
    ours, theirs = w.identity, "00000000-0000-4000-8000-000000000000"
    for other in ((theirs, ours[1]), (ours[0], "production"), ("", "")):
        polls.clear()
        w.settings.server = other
        with pytest.raises(DexraflowError) as e:
            remote.login(HERE, out=said.append, session=wire, sleep=slept.append)
        assert e.value.code == "DX601" and not file.exists()
    assert approval.SERVER.fullmatch(theirs)
    polls.clear()
    w.settings.server = ours
    assert remote.login(HERE, out=said.append, session=wire, sleep=slept.append) == 0

    # The same between the login and an approval.
    monkeypatch.setattr(remote, "Dexraflow", lambda *a, **k: Dexraflow(HERE, token=c.approver.token(), session=Wire(w)))
    c.gtm.batch(2, fails=(2,))
    target = c.planned()
    monkeypatch.setattr("dexraflow.approval.sign", lambda *a: pytest.fail("it signed"))
    w.settings.server = (theirs, ours[1])
    with pytest.raises(DexraflowError) as e:
        remote.approve(target, str(c.approver.key), out=said.append, ask=lambda q: target, now=w.now)
    assert e.value.reason == "other_server"


def test_me_says_which_server_this_is(w, c):
    me = c.approver.call("GET", "/v1/me").json()
    assert (me["server"], me["environment"]) == w.identity and me["environment"] == "local"


def test_the_lists_and_a_policy_from_python(w, c):
    dx = Dexraflow(HERE, token=c.admin.token(), session=Wire(w))
    c.gtm.batch(3, fails=(2, 3))
    target = c.planned()
    c.approver.approve(target)
    c.apply(target)
    assert [b["id"] for b in dx.recovery.batches()] == [target] and list(dx.recovery.batches(waiting=True)) == []
    assert [j["kind"] for j in dx.jobs.list(target=target)] == ["apply"] and dx.jobs.list(status="failed") == [] and len(dx.jobs.list(limit=1)) == 1
    assert dx.policies.get(c.policy)["text"] == c.gtm.path.read_text() and dx.policies.check(c.gtm.path.read_text())["ok"]


# n8n itself, whatever watches the server, and a browser: the last ones need its session and its cookies.
NOT_FOR_THE_SDK = {"/v1/executions/events", "/healthz", "/auth/login", "/auth/callback", "/auth/logout", "/v1/session",
                   "/v1/connections/hubspot/login", "/v1/connections/hubspot/pending", "/v1/connections/hubspot/confirm"}


def test_the_sdk_knows_every_address_of_the_api(w):
    """The API's own description, compared with what the SDK can ask for."""
    import inspect
    source = inspect.getsource(sdk) + inspect.getsource(remote)
    missing = [p for p in w.client.app.openapi()["paths"] if p not in NOT_FOR_THE_SDK and p.replace("/v1/recovery/plans/{target}", "").replace("/v1/recovery/batches/{target}", "").split("{")[0].rstrip("/") not in source]
    assert not missing, missing


# ------------------------------------------------------------ what a program can rely on
def test_a_cancelled_look_does_not_seem_to_have_found_nothing(w, c):
    c.gtm.batch(3, fails=(2, 3))
    dx = program(w, c)
    for start in (dx.recovery.plan, dx.recovery.inspect):
        job = start(policy=c.policy, execution="7001")
        dx.jobs.get(job.id).cancel()                        # by somebody else
        with pytest.raises(sdk.Cancelled, match="cancelled it") as e:
            job.wait(timeout=5)
        assert e.value.reason == "cancelled" and job.status == "cancelled"
    job = dx.recovery.plan(policy=c.policy, execution="7001")
    w.admin.turn_off(c.tenant, c.operator.id)               # and nobody cancelled this one
    w.work()
    with pytest.raises(sdk.Cancelled, match="was turned off"):
        person(w, c.approver).jobs.get(job.id).wait(timeout=5)


def test_a_cancelled_apply_still_says_how_each_lead_stands(w, c):
    c.gtm.batch(2, fails=(2,))
    target = c.planned()
    assert c.approver.approve(target).status_code == 200
    job = program(w, c).recovery.apply(target).cancel()
    done = job.wait(timeout=5)
    assert job.status == "cancelled" and not done.all_good and {x.status for x in done.leads} <= {"approved", "complete"} and not c.gtm.hubspot.writes


def test_a_rejection_whose_answer_was_lost_is_no_conflict(w, c):
    c.gtm.batch(2, fails=(2,))
    target, wire = c.planned(), Wire(w)
    dx, wire.lose = Dexraflow(HERE, token=c.approver.token(), session=wire, sleep=lambda s: None), 1
    assert {p["status"] for p in dx.recovery.reject(target, "no")["plans"]} == {"rejected"}
    assert [s[3] for s in wire.sent] == [200, 200] and len({s[2] for s in wire.sent}) == 1
    with pytest.raises(sdk.Conflict) as e:                  # a new request is another matter: nothing was left to reject
        dx.recovery.reject(target, "no")
    assert e.value.reason == "closed"


def test_a_request_that_did_not_arrive_is_sent_again_when_that_is_safe():
    import json

    import requests
    keys = []

    class Slow:
        def request(self, method, url, headers=None, **kw):
            keys.append((headers or {}).get("Idempotency-Key"))
            r = requests.Response()
            r.status_code, r._content = 408, json.dumps({"code": "DX602", "reason": "not_received", "status": 408, "title": "x", "detail": "x", "retryable": True}).encode()
            return r
    dx = Dexraflow("http://127.0.0.1:1", api_key="dxk_1_1_" + "a" * 43, session=Slow(), sleep=lambda s: None)
    with pytest.raises(sdk.ApiError):
        dx._start("/v1/recovery/batches/RB-1/reject", {})
    assert len(keys) == sdk.TRIES and len(set(keys)) == 1 and keys[0]


@pytest.fixture
def silent():
    """A server on this computer that notes what it is sent. While `wait` is set, it does not answer."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            server.seen.append(self.headers.get("Authorization"))
            server.wait and server.end.wait(20)
            said = b'{"id": 1, "kind": "plan", "status": "running", "result": null}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(said)))
            self.end_headers()
            self.wfile.write(said)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads, server.seen, server.wait, server.end = True, [], False, threading.Event()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.end.set()
    server.shutdown()
    server.server_close()


def test_the_key_that_is_given_is_what_is_sent(silent, tmp_path, monkeypatch):
    key, here = "dxk_1_1_" + "a" * 43, f"http://127.0.0.1:{silent.server_port}"
    (tmp_path / "netrc").write_text("default login someone password made-up\n")
    monkeypatch.setenv("NETRC", str(tmp_path / "netrc"))
    Dexraflow(here, api_key=key + "\n").me()                # as it is read from a file
    assert silent.seen == [f"Bearer {key}"]
    import requests
    Dexraflow(here, api_key=key, session=requests.Session()).me()          # also with a session of the program's own
    assert silent.seen.pop() == f"Bearer {key}"
    for bad in (key[:20] + "\n" + key[20:], key + "\u20ac"):
        with pytest.raises(DexraflowError) as e:
            Dexraflow(here, api_key=bad).me()
        assert key[:20] not in str(e.value) and len(silent.seen) == 1
    with pytest.raises(DexraflowError):                     # this server is no login service. It was asked without the password
        remote.login(here, out=lambda s: None)
    assert silent.seen[1:] == [None]


@pytest.mark.parametrize("each", [1, None, (3.0, 30.0)])
def test_waiting_ends_when_it_should_with_a_silent_server(silent, monkeypatch, each):
    import time
    monkeypatch.setattr(sdk, "AT_LEAST", 0.2, raising=False)
    job = Dexraflow(f"http://127.0.0.1:{silent.server_port}", api_key="dxk_1_1_" + "a" * 43, timeout=each).jobs.get(1)
    silent.wait, begun = True, time.monotonic()
    with pytest.raises(sdk.TookTooLong):
        job.wait(timeout=1.5)
    assert time.monotonic() - begun < 4


def test_a_large_batch_does_not_hide_that_another_one_waits(w):
    c = w.ready(size=300)
    c.gtm.batch(2, fails=(2,))
    first = c.planned()
    c.gtm.batch(eid="7002", leads=[lead(i) for i in range(11, 221)], fails=tuple(range(1, 211)), wrote=[])       # more than one page of plans
    second = c.planned("7002")
    assert program(w, c).recovery.waiting() == [second, first]


def test_what_the_tests_of_the_server_import_is_installed_with_them():
    """`fastapi` does not bring what its test client needs, and says so only when a test runs."""
    from pathlib import Path
    dev = next(x for x in (Path(__file__).parent.parent / "pyproject.toml").read_text(encoding="utf-8").splitlines() if x.startswith("dev = "))
    assert '"httpx' in dev
