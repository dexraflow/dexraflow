"""`dexraflow doctor`: check the setup before anything runs.

It checks, in order: the Python version, the rules file, each setting, the HubSpot key, each
HubSpot scope the switched-on features need, Slack, storage, the AI key, and the clock and
time zone. Every line says pass, warn or fail; a warn or a fail adds the cause and the fix.

It is read-only. It creates, changes and sends nothing:
  * HubSpot: it asks which scopes the key has and which account it belongs to.
  * Slack: it only checks that Slack's server answers from this machine. The webhook is not
    used, so nothing is posted. `--send-test` posts one test message, and only then. With a bot
    token it asks who the bot is, and reads one message of each channel it may post to.
  * Storage: it takes the database's write lock and lets go again, without writing.
  * AI: it asks the provider for its list of models, which costs nothing.

`dexraflow run` calls the same checks at the start and stops on a fail, with the same lines.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests

from . import http as transport
from . import ui
from .config import (CREATE_RULES, RULES_DEFAULTS, allowed_write_accounts, check_rules, db_path, load_rules, no_rules,
                     rules_path, settings_in_file)
from .errors import CATALOG, TROUBLESHOOTING, mask

PASS, WARN, FAIL = "pass", "warn", "fail"
HUBSPOT_API = "https://api.hubapi.com"
SCOPE_CONTACTS_READ, SCOPE_OWNERS_READ = "crm.objects.contacts.read", "crm.objects.owners.read"
SCOPE_FORMS, SCOPE_EMAILS, SCOPE_WRITE = "forms", "sales-email-read", "crm.objects.contacts.write"
GUIDED_SETUP = ("Run `dexraflow connect hubspot` for the guided setup, or set HUBSPOT_ACCESS_TOKEN and "
                "HUBSPOT_PORTAL_ID in .env or the environment. To try Dexraflow without an account, run `dexraflow demo`.")
TEST_MESSAGE = "Dexraflow test message. If you can read this, Slack is connected. Nothing else was sent."
CLOCK_TOLERANCE = 300        # seconds the machine's clock may differ from HubSpot's


@dataclass
class Line:
    status: str
    name: str
    text: str
    cause: str = ""
    fix: str = ""
    code: str | None = None

    def render(self, shown: set[str] | None = None) -> list[str]:
        """The line and, for a warning or failure, its cause, fix and link. A fix already in
        `shown` (printed under "Worth following up") is not printed again."""
        word = ui.status(f"{self.status.upper():4}", {PASS: ui.GOOD, WARN: ui.WARN, FAIL: ui.BAD}[self.status])
        out = [f"{word}  {self.name}: {self.text}" + (f" [{self.code}]" if self.code and self.status != PASS else "")]
        if self.status != PASS:
            if self.cause:
                out.append(f"      Cause: {self.cause}")
            if self.fix:
                out.append("      Fix: see \"Worth following up\" above." if shown is not None and self.fix in shown
                           else f"      Fix: {self.fix}")
            if self.code:
                out.append(f"      More: {TROUBLESHOOTING}#{self.code.lower()}")
        return [mask(x) for x in out]


@dataclass
class Facts:
    """What the checks learned, for the list of limits printed before a run."""
    crm: str = "hubspot"
    rules: dict | None = None
    key_ok: bool | None = None           # None: not checked
    scopes: set[str] | None = None       # None: HubSpot did not say
    portal: str = ""
    writes_allowed: bool = False
    slack: bool = False
    lines: list[Line] = field(default_factory=list)

    @property
    def failed(self) -> list[Line]:
        return [x for x in self.lines if x.status == FAIL]

    def actions_on(self) -> list[str]:
        return sorted(a for a, m in ((self.rules or {}).get("actions") or {}).items() if m != "off")


def _line(facts: Facts, status: str, name: str, text: str, code: str | None = None, cause: str = "", fix: str = "") -> None:
    if code and status != PASS:
        cause, fix = cause or CATALOG[code][2], fix or CATALOG[code][3]
    facts.lines.append(Line(status, name, text, cause, fix, code))


# ---------------------------------------------------------------- the checks, in order
TESTED_PYTHON = (
    (3, 10),
    (3, 11),
    (3, 12),
    (3, 13),
)  # the versions CI runs the tests on (.github/workflows/ci.yml)


def check_python(f: Facts, version: tuple = tuple(sys.version_info[:3])) -> None:
    v = ".".join(str(x) for x in version)
    tested = f"{TESTED_PYTHON[0][0]}.{TESTED_PYTHON[0][1]} to {TESTED_PYTHON[-1][0]}.{TESTED_PYTHON[-1][1]}"
    if tuple(version[:2]) in TESTED_PYTHON:
        _line(f, PASS, "Python", f"version {v} is supported (Dexraflow is tested on {tested}).")
    elif tuple(version[:2]) > TESTED_PYTHON[-1]:
        _line(f, WARN, "Python", f"version {v} is newer than the versions Dexraflow is tested on ({tested}). It may work.",
              cause="The tests only run on the versions listed.", fix=f"If something fails, use Python {tested.split(' to ')[-1]}.")
    else:
        _line(f, FAIL, "Python", f"version {v} is too old; Dexraflow is tested on {tested}.", "DX105")


def check_rules_file(f: Facts) -> None:
    path = rules_path()
    if not path.exists():
        _line(f, WARN, "Rules file", no_rules(path).split(". ")[0] + ". The built-in defaults are used, so every action is off.",
              cause="No rules file is in this folder, and DEXRAFLOW_RULES does not point to one.",
              fix=CREATE_RULES)
        f.rules = load_rules(path)
        return
    found = check_rules(path)
    for p in found[:10]:
        _line(f, FAIL, "Rules file", p.text(str(path)) + ".", "DX101")
    if not found:
        f.rules = load_rules(path)
        on = f.actions_on()
        _line(f, PASS, "Rules file", f"{path} is valid. " + (f"Switched on: {', '.join(on)}." if on else "Every action is off, so a run only reports."))


def check_settings(f: Facts) -> None:
    f.crm = os.environ.get("DEXRAFLOW_CRM") or "hubspot"
    from .crm import connectors
    known = connectors()
    if f.crm not in known:
        _line(f, FAIL, "Setting DEXRAFLOW_CRM", f"'{f.crm}' is not a CRM connector. Available: {', '.join(sorted(known))}.", "DX103")
        return
    if f.crm == "hubspot":
        nothing = not any(os.environ.get(n) for n in ("HUBSPOT_ACCESS_TOKEN", "HUBSPOT_PORTAL_ID"))
        for name in ("HUBSPOT_ACCESS_TOKEN", "HUBSPOT_PORTAL_ID"):
            if os.environ.get(name):
                _line(f, PASS, f"Setting {name}", "is set.")
            else:                                   # nothing set up yet: the guided setup is the easiest way
                _line(f, FAIL, f"Setting {name}", "is not set.", "DX102", fix=GUIDED_SETUP if nothing else "")
        f.portal = (os.environ.get("HUBSPOT_PORTAL_ID") or "").strip()
        if f.portal and not f.portal.isdigit():
            _line(f, FAIL, "Setting HUBSPOT_PORTAL_ID", "is not a number.", "DX102",
                  cause="A HubSpot account id is digits only.", fix="Copy the account id from HubSpot (the number in the address bar after /contacts/).")
    else:
        try:
            crm = known[f.crm].from_env()
            f.portal = str(getattr(crm, "account_id", "") or "")
            _line(f, PASS, f"Settings for {f.crm}", "are complete.")
        except Exception as e:
            _line(f, FAIL, f"Settings for {f.crm}", f"are not complete: {mask(str(e))}", "DX102")
    allowed = allowed_write_accounts()
    f.writes_allowed = bool(f.portal) and f.portal in allowed
    on = f.actions_on()
    if f.writes_allowed:
        _line(f, PASS, "Setting ALLOWED_WRITE_PORTALS", "lists this account, so Dexraflow may change it when a rule is on.")
    elif on:
        _line(f, WARN, "Setting ALLOWED_WRITE_PORTALS", f"does not list this account, but these rules are on: {', '.join(on)}.", "DX302",
              cause="The write guard refuses every change to an account that is not listed.",
              fix="Add the account id to ALLOWED_WRITE_PORTALS in .env when you want Dexraflow to act.")
    else:
        _line(f, PASS, "Setting ALLOWED_WRITE_PORTALS", "does not list this account, so Dexraflow cannot change the CRM. That is the safe start.")
    url = os.environ.get("SLACK_WEBHOOK_URL") or ""
    f.slack = bool(url)
    chosen = os.environ.get("DEXRAFLOW_NOTIFIER")
    if chosen and chosen != "slack":
        _chosen_notifier(f, chosen)
    elif not url:
        _line(f, WARN, "Setting SLACK_WEBHOOK_URL", "is not set, so messages are printed in the terminal instead of Slack.",
              cause="No Slack incoming webhook is in .env.", fix="Create an incoming webhook in Slack and add SLACK_WEBHOOK_URL to .env. This is optional.")
    elif not url.startswith("https://"):
        _line(f, FAIL, "Setting SLACK_WEBHOOK_URL", "does not start with https://.", "DX102",
              cause="The value is not a full web address.", fix="Copy the whole webhook address from Slack into .env.")
    else:
        _line(f, PASS, "Setting SLACK_WEBHOOK_URL", "is set.")


def _chosen_notifier(f: Facts, name: str) -> None:
    from . import notify
    found = notify.available()
    if name not in found:
        _line(f, FAIL, "Setting DEXRAFLOW_NOTIFIER", f"names no notifier: {name}.", "DX103",
              fix=f"Use one of: {', '.join(sorted(found))}.")
    elif not found[name]().ready():
        _line(f, FAIL, "Setting DEXRAFLOW_NOTIFIER", f"is {name}, which is not set up, so no message is sent.", "DX102",
              cause="One of its settings is missing or not valid.", fix=f"Check in .env: {', '.join(found[name].env_vars)}.")
    else:
        _line(f, PASS, "Setting DEXRAFLOW_NOTIFIER", f"is {name}, and its settings are filled in. No message was sent to try them.")


def _hubspot(http: Any, method: str, path: str, **kw: Any) -> Any:
    return transport.send(lambda: http.request(method, HUBSPOT_API + path, timeout=15, **kw), attempts=2)


def check_hubspot_key(f: Facts, http: Any) -> str | None:
    """Returns HubSpot's clock (the Date header) when an answer came back."""
    token = os.environ.get("HUBSPOT_ACCESS_TOKEN") or ""
    if f.crm != "hubspot":
        return None
    if not token:
        _line(f, WARN, "HubSpot key", "was not checked, because no key is set.", cause="HUBSPOT_ACCESS_TOKEN is missing.",
              fix="Set it in .env and run `dexraflow doctor` again.")
        return None
    try:
        r = _hubspot(http, "POST", "/oauth/v2/private-apps/get/access-token-info", json={"tokenKey": token})
        info = r.json() if r.status_code == 200 else {}
        hub = str(info.get("hubId") or "")
        if r.status_code == 200 and isinstance(info.get("scopes"), list):
            f.scopes = {str(s) for s in info["scopes"]}
        if r.status_code != 200 or not hub:      # a key this call does not cover: ask who it belongs to instead
            r = _hubspot(http, "GET", "/account-info/v3/details", headers={"Authorization": f"Bearer {token}"})
            if r.status_code == 200:
                hub = str((r.json() or {}).get("portalId") or "")
    except (transport.Unreachable, requests.RequestException) as e:
        _line(f, FAIL, "HubSpot key", f"could not be checked: HubSpot did not answer ({getattr(e, 'reason', type(e).__name__)}).", "DX501")
        return None
    except ValueError:
        _line(f, FAIL, "HubSpot key", "could not be checked: HubSpot's answer was not readable.", "DX601")
        return None
    date = (getattr(r, "headers", None) or {}).get("Date")
    if r.status_code == 401:
        try:
            category = str((r.json() or {}).get("category") or "")
        except ValueError:
            category = ""
        f.key_ok = False
        _line(f, FAIL, "HubSpot key", "HubSpot rejected the access token" + (" because it has expired." if "EXPIRED" in category.upper() else "."), "DX201")
    elif r.status_code == 429:
        _line(f, WARN, "HubSpot key", "could not be checked now: HubSpot is limiting requests.", "DX401")
    elif r.status_code != 200:
        _line(f, FAIL, "HubSpot key", f"could not be checked: HubSpot answered HTTP {r.status_code}.", "DX501" if r.status_code >= 500 else "DX601")
    elif hub and f.portal and hub != f.portal:
        f.key_ok = False
        _line(f, FAIL, "HubSpot key", f"works, but it belongs to account {hub}, not to the account in HUBSPOT_PORTAL_ID.", "DX202")
    else:
        f.key_ok = True
        _line(f, PASS, "HubSpot key", "is valid and belongs to the account in HUBSPOT_PORTAL_ID.")
    return date


