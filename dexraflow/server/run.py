"""Starts the API, a worker or the way out with the settings of the environment. Each gets only what it needs: the API never sees `worker.key`.

On one computer all of them listen on that computer only. Behind a load balancer DEXRAFLOW_LISTEN names another address, and then the
API wants to know under which name people reach it and who stands in front of it.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import signal
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..errors import DexraflowError, hide
from ..logs import Masked
from . import qualification
from .admin import _need, worker_key
from .health import Ending, Heartbeat
from .journal_s3 import open_file, open_journal
from .restore import Guard
from .vault import Opener, Sealer

# Requests that the API works on or waits for, over all customers: each can hold 256 KB. And connections that rest between two requests. `Named` counts both
MOST_REQUESTS, MOST_RESTING = 300, 300
# uvicorn's own limit, over every connection. Above it /healthz is refused too, and a load balancer would have the API replaced in the middle of a flood. So requests alone never reach it
MOST_CONNECTIONS = 900
SENDING = 20                             # seconds that somebody may take to read an answer
HUBSPOT_WAIT = 3                         # seconds until HubSpot is asked again, at most, while somebody waits at their browser
# Seconds. A load balancer keeps a connection that rests for 60: were it closed here first, a request that comes in that moment would get a 502
KEEP_ALIVE, KEEP_ALIVE_HERE = 75, 5
LAST_REQUESTS, LAST_ANSWERS = 25, 100    # and until what is on its way is over, when the program is told to end
AWS = ".amazonaws.com"
log = logging.getLogger("dexraflow.server")


def _only(local: bool) -> frozenset[str] | None:
    """Which accounts this server may use. A test server needs a list, and one for customers may not have one, so that neither is taken for the other."""
    kind, listed = os.environ.get("DEXRAFLOW_ENVIRONMENT", ""), os.environ.get("DEXRAFLOW_TEST_ACCOUNTS", "")
    if local and kind in ("", "local"):         # "local" is what `init` stores when nothing else is said
        if not listed:
            return None
        kind = "test"                           # a list is never ignored
    if kind not in ("test", "production"):
        raise DexraflowError("DX102", "DEXRAFLOW_ENVIRONMENT must be test or production", fix="local is for a server on this computer, started with --local.")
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


def _console() -> Any:
    """The login of the console at the login service, or None: then this server has no login for browsers."""
    from .web import Console
    client, secret = (os.environ.get(f"DEXRAFLOW_CONSOLE_CLIENT_{x}", "").strip() for x in ("ID", "SECRET"))
    if bool(client) != bool(secret) or client and not os.environ.get("DEXRAFLOW_LOGIN_ISSUER"):
        raise DexraflowError("DX102", "The console needs DEXRAFLOW_CONSOLE_CLIENT_ID, DEXRAFLOW_CONSOLE_CLIENT_SECRET and DEXRAFLOW_LOGIN_ISSUER")
    if client and client == os.environ.get("DEXRAFLOW_LOGIN_AUDIENCE"):      # what the login service says to a browser would be a login for every program
        raise DexraflowError("DX102", "DEXRAFLOW_LOGIN_AUDIENCE must not be the client id of the console", fix="Give this server a name of its own at the login service.")
    return Console(client, secret) if client else None


def sealer() -> Any:
    """What the API locks other people's keys with: AWS's key service, or the public half of the worker's key. It does not start when it could open them too."""
    if not (key := os.environ.get("DEXRAFLOW_KMS_KEY")):
        return Sealer(Path(_need("DEXRAFLOW_WORKER_PUB")).read_bytes())
    from . import kms
    out = kms.KmsSealer(kms.client(), key)
    out.only_seals()
    return out


def opener() -> Any:
    """What the worker opens them with. DEXRAFLOW_WORKER_KEY can name several files, the newest first and with a colon between: all of them open, and the first one seals.
    With AWS's key service it is only needed for what was sealed before."""
    def files() -> Opener:
        return Opener(*(Path(x).read_bytes() for x in _need("DEXRAFLOW_WORKER_KEY").split(os.pathsep) if x))
    if not (key := os.environ.get("DEXRAFLOW_KMS_KEY")):
        return files()
    from . import kms
    return kms.KmsOpener(kms.client(), key, files() if os.environ.get("DEXRAFLOW_WORKER_KEY") else None)


