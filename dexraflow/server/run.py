"""Starts the API, a worker or the way out with the settings of the environment. Each gets only what it needs: the API never sees `worker.key`.

On one computer all of them listen on that computer only. Behind a load balancer DEXRAFLOW_LISTEN names another address, and then the
API wants to know under which name people reach it and who stands in front of it.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import signal
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..errors import DexraflowError
from ..logs import Masked
from .admin import _need
from .approvals import Journal
from .health import Heartbeat
from .vault import Opener, Sealer

# Requests that the API works on or waits for, over all customers. Each can hold 256 KB, and every connection counts, also one that rests
MOST_CONNECTIONS = 300
# Seconds. A load balancer keeps a connection that rests for 60: were it closed here first, a request that comes in that moment would get a 502
KEEP_ALIVE, KEEP_ALIVE_HERE = 75, 5
LAST_REQUESTS, LAST_ANSWERS = 25, 100    # and until what is on its way is over, when the program is told to end
AWS = ".amazonaws.com"


def _only(local: bool) -> frozenset[str] | None:
    """Which accounts this server may use. A test server needs a list, and one for customers may not have one, so that neither is taken for the other."""
    kind, listed = os.environ.get("DEXRAFLOW_ENVIRONMENT", ""), os.environ.get("DEXRAFLOW_TEST_ACCOUNTS", "")
    if local and not kind:
        if not listed:
            return None
        kind = "test"                           # a list is never ignored
    if kind not in ("test", "production"):
        raise DexraflowError("DX102", "DEXRAFLOW_ENVIRONMENT must be test or production")
    if (kind == "test") != bool(listed):
        raise DexraflowError("DX102", "A test server needs DEXRAFLOW_TEST_ACCOUNTS, and one for customers must not have it",
                             fix="For example DEXRAFLOW_TEST_ACCOUNTS=hubspot:12345678,n8n:n8n.example.com")
    return frozenset(x.strip() for x in listed.split(",") if x.strip()) if listed else None


def _logs() -> None:
    """Every line goes through the same filter as Dexraflow's log file: no key, no email address, and of a web address only its server."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for handler in logging.getLogger().handlers:
        handler.addFilter(Masked())
    for name in ("urllib3", "requests"):        # what they warn about holds the whole address of a request
        logging.getLogger(name).setLevel(logging.ERROR)


def _listen() -> Any:
    try:
        return ipaddress.ip_address(os.environ.get("DEXRAFLOW_LISTEN") or "127.0.0.1")
    except ValueError as e:
        raise DexraflowError("DX102", "DEXRAFLOW_LISTEN must be an address of this computer, such as 127.0.0.1, or 0.0.0.0 for all of them") from e


@dataclass(frozen=True)
class Front:
    """Where the API listens, under which name, and who stands in front of it."""
    at: str
    url: str                            # without a slash at the end, or ""
    hosts: frozenset[str] | None        # what the Host header may be. None: it is not known, and only this computer can ask
    proxies: tuple


def front(local: bool, port: int) -> Front:
    """Anybody who can reach the address could send a password in the open, or write their own X-Forwarded-For. So an address that others reach
    needs a server for others, a public name with https, and the networks of what ends TLS."""
    at, url, listed = _listen(), (os.environ.get("DEXRAFLOW_PUBLIC_URL") or "").rstrip("/"), os.environ.get("DEXRAFLOW_PROXIES", "")
    try:
        proxies = tuple(ipaddress.ip_network(x.strip()) for x in listed.split(",") if x.strip())
    except ValueError as e:
        raise DexraflowError("DX102", "DEXRAFLOW_PROXIES must be networks, such as 10.0.0.0/24,10.0.1.0/24") from e
    if any(n.prefixlen == 0 for n in proxies):
        raise DexraflowError("DX102", "DEXRAFLOW_PROXIES must not be everybody", "Then each sender could write the address that the limits count.")
    try:
        parts = urlsplit(url)
        named = parts.hostname or ""
        usable = parts.port != 0 and not re.search(r"[^!-~]", url) and url == f"{parts.scheme}://{parts.netloc}" and "@" not in parts.netloc and bool(named)
        secure = parts.scheme == "https" or parts.scheme == "http" and local and named in ("localhost", "127.0.0.1", "::1")
    except ValueError:
        usable = secure = False
    if url and not (usable and secure):
        raise DexraflowError("DX102", "DEXRAFLOW_PUBLIC_URL must be like https://dexraflow.example.com", "Only a server for one person on this computer may use http://localhost.")
    if not at.is_loopback:
        if local:
            raise DexraflowError("DX102", "With --local only this computer may reach the API", fix="Remove DEXRAFLOW_LISTEN, or start it without --local.")
        if not url or not proxies:
            raise DexraflowError("DX102", f"{'DEXRAFLOW_PROXIES' if url else 'DEXRAFLOW_PUBLIC_URL'} is not set, and others can reach this address",
                                 fix="Set both: the https address that people use, and the networks of the load balancer.")
    if url:
        usual, name = 443 if parts.scheme == "https" else 80, f"[{named}]" if ":" in named else named
        hosts = {name, f"{name}:{usual}"} if parts.port in (None, usual) else {f"{name}:{parts.port}"}
    else:
        hosts = {f"{n}:{port}" for n in ("localhost", "127.0.0.1", "[::1]")} if local else set()
    return Front(str(at), url or (f"http://localhost:{port}" if local else ""), frozenset(hosts) or None, proxies)


