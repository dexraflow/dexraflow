"""What an admin of a project does alone: the project, its API keys, who is in it, and what was done."""
import hashlib
import json
import re

import pytest

pytest.importorskip("psycopg2")
from pg_server import owner_dsn  # noqa: E402
from server_world import ServerWorld  # noqa: E402
from test_server_web import Browser, person_token, with_a_key_name, with_console  # noqa: E402, F401

from dexraflow import client as sdk  # noqa: E402
from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.server.projects import WHY_NOT, clean  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")


@pytest.fixture
def w(tmp_path):
    world = with_console(ServerWorld(tmp_path))
    yield world
    world.close()


@pytest.fixture
def c(w):
    return w.ready()


@pytest.fixture
def b(w, c):
    out = Browser(w)
    out.login(c.admin.subject)
    return out


def signup(w, how, a_day=20):
    w.pg.sql("update dexraflow_meta set value = %s where key = 'signup'", (how,))
    w.pg.sql("update dexraflow_meta set value = %s where key = 'signup_a_day'", (str(a_day),))


def invite(w, word, ends="1 day"):
    w.pg.sql(f"insert into invites (hash, note, ends_at) values (%s, 'for a test', now() + interval '{ends}')", (hashlib.sha256(word.encode()).hexdigest(),))


def new(b, name="Our project", **more):
    return b.call("POST", "/v1/projects", {"name": name, **more})


# ------------------------------------------------------------ a project of one's own
def test_somebody_new_makes_a_project_with_an_invite(w, c):
    signup(w, "invite")
    invite(w, "made-up-invite")
    b = Browser(w)
    b.login("new-here", "Neo Invented")
    said = b.call("GET", "/v1/session").json()
    assert re.fullmatch("0[.][0-9a-f]{16}", said.pop("as")) and said == {"signed_in": True, "name": "Neo Invented", "project": None, "roles": [], "may_create": "invite", "login": True}
    r = b.call("GET", "/v1/project")
    assert r.status_code == 401 and r.json()["reason"] == "no_project"
    for wrong in ({}, {"invite": "another"}):
        r = new(b, **wrong)
        assert r.status_code == 403 and r.json()["reason"] == "invite_needed" and r.json()["fix"]
    r = new(b, invite=" made-up-invite\n")
    assert r.status_code == 201 and r.json()["name"] == "Our project" and re.fullmatch(r"p\d+", r.json()["person"]), r.text
    tenant = r.json()["customer"]
    said = b.call("GET", "/v1/session").json()                      # the same session, without another login
    assert said["project"] == {"customer": tenant, "name": "Our project"} and said["roles"] == ["admin", "operator", "viewer"] and said["may_create"] == "off"
    p = b.call("GET", "/v1/project").json()
    assert p == {"customer": tenant, "name": "Our project", "paused": False, "four_eyes": False, "environment": "local", "server": w.pg.sql("select value from dexraflow_meta where key = 'server'")[0][0], "approvers": 0, "writes": True}
    r = new(b, "A second one")
    assert r.status_code == 409 and r.json()["reason"] == "has_project"
    other = Browser(w)
    other.login("another")
    assert new(other, invite="made-up-invite").json()["reason"] == "invite_needed"      # an invite is good once
    assert "made-up-invite" not in str(w.pg.sql("select * from invites")) + str(w.pg.sql("select * from audit_log"))
    assert [e["what"] for e in b.call("GET", "/v1/audit").json()["events"]] == ["project_new"]
    assert b.call("POST", "/v1/recovery/plans/RP-1/reject", {"why": ""}).status_code == 403      # never an approver


def test_a_project_only_as_far_as_the_operator_lets_it(w, c):
    b = Browser(w)
    b.login("new-here")
    r = new(b)
    assert r.status_code == 403 and r.json()["reason"] == "signup_off" and b.call("GET", "/v1/session").json()["may_create"] == "off"
    signup(w, "open", 2)                                            # one was made today already
    assert new(b).status_code == 201
    late = Browser(w)
    late.login("too-late")
    r = new(late)
    assert r.status_code == 429 and r.json()["reason"] == "too_many_projects" and "tomorrow" in r.json()["fix"]
    signup(w, "open")
    w.pg.sql("update people set off_at = now() where subject = 'new-here'")
    assert new(b).json()["reason"] == "signup_off"                   # somebody who was turned off does not come back by oneself
    w.pg.sql("update dexraflow_meta set value = 'restored' where key = 'hold'")
    assert new(late).status_code == 401                              # and while everything is held nobody is anybody


