"""The parts fit together: the API, the Python SDK, the approver's command line, the ledger in PostgreSQL, the worker and the console.

One contract, and nobody writes it down twice. The callers themselves run against the real server. Each request that they send is held against the
API's own description, and each field that they read against what the API's answers really have. So a name that is changed on one side only fails here."""
import argparse
import ast
import functools
import importlib
import inspect
import json
import os
import re
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
if not os.environ.get("DEXRAFLOW_REQUIRE_BROWSER"):
    pytest.importorskip("playwright")
import requests  # noqa: E402
from batch_world import lead  # noqa: E402
from pg_server import owner_dsn  # noqa: E402
from playwright.sync_api import expect  # noqa: E402
from recovery_world import T0  # noqa: E402
from server_world import ISSUER, Person  # noqa: E402
from test_server_journey import Elsewhere, Hosted, Tab, browser, section  # noqa: E402, F401

from dexraflow import client as sdk  # noqa: E402
from dexraflow import approval, remote  # noqa: E402
from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.recovery import cli  # noqa: E402
from dexraflow.server import api, projects  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")
PACKAGE = Path(remote.__file__).parent
CONSOLE = (PACKAGE / "server" / "console" / "app.js").read_text(encoding="utf-8")

# In the browser, before the console starts: what an answer holds is as it was, and it notes each name that somebody asks it for.
LISTENS = """(() => {
  if (!location.pathname.startsWith("/console")) return;
  const heard = window.heard = JSON.parse(sessionStorage.getItem("heard") || '{"answers": [], "missed": []}'), ours = new WeakMap(), send = window.fetch, read = Response.prototype.json, asked = new WeakMap();
  const watch = (x, at) => {
    if (x === null || typeof x !== "object") return x;
    if (!ours.has(x)) {
      const it = new Proxy(x, {get(t, k) {
        if (typeof k === "string" && !(k in t) && k !== "toJSON" && k !== "then") heard.missed.push(at + "." + k);
        const v = Reflect.get(t, k);
        return typeof v === "function" ? v : watch(v, Array.isArray(t) ? at + "[]" : at + "." + k);
      }});
      ours.set(x, it).set(it, it);
    }
    return ours.get(x);
  };
  sessionStorage.removeItem("heard");
  addEventListener("pagehide", () => sessionStorage.setItem("heard", JSON.stringify(heard)));       // people go to another page to sign in, and come back
  window.fetch = async (path, how) => { const r = await send(path, how); asked.set(r, `${r.ok ? "" : "problem "}${how.method} ${path}`); return r; };
  Response.prototype.json = async function () { const said = await read.call(this), at = asked.get(this); heard.answers.push([at, structuredClone(said)]); return watch(said, at); };
})()"""


class Contract:
    """What was sent and read, and the API's own description of itself."""

    def __init__(self, app):
        self.routes = [(m, r.path_regex, r.path) for r in app.routes for m in getattr(r, "methods", None) or ()]
        self.about, self.sent, self.there, self.missed = app.openapi()["paths"], {}, set(), set()

    def place(self, word):
        """`GET /v1/jobs/7?x=1` is `GET /v1/jobs/{number}`. Every refusal has one and the same shape."""
        if word.startswith("problem "):
            return "problem"
        method, url = word.split(" ", 1)
        path = next((p for m, regex, p in self.routes if m == method and regex.match(urlsplit(url).path)), None)
        assert path, f"the API has no such address: {word}"
        return f"{method} {path}"

    def asked(self, who, method, url, status):
        self.sent.setdefault(self.place(f"{method} {url}"), []).append((who, set(parse_qs(urlsplit(url).query)), status))

    def has(self, at, x):
        if isinstance(x, dict):
            self.there |= {f"{at}.{k}" for k in x}
            for k, v in x.items():
                self.has(f"{at}.{k}", v)
        elif isinstance(x, list):
            for v in x:
                self.has(at + "[]", v)


class Said(dict):
    """An answer, as a program in Python reads it. It notes each name that it is asked for and does not have."""

    def __init__(self, x, at, contract):
        super().__init__({k: heard(v, f"{at}.{k}", contract) for k, v in x.items()})
        self.at, self.contract = at, contract

    def _look(self, k):
        if not dict.__contains__(self, k):
            self.contract.missed.add(f"{self.at}.{k}")

    def get(self, k, other=None):
        self._look(k)
        return super().get(k, other)

    def __getitem__(self, k):
        self._look(k)
        return super().__getitem__(k)

    def __contains__(self, k):
        self._look(k)
        return super().__contains__(k)


