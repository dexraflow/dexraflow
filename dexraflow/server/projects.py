"""What an admin of a project does alone: the project itself, its API keys, and who is in it.

Roles, approvers and what may be written to are not among it: those stay with whoever runs the server.
"""
# Without postponed annotations: FastAPI has to read those that name something inside of `add`.
from typing import Any, Literal

import psycopg2
from fastapi import Depends, Request
from pydantic import Field
from typing_extensions import Annotated

from ..errors import DexraflowError
from ..util import spelled, visible
from .auth import ADMIN, APPROVER, VIEWER, Login, fingerprint, new_key
from .db import _name, open_to

Number = Annotated[int, Field(ge=1, lt=2**62)]
# The database's word -> what a person reads. It decides, because two requests can come at the same moment.
WHY_NOT = {
    "signup_off": ("You cannot make a project on this server by yourself", "Ask whoever runs this server to make one for you."),
    "invite_needed": ("A new project needs an invite, and this one is missing, over or used", "Ask whoever runs this server for a new invite."),
    "has_project": ("This login already belongs to a project", "One login belongs to one project. Log in with another one for a second project."),
    "too_many_projects": ("No more projects can be made today", "Try again tomorrow, or ask whoever runs this server."),
    "held": ("This server is held at the moment", "Whoever runs it has to look at it first."),
    "too_many_keys": ("A project has at most 20 API keys that work", "Turn off one that is not used any more."),
    "role_missing": ("A key cannot have a role that you do not have", "Leave that role out."),
    "not_readable": ("These roles or days are not possible for a key", "A key has viewer, operator or events, and lasts 1 to 366 days."),
}


def refusal(e: psycopg2.Error) -> DexraflowError:
    why = (e.diag.message_primary or "").strip()
    return DexraflowError("DX502" if why == "held" else "DX602", WHY_NOT[why][0], fix=WHY_NOT[why][1], reason=why) if why in WHY_NOT else DexraflowError("DX502", f"The server's database is not available ({type(e).__name__})", fix="Try again.")


def clean(name: str) -> str:
    """A name that others will read, also in front of "[p3]". What does not show is refused and not taken out: whoever sent it should know."""
    if wrong := sorted({c for c in name if not visible(c) or c in "[]"}):
        raise DexraflowError("DX602", f"A name cannot have these characters: {' '.join(spelled(c) for c in wrong[:5])}", reason="not_readable")
    out = " ".join(name.split())
    if not 1 <= len(out) <= 80:
        raise DexraflowError("DX602", "A name has 1 to 80 characters", reason="not_readable")
    return out