def test_who_can_make_a_project(w, c):
    signup(w, "open")
    key = w.admin.add_key(c.tenant, c.operator.id, "our program", ["viewer"])
    body = {"name": "Our project"}
    r = w.call(key, "POST", "/v1/projects", body)
    assert r.status_code == 403 and "not an API key" in r.json()["detail"]
    assert w.call("", "POST", "/v1/projects", body).status_code == w.call("x" * 40, "POST", "/v1/projects", {}).status_code == 401

    class Somebody:
        subject = "at-the-terminal"
    r = w.call(person_token(Somebody, name="Ter Minal"), "POST", "/v1/projects", body)
    assert r.status_code == 201
    assert w.pg.sql("select name, roles from people where subject = 'at-the-terminal'") == [("Ter Minal", ["viewer", "operator", "admin"])]
    assert w.call(person_token(Somebody), "GET", "/v1/me").json()["customer"] == r.json()["customer"]
    for more in ({"tenant": c.tenant}, {"roles": ["approver"]}, {"issuer": "x"}):
        assert w.call(person_token(Somebody), "POST", "/v1/projects", {**body, **more}).status_code == 400


@pytest.mark.parametrize("name", ["", "   ", "x" * 81, "a\nb", "a\tb", "a\u202eb", "a\u200bb", "a\u3164b", "\x00", "a\x1b[2J", "Al [p1]", "\ud800"], ids=repr)
def test_a_name_that_does_not_show_what_it_is(w, c, b, name):
    signup(w, "open")
    n = Browser(w)
    n.login("new-here")
    for r in (n.call("POST", "/v1/projects", json.dumps({"name": name}).encode(), Content_Type="application/json"), b.call("POST", "/v1/keys", json.dumps({"name": name, "roles": ["viewer"]}).encode(), Content_Type="application/json")):
        assert r.status_code == 400 and r.json()["reason"] == "not_readable", r.text
    assert r.text.isascii() and not w.pg.sql("select 1 from api_keys")


def test_a_clean_name():
    assert clean("  Müller  & Söhne ") == "Müller & Söhne" and clean("x" * 80)
    with pytest.raises(DexraflowError, match=r"\\u202e"):            # the character is spelled out, so that somebody can find it
        clean("a\u202eb")
    assert {k for k, _ in WHY_NOT.items()} >= {"signup_off", "invite_needed", "has_project", "too_many_projects", "held"}


# ------------------------------------------------------------ API keys
def test_a_key_is_made_used_and_turned_off(w, c, b):
    r = b.call("POST", "/v1/keys", {"name": " our  program ", "roles": ["viewer", "events", "viewer"], "days": 30})
    said = r.json()
    assert r.status_code == 201 and said["name"] == "our program" and said["roles"] == ["events", "viewer"] and said["person"] == f"p{c.admin.id}" and r.headers["cache-control"] == "no-store"
    me = w.call(said["key"], "GET", "/v1/me").json()
    assert (me["customer"], me["name"], me["roles"], me["program"]) == (c.tenant, "our program", ["events", "viewer"], True)
    (row,) = b.call("GET", "/v1/keys").json()["keys"]
    assert row["id"] == said["id"] and row["expires_at"] == said["expires_at"] and row["off_at"] is None and set(row) == {"id", "name", "roles", "person", "created_at", "expires_at", "off_at"}
    everything = str([w.pg.sql(f"select * from {t}") for t in ("api_keys", "audit_log")]) + b.call("GET", "/v1/keys").text + b.call("GET", "/v1/audit").text + w.journal.read_text()
    assert said["key"] not in everything and said["key"].split("_", 3)[3] not in everything
    assert b.call("DELETE", f"/v1/keys/{said['id']}").json() == {"id": said["id"], "off": True}
    assert w.call(said["key"], "GET", "/v1/me").status_code == 401 and b.call("GET", "/v1/keys").json()["keys"][0]["off_at"]
    noted = [e for e in w.settings.journal.entries(c.tenant) if e["what"] == "key_off"]
    assert [(e["key"], e["by"]) for e in noted] == [(said["id"], f"Al Invented [p{c.admin.id}]")]
    assert b.call("DELETE", f"/v1/keys/{said['id']}").status_code == 200        # once more is no error, and no second note
    assert len(w.settings.journal.entries(c.tenant)) == len(noted) and [e["what"] for e in b.call("GET", "/v1/audit").json()["events"][:2]] == ["key_off", "key_new"]