def heard(x, at, contract):
    if isinstance(x, dict):
        return Said(x, at, contract)
    return [heard(v, at + "[]", contract) for v in x] if isinstance(x, list) else x


class Listening(requests.Session):
    """`requests`, as the SDK and the command line use it. What they get is the server's answer, and it notes what is read of it."""

    def __init__(self, w, contract=None, who=""):
        super().__init__()
        self.w, self.contract, self.who, self.trust_env, self.verify = w, contract, who, False, str(w.pem)

    def request(self, method, url, **kw):
        if url.startswith(ISSUER):
            return self.service(url, kw.get("data") or {})
        r = super().request(method, url, **kw)
        if self.contract:
            self.contract.asked(self.who, method, r.request.url.removeprefix(self.w.here), r.status_code)
            at = self.contract.place(f"{'' if r.ok else 'problem '}{method} {url.removeprefix(self.w.here)}")
            said = r.json()
            self.contract.has(at, said)
            r.json = lambda: heard(said, at, self.contract)
        return r

    def service(self, url, form):
        """The made-up login service, for somebody at a terminal who confirms the code at once."""
        r, person = requests.Response(), self.who
        said = ({"issuer": ISSUER, "device_authorization_endpoint": f"{ISSUER}/device", "token_endpoint": f"{ISSUER}/token"} if url.endswith("openid-configuration") else
                {"device_code": "a-made-up-code", "user_code": "WDJB-MJHT", "verification_uri": f"{ISSUER}/activate", "interval": 1, "expires_in": 60} if url.endswith("/device") else
                {"access_token": person.token(), "expires_in": 600})
        r.status_code, r._content = 200, json.dumps(said).encode()
        return r


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = Hosted(tmp_path, monkeypatch)
    monkeypatch.setattr(Elsewhere, "world", world)
    monkeypatch.setenv("DEXRAFLOW_LOGIN_FILE", str(tmp_path / "login" / "login.json"))
    monkeypatch.setattr(remote, "approve", functools.partial(remote.approve, now=world.now))         # the made-up executions are of another day
    yield world
    world.close()


def ready(w):
    """A customer whose tools are connected with keys. The made-up HubSpot takes a key only when it knows it."""
    c = w.ready()
    w.hs.access[f"made-up-hubspot-key-{c.tenant}"] = w.hs.lead(c.gtm.hubspot.portal)
    return c


def everybody(w, c, subject="kim-1"):
    """Somebody with every role, so that every button is there, and who signs in as people do."""
    kim = Person(w, c.tenant, "Kim Placeholder", ("viewer", "operator", "approver", "admin"))
    w.pg.sql("update people set subject = %s where id = %s", (subject, kim.id))
    kim.subject = subject
    return kim


def terminal(w, who, target, answer=None, contract=None):
    """`dexraflow login`, and `dexraflow recovery approve ... --remote` as somebody types it. Gives the exit code, or the refusal, and all that they saw."""
    said, p = [], argparse.ArgumentParser()
    cli.add_arguments(p)
    ears = Listening(w, contract, who)
    real, tame = remote.Dexraflow, remote._said
    remote.Dexraflow = lambda *a, **k: real(*a, **{**k, "session": ears})
    remote._said = lambda x, most=200: again(x, tame(x, most))       # what it makes of an answer is still listened to
    try:
        assert remote.login(w.here, out=said.append, session=ears, sleep=lambda s: None) == 0
        return cli.run(p.parse_args(["approve", target, "--remote", "--signing-key", str(who.key)]), said.append, lambda q: (said.append(q), answer or target)[1]), "\n".join(said)
    except remote.DexraflowError as e:
        return e, "\n".join(said)
    finally:
        remote.Dexraflow, remote._said = real, tame


def again(before, after):
    if isinstance(before, Said):
        return heard(after, before.at, before.contract)
    return [again(x, y) for x, y in zip(before, after)] if isinstance(before, list) else after


