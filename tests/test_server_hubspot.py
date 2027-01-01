"""Connecting HubSpot with its own login: who can finish one, what is stored of it, and how it is renewed while work goes on."""
import logging
import re
import threading
import time
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi", reason="needs dexraflow[server]")
import psycopg2  # noqa: E402
from hubspot_world import ALL, ID, SECRET, Browser, HubSpotWorld  # noqa: E402
from server_world import Person  # noqa: E402

from dexraflow import http  # noqa: E402
from dexraflow.errors import DexraflowError, mask, own_secrets  # noqa: E402
from dexraflow.recovery import engine as E  # noqa: E402
from dexraflow.server import admin as A  # noqa: E402
from dexraflow.server import db, health  # noqa: E402
from dexraflow.server import hubspot_login as H  # noqa: E402
from dexraflow.server import tokens as T  # noqa: E402
from dexraflow.server import web  # noqa: E402
from dexraflow.server import worker as W  # noqa: E402
from dexraflow.server.store import Store  # noqa: E402
from dexraflow.testing.fake_http import FakeResponse  # noqa: E402
from dexraflow.util import parse_ts  # noqa: E402

LOGIN, PENDING, CONFIRM = (f"/v1/connections/hubspot/{x}" for x in ("login", "pending", "confirm"))
COOKIE = "__Host-dexraflow-hubspot"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = HubSpotWorld(tmp_path, monkeypatch)
    yield world
    world.close()


@pytest.fixture
def c(w):
    return w.ready()


@pytest.fixture
def b(w, c):
    return Browser(w, c.admin)


def account(c):
    return str(4242000 + c.tenant)


def refused(r, status, reason):
    assert (r.status_code, r.json()["reason"]) == (status, reason), r.text
    return r.json()


def nothing_waits(w):
    assert w.pg.sql("select count(*) from pending_connections")[0][0] == 0
    assert w.pg.sql("select count(*) from connections where kind = 'oauth'")[0][0] == 0


# ------------------------------------------------------------ the login
def test_an_admin_connects_hubspot_and_a_plan_is_carried_out_with_it(w, c, b):
    go = b.begin()
    head = b.call("POST", LOGIN).headers["set-cookie"]
    assert head.startswith(f"{COOKIE}=") and all(x in head for x in ("HttpOnly", "Max-Age=600", "Path=/", "SameSite=lax", "Secure")) and "Domain" not in head
    b.client.cookies.clear()
    go = b.begin()
    r = b.open(w.hs.login(go, account(c)))
    assert (r.status_code, r.headers["location"], r.headers["referrer-policy"], r.text) == (303, "/console/#connections", "no-referrer", "")
    assert COOKIE not in b.client.cookies
    shown = b.pending().json()
    assert {k: shown[k] for k in ("service", "account", "shown", "missing")} == {"service": "hubspot", "account": account(c), "shown": f"made-up-{account(c)}.example.com", "missing": []}
    assert set(ALL.split()) <= set(shown["scopes"]) and shown["ends_at"]
    assert w.pg.sql("select kind from connections where service = 'hubspot'") == [("key",)]             # nothing is connected before the yes
    assert b.confirm(account(c)).json() == {"service": "hubspot", "address": account(c)}
    row = next(x for x in c.admin.call("GET", "/v1/connections").json()["connections"] if x["service"] == "hubspot")
    assert (row["kind"], row["confirmed"], row["missing"], row["broken"]) == ("oauth", False, [], "")
    refused(b.pending(), 404, "not_found")
    c.gtm.batch(4, fails=(2,))
    target = c.planned()
    assert c.approver.approve(target).status_code == 200
    done = c.apply(target)
    assert done["status"] == "finished" and done["result"]["problems"] == [] and all(c.gtm.whole(i) for i in range(1, 5)), done
    assert next(x for x in c.admin.call("GET", "/v1/connections").json()["connections"] if x["service"] == "hubspot")["confirmed"]
    assert w.hs.renewed == 1                # one token for all of it, over two jobs
    assert w.pg.sql("select who, what, about from audit_log where what like '%hubspot%' or about = 'hubspot' order by id desc limit 3")[0] == (c.admin.name + f" [p{c.admin.id}]", "connected", "hubspot")


def test_a_login_is_not_connected_without_its_line_in_the_audit_log(w, c, b, monkeypatch):
    """There is nothing left to say yes to a second time, so nobody could have written the line any more."""
    run, left = db.Connection._run, ["insert into audit_log"]

    def broken(self, sql, args=()):
        if left and left[0] in sql:
            left.pop()
            raise psycopg2.OperationalError("made up")
        return run(self, sql, args)
    b.open(w.hs.login(b.begin(), account(c)))
    monkeypatch.setattr(db.Connection, "_run", broken)
    assert b.confirm(account(c)).status_code == 503 and not left
    assert w.pg.sql("select kind from connections where service = 'hubspot'") == [("key",)] and b.pending().status_code == 200
    before = w.pg.sql("select count(*) from audit_log where (what, about) = ('connected', 'hubspot')")[0][0]
    assert b.confirm(account(c)).status_code == 201 and w.pg.sql("select kind from connections where service = 'hubspot'") == [("oauth",)]
    assert w.pg.sql("select count(*) from audit_log where (what, about) = ('connected', 'hubspot')")[0][0] == before + 1


@pytest.mark.parametrize("who, status, reason", [("operator", 403, "role_missing"), ("program", 403, "role_missing"), ("nobody", 401, "not_signed_in"), ("no session", 403, "not_from_here")])
def test_only_an_admin_in_a_browser_begins_or_finishes_a_login(w, c, b, who, status, reason):
    key = w.admin.add_key(c.tenant, c.admin.id, "A program", ["viewer", "operator"])
    b.open(w.hs.login(b.begin(), account(c)))
    head = {"operator": {"Authorization": f"Bearer {c.operator.token()}", "X-Test-Session": "made-up-session-1"}, "program": {"Authorization": f"Bearer {key}", "X-Test-Session": "made-up-session-1"},
            "nobody": {}, "no session": {"Authorization": f"Bearer {c.admin.token()}"}}[who]
    for method, path, body in (("POST", LOGIN, None), ("GET", PENDING, None), ("POST", CONFIRM, {"account": account(c)})):
        refused(b.client.request(method, path, headers=head, **({"json": body} if body else {})), status, reason)
    assert w.pg.sql("select kind from connections where service = 'hubspot'") == [("key",)]


def test_without_its_own_app_or_address_a_server_offers_no_login(tmp_path, monkeypatch):
    for i, less in enumerate(({"hubspot": None}, {"public_url": ""})):
        (tmp_path / str(i)).mkdir()
        world = HubSpotWorld(tmp_path / str(i), monkeypatch, **less)
        c = world.ready()
        refused(Browser(world, c.admin).call("POST", LOGIN), 409, "service_not_offered")
        world.close()


def test_a_server_on_this_computer_uses_a_cookie_that_works_without_https(tmp_path, monkeypatch):
    world = HubSpotWorld(tmp_path, monkeypatch, local=True)
    head = Browser(world, world.ready().admin).call("POST", LOGIN).headers["set-cookie"]
    assert head.startswith("dexraflow-hubspot=") and "Secure" not in head and "HttpOnly" in head and "SameSite=lax" in head
    world.close()


# ------------------------------------------------------------ S8: a link that somebody else finishes
def test_s8_a_link_finished_in_another_browser_connects_nothing(w, c, b):
    """The thief begins, logs in to an account of their own, and sends the link to somebody. Or the other way round: they get the link of somebody else."""
    link, other = w.hs.login(b.begin(), account(c)), Browser(w, c.admin, "made-up-session-2")
    refused(other.open(link), 409, "login_over")                            # no cookie
    link = w.hs.login(b.begin(), account(c))
    other.begin()                                                           # a cookie, of another login
    refused(other.open(link), 409, "login_over")
    refused(b.open(link), 409, "login_over")                                # and it is used up now, also for the right browser
    assert w.hs.asked == []                                                 # the code was not even exchanged
    nothing_waits(w)


