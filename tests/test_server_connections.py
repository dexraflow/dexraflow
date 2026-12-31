"""What the worker checks about a connection before it sends anything there, the job that opens one, a second key for writing, and how the stored keys get a new lock."""
import re
import threading

import pytest

pytest.importorskip("fastapi", reason="needs dexraflow[server]")
from hubspot_world import HubSpotWorld, Wire  # noqa: E402

from dexraflow.crm.hubspot import HubSpotCRM  # noqa: E402
from dexraflow.recovery.n8n import N8nEvidence  # noqa: E402
from dexraflow.server import admin as A  # noqa: E402
from dexraflow.server import tokens as T  # noqa: E402
from dexraflow.server import worker as W  # noqa: E402
from dexraflow.server.capabilities import account_of, for_others  # noqa: E402
from dexraflow.server.vault import Opener, make_key  # noqa: E402


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = HubSpotWorld(tmp_path, monkeypatch)
    yield world
    world.close()


def smuggled(w, c, address, account=None, service="n8n", key="made-up-n8n-key-1"):
    """Somebody can write into the database, and has the public half of the worker's key, as the API has. But not the private one."""
    sealed = w.settings.sealer.seal(c.tenant, service, address, {"key": key})
    w.pg.sql(f"update connections set address=%s, account=%s, sealed=%s where tenant={c.tenant} and service=%s", (address, account_of(service, address) if account is None else account, sealed, service))


# ------------------------------------------------------------ addresses
@pytest.mark.parametrize("address, good", [
    ("https://n8n.example.com/api/v1", True), ("https://n8n.example.com:443/api/v1", True), ("https://n8n.example.com./api/v1", True), ("https://93.184.215.14/api/v1", True),
    ("http://n8n.example.com/api/v1", False), ("https://n8n.example.com:8443/api/v1", False), ("https://n8n.example.com:80/api/v1", False), ("https://localhost/api/v1", False), ("https://LOCALHOST./api/v1", False), ("https://a.localhost/api/v1", False),
    ("https://n8n.local/api/v1", False), ("https://metadata.google.internal/api/v1", False), ("https://127.0.0.1/api/v1", False), ("https://10.0.0.8/api/v1", False), ("https://169.254.169.254/api/v1", False), ("https://[::1]/api/v1", False),
    ("https://[::ffff:127.0.0.1]/api/v1", False), ("https://[fd00::1]/api/v1", False), ("https://[2606:4700:4700::1111]/api/v1", False), ("https://2130706433/api/v1", False), ("https://0x7f000001/api/v1", False), ("https://127.1/api/v1", False), ("https://0177.0.0.1/api/v1", False),
    ("https://n8n.example.com@10.0.0.8/api/v1", False), ("https://me:pw@n8n.example.com/api/v1", False), ("https://n8n.example.com\\@10.0.0.8/api/v1", False), ("https://n8n.example.com/../x", False), ("https://n8n.example.com/%2e%2e/x", False),
    ("https://n8n.example.com/api/v1#x", False), ("https://n8n.example.com/a b", False), ("https://n8n.example.com:99999/x", False), ("https://[::1/x", False), ("ftp://n8n.example.com/x", False), ("https:///x", False), ("//n8n.example.com", False), ("", False)])
def test_where_a_server_for_others_sends_requests(address, good):
    assert for_others("n8n", address) is good


@pytest.mark.parametrize("address, good", [("4242001", True), ("tea_madeUp-1", True), ("", False), ("42/../43", False), ("42 43", False), ("4" * 65, False), ("42?x=1", False)])
def test_the_number_of_an_account_is_only_a_number_or_a_word(address, good):
    assert for_others("hubspot", address) is for_others("lemlist", address) is good


@pytest.mark.parametrize("address", ["http://n8n1.example.com/api/v1", "https://n8n1.example.com:8443/api/v1", "https://localhost/api/v1", "https://127.0.0.1/api/v1", "https://169.254.169.254/api/v1"])
def test_the_worker_refuses_an_address_even_when_the_database_says_so(w, address):
    c = w.ready()
    smuggled(w, c, address)
    j = c.job(c.admin, "/v1/connections/n8n/check")
    assert (j["status"], j["result"]["reason"], w.wire) == ("failed", "address_refused", []), j
    j = c.job(c.operator, "/v1/recovery/plans", {"policy": c.policy, "execution": "7001"})
    assert (j["status"], j["result"]["reason"], w.wire) == ("failed", "address_refused", []), j


@pytest.mark.parametrize("service, address, account", [("n8n", "https://n8n1.example.com/api/v1", "another.example.com"), ("n8n", "https://n8n9.example.com/api/v1", "n8n1.example.com"), ("hubspot", "4242009", "4242001")])
def test_the_stored_account_has_to_be_that_of_the_address(w, service, address, account):
    """Otherwise somebody else's server could be used under the name of one's own."""
    c = w.ready()
    smuggled(w, c, address, account, service)
    j = c.job(c.admin, f"/v1/connections/{service}/check")
    assert (j["result"]["reason"], w.wire) == ("address_refused", []), j


