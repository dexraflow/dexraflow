"""An approver's side of a server: log in, look at the whole plan, and sign it on this computer.

The code that is signed is worked out here, from what is shown here. What the server says the code is does not matter.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

from . import approval, ui
from .client import Dexraflow
from .errors import DexraflowError, hide
from .recovery import ledger as L
from .recovery.cli import batch_proposal, proposal
from .recovery.model import digest
from .recovery.service import text
from .util import utcnow

Out, Ask = Callable[[str], None], Callable[[str], str]


def _file() -> Path:
    return Path(os.environ.get("DEXRAFLOW_LOGIN_FILE") or Path.home() / ".config" / "dexraflow" / "login.json")


def _save(what: dict) -> None:
    file = _file()
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    new = file.with_suffix(".new")
    new.unlink(missing_ok=True)
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        json.dump(what, f)
    os.replace(new, file)


def saved() -> dict[str, Any]:
    try:
        found = json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        found = {}
    if not found.get("token") or found.get("until", 0) < time.time() + 5:
        raise DexraflowError("DX102", "You are not logged in, or the login is over", fix="Run: dexraflow login --server https://...")
    hide(found["token"])
    return found


def _secure(url: str) -> str:
    p = urlsplit(url)
    if p.scheme != "https" and not (p.scheme == "http" and p.hostname in ("localhost", "127.0.0.1", "::1")):
        raise DexraflowError("DX102", "A login needs an https:// address")
    return url


def login(server: str, out: Out = print, session: Any = None, sleep: Callable[[float], None] = time.sleep) -> int:
    """The login service shows a page in the browser, there the person confirms a short code (RFC 8628). Dexraflow never sees a password."""
    s = session or requests.Session()
    server = _secure(server.rstrip("/"))

    def ask(method: str, url: str, **kw: Any) -> dict:
        try:
            r = s.request(method, _secure(url), timeout=20, allow_redirects=False, **kw)
            said = r.json()
        except (requests.RequestException, ValueError) as e:
            raise DexraflowError("DX501", f"{urlsplit(url).hostname} did not answer as expected ({type(e).__name__})", fix="Try again.") from e
        return said if isinstance(said, dict) else {}
    where = ask("GET", f"{server}/v1/login")
    if not where.get("issuer") or not where.get("client_id"):
        raise DexraflowError("DX102", "This server has no login service", fix="Ask whoever runs it.")
    service = ask("GET", f"{where['issuer'].rstrip('/')}/.well-known/openid-configuration")
    if service.get("issuer") != where["issuer"] or not service.get("device_authorization_endpoint"):
        raise DexraflowError("DX102", "The login service cannot be used from a terminal")
    begun = ask("POST", service["device_authorization_endpoint"], data={"client_id": where["client_id"], "scope": "openid", "audience": where["audience"]})
    if not begun.get("device_code"):
        raise DexraflowError("DX102", "The login service did not start a login")
    out(f"Open {text(begun['verification_uri'], 200)} and enter this code: {text(begun['user_code'], 40)}")
    pause, end = max(1, int(begun.get("interval", 5))), time.monotonic() + min(int(begun.get("expires_in", 600)), 1800)
    while time.monotonic() < end:
        sleep(pause)
        said = ask("POST", service["token_endpoint"], data={"grant_type": "urn:ietf:params:oauth:grant-type:device_code", "device_code": begun["device_code"], "client_id": where["client_id"]})
        if said.get("error") == "slow_down":
            pause += 5
        elif said.get("error") == "authorization_pending":
            continue
        elif said.get("access_token"):
            token = hide(said["access_token"])
            who = Dexraflow(server, token=token, session=session).me()
            _save({"server": server, "token": token, "until": int(time.time() + int(said.get("expires_in", 600)))})
            out(f"Logged in as {text(who['name'])}, with the roles {', '.join(who['roles']) or 'none'}.")
            return 0
        else:
            break
    raise DexraflowError("DX102", "The login was not confirmed", fix="Run it again.")


def logout(out: Out = print) -> int:
    _file().unlink(missing_ok=True)
    out("Logged out on this computer.")
    return 0


def _signing_key(given: str) -> Path:
    if given:
        return Path(given).expanduser()
    for name in ("id_ed25519", "id_ed25519_sk", "id_ecdsa"):
        if (found := Path.home() / ".ssh" / name).exists():
            return found
    raise DexraflowError("DX102", "No SSH key was found to sign with", fix="Name it: --signing-key ~/.ssh/id_ed25519")


def _shown(p: dict) -> dict:
    """A plan as the server sent it, with the code worked out here."""
    return {"id": int(p["id"][3:]), "status": p["status"], "digest": digest(p["body"]), "body": p["body"], "result": p["why"], "approval": p["approval"], "created_at": p["created_at"]}


def approve(target: str, key: str = "", minutes: int = 30, out: Out = print, ask: Ask = input, client: Dexraflow | None = None, now: Callable[[], datetime] = utcnow) -> int:
    if ask is input and not sys.stdin.isatty():
        raise DexraflowError("DX303", "An approval needs a person who has seen the plan", "This is not an interactive terminal.")
    if not client:
        found = saved()
        client = Dexraflow(found["server"], token=found["token"])
    me, target = client.me(), target.strip().upper()
    if target.startswith("RB-"):
        b = client.recovery.batch(target).raw
        plans, n = [_shown(p) for p in b["plans"]], int(target[3:])
        if b["id"] != target or sorted(p["id"] for p in plans) != sorted(b["batch"]["plans"]):
            raise DexraflowError("DX601", "The server sent another batch than the one that was asked for")
        waiting = [p for p in plans if p["status"] == L.WAITING]
        code = digest([n, [[p["id"], p["digest"]] for p in waiting]])
        out("\n".join(batch_proposal({**b["batch"], "id": n, "created_at": b["created_at"]}, plans, code)))
        expiry = min((p["body"]["approval_expiry_minutes"] for p in waiting), default=0)
    else:
        p = client.recovery.get(target).raw
        one = _shown(p)
        if p["id"] != target:
            raise DexraflowError("DX601", "The server sent another plan than the one that was asked for")
        waiting, code = [one] if one["status"] == L.WAITING else [], one["digest"]
        out("\n".join(proposal(one)))
        expiry = one["body"]["approval_expiry_minutes"]
    if not waiting:
        raise DexraflowError("DX303", f"Nothing of {target} waits for a decision", reason="not_waiting")
    if any(p["body"].get("purged") for p in waiting):      # it would be signed without being shown
        raise DexraflowError("DX601", "The server sent a plan that waits, and whose values are missing")
    minutes = max(1, min(minutes, expiry))
    out("")
    if ask(f"Approve exactly this, as {text(me['name'])}, for {minutes} minutes? Type {target} to approve, anything else to stop: ").strip().upper() != target:
        out("Not approved. Nothing changed.")
        return 1
    signed = approval.statement(int(me["customer"]), target, code, str(me["person"]), now(), minutes)
    client.recovery.approve(target, signed, approval.sign(signed, _signing_key(key)))
    out(ui.verdict(f"{target} is approved by {text(me['name'])} for {minutes} minutes.", ui.GOOD))
    out("Nothing has been written yet. An operator starts it, and the server's worker checks your signature again before each write.")
    return 0
