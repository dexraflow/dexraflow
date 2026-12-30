"""Errors a user can act on.

Every error shown to the user has a stable code, one of seven types, and three sentences:
what happened, the likely cause, and the next step. The code is also an anchor in
TROUBLESHOOTING.md. Nothing here ever prints a secret: `mask()` removes keys, tokens and
webhook addresses from any text before it reaches the screen or the log file.

An exception gets its code in one of two ways: it carries a `code` attribute (set where it
is raised), or `explain()` recognises its class.
"""
from __future__ import annotations

import os
import re
import traceback
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator

TROUBLESHOOTING = "https://github.com/dexraflow/dexraflow/blob/main/TROUBLESHOOTING.md"   # works without a clone

CONFIGURATION, CREDENTIALS, PERMISSIONS = "configuration", "credentials", "permissions"
RATE_LIMIT, UNAVAILABLE, BAD_DATA, INTERNAL = "rate limit", "service unavailable", "bad data", "internal"
TYPES = (CONFIGURATION, CREDENTIALS, PERMISSIONS, RATE_LIMIT, UNAVAILABLE, BAD_DATA, INTERNAL)

# code: (type, title, likely cause, next step)
CATALOG: dict[str, tuple[str, str, str, str]] = {
    "DX101": (CONFIGURATION, "The rules file is not valid",
              "A value in rules.yaml has a typing mistake, the wrong type, or wrong indentation.",
              "Open the file at the line named above, fix that field, and run `dexraflow doctor`."),
    "DX102": (CONFIGURATION, "A required setting is missing",
              "The .env file is missing, is in another folder, or does not have this line.",
              "Copy .env.example to .env, fill in the setting, and run `dexraflow doctor`. To try Dexraflow without an account, run `dexraflow demo`."),
    "DX103": (CONFIGURATION, "A connector or setting name is not known",
              "A name in .env or rules.yaml is misspelled, or that connector is not installed.",
              "Run `dexraflow connector list` to see the names you can use."),
    "DX104": (CONFIGURATION, "The time zone is not usable",
              "The `timezone` in rules.yaml is not a name from the IANA time zone list.",
              "Use a name such as Europe/Berlin or America/New_York."),
    "DX105": (CONFIGURATION, "This Python version is too old",
              "Dexraflow needs Python 3.10 or newer.",
              "Install Python 3.10 or newer, create a new virtual environment with it, and install Dexraflow again."),
    "DX106": (CONFIGURATION, "The recovery policy is not valid",
              "A field in the policy file is missing, misspelled, or not something a policy may do.",
              "Run `dexraflow recovery validate <file>`: it names the line and the field. docs/recovery/README.md has examples."),
    "DX201": (CREDENTIALS, "HubSpot rejected the access token",
              "The token was mistyped, rotated, deleted or has expired.",
              "Copy the current token from your HubSpot app into HUBSPOT_ACCESS_TOKEN in .env, then run `dexraflow doctor`."),
    "DX202": (CREDENTIALS, "The HubSpot token belongs to another account",
              "HUBSPOT_PORTAL_ID in .env is not the account the token was created in.",
              "Set HUBSPOT_PORTAL_ID to the account id shown in HubSpot, or use that account's token."),
    "DX203": (CREDENTIALS, "Slack rejected the webhook",
              "The incoming webhook was revoked, the app was removed, or the channel was deleted.",
              "Create a new incoming webhook in Slack and put its address in SLACK_WEBHOOK_URL in .env."),
    "DX204": (CREDENTIALS, "No AI key is set",
              "`dexraflow ask` needs ANTHROPIC_API_KEY and it is not in .env.",
              "Add ANTHROPIC_API_KEY to .env. Everything except `ask` works without it."),
    "DX205": (CREDENTIALS, "The AI provider rejected the key",
              "ANTHROPIC_API_KEY was mistyped or revoked.",
              "Create a new key with your AI provider and put it in .env."),
    "DX206": (CREDENTIALS, "n8n rejected the API key",
              "N8N_API_KEY was mistyped, expired or revoked, or it lacks the scopes to read executions.",
              "Create a key in n8n under Settings, n8n API, with execution:read and execution:list only, and put it in .env."),
    "DX207": (CREDENTIALS, "The mail server did not take the message",
              "The login, an address or the port is wrong, or the server offers no encrypted connection with a valid certificate.",
              "Check the EMAIL_ settings in .env against your mail provider's page. The port is usually 587 or 465."),
    "DX208": (CREDENTIALS, "Slack rejected the bot token",
              "SLACK_BOT_TOKEN was mistyped or revoked, or the app was removed from the workspace.",
              "Copy the Bot User OAuth Token from the app's OAuth & Permissions page into SLACK_BOT_TOKEN in .env, then run `dexraflow doctor`."),
    "DX209": (CREDENTIALS, "lemlist rejected the API key",
              "LEMLIST_API_KEY was mistyped or deleted, or its user left the lemlist team.",
              "Create a key in lemlist under Settings, Integrations, and put it in LEMLIST_API_KEY in .env, then run `dexraflow doctor`."),
    "DX301": (PERMISSIONS, "The HubSpot token lacks a scope",
              "The HubSpot app was created without a permission this feature needs.",
              "Add the scope named above to the app in HubSpot, then run `dexraflow doctor`."),
    "DX302": (PERMISSIONS, "The write guard refused a change",
              "The account id is not listed in ALLOWED_WRITE_PORTALS, the Slack channel is not in ALLOWED_WRITE_CHANNELS, or the lemlist campaign is not in ALLOWED_WRITE_CAMPAIGNS, so Dexraflow may not write there.",
              "Add the account id to ALLOWED_WRITE_PORTALS, the channel id to ALLOWED_WRITE_CHANNELS, or the campaign id to ALLOWED_WRITE_CAMPAIGNS, in .env once you want Dexraflow to act there."),
    "DX303": (PERMISSIONS, "A valid approval is needed",
              "The plan was not approved, its approval expired, or something it relies on changed since.",
              "Run `dexraflow recovery plan` again, review the proposal and approve it."),
    "DX304": (PERMISSIONS, "The Slack app may not read or post in the channel",
              "The app was not invited to the channel, the channel id is wrong, or the app lacks a scope.",
              "Invite the app to the channel, and give it chat:write and groups:history (channels:history for a public channel). Then run `dexraflow doctor`."),
    "DX305": (PERMISSIONS, "lemlist does not allow this",
              "The user the key belongs to is blocked or may not create contacts, or the lemlist plan does not include it.",
              "Ask an admin of the lemlist team to give that user the permission, or create the key as an admin. If the plan is the reason, the team needs one with API access."),
    "DX401": (RATE_LIMIT, "The service is limiting requests",
              "Too many requests were made in a short time, by Dexraflow or by other tools on the same account.",
              "Nothing is needed: the skipped items are picked up on the next run. If it happens every run, run less often or lower `lookback_days`."),
    "DX501": (UNAVAILABLE, "A service could not be reached",
              "The network is down, a proxy or firewall is in the way, or the service has an outage.",
              "Check the connection and the service's status page, then run again. Nothing was half-changed."),
    "DX502": (UNAVAILABLE, "Storage is not available",
              "The database file is missing, read-only, on a full disk, or held by another program.",
              "Check DEXRAFLOW_DB and that its folder can be written to."),
    "DX503": (UNAVAILABLE, "Another run is in progress",
              "A second `dexraflow run` started before the first one finished, or an earlier run was killed.",
              "Wait for the other run to finish. If none is running, delete the lock file named above."),
    "DX601": (BAD_DATA, "A service sent an answer Dexraflow could not use",
              "A record is missing a field, or the service changed the shape of its answer.",
              "The item was skipped and the rest continued. If it repeats, run `dexraflow report-bug` and open an issue."),
    "DX602": (BAD_DATA, "The request could not be carried out as asked",
              "The id or value given does not match anything Dexraflow knows.",
              "Check the id or value and try again."),
    "DX603": (BAD_DATA, "The evidence for a recovery is not available",
              "n8n deleted the execution, never saved its data, or redacted it.",
              "Turn on saving of failed executions in the workflow's settings. Check this record by hand: Dexraflow does not guess."),
    "DX901": (INTERNAL, "Dexraflow hit a problem of its own",
              "This is a bug in Dexraflow, not something you did.",
              "Run the command again with --debug, then run `dexraflow report-bug` and open an issue with both outputs."),
}