def hubspot(**more: Any) -> Any:
    """Dexraflow's own app at HubSpot, for connecting with a login there. The API finishes the login with it, and the worker renews it. None without the two settings."""
    number, secret = (os.environ.get(f"DEXRAFLOW_HUBSPOT_CLIENT_{x}", "").strip() for x in ("ID", "SECRET"))
    if bool(number) != bool(secret):
        raise DexraflowError("DX102", "DEXRAFLOW_HUBSPOT_CLIENT_ID and DEXRAFLOW_HUBSPOT_CLIENT_SECRET belong together", fix="Set both, or none.")
    from .tokens import App
    return App(number, hide(secret), **more) if number else None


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
    api: str = ""                       # the address for programs and the command line, when it is another one than that for people
    api_hosts: frozenset[str] = frozenset()


def _address(setting: str, local: bool) -> tuple[str, str, frozenset[str]]:
    """What a setting says: the address without a slash at the end, its name, and what the Host header is for it. Three times nothing when it is not set."""
    url = (os.environ.get(setting) or "").rstrip("/")
    if not url:
        return "", "", frozenset()
    try:
        parts = urlsplit(url)
        named = parts.hostname or ""
        usable = parts.port != 0 and not re.search(r"[^!-~]", url) and url == f"{parts.scheme}://{parts.netloc}" and "@" not in parts.netloc and bool(named)
        secure = parts.scheme == "https" or parts.scheme == "http" and local and named in ("localhost", "127.0.0.1", "::1")
    except ValueError:
        usable = secure = False
    if not (usable and secure):
        raise DexraflowError("DX102", f"{setting} must be like https://dexraflow.example.com", "Only a server for one person on this computer may use http://localhost.")
    usual, name = 443 if parts.scheme == "https" else 80, f"[{named}]" if ":" in named else named
    return url, named, frozenset({name, f"{name}:{usual}"} if parts.port in (None, usual) else {f"{name}:{parts.port}"})


def front(local: bool, port: int) -> Front:
    """Anybody who can reach the address could send a password in the open, or write their own X-Forwarded-For. So an address that others reach
    needs a server for others, a public name with https, and the networks of what ends TLS."""
    at, listed = _listen(), os.environ.get("DEXRAFLOW_PROXIES", "")
    try:
        proxies = tuple(ipaddress.ip_network(x.strip()) for x in listed.split(",") if x.strip())
    except ValueError as e:
        raise DexraflowError("DX102", "DEXRAFLOW_PROXIES must be networks, such as 10.0.0.0/24,10.0.1.0/24") from e
    if any(n.prefixlen == 0 for n in proxies):
        raise DexraflowError("DX102", "DEXRAFLOW_PROXIES must not be everybody", "Then each sender could write the address that the limits count.")
    url, name, hosts = _address("DEXRAFLOW_PUBLIC_URL", local)
    if local and os.environ.get("DEXRAFLOW_API_URL"):
        raise DexraflowError("DX102", "With --local there is one address for everything", fix="Remove DEXRAFLOW_API_URL, or start it without --local.")
    api, other, api_hosts = _address("DEXRAFLOW_API_URL", False)
    if api and (not url or name.rstrip(".") == other.rstrip(".")):      # a browser sends a cookie to every port of a name, so another port is no other name
        raise DexraflowError("DX102", "DEXRAFLOW_API_URL needs a DEXRAFLOW_PUBLIC_URL with another name", "One is for programs and the command line, and the other one for people and their browsers.",
                             fix="Set both, such as https://api.example.com and https://app.example.com, or remove DEXRAFLOW_API_URL.")
    if not at.is_loopback:
        if local:
            raise DexraflowError("DX102", "With --local only this computer may reach the API", fix="Remove DEXRAFLOW_LISTEN, or start it without --local.")
        if not url or not proxies:
            raise DexraflowError("DX102", f"{'DEXRAFLOW_PROXIES' if url else 'DEXRAFLOW_PUBLIC_URL'} is not set, and others can reach this address",
                                 fix="Set both: the https address that people use, and the networks of the load balancer.")
    if not url and local:
        hosts = frozenset(f"{n}:{port}" for n in ("localhost", "127.0.0.1", "[::1]"))
    return Front(str(at), url or (f"http://localhost:{port}" if local else ""), hosts or None, proxies, api, api_hosts)


