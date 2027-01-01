"""What a person looks at before they decide, and nothing that changes anything."""
# Without postponed annotations: FastAPI has to read those that name something inside of `add`.
import json
from typing import Annotated, Any, Literal

from fastapi import Depends
from pydantic import Field

from ..errors import DexraflowError, mask
from ..recovery import ledger as L
from ..recovery import policy as policies
from .auth import ADMIN, VIEWER
from .jobs import FAILED, FINISHED, PAUSED, QUEUED, RUNNING, STOPPED

Before = Annotated[int | None, Field(ge=1, lt=2**62)]
Limit = Annotated[int, Field(ge=1, le=200)]
OF_ONE_LOOK = ("leads", "confirmed")            # of a job's answer: hundreds of rows, and a lead's values. Whoever wants them asks for that one job


def add(p: Any) -> None:
    """The endpoints of this module. `p` is `api.Parts`."""
    from .api import POLICY, NewPolicy, not_there, target_of
    from .views import ends_at
    Viewer = Annotated[Any, Depends(p.needs(VIEWER))]
    Admin = Annotated[Any, Depends(p.needs(ADMIN))]

    @p.app.get("/v1/recovery/batches", tags=["recovery"])
    def batches(desk: Viewer, waiting: bool = False, before: Before = None, limit: Limit = 50) -> dict:
        """The newest batches, or with `waiting` those of which a plan can still be approved. `counts` is what was found when they were planned, `progress` how their plans stand now,
        `waiting` how many of them can be approved: none when the `mode` of their policy is `read_only`. `next` is the value of `before` for the page after this one."""
        rows, more = [], False
        for b in desk.engine.ledger.batches():
            if before is not None and b["id"] >= before:
                continue
            plans = [(i, status, ends_at(desk.engine, status, made, json.loads(approval) if approval else None)) for i, status, made, approval in desk.store._rows("select id, status, created_at, approval from recovery_plans where id = any(?) order by id", (b["plans"],))]
            mode = desk.engine.ledger.plan(b["plans"][0])["body"]["policy"].get("mode") if b["plans"] else None        # they were made together, with one policy
            open_ones = [end["expires_at"] for _, status, end in plans if status == L.WAITING and not end["expired"] and mode in (None, "approval_required")]
            if waiting and not open_ones:
                continue
            if more := len(rows) == limit:
                break
            progress: dict[str, int] = {}
            for _, status, end in plans:        # one that nobody approved within a day, or applied in time, is over, though the ledger notes that only when somebody tries
                status = L.EXPIRED if end["expired"] else status
                progress[status] = progress.get(status, 0) + 1
            rows.append({"id": f"RB-{b['id']}", "created_at": b["created_at"], "execution": b["execution"], "policy": b["policy"], "workflow": b["name"] or b["workflow"], "leads": b["leads"], "counts": b["counts"],
                         "progress": progress, "mode": mode, "waiting": len(open_ones), "expires_at": min(open_ones, default=None)})
        return {"batches": rows, "next": int(rows[-1]["id"][3:]) if more else None}

    @p.app.get("/v1/jobs", tags=["jobs"])
    def jobs(desk: Viewer, status: Literal[QUEUED, RUNNING, PAUSED, FINISHED, FAILED, STOPPED] | None = None, kind: Annotated[str | None, Field(pattern="^[a-z_]{1,30}$")] = None,      # type: ignore[valid-type]
             target: str | None = None, before: Before = None, limit: Limit = 50) -> dict:
        """The newest jobs, so that one is found again whose number is lost: with `target` those of a plan or batch. Without how each lead stands, and without what a look found: ask for the one job.
        `next` is the value of `before` for the page after this one."""
        if target is not None:
            p.there(desk, target_of(target))
        rows = desk.jobs.listed(status, kind, target, before, limit + 1)
        views = [p.job_view(desk, j, leads=False) for j in rows[:limit]]
        return {"jobs": [{**v, "result": v["result"] and {k: x for k, x in v["result"].items() if k not in OF_ONE_LOOK}} for v in views], "next": rows[limit - 1]["id"] if len(rows) > limit else None}

    @p.app.get("/v1/policies/{name}", tags=["setup"])
    def policy(desk: Viewer, name: str) -> dict:
        """The text as it is stored, its versions, and how many plans of it are open."""
        found = desk.store.policy(name)
        if not found:
            raise not_there()
        return {**{k: found[k] for k in ("name", "version", "digest", "enabled")}, "text": found["body"], "versions": [{**v, "at": v["at"].isoformat()} for v in desk.store.policy_versions(name)],
                "open_plans": len(p.open_plans(desk, name))}

    @p.app.post("/v1/policies/check", tags=["setup"])
    def check(desk: Admin, what: NewPolicy) -> dict:
        """What is wrong with this text, and how many open plans it would close if it were stored. Stores nothing. It costs as much as storing: the text is read all the same."""
        if len(what.text.encode()) > POLICY:
            raise DexraflowError("DX602", f"A policy has at most {POLICY // 1024} KB", reason="too_large")
        if p.settings.too_many(desk.caller.tenant, len(what.text) / 1000):
            raise DexraflowError("DX401", "Too many policies were sent to Dexraflow", fix="Wait a minute.", reason="too_many_requests")
        try:
            new = policies.parse(what.text, "")
        except policies.PolicyError as e:
            return {"ok": False, "name": "", "problems": [{"line": x.line, "field": x.field, "message": mask(x.message)[:300]} for x in getattr(e, "problems", [])[:50]], "open_plans": 0}
        desk.store.stored_already(new.name, what.text, desk.caller.label, what.instead_of)         # so it is said before anybody is asked whether to store it
        before = desk.store.policy(new.name)
        return {"ok": True, "name": new.name, "problems": [], "open_plans": len(p.open_plans(desk, new.name)) if before and before["digest"] != new.digest else 0}