def add(p: Any) -> None:
    """The endpoints of this module. `p` is `api.Parts`."""
    from .api import Body, Desk, not_there
    app, settings, auth = p.app, p.settings, p.auth
    Viewer, Admin = Annotated[Desk, Depends(p.needs(VIEWER))], Annotated[Desk, Depends(p.needs(ADMIN))]

    class NewProject(Body):
        name: str = Field(max_length=400)
        invite: str = Field("", max_length=200)

    class NewKey(Body):
        name: str = Field(max_length=400)
        roles: list[Literal["viewer", "operator", "events"]] = Field(min_length=1, max_length=3)
        days: int = Field(90, ge=1, le=366)

    def person(request: Request) -> Login:      # before the body is looked at, like every other login
        return auth.same(request, auth.somebody(request))

    @app.post("/v1/projects", status_code=201, tags=["setup"])
    def project_new(who: Annotated[Login, Depends(person)], what: NewProject) -> dict:
        """A project of one's own, for somebody who has none. Whoever makes one can look, plan and set up. Approving stays with people whom the operator of the server adds."""
        name = clean(what.name)
        c = open_to(settings.dsn)
        try:
            with c, c.cursor() as q:
                q.execute(f"select tenant, person from {_name(settings.schema)}.project_new(%s, %s, %s, %s, %s)", (who.issuer, who.subject, who.label, name, fingerprint(what.invite.strip())))
                tenant, person = q.fetchone()
        except psycopg2.Error as e:
            raise refusal(e) from e
        finally:
            c.close()
        return {"customer": tenant, "name": name, "person": f"p{person}"}

    @app.get("/v1/project", tags=["setup"])
    def project(desk: Viewer) -> dict:
        """`approvers`: how many people can approve here. Without one, plans wait until they end. `writes`: false while this server does not write to any service yet. Then nothing can be approved or applied."""
        name, paused, four_eyes = desk.store._rows("select name, paused, four_eyes from tenants")[0]
        about = dict(desk.store._rows("select key, value from dexraflow_meta where key in ('environment', 'server')"))
        approvers = desk.store._rows("select count(*) from people where off_at is null and signing_key <> '' and ? = any(roles)", (APPROVER,))[0][0]
        return {"customer": desk.caller.tenant, "name": name, "paused": paused, "four_eyes": four_eyes, "environment": about["environment"], "server": about["server"], "approvers": approvers, "writes": settings.writes()}

    # ------------------------------------------------------------ API keys
    @app.get("/v1/keys", tags=["setup"])
    def keys(desk: Admin) -> dict:
        """Those that work first, then the newest 200. The key itself is never shown again."""
        rows = desk.store._rows("select id, name, roles, person, created_at, expires_at, off_at from api_keys order by off_at is null and expires_at > clock_timestamp() desc, id desc limit 200")
        return {"keys": [{"id": n, "name": name, "roles": roles, "person": f"p{person}", "created_at": made.isoformat(), "expires_at": ends.isoformat(), "off_at": off.isoformat() if off else None} for n, name, roles, person, made, ends, off in rows]}

    @app.post("/v1/keys", status_code=201, tags=["setup"])
    def key_new(desk: Admin, what: NewKey) -> dict:
        """An API key for a program. It belongs to whoever makes it, can do no more than they can, and is shown this once."""
        name, roles, who = clean(what.name), sorted(set(what.roles)), desk.caller

        def put(run: Any) -> tuple:
            n = run("select key_new(?, ?, ?, ?)", (who.person, name, roles, what.days)).fetchone()[0]
            key, stored = new_key(who.tenant, n)
            if not run("select key_seal(?, ?)", (n, stored)).fetchone()[0]:
                raise DexraflowError("DX502", "The key could not be stored", fix="Try again.")
            run("insert into audit_log (who, what, about) values (?, 'key_new', ?)", (who.label, f"key {n}: {name}"))
            return n, key, run("select expires_at from api_keys where id = ?", (n,)).fetchone()[0]
        try:
            n, key, ends = desk.store._together(put)
        except psycopg2.errors.RaiseException as e:
            raise refusal(e) from e
        return {"id": n, "key": key, "name": name, "roles": roles, "person": f"p{who.person}", "expires_at": ends.isoformat()}

    @app.delete("/v1/keys/{number}", tags=["setup"])
    def key_off(desk: Admin, number: Number) -> dict:
        """At once, and for good. Noted outside of the database first, so that a backup that is put back does not switch it on again."""
        found = desk.store._rows("select off_at from api_keys where id = ?", (number,))
        if not found:
            raise not_there()
        if not found[0][0]:
            settings.journal.add("key_off", desk.caller.tenant, key=number, by=desk.caller.label)

            def off(run: Any) -> None:
                run("select key_off(?)", (number,))
                run("insert into audit_log (who, what, about) values (?, 'key_off', ?)", (desk.caller.label, f"key {number}"))
            desk.store._together(off)
        return {"id": number, "off": True}

    # ------------------------------------------------------------ who is in it, and what they did
    @app.get("/v1/people", tags=["setup"])
    def people(desk: Viewer) -> dict:
        """`signing_key` says whether one is registered. Without it somebody with the role of an approver cannot approve."""
        rows = desk.store._rows("select id, name, roles, signing_key <> '', off_at from people order by id")
        return {"people": [{"id": f"p{n}", "name": name, "roles": sorted(roles), "signing_key": key, "off_at": off.isoformat() if off else None} for n, name, roles, key, off in rows]}

    @app.get("/v1/audit", tags=["setup"])
    def audit(desk: Admin, before: Number | None = None, limit: Annotated[int, Field(ge=1, le=500)] = 100) -> dict:
        """Who set up, changed or switched off what, the newest first. `next` is the value of `before` for the page after this one."""
        # Counted anew for this customer: the table's own number is counted over all, and would tell how much the others do.
        rows = desk.store._rows("select n, at, who, what, about from (select row_number() over (order by id) as n, at, who, what, about from audit_log) x where n < ? order by n desc limit ?", (before or 2**62, limit + 1))
        return {"events": [{"id": n, "at": at.isoformat(), "who": who, "what": what, "about": about} for n, at, who, what, about in rows[:limit]], "next": rows[limit - 1][0] if len(rows) > limit else None}

    @app.get("/v1/targets", tags=["setup"])
    def targets(desk: Viewer) -> dict:
        """The accounts, campaigns and channels that Dexraflow may write to. Only whoever runs the server changes this list. While it is empty, every write is refused."""
        return {"targets": [{"service": service, "target": target} for service, target in desk.store._rows("select service, target from allowed_targets order by 1, 2")]}
