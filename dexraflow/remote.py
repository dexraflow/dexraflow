"""An approver's side of a server: log in, look at the whole plan, and sign it on this computer.

The code that is signed is worked out here, from what is shown here. What the server says the code is does not matter.
"""
from __future__ import annotations

import json
import os
import re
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
from .http import own_session
from .recovery import ledger as L
from .recovery.cli import STANDS_AT, batch_proposal, proposal
from .recovery.model import digest
from .recovery.service import batch_id, plan_id, text
from .util import spelled, utcnow

MOST_OTHERS, MOST_IN_A_LINE, MOST_IN_ALL = 50, 20_000, 600_000      # rows, characters
Out, Ask = Callable[[str], None], Callable[[str], str]


def _file() -> Path:
    return Path(os.environ.get("DEXRAFLOW_LOGIN_FILE") or Path.home() / ".config" / "dexraflow" / "login.json")


def _save(what: dict, name: str = "") -> None:
    file = _file().with_name(name) if name else _file()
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


KNOWN = "servers.json"                  # next to the login. A logout leaves it: otherwise that would be all it takes to be sent to another server


def _same_server(address: str, who: dict) -> None:
    """An approval is signed for exactly one server: its number and environment are remembered at the first login. An address behind which
    another one answers all at once is a mistake, or somebody in between."""
    mine, file = [str(who.get("server", "")), str(who.get("environment", ""))], _file().with_name(KNOWN)
    if not approval.SERVER.fullmatch(mine[0]) or mine[1] not in approval.ENVIRONMENTS:
        raise DexraflowError("DX601", "The server does not say which one it is", fix="Ask whoever runs it for a newer version.")
    try:
        known = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
        before = known.get(address, mine)
    except (OSError, ValueError, AttributeError) as e:
        raise DexraflowError("DX102", f"{file} cannot be read", "It says which servers you logged in to.", "Look at it, or remove it and log in again.") from e
    if before != mine:
        raise DexraflowError("DX601", f"Another server answers at {urlsplit(address).hostname} than at your first login", "Nothing was signed.",
                             fix=f"Ask whoever runs it whether that is right. If it is, remove {file} and log in again.", reason="other_server")
    if address not in known:
        _save({**known, address: mine}, KNOWN)


def login(server: str, out: Out = print, session: Any = None, sleep: Callable[[float], None] = time.sleep) -> int:
    """The login service shows a page in the browser, there the person confirms a short code (RFC 8628). Dexraflow never sees a password."""
    s = session or own_session()
    server = _secure(server.rstrip("/"))

    def ask(method: str, url: str, **kw: Any) -> dict:
        try:
            r = s.request(method, _secure(url), timeout=20, allow_redirects=False, **kw)
            said = r.json()
        except (requests.RequestException, ValueError) as e:
            raise DexraflowError("DX501", f"{urlsplit(url).hostname} did not answer as expected ({type(e).__name__})", fix="Try again.") from e
        return said if isinstance(said, dict) else {}
    where = ask("GET", f"{server}/v1/login")
    if where.get("reason") == "other_address":          # not followed by itself: a login goes only where the person said
        raise DexraflowError("DX102", "This address is for the browser, and not for the command line", fix=text(where.get("fix"), 300))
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
            _same_server(server, who)
            _save({"server": server, "token": token, "until": int(time.time() + int(said.get("expires_in", 600))), "customer": who["customer"], "person": who["person"]})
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
    for name in ("dexraflow_approver", "id_ed25519", "id_ed25519_sk", "id_ecdsa"):         # the first is the one that docs/recovery/onboarding.md makes, for this only
        if (found := Path.home() / ".ssh" / name).exists():
            return found
    raise DexraflowError("DX102", "No SSH key was found to sign with", fix="Name it: --signing-key ~/.ssh/dexraflow_approver")


def _said(x: Any, most: int = 200) -> Any:
    """What the server says and nobody signs: short, and with every character spelled out that a terminal would act on."""
    if isinstance(x, str):
        x = spelled(x[:most + 1])
        return x if len(x) <= most else x[:most] + "..."
    if isinstance(x, dict):
        return {_said(k): _said(v) for k, v in list(x.items())[:1000]}
    return [_said(v) for v in x[:1000]] if isinstance(x, list) else x