def in_python(w, c, contract, monkeypatch):
    """Everything that the SDK can do, and the approver's command line. Which of its functions were called is noted."""
    called = set()
    for kind in (sdk.Dexraflow, sdk.Recovery, sdk.Jobs, sdk.Policies, sdk.Connections, sdk.Keys, sdk.Job):
        for name, f in vars(kind).items():
            if inspect.isfunction(f) and not name.startswith("_"):
                monkeypatch.setattr(kind, name, functools.wraps(f)(lambda *a, _f=f, _n=f"{kind.__name__}.{name}", **k: (called.add(_n), _f(*a, **k))[1]))

    def by(who):
        return sdk.Dexraflow(w.here, token=who if isinstance(who, str) else who.token(), session=Listening(w, contract, "sdk"))
    program = by(w.admin.add_key(c.tenant, c.operator.id, "a program", ["viewer", "operator"]))
    approver, admin = by(c.approver), by(c.admin)
    w.admin.signup("invite")

    class Somebody:
        subject = "nobody-yet"
    assert by(Person.token(Somebody)).new_project("Another project", w.admin.invite("a test"))["customer"] != c.tenant

    assert program.me()["program"] and program.project()["approvers"] and program.people() and program.targets() and program.connectors()
    text = c.gtm.path.read_text()
    assert admin.policies.list()[0]["name"] == admin.policies.get(c.policy)["name"] == admin.policies.check(text)["name"] and not admin.policies.check("policy: x\nnonsense: 1\n")["ok"]
    with pytest.raises(sdk.Invalid) as e:
        admin.policies.store("policy: x\nnonsense: 1\n")
    assert e.value.problems[0]["message"] and str(e.value).startswith("The policy, field `") and e.value.request_id
    second = admin.policies.store(text.replace(f"policy: {c.policy}", "policy: another_one", 1).replace("lead_qualification", "another_workflow"), instead_of=0)
    assert admin.policies.disable(second["name"])["version"] > second["version"]
    key = admin.keys.new("made-up", ["viewer"], 3)
    assert by(key["key"]).me()["roles"] == ["viewer"] and admin.keys.list()[0]["id"] == key["id"] and admin.keys.off(key["id"])
    admin.connections.add("lemlist", "tea_simulated", "a-made-up-lemlist-key")
    assert len(admin.connections.list()) == 3 and admin.connections.remove("lemlist")

    c.gtm.batch(4, fails=(2, 3), leads=[lead(1), lead(2), lead(3), lead(4, email="")])
    first = program.recovery.plan(c.policy, "7001")          # nobody works yet
    assert first.cancel().status == "cancelled" and first.refresh().raw["stop_asked_by"]
    with w.working():
        assert admin.connections.check("n8n").wait(60) is not None
        assert len(program.recovery.inspect(c.policy, "7001").wait(60)) == 4
        found = program.recovery.plan(c.policy, "7001").wait(60)
        assert len(found.plans) == 3 and found.without_plan[0].why
        c.gtm.batch(1, eid="7002", fails=(1,), leads=[lead(9)], started=T0 + timedelta(minutes=2))
        single = program.recovery.plan(c.policy, "7002").wait(60).approve_with
        assert single.startswith("RP-") and program.recovery.waiting() == [single, found.approve_with]
        assert [b["id"] for b in program.recovery.batches(waiting=True)] == [found.approve_with] and program.recovery.list("awaiting_approval")
        approver.recovery.reject(single, "a made-up reason")
        assert terminal(w, c.approver, found.approve_with, contract=contract)[0] == 0
        done = program.recovery.apply(found.approve_with).wait(60)
    assert [x.status for x in done.leads] == ["recovered"] * 3 + ["unknown"] and program.recovery.operation(found.plans[0].actions[0].operation) and program.recovery.get(single).why
    assert list(program.recovery.history(found.approve_with)) and list(program.recovery.history()) and list(admin.audit())
    assert program.jobs.list(kind="apply", target=found.approve_with) and program.jobs.get(first.id).status == "cancelled"
    return called


