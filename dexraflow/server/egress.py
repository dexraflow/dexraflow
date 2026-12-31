"""The only way out. It opens a connection to a public address over https, or none.

It looks a name up once, refuses it when any of the answers is not a public address, and connects to exactly the addresses it
looked at: a name that points somewhere else a moment later changes nothing. It speaks only CONNECT, so what goes through is
encrypted between the asker and the service, and the proxy never sees a key or a lead.

It has two doors. The worker's leads to the services of customers. The API's leads to the login service and to HubSpot, for logins only:
whoever takes over the API reaches no customer's n8n through it. Each door has its own number of connections, so neither can use up the other's.

In a cloud the network lets the worker and the API reach their door and the database, and nothing else. Without that wall the proxy is only a habit.
"""
from __future__ import annotations

import ipaddress
import logging
import re
import selectors
import socket
import socketserver
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from typing import Any, Callable

import psycopg2

from ..errors import DexraflowError

log = logging.getLogger("dexraflow.egress")
PORT, HEAD, CONNECT_SECONDS, IDLE_SECONDS, TOTAL_SECONDS, MOST_BACK = 443, 8192, 10, 60, 300, 64 * 1024 * 1024
LOOK_SECONDS, EACH_SECONDS = 5, 3        # until a name is looked up, and for each address but the last one. All of them together have CONNECT_SECONDS
QUIET = 1.0                              # seconds without a byte: an answer is whole
LAST_QUIET = 35                          # and when this program ends: longer than a connector waits for an answer
FIXED = ("api.hubapi.com", "api.lemlist.com", "slack.com")          # these, and n8n servers that a customer connected
FOR_LOGINS = ("api.hubapi.com",)         # through the API's door, next to the login service
MOST_AT_ONCE, MOST_LOGINS = 200, 50      # connections through each door
QUESTIONS = 5                            # to the database at the same time, so that a flood here does not take the connections of the others
_NAT64, _6TO4 = ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("2002::/16")
# Python calls these public. The first is inside of every Azure network, the others are old ways to a network that is not public.
_NOT_PUBLIC = [ipaddress.ip_network(x) for x in ("168.63.129.16/32", "192.88.99.0/24", "fec0::/10")]


def public(address: str) -> bool:
    """Only what everybody on the internet can reach. An IPv4 address inside of an IPv6 one counts as itself."""
    try:
        ip: Any = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo and ip.teredo[1]) or (ipaddress.ip_address(int(ip) & 0xFFFFFFFF) if ip in _NAT64 else None)
        if inner is not None or ip in _6TO4:
            return False                        # nobody's n8n needs this, and it is a way around the rule
    if any(ip in net for net in _NOT_PUBLIC if net.version == ip.version):
        return False
    return bool(ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_private))


def resolve(host: str) -> list[str]:
    return list(dict.fromkeys(str(x[4][0]) for x in socket.getaddrinfo(host, PORT, type=socket.SOCK_STREAM)))


def connect(address: str, seconds: float) -> socket.socket:
    return socket.create_connection((address, PORT), timeout=seconds)


def choose(host: str, look_up: Callable[[str], list[str]] | None = None) -> list[str]:
    """The addresses to try, in the order of the answer, or none when the name must not be reached."""
    try:
        found = (look_up or resolve)(host)
    except (OSError, UnicodeError):
        return []
    return found if found and all(public(a) for a in found) else []


@dataclass
class _Look:
    """One question for a name, and everybody who waits for its answer."""
    done: threading.Event = field(default_factory=threading.Event)
    found: list[str] = field(default_factory=list)