SALESFORCE_KEY_FIX = ("Get a new token (with the Salesforce CLI: `sf org auth show-access-token`), put it in "
                      "SALESFORCE_ACCESS_TOKEN in .env, then run `dexraflow doctor`.")


def check_salesforce_key(f: Facts, http: Any) -> str | None:
    """Ask Salesforce which org the token belongs to (one read-only query). Returns Salesforce's
    clock (the Date header) when an answer came back."""
    if f.crm != "salesforce":
        return None
    token = os.environ.get("SALESFORCE_ACCESS_TOKEN") or ""
    instance = (os.environ.get("SALESFORCE_INSTANCE_URL") or "").rstrip("/")
    if not token or not instance.startswith("https://"):
        return None                             # the settings check already says what is missing
    from .crm.salesforce import API_VERSION
    version = (os.environ.get("SALESFORCE_API_VERSION") or API_VERSION).lstrip("v")
    url = f"{instance}/services/data/v{version}/query"
    try:
        r = transport.send(lambda: http.request("GET", url, params={"q": "SELECT Id FROM Organization LIMIT 1"},
                                                headers={"Authorization": f"Bearer {token}"}, timeout=15), attempts=2)
        rows = ((r.json() or {}).get("records") or []) if r.status_code == 200 else []
    except (transport.Unreachable, requests.RequestException) as e:
        _line(f, FAIL, "Salesforce key", f"could not be checked: Salesforce did not answer ({getattr(e, 'reason', type(e).__name__)}).", "DX501")
        return None
    except ValueError:
        _line(f, FAIL, "Salesforce key", "could not be checked: Salesforce's answer was not readable.", "DX601")
        return None
    date = (getattr(r, "headers", None) or {}).get("Date")
    org = str((rows[0] or {}).get("Id") or "") if rows else ""
    if r.status_code == 401:
        f.key_ok = False
        _line(f, FAIL, "Salesforce key", "Salesforce rejected the access token.", "DX201",
              cause="The token was mistyped or has expired: Salesforce session tokens last a few hours.", fix=SALESFORCE_KEY_FIX)
    elif r.status_code == 429:
        _line(f, WARN, "Salesforce key", "could not be checked now: Salesforce is limiting requests.", "DX401")
    elif r.status_code != 200:
        _line(f, FAIL, "Salesforce key", f"could not be checked: Salesforce answered HTTP {r.status_code}.", "DX501" if r.status_code >= 500 else "DX601")
    elif org and f.portal and org[:15] != f.portal[:15]:     # 15- and 18-character forms of one id
        f.key_ok = False
        _line(f, FAIL, "Salesforce key", "works, but it belongs to another org than the one in SALESFORCE_ORG_ID.", "DX202",
              cause="SALESFORCE_ORG_ID in .env is not the org the token was issued for.",
              fix="Set SALESFORCE_ORG_ID to the org id in Setup, Company Information, or use that org's token.")
    else:
        f.key_ok = True
        _line(f, PASS, "Salesforce key", "is valid and belongs to the org in SALESFORCE_ORG_ID.")
    return date