def in_the_browser(w, c, contract, t):
    """Every screen of the console, and every button that asks for something."""
    kim = everybody(w, c)
    Elsewhere.people = [("Kim Placeholder", kim.subject), ("Pat Made-up", "pat-1")]
    main = t.open("connections")
    t.sign_in("Kim Placeholder")
    with w.working():
        n8n, hubspot, lemlist = (section(t, x) for x in ("n8n", "HubSpot", "lemlist"))
        lemlist.get_by_label("Id of the team").fill("tea_simulated")
        lemlist.get_by_label("Key", exact=True).fill("a-made-up-lemlist-key")
        lemlist.get_by_role("button", name="Connect lemlist").click()
        expect(lemlist).to_contain_text("tea_simulated")
        lemlist.get_by_role("button", name="Disconnect").click()
        t.yes("Disconnect")
        expect(lemlist).to_contain_text("Not connected.")
        hubspot.get_by_role("button", name="Connect again with HubSpot's login").click()
        t.page.get_by_role("link", name=f"account {c.gtm.hubspot.portal}").click()
        t.page.wait_for_url(w.here + "/console/#connections")
        t.there()
        t.press("Yes, connect this account")
        expect(t.page.get_by_role("heading", name="Is this your HubSpot account?")).to_have_count(0)
        n8n.get_by_role("button", name="Check it now").click()
        expect(main).to_contain_text("The key opened the account.")
        w.long_ago(c.tenant)

        t.go("policies/" + c.policy)
        t.press("Check it")
        expect(main).to_contain_text("This text is a policy")
        area = main.get_by_label("Text of the policy")
        text = area.input_value()
        area.fill("policy: x\nnonsense: 1\n")
        t.press("Check it")
        expect(main).to_contain_text("This is not a policy yet")
        area.fill(text + "# another version\n")
        t.press("Store it")
        t.yes("Store it")
        expect(t.page.locator("#said")).to_contain_text("is stored")

        for n, button, leads in ((1, "Only look", [lead(11), lead(12)]), (2, "Look, and make a plan", [lead(11), lead(12), lead(13, email="")]), (3, "Look, and make a plan", [lead(14)])):
            c.gtm.batch(eid=f"800{n}", fails=(1, 2)[:len(leads)], leads=leads, started=T0 + timedelta(minutes=10 + n))
            t.go("look")
            main.get_by_label("Number of the execution in n8n").fill(f"800{n}")
            t.press(button)
            expect(main).to_contain_text("What was found", timeout=30_000)
        plan = t.page.locator("main a", has_text="RP-").first.inner_text()
        batch = next(b["id"] for b in kim.call("GET", "/v1/recovery/batches?waiting=true").json()["batches"])
        t.go("overview")
        t.go("recovery/" + plan)
        t.press("Reject")
        t.yes("Reject", "a made-up reason")
        expect(main).to_contain_text("a made-up reason")
        t.go("recovery/" + batch)
        assert terminal(w, kim, batch, contract=contract)[0] == 0
        for where in ("overview", "recovery/" + batch):
            t.go(where)
        t.press("Apply what was approved")
        t.yes("Apply")
        expect(main.locator("dd .badge").first).to_have_text("finished", timeout=30_000)
    c.gtm.batch(1, eid="8009", fails=(1,), leads=[lead(15)], started=T0 + timedelta(minutes=20))
    t.go("look")
    main.get_by_label("Number of the execution in n8n").fill("8009")
    t.press("Look, and make a plan")
    expect(main).to_contain_text("waits for a worker")
    t.press("Stop it")
    expect(main).to_contain_text("The job ended before it was done")
    for where in ("overview", "recovery", "recovery/" + plan, "recovery/" + batch, "jobs", "policies", "targets", "history", "audit", "keys"):
        t.go(where)
    main.get_by_label("Name", exact=True).fill("a made-up program")
    t.press("Make the key")
    t.press("I have it")
    main.get_by_role("button", name="Turn it off").first.click()
    t.yes("Turn it off")
    expect(main).to_contain_text("turned off")
    t.go("policies/" + c.policy)
    t.press("Switch it off")
    t.yes("Switch it off")
    expect(main.get_by_role("button", name="Switch it off")).to_have_count(0)
    t.press("Sign out")
    t.sign_in("Pat Made-up")                                # who has no project yet
    t.page.get_by_label("Name of the project").fill("Pat's project")
    t.page.get_by_label("Invite code").fill(w.admin.invite("another test"))
    t.press("Create the project")
    t.heading("Connections")