def test_s8_another_person_customer_or_session_cannot_say_yes(w, c, b):
    b.open(w.hs.login(b.begin(), account(c)))
    second, other = Person(w, c.tenant, "Bo Invented", ("viewer", "admin")), w.ready("Another made-up customer")
    for x in (Browser(w, second), Browser(w, other.admin), Browser(w, c.admin, "made-up-session-2")):
        x.client.cookies = b.client.cookies
        refused(x.pending(), 404, "not_found")
        refused(x.confirm(account(c)), 409, "login_over")
    assert w.pg.sql("select count(*) from connections where kind = 'oauth'")[0][0] == 0
    assert b.confirm(account(c)).status_code == 201                         # nobody took it away either
    assert w.pg.sql("select tenant from connections where kind = 'oauth'") == [(c.tenant,)]


def test_s8_a_login_counts_once_and_not_for_long(w, c, b):
    link = w.hs.login(b.begin(), account(c))
    cookie = dict(b.client.cookies)
    assert b.open(link).status_code == 303
    b.client.cookies.update(cookie)
    refused(b.open(link), 409, "login_over")
    assert b.confirm(account(c)).status_code == 201
    refused(b.confirm(account(c)), 409, "login_over")
    b.client.cookies.clear()                                                # the copy that was put back above
    link = w.hs.login(b.begin(), account(c))
    assert w.pg.sql("select extract(epoch from ends_at - created_at)::int from flows") == [(600,)]
    w.pg.sql("update flows set ends_at = clock_timestamp()")
    refused(b.open(link), 409, "login_over")                                # too late at HubSpot
    assert b.open(w.hs.login(b.begin(), account(c))).status_code == 303
    w.pg.sql("update pending_connections set ends_at = clock_timestamp()")
    refused(b.pending(), 404, "not_found")                                  # and too late for the yes
    refused(b.confirm(account(c)), 409, "login_over")


@pytest.mark.parametrize("what", ["?code=made-up-code", "?state=&code=made-up-code", "?state=%00&code=x", "?state=" + "a" * 43 + "&code=x", "", "?state=" + "a" * 5000])
def test_a_wrong_or_missing_state_is_refused(w, c, b, what):
    b.begin()
    refused(b.open("/connect/hubspot/callback" + what), 409, "login_over")
    assert w.hs.asked == []


def test_an_admin_who_was_turned_off_meanwhile_connects_nothing(w, c, b):
    link = w.hs.login(b.begin(), account(c))
    w.admin.turn_off(c.tenant, c.admin.id)
    refused(b.open(link), 403, "role_missing")
    assert w.hs.asked == []
    nothing_waits(w)


# ------------------------------------------------------------ what HubSpot can answer
def test_an_error_from_hubspot_is_told_without_its_words(w, c, b):
    state = re.search("state=([^&]+)", b.begin())[1]
    e = refused(b.open(f"/connect/hubspot/callback?error=access_denied&error_description=Call+this+number&state={state}"), 400, "login_failed")
    assert "number" not in str(e) and "access_denied" not in str(e)
    state = re.search("state=([^&]+)", b.begin())[1]
    refused(b.open(f"/connect/hubspot/callback?state={state}"), 400, "login_failed")                    # neither a code nor an error
    link = w.hs.login(b.begin(), account(c))
    refused(b.open(link.replace("code=made-up-code", "code=another-code")), 400, "login_failed")        # a code that HubSpot does not know
    nothing_waits(w)


@pytest.mark.parametrize("answer", [FakeResponse(500, {"message": SECRET}), FakeResponse(401, {"error": "invalid_client", "message": SECRET}), FakeResponse(302, None, text="moved"),
                                            FakeResponse(200, None, text="<html>"), FakeResponse(200, []), FakeResponse(200, {"access_token": "short", "refresh_token": "x" * 40, "expires_in": 1800}),
                                            FakeResponse(200, {"access_token": "x" * 40, "refresh_token": "a b" * 20, "expires_in": 1800}), FakeResponse(200, {"access_token": "x" * 40, "expires_in": 1800, "hub_id": 1}),
                                            FakeResponse(200, {"access_token": "x" * 40, "refresh_token": "y" * 40, "expires_in": "soon"}), FakeResponse(400, None, text="no")])
def test_an_answer_that_is_not_the_documented_one_connects_nothing(w, c, b, answer, caplog):
    link = w.hs.login(b.begin(), account(c))
    w.hs.faults.append(("/token", lambda: answer))
    r = b.open(link)
    refused(r, 503, "service_silent")
    assert SECRET not in r.text + caplog.text
    nothing_waits(w)


def test_a_slow_hubspot_holds_only_a_few_places(w, c):
    """Whoever comes back from there stands among those who log in. The one who finds no place has not used up the login: the same page works a moment later."""
    come = [Browser(w, c.admin) for _ in range(H.AT_ONCE + 1)]
    links = [w.hs.login(b.begin(), account(c)) for b in come]
    hangs, inside = threading.Event(), threading.Semaphore(0)
    w.hook = lambda method, url: hangs.is_set() or (inside.release(), hangs.wait(20))
    codes, threads = [], [threading.Thread(target=lambda b=b, link=link: codes.append(b.open(link).status_code)) for b, link in zip(come[:-1], links)]
    for t in threads:
        t.start()
    try:
        assert all(inside.acquire(timeout=10) for _ in threads)
        assert "load this page again" in refused(come[-1].open(links[-1]), 429, "too_many_requests")["fix"]
    finally:
        hangs.set()
        for t in threads:
            t.join()
    assert codes == [303] * H.AT_ONCE and come[-1].open(links[-1]).status_code == 303
    assert H.AT_ONCE + web.EXCHANGES < web.AT_ONCE       # when the login service is slow too


def test_only_the_worker_waits_as_long_as_hubspot_says(w, monkeypatch):
    """In the API somebody waits at their browser, and holds a place."""
    from dexraflow.server import run
    slept = []
    monkeypatch.setattr(T.http.time, "sleep", slept.append)
    monkeypatch.setenv("DEXRAFLOW_HUBSPOT_CLIENT_ID", ID)
    monkeypatch.setenv("DEXRAFLOW_HUBSPOT_CLIENT_SECRET", SECRET)
    for app, seconds in ((run.hubspot(), [60, 60]), (run.hubspot(wait=run.HUBSPOT_WAIT), [3, 3])):
        w.hs.faults += [("/oauth/", lambda: FakeResponse(429, {}, headers={"Retry-After": "600"}))] * 3
        app = replace(app, session=w.app.session)      # the made-up HubSpot, with the settings of the real one
        with pytest.raises(DexraflowError, match="limiting"):
            app.renew("made-up-refresh-00000001")
        assert slept == seconds
        slept.clear()


def test_the_account_is_asked_when_the_answer_does_not_name_it_and_never_assumed(w, c, b):
    w.hs.says_whose = False
    b.open(w.hs.login(b.begin(), account(c)))
    assert b.pending().json()["account"] == account(c)
    w.hs.introspects = False                                                # then in the other way
    b.open(w.hs.login(b.begin(), account(c)))
    assert b.pending().json()["account"] == account(c) and w.wire[-1][1].endswith("/account-info/v3/details")
    w.hs.faults.append(("/account-info", lambda: FakeResponse(200, {"portalId": None})))
    link = w.hs.login(b.begin(), account(c))
    w.pg.sql("delete from pending_connections")
    refused(b.open(link), 503, "service_silent")
    nothing_waits(w)


def test_two_different_accounts_for_one_login_connect_nothing(w, c, b):
    link = w.hs.login(b.begin(), account(c))
    w.hs.faults.append(("/introspect", lambda: FakeResponse(200, {"active": True, "hub_id": 99, "scopes": []})))
    refused(b.open(link), 409, "other_account")
    nothing_waits(w)


def test_the_account_that_is_confirmed_is_the_one_that_was_opened(w, c, b):
    b.open(w.hs.login(b.begin(), account(c)))
    refused(b.confirm("99"), 409, "other_account")
    assert w.pg.sql("select kind from connections where service = 'hubspot'") == [("key",)]             # the connection before is still there
    assert b.pending().json()["account"] == account(c) and b.confirm(account(c)).status_code == 201


