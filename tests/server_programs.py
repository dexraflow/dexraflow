"""Runs `dexraflow-server` as a program of its own for the tests. Made up are only where a name leads to, and what an address is: nothing leaves this
computer. A name that a program looks up by itself, instead of asking the proxy, is written down and leads nowhere."""
import json
import os
import socket
import sys

_look = socket.getaddrinfo


def look(host, *rest, **more):
    if host in (None, "127.0.0.1", "localhost", "::1", b"127.0.0.1"):
        return _look(host, *rest, **more)
    with open(os.environ["MADE_UP_DIRECT"], "a", encoding="utf-8") as f:
        f.write(f"{host}\n")
    raise socket.gaierror("no network in the tests")


def leads_to(host):
    with open(os.environ["MADE_UP_NAMES"], encoding="utf-8") as f:         # read each time, so that a test can change it
        return json.load(f).get(host, [])


if __name__ == "__main__":
    socket.getaddrinfo = look
    from dexraflow.server import admin, egress, run
    egress.resolve = leads_to
    egress.connect = lambda address, seconds: socket.create_connection(("127.0.0.1", int(os.environ["MADE_UP_PORT"])), timeout=seconds)
    run.LAST_REQUESTS = int(os.environ.get("MADE_UP_LAST_REQUESTS", run.LAST_REQUESTS))
    raise SystemExit(admin.main(sys.argv[1:]))