# Fields that an answer has only now and then, and not in the story above. A caller has to live without them.
SOMETIMES = {
    "GET /v1/jobs/{number}.result.problem": "a look that failed",
    "GET /v1/recovery/plans/{target}.actions[].outcome": "what became of a change that was tried",
    "GET /v1/recovery/batches/{target}.plans[].actions[].outcome": "the same, of a batch",
    "GET /v1/recovery/batches.batches[].expired": "a row for a plan has it, and one for a batch says it with its state",
    "POST /v1/recovery/batches/{target}/approve.refused": "plans that were too old or had changed",
    "POST /v1/recovery/plans/{target}/reject.kind": "a job answers instead of a plan when the approval has to be taken back",
    "POST /v1/jobs/{number}/cancel.request.target": "a job about a plan",
    "POST /v1/jobs/{number}/cancel.request.service": "a job about a connection",
    "GET /v1/session.api": "a server with an address of its own for programs (tests/test_server_names_console.py)",
    "GET /v1/login.reason": "such a server, asked at the address for people (tests/test_server_names.py)",
    "GET /v1/jobs/{number}.result.leads[].operations[].left_out": "a field that the policy leaves as it is (tests/test_server_console_truth.py)",
    "GET /v1/jobs/{number}.result.leads[].operations[].only_when": "a step that the policy wants only for some leads (the same file)",
    "GET /v1/recovery/plans/{target}.review.changes[].only_when": "the same, in a plan",
    "GET /v1/recovery/plans/{target}.review.not_due": "what such a rule leaves out for this lead",
    "GET /v1/recovery/batches/{target}.plans[].review.changes[].only_when": "the same, of a batch",
    "GET /v1/recovery/batches/{target}.plans[].review.not_due": "the same, of a batch",
    "GET /v1/policies.policies[].last_look.missing_fields": "one that the step in n8n did not give at all (the same file)",
}


def names_in_the_source(*more):
    """Every name that the server's own code gives to a field."""
    found = set()
    for f in [*(PACKAGE / "server").glob("*.py"), *(PACKAGE / "recovery").glob("*.py"), *more]:
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            found |= {k.value for k in n.keys if isinstance(k, ast.Constant)} if isinstance(n, ast.Dict) else {n.arg} if isinstance(n, ast.arg | ast.keyword) else {n.target.id} if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) else set()
            if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Store) and isinstance(n.slice, ast.Constant):
                found.add(n.slice.value)
    return found