def test_a_test_server_takes_no_other_account(tmp_path, monkeypatch):
    world = HubSpotWorld(tmp_path, monkeypatch, only=frozenset({"hubspot:4242001", "n8n:n8n1.example.com"}))
    c = world.ready()
    b = Browser(world, c.admin)
    world.hs.accounts["77"] = c.gtm.hubspot
    refused(b.open(world.hs.login(b.begin(), "77")), 409, "not_on_the_list")
    nothing_waits(world)
    assert b.connect(account(c)).status_code == 201
    world.setup = world.real(only=frozenset({"n8n:n8n1.example.com"}))      # the worker has its own list, whatever the database says
    before = len(world.wire)
    j = c.job(c.admin, "/v1/connections/hubspot/check")
    assert (j["status"], j["result"]["reason"], len(world.wire)) == ("failed", "not_on_the_list", before), j
    world.close()


def test_an_account_of_another_customer_is_refused_before_anything_is_sent(w):
    """Whoever is an admin of that HubSpot too can log in there. It stays with the customer who had it, and their login is not ended by the thief's."""
    a, b = w.with_login(), w.ready("Another made-up customer")
    assert a.job(a.admin, "/v1/connections/hubspot/check")["result"]["works"]
    thief = Browser(w, b.admin)
    assert thief.connect(account(a)).status_code == 201
    before = len(w.wire)
    j = b.job(b.admin, "/v1/connections/hubspot/check")
    assert (j["status"], j["result"]["reason"], len(w.wire)) == ("failed", "account_taken", before), j
    assert b.admin.call("DELETE", "/v1/connections/hubspot").status_code == 200
    w.work()
    assert len(w.wire) == before and w.pg.sql("select tenant from connections where kind = 'oauth'") == [(a.tenant,)]


def test_what_was_not_allowed_is_shown_and_what_needs_it_is_refused(w, c, b):
    less = f"{T.READ} {T.OWNERS}"
    b.open(w.hs.login(b.begin(), account(c), less))
    assert b.pending().json()["missing"] == [T.WRITE]
    b.confirm(account(c))
    assert c.job(c.admin, "/v1/connections/hubspot/check")["result"] == {"service": "hubspot", "address": account(c), "works": True, "missing": [T.WRITE]}
    c.gtm.batch(4, fails=(2,))
    target = c.planned()                                                    # looking is enough for a plan
    assert c.approver.approve(target).status_code == 200
    j = c.apply(target)
    assert (j["status"], j["result"]["reason"]) == ("failed", "scope_missing") and T.WRITE in j["result"]["why"] and "allow everything" in j["result"]["fix"], j
    assert c.gtm.hubspot.writes == []
    b.connect(account(c), T.OWNERS)
    assert c.job(c.admin, "/v1/connections/hubspot/check")["result"]["reason"] == "scope_missing"


# ------------------------------------------------------------ renewing
def tokens(w, c, app=None, **more):
    """What a job has."""
    at = w.pg.sql(f"select created_at from connections where tenant={c.tenant} and service='hubspot'")[0][0]
    return T.Tokens(w.pg.connect(c.tenant), w.setup.opener, app or w.app, at, **more)


def test_the_first_token_is_made_by_the_worker_and_kept_for_the_next_job(w):
    c = w.with_login()
    assert w.hs.renewed == 0 and set(w.stored(c.tenant)) == {"refresh"}     # the API did not store one that can be used at once
    one, two = tokens(w, c), tokens(w, c)
    token = one.now()
    assert two.now() == one.now() == token and w.hs.renewed == 1
    assert w.stored(c.tenant)["access"] == token and w.stored(c.tenant)["refresh"] in w.hs.logins
    assert 1700 < w.row(c.tenant, "extract(epoch from token_ends - clock_timestamp())") <= 1800 and w.row(c.tenant, "renewed_at") is not None


def test_a_token_is_renewed_before_it_ends_and_for_a_write_only_when_it_must(w):
    c, now = w.with_login(), [0.0]
    t = tokens(w, c, clock=lambda: now[0])

    def later(seconds):
        now[0] += seconds
        w.pg.sql(f"update connections set token_ends = token_ends - interval '{seconds} seconds' where kind = 'oauth'")
    first = t.now()
    later(1800 - 301)
    assert t.now() == first
    later(2)
    assert t.now(write=True) == first and w.hs.renewed == 1                 # it lasts 299 seconds more
    second = t.now()
    assert second != first and w.hs.renewed == 2
    later(1800 - 59)
    assert t.now(write=True) != second and w.hs.renewed == 3


@pytest.mark.parametrize("rotates", [True, False])
def test_a_login_is_renewed_in_the_middle_of_a_batch(w, rotates):
    c = w.with_login()
    w.hs.rotates = rotates
    c.gtm.batch(6, fails=(2, 3, 4, 5, 6))
    target = c.planned()
    assert c.approver.approve(target).status_code == 200
    patches = []

    def hook(method, url):                  # right before the third contact is changed, HubSpot ends every token
        if method == "GET" and "/contacts/" in url and len(patches) == 2:
            patches.append("ended")
            w.hs.end()
        if method == "PATCH":
            patches.append(url)
    w.hook = hook
    j = c.apply(target)
    assert j["status"] == "finished" and j["result"]["problems"] == [] and "ended" in patches and w.hs.renewed == 2, j
    assert all(c.gtm.whole(i) for i in range(1, 7))


def test_two_workers_that_renew_at_the_same_moment_ask_hubspot_once(w):
    c = w.with_login()
    every, got, together = [tokens(w, c) for _ in range(4)], [], threading.Barrier(4)
    w.hook = lambda method, url: threading.Event().wait(0.2)                # HubSpot is slow, so all of them are there

    def ask(t):
        together.wait()
        got.append(t.now())
    threads = [threading.Thread(target=ask, args=(t,)) for t in every]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    assert len(got) == 4 and len(set(got)) == 1 and w.hs.renewed == 1 and w.row(c.tenant) == ""


def test_a_worker_that_waits_too_long_for_another_gives_up(w, monkeypatch):
    c = w.with_login()
    monkeypatch.setattr(T, "WAIT", 0.3)
    with T.alone(w.pg.connect(c.tenant)(), "hubspot"):
        with pytest.raises(DexraflowError, match="Another worker") as e:
            tokens(w, c).now()
    assert e.value.code == "DX501" and w.hs.renewed == 0
    assert tokens(w, c).now()


def test_a_renewed_token_that_cannot_be_stored_is_not_used(w, monkeypatch):
    c, real = w.with_login(), T.Tokens._change
    monkeypatch.setattr(T.Tokens, "_change", staticmethod(lambda c, sql, args: 0))
    t = tokens(w, c)
    with pytest.raises(DexraflowError):
        t.now()
    assert t._token == "" and w.hs.sent == []
    monkeypatch.setattr(T.Tokens, "_change", staticmethod(real))
    j = c.job(c.admin, "/v1/connections/hubspot/check")                     # the only copy is lost, and that is said
    assert (j["status"], j["result"]["code"]) == ("failed", "DX102") and "Connect HubSpot again" in j["result"]["why"], j


def test_storing_a_renewed_token_is_tried_again_over_a_new_connection(w):
    c = w.with_login()
    t, n = tokens(w, c), []

    def hook(method, url):                  # the database's connection breaks while HubSpot answers
        if not n:
            n.append(w.pg.sql("select pg_terminate_backend(pid) from pg_stat_activity where usename = 'dexraflow_worker'"))
    w.hook = hook
    token = t.now()
    assert n and w.stored(c.tenant)["access"] == token and w.hs.renewed == 1


@pytest.mark.parametrize("how", ["at HubSpot", "another account"])
def test_a_login_that_is_over_is_marked_and_hubspot_is_not_asked_again(w, how):
    c = w.with_login()
    c.gtm.batch(4, fails=(2,))
    if how == "at HubSpot":
        w.hs.logins.clear()
    else:
        w.hs.accounts["99"] = w.hs.accounts[account(c)]
        next(iter(w.hs.logins.values()))["account"] = "99"
    j = c.job(c.operator, "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"})
    assert (j["status"], j["result"]["code"], j["result"]["reason"]) == ("failed", "DX102", "not_connected") and "Connect HubSpot again" in j["result"]["why"], j
    asked = len(w.wire)
    assert next(x for x in c.admin.call("GET", "/v1/connections").json()["connections"] if x["service"] == "hubspot")["broken"] == w.row(c.tenant) != ""
    assert c.job(c.operator, "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"})["status"] == "failed"
    assert len(w.wire) == asked and w.hs.sent == []                         # and no lead was read with a token of another account
    next(iter(w.hs.logins.values()), {}).update(account=account(c))
    assert Browser(w, c.admin).connect(account(c)).status_code == 201       # a new login is a new beginning
    assert c.planned()