# -- masking -----------------------------------------------------------------------------
SECRET_ENV_WORDS = ("TOKEN", "SECRET", "KEY", "PASSWORD", "WEBHOOK_URL")
_PATTERNS = [
    (re.compile(r"(https://hooks\.slack\.com/(?:services|triggers|workflows)/)[^\s\"'<>]+"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    (re.compile(r"\bpat-[a-z0-9]{2,5}-[0-9a-fA-F-]{8,}"), "pat-***"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}"), "sk-ant-***"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{8,}"), "xox*-***"),
    (re.compile(r"(?i)((?:token|tokenkey|secret|api[_-]?key|password|authorization)[\"']?\s*[:=]\s*[\"']?)[^\s\"',}&]{6,}"), r"\1***"),
]
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-\u0080-\U0010ffff]{1,64}@[A-Za-z0-9.\-\u0080-\U0010ffff]+\.[A-Za-z\u0080-\U0010ffff]{2,24}")       # an address can have letters of any language
_URL = re.compile(r"(https?://[A-Za-z0-9.-]+(?::\d+)?)(/[^\s\"'<>)\]]*)?")
_HOST = re.compile(r"host='([A-Za-z0-9.-]+)'")
SERVICES = {"api.hubapi.com": "HubSpot", "hooks.slack.com": "Slack", "slack.com": "Slack", "api.lemlist.com": "lemlist", "api.anthropic.com": "the AI provider"}


