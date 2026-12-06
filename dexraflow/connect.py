"""`dexraflow connect hubspot` and `dexraflow init`: the guided setup.

`connect hubspot` explains what Dexraflow reads and why, asks for the key when it is not set
yet (hidden as you type, saved only in .env), checks it with HubSpot, and lets you pick the
forms your demo requests come from, so the first `dexraflow check` has something to check.

Detection needs read scopes only. Writes stay off: neither command sets ALLOWED_WRITE_PORTALS
or turns a rule on. Without a terminal to ask in, they say what to set instead of asking.
"""
from __future__ import annotations

import getpass
import os
import sys
from pathlib import Path
from typing import Any, Callable

from . import ui

Ask = Callable[[str], str]
Out = Callable[[str], None]

# (scope, needed for detection, why, what it reads)
PERMISSIONS = (
    ("crm.objects.contacts.read", True, "find the contact for each request, its owner, and logged calls and meetings",
     "contacts' email, name, create date and owner; the dates of logged calls and meetings"),
    ("crm.objects.owners.read", False, "show reps by name and pass over deactivated ones",
     "owners' names, ids and whether they are active (never their emails)"),
    ("forms", False, "read your demo form fills, and list forms so you can pick them",
     "form names, and the fields and time of each submission to the forms you pick"),
    ("sales-email-read", False, "count a logged email as a reply; without it an email reply looks like no reply",
     "the dates of emails logged on a contact, not their text"),
    ("crm.objects.deals.read", False, "show which lost requests later became a deal, in `dexraflow audit`",
     "deals linked to those contacts: stage and dates"),
)
WRITE_SCOPE = "crm.objects.contacts.write"
NEED_TERMINAL = ("No terminal to ask in. Set HUBSPOT_ACCESS_TOKEN and HUBSPOT_PORTAL_ID in .env or in the environment, "
                 "list your demo form ids under hubspot_form_ids in rules.yaml, then run `dexraflow doctor`.")


def interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def explain(out: Out = print) -> None:
    out(ui.heading("Connect HubSpot"))
    out("Dexraflow reads HubSpot to find demo requests that got stuck. Finding them needs read access only.")
    out("")
    out("Create a HubSpot service key or private app (Settings, Integrations) with these scopes:")
    for scope, needed, why, _ in PERMISSIONS:
        out(f"  {scope:<28} {'needed' if needed else 'optional'}: to {why}")
    out(f"  {WRITE_SCOPE:<28} not needed now: only when you later let Dexraflow fix things itself")
    out("")
    out("What happens to your data:")
    out("  - The key is saved in .env in this folder, readable by your user only. It is never printed or logged.")
    out("  - Results are kept in dexraflow.db in this folder. Nothing is sent anywhere except to HubSpot and,")
    out("    if you set one, your Slack webhook. No telemetry.")
    out("  - Nothing in HubSpot is changed: every rule is off and ALLOWED_WRITE_PORTALS stays empty.")
    out("")