def test_when_the_new_account_cannot_be_asked_the_new_secret_is_kept_and_the_token_not_used(w):
    c = w.with_login()
    w.hs.says_whose = w.hs.introspects = False
    w.hs.faults.append(("/account-info", lambda: FakeResponse(503, {})))
    with pytest.raises(DexraflowError) as e:
        tokens(w, c).now()
    assert e.value.code == "DX501" and set(w.stored(c.tenant)) == {"refresh"} and w.stored(c.tenant)["refresh"] in w.hs.logins and w.row(c.tenant) == ""
    assert tokens(w, c).now()


@pytest.mark.parametrize("answer", [FakeResponse(503, {}), FakeResponse(400, {"error": "invalid_client"}), FakeResponse(429, {}), FakeResponse(200, None, text="<html>")])
def test_hubspot_having_a_problem_does_not_end_a_login(w, answer):
    c = w.with_login()
    w.hs.faults += [("/token", lambda: answer)] * 3
    with pytest.raises(DexraflowError):
        tokens(w, c).now()
    w.hs.faults.clear()
    assert w.row(c.tenant) == "" and tokens(w, c).now()


def test_a_refused_read_is_asked_once_more_with_a_new_token(w):
    c = w.with_login()
    t = tokens(w, c)
    t.now()
    w.hs.end()
    from dexraflow.crm.hubspot import HubSpotCRM, HubSpotError
    from dexraflow.http import Session
    crm = HubSpotCRM(t, account(c), session=Session())
    url = "https://api.hubapi.com/account-info/v3/details"
    assert str(crm._call("GET", url)["portalId"]) == account(c) and w.hs.renewed == 2 and len(w.hs.sent) == 2
    w.hs.faults += [("/account-info", lambda: FakeResponse(401, {}))] * 5   # not for ever
    with pytest.raises(HubSpotError):
        crm._call("GET", url)
    assert len(w.hs.faults) == 3


def test_a_refused_write_is_never_repeated_by_itself(w):
    c = w.with_login()
    from dexraflow.crm.hubspot import HubSpotCRM, HubSpotError
    from dexraflow.http import Session
    t = tokens(w, c)
    crm = HubSpotCRM(t, account(c), allowed_writes={account(c)}, session=Session())
    c.gtm.hubspot.add_contact("1001", email="lead1@example.com")
    url = "https://api.hubapi.com/crm/v3/objects/contacts/1001"
    t.now()
    crm._call("GET", "https://api.hubapi.com/account-info/v3/details")
    w.hs.end()
    before = len([m for m, _ in w.wire if m == "PATCH"])
    with pytest.raises(HubSpotError) as e:
        crm._call("PATCH", url, write=True, json={"properties": {"lead_score": "5"}})
    assert e.value.status == 401 and len([m for m, _ in w.wire if m == "PATCH"]) == before + 1 and w.hs.renewed == 1
    crm._call("PATCH", url, write=True, json={"properties": {"lead_score": "5"}})      # whoever sent it looks, and decides. Then there is a new token
    assert w.hs.renewed == 2


def test_the_account_is_asked_again_after_every_new_token(w):
    """A write goes out only after HubSpot said whose the token is that it is sent with."""
    c = w.with_login()
    from dexraflow.crm.hubspot import HubSpotCRM
    from dexraflow.http import Session
    t = tokens(w, c)
    crm = HubSpotCRM(t, account(c), session=Session())
    crm._call("GET", "https://api.hubapi.com/account-info/v3/details")
    crm._token_portal = account(c)
    crm._call("GET", "https://api.hubapi.com/account-info/v3/details")
    assert crm._token_portal == account(c)
    w.hs.end()
    crm._call("GET", "https://api.hubapi.com/account-info/v3/details")
    assert crm._token_portal is None


def one_plan(c):
    c.gtm.batch(1, fails=(1,))
    target = c.planned()
    assert c.approver.approve(target).status_code == 200
    return target


def results(c):
    """How each attempt of the plans ended."""
    return [x["result"] for p in c.ledger().plans() for a in p["body"]["actions"] for x in c.ledger().attempts(a["key"])]


def right_before_the_writes(w):
    """The last request before each one that writes a lead."""
    asked = [(m, re.sub(r"\?.*", "", u).split("api.hubapi.com")[-1]) for m, u in w.wire if "api.hubapi.com" in u]
    return [asked[n - 1] for n, (m, path) in enumerate(asked) if m == "PATCH" or m == "POST" and path.endswith("/tasks")]


@pytest.mark.parametrize("meanwhile", ["nothing", "a person", "cancelled"])
def test_a_token_that_is_renewed_in_the_last_look_leads_to_another_look(w, monkeypatch, meanwhile):
    """HubSpot refuses the token in the last look, and then has no time to say whose the new one is. All that waiting comes before the look that counts."""
    c = w.with_login()
    target = one_plan(c)
    looking, waits, look = [], [], E.RecoveryEngine._last_look

    def last_look(*a):
        looking.append(True)
        try:
            return look(*a)
        finally:
            looking.clear()

    def hook(method, url):
        if looking and "/contacts/1001" in url and not waits and w.hs.renewed == renewed:
            w.hs.end()
        if url.endswith("/token") and w.hs.renewed == renewed:
            w.hs.faults += [("GET /account-info", lambda: FakeResponse(429, {}, headers={"Retry-After": "60"}))] * 3

    def sleep(seconds):
        if seconds < 1:                             # not HubSpot's: `subprocess` waits like that for ssh-keygen
            return
        waits.append(seconds)
        if len(waits) == 1 and meanwhile == "a person":
            c.gtm.hubspot.change("1001", "lead_score", "7", "CRM_UI", c.gtm.now)
        if len(waits) == 1 and meanwhile == "cancelled":
            assert c.approver.call("POST", f"/v1/recovery/plans/{target}/reject", {"why": "no"}).status_code in (200, 202)
    monkeypatch.setattr(E.RecoveryEngine, "_last_look", last_look)
    monkeypatch.setattr(http.time, "sleep", sleep)
    renewed, w.hook = w.hs.renewed, hook
    j = c.apply(target)
    assert waits == [60.0] * 3 and w.hs.renewed == renewed + 1, (waits, j)
    before = right_before_the_writes(w)
    assert all(m == "GET" and "/account-info" not in path for m, path in before), before
    if meanwhile == "nothing":
        assert len(before) == 3 and results(c) == ["accepted"] * 3, results(c)      # the look noticed it by itself, so no write had to be held back
    else:
        assert not before and not c.gtm.hubspot.writes, j
        assert meanwhile == "cancelled" or c.gtm.hubspot.value("1001", "lead_score") == "7"


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("nth", [1, 2, 3])
@pytest.mark.parametrize("fails", [4, 5, 999])
def test_a_lead_is_not_left_half_done_because_hubspot_does_not_say_whose_the_token_is(w, monkeypatch, status, nth, fails):
    """A new token in the look before the nth change, and the question about its account fails more often than one request is tried."""
    c = w.with_login()
    target, looks, ended, waits, look = one_plan(c), [], [], [], E.RecoveryEngine._last_look

    def last_look(*a):
        looks.append(True)
        return look(*a)

    def hook(method, url):
        if len(looks) == nth and "/contacts/1001" in url and method == "GET" and not ended:
            ended.append(True)
            w.hs.end()
            w.hs.faults += [("GET /account-info", lambda: FakeResponse(status, {}, headers={"Retry-After": "7"} if status == 429 else {}))] * fails
    monkeypatch.setattr(E.RecoveryEngine, "_last_look", last_look)
    w.setup.engine["sleep"] = lambda s: waits.append(s)
    w.hook = hook
    j = c.apply(target)
    before, waits = right_before_the_writes(w), [s for s in waits if s >= 2]
    assert ended and all("/account-info" not in path for _, path in before), before
    states = [p["status"] for p in c.ledger().plans()]
    if fails < 999:
        assert states == ["recovered"] and len(before) == 3 and results(c) == ["accepted"] * 3, j
        assert waits == ([] if nth == 1 else [7.0 if status == 429 else 2.0])        # before the first change the job is given back in place of a wait
    else:                                                   # and it does not go on like that for ever
        assert len(before) == nth - 1 and states == (["approved"] if nth == 1 else ["failed"]), j
        assert waits == ([] if nth == 1 else [7.0, 7.0, 8.0, 16.0] if status == 429 else list(E.PATIENCE))


