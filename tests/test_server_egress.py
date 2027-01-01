"""S6: the worker's way out, with real sockets on this computer. The only thing made up is what a name leads to."""
import socket
import ssl
import subprocess
import threading
import time

import pytest

pytest.importorskip("psycopg2")
import requests  # noqa: E402

from dexraflow.server.egress import Proxy, choose, public  # noqa: E402


@pytest.mark.parametrize("address", ["127.0.0.1", "127.1.2.3", "10.0.0.5", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "255.255.255.255", "224.0.0.1", "198.18.0.1", "192.0.2.1",
                                     "::1", "::", "fe80::1", "fc00::1", "fd00:ec2::254", "::ffff:127.0.0.1", "::ffff:169.254.169.254", "::ffff:93.184.215.14", "64:ff9b::a9fe:a9fe", "2002:7f00:1::", "2001:0:4136:e378:8000:63bf:3fff:fdd2",
                                     "ff02::1", "2001:db8::1", "", "localhost", "127.1", "0x7f000001", "2130706433", "fe80::1%lo0"])
def test_what_is_not_public_is_not_reached(address):
    assert not public(address) and choose("n8n.example.com", lambda host: [address]) == []


def test_one_private_answer_among_public_ones_is_enough_to_refuse():
    assert public("93.184.215.14") and public("2606:2800:21f:cb07:6820:80da:af6b:8b2c")
    assert choose("x", lambda host: ["93.184.215.14"]) == ["93.184.215.14"]
    assert choose("x", lambda host: ["93.184.215.14", "10.0.0.1"]) == [] and choose("x", lambda host: []) == []

    def nothing(host):
        raise socket.gaierror
    assert choose("x", nothing) == []