def test_a_worker_on_this_computer_may_use_a_private_address(w, monkeypatch):
    c = w.ready()
    asked = []
    monkeypatch.setattr(N8nEvidence, "check", lambda self: asked.append(self.base))
    smuggled(w, c, "http://127.0.0.1:5678/api/v1")
    w.setup = w.real(local=True)
    assert c.job(c.admin, "/v1/connections/n8n/check")["status"] == "finished" and asked == ["http://127.0.0.1:5678/api/v1"]


@pytest.mark.parametrize("address", ["http://n8n.example.com/api/v1", "https://n8n.example.com:8443/api/v1", "https://localhost/api/v1", "https://10.0.0.8/api/v1", "https://n8n.internal/api/v1"])
def test_the_api_refuses_these_addresses_already(w, address):
    c = w.ready()
    r = c.admin.call("POST", "/v1/connections", {"service": "n8n", "address": address, "key": "made-up-n8n-key-1"})
    assert r.status_code == 400 and r.json()["reason"] == "not_readable", r.text


@pytest.mark.parametrize("key", ["", "short", "fifteen-letters", " " * 30, "made-up key with spaces", "made-up-key-\u00e9-and-more"])
def test_a_key_that_could_not_be_hidden_is_not_taken(w, key):
    c = w.ready()
    for body in ({"key": key}, {"key": "made-up-n8n-key-1", "write_key": key or "x"}):
        r = c.admin.call("POST", "/v1/connections", {"service": "hubspot", "address": "4242001", **body})
        assert r.status_code == 400 and r.json()["reason"] == "not_readable" and (len(key) < 6 or key not in r.text), r.text


# ------------------------------------------------------------ whose it is
def test_an_n8n_of_somebody_else_is_refused_before_any_request(w):
    a, b = w.ready(), w.ready("Another made-up customer")
    assert a.job(a.admin, "/v1/connections/n8n/check")["status"] == "finished"
    r = b.admin.call("POST", "/v1/connections", {"service": "n8n", "address": f"https://N8N{a.tenant}.example.com:443/other", "key": "made-up-guessed-key-1"})
    assert r.status_code == 201                                             # the API does not tell
    before = len(w.wire)
    j = b.job(b.admin, "/v1/connections/n8n/check")
    assert (j["status"], j["result"]["reason"], len(w.wire)) == ("failed", "account_taken", before), j
    j = b.job(b.operator, "/v1/recovery/inspect", {"policy": b.policy, "execution": "7001"})
    assert (j["result"]["reason"], len(w.wire)) == ("account_taken", before), j


def test_projects_of_one_company_can_share_their_n8n(w):
    a, b = w.ready(), w.ready("Another project of the same company")
    a.job(a.admin, "/v1/connections/n8n/check")
    w.pg.sql(f"update tenants set company = 7 where id in ({a.tenant}, {b.tenant})")
    b.admin.call("POST", "/v1/connections", {"service": "n8n", "address": f"https://n8n{a.tenant}.example.com/api/v1", "key": "made-up-n8n-key-of-b"})
    assert b.job(b.admin, "/v1/connections/n8n/check")["status"] == "finished"


# ------------------------------------------------------------ the check
def test_one_connection_is_opened_whatever_else_is_connected_and_nothing_is_written(w):
    c = w.ready()
    c.admin.call("DELETE", "/v1/connections/n8n")
    j = c.job(c.admin, "/v1/connections/hubspot/check")
    w.hs.access["made-up-hubspot-key-1"] = w.hs.lead("4242001")
    assert j["status"] == "failed" and j["result"]["code"] == "DX201", j                      # the key does not work yet
    assert [x["confirmed"] for x in c.admin.call("GET", "/v1/connections").json()["connections"]] == [False]
    j = c.job(c.admin, "/v1/connections/hubspot/check")
    assert j["result"] == {"service": "hubspot", "address": "4242001", "works": True, "missing": []} and {m for m, _ in w.wire} == {"GET"}, j
    assert [x["confirmed"] for x in c.admin.call("GET", "/v1/connections").json()["connections"]] == [True]
    assert {u.split("/", 3)[2] for _, u in w.wire} == {"api.hubapi.com"}