def test_whatever_is_asked_and_read_is_there(w, browser, monkeypatch):  # noqa: F811
    c, contract = ready(w), Contract(w.app.app)
    called = in_python(w, c, contract, monkeypatch)
    everything = {f"{k.__name__}.{n}" for k in (sdk.Dexraflow, sdk.Recovery, sdk.Jobs, sdk.Policies, sdk.Connections, sdk.Keys, sdk.Job) for n, f in vars(k).items() if inspect.isfunction(f) and not n.startswith("_")}
    assert called == everything, "a function of the SDK that this story does not use"
    t, seen = Tab(browser, w), []
    t.context.add_init_script(LISTENS)
    t.page.on("response", lambda r: r.url.startswith(w.here) and seen.append((r.request.method, r.url.removeprefix(w.here), r.status)))
    in_the_browser(w, c, contract, t)
    got = t.page.evaluate("window.heard")
    t.good()
    t.context.close()
    for one in seen:
        contract.asked("console", *one)
    for at, said in got["answers"]:
        contract.has(contract.place(at), said)

    # -- what was asked for: the address, the method and each word after the question mark. The API takes no notice of one that it does not know.
    # (What another service adds on the way back from it is that one's)
    for place, sent in contract.sent.items():
        method, path = place.split(" ")
        about = contract.about.get(path, {}).get(method.lower())
        assert about or path.startswith(("/console", "/auth", "/connect", "/favicon")) or path == "/v1/session", f"{place} is not in the API's description"
        known = {x["name"] for x in (about or {}).get("parameters", []) if x["in"] == "query"}
        for who, words, status in sent:
            assert words <= known or not path.startswith("/v1/"), f"{who} asks {place} for {words - known}"
            assert status not in (400, 405), f"{who}: {place} answered {status}"
    # and a word in a request that the API does not know is refused, so the requests above were right
    schemas = w.app.app.openapi()["components"]["schemas"]
    for path, how in contract.about.items():
        for x in how.values():
            for body in [v["schema"] for v in x.get("requestBody", {}).get("content", {}).values()]:
                assert "$ref" not in body or schemas[body["$ref"].rsplit("/")[-1]].get("additionalProperties") is False, path

    # -- what was read of the answers
    missed = {x for x in contract.missed if ".body." not in x}               # what a plan holds is written and read by one and the same code
    for x in got["missed"]:
        at, _, rest = x.partition(" ")[0], *x.partition(" ")[1:]
        url, fields = re.match(r"((?:[A-Z]+ )?[^ .[]+)(.*)", rest).groups() if at == "problem" else re.match(r"([^ .[]+)(.*)", rest).groups()
        missed.add(contract.place(f"{at} {url}") + fields)
    missed = {x for x in missed if not re.search(r"\.written_all_the_same\.RP-\d+$", x)}        # that one is looked up by the number of a plan
    missed = {x for x in missed if x.startswith("problem ") or not re.search(rf"\.{x.rsplit('.', 1)[-1]} = ", CONSOLE)}         # and this the console wrote there itself
    assert missed - contract.there <= set(SOMETIMES), "somebody reads a field that no answer has"
    assert {x.rsplit(".", 1)[-1] for x in SOMETIMES} <= names_in_the_source()

    # -- and what the console could ask for and read, although this story did not come by
    sent = {(p.split(" ")[0], url.split("?")[0]) for p in contract.sent for m, url, _ in seen if contract.place(f"{m} {url}") == p}
    for before, quote, path, after in re.findall(r"""(\w*)\(?(["`])(/(?:v1|auth)/(?:\$\{[^}]*\}|[^"`$])*)\2([^;]{0,45})""", CONSOLE):
        path = re.sub(r"\$\{[^}]*\}", "~", path).split("?")[0]
        regex = re.escape(path).replace(re.escape("~"), "[^/]+") + ("[^/]+" if path.endswith("/") else "")
        method = "POST" if before in ("post", "one") else "DELETE" if '"DELETE"' in after else "GET" if before == "ask" else None
        assert any(re.fullmatch(regex, u) and method in (None, m) for m, u in sent), f"the console asks for {method or ''} {path}, and this story does not"
    asked = {p for s in schemas.values() for p in s.get("properties", {})} | names_in_the_source() | set(cli.STANDS_AT)         # what is counted by its state
    assert not (odd := {x for x in re.findall(r"\.([a-z]+_[a-z_]+)\b", CONSOLE)} - asked), f"the console reads {odd}, which the server never says"


# ------------------------------------------------------------ reasons
def reasons(*files):
    """(code, reason, has a text) of every refusal in these files. Constants are looked up in the module."""
    for f in files:
        name = "dexraflow." + ".".join(f.relative_to(PACKAGE).with_suffix("").parts)
        here = vars(importlib.import_module(name))
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            called = getattr(n.func, "id", getattr(n.func, "attr", "")) if isinstance(n, ast.Call) else ""
            given = next((k.value for k in n.keywords if k.arg == "reason"), None) if called in ("DexraflowError", "Refused", "Over") else None
            for x in [given.body, given.orelse] if isinstance(given, ast.IfExp) else [given] if given else []:
                value = x.value if isinstance(x, ast.Constant) else here.get(x.id) if isinstance(x, ast.Name) else None
                codes = ["DX303"] if called == "Refused" else [c.value for c in ast.walk(n.args[0]) if isinstance(c, ast.Constant) and str(c.value).startswith("DX")]
                text = n.args[0 if called == "Refused" else 1]
                for code in codes if value else []:
                    yield code, value, not (isinstance(text, ast.Constant) and not text.value), f"{f.name}:{n.lineno}"