_GIVEN: set[str] = set()          # keys that did not come from the environment
_OWN: ContextVar[set[str] | None] = ContextVar("dexraflow_own_secrets", default=None)      # those of one job, for as long as it runs


@contextmanager
def own_secrets() -> Iterator[None]:
    """Keys that are given inside belong to what runs inside. On a server, the key of one customer must not hide a value of another."""
    before = _OWN.set(set())
    try:
        yield
    finally:
        _OWN.reset(before)


MIN_KEY = 16                      # a shorter word could be part of an ordinary text. Every service's real keys are longer


def hide(key: str) -> str:
    """Remember a key that a connector was given, so that `mask()` removes it wherever it came from. Returns it."""
    own = _OWN.get()
    (_GIVEN if own is None else own).update(part for part in (key or "").split() if len(part) >= MIN_KEY)     # one pasted over two lines is shown line by line
    return key


def secret_values() -> list[str]:
    """The values of every environment variable whose name looks like a secret, and every key a connector was given."""
    found = [v for k, v in list(os.environ.items()) if len(v) >= 6 and any(w in k.upper() for w in SECRET_ENV_WORDS)]
    return sorted({*found, *_GIVEN, *(_OWN.get() or ())}, key=len, reverse=True)


def mask(text: object, emails: bool = False, paths: bool = False) -> str:
    """`text` with every key, token and webhook address replaced by ***.

    `emails` also removes email addresses. `paths` cuts every web address down to its
    server, so a record id inside a request address (/contacts/12345) cannot get through.
    The log file and the bug report use both.
    """
    out = str(text)
    for value in secret_values():
        out = out.replace(value, "***")
    for pattern, repl in _PATTERNS:
        out = pattern.sub(repl, out)
    if paths:
        out = _URL.sub(lambda m: m.group(1) + ("/..." if m.group(2) and m.group(2) != "/" else m.group(2) or ""), out)
    return _EMAIL.sub("<email>", out) if emails else out