class Named:
    """What stands in front of the whole API. It answers only to its own name. Otherwise a page of somebody else, whose name leads to this address, could talk to the API as if it were its own, and
    an address that is made from the Host header would lead to them. A load balancer asks for /healthz by number.

    With a second name, `api`, each one does its own work and nothing else, and that is decided here, before anything reads the request. The one for programs takes a login or key in the
    Authorization header, and has no page and no cookie. The one for people takes the session of a browser, and no such header. So what was stolen or set up for one is no use at the other.

    And nobody can fill the connections, which all customers share. Above MOST_REQUESTS a request is refused, except /healthz. An answer closes its
    connection when the request did not arrive whole, because nobody would end that one, when MOST_RESTING others wait for their next request, and when it
    is a refusal or for /healthz: these count for nobody, so there must not be a second one behind it.
    And whoever does not read an answer within SENDING is cut off. Until it is out, the request counts for its sender (`web.UNTIL_SENT`)."""

    def __init__(self, app: Any, hosts: frozenset[str] | None, url: str = "", api: str = "", api_hosts: frozenset[str] = frozenset()):
        from .web import UNTIL_SENT
        self.app, self.hosts, self.until_sent = app, hosts, UNTIL_SENT
        self.url, self.api, self.api_hosts = url, api, api_hosts
        self._here = 0
        self._open: dict[object, Any] = {}      # requests that have no whole answer yet, those for nobody too, and at the end those that were cut off -> what uvicorn knows about each
        self._resting: OrderedDict[Any, float] = OrderedDict()       # the other end of a connection -> when it was answered. One that was closed there counts until its time is over

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        one, cut = object(), False
        self._open[one] = getattr(send, "__self__", None)
        try:
            await self._one(scope, receive, send)
        except asyncio.CancelledError:          # uvicorn does that only at the end, when LAST_REQUESTS are over. So this one stays in `open`. uvicorn's own list of tasks forgets it, often before the program ends
            cut = True
            raise
        finally:
            if not cut:
                del self._open[one]

    @property
    def open(self) -> int:
        """Not half an upload, which anybody can leave behind. uvicorn knows it, also of a body that nobody here reads. Asked when the number is needed: the
        program can end before a request has noticed that it was cancelled, and Python 3.11 takes longer for that than 3.12."""
        return sum(not getattr(each, "more_body", False) for each in self._open.values())

    async def _one(self, scope: Any, receive: Any, send: Any) -> None:
        send, said = _in_time(send), [v.decode("latin-1").lower() for k, v in scope["headers"] if k == b"host"]
        if self.api:
            programs = len(said) == 1 and said[0] in self.api_hosts
            send = _with_two_names(send, programs)
            if programs:                        # nothing behind this ever sees a cookie of a request that came here
                scope = {**scope, "headers": [(k, v) for k, v in scope["headers"] if k != b"cookie"]}
        if scope["path"] != "/healthz":
            if self.hosts is not None and (len(said) != 1 or said[0] not in self.hosts | self.api_hosts):
                return await self._refuse(send, 421, b'{"title":"Not found","status":421,"code":"DX602","reason":"other_host","detail":"This server has another name","fix":"Use the address that you were given.","retryable":false}')
            if self.api and (no := self._not_here(scope, programs)):
                return await self._refuse(send, *no)
            if self._here >= MOST_REQUESTS:
                return await self._refuse(send, 503, b'{"title":"Service unavailable","status":503,"code":"DX401","reason":"too_many_requests","detail":"Too many requests to Dexraflow at the moment","fix":"Wait a moment.","retryable":true}')
        health = scope["path"] == "/healthz"
        whole, sender = not any(k == b"transfer-encoding" or k == b"content-length" and v != b"0" for k, v in scope["headers"]), tuple(scope.get("client") or ())
        self._resting.pop(sender, None)

        async def read() -> Any:
            nonlocal whole
            part = await receive()
            whole = whole or part["type"] == "http.request" and not part.get("more_body")
            return part

        async def answer(message: Any) -> None:
            if message["type"] == "http.response.start":
                now = time.monotonic()
                while self._resting and next(iter(self._resting.values())) < now - KEEP_ALIVE:
                    self._resting.popitem(last=False)
                if whole and not health and message["status"] not in (429, 503) and len(self._resting) < MOST_RESTING:
                    self._resting[sender] = now
                else:
                    message = {**message, "headers": [*message.get("headers", ()), (b"connection", b"close")]}
            await send(message)
        self._here += not health
        try:
            with ExitStack() as here:
                await self.app({**scope, self.until_sent: here}, read, answer)
        finally:
            self._here -= not health

    def _not_here(self, scope: Any, programs: bool) -> tuple[int, bytes] | None:
        """Why this name does not answer that request, or None. On the name for programs whatever is not listed is closed. `/v1/login` is what `dexraflow login` asks before anybody is logged in."""
        path, shown = scope["path"], any(k == b"authorization" for k, _ in scope["headers"])
        if programs and (path == "/v1/login" or shown and path.startswith("/v1/")) or not programs and not shown and path != "/v1/login":
            return None
        if programs and path.startswith("/v1/"):
            status, title, reason, detail, fix = 401, "Not signed in", "not_signed_in", "No valid login or API key", f"Send it in the Authorization header. A browser uses {self.url}."
        elif programs:
            status, title, reason, detail, fix = 421, "Not found", "other_address", "This address is for programs and the command line only", f"In the browser, use {self.url}."
        else:
            status, title, reason, detail, fix = 421, "Not found", "other_address", "This address is for the browser only, so a login or API key in a request is not looked at", f"Programs and the command line use {self.api}."
        return status, json.dumps({"title": title, "status": status, "code": "DX602", "reason": reason, "detail": detail, "fix": fix, "retryable": False}).encode()

    @staticmethod
    async def _refuse(send: Any, status: int, body: bytes) -> None:
        again = [(b"retry-after", b"2")] if status == 503 else [(b"www-authenticate", b"Bearer")] if status == 401 else []
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/problem+json"), (b"cache-control", b"no-store"), (b"content-length", str(len(body)).encode()), (b"connection", b"close"), *again]})
        await send({"type": "http.response.body", "body": body})