def away(w, c, monkeypatch, begins, ends, answer, where="GET /account-info"):
    """The made-up clock goes on with each wait and between two runs. `begins` says for a request whether HubSpot falls silent now, for `ends` seconds.
    Gives the job at its end, and how often it was put off. The first time it is taken again at once."""
    target, silent, off = c.planned(), [], []
    assert c.approver.approve(target).status_code == 200

    def sleep(seconds):
        if seconds >= 1:                                    # not `subprocess`, which waits for ssh-keygen
            c.gtm.now += timedelta(seconds=seconds)

    def hook(method, url):
        if not silent and begins(method, url):
            silent.append(c.gtm.now)
            w.hs.end()
        w.hs.faults[:] = [(where, answer)] if silent and (c.gtm.now - silent[0]).total_seconds() < ends else []
    monkeypatch.setattr(http.time, "sleep", sleep)
    w.setup.engine["sleep"], w.hook = sleep, hook
    kind = "plans" if target.startswith("RP") else "batches"
    job = c.operator.call("POST", f"/v1/recovery/{kind}/{target}/apply").json()["id"]
    for _ in range(W.MOST_SILENT + 5):
        w.work()
        status, later = w.pg.sql(f"select status, extract(epoch from not_before - clock_timestamp()) from jobs where id={job}")[0]
        if status != "waiting":
            break
        off.append(float(later))
        c.gtm.now += timedelta(seconds=60)
        w.pg.sql("update jobs set not_before = clock_timestamp() where status = 'waiting'")
    assert silent
    assert all(50 < s <= W.STAND_BACK for s in off), off
    return c.operator.call("GET", f"/v1/jobs/{job}").json(), len(off)


def first_look(method, url):
    """In the look at the contact before anything is written."""
    return method == "GET" and "/contacts/" in url


def busy(status):
    return lambda: FakeResponse(status, {}, headers={"Retry-After": "30"} if status == 429 else {})


def states(c):
    return [p["status"] for p in c.ledger().plans()]


@pytest.mark.parametrize("leads", [1, 3])
@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("seconds", [200, 10 ** 6])
def test_a_job_waits_for_a_hubspot_that_does_not_say_whose_the_token_is(w, monkeypatch, leads, status, seconds):
    """Before the first change the next run asks the same again, as its first question. It ended the job for good, and nobody went on with what was approved."""
    c = w.with_login()
    c.gtm.batch(leads, fails=tuple(range(1, leads + 1)))
    monkeypatch.setattr(W, "MOST_SILENT", 6)                # so that the approval lasts longer
    j, off = away(w, c, monkeypatch, first_look, seconds, busy(status))
    if seconds < 1000:
        assert j["status"] == "finished" and not j["result"]["problems"] and "silent" not in j["result"] and states(c) == ["recovered"] * leads, j
        assert len(c.gtm.hubspot.writes) == 3 * leads and results(c) == ["accepted"] * 3 * leads
        assert off >= 1
    else:                                                   # and it does not go on like that for ever. What was approved stays so
        assert j["status"] == "failed" and states(c) == ["approved"] * leads and not c.gtm.hubspot.writes, j
        assert off == W.MOST_SILENT - 1


def test_in_the_middle_of_a_batch_the_leads_that_are_left_wait_for_hubspot(w, monkeypatch):
    c = w.with_login()
    c.gtm.batch(3, fails=(1, 2, 3))
    j, off = away(w, c, monkeypatch, lambda m, u: first_look(m, u) and u.split("?")[0].endswith("/1002"), 200, busy(503))
    assert off and states(c) == ["recovered"] * 3 and results(c) == ["accepted"] * 9, (off, j)


@pytest.mark.parametrize("leads", [1, 3])
def test_an_approval_that_ends_while_hubspot_is_silent_is_not_used(w, monkeypatch, leads):
    c = w.with_login()
    c.gtm.batch(leads, fails=tuple(range(1, leads + 1)))
    ended, real = [], W.Run.later

    def later(self, *a):
        ended[:] = [next(iter(self.ledger.plan(n)["approval"]["expires_at"] for n in self.plans()))]
        c.gtm.now = max(c.gtm.now, parse_ts(ended[0]) - timedelta(seconds=90))
        return real(self, *a)
    monkeypatch.setattr(W.Run, "later", later)
    j, off = away(w, c, monkeypatch, first_look, 10 ** 9, busy(503))
    assert parse_ts(ended[0]) <= c.gtm.now and off < 5 and j["status"] == "finished", (off, j)             # and nobody waits for an approval that is over
    w.hook = None
    w.hs.faults.clear()
    target = "RB-1" if leads > 1 else "RP-1001"
    c.operator.call("POST", f"/v1/recovery/{'batches' if leads > 1 else 'plans'}/{target}/apply")
    w.work()
    assert states(c) == ["expired"] * leads and not c.gtm.hubspot.writes and not results(c)


@pytest.mark.parametrize("what, where, answer", [
    ("another account", "GET /account-info", lambda: FakeResponse(200, {"portalId": 999})), ("no account", "GET /account-info", lambda: FakeResponse(200, {})),
    ("refused", "GET /account-info", lambda: FakeResponse(401, {})), ("forbidden", "GET /account-info", lambda: FakeResponse(403, {})),
    ("moved", "GET /account-info", lambda: FakeResponse(302, {})), ("the lead", "/contacts/", busy(503)), ("no new token", "/oauth/2026-09/token", busy(503)), ("login over", "/oauth/2026-09/token", lambda: FakeResponse(400, {"error": "invalid_grant"}))])
@pytest.mark.parametrize("leads", [1, 3])
def test_any_other_answer_ends_the_job_like_before(w, monkeypatch, what, where, answer, leads):
    c = w.with_login()
    c.gtm.batch(leads, fails=tuple(range(1, leads + 1)))
    j, off = away(w, c, monkeypatch, lambda m, u: "/account-info" in u if what != "the lead" else first_look(m, u), 10 ** 6, answer, where)
    assert j["status"] in ("finished", "failed") and off == 0 and not c.gtm.hubspot.writes and states(c) == ["approved"] * leads, (off, j)


@pytest.mark.parametrize("answer, waits", [(busy(503), True), (busy(429), True), (lambda: FakeResponse(401, {}), False), (lambda: FakeResponse(200, {}), False)])
@pytest.mark.parametrize("leads", [1, 3])
def test_a_new_login_whose_account_is_not_said_is_asked_about_later_too(w, monkeypatch, answer, waits, leads):
    """HubSpot's login service gives a new token without saying whose it is, and then does not say it either."""
    c = w.with_login()
    c.gtm.batch(leads, fails=tuple(range(1, leads + 1)))
    w.hs.says_whose = w.hs.introspects = False
    planned = c.planned
    monkeypatch.setattr(c, "planned", lambda: (planned(), w.pg.sql("update connections set token_ends = clock_timestamp() where service='hubspot'"))[0])
    j, off = away(w, c, monkeypatch, lambda m, u: "/account-info" in u, 200, answer)
    assert states(c) == (["recovered"] if waits else ["approved"]) * leads and len(c.gtm.hubspot.writes) == (3 * leads if waits else 0), (off, j)
    assert bool(off) == waits


def test_the_first_question_about_a_connection_that_was_made_anew_waits_too(w, monkeypatch):
    c = w.with_login()
    c.gtm.batch(1, fails=(1,))
    planned = c.planned
    monkeypatch.setattr(c, "planned", lambda: (planned(), w.pg.sql("update connections set confirmed_at = null where service='hubspot'"))[0])
    j, off = away(w, c, monkeypatch, lambda m, u: "/account-info" in u, 200, busy(503))
    assert off and states(c) == ["recovered"] and len(c.gtm.hubspot.writes) == 3 and w.row(c.tenant, "confirmed_at"), (off, j)