def needed_scopes(f: Facts) -> list[tuple[str, str, bool]]:
    """[(scope, what it is for, required to run at all)] for the features switched on."""
    rules = f.rules or {}
    out = [(SCOPE_CONTACTS_READ, "read contacts, calls and meetings", True),
           (SCOPE_OWNERS_READ, "read the names of your reps", False)]
    if "hubspot_forms" in (rules.get("sources") or []) and rules.get("hubspot_form_ids"):
        out.append((SCOPE_FORMS, "read form fills", False))
    out.append((SCOPE_EMAILS, "read logged emails", False))
    if f.actions_on():
        out.append((SCOPE_WRITE, f"carry out the rules that are on ({', '.join(f.actions_on())})", False))
    return out


def check_scopes(f: Facts) -> None:
    if f.crm != "hubspot" or not f.key_ok:
        return
    if f.scopes is None:
        _line(f, WARN, "HubSpot scopes", "could not be listed for this kind of key, so they were not checked.",
              cause="HubSpot only reports the scopes of a private app token.",
              fix="Compare the key's scopes in HubSpot with the table in the README. A missing one shows up as a blocked action.")
        return
    for scope, what, required in needed_scopes(f):
        if scope in f.scopes:
            _line(f, PASS, f"HubSpot scope {scope}", f"is granted ({what}).")
        elif scope == SCOPE_EMAILS:
            _line(f, WARN, f"HubSpot scope {scope}", "is not granted, so logged emails cannot be read.", "DX301",
                  cause="This optional scope was left out when the key was created.",
                  fix="Add it to the app in HubSpot. Without it, a reply sent by email can look like no reply.")
        else:
            _line(f, FAIL if required else WARN, f"HubSpot scope {scope}", f"is not granted. It is needed to {what}.", "DX301")