def test_a_key_is_turned_off_only_after_it_was_noted(w, c, b, monkeypatch):
    """Otherwise a backup that is put back would switch it on again, and nobody would know."""
    n = b.call("POST", "/v1/keys", {"name": "x", "roles": ["viewer"]}).json()["id"]
    order, real = [], w.settings.journal.add
    monkeypatch.setattr(w.settings.journal, "add", lambda *a, **k: order.append(w.pg.sql("select off_at from api_keys where id = %s", (n,))[0][0]) or real(*a, **k))
    w.journal.rename(w.journal.with_name("away"))
    r = b.call("DELETE", f"/v1/keys/{n}")
    assert r.status_code == 503 and order == [None] and w.pg.sql("select off_at from api_keys") == [(None,)]
    w.journal.with_name("away").rename(w.journal)
    assert b.call("DELETE", f"/v1/keys/{n}").status_code == 200 and order == [None, None]


def test_a_key_has_no_more_than_its_person(w, c, b):
    keys = lambda **k: b.call("POST", "/v1/keys", {"name": "x", "roles": ["viewer"], **k})      # noqa: E731
    r = keys(roles=["viewer", "operator"])
    assert r.status_code == 403 and r.json()["reason"] == "role_missing"        # this admin is no operator
    for wrong in ({"roles": ["approver"]}, {"roles": ["admin"]}, {"roles": []}, {"days": 0}, {"days": 367}, {"person": c.approver.id}, {"name": 5}):
        assert keys(**wrong).status_code == 400, wrong
    for _ in range(20):
        assert keys().status_code == 201
    r = keys()
    assert r.status_code == 409 and r.json()["reason"] == "too_many_keys" and "Turn off" in r.json()["fix"]
    assert len(w.pg.sql("select 1 from api_keys")) == 20 and not w.pg.sql("select 1 from api_keys where hash = ''")
    assert keys().status_code == 409
    newest = w.pg.sql("update api_keys set off_at = now() where id = (select max(id) from api_keys) returning id")[0][0]
    assert [k["id"] for k in b.call("GET", "/v1/keys").json()["keys"]][-1] == newest       # those that work come first
    assert keys().status_code == 201


def test_only_an_admin_and_never_a_program(w, c):
    program = w.admin.add_key(c.tenant, c.operator.id, "our program", ["viewer", "operator"])
    n = w.pg.sql("select id from api_keys")[0][0]
    for ask in (c.operator.call, c.approver.call, lambda *a: w.call(program, *a)):
        for method, path, body in (("GET", "/v1/keys", None), ("POST", "/v1/keys", {"name": "x", "roles": ["viewer"]}), ("DELETE", f"/v1/keys/{n}", None), ("GET", "/v1/audit", None)):
            assert ask(method, path, body).status_code == 403, path
        for path in ("/v1/project", "/v1/people", "/v1/targets"):
            assert ask("GET", path).status_code == 200
    only_events = w.admin.add_key(c.tenant, c.operator.id, "n8n", ["events"])
    for path in ("/v1/project", "/v1/people", "/v1/targets", "/v1/keys", "/v1/audit"):
        assert w.call(only_events, "GET", path).status_code == 403


def test_nothing_of_another_customer(w, c, b):
    other = w.ready("Another customer")
    key = other.admin.call("POST", "/v1/keys", {"name": "theirs", "roles": ["viewer"]}).json()
    w.admin.allow(other.tenant, "lemlist", "cam_theirs")
    for number in (key["id"], 999_999):
        r = b.call("DELETE", f"/v1/keys/{number}")
        assert r.status_code == 404 and r.json()["reason"] == "not_found"
    assert w.call(key["key"], "GET", "/v1/me").status_code == 200
    seen = "".join(b.call("GET", path).text for path in ("/v1/keys", "/v1/people", "/v1/audit", "/v1/targets", "/v1/project"))
    assert "theirs" not in seen and "Another" not in seen and f'"p{other.admin.id}"' not in seen
    for number in ("0", "-1", "x", "9" * 30):
        assert b.call("DELETE", f"/v1/keys/{number}").status_code == 400