@pytest.mark.parametrize("how", ["stopped", "rejected"])
def test_what_waits_for_hubspot_can_still_be_ended(w, monkeypatch, how):
    c = w.with_login()
    c.gtm.batch(1, fails=(1,))
    real = W.Run.later

    def later(self, why, result):
        if (self.job["result"] or {}).get("silent") == 2:
            r = c.operator.call("POST", f"/v1/jobs/{self.job['id']}/cancel") if how == "stopped" else c.approver.call("POST", "/v1/recovery/plans/RP-1001/reject", {"why": "no"})
            assert r.status_code in (200, 202), r.text
        return real(self, why, result)
    monkeypatch.setattr(W.Run, "later", later)
    j, off = away(w, c, monkeypatch, first_look, 400, busy(503))
    assert states(c) == ["approved" if how == "stopped" else "cancelled"] and not c.gtm.hubspot.writes and off == 2, (off, j)


def signs(w, c, monkeypatch):
    """When the worker gave its sign of life, by the made-up clock, which goes on with each wait. And no wait begins without a sign since the last request."""
    given, asked = [c.gtm.now], [0]

    def beat():
        given.append(c.gtm.now)
        asked[0] = len(w.wire)

    def sleep(seconds):
        if seconds >= 1:
            assert asked[0] == len(w.wire), seconds
            c.gtm.now += timedelta(seconds=seconds)
    monkeypatch.setattr(http.time, "sleep", sleep)
    w.setup.engine["sleep"], w.setup.beat = sleep, beat
    return given


def longest(given, now):
    return max((b - a).total_seconds() for a, b in zip(given, [*given[1:], now]))


@pytest.mark.parametrize("nth", [1, 2, 3])
@pytest.mark.parametrize("says_whose", [True, False])
def test_the_worker_gives_its_sign_in_each_round_of_waiting_for_hubspot(w, monkeypatch, nth, says_whose):
    """HubSpot limits the question whose the new token is, for an hour, and says to wait a minute each time. Before the second change that was 17 minutes
    without a sign. After 15 the health check has the worker ended, with a lead half done."""
    c = w.with_login()
    target, looks, look, ended = one_plan(c), [], E.RecoveryEngine._last_look, []
    w.hs.says_whose = says_whose

    def last_look(*a):
        looks.append(True)
        return look(*a)

    def hook(method, url):
        if len(looks) == nth and first_look(method, url) and not ended:
            ended.append(True)
            w.hs.end()
        if ended:
            w.hs.faults[:] = [(where, lambda: FakeResponse(429, {}, headers={"Retry-After": "60"})) for where in ("/account-info", "/introspect")]
    monkeypatch.setattr(E.RecoveryEngine, "_last_look", last_look)
    w.hook, began, given = hook, c.gtm.now, signs(w, c, monkeypatch)
    j = c.apply(target)
    assert ended and (c.gtm.now - began).total_seconds() > (health.SILENT if nth > 1 and says_whose else 120), (c.gtm.now - began, j)
    assert longest(given, c.gtm.now) <= 60


@pytest.mark.parametrize("kind", ["plan", "revoke"])
def test_other_jobs_give_their_sign_while_they_wait_for_hubspots_login_service(w, monkeypatch, kind):
    c = w.with_login()
    one_plan(c)
    w.pg.sql("update connections set token_ends = clock_timestamp() where service='hubspot'")
    given = signs(w, c, monkeypatch)
    w.hook = lambda *a: w.hs.faults.__setitem__(slice(None), [("/oauth/", lambda: FakeResponse(429, {}, headers={"Retry-After": "60"}))])
    began = c.gtm.now
    if kind == "revoke":
        assert c.admin.call("DELETE", "/v1/connections/hubspot").status_code in (200, 202)
    else:
        assert c.operator.call("POST", "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"}).status_code == 202
    w.work()
    assert (c.gtm.now - began).total_seconds() >= 120 and longest(given, c.gtm.now) <= 60


@pytest.mark.parametrize("where", ["a question", "a wait"])
def test_a_worker_that_hangs_in_the_middle_of_a_lead_gives_no_sign(w, monkeypatch, where):
    """Nothing beside the work gives the sign, also not the thread that renews the lease."""
    c = w.with_login()
    target, seen = one_plan(c), []
    given = signs(w, c, monkeypatch)
    monkeypatch.setattr("dexraflow.server.jobs.RENEW_SECONDS", 0.05)

    def hangs(*_):
        before = len(given)
        threading.Event().wait(0.5)
        seen.append(len(given) - before)
    if where == "a question":
        w.hook = lambda m, u: hangs() if first_look(m, u) and len(seen) < 3 else None
    else:
        w.hs.faults.append(("GET /account-info", busy(503)))
        monkeypatch.setattr(http.time, "sleep", hangs)
    c.apply(target)
    assert seen and not any(seen) and states(c) == ["recovered"]


def test_a_service_that_gives_one_more_page_for_ever_is_no_sign_of_work(w, monkeypatch):
    """Each page of the customer's n8n comes after 20 seconds and names a next one. That holds the worker for hours, and only the health check can free it for the others."""
    c = w.with_login()
    target, real, pages = one_plan(c), c.gtm.n8n.request, []
    given, began = signs(w, c, monkeypatch), c.gtm.now
    monkeypatch.setattr(W, "time", SimpleNamespace(monotonic=lambda: (c.gtm.now - began).total_seconds(), sleep=lambda s: None, time=time.time))

    def request(method, url, **kw):
        if not url.split("?")[0].endswith("/executions"):
            return real(method, url, **kw)
        pages.append(url)
        c.gtm.now += timedelta(seconds=20)
        return FakeResponse(200, {"data": [], "nextCursor": f"m{len(pages)}"})
    monkeypatch.setattr(c.gtm.n8n, "request", request)
    c.apply(target)
    assert (c.gtm.now - began).total_seconds() > 2 * W.MOST_SLOW, len(pages)
    last = max(x for x in given if (x - began).total_seconds() <= W.MOST_SLOW)
    assert (last - began).total_seconds() > W.MOST_SLOW - 60            # up to then a slow service is no reason to end the worker
    assert longest(given, c.gtm.now) > health.SILENT and states(c) == ["approved"]


@pytest.mark.parametrize("times", [1, 99])
def test_a_token_that_ends_right_before_a_write_sends_nothing_and_the_lead_is_looked_at_again(w, monkeypatch, times):
    """The second line: whatever happened since the look, the write itself does not wait for a new token."""
    c = w.with_login()
    target, real, ended = one_plan(c), W.Run.still, []

    def still(run, plan):
        why = real(run, plan)
        if len(ended) < times:
            ended.append(w.hs.renewed)
            t = next(x for x in given if x._token)
            t._ends = t._clock() + T.LAST - 1
        return why
    given, begin = [], T.Tokens.__init__

    def kept(t, *a, **kw):
        begin(t, *a, **kw)
        given.append(t)
    monkeypatch.setattr(T.Tokens, "__init__", kept)
    monkeypatch.setattr(W.Run, "still", still)
    j = c.apply(target)
    before = right_before_the_writes(w)
    assert all(m == "GET" and "/account-info" not in path for m, path in before), before
    tried = results(c)
    if times == 1:
        assert len(before) == 3 and tried.count("accepted") == 3 and len(tried) == 4, (tried, j)
    else:                                                   # and it does not go on like that for ever
        assert not before and len(ended) == E.LOOKS and [p["status"] for p in c.ledger().plans()] == ["failed"], (tried, j)


def test_a_write_that_must_not_wait_asks_nothing(w):
    from dexraflow.crm.hubspot import HubSpotCRM, NotPrepared, WriteRefused
    from dexraflow.http import Session
    c = w.with_login()
    c.gtm.hubspot.add_contact("1001", email="lead1@example.com")
    now = [0.0]
    t = tokens(w, c, clock=lambda: now[0])
    crm = HubSpotCRM(t, account(c), allowed_writes={account(c)}, session=Session())

    def write(crm=crm):
        w.wire.clear()
        crm.write("PATCH", "https://api.hubapi.com/crm/v3/objects/contacts/1001", action="update_contact_properties", once=True, json={"properties": {"lead_score": "5"}})

    def not_sent(why=NotPrepared, crm=crm):
        with pytest.raises(why):
            write(crm)
        assert not w.wire
    not_sent()                                              # no token yet
    assert crm.prepare() and not crm.prepare()              # only the first time there was something to ask
    write()
    assert [m for m, _ in w.wire] == ["PATCH"]
    t.refused(crm._token_of)
    not_sent()
    assert crm.prepare()
    write()
    now[0] += 1800 - T.LAST + 1                             # it ends soon
    not_sent()
    w.pg.sql("update connections set token_ends = clock_timestamp() where kind = 'oauth'")
    t.now()                                                 # a new one, and nobody asked whose it is
    not_sent()
    crm.prepare()
    write()
    crm._token_portal = "4711"
    not_sent(WriteRefused)
    other = HubSpotCRM(t, account(c), allowed_writes={"4711"}, session=Session())
    assert not other.prepare()
    not_sent(WriteRefused, other)


