"""A server on a port of this computer, and a browser that is signed in to it. The endpoints that another module of the server makes are
used when they are there. Those that are not there yet get a stand-in, with the answers that the contract between the modules names."""
import hashlib
import secrets
import socket
import threading
import time
from contextlib import contextmanager
from typing import Annotated, Any

import browser_evidence
import uvicorn
from fastapi import Depends, FastAPI, Request
from server_world import ISSUER, ServerWorld

from dexraflow.server import api, web
from dexraflow.server.auth import ADMIN, VIEWER, Auth, NotSignedIn, new_key
from dexraflow.server.db import open_to

COOKIE = "dexraflow"        # with --local, over http


class Served(ServerWorld):
    """`ServerWorld`, and its API also at `here` for a real browser."""

    def __init__(self, tmp_path, patch, **more):
        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.here = f"http://127.0.0.1:{self.socket.getsockname()[1]}"
        self.people, self.names, parts = {}, {}, {}

        class Kept(api.Parts):          # so that the stand-ins ask for a role as the real endpoints do
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                parts["here"] = self
        patch.setattr(api, "Parts", Kept)
        if hasattr(web, "Console"):           # the login of the browser is only there when the server has one
            more["console"] = web.Console("a-made-up-client", "a-made-up-secret")
        super().__init__(tmp_path, local=True, public_url=self.here, **more)
        self.parts = parts["here"]
        stand_in(self, patch)
        self.program = uvicorn.Server(uvicorn.Config(self.client.app, log_level="error", lifespan="off", ws="none"))
        self.thread = threading.Thread(target=lambda: self.program.run(sockets=[self.socket]), daemon=True)
        self.thread.start()
        while not self.program.started:
            time.sleep(0.01)

    def customer(self, name="Made-up customer", **more):
        tenant = super().customer(name, **more)
        self.names[tenant] = name
        return tenant

    def session(self, who):
        """What the login leaves behind: a session in the database, and its cookie."""
        self.people[who.id] = who
        cookie = secrets.token_urlsafe(32)
        with open_to(self.pg.api) as db, db.cursor() as q:
            q.execute(f'select "{self.pg.schema}".session_open(%s, %s, %s, %s, 12)', (hashlib.sha256(cookie.encode()).hexdigest(), ISSUER, who.subject, who.name))
        return {"name": COOKIE, "value": cookie, "url": self.here, "httpOnly": True, "sameSite": "Strict"}

    @contextmanager
    def working(self):
        """A worker beside the browser, as in a real server."""
        over = threading.Event()

        def run():
            while not over.is_set():
                if not self.work():
                    over.wait(0.05)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        try:
            with browser_evidence.before_it_ends(self):
                yield
        finally:
            over.set()
            t.join(20)

    def close(self):
        self.program.should_exit = True
        self.thread.join(10)
        super().close()


def stand_in(w: Served, patch: Any) -> None:
    app: FastAPI = w.client.app
    there = {(m, r.path) for r in app.routes for m in getattr(r, "methods", None) or ()}
    if ("GET", "/v1/session") not in there:
        real = Auth.asks

        def looked(request: Request) -> Any:
            cookie = request.cookies.get(COOKIE, "")
            with open_to(w.pg.api) as db, db.cursor() as q:
                q.execute(f'select subject, label, tenant, person from "{w.pg.schema}".session_look(%s, 60)', (hashlib.sha256(cookie.encode()).hexdigest(),))
                return q.fetchone()

        def asks(self: Auth, request: Request) -> Any:
            if request.headers.get("authorization") or COOKIE not in request.cookies:
                return real(self, request)
            own = request.method == "GET" or request.headers.get("origin") == w.here and request.headers.get("sec-fetch-site") == "same-origin"
            found = looked(request) if request.headers.get("x-dexraflow-console") == "1" and own else None
            if not found or not found[3]:
                raise NotSignedIn()
            return self.caller(f"Bearer {w.people[found[3]].token()}")
        patch.setattr(Auth, "asks", asks)
    parts: Any = w.parts

    def add(method: str, path: str, **more: Any) -> Any:
        return app.api_route(path, methods=[method], **more) if (method, path) not in there else lambda f: f
    Viewer, Admin = Annotated[Any, Depends(parts.needs(VIEWER))], Annotated[Any, Depends(parts.needs(ADMIN))]

    def rows(desk: Any, sql: str, names: tuple) -> list:
        return [dict(zip(names, (x.isoformat() if hasattr(x, "isoformat") else x for x in r))) for r in desk.store._rows(sql)]

    @add("GET", "/v1/session")
    def session(request: Request) -> dict:
        found = looked(request)
        if not found:
            return {"signed_in": False, "name": "", "project": None, "roles": [], "may_create": "off", "login": True}
        me = parts.auth.asks(request)
        return {"signed_in": True, "name": found[1], "project": {"customer": me.tenant, "name": w.names[me.tenant]}, "roles": sorted(me.roles), "may_create": "off", "login": True}

    @add("POST", "/auth/logout")
    def logout(request: Request) -> dict:
        with open_to(w.pg.api) as db, db.cursor() as q:
            q.execute(f'select "{w.pg.schema}".session_close(%s)', (hashlib.sha256(request.cookies[COOKIE].encode()).hexdigest(),))
        return {"signed_in": False}

    @add("GET", "/v1/project")
    def project(desk: Viewer) -> dict:
        t = desk.caller.tenant
        paused, eyes = desk.store._rows("select paused, four_eyes from tenants")[0]
        return {"customer": t, "name": w.names[t], "paused": paused, "four_eyes": eyes, "environment": "local", "server": "a-made-up-server", "writes": True,
                "approvers": desk.store._rows("select count(*) from people where 'approver' = any(roles) and off_at is null and signing_key <> ''")[0][0]}

    @add("GET", "/v1/people")
    def people(desk: Viewer) -> dict:
        return {"people": rows(desk, "select id, name, roles, signing_key <> '', off_at from people order by id", ("id", "name", "roles", "signing_key", "off_at"))}

    @add("GET", "/v1/targets")
    def targets(desk: Viewer) -> dict:
        return {"targets": rows(desk, "select service, target from allowed_targets order by 1, 2", ("service", "target"))}

    @add("GET", "/v1/audit")
    def audit(desk: Admin, before: int = 2**62, limit: int = 100) -> dict:
        found = rows(desk, f"select id, at, who, what, about from audit_log where id < {before:d} order by id desc limit {limit + 1:d}", ("id", "at", "who", "what", "about"))
        return {"events": found[:limit], "next": found[limit - 1]["id"] if len(found) > limit else None}

    @add("GET", "/v1/keys")
    def keys(desk: Admin) -> dict:
        names = ("id", "name", "roles", "person", "created_at", "expires_at", "off_at")
        return {"keys": rows(desk, f"select {', '.join(names)} from api_keys order by id desc", names)}

    @add("POST", "/v1/keys", status_code=201)
    def key_new(desk: Admin, what: dict) -> dict:
        def one(run: Any) -> tuple:
            n = run("select key_new(?, ?, ?, ?)", (desk.caller.person, what["name"], what["roles"], what["days"])).fetchone()[0]
            key, kept = new_key(desk.caller.tenant, n)
            run("select key_seal(?, ?)", (n, kept))
            return n, key
        n, key = desk.store._together(one)
        return {"id": n, "key": key, "name": what["name"], "roles": what["roles"]}

    @add("DELETE", "/v1/keys/{number}")
    def key_off(desk: Admin, number: int) -> dict:
        desk.store._together(lambda run: run("select key_off(?)", (number,)))
        return {"id": number, "off": True}
