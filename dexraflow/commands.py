"""The one list of commands: what each is called, what it does in one line, what it runs, and
whether it is ready to run here.

The home screen's numbered menu, the "/" palette, the help and the README's command table all
read from this list, and a test fails if a command of the `dexraflow` CLI is missing from it.

A command is ready when what it needs is in place. Each check says the exact fix, and checks
the package before the key and the key before the rules file, so the first thing to do is
the first thing named. Nothing here imports a package that might be missing.
"""
from __future__ import annotations

import importlib.util
import os
from dataclasses import dataclass, field
from typing import Callable

READ_ONLY, CHANGES = "read-only", "can change things"


@dataclass(frozen=True)
class Arg:
    """One argument the palette asks for, one at a time."""
    name: str
    question: str
    optional: bool = False


@dataclass(frozen=True)
class Command:
    name: str                                   # what is typed after "/", e.g. "audit" or "connector list"
    description: str                            # one line, sentence case
    run: tuple[str, ...] = ()                   # the CLI words it runs; empty for the screen's own commands
    args: tuple[Arg, ...] = ()
    label: str = READ_ONLY
    needs: tuple[Callable[[], str | None], ...] = field(default_factory=tuple)   # each returns the fix, or None
    menu: bool = False                          # also on the numbered home menu
    cli: str = ""                               # the CLI subcommand it covers ("" for the screen's own)
    shell: str = ""                             # how to type it in a shell, for the README

    def fix(self) -> str | None:
        """The exact fix when the command is not ready here, else None."""
        for need in self.needs:
            problem = need()
            if problem:
                return problem
        return None

    def missing(self, extras: list[str]) -> list[Arg]:
        """The arguments not given in `extras` (the words typed after the name), in order."""
        positional = len([w for w in (extras[:next((i for i, w in enumerate(extras) if w.startswith("--")), len(extras))])])
        out, seen = [], 0
        for arg in self.args:
            if arg.name.startswith("--"):
                if arg.name not in extras:
                    out.append(arg)
            else:
                if seen >= positional:
                    out.append(arg)
                seen += 1
        return out

    @staticmethod
    def answer(arg: Arg, value: str) -> list[str]:
        """The words an answer adds to the command line."""
        return [arg.name, value] if arg.name.startswith("--") else [value]


# ---------------------------------------------------------------- what a command can need
def _package(module: str, extra: str) -> Callable[[], str | None]:
    def need() -> str | None:
        if importlib.util.find_spec(module) is None:
            return f'Install the {extra} extra: pip install "dexraflow[{extra}]"'
        return None
    return need


def _env(*names: str, what: str) -> Callable[[], str | None]:
    def need() -> str | None:
        missing = [n for n in names if not os.environ.get(n, "").strip()]
        if missing:
            return f"Add {' and '.join(missing)} to .env ({what})"
        return None
    return need


def _hubspot() -> str | None:
    if (os.environ.get("DEXRAFLOW_CRM") or "hubspot") != "hubspot":
        return None
    return _env("HUBSPOT_ACCESS_TOKEN", "HUBSPOT_PORTAL_ID", what="your HubSpot key and account id")()


def _recovery() -> str | None:
    return _env("N8N_API_URL", "N8N_API_KEY", what="your n8n address and API key")() or _hubspot()


def _rules_file() -> str | None:
    from .config import rules_path
    path = rules_path()
    return None if path.exists() else f"Create the rules file: /rules init (writes {path})"


AI = (_package("anthropic", "ai"), _env("ANTHROPIC_API_KEY", what="your own AI provider key"), _rules_file)