def check_slack(f: Facts, http: Any, send_test: bool) -> None:
    url = os.environ.get("SLACK_WEBHOOK_URL") or ""
    if not url.startswith("https://"):
        return
    host = urlsplit(url).netloc
    try:
        if send_test:
            r = http.request("POST", url, json={"text": TEST_MESSAGE}, timeout=15)
        else:
            r = http.request("HEAD", f"https://{host}/", timeout=10)      # the server only: the webhook is not used
    except requests.RequestException as e:
        _line(f, FAIL, "Slack", f"could not be reached from this machine ({type(e).__name__}).", "DX501")
        return
    if not send_test:
        _line(f, PASS, "Slack", f"{host} answers from this machine. The webhook itself was not used; "
                                f"`dexraflow doctor --send-test` posts one test message to prove it.")
    elif r.status_code < 300:
        _line(f, PASS, "Slack", "took the test message. Look for it in the channel.")
    elif r.status_code in (403, 404, 410):
        _line(f, FAIL, "Slack", f"rejected the webhook (HTTP {r.status_code}).", "DX203")
    elif r.status_code == 429:
        _line(f, WARN, "Slack", "is limiting messages to this webhook right now.", "DX401")
    else:
        _line(f, FAIL, "Slack", f"did not take the test message (HTTP {r.status_code}).", "DX501" if r.status_code >= 500 else "DX203")


