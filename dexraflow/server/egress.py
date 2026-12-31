"""The worker's only way out. It opens a connection to a public address over https, or none.

It looks a name up once, refuses it when any of the answers is not a public address, and connects to exactly the address it
looked at: a name that points somewhere else a moment later changes nothing. It speaks only CONNECT, so what goes through is
encrypted between the worker and the service, and the proxy never sees a key or a lead.

In a cloud the worker's network lets it reach this and the database, and nothing else. Without that wall the proxy is only a habit.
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
from typing import Any, Callable

log = logging.getLogger("dexraflow.egress")
PORT, HEAD, CONNECT_SECONDS, IDLE_SECONDS, TOTAL_SECONDS, MOST_BACK = 443, 8192, 10, 60, 300, 64 * 1024 * 1024
QUIET = 1.0                              # seconds without a byte: an answer is whole
FIXED = ("api.hubapi.com", "api.lemlist.com", "slack.com")          # these, and n8n servers that a customer connected
MOST_AT_ONCE = 200                       # connections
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


def choose(host: str, look_up: Callable[[str], list[str]] = resolve) -> str:
    """The one address to connect to, or "" when the name must not be reached."""
    try:
        found = look_up(host)
    except (OSError, UnicodeError):
        return ""
    return found[0] if found and all(public(a) for a in found) else ""


class Proxy(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True

    def __init__(self, at: tuple[str, int], allowed: Callable[[str], bool], look_up: Callable[[str], list[str]] = resolve,
                 dial: Callable[[str], socket.socket] | None = None, most_back: int = MOST_BACK, idle: float = IDLE_SECONDS, total: float = TOTAL_SECONDS, first: float = CONNECT_SECONDS, at_once: int = MOST_AT_ONCE):
        self.allowed, self.look_up, self.most_back, self.idle, self.total = allowed, look_up, most_back, idle, total
        self.dial = dial or (lambda address: socket.create_connection((address, PORT), timeout=CONNECT_SECONDS))
        self.first, self._free = first, threading.BoundedSemaphore(at_once)
        super().__init__(at, _One)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._free.acquire(blocking=False):
            log.warning("refused: too many connections")
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:                   # no thread was begun for it
            self._free.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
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
        m = re.fullmatch(rb"CONNECT ([A-Za-z0-9.-]{1,253}):(\d{1,5}) HTTP/1\.[01]", first)
        if not m or int(m[2]) != PORT:
            return self._say(405, "only https at the usual port")
        host = m[1].decode().lower().rstrip(".")
        if not self.server.allowed(host):
            return self._say(403, "this name is not connected")
        address = choose(host, self.server.look_up)
        if not address:
            return self._say(403, "this name does not lead to a public address")
        try:
            out = self.server.dial(address)
        except OSError:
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
        back, ends, owed, last = 0, time.monotonic() + self.server.total, False, 0.0
        with selectors.DefaultSelector() as both:
            both.register(me, selectors.EVENT_READ, out)
            both.register(out, selectors.EVENT_READ, me)
            me.settimeout(self.server.idle)
            out.settimeout(self.server.idle)
            while (left := ends - time.monotonic()) > -self.server.idle:
                still = last + QUIET - time.monotonic()         # the time is over, and an answer may still be coming
                if left <= 0 and not owed and still <= 0:       # nothing is on its way, so nothing is lost: the worker connects anew
                    return
                wait = self.server.idle if owed else min(self.server.idle, left if left > 0 else still)
                ready = both.select(wait)
                if not ready:
                    if wait == self.server.idle:
                        return
                    continue
                for key, _ in ready:
                    data = key.fileobj.recv(65536)      # type: ignore[union-attr]
                    if not data:
                        return
                    owed = key.fileobj is me
                    if not owed:
                        back, last = back + len(data), time.monotonic()
                        if back > self.server.most_back:
                            return
                    key.data.sendall(data)


def connected(dsn: str, schema: str = "public") -> Callable[[str], bool]:
    """The fixed names, and the n8n servers that some customer connected, asked anew each time."""

    from .db import _name, open_to

    def allowed(host: str) -> bool:
        if host in FIXED:
            return True
        c = open_to(dsn)
        try:
            with c, c.cursor() as q:
                q.execute(f"select {_name(schema)}.known_n8n(%s)", (host,))
                return bool(q.fetchone()[0])
        finally:
            c.close()
    return allowed