class Named:
    """Answers only to its own name. Otherwise a page of somebody else, whose name leads to this address, could talk to the API as if it were its own, and
    an address that is made from the Host header would lead to them. A load balancer asks for /healthz by number."""

    def __init__(self, app: Any, hosts: frozenset[str] | None):
        self.app, self.hosts = app, hosts

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and self.hosts is not None and scope["path"] != "/healthz":
            said = [v.decode("latin-1").lower() for k, v in scope["headers"] if k == b"host"]
            if len(said) != 1 or said[0] not in self.hosts:
                await send({"type": "http.response.start", "status": 421, "headers": [(b"content-type", b"application/problem+json"), (b"cache-control", b"no-store"), (b"connection", b"close")]})
                return await send({"type": "http.response.body", "body": b'{"title":"Not found","status":421,"code":"DX602","reason":"other_host","detail":"This server has another name","fix":"Use the address that you were given.","retryable":false}'})
        await self.app(scope, receive, send)


def _way_out(where: str) -> None:
    """Whatever this program asks of the internet goes through the proxy. What Amazon's own library asks goes to addresses inside of the network,
    which the proxy would refuse. `http.Session`, which talks to every service of a customer, knows no exception."""
    if not re.fullmatch(r"http://[A-Za-z0-9.-]{1,253}:\d{1,5}", where):
        raise DexraflowError("DX102", "DEXRAFLOW_EGRESS must be the address of `dexraflow-server egress`, such as http://127.0.0.1:8711")
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        os.environ[name] = where
    for name in ("NO_PROXY", "no_proxy"):
        os.environ[name] = AWS


def api(port: int, local: bool) -> int:
    import uvicorn

    from .api import Settings, create
    from .auth import Logins
    if os.environ.get("DEXRAFLOW_WORKER_KEY"):
        raise DexraflowError("DX102", "The API must not have the worker's key", fix="Remove DEXRAFLOW_WORKER_KEY from its environment.")
    issuer = os.environ.get("DEXRAFLOW_LOGIN_ISSUER", "")
    if issuer and not issuer.startswith("https://"):
        raise DexraflowError("DX102", "DEXRAFLOW_LOGIN_ISSUER must start with https://")
    where = front(local, port)
    if os.environ.get("DEXRAFLOW_EGRESS"):      # the API's door: the login service and HubSpot's login
        _way_out(os.environ["DEXRAFLOW_EGRESS"])
    _logs()
    settings = Settings(_need("DEXRAFLOW_API_DSN"), Sealer(Path(_need("DEXRAFLOW_WORKER_PUB")).read_bytes()), Journal(_need("DEXRAFLOW_JOURNAL")),
                        Logins(issuer, _need("DEXRAFLOW_LOGIN_AUDIENCE")) if issuer else None,
                        os.environ.get("DEXRAFLOW_LOGIN_CLIENT_ID", ""), os.environ.get("DEXRAFLOW_SERVER_SCHEMA", "public"), where.url, proxies=where.proxies, local=local, only=_only(local))
    # Who sent a request is read by Dexraflow itself, from `proxies`: uvicorn would believe every program on this computer. Its own log goes through the filter above.
    uvicorn.run(Named(create(settings), where.hosts), host=where.at, port=port, access_log=False, server_header=False, proxy_headers=False, http="h11", ws="none", log_config=None,
                limit_concurrency=MOST_CONNECTIONS, timeout_keep_alive=KEEP_ALIVE if where.proxies else KEEP_ALIVE_HERE, timeout_graceful_shutdown=LAST_REQUESTS)
    return 0


def egress(port: int, api_port: int | None = None) -> int:
    from .egress import MOST_LOGINS, Proxy, connected, for_logins
    _logs()
    at, end = str(_listen()), threading.Event()
    doors = [Proxy((at, port), connected(_need("DEXRAFLOW_EGRESS_DSN"), os.environ.get("DEXRAFLOW_SERVER_SCHEMA", "public")))]
    if api_port is not None:
        doors.append(Proxy((at, api_port), for_logins(os.environ.get("DEXRAFLOW_LOGIN_HOSTS", "")), at_once=MOST_LOGINS))
    elif os.environ.get("DEXRAFLOW_LOGIN_HOSTS"):
        raise DexraflowError("DX102", "DEXRAFLOW_LOGIN_HOSTS is for the API's door, and that is not open", fix="Start it with --api-port.")

    def serve(door: Proxy) -> None:
        try:
            door.serve_forever()
        finally:                                # one door that is shut must not look like a proxy that works
            end.set()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: end.set())
    for door in doors:
        threading.Thread(target=serve, args=(door,), daemon=True).start()
    end.wait()
    last = [threading.Thread(target=door.finish, args=(LAST_ANSWERS,), daemon=True) for door in doors]      # at the same time: a door that waits must not keep the other one open
    for t in last:
        t.start()
    for t in last:
        t.join(LAST_ANSWERS + 5)
    return 0


def worker(local: bool) -> int:
    from ..recovery.together import at_once
    from .worker import Setup, serve
    if not local:                               # a worker for others has one way out
        _way_out(_need("DEXRAFLOW_EGRESS"))
    _logs()
    setup = Setup(_need("DEXRAFLOW_WORKER_DSN"), Path(_need("DEXRAFLOW_APPROVERS")), Journal(_need("DEXRAFLOW_JOURNAL")), Opener(Path(_need("DEXRAFLOW_WORKER_KEY")).read_bytes()),
                  os.environ.get("DEXRAFLOW_SERVER_SCHEMA", "public"), local=local, only=_only(local),
                  engine={"together": at_once} if os.environ.get("DEXRAFLOW_READ_TOGETHER", "").strip() == "1" else {}, beat=Heartbeat(os.environ.get("DEXRAFLOW_HEARTBEAT")))

    def end(*_: Any) -> None:                   # it ends after the lead it is at
        setup.ending.set()
    signal.signal(signal.SIGTERM, end)
    signal.signal(signal.SIGINT, end)
    serve(setup)
    return 0