def check_slack_bot(f: Facts, http: Any) -> None:
    """The bot that `dexraflow recovery` uses. Only reads, and only warns: nothing else needs it."""
    from .config import allowed_write_channels
    from .recovery.destinations import DestinationError
    from .recovery.slack import SlackChannels
    token, channels = os.environ.get("SLACK_BOT_TOKEN") or "", sorted(allowed_write_channels())
    if not token.strip():
        if channels:
            _line(f, WARN, "Slack bot", "is not set up: ALLOWED_WRITE_CHANNELS is filled in, but SLACK_BOT_TOKEN is not.", "DX102")
        return
    bot = SlackChannels(token, session=http)
    try:
        bot.check_account()
    except DestinationError as e:
        _line(f, WARN, "Slack bot", f"could not be checked: {e}.", e.code)
        return
    if bot.scopes is not None and "chat:write" not in bot.scopes:
        _line(f, WARN, "Slack bot", "lacks the scope chat:write, so it cannot post.", "DX304")
    else:
        _line(f, PASS, "Slack bot", "has a valid token.")
    if not channels:
        _line(f, PASS, "Setting ALLOWED_WRITE_CHANNELS", "is empty, so a recovery cannot post to Slack. That is the safe start.")
    for i, channel in enumerate(channels, 1):
        try:
            bot.can_read(channel)
            _line(f, PASS, f"Slack channel {i} of {len(channels)}", "can be read, and a recovery may post there. Nothing was posted.")
        except DestinationError as e:
            _line(f, WARN, f"Slack channel {i} of {len(channels)}", f"cannot be read: {e}.", e.code)


def check_lemlist(f: Facts, http: Any) -> None:
    """The key that `dexraflow recovery` uses. Only reads, and only warns: nothing else needs it."""
    from .config import allowed_write_campaigns
    from .recovery.destinations import DestinationError
    from .recovery.lemlist import LemlistCampaigns
    from .recovery.reconcile import GOES_ON
    key, campaigns = os.environ.get("LEMLIST_API_KEY") or "", sorted(allowed_write_campaigns())
    if not key.strip():
        if campaigns:
            _line(f, WARN, "lemlist", "is not set up: ALLOWED_WRITE_CAMPAIGNS is filled in, but LEMLIST_API_KEY is not.", "DX102")
        return
    lemlist = LemlistCampaigns(key, session=http)
    try:
        lemlist.check_account()
    except DestinationError as e:
        _line(f, WARN, "lemlist", f"could not be checked: {e}.", e.code)
        return
    _line(f, PASS, "lemlist", "has a valid API key.")
    if not campaigns:
        _line(f, PASS, "Setting ALLOWED_WRITE_CAMPAIGNS", "is empty, so a recovery cannot add a lead in lemlist. That is the safe start.")
    for i, campaign in enumerate(campaigns, 1):
        what = f"lemlist campaign {i} of {len(campaigns)}"
        try:
            now = lemlist.campaign(campaign)
        except DestinationError as e:
            _line(f, WARN, what, f"cannot be read: {e}.", e.code)
            continue
        if now.status not in GOES_ON:
            _line(f, WARN, what, f"can be read, but its status is {now.status[:20]}, so a recovery adds nobody there.", "DX602")
            continue
        only = f" when their email status is {' or '.join(now.only)}" if now.only else ""
        starts = {True: f"It launches new leads by itself{only}", False: "New leads wait there for a review", None: "lemlist did not say whether new leads launch by themselves"}[now.launches]
        _line(f, PASS, what, f"can be read (status {now.status[:20]}), and a recovery may add a lead there. {starts}. Nothing was added.")


def check_storage(f: Facts) -> None:
    path = db_path()
    if str(path) == ":memory:":
        _line(f, PASS, "Storage", "is in memory only.")
        return
    if not path.exists():
        folder = path.resolve().parent
        if folder.is_dir() and os.access(folder, os.W_OK):
            _line(f, PASS, "Storage", f"{path} does not exist yet. It is created on the first run; its folder can be written to.")
        else:
            _line(f, FAIL, "Storage", f"{path} does not exist and its folder cannot be written to.", "DX502")
        return
    try:
        c = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=3)
        try:
            c.execute("select count(*) from sqlite_master").fetchone()        # reading works
            c.execute("begin immediate")                                      # so does taking the write lock
            c.execute("rollback")                                             # nothing was written
        finally:
            c.close()
    except sqlite3.Error as e:
        _line(f, FAIL, "Storage", f"{path} cannot be read and written ({e}).", "DX502")
        return
    if os.path.exists(str(path) + ".lock"):
        _line(f, WARN, "Storage", f"{path} can be read and written, but a run lock is present.", "DX503")
    else:
        _line(f, PASS, "Storage", f"{path} can be read and written.")