class Proxy(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True

    def __init__(self, at: tuple[str, int], allowed: Callable[[str], bool], look_up: Callable[[str], list[str]] | None = None,
                 dial: Callable[[str, float], socket.socket] | None = None, most_back: int = MOST_BACK, idle: float = IDLE_SECONDS, total: float = TOTAL_SECONDS, first: float = CONNECT_SECONDS, at_once: int = MOST_AT_ONCE,
                 look: float = LOOK_SECONDS):
        self.allowed, self.look_up, self.most_back, self.idle, self.total = allowed, look_up, most_back, idle, total
        self.dial, self.look, self.ends = dial or connect, look, float("inf")
        self.first, self._free = first, threading.BoundedSemaphore(at_once)
        self._looks: dict[str, _Look] = {}
        self._lock, self._open = threading.Lock(), 0
        self.address_family = socket.AF_INET6 if ":" in at[0] else socket.AF_INET
        super().__init__(at, _One)

    def addresses(self, host: str) -> list[str]:
        """What the name leads to, within the time for it. Nobody can end a lookup of the system, so it goes on in a thread of its own. There is
        one for each name: who asks meanwhile waits for the same answer, so a name whose server is silent holds one thread and not hundreds."""
        with self._lock:
            if (look := self._looks.get(host)) is None:
                look = _Look()
                threading.Thread(target=self._find, args=(host, look), daemon=True, name="look").start()
                self._looks[host] = look
        return look.found if look.done.wait(self.look) else []

    def _find(self, host: str, look: _Look) -> None:
        try:
            look.found = choose(host, self.look_up)
        finally:
            with self._lock:
                self._looks.pop(host, None)     # the next one asks anew
            look.done.set()

    def reach(self, addresses: list[str]) -> socket.socket | None:
        """The first that answers. A server can have an old address among good ones, or one of a kind that this network does not have."""
        end = time.monotonic() + CONNECT_SECONDS
        for address in addresses:
            if (left := end - time.monotonic()) <= 0:
                break
            try:
                return self.dial(address, left if address == addresses[-1] else min(left, EACH_SECONDS))
            except OSError:
                continue
        return None

    def finish(self, seconds: float) -> None:
        """Take nobody new, and let what is on its way arrive: a write that breaks off here would count as one that may have arrived."""
        self.shutdown()
        self.server_close()
        self.ends = time.monotonic()
        while self._open and time.monotonic() - self.ends < seconds:
            time.sleep(0.05)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._free.acquire(blocking=False):
            log.warning("refused: too many connections")
            return self.shutdown_request(request)
        try:
            with self._lock:
                self._open += 1
            super().process_request(request, client_address)
        except BaseException:                   # no thread was begun for it
            self._left()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._left()

    def _left(self) -> None:
        with self._lock:
            self._open -= 1
        self._free.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        log.warning("a connection broke off")


class _One(socketserver.BaseRequestHandler):
    server: Proxy

    def handle(self) -> None:
        me: socket.socket = self.request
        head, end = b"", time.monotonic() + self.server.first
        while b"\r\n\r\n" not in head:
            if (left := end - time.monotonic()) <= 0:        # for all of it: one letter now and then keeps nothing open
                return
            me.settimeout(left)
            more = me.recv(1024)
            if not more or len(head) + len(more) > HEAD:
                return
            head += more
        first = head.split(b"\r\n", 1)[0]
        if first == b"GET /healthz HTTP/1.1":    # `dexraflow-server health egress`. It says that this door is open, and nothing else
            return self._say(200, "ok")
        m = re.fullmatch(rb"CONNECT ([A-Za-z0-9.-]{1,253}):(\d{1,5}) HTTP/1\.[01]", first)
        if not m or int(m[2]) != PORT:
            return self._say(405, "only https at the usual port")
        host = m[1].decode().lower().rstrip(".")
        try:
            if not self.server.allowed(host):
                return self._say(403, "this name is not connected")
        except (DexraflowError, psycopg2.Error):          # nobody could say yes
            return self._say(503, "the database does not answer")
        addresses = self.server.addresses(host)
        if not addresses:
            return self._say(403, "this name does not lead to a public address, or not in time")
        out = self.server.reach(addresses)
        if out is None:
            return self._say(502, "no answer")
        with out:
            me.settimeout(CONNECT_SECONDS)
            self._say(200, "ok")
            self._pass(me, out)

    def _say(self, code: int, why: str) -> None:
        if code != 200:
            log.warning("refused: %s", why)
        self.request.sendall(f"HTTP/1.1 {code} {why}\r\n\r\n".encode())

    def _pass(self, me: socket.socket, out: socket.socket) -> None:
        """Both ways, until one side ends, nothing comes for a while, or it is too much. When the time is over it ends in the first quiet second.
        A service that pauses longer than that inside an answer, or a connection without such a second, can lose one answer then: a write counts
        as one that may have arrived, and is read back."""
        back, ends, owed, last = 0, time.monotonic() + self.server.total, False, time.monotonic()
        heard = last
        with selectors.DefaultSelector() as both:
            both.register(me, selectors.EVENT_READ, out)
            both.register(out, selectors.EVENT_READ, me)
            me.settimeout(self.server.idle)
            out.settimeout(self.server.idle)
            while (left := min(ends, self.server.ends) - (now := time.monotonic())) > -self.server.idle:
                # The time is over, and an answer may still be coming. What a service said last can also be the end of the handshake, so when this program ends,
                # it waits until whoever asked has given up
                still = last + (QUIET if self.server.ends > now else LAST_QUIET) - now
                if left <= 0 and not owed and still <= 0:       # nothing is on its way, so nothing is lost: the worker connects anew
                    return
                if (idle := heard + self.server.idle - now) <= 0:
                    return
                ready = both.select(min(idle, QUIET, *(() if owed else (left if left > 0 else still,))))      # never longer than that second, because this program may be told to end
                for key, _ in ready:
                    data = key.fileobj.recv(65536)      # type: ignore[union-attr]
                    if not data:
                        return
                    owed, heard = key.fileobj is me, time.monotonic()
                    if not owed:
                        back, last = back + len(data), heard
                        if back > self.server.most_back:
                            return
                    key.data.sendall(data)


def connected(dsn: str, schema: str = "public") -> Callable[[str], bool]:
    """The fixed names, and the n8n servers that some customer connected, asked anew each time. An address counts from the moment an admin stored it:
    the worker has to reach it once to find out whether the key opens it. So any customer's admin can open the way to any public name, for the worker alone."""

    from .db import _name, open_to
    turns = threading.BoundedSemaphore(QUESTIONS)

    def allowed(host: str) -> bool:
        if host in FIXED:
            return True
        if not turns.acquire(timeout=LOOK_SECONDS):
            raise DexraflowError("DX502", "Too many wait for the database")
        try:
            with closing(open_to(dsn)) as c, c, c.cursor() as q:
                q.execute(f"select {_name(schema)}.known_n8n(%s)", (host,))
                return bool(q.fetchone()[0])
        finally:
            turns.release()
    return allowed


def for_logins(listed: str) -> Callable[[str], bool]:
    """The API's door: the login service's names from the settings, and HubSpot's. It asks nobody, so a customer cannot add one."""
    names = frozenset(x.strip().lower().rstrip(".") for x in listed.split(",") if x.strip())
    if wrong := [x for x in sorted(names) if not re.fullmatch(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]", x)]:
        raise DexraflowError("DX102", f"DEXRAFLOW_LOGIN_HOSTS has something that is no name of a server: {wrong[0][:80]}", fix="For example DEXRAFLOW_LOGIN_HOSTS=login.example.com")
    return lambda host: host in names or host in FOR_LOGINS