def test_every_reason_of_the_api_has_a_text_and_is_an_error_that_the_sdk_knows():
    # A worker's reasons are in the result of a job. All the others can be an answer.
    files = [f for f in (PACKAGE / "server").glob("*.py") if f.name not in ("worker.py", "admin.py", "restore.py", "journal_s3.py")]
    found = [*reasons(*files, PACKAGE / "approval.py", PACKAGE / "recovery" / "engine.py", PACKAGE / "recovery" / "batch.py")]
    found += [("DX502" if why == "held" else "DX602", why, bool(what and fix), "WHY_NOT") for why, (what, fix) in projects.WHY_NOT.items()]
    said = {why for _, why, _, _ in found}
    assert len(said) > 50 and {"other_version", "not_a_statement", "held", "own_plan", "wrong_code", "too_old"} <= said
    for code, why, text, where in found:
        status = api.status_of(DexraflowError(code, "x", reason=why))
        assert text and status != 500, f"{why} ({code}, {where}) is answered with {status}"
        assert status in sdk.KINDS or status >= 500 or status == 408, f"the SDK has no error for {status}, {why}"
    # What the database itself refuses is in the one list with its words.
    assert set(re.findall(r"raise exception using message = '(\w+)'", (PACKAGE / "server" / "db.py").read_text(encoding="utf-8"))) <= set(projects.WHY_NOT)
    # A reason that the console waits for is one that the API gives, or its own.
    own = set(re.findall(r"""reason: "(\w+)\"""", CONSOLE))
    waits = set(re.findall(r"""reason [!=]== "(\w+)\"""", CONSOLE))
    assert waits and waits <= said | own, waits - said - own
    # So is one that a program of ours waits for.
    for f in (PACKAGE / "client.py", PACKAGE / "remote.py"):
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Compare) and getattr(n.left, "attr", "") == "reason":
                assert {c.value for x in n.comparators for c in ast.walk(x) if isinstance(c, ast.Constant)} <= said | {why for _, why, _, _ in reasons(f)}, f"{f.name}:{n.lineno}"


# ------------------------------------------------------------ an older one on the other side
def test_a_server_that_does_not_know_an_address_is_called_older_and_a_wrong_number_is_not(w):
    """Both are the same 404. Only the address says which of them it was."""
    paths = [x for x in w.app.app.openapi()["paths"] if not x.startswith("/v1/connections/hubspot/")]           # those are the browser's
    assert len(paths) > 20
    for path in paths:
        assert bool(sdk.OF_ONE.match(path)) == ("{" in path), path
    c = ready(w)

    class Behind:                                   # the way to a server that does not have these addresses yet
        def request(self, method, url, **more):
            path = urlsplit(url).path
            r = w.client.request(method, path + ("x" if path in ("/v1/project", "/v1/audit") else ""), headers=more["headers"])
            r.raw = r
            return r
    dx = sdk.Dexraflow("http://127.0.0.1:1", token=c.admin.token(), session=Behind())
    for ask in (dx.project, lambda: list(dx.audit())):
        with pytest.raises(sdk.NotFound, match="^This server does not know GET /v1/(project|audit)") as e:
            ask()
        assert "older than this version" in e.value.fix
    with pytest.raises(sdk.NotFound) as e:
        dx.recovery.get("RP-9999")
    assert "older" not in f"{e.value} {e.value.fix}"


def test_an_approval_of_the_first_version_counts_for_nothing_and_says_what_to_do(w):
    c = ready(w)
    c.gtm.batch(2, fails=(2,))
    target = c.planned()
    code = c.approver.call("GET", f"/v1/recovery/batches/{target}").json()["code"]
    at = w.now().isoformat()
    text = "Dexraflow approval, version 1\n" + "".join(f"{k}: {v}\n" for k, v in (("customer", c.tenant), ("target", target), ("code", code), ("decision", "approve"), ("approver", f"p{c.approver.id}"), ("from", at), ("until", (w.now() + timedelta(minutes=30)).isoformat())))
    r = c.approver.approve(target, {"statement": text, "signature": approval.sign(text, c.approver.key)})
    assert (r.status_code, r.json()["reason"]) == (422, "not_a_statement") and "another version" in r.json()["detail"] and "pip install --upgrade dexraflow" in r.json()["fix"]
    assert {p["status"] for p in c.approver.call("GET", f"/v1/recovery/batches/{target}").json()["plans"]} == {"awaiting_approval"}
    for odd in ("Dexraflow approval, version 2\nserver: x\n", "Dexraflow approval, version 1 or 2\n", "something else"):
        with pytest.raises(DexraflowError, match="not an approval that Dexraflow knows"):
            approval.read(odd)