def probe_ai(key: str) -> None:
    """Ask the AI provider for its model list: free, and it proves the key. Raises on failure."""
    import anthropic
    anthropic.Anthropic(api_key=key, timeout=15.0, max_retries=0).models.list(limit=1)


def check_ai(f: Facts, probe: Callable[[str], None] | None) -> None:
    key = os.environ.get("ANTHROPIC_API_KEY") or ""
    try:
        import anthropic  # noqa: F401
        installed = True
    except ImportError:
        installed = False
    if not key and not installed:
        _line(f, PASS, "AI key", "is not set up. It is only needed for `dexraflow ask`; everything else works without it.")
    elif not key:
        _line(f, WARN, "AI key", "is not set, so `dexraflow ask` will not work.", "DX204")
    elif not installed:
        _line(f, WARN, "AI key", "is set, but the AI package is not installed, so `dexraflow ask` will not work.",
              cause="Dexraflow was installed without its optional AI part.", fix='Run: pip install "dexraflow[ai]"')
    elif probe is None:
        _line(f, PASS, "AI key", "is set. It was not checked with the provider.")
    else:
        try:
            probe(key)
            _line(f, PASS, "AI key", "is valid.")
        except Exception as e:
            name = type(e).__name__
            if "Authentication" in name or "PermissionDenied" in name:
                _line(f, FAIL, "AI key", "was rejected by the AI provider.", "DX205")
            elif "RateLimit" in name:
                _line(f, WARN, "AI key", "could not be checked now: the AI provider is limiting requests.", "DX401")
            else:
                _line(f, WARN, "AI key", f"could not be checked: the AI provider did not answer ({name}).", "DX501")