def test_who_can_ask_for_a_check(w):
    c = w.ready()
    for person, status in ((c.operator, 403), (c.approver, 403)):
        assert person.call("POST", "/v1/connections/n8n/check").status_code == status
    assert c.admin.call("POST", "/v1/connections/n8n/check", idempotency_key=None).json()["reason"] == "key_missing"
    for service in ("lemlist", "nothing"):
        r = c.admin.call("POST", f"/v1/connections/{service}/check")
        assert (r.status_code, r.json()["reason"]) == (409, "not_connected")
    one, two = (c.admin.call("POST", "/v1/connections/n8n/check", idempotency_key="the-same-one").json() for _ in range(2))
    assert one["id"] == two["id"] and one["kind"] == "check"


def test_a_connection_that_is_exchanged_while_it_is_checked_is_not_confirmed(w, monkeypatch):
    c = w.ready()

    def check(self):
        monkeypatch.setattr(N8nEvidence, "check", lambda self: None)
        c.admin.call("POST", "/v1/connections", {"service": "n8n", "address": "https://other.example.com/api/v1", "key": "made-up-n8n-key-2"})
        assert not next(x for x in c.admin.call("GET", "/v1/connections").json()["connections"] if x["service"] == "n8n")["confirmed"]
    monkeypatch.setattr(N8nEvidence, "check", check)
    j = c.job(c.admin, "/v1/connections/n8n/check")                        # and then the new one is looked at
    assert j["status"] == "finished" and j["result"]["address"] == "https://other.example.com/api/v1", j


def test_the_program_library_asks_for_a_check(w):
    from dexraflow.client import Dexraflow

    class Here:
        headers = {}

        def request(self, method, url, **kw):
            kw = {k: v for k, v in kw.items() if k in ("json", "params", "headers")}
            return w.client.request(method, url.replace("https://dexraflow.example.com", ""), **kw)
    c = w.ready()
    dx = Dexraflow("https://dexraflow.example.com", api_key=c.admin.token(), session=Here())
    job = dx.connections.check("n8n")
    w.work()
    assert job.wait(timeout=5) == {"service": "n8n", "address": "https://n8n1.example.com/api/v1", "works": True, "missing": []}


# ------------------------------------------------------------ a second key, for writing
def test_the_key_for_writing_is_used_only_when_something_is_written(w):
    c = w.ready()
    reading, writing = "made-up-reading-key-1", "made-up-writing-key-1"
    w.hs.access.update({reading: w.hs.lead("4242001", T.READ + " " + T.OWNERS), writing: w.hs.lead("4242001")})
    assert c.admin.call("POST", "/v1/connections", {"service": "hubspot", "address": "4242001", "key": reading, "write_key": writing}).status_code == 201
    assert w.stored(c.tenant) == {"key": reading, "write_key": writing}
    c.gtm.batch(4, fails=(2,))
    target = c.planned()
    assert {t for _, _, t in w.hs.sent} == {reading}
    assert c.approver.approve(target).status_code == 200
    w.hs.sent.clear()
    j = c.apply(target)
    assert j["result"]["problems"] == [] and c.gtm.whole(2) and {t for _, _, t in w.hs.sent} == {writing}, j
    assert writing not in w.everything() and reading not in w.everything()


def test_a_key_that_only_reads_cannot_carry_out_a_plan(w):
    c = w.ready()
    w.hs.access["made-up-reading-key-1"] = w.hs.lead("4242001", T.READ + " " + T.OWNERS)
    c.admin.call("POST", "/v1/connections", {"service": "hubspot", "address": "4242001", "key": "made-up-reading-key-1"})
    c.gtm.batch(4, fails=(2,))
    target = c.planned()
    c.approver.approve(target)
    c.apply(target)
    assert not c.gtm.whole(2)


# ------------------------------------------------------------ a new lock for what is stored
def exchanged(w):
    """A second key for the worker. Gives an opener that knows both, the new one first."""
    folder = w.folder / "new"
    folder.mkdir()
    make_key(folder)
    return folder, Opener((folder / "worker.key").read_bytes(), (w.folder / "worker.key").read_bytes())