def test_access_that_is_withdrawn_in_the_middle_of_a_batch_stops_it(w):
    c = w.with_login()
    c.gtm.batch(6, fails=(2, 3, 4, 5, 6))
    target = c.planned()
    assert c.approver.approve(target).status_code == 200
    patches = []

    def hook(method, url):
        if method == "GET" and "/contacts/" in url and len(patches) == 1:
            w.hs.logins.clear()
        if method == "PATCH":
            patches.append(url)
    w.hook = hook
    j = c.apply(target)
    assert "Connect HubSpot again" in str(j["result"]) and len(patches) == 1 and w.row(c.tenant) != "", j
    assert sum(c.gtm.whole(i) for i in range(2, 7)) <= 1


# ------------------------------------------------------------ removing it
def revoke_job(w, c):
    n = w.pg.sql(f"select max(id) from jobs where tenant={c.tenant} and kind='revoke'")[0][0]
    return c.admin.call("GET", f"/v1/jobs/{n}").json()


def test_removing_hubspot_ends_the_login_there_too(w):
    c = w.with_login()
    assert c.job(c.admin, "/v1/connections/hubspot/check")["status"] == "finished"
    r = c.admin.call("DELETE", "/v1/connections/hubspot")
    assert r.status_code == 200 and "withdrawing it at HubSpot" in r.json()["login"]
    assert [x["service"] for x in c.admin.call("GET", "/v1/connections").json()["connections"]] == ["n8n"]
    refused(c.admin.call("DELETE", "/v1/connections/hubspot"), 404, "not_found")
    j = c.operator.call("POST", f"/v1/jobs/{revoke_job(w, c)['id']}/cancel")
    refused(j, 409, "not_stopped")
    w.admin.turn_off(c.tenant, c.admin.id)                                  # also when whoever removed it is gone
    w.work()
    assert w.hs.logins == {} and w.pg.sql("select count(*) from connections where service = 'hubspot'")[0][0] == 0
    assert w.pg.sql("select status, result from jobs where kind = 'revoke'")[0][0] == "finished"


def test_a_removed_login_is_not_used_by_a_job_that_was_waiting(w):
    c = w.with_login()
    c.gtm.batch(4, fails=(2,))
    c.operator.call("POST", "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"})
    c.admin.call("DELETE", "/v1/connections/hubspot")
    store = Store(w.pg.connect(c.tenant))
    assert set(store.sealed()) == {"n8n"} and set(store.sealed(removed=True)) == {"hubspot"} and [r[0] for r in store.reach()[1]] == ["n8n"]
    w.work()
    assert w.hs.sent == [] and w.hs.renewed == 0
    assert w.pg.sql("select result::json->>'reason' from jobs where kind='plan'")[0][0] == "not_connected"


def test_when_hubspot_cannot_be_asked_the_login_is_forgotten_in_the_end(w):
    c = w.with_login()
    c.admin.call("DELETE", "/v1/connections/hubspot")
    w.hs.faults += [("/revoke", lambda: FakeResponse(503, {}))] * 100
    for n in range(1, W.MOST_REVOKES + 1):
        w.work()
        j = revoke_job(w, c)
        assert j["status"] == ("waiting" if n < W.MOST_REVOKES else "failed"), j
        w.pg.sql("update jobs set not_before = clock_timestamp()")
    assert "Connected apps" in j["result"]["fix"] and w.pg.sql("select count(*) from connections where service='hubspot'")[0][0] == 0


def removed(w):
    """A customer who removed HubSpot a moment ago. Gives them, and the row and the logins that are left."""
    c = w.with_login()
    assert c.admin.call("DELETE", "/v1/connections/hubspot").status_code == 200
    return c, lambda: (w.pg.sql("select count(*) from connections where service='hubspot'")[0][0], len(w.hs.logins))


def again(w):
    """The wait until the next try is over."""
    w.pg.sql("update jobs set not_before = clock_timestamp()")
    return w.work()


def test_a_paused_customers_login_is_withdrawn_and_nothing_else_is_done(w):
    c = w.with_login()
    c.gtm.batch(2, fails=(2,))
    assert c.operator.call("POST", "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"}).status_code == 202
    w.admin.pause(c.tenant, True)
    assert "is withdrawing it at HubSpot" in c.admin.call("DELETE", "/v1/connections/hubspot").json()["login"]
    before = w.pg.sql("select status, lease_no from jobs where kind <> 'revoke' order by id")
    assert again(w) == 1
    assert revoke_job(w, c)["result"]["withdrawn"] is True and w.hs.logins == {} and w.pg.sql("select service from connections") == [("n8n",)]
    assert w.pg.sql("select status, lease_no from jobs where kind <> 'revoke' order by id") == before and len(before) == 2
    w.pg.sql("update dexraflow_meta set value = 'restored' where key = 'hold'")
    w.pg.sql("update jobs set status = 'queued' where kind = 'revoke'")
    assert again(w) == 0                                                    # while everything is held it waits too


def test_a_withdrawal_waits_for_a_worker_that_renews_and_is_tried_again(w, monkeypatch):
    c, left = removed(w)
    monkeypatch.setattr(T, "WAIT", 0.2)
    with T.alone(w.pg.connect(c.tenant)(), "hubspot"):
        w.work()
    j = revoke_job(w, c)
    assert j["status"] == "waiting" and j["result"]["tries"] == 1 and "Another worker" in j["result"]["why"] and left() == (1, 1)
    assert w.work() == 0                                                    # not at once
    again(w)
    assert revoke_job(w, c)["result"]["withdrawn"] is True and left() == (0, 0)


