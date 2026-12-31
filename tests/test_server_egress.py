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
    assert not public(address) and choose("n8n.example.com", lambda host: [address]) == ""


def test_one_private_answer_among_public_ones_is_enough_to_refuse():
    assert public("93.184.215.14") and public("2606:2800:21f:cb07:6820:80da:af6b:8b2c")
    assert choose("x", lambda host: ["93.184.215.14"]) == "93.184.215.14"
    assert choose("x", lambda host: ["93.184.215.14", "10.0.0.1"]) == "" and choose("x", lambda host: []) == ""

    def nothing(host):
        raise socket.gaierror
    assert choose("x", nothing) == ""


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
        def dial(address):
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