def _with_two_names(send: Any, programs: bool) -> Any:
    """What every answer has on a server with two names, also a refusal: a browser comes back by https only, and takes nothing for a page that does not say so. Not for the names below
    these: they may belong to others. And the name for programs never sets a cookie."""
    more = [(b"strict-transport-security", b"max-age=31536000"), (b"x-content-type-options", b"nosniff")]

    async def out(message: Any) -> None:
        if message["type"] == "http.response.start":
            has = [(k, v) for k, v in message.get("headers", ()) if not (programs and k.lower() == b"set-cookie")]
            message = {**message, "headers": has + [x for x in more if x[0] not in {k.lower() for k, _ in has}]}
        await send(message)
    return out


def _in_time(send: Any) -> Any:
    """The whole answer has SENDING seconds. After that the connection is cut: to close it would wait for whoever does not read. It is out when nothing of it
    waits here any more: uvicorn itself waits only when more than 64 KB do."""
    end, gone = 0.0, False
    way = getattr(getattr(send, "__self__", None), "transport", None)

    async def out(message: Any) -> None:
        await send(message)
        if message["type"] == "http.response.body" and not message.get("more_body") and way is not None:
            pause = 0.005
            while way.get_write_buffer_size():
                await asyncio.sleep(pause)
                pause = min(pause * 2, 0.2)

    async def one(message: Any) -> None:
        nonlocal end, gone
        if gone:
            return
        end = end or time.monotonic() + SENDING
        try:
            await asyncio.wait_for(out(message), max(0.0, end - time.monotonic()) or 0.001)
        except asyncio.TimeoutError:
            gone = True
            if way is not None:                 # uvicorn has no other way to say this. Without it the answer ends here, and uvicorn closes
                way.abort()
    return one


def _way_out(where: str) -> None:
    """Whatever this program asks of the internet goes through the proxy. What Amazon's own library asks goes to addresses inside of the network,
    which the proxy would refuse. `http.Session`, which talks to every service of a customer, knows no exception."""
    if not re.fullmatch(r"http://[A-Za-z0-9.-]{1,253}:\d{1,5}", where):
        raise DexraflowError("DX102", "DEXRAFLOW_EGRESS must be the address of `dexraflow-server egress`, such as http://127.0.0.1:8711")
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        os.environ[name] = where
    for name in ("NO_PROXY", "no_proxy"):
        os.environ[name] = AWS


def _says(record: Any, server: tuple[str, str]) -> None:
    """At the start, so that nobody has to wonder why nothing is written, or whether anything can be."""
    if server[1] not in qualification.WITHOUT:
        found = qualification.look(record, server)
        (log.warning if found.why else log.info)("this server %s", f"writes to no service of a customer: {found.why}" if found.why else "may write: all security requirements are recorded for it")