def host_of(exc: BaseException) -> str:
    """The server an outside call was going to, from the exception, or "" when it does not say."""
    url = str(getattr(getattr(exc, "request", None), "url", "") or "")
    found = _URL.search(url) or _URL.search(str(exc))
    if found:
        return found.group(1).split("://", 1)[1].split(":")[0]
    named = _HOST.search(str(exc))
    return named.group(1) if named else ""


def could_not_reach(exc: BaseException) -> str:
    """One plain sentence for a call that got no answer. The library's own text is left out."""
    host = host_of(exc)
    who = f"{SERVICES[host]} at {host}" if host in SERVICES else f"the service at {host}" if host else "the service"
    names = {c.__name__ for c in type(exc).__mro__}
    why = " in time: no answer came back" if names & {"Timeout", "ReadTimeout", "ConnectTimeout", "TimeoutError"} else ""
    return f"Could not reach {who}{why}"


# -- explaining --------------------------------------------------------------------------
@dataclass
class Explained:
    code: str
    kind: str
    what: str
    cause: str
    fix: str

    @property
    def anchor(self) -> str:
        return f"{TROUBLESHOOTING}#{self.code.lower()}"

    def text(self) -> str:
        return (f"Error {self.code} ({self.kind}): {self.what}\n"
                f"  Likely cause: {self.cause}\n"
                f"  Next step: {self.fix}\n"
                f"  More: {self.anchor}")


class DexraflowError(RuntimeError):
    """An error with a code from the catalog. `cause` and `fix` replace the catalog's when given.
    `reason` tells a program apart what has the same code, such as an approval that expired and one for a changed plan."""

    def __init__(self, code: str, what: str, cause: str | None = None, fix: str | None = None, reason: str = ""):
        super().__init__(what)
        self.code, self.cause, self.fix, self.reason = code, cause, fix, reason


def coded(exc: BaseException, code: str) -> BaseException:
    """Attach a catalog code to an exception and return it."""
    exc.code = code      # type: ignore[attr-defined]
    return exc


def code_of(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code in CATALOG:
        return code
    # Recognise by class name, so this module imports nothing from the rest of the package.
    names = {c.__name__ for c in type(exc).__mro__}
    if "WriteRefused" in names:
        return "DX302"
    if "MissingScope" in names:
        return "DX301"
    if "MissingKey" in names:
        return "DX204"
    if "ConfigError" in names or "RulesFileError" in names:
        return "DX101"
    if "StorageError" in names or type(exc).__module__.startswith("sqlite3"):
        return "DX502"
    if names & {"ConnectionError", "Timeout", "ConnectTimeout", "ReadTimeout", "TimeoutError"}:
        return "DX501"
    if names & {"ActionError", "KitError", "NotSupported"}:
        return "DX602"
    return "DX901"


def _printable(text: str) -> str:
    """Text for the terminal: a control character from outside could move the cursor or hide a line."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", " ", text)


def explain(exc: BaseException) -> Explained:
    code = code_of(exc)
    kind, title, cause, fix = CATALOG[code]
    ours = type(exc).__module__.startswith("dexraflow")
    # An error from a library (requests, urllib3, sockets) is said in our own words; its raw
    # text is shown only with --debug.
    what = could_not_reach(exc) if code == "DX501" and not ours else mask(str(exc)).strip() or title
    if code == "DX901":
        what = f"{title} ({type(exc).__name__}: {what})" if what != title else title
    what = _printable(what)
    return Explained(code, kind, what if what.endswith((".", "!", "?")) else what + ".",
                     getattr(exc, "cause", None) or cause, getattr(exc, "fix", None) or fix)


def render(exc: BaseException, debug: bool = False) -> str:
    """What the user sees for an error. The stack trace only with --debug, and masked."""
    text = explain(exc).text()
    if debug:
        trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        detail = getattr(exc, "detail", None) or getattr(exc.__cause__, "detail", None)
        text += "\n\n--debug:\n" + (f"Request: {mask(detail)}\n" if detail else "") + _printable(mask(trace))
    else:
        text += "\n  Run the command again with --debug to see the technical details."
    return text