def test_reseal_locks_everything_of_one_customer_with_the_new_key(w, monkeypatch, capsys):
    a, b = w.with_login(), w.ready("Another made-up customer")
    folder, both = exchanged(w)
    monkeypatch.setenv("DEXRAFLOW_WORKER_DSN", w.pg.worker)
    monkeypatch.setenv("DEXRAFLOW_SERVER_SCHEMA", w.pg.schema)
    monkeypatch.setenv("DEXRAFLOW_WORKER_KEY", f"{folder / 'worker.key'}:{w.folder / 'worker.key'}")
    monkeypatch.delenv("DEXRAFLOW_KMS_KEY", raising=False)
    for name, value in (("STAFF", "Sam"), ("JOURNAL", w.journal), ("OWNER_DSN", w.pg.owner)):
        monkeypatch.setenv(f"DEXRAFLOW_{name}", str(value))
    monkeypatch.delenv("DEXRAFLOW_WORKER_PUB", raising=False)
    monkeypatch.delenv("DEXRAFLOW_ENVIRONMENT", raising=False)
    before = w.stored(a.tenant)
    assert A.main(["reseal", str(a.tenant)], out=[].append) == 2 and w.stored(a.tenant) == before and "not the one that the journal names" in capsys.readouterr().err
    assert A.main(["upgrade", "--new-worker-key"], out=[].append) == 0
    ats = w.pg.sql("select created_at from connections order by tenant, service")
    out = []
    assert A.main(["reseal", str(a.tenant)], out=out.append) == 0 and out == ["Locked 2 connections with the key that counts now."]
    marks = {t: {s[:11] for (s,) in w.pg.sql(f"select sealed from connections where tenant={t}")} for t in (a.tenant, b.tenant)}
    assert marks == {a.tenant: {both.mark}, b.tenant: {w.settings.sealer.mark}}
    assert A.main(["reseal", str(a.tenant)], out=out.append) == 0 and out[-1].startswith("Locked 0 ")
    assert ats == w.pg.sql("select created_at from connections order by tenant, service")               # a job that runs goes on
    w.setup = w.real(opener=Opener((folder / "worker.key").read_bytes()))                             # the old key is gone
    assert w.stored(a.tenant) == before and a.job(a.admin, "/v1/connections/hubspot/check")["result"]["works"]
    assert b.job(b.admin, "/v1/connections/n8n/check")["result"]["reason"] == "key_does_not_open"
    assert w.stored(a.tenant)["access"] and w.pg.sql(f"select sealed from connections where tenant={a.tenant} and service='hubspot'")[0][0].startswith(both.mark)


def test_a_confirmed_connection_stays_confirmed_when_it_gets_a_new_lock(w):
    c = w.with_login()
    c.job(c.admin, "/v1/connections/hubspot/check")
    T.reseal(w.pg.worker, w.pg.schema, c.tenant, exchanged(w)[1])
    assert w.pg.sql("select confirmed_at is not null from connections where service='hubspot'") == [(True,)]


def test_reseal_waits_for_a_login_that_is_renewed_at_this_moment(w):
    c = w.with_login()
    _, both = exchanged(w)
    there, on, at = threading.Event(), threading.Event(), w.pg.sql("select created_at from connections where service='hubspot'")[0][0]

    def hook(method, url):
        there.set()
        on.wait(5)
    w.hook = hook
    t, got = T.Tokens(w.pg.connect(c.tenant), w.setup.opener, w.app, at), []
    one = threading.Thread(target=lambda: got.append(t.now()))
    two = threading.Thread(target=lambda: got.append(T.reseal(w.pg.worker, w.pg.schema, c.tenant, both)))
    one.start()
    there.wait(5)
    two.start()
    two.join(0.5)
    assert two.is_alive()
    on.set()
    one.join(10)
    two.join(10)
    w.setup = w.real(opener=both)
    assert got[1] == 2 and w.stored(c.tenant)["access"] == got[0] and w.stored(c.tenant)["refresh"] in w.hs.logins


def test_what_does_not_open_is_not_replaced(w):
    c = w.ready()
    before = w.pg.sql("select sealed from connections order by service")
    folder = exchanged(w)[0]
    with pytest.raises(Exception, match="does not open"):
        T.reseal(w.pg.worker, w.pg.schema, c.tenant, Opener((folder / "worker.key").read_bytes()))
    assert before == w.pg.sql("select sealed from connections order by service")


# ------------------------------------------------------------ settings, and the connector on a person's own computer
def test_the_app_at_hubspot_needs_both_settings(monkeypatch):
    from dexraflow.errors import DexraflowError, own_secrets
    from dexraflow.server import run
    names = ("DEXRAFLOW_HUBSPOT_CLIENT_ID", "DEXRAFLOW_HUBSPOT_CLIENT_SECRET")
    for n in names:
        monkeypatch.delenv(n, raising=False)
    assert run.hubspot() is None
    for n, other in zip(names, reversed(names)):
        monkeypatch.setenv(n, "made-up-value-of-one")
        monkeypatch.delenv(other, raising=False)
        with pytest.raises(DexraflowError, match="belong together"):
            run.hubspot()
    monkeypatch.setenv(names[0], "made-up-id")
    with own_secrets():
        app = run.hubspot()
    assert app.client_id == "made-up-id" and app.secret == "made-up-value-of-one" and app.secret not in repr(app)


def test_a_connector_with_a_plain_token_sends_it_as_before(w):
    crm = HubSpotCRM("made-up-plain-token-1", "4242", session=Wire())
    assert crm._s.headers["Authorization"] == "Bearer made-up-plain-token-1" and crm._tokens is None


def test_the_worker_knows_every_service_that_can_be_connected():
    assert set(W.OPENS) == {"n8n", "hubspot", "lemlist", "slack"} and re.fullmatch(r"[a-z]+", T.REMOVED)