# ---------------------------------------------------------------- the list
COMMANDS: list[Command] = [
    Command("demo", "The whole flow on made-up data", ("demo",), menu=True, cli="demo", shell="dexraflow demo [--short]"),
    Command("audit", "Look back 90 days at what was lost", ("audit",), needs=(_hubspot,), menu=True, cli="audit",
            shell="dexraflow audit [--days N]"),
    Command("run", "Dry run: what Dexraflow would do now", ("run", "--dry-run"), needs=(_hubspot,), menu=True, cli="run",
            shell="dexraflow run [--dry-run]"),
    Command("scorecard", "How requests did in the last 7 days", ("scorecard",), menu=True, cli="scorecard",
            shell="dexraflow scorecard [--days N]"),
    Command("suggest", "Rule changes found in your history (no AI)", ("suggest",), needs=(_rules_file,), menu=True,
            cli="suggest", shell="dexraflow suggest"),
    Command("ask", "Change the rules in plain words (AI)", ("ask",), (Arg("request", "What should change? Say it in plain words"),),
            label=CHANGES, needs=AI, menu=True, cli="ask", shell='dexraflow ask "<request>"'),
    Command("doctor", "Check the setup", ("doctor",), menu=True, cli="doctor", shell="dexraflow doctor"),
    Command("apply", "Do a suggested or blocked action", ("apply",), (Arg("id", "Which action? Its id"),), label=CHANGES,
            needs=(_hubspot,), cli="apply", shell="dexraflow apply <id>"),
    Command("undo", "Undo an owner change or a reminder", ("undo",), (Arg("id", "Which action? Its id"),), label=CHANGES,
            needs=(_hubspot,), cli="undo", shell="dexraflow undo <id>"),
    Command("owners", "The CRM's owners: name, ID and whether active", ("owners",), needs=(_hubspot,), cli="owners",
            shell="dexraflow owners"),
    Command("owners pick", "Choose who gets new demo requests", ("owners", "pick"), label=CHANGES, needs=(_hubspot,),
            cli="owners", shell="dexraflow owners pick"),
    Command("connector list", "The connectors and their status", ("connector", "list"), cli="connector",
            shell="dexraflow connector list"),
    Command("connector check", "Check a connector against its contract", ("connector", "check"),
            (Arg("name", "Which connector? Its name"),), cli="connector", shell="dexraflow connector check <name>"),
    Command("connector new", "Scaffold a new connector", ("connector", "new"),
            (Arg("name", "Its name"), Arg("--type", "Its kind: crm, source or notifier")), label=CHANGES, cli="connector",
            shell="dexraflow connector new <name> --type crm|source|notifier"),
    Command("login", "Log in to a Dexraflow server (in development)", ("login",), (Arg("--server", "The address of the server"),), label=CHANGES, cli="login",
            shell="dexraflow login --server <url>"),
    Command("logout", "Forget the login on this computer", ("logout",), label=CHANGES, cli="logout", shell="dexraflow logout"),
    Command("report-bug", "A summary that is safe to paste into an issue", ("report-bug",), cli="report-bug",
            shell="dexraflow report-bug"),
    Command("rules init", "Write the default rules.yaml to this folder", ("rules", "init"), label=CHANGES, cli="rules",
            shell="dexraflow rules init"),
    Command("init", "Set up this folder: rules file, then HubSpot", ("init",), label=CHANGES, cli="init",
            shell="dexraflow init"),
    Command("connect hubspot", "Connect HubSpot, with the permissions explained", ("connect", "hubspot"), label=CHANGES,
            cli="connect", shell="dexraflow connect hubspot"),
    Command("check", "Find stuck demo requests now (read-only)", ("check",), needs=(_hubspot,), cli="check",
            shell="dexraflow check [--json]"),
    Command("report", "The problems found by the last checks", ("report",), cli="report", shell="dexraflow report [--all]"),
    Command("status", "Is monitoring working: last check, stale or failing", ("status",), cli="status",
            shell="dexraflow status"),
    Command("monitor", "Check every hour until stopped", ("monitor",), label=CHANGES, needs=(_hubspot,), cli="monitor",
            shell="dexraflow monitor [--every N] [--once]"),
    Command("recovery demo", "Repair a half-finished n8n workflow, on made-up data", ("recovery", "demo"), cli="recovery",
            shell="dexraflow recovery demo"),
    Command("recovery validate", "Check a recovery policy file", ("recovery", "validate"), (Arg("file", "Which policy file?"),),
            cli="recovery", shell="dexraflow recovery validate <file>"),
    Command("recovery detect", "Recent n8n executions that did not finish in HubSpot", ("recovery", "detect"),
            (Arg("--policy", "The policy file"),), needs=(_recovery,), cli="recovery", shell="dexraflow recovery detect --policy <file>"),
    Command("recovery inspect", "What one n8n execution did, and what HubSpot shows", ("recovery", "inspect"),
            (Arg("--execution-id", "Which n8n execution? Its id"), Arg("--policy", "The policy file")), needs=(_recovery,),
            cli="recovery", shell="dexraflow recovery inspect --execution-id <id> --policy <file>"),
    Command("recovery plan", "Propose the smallest correction (writes nothing)", ("recovery", "plan"),
            (Arg("--execution-id", "Which n8n execution? Its id"), Arg("--policy", "The policy file")), needs=(_recovery,),
            cli="recovery", shell="dexraflow recovery plan --execution-id <id> --policy <file>"),
    Command("recovery approve", "Approve one exact plan, for a limited time", ("recovery", "approve"), (Arg("plan", "Which plan? Such as RP-1001"),),
            label=CHANGES, cli="recovery", shell="dexraflow recovery approve <plan>"),
    Command("recovery apply", "Make an approved correction and read it back", ("recovery", "apply"), (Arg("plan", "Which plan? Such as RP-1001"),),
            label=CHANGES, needs=(_recovery,), cli="recovery", shell="dexraflow recovery apply <plan> [--dry-run]"),
    Command("recovery status", "Recoveries found, approved, attempted and verified", ("recovery", "status"), cli="recovery",
            shell="dexraflow recovery status"),
    Command("clear", "Clear the screen and redraw this menu", menu=True),
    Command("help", "What each command does"),
    Command("quit", "Leave", label="", menu=True),
]

BY_NAME = {c.name: c for c in COMMANDS}


def find(name: str) -> Command | None:
    return BY_NAME.get(name.strip().lstrip("/").lower())


def matching(text: str) -> list[Command]:
    """Commands whose name starts with what was typed after "/", then those that contain it."""
    typed = text.lstrip("/").strip().lower()
    first = [c for c in COMMANDS if c.name.startswith(typed)]
    return first + [c for c in COMMANDS if c not in first and typed in c.name]


def readme_table() -> str:
    """The README's command table, made from this list."""
    rows = ["| Command | In the terminal | What it does |", "|---|---|---|"]
    for c in COMMANDS:
        if c.cli:
            rows.append(f"| `{c.shell}` | `/{c.name}` | {c.description}. |")
    return "\n".join(rows)