@pytest.fixture
def service(tmp_path):
    """A real https server here, under a name of its own, and what was asked of it."""
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{tmp_path}/k", "-out", f"{tmp_path}/c", "-days", "2", "-subj", "/CN=n8n.example.com",
                    "-addext", "subjectAltName=DNS:n8n.example.com"], check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(f"{tmp_path}/c", f"{tmp_path}/k")
    raw = socket.create_server(("127.0.0.1", 0))
    asked, says = [], {"answer": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok", "endless": False}

    def one(s):
        try:
            with context.wrap_socket(s, server_side=True) as t:
                asked.append(t.recv(4096))
                if "wait" in says:
                    says["wait"].wait(10)
                t.sendall(says["answer"])
                while says["endless"]:
                    t.sendall(b"x" * 65536)
        except OSError:
            pass

    def serve():
        while True:
            try:
                s, _ = raw.accept()
            except OSError:
                return
            threading.Thread(target=one, args=(s,), daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    yield {"port": raw.getsockname()[1], "asked": asked, "says": says, "cert": f"{tmp_path}/c"}
    raw.close()


@pytest.fixture
def through(service):
    """Ask through the real proxy. `names` is what a name leads to, and may change with every look."""
    started, dialled = [], []

    def make(names, **more):
        def dial(address, seconds=5):
            dialled.append(address)
            return socket.create_connection(("127.0.0.1", service["port"]), timeout=5)       # stands for that public address
        p = Proxy(("127.0.0.1", 0), lambda host: host in names, lambda host: names[host](), dial, **more)
        threading.Thread(target=p.serve_forever, daemon=True).start()
        started.append(p)
        s = requests.Session()
        s.trust_env, s.verify, s.proxies = False, service["cert"], {"https": f"http://127.0.0.1:{p.server_address[1]}", "http": f"http://127.0.0.1:{p.server_address[1]}"}
        return s, p
    make.dialled = dialled
    yield make
    for p in started:
        p.shutdown()
        p.server_close()


def test_a_public_name_is_reached_and_the_proxy_sees_no_key(service, through):
    s, _ = through({"n8n.example.com": lambda: ["93.184.215.14"]})
    assert s.get("https://n8n.example.com/api/v1/executions", headers={"X-N8N-API-KEY": "made-up"}, timeout=5).text == "ok"
    assert b"made-up" in service["asked"][0] and through.dialled == ["93.184.215.14"]


def test_a_name_that_changes_its_target_leads_only_to_what_was_checked(service, through):
    answers = iter([["93.184.215.14"], ["127.0.0.1"], ["169.254.169.254"]])
    looks = []
    s, _ = through({"n8n.example.com": lambda: looks.append(1) or next(answers)})
    assert s.get("https://n8n.example.com/", timeout=5).text == "ok" and len(looks) == 1 and through.dialled == ["93.184.215.14"]
    for _ in range(2):
        with pytest.raises(requests.exceptions.ProxyError):
            s.get("https://n8n.example.com/", timeout=5)
    assert through.dialled == ["93.184.215.14"]


def test_other_names_ports_numbers_and_plain_http_are_refused(service, through):
    s, p = through({"n8n.example.com": lambda: ["93.184.215.14"]})
    for url in ("https://evil.example.com/", "https://n8n.example.com:8443/", "https://169.254.169.254/latest/", "https://localhost/"):
        with pytest.raises(requests.exceptions.ProxyError):
            s.get(url, timeout=5)
    assert s.get("http://n8n.example.com/", timeout=5).status_code == 405 and s.get("http://169.254.169.254/latest/meta-data/", timeout=5).status_code == 405
    for raw in (b"CONNECT n8n.example.com:443@169.254.169.254:443 HTTP/1.1\r\n\r\n", b"CONNECT [::1]:443 HTTP/1.1\r\n\r\n", b"x" * 20000, b"CONNECT n8n.example.com:443\r\n\r\n"):
        with socket.create_connection(p.server_address, timeout=5) as c:
            try:
                c.sendall(raw)
                assert not c.recv(100).startswith(b"HTTP/1.1 200")
            except OSError:
                pass
    assert through.dialled == []


def test_an_endless_or_silent_answer_ends(service, through):
    service["says"].update(answer=b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n", endless=True)
    s, _ = through({"n8n.example.com": lambda: ["93.184.215.14"]}, most_back=2_000_000)
    start = time.monotonic()
    try:
        got = len(s.get("https://n8n.example.com/", timeout=5).content)
    except requests.RequestException:
        got = 0
    assert got <= 2_000_000 and time.monotonic() - start < 5
    s, p = through({"n8n.example.com": lambda: ["93.184.215.14"]}, idle=0.5)
    with socket.create_connection(p.server_address, timeout=5) as c:
        c.sendall(b"CONNECT n8n.example.com:443 HTTP/1.1\r\n\r\n")
        assert c.recv(100).startswith(b"HTTP/1.1 200")
        start = time.monotonic()
        assert c.recv(100) == b"" and time.monotonic() - start < 3


def test_no_connector_follows_a_redirect(service, through):
    """n8n's answer cannot send the worker, and the key in its request, somewhere else."""
    from dexraflow.recovery.n8n import N8nEvidence
    service["says"]["answer"] = b"HTTP/1.1 302 Found\r\nLocation: https://evil.example.com/\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    looked = []
    s, p = through({"n8n.example.com": lambda: ["93.184.215.14"], "evil.example.com": lambda: looked.append(1) or ["93.184.215.15"]})
    with pytest.raises(Exception) as e:
        N8nEvidence("https://n8n.example.com/api/v1", "made-up-n8n-key-123456", session=s, timeout=5).execution("1")
    assert not looked and through.dialled and set(through.dialled) == {"93.184.215.14"}, repr(e.value)


def test_every_checked_address_is_tried_in_order_and_no_other():
    """Services have several addresses. One that is old, or of a kind this network does not have, must not make the service unreachable."""
    tried = []

    def dial(address, seconds):
        tried.append((address, seconds))
        if address != "93.184.215.16":
            raise OSError
        return "connected"
    with Proxy(("127.0.0.1", 0), lambda host: True, dial=dial) as p:
        assert p.reach(["2606:2800:21f:cb07:6820:80da:af6b:8b2c", "93.184.215.14", "93.184.215.16"]) == "connected"
        assert [a for a, _ in tried] == ["2606:2800:21f:cb07:6820:80da:af6b:8b2c", "93.184.215.14", "93.184.215.16"]
        assert all(s <= 3 for _, s in tried[:2]) and 3 < tried[2][1] <= 10          # a silent one leaves time for the others
        assert p.reach(["93.184.215.14"]) is None


def test_all_addresses_together_have_one_limit(monkeypatch):
    from dexraflow.server import egress
    monkeypatch.setattr(egress, "CONNECT_SECONDS", 0.5)
    monkeypatch.setattr(egress, "EACH_SECONDS", 0.2)
    tried = []

    def dial(address, seconds):
        tried.append(address)
        time.sleep(seconds)
        raise OSError
    with Proxy(("127.0.0.1", 0), lambda host: True, dial=dial) as p:
        start = time.monotonic()
        assert p.reach([f"93.184.215.{n}" for n in range(1, 60)]) is None and time.monotonic() - start < 2 and 2 <= len(tried) <= 4


def test_a_name_server_that_is_silent_holds_one_thread_and_not_the_door(service, through):
    """Whoever owns a name also owns its name server, and can let everybody wait."""
    go, looks = threading.Event(), []
    slow = lambda: looks.append(1) or go.wait(20) and ["93.184.215.14"]      # noqa: E731
    s, p = through({"n8n.example.com": lambda: ["93.184.215.14"], "slow.example.com": slow}, look=0.4)
    said, start = [], time.monotonic()

    def ask():
        with socket.create_connection(p.server_address, timeout=5) as c:
            c.sendall(b"CONNECT slow.example.com:443 HTTP/1.1\r\n\r\n")
            said.append(c.recv(100))
    all_ = [threading.Thread(target=ask) for _ in range(20)]
    for t in all_:
        t.start()
    assert s.get("https://n8n.example.com/", timeout=5).text == "ok"
    for t in all_:
        t.join(5)
    assert len(said) == 20 and all(x.startswith(b"HTTP/1.1 403") for x in said) and time.monotonic() - start < 4
    assert len(looks) == 1 and sum(t.name == "look" for t in threading.enumerate()) == 1
    go.set()                                    # its answer comes too late, and the next one asks anew
    time.sleep(0.2)
    ask()
    assert len(looks) == 2 and said[-1].startswith(b"HTTP/1.1 200")


def test_the_doors_have_their_own_connections(service, through):
    """Whoever fills one door, such as somebody who took over the API, does not stop the other."""
    names = {"n8n.example.com": lambda: ["93.184.215.14"]}
    _, full = through(names, at_once=3)
    s, _ = through(names, at_once=3)
    held = [socket.create_connection(full.server_address, timeout=5) for _ in range(3)]
    time.sleep(0.2)
    with socket.create_connection(full.server_address, timeout=5) as c:
        try:
            c.sendall(b"CONNECT n8n.example.com:443 HTTP/1.1\r\n\r\n")
            assert c.recv(100) == b""
        except OSError:
            pass
    assert s.get("https://n8n.example.com/", timeout=5).text == "ok"
    for c in held:
        c.close()
    time.sleep(0.2)
    with socket.create_connection(full.server_address, timeout=5) as c:         # and the full one opens again
        c.sendall(b"CONNECT n8n.example.com:443 HTTP/1.1\r\n\r\n")
        assert c.recv(100).startswith(b"HTTP/1.1 200")


def test_an_answer_on_its_way_arrives_when_the_proxy_is_told_to_end(service, through):
    service["says"]["answer"] = b""
    s, p = through({"n8n.example.com": lambda: ["93.184.215.14"]})
    with socket.create_connection(p.server_address, timeout=5) as c:
        c.sendall(b"CONNECT n8n.example.com:443 HTTP/1.1\r\n\r\n")
        assert c.recv(100).startswith(b"HTTP/1.1 200")
        context = ssl.create_default_context(cafile=service["cert"])
        slow = threading.Event()
        service["says"]["wait"] = slow
        with context.wrap_socket(c, server_hostname="n8n.example.com") as t:
            t.sendall(b"POST / HTTP/1.1\r\n\r\n")
            ending = threading.Thread(target=p.finish, args=(10,))
            ending.start()
            time.sleep(1.5)                     # longer than the quiet second after which a connection without a question ends
            with pytest.raises(OSError), socket.create_connection(p.server_address, timeout=1) as n:
                n.sendall(b"CONNECT n8n.example.com:443 HTTP/1.1\r\n\r\n")
                assert n.recv(100) == b""
                raise OSError
            assert ending.is_alive()
            service["says"]["answer"] = b"it was done"
            slow.set()
            assert t.recv(100) == b"it was done"
        ending.join(3)
        assert not ending.is_alive()


# ---------------------------------------------------------------- which names
@pytest.fixture
def pg():
    from pg_server import Server, owner_dsn
    if owner_dsn() is None:
        pytest.skip("needs PostgreSQL")
    s = Server()
    yield s
    s.drop()


def connect(pg, tenant, host, service="n8n"):
    pg.sql("insert into connections (tenant, service, address, account, sealed, by_whom) values (%s,%s,%s,%s,'\\x00','p1')", (tenant, service, f"https://{host}/api/v1" if service == "n8n" else host, host))


def test_the_workers_door_opens_what_a_customer_connected_and_nothing_else(pg):
    from dexraflow.server.egress import connected
    allowed, one = connected(pg.egress, pg.schema), pg.tenant()
    assert not allowed("n8n.example.com")
    connect(pg, one, "n8n.example.com")
    assert allowed("n8n.example.com") and allowed("api.hubapi.com") and allowed("api.lemlist.com") and allowed("slack.com")
    for other in ("example.com", "evil.example.com", "n8n.example.com.evil.example.com", "login.example.com", "", "%", "n8n.example.com' or true --", "169.254.169.254", "secretsmanager.us-east-1.amazonaws.com"):
        assert not allowed(other), other
    pg.sql("delete from connections")
    assert not allowed("n8n.example.com")                   # asked anew each time


def test_the_proxys_user_sees_no_customer_and_no_key(pg):
    import psycopg2
    connect(pg, pg.tenant(), "n8n.example.com")
    for table in ("connections", "tenants", "people", "jobs", "api_keys"):
        c = psycopg2.connect(pg.egress)
        with c, c.cursor() as q, pytest.raises(psycopg2.errors.InsufficientPrivilege):
            q.execute(f"select * from {pg.schema}.{table}")
        c.close()


def test_a_flood_takes_few_connections_of_the_database(pg, monkeypatch):
    from dexraflow.server import db, egress
    now, most, lock = [0], [0], threading.Lock()
    real = db.open_to

    def counted(dsn):
        with lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
        try:
            time.sleep(0.05)
            return real(dsn)
        finally:
            with lock:
                now[0] -= 1
    monkeypatch.setattr(db, "open_to", counted)
    allowed, said = egress.connected(pg.egress, pg.schema), []
    all_ = [threading.Thread(target=lambda: said.append(allowed("evil.example.com"))) for _ in range(40)]
    for t in all_:
        t.start()
    for t in all_:
        t.join(20)
    assert said == [False] * 40 and 1 < most[0] <= egress.QUESTIONS


def test_without_the_database_no_new_name_is_open(service, pg):
    """Nobody can say yes then. The fixed names need nobody."""
    from dexraflow.server.egress import connected
    p = Proxy(("127.0.0.1", 0), connected(f"host={service['cert']}.nothing dbname=x user=x", pg.schema), lambda host: ["93.184.215.14"], lambda a, s: socket.create_connection(("127.0.0.1", service["port"])))
    threading.Thread(target=p.serve_forever, daemon=True).start()
    try:
        for host, code in (("n8n.example.com", b"503"), ("slack.com", b"200")):
            with socket.create_connection(p.server_address, timeout=5) as c:
                c.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
                assert c.recv(100).startswith(b"HTTP/1.1 " + code), host
    finally:
        p.shutdown()
        p.server_close()


def test_the_apis_door_leads_to_logins_only():
    from dexraflow.errors import DexraflowError
    from dexraflow.server.egress import for_logins
    allowed = for_logins(" Login.example.com., keys.example.com")
    assert allowed("login.example.com") and allowed("keys.example.com") and allowed("api.hubapi.com")
    for other in ("slack.com", "api.lemlist.com", "n8n.example.com", "example.com", "evil.login.example.com", ""):
        assert not allowed(other), other
    assert not for_logins("")("login.example.com")
    for wrong in ("https://login.example.com", "*.example.com", "10.0.0.1", "localhost", "login.example.com:443", "a b.example.com"):
        with pytest.raises(DexraflowError):
            for_logins(wrong)


def test_the_health_question_is_answered_and_opens_nothing(service, through, caplog):
    _, p = through({})
    with socket.create_connection(p.server_address, timeout=5) as c:
        c.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
        assert c.recv(100) == b"HTTP/1.1 200 ok\r\n\r\n"
    assert not through.dialled and "refused" not in caplog.text