def _shown(p: dict) -> dict:
    """A plan as the server sent it, with the code worked out here. Only the body belongs to the code."""
    if p["status"] not in STANDS_AT:
        raise DexraflowError("DX601", "The server sent a plan in a state that is not known here", fix="Update Dexraflow.")
    return {"id": int(p["id"][3:]), "status": p["status"], "digest": digest(p["body"]), "body": p["body"], "result": _said(p["why"]), "approval": _said(p["approval"]), "created_at": _said(p["created_at"])}


def _head(sent: dict, plans: list[dict]) -> dict:
    """The head of a batch. It is not signed, so what it says about the workflow has to be what the plans say, which are."""
    for body in (p["body"] for p in plans if not p["body"].get("purged")):
        if [body["workflow"]["id"], body["workflow"]["name"], body["workflow"]["execution_id"], body["policy"]["name"]] != [sent[k] for k in ("workflow", "name", "execution", "policy")]:
            raise DexraflowError("DX601", "The head of this batch does not fit its plans", "The server sent another workflow, execution or policy than the plans name.")
    if not all(isinstance(n, int) for n in (sent["leads"], *sent["counts"].values())):
        raise DexraflowError("DX601", "The server sent a batch that cannot be read")
    return {**_said(sent), **{k: sent[k] for k in ("workflow", "name", "execution", "policy")}, "others": []}


def _on_screen(lines: list[str]) -> list[str]:
    """Exactly these lines, whatever is in them. Otherwise a server could clear the screen, or push a plan out of it, and have another
    one signed than the one that is seen."""
    out = [re.sub(" {41,}", lambda m: f"[{len(m[0])} spaces]", spelled(line)) for line in lines]
    if max(map(len, out), default=0) > MOST_IN_A_LINE or sum(map(len, out)) > MOST_IN_ALL:
        raise DexraflowError("DX601", "This is too long to be looked at and approved here", "One of the values is far longer than what a person can check.", "Approve the plans of this batch one by one, or make a new plan with fewer leads.")
    return out


def _signed(plans: list[dict]) -> list[str]:
    """Right before the question, so that nothing can stand between the two."""
    return ["", f"What you sign, and nothing else: {ui.plural(len(plans), 'plan')}"] + [
        f"  RP-{p['id']}  HubSpot contact {p['body']['record']['id']} in account {p['body']['record']['account']}: {', '.join(a['label'] for a in p['body']['actions'])}" for p in plans]


def _looked_at(client: Dexraflow, target: str) -> tuple[list[str], list[dict], str]:
    """What the person is shown, the plans that wait for a decision, and the code of exactly these, worked out here."""
    lines: list[str] = []
    with ui.no_colour():                        # every other command to the terminal in these lines is then not ours
        if (n := batch_id(target)) is not None:
            b = client.recovery.batch(target).raw
            plans = [_shown(p) for p in b["plans"]]
            if b["id"] != target or sorted(p["id"] for p in plans) != sorted(b["batch"]["plans"]):
                raise DexraflowError("DX601", "The server sent another batch than the one that was asked for")
            waiting = [p for p in plans if p["status"] == L.WAITING]
            code = digest([n, [[p["id"], p["digest"]] for p in waiting]])
            if others := b["batch"]["others"]:
                lines += ["The server also says this. It is not part of what you sign:", f"  {ui.plural(len(others), 'lead')} without a plan"]
                lines += [f"  lead {x.get('lead')}, contact {x.get('contact')}: {x.get('state')}. {x.get('why')}" for x in _said(others[:MOST_OTHERS])]
                lines += [f"  and {len(others) - MOST_OTHERS} more"] if len(others) > MOST_OTHERS else []
                lines.append("")
            lines += batch_proposal({**_head(b["batch"], plans), "id": n, "created_at": _said(b["created_at"])}, plans, code)
        else:
            p = client.recovery.get(f"RP-{plan_id(target)}").raw
            one = _shown(p)
            if p["id"] != target:
                raise DexraflowError("DX601", "The server sent another plan than the one that was asked for")
            waiting, code = [one] if one["status"] == L.WAITING else [], one["digest"]
            lines += proposal(one)
        if any(p["body"].get("purged") for p in waiting):      # it would be signed without being shown
            raise DexraflowError("DX601", "The server sent a plan that waits, and whose values are missing")
        lines = _on_screen(lines + (_signed(waiting) if waiting else []))
    return lines, waiting, code