def update_env(path: Path, values: dict[str, str]) -> None:
    """Set `values` in .env, keeping every other line. The file is readable by its owner only."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    keep = [ln for ln in lines if ln.split("=", 1)[0].strip() not in values]
    keep += [f"{k}={v}" for k, v in values.items() if v]
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(keep) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def ask_key(ask: Ask, secret: Ask, out: Out, env_path: Path) -> bool:
    """Ask for the key and the account id, and save them in .env. False when the user stopped."""
    from .setup_wizard import Cancelled, _ask, _portal, _token
    try:
        token = _ask("HubSpot access token (hidden as you type): ", secret, _token, out)
        portal = _ask("HubSpot account (portal) id, digits only: ", ask, _portal, out)
    except Cancelled:
        out("Stopped. Nothing was written.")
        return False
    update_env(env_path, {"HUBSPOT_ACCESS_TOKEN": token, "HUBSPOT_PORTAL_ID": portal})
    os.environ["HUBSPOT_ACCESS_TOKEN"], os.environ["HUBSPOT_PORTAL_ID"] = token, portal
    out(ui.verdict(f"Saved the key and account id in {env_path.resolve()} (not shown).", ui.GOOD))
    return True


def choose_forms(forms: list[dict], current: list[str], ask: Ask, out: Out) -> list[str] | None:
    """Number the forms and ask which are demo requests. None when nothing was chosen."""
    out("Which forms are demo requests? These are your HubSpot forms:")
    for i, f in enumerate(forms, 1):
        mark = " (already listed)" if f["id"] in current else ""
        out(f"  {i:>3}. {f['name']}{mark}")
    for _ in range(3):
        try:
            answer = ask("Their numbers, separated by commas (Enter to keep things as they are): ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if not answer:
            return None
        try:
            picked = [forms[int(x) - 1]["id"] for x in answer.replace(" ", "").split(",") if x]
            if picked and all(int(x) >= 1 for x in answer.replace(" ", "").split(",") if x):
                return list(dict.fromkeys(picked))
        except (ValueError, IndexError):
            pass
        out(f"Use numbers from 1 to {len(forms)}, for example 1,3.")
    return None


def pick_forms(crm: Any, path: Path, ask: Ask = input, out: Out = print) -> bool:
    """List the account's forms, let the user pick the demo forms, and write hubspot_form_ids
    after showing the change and asking. True when written."""
    import yaml
    from . import rulesfile
    from .config import init_rules
    from .util import read_text
    try:
        forms = crm.list_forms()
    except Exception as e:      # most often the key lacks the `forms` scope
        status = getattr(e, "status", None)
        out(ui.paint("Your forms could not be listed" + (" (the key lacks the scope `forms`)" if status == 403 else "")
                     + ". List the form ids under hubspot_form_ids in rules.yaml yourself.", ui.WARN))
        return False
    if not forms:
        out("This HubSpot account has no forms. Send your demo requests to the inbound webhook instead "
            "(`python -m dexraflow.webhook`, see docs/connectors/webhook.md).")
        return False
    current: list[str] = []
    if path.exists():
        current = [str(x) for x in (yaml.safe_load(read_text(path)) or {}).get("hubspot_form_ids") or []]
    ids = choose_forms(forms, current, ask, out)
    if not ids or ids == current:
        out("hubspot_form_ids was left as it is.")
        return False
    if not path.exists():
        init_rules(path.parent)
        out(f"Created {path.name} with the default rules: every action is off.")
    old = read_text(path)
    change = [{"path": "hubspot_form_ids", "to": ids}]
    new = rulesfile.render(old, rulesfile.with_from(rulesfile.normalise(yaml.safe_load(old) or {}), change))
    out(rulesfile.diff(old, new, path.name))
    if ask(f"Write this change to {path.name}? [y/N] ").strip().lower() not in ("y", "yes"):
        out("Nothing was written.")
        return False
    names = ", ".join(f["name"] for f in forms if f["id"] in ids)
    entry = rulesfile.apply(path, change, by="connect", summary=f"demo requests come from: {names}")
    out(ui.verdict(f"Saved: demo requests come from {names}. (change {entry['id']}; `dexraflow suggest undo` puts it back)",
                   ui.GOOD))
    return True


def connect_hubspot(*, ask: Ask = input, secret: Ask = getpass.getpass, out: Out = print,
                    env_path: Path = Path(".env"), crm_factory: Callable[[], Any] | None = None,
                    can_ask: bool | None = None, http: Any = None) -> int:
    """The guided HubSpot setup. Returns 0 when HubSpot is connected and checked."""
    from . import doctor
    from .config import rules_path
    can_ask = interactive() if can_ask is None else can_ask
    explain(out)
    have = all(os.environ.get(k, "").strip() for k in ("HUBSPOT_ACCESS_TOKEN", "HUBSPOT_PORTAL_ID"))
    if have:
        out("Using the HubSpot key and account id already set (in .env or the environment; not shown).")
    elif not can_ask:
        out(NEED_TERMINAL)
        return 1
    elif not ask_key(ask, secret, out, env_path):
        return 1
    out("")
    out("Checking the key with HubSpot (read-only)...")
    facts = doctor.examine(http=http, ai_probe=None)
    for line in facts.lines:
        if line.name.startswith("HubSpot") or line.status == doctor.FAIL:
            for text in line.render():
                out(text)
    if not facts.key_ok:
        out(ui.verdict("HubSpot is not connected yet. Fix the lines above and run `dexraflow connect hubspot` again.", ui.BAD))
        return 1
    out(ui.verdict("HubSpot is connected.", ui.GOOD))
    out("")
    if can_ask:
        from .crm import get_crm
        crm = (crm_factory or (lambda: get_crm("hubspot")))()
        pick_forms(crm, rules_path(), ask=ask, out=out)
        out("")
    out(ui.next_line("dexraflow check", "find stuck demo requests now; read-only"))
    return 0


def init(*, ask: Ask = input, secret: Ask = getpass.getpass, out: Out = print, env_path: Path = Path(".env"),
         can_ask: bool | None = None, connect: Callable[..., int] | None = None) -> int:
    """`dexraflow init`: the rules file (every action off), then the HubSpot connection."""
    from .config import init_rules, rules_path
    path = rules_path()
    if path.exists():
        out(f"{path} is already here; it was left as it is.")
    else:
        init_rules(path.parent)
        out(ui.verdict(f"Wrote {path.name}: every action is off, so Dexraflow only reports until you turn one on.", ui.GOOD))
    out("")
    return (connect or connect_hubspot)(ask=ask, secret=secret, out=out, env_path=env_path, can_ask=can_ask)