# ------------------------------------------------------------ who is in it, and what they did
def test_people_without_their_logins(w, c, b):
    w.admin.turn_off(c.tenant, c.operator.id)
    r = b.call("GET", "/v1/people")
    people = {p["id"]: p for p in r.json()["people"]}
    assert people[f"p{c.approver.id}"] == {"id": f"p{c.approver.id}", "name": "Sam Sample", "roles": ["approver", "viewer"], "signing_key": True, "off_at": None}
    assert people[f"p{c.operator.id}"]["off_at"] and len(people) == 3
    assert c.approver.subject not in r.text and "login.example.com" not in r.text and "ssh-" not in r.text
    assert b.call("GET", "/v1/project").json()["approvers"] == 1
    w.pg.sql("update people set signing_key = '' where id = %s", (c.approver.id,))
    assert b.call("GET", "/v1/project").json()["approvers"] == 0 and not {p["id"]: p for p in b.call("GET", "/v1/people").json()["people"]}[f"p{c.approver.id}"]["signing_key"]


def test_the_audit_log_in_pages(w, c, b):
    other = w.ready("Another customer")
    for i in range(7):
        c.operator.call("POST", "/v1/recovery/inspect", {"policy": c.policy, "execution": f"70{i:02d}"})
        other.operator.call("POST", "/v1/recovery/inspect", {"policy": other.policy, "execution": "7001"})
    whole = b.call("GET", "/v1/audit?limit=500").json()
    ids = [e["id"] for e in whole["events"]]
    assert ids == list(range(len(ids), 0, -1)) and whole["next"] is None and len(ids) == len(w.pg.sql("select 1 from audit_log where tenant = %s", (c.tenant,))) > 9      # numbers of this customer alone: they do not tell how much the others do
    assert set(whole["events"][0]) == {"id", "at", "who", "what", "about"}
    seen, before = [], ""
    while True:
        page = b.call("GET", f"/v1/audit?limit=3{before}").json()
        seen += page["events"]
        if not page["next"]:
            break
        before = f"&before={page['next']}"
    assert seen == whole["events"]
    for wrong in ("limit=0", "limit=501", "before=0", "before=x"):
        assert b.call("GET", f"/v1/audit?{wrong}").status_code == 400


def test_where_dexraflow_may_write(w, c, b):
    w.admin.allow(c.tenant, "lemlist", "cam_1")
    assert b.call("GET", "/v1/targets").json() == {"targets": [{"service": "hubspot", "target": "4242"}, {"service": "lemlist", "target": "cam_1"}]}
    w.admin.pause(c.tenant, True)
    w.admin.four_eyes(c.tenant, True)
    p = b.call("GET", "/v1/project").json()
    assert p["paused"] and p["four_eyes"]


def test_the_same_with_the_sdk(w, c):
    class Wire:
        def request(self, method, url, json=None, params=None, headers=None, **_):
            return w.client.request(method, url.replace("https://dexraflow.example.com", ""), json=json, params=params, headers=headers)
    as_admin = sdk.Dexraflow("https://dexraflow.example.com", token=c.admin.token(), session=Wire())
    made = as_admin.keys.new("our program", roles=["viewer"], days=1)
    program = sdk.Dexraflow("https://dexraflow.example.com", api_key=made["key"], session=Wire())
    assert program.project()["customer"] == c.tenant and len(program.people()) == 3 and program.targets() == [{"service": "hubspot", "target": "4242"}]
    with pytest.raises(sdk.NotAllowed):
        program.keys.list()
    assert [k["id"] for k in as_admin.keys.list()] == [made["id"]] and as_admin.keys.off(made["id"])["off"]
    assert [e["what"] for e in as_admin.audit()][:2] == ["key_off", "key_new"]
    with pytest.raises(sdk.NotSignedIn):
        program.me()
    signup(w, "open")
    with pytest.raises(sdk.Conflict) as e:
        as_admin.new_project("Another", invite="x")
    assert e.value.reason == "has_project"