def check_clock(f: Facts, server_date: str | None, now: datetime | None = None) -> None:
    crm = "Salesforce" if f.crm == "salesforce" else "HubSpot" if f.crm == "hubspot" else "the CRM"
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%d %H:%M UTC")
    try:
        server = parsedate_to_datetime(server_date) if server_date else None
        server = server if server is None or server.tzinfo else server.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        server = None
    if server is None:
        _line(f, PASS, "Clock", f"this machine says {stamp}. It could not be compared with {crm}'s clock.")
    elif abs((now - server).total_seconds()) > CLOCK_TOLERANCE:
        minutes = int(abs((now - server).total_seconds()) // 60)
        _line(f, WARN, "Clock", f"this machine says {stamp}, which is {minutes} minutes away from {crm}'s clock.",
              cause="The machine's clock is not set automatically.",
              fix="Turn on automatic date and time. With a wrong clock, leads look stuck too early or too late.")
    else:
        _line(f, PASS, "Clock", f"this machine says {stamp}, in step with {crm}'s clock.")
    name = str((f.rules or {}).get("timezone") or RULES_DEFAULTS["timezone"])
    try:
        local = now.astimezone(ZoneInfo(name))
    except Exception:
        _line(f, FAIL, "Time zone", f"'{name}' in the rules file is not a time zone.", "DX104")
        return
    machine = time.strftime("%Z") or "unknown"
    where = f"where it is now {local.strftime('%A %H:%M')}. This machine is on {machine}."
    if "timezone" not in settings_in_file():
        _line(f, WARN, "Time zone", f"`timezone` is not set in the rules file, so {name} is assumed: weekends and business hours "
                                    f"are judged in {name}, {where}", "DX104",
              cause="The rules file has no `timezone` line, or there is no rules file.",
              fix="Add a line such as `timezone: Europe/Berlin` to rules.yaml, with your team's zone by its IANA name. "
                  "Waiting times never depend on it; only weekend and after-hours routing does.")
    else:
        _line(f, PASS, "Time zone", f"weekends and business hours are judged in {name}, {where}")


def _hubspot_owners(http: Any) -> list:
    """Active, then deactivated owners: id, name and active only (no email is kept)."""
    from .owners import parse_hubspot
    token = os.environ.get("HUBSPOT_ACCESS_TOKEN") or ""
    out: list = []
    for archived in (False, True):
        after = None
        while True:
            params: dict[str, Any] = {"limit": 100, "archived": "true" if archived else "false"}
            if after:
                params["after"] = after
            r = _hubspot(http, "GET", "/crm/v3/owners", params=params, headers={"Authorization": f"Bearer {token}"})
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            j = r.json() or {}
            out += [o for o in parse_hubspot(j.get("results", []), active=not archived) if o.id not in {x.id for x in out}]
            after = (j.get("paging") or {}).get("next", {}).get("after")
            if not after:
                break
    return out


def check_rotation(f: Facts, http: Any, network: bool) -> None:
    """Who gets new demo requests: warn when assign_owner is on with nobody to assign, and when
    every rep in the rotation is deactivated or no longer in HubSpot."""
    rules = f.rules or {}
    mode = (rules.get("actions") or {}).get("assign_owner", "off")
    rotation = [str(x) for x in rules.get("rotation_owner_ids") or []]
    pick = "Run `dexraflow owners pick` to choose who gets new demo requests."
    if not rotation:
        if mode in ("suggest", "auto"):
            fallback = rules.get("fallback_owner_id")
            _line(f, WARN, "Rotation", f"rotation_owner_ids is empty while assign_owner is {mode}, so "
                  + (f"every new request goes to fallback_owner_id ({fallback})." if fallback else "no owner can be assigned."),
                  cause="No reps are listed under rotation_owner_ids in rules.yaml.", fix=pick)
        return
    if not network or f.crm != "hubspot" or not f.key_ok or (f.scopes is not None and SCOPE_OWNERS_READ not in f.scopes):
        return                                   # the owners cannot be read here; the scope check says why
    try:
        owners = _hubspot_owners(http)
    except Exception:                            # noqa: BLE001  (a doctor check never stops the others)
        _line(f, WARN, "Rotation", "the owners list could not be read, so the reps in rotation_owner_ids were not checked.")
        return
    status = {o.id: o.active for o in owners}
    gone = [o for o in rotation if not status.get(o)]
    said = ", ".join(f"{o} ({'deactivated' if o in status else 'not in HubSpot'})" for o in gone)
    if gone and len(gone) == len(rotation):
        _line(f, WARN, "Rotation", f"every rep in rotation_owner_ids is deactivated or no longer in HubSpot: {said}. "
              "New requests get no owner from the rotation.", cause="The reps were removed or deactivated in HubSpot.", fix=pick)
    elif gone:
        _line(f, WARN, "Rotation", f"{said} {'is' if len(gone) == 1 else 'are'} passed over: deactivated or no longer in "
              "HubSpot.", cause="The reps were removed or deactivated in HubSpot.", fix=pick)
    else:
        _line(f, PASS, "Rotation", f"{ui.plural(len(rotation), 'rep')} {'takes' if len(rotation) == 1 else 'take'} new demo requests in turn.")


def check_slack_mentions(f: Facts) -> None:
    """With Slack set up, say which reps in the rotation Slack cannot tag (no slack_user_ids
    entry). Only ever a warning: their messages still go out, with the name instead."""
    rules = f.rules or {}
    rotation = [str(x) for x in rules.get("rotation_owner_ids") or []]
    if not os.environ.get("SLACK_WEBHOOK_URL") or not rotation:
        return
    mapped = rules.get("slack_user_ids") or {}
    missing = [o for o in rotation if o not in mapped]
    if not missing:
        _line(f, PASS, "Slack mentions", f"every rep in rotation_owner_ids is tagged in Slack messages about them.")
        return
    _line(f, WARN, "Slack mentions", f"{ui.plural(len(missing), 'rep')} in rotation_owner_ids "
          f"{'has' if len(missing) == 1 else 'have'} no Slack user id ({', '.join(missing)}), so messages about "
          f"{'that rep' if len(missing) == 1 else 'them'} use the name without tagging.",
          cause="slack_user_ids in rules.yaml has no entry for them.",
          fix='Run `dexraflow owners pick` and add their Slack user ids, or add lines such as  "101": U0123ABCD  '
              "under slack_user_ids in rules.yaml (in Slack: the person's profile, More, Copy member ID).")


# ---------------------------------------------------------------- running them
def examine(*, http: Any = None, send_test: bool = False, ai_probe: Callable[[str], None] | None = probe_ai,
            network: bool = True) -> Facts:
    """Run every check and return what was learned. `http` is anything with `.request(method, url, **kw)`."""
    f, http = Facts(), http or transport.own_session()
    check_python(f)
    check_rules_file(f)
    check_settings(f)
    date = (check_hubspot_key(f, http) or check_salesforce_key(f, http)) if network else None
    check_scopes(f)
    if network:
        check_slack(f, http, send_test)
        check_slack_bot(f, http)
        check_lemlist(f, http)
    check_storage(f)
    check_ai(f, ai_probe if network else None)
    check_clock(f, date)
    check_rotation(f, http, network)
    check_slack_mentions(f)
    return f


def limits(f: Facts) -> list[str]:
    """What will be skipped or held back in a run, and why. Plain sentences, known before the run."""
    from . import checks as checks_pkg
    from .capabilities import IN_WORDS
    from .crm import connectors
    out: list[str] = []
    rules = f.rules or {}
    modes = rules.get("actions") or {}
    crm_cls = connectors().get(f.crm)
    blocked_by_guard = bool(f.actions_on()) and not f.writes_allowed
    no_write_scope = f.scopes is not None and SCOPE_WRITE not in f.scopes
    for check in checks_pkg.all_checks():
        if modes.get(check.action, "off") == "off":
            continue
        what = check.action.replace("_", " ")
        missing = crm_cls.missing(*check.requires) if crm_cls else []
        if missing:
            out.append(f"The rule `{check.action}` is on, but it is skipped: the {f.crm} connector cannot "
                       f"{' or '.join(IN_WORDS.get(m, m) for m in missing)}.")
        elif f.crm == "hubspot" and no_write_scope:
            out.append(f"The rule `{check.action}` is on, but every {what} will be blocked: the key lacks the scope {SCOPE_WRITE}.")
        elif blocked_by_guard:
            out.append(f"The rule `{check.action}` is on, but every {what} will be refused: this account is not in ALLOWED_WRITE_PORTALS.")
    sources = [str(s) for s in rules.get("sources") or []]
    if "hubspot_forms" in sources:
        if f.crm != "hubspot":
            out.append(f"HubSpot form fills are not read: the connected CRM is {f.crm}.")
        elif not rules.get("hubspot_form_ids"):
            out.append("No HubSpot form fills are read: `hubspot_form_ids` in rules.yaml is empty.")
        elif f.scopes is not None and SCOPE_FORMS not in f.scopes:
            out.append(f"HubSpot form fills cannot be read: the key lacks the scope {SCOPE_FORMS}.")
    if f.crm == "hubspot" and f.scopes is not None and SCOPE_EMAILS not in f.scopes:
        out.append(f"Logged emails cannot be read (the key lacks {SCOPE_EMAILS}), so a reply sent by email may look like no reply.")
    from . import promises, sources as sources_pkg
    found = sources_pkg.available()
    out += promises.coverage([crm_cls, *(found[s] for s in sources if s in found)])     # never a failure, only not checked
    if not f.slack and not os.environ.get("DEXRAFLOW_NOTIFIER"):
        out.append("Messages are printed in the terminal, not sent to Slack: SLACK_WEBHOOK_URL is not set.")
    return out


def render(f: Facts, only_failures: bool = False, shown: set[str] | None = None) -> list[str]:
    out: list[str] = []
    for line in f.lines:
        if not only_failures or line.status == FAIL:
            out += line.render(shown)
    return out


def follow_up(f: Facts) -> list[str]:
    """One line per fix: the warnings and failures that share a fix are named together, so
    each fix is printed once."""
    groups: dict[str, list[Line]] = {}
    for x in f.lines:
        if x.status != PASS:
            groups.setdefault(x.fix or x.text, []).append(x)
    out = []
    for fix, lines in groups.items():
        status = FAIL if any(x.status == FAIL for x in lines) else WARN
        out.append(f"  {status.upper():4}  {', '.join(x.name for x in lines)}: {fix}")
    return out


def summary(f: Facts) -> str:
    n = {s: sum(1 for x in f.lines if x.status == s) for s in (PASS, WARN, FAIL)}
    return f"{n[PASS]} passed, {ui.plural(n[WARN], 'warning')}, {n[FAIL]} failed."


def verdict(f: Facts) -> tuple[str, str]:
    failed, warned = len(f.failed), sum(1 for x in f.lines if x.status == WARN)
    if failed:
        return f"Not ready: {ui.plural(failed, 'check')} failed.", ui.BAD
    if warned:
        return f"Ready, with {ui.plural(warned, 'warning')} worth a look.", ui.WARN
    return "Ready: every check passed.", ui.GOOD


def run(*, send_test: bool = False, http: Any = None, ai_probe: Callable[[str], None] | None = probe_ai,
        out: Callable[[str], None] = print) -> int:
    f = examine(http=http, send_test=send_test, ai_probe=ai_probe)
    text, tone = verdict(f)
    summary_lines = [f"  {summary(f)}"]
    if f.failed:
        summary_lines.append("  Fix the lines marked FAIL, then run `dexraflow doctor` again. "
                             "To try Dexraflow without an account, run `dexraflow demo`.")
    follow = follow_up(f)
    details = render(f, shown={x.fix for x in f.lines if x.status != PASS and x.fix})
    found = limits(f)
    if found and not f.failed:
        details += ["", "With this setup, a run will work with these limits:"] + [f"  - {t}" for t in found]
    if any(x.fix == GUIDED_SETUP for x in f.failed):
        command, why = "dexraflow connect hubspot", "the guided setup connects HubSpot"
    elif f.failed:
        command, why = "dexraflow doctor", "again, after fixing the lines marked FAIL"
    else:
        command, why = "dexraflow check", "find stuck demo requests now; read-only"
    for line in ui.result(text, tone, summary_lines, summary_title="Setup check", follow=("Worth following up", follow),
                          details=details, next_command=command, next_why=why):
        out(line)
    return 1 if f.failed else 0