def _guard(dsn: str, journal: Any) -> Guard:
    return Guard(dsn, os.environ.get("DEXRAFLOW_SERVER_SCHEMA", "public"), journal, worker_key(), os.environ.get("DEXRAFLOW_ENVIRONMENT") or "local")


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
    asks = issuer or os.environ.get("DEXRAFLOW_HUBSPOT_CLIENT_ID", "").strip()       # the login service and HubSpot's login: an API for others asks them through its door, or does not start
    if os.environ.get("DEXRAFLOW_EGRESS") or asks and not local:
        _way_out(_need("DEXRAFLOW_EGRESS"))
    _logs()
    only, journal = _only(local), open_journal(_need("DEXRAFLOW_JOURNAL"))
    settings = Settings(_need("DEXRAFLOW_API_DSN"), sealer(), journal,
                        Logins(issuer, _need("DEXRAFLOW_LOGIN_AUDIENCE"), clients=frozenset(os.environ.get("DEXRAFLOW_LOGIN_CLIENTS", "").replace(",", " ").split())) if issuer else None,
                        os.environ.get("DEXRAFLOW_LOGIN_CLIENT_ID", ""), os.environ.get("DEXRAFLOW_SERVER_SCHEMA", "public"),
                        public_url=where.url, api_url=where.api, proxies=where.proxies, console=_console(), hubspot=hubspot(wait=HUBSPOT_WAIT), local=local, only=only, record=qualification.named())
    settings.ready = guard = _guard(settings.dsn, journal)
    settings.server = guard.start()             # last: a mix of the parts of two servers does not start
    _says(settings.record, settings.server)
    # Who sent a request is read by Dexraflow itself (`web.sender`), from `proxies`: uvicorn would believe every program on this computer. Its own log goes through the filter above.
    # At the end uvicorn sends itself the signal that ended it once more. Unhandled that would be exit code 143, which looks like a program that broke off.
    # 0 says that every request that arrived whole has its answer. When one was cut off after LAST_REQUESTS it is 1: whoever sent it does not know what became of it.
    app = Named(create(settings), where.hosts, where.url, where.api, where.api_hosts)
    before = signal.signal(signal.SIGTERM, lambda *_: os._exit(bool(app.open)))
    try:
        uvicorn.run(app, host=where.at, port=port, access_log=False, server_header=False, proxy_headers=False, http="h11", ws="none", log_config=None,
                    limit_concurrency=MOST_CONNECTIONS, timeout_keep_alive=KEEP_ALIVE if where.proxies else KEEP_ALIVE_HERE, timeout_graceful_shutdown=LAST_REQUESTS)
    finally:
        signal.signal(signal.SIGTERM, before)
    return int(bool(app.open))


def egress(port: int, api_port: int | None = None) -> int:
    from .egress import MOST_LOGINS, Proxy, connected, for_logins
    _logs()
    at, end = str(_listen()), Ending()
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
        signal.signal(s, end.set)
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
    journal = open_journal(_need("DEXRAFLOW_JOURNAL"))
    setup = Setup(_need("DEXRAFLOW_WORKER_DSN"), open_file(_need("DEXRAFLOW_APPROVERS")), journal, opener(),
                  os.environ.get("DEXRAFLOW_SERVER_SCHEMA", "public"), local=local, only=_only(local), hubspot=hubspot(), record=qualification.named(),
                  engine={"together": at_once} if os.environ.get("DEXRAFLOW_READ_TOGETHER", "").strip() == "1" else {}, beat=Heartbeat(os.environ.get("DEXRAFLOW_HEARTBEAT")))

    def end(*_: Any) -> None:                   # it ends after the lead it is at
        setup.ending.set()
    signal.signal(signal.SIGTERM, end)
    signal.signal(signal.SIGINT, end)
    setup.guard = Guard(setup.dsn, setup.schema, journal, setup.opener.name, os.environ.get("DEXRAFLOW_ENVIRONMENT") or "local")      # the key that it locks renewed logins with, whatever else is set
    setup.guard.beat = setup.beat               # a long journal takes minutes, and a worker without a sign would be ended
    setup.server = setup.guard.start()
    _says(setup.record, setup.server)
    serve(setup)
    return 0