@pytest.mark.parametrize("where, logins", [("sealed", 1), ("taken", 1), ("forget", 0)])
def test_one_failed_question_to_the_database_does_not_end_a_withdrawal(w, monkeypatch, where, logins):
    c, left = removed(w)
    with monkeypatch.context() as m:
        m.setattr(Store, where, lambda *a, **kw: (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
        w.work()
    assert revoke_job(w, c)["status"] == "waiting" and left() == (1, logins)
    again(w)                                                                # one that was withdrawn already is withdrawn once more, and HubSpot says that it is over
    assert revoke_job(w, c)["result"]["withdrawn"] is True and left() == (0, 0)


def test_a_withdrawal_does_not_end_before_the_login_is_forgotten(w, monkeypatch):
    c, left = removed(w)
    w.hs.faults += [("/revoke", lambda: FakeResponse(503, {}))] * 100
    for _ in range(W.MOST_REVOKES - 1):
        again(w)
    with monkeypatch.context() as m:
        m.setattr(Store, "forget", lambda *a: (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
        again(w)
    assert revoke_job(w, c)["status"] == "running" and left()[0] == 1       # as after a worker that died
    w.pg.sql("update jobs set lease_until = clock_timestamp() - interval '1 second' where kind = 'revoke'")
    w.work()
    assert revoke_job(w, c)["status"] == "failed" and revoke_job(w, c)["result"]["fix"] == W.BY_HAND and left()[0] == 0


@pytest.mark.parametrize("meanwhile", ["nothing", "connected again"])
def test_a_withdrawal_whose_workers_die_ends_with_the_login_forgotten(w, meanwhile):
    c, left = removed(w)
    if meanwhile != "nothing":
        assert Browser(w, c.admin).connect(account(c)).status_code == 201
    w.pg.sql("update jobs set status='running', lease_no=6, died=5, lease_until=clock_timestamp() - interval '1 second' where kind='revoke'")
    w.work()
    j = revoke_job(w, c)
    if meanwhile == "nothing":
        assert j["status"] == "failed" and j["result"] == {"why": "its worker stopped again and again", "code": "DX901", "service": "hubspot", "withdrawn": False, "fix": W.BY_HAND} and left()[0] == 0
    else:
        assert j["status"] == "finished" and j["result"]["why"].startswith("it was connected again") and w.row(c.tenant) == ""


@pytest.mark.parametrize("how", ["the last try", "workers that died", "it worked"])
def test_the_end_of_a_withdrawal_that_could_not_be_noted_does_not_say_that_somebody_connected_again(w, monkeypatch, how):
    c, left = removed(w)
    if how != "it worked":
        w.hs.faults += [("/revoke", lambda: FakeResponse(503, {}))] * 100
    if how == "the last try":
        for _ in range(W.MOST_REVOKES - 1):
            again(w)
    elif how == "workers that died":
        w.pg.sql("update jobs set status='running', lease_no=6, died=5, lease_until=clock_timestamp() - interval '1 second' where kind='revoke'")
    w.pg.sql("update jobs set not_before = clock_timestamp() + case when kind='revoke' then interval '0' else interval '1 day' end")
    with monkeypatch.context() as m:
        m.setattr(W.Jobs, "finish", lambda *a, **kw: (_ for _ in ()).throw(DexraflowError("DX502", "made up")))
        w.work()
    assert left()[0] == 0 and revoke_job(w, c)["status"] == "running"
    w.pg.sql("update jobs set lease_until = clock_timestamp() - interval '1 second' where kind = 'revoke'")
    w.work()
    j = revoke_job(w, c)
    assert j["status"] == "failed" and "not known whether it was withdrawn" in j["result"]["why"] and j["result"]["fix"] == W.BY_HAND


def test_a_login_for_an_account_of_another_customer_is_forgotten_and_not_withdrawn(w):
    c, left = removed(w)
    d = w.customer("Another made-up customer")
    w.pg.sql("insert into connections (tenant, service, address, account, sealed, by_whom, confirmed_at) values (%s, 'hubspot', %s, %s, 'x', 'x', now())", (d, account(c), account(c)))
    w.work()
    j = revoke_job(w, c)
    assert j["status"] == "failed" and j["result"]["reason"] == "account_taken" and len(w.hs.logins) == 1 and not [p for p, _ in w.hs.asked if p.endswith("/revoke")]
    assert w.pg.sql("select tenant from connections where service='hubspot'") == [(d,)]


@pytest.mark.parametrize("how", ["a login", "a login that was removed", "a key"])
def test_the_operator_is_told_of_a_login_that_stays_at_hubspot(w, monkeypatch, how):
    w.environment(monkeypatch)
    c = w.ready() if how == "a key" else w.with_login()
    if how == "a login that was removed":
        c.admin.call("DELETE", "/v1/connections/hubspot")
    out = []
    assert A.main(["remove-customer", str(c.tenant), "--yes-delete", "Made-up customer"], out.append) == 0
    assert out[0].startswith("Customer ") and len(out) == (1 if how == "a key" else 2)
    assert how == "a key" or "was not withdrawn" in out[1] and "Connected apps" in out[1]


@pytest.mark.parametrize("how", ["a login", "a key"])
def test_the_operator_is_told_of_a_login_when_an_account_is_released(w, monkeypatch, how):
    w.environment(monkeypatch)
    c = w.ready() if how == "a key" else w.with_login()
    w.pg.sql("update connections set confirmed_at = now()")
    out = []
    assert A.main(["release", "hubspot", account(c)], out.append) == 0
    assert "can be connected by another one" in out[0] and len(out) == (1 if how == "a key" else 2)
    assert how == "a key" or "was not withdrawn" in out[1] and "Connected apps" in out[1] and "before the account is connected again" in out[1]


def test_the_console_has_words_for_every_kind_of_job():
    from pathlib import Path

    from dexraflow.server import jobs
    kinds = re.search(r"const KINDS = \{(.*?)\}", (Path(jobs.__file__).parent / "console" / "app.js").read_text())[1]
    assert set(re.findall(r'(\w+): "', kinds)) == {jobs.INSPECT, jobs.PLAN, jobs.APPLY, jobs.CLOSE, jobs.DETECT, jobs.CHECK, jobs.REVOKE}


def test_connecting_again_after_removing_is_not_undone_by_the_old_job(w):
    c = w.with_login()
    c.admin.call("DELETE", "/v1/connections/hubspot")
    assert Browser(w, c.admin).connect(account(c)).status_code == 201
    w.work()
    assert revoke_job(w, c)["result"]["why"].startswith("it was connected again") and c.job(c.admin, "/v1/connections/hubspot/check")["result"]["works"]


def test_a_login_that_is_renewed_while_it_is_removed_is_withdrawn_too(w):
    """HubSpot gives a new second secret at that moment. Without care only the old one would be withdrawn, and the new one would live on."""
    c = w.with_login()
    t = tokens(w, c)

    def hook(method, url):
        w.hook = None
        assert c.admin.call("DELETE", "/v1/connections/hubspot").status_code == 200
    w.hook = hook
    with pytest.raises(DexraflowError, match="exchanged or removed"):
        t.now()
    assert len(w.hs.logins) == 1
    w.work()
    assert w.hs.logins == {}


def test_the_worker_can_only_delete_what_was_removed(w):
    c = w.with_login()
    store = Store(w.pg.connect(c.tenant))
    assert store._write("delete from connections where service=?", ("hubspot",)) == 0
    assert store._write("delete from connections where service=?", ("n8n",)) == 0


# ------------------------------------------------------------ what is not said anywhere
def test_no_code_token_or_secret_is_in_a_log_a_table_an_answer_or_an_error(w, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    said = []
    call = w.client.request

    def listening(*a, **kw):
        r = call(*a, **kw)
        said.append(r.text)
        return r
    w.client.request = listening
    c = w.with_login()
    b = Browser(w, c.admin)
    codes = [w.hs.login(b.begin(), account(c)) for _ in range(2)]
    said += [b.open(codes[0]).text, b.open(codes[1]).text, b.pending().text, b.confirm(account(c)).text]
    w.hs.faults += [("/token", lambda: FakeResponse(400, {"error": f"no {SECRET}", "message": SECRET}))]
    said.append(b.open(w.hs.login(b.begin(), account(c))).text)
    c.gtm.batch(4, fails=(2,))
    c.job(c.admin, "/v1/connections/hubspot/check")
    c.planned()
    w.hs.logins.clear()
    w.hs.end()
    c.job(c.admin, "/v1/connections/hubspot/check")
    c.admin.call("DELETE", "/v1/connections/hubspot")
    w.work()
    said.append(c.admin.call("GET", "/v1/connections").text)
    with own_secrets(), pytest.raises(DexraflowError) as e:
        w.app.renew("made-up-refresh-99999999")
    out = capfd.readouterr()
    log = "\n".join(x.getMessage() for x in caplog.records if x.name != "httpx")       # that one is the browser's
    where = {"log": log, "tables": w.everything(), "answers": "".join(said), "error": f"{e.value!r} {e.value} {e.value.fix}", "printed": out.out + out.err, "names": f"{w.app!r} {w.settings!r} {w.setup!r}"}
    assert len(w.hs.seen) > 6
    for word in (*w.hs.seen, SECRET, "made-up-refresh-99999999"):
        assert not [k for k, v in where.items() if word in v], word
    assert ID in where["names"] and "refused a request" in log


def test_a_grant_and_a_broken_connection_do_not_show_their_secrets(w):
    g = T.Grant("made-up-access-1", "made-up-refresh-1", 1800, "1", ())
    assert "made-up-" not in repr(g)
    with own_secrets():
        g = w.app.renew(w.hs.lead("4242"))
        assert mask(f"{g.access} {g.refresh}") == "*** ***"                 # from the moment they are there


def test_a_worker_without_the_app_says_so(w):
    c = w.with_login()
    w.setup = w.real(hubspot=None)
    j = c.job(c.admin, "/v1/connections/hubspot/check")
    assert j["status"] == "failed" and "DEXRAFLOW_HUBSPOT_CLIENT_ID" in j["result"]["fix"] and w.row(c.tenant) == "", j