def approve(target: str, key: str = "", minutes: int | None = None, out: Out = print, ask: Ask = input, client: Dexraflow | None = None, now: Callable[[], datetime] = utcnow) -> int:
    if ask is input and not sys.stdin.isatty():
        raise DexraflowError("DX303", "An approval needs a person who has seen the plan", "This is not an interactive terminal.")
    if not client:
        found = saved()
        client = Dexraflow(found["server"], token=found["token"])
        me = _said(client.me())
        if "customer" in found and [me.get("customer"), me.get("person")] != [found["customer"], found["person"]]:       # the same person can approve for two customers
            raise DexraflowError("DX601", "The server names another customer or approver than at your login", "Nothing was signed.", fix="Log in again. If it was not you who changed something, tell whoever runs the server.")
        _same_server(found["server"], me)
    else:
        me = _said(client.me())
    if me.get("writes") is False:               # an earlier server does not say it, and has no such lock
        raise DexraflowError("DX302", "This server does not write to any service yet, so there is nothing to approve", "Nothing was signed.",
                             "Look at the plan in the console. Whoever runs the server says when it may write.", reason="writes_off")
    target = target.strip().upper()
    try:
        customer, person, called, where = int(me["customer"]), text(me["person"]), str(me["name"]), (str(me["server"]), str(me["environment"]))
        lines, waiting, code = _looked_at(client, target)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError) as e:
        raise DexraflowError("DX601", f"The server sent something that cannot be read ({type(e).__name__})", fix="Update Dexraflow, or ask whoever runs the server.") from e
    out("\n".join(lines))
    if waiting:
        out(f"  for customer {customer}, as approver {person}")
        out(f"  at the {text(where[1])} server {text(where[0])}")
    if not waiting:
        raise DexraflowError("DX303", f"Nothing of {target} waits for a decision", reason="not_waiting")
    if any(p["body"]["policy"].get("mode", "approval_required") != "approval_required" for p in waiting):       # an older plan does not say it
        raise DexraflowError("DX303", f"{target} cannot be approved: its policy only looks (read_only)", "Nothing was signed.", fix="Have an admin set `mode: approval_required` in the policy. Then ask for a new plan.", reason="policy_read_only")
    file = _signing_key(key)
    named = spelled(str(file))                  # a file name can hold commands to the terminal, or bytes that are no text
    out(f"  with the key {named}")              # somebody can have several, and only one of them is registered at this server
    minutes = max(1, min([p["body"]["approval_expiry_minutes"] for p in waiting] + ([] if minutes is None else [minutes])))          # what the policy says, or less
    out("")
    if ask(f"Approve exactly this, as {called}, for {minutes} minutes? Type {target} to approve, anything else to stop: ").strip().upper() != target:
        out("Not approved. Nothing changed.")
        return 1
    signed = approval.statement(*where, customer, target, code, str(me["person"]), now(), minutes)
    try:
        answer = client.recovery.approve(target, signed, approval.sign(signed, file))
    except DexraflowError as e:
        if e.reason == "wrong_signature":
            e.fix = f"It was signed with {named}. Name another key with --signing-key FILE, or ask an admin which one is registered."
        raise
    refused = _said(answer.get("refused") or [])       # of a batch, one plan can be too old or changed, and the others not
    left = len(waiting) - len(refused)
    if refused:
        out(ui.verdict(f"{target}: {ui.plural(left, 'plan')} approved by {text(me['name'])}{f' for {minutes} minutes' if left else ''}.", ui.WARN))
        for x in refused:
            out(f"  RP-{x.get('plan')} was not approved: {x.get('why')}")
    else:
        out(ui.verdict(f"{target} is approved by {text(me['name'])} for {minutes} minutes.", ui.GOOD))
    if not left:
        return 1
    out("Nothing has been written yet. An operator starts it, and the server's worker checks your signature again before each write.")
    return 1 if refused else 0
