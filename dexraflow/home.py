"""The home screen: what `dexraflow` with no arguments opens.

With no .env in the folder it starts the setup wizard first. Then it shows the name and
version and one status line, and waits for a command:
  * in a terminal 60 columns or wider, with colour and prompt_toolkit installed, the "/"
    palette (palette.py): type "/" and a list of commands opens above nothing but the input
    line; the result prints above the input line, which then comes back;
  * otherwise (--plain, NO_COLOR, not a terminal, under 60 columns, or no prompt_toolkit) the
    numbered menu: pick an entry by its number or its name.
Either way `?`, `help` or `/help` explains and `/quit` leaves. Both read the one list of
commands in commands.py.

Every entry runs an ordinary command, the same as typing it in the shell, with the same
flags and the same exit codes. A real run (one that may change the CRM) is not in the
menu: the menu's run is always a dry run.
"""
from __future__ import annotations

import getpass
import os
import shlex
from pathlib import Path
from typing import Any, Callable

from . import __version__, banner, commands, ui
from .commands import CHANGES, READ_ONLY

Ask = Callable[[str], str]
Out = Callable[[str], None]
Runner = Callable[[list[str]], int]

MENU: list[tuple[str, str, str, list[str]]] = [        # (name, description, label, the command it runs)
    (c.name, c.description, c.label, list(c.run) or ([c.name] if c.name != "quit" else []))
    for c in commands.COMMANDS if c.menu]
QUIT = {"quit", "/quit", "q", "exit", "/exit"}
HELP = {"?", "help", "/help"}                          # all three do the same


# ---------------------------------------------------------------- status
def hubspot_status(http: Any = None) -> tuple[str, str]:
    """(words, tone) for the HubSpot part of the status line. One read-only call to HubSpot."""
    crm = os.environ.get("DEXRAFLOW_CRM") or "hubspot"
    if crm != "hubspot":
        return f"CRM: {crm}", ui.INFO
    if not os.environ.get("HUBSPOT_ACCESS_TOKEN") or not os.environ.get("HUBSPOT_PORTAL_ID"):
        return "HubSpot not set up", ui.BAD
    from . import doctor, http as transport
    facts = doctor.Facts(crm="hubspot", portal=(os.environ.get("HUBSPOT_PORTAL_ID") or "").strip())
    doctor.check_hubspot_key(facts, http or transport.own_session())
    if facts.key_ok:
        return "HubSpot connected", ui.GOOD
    if facts.key_ok is False:
        return "HubSpot key not accepted", ui.BAD
    return "HubSpot not reachable", ui.WARN


def local_status() -> list[tuple[str, str]]:
    """The writes and Slack parts of the status line. No network call."""
    from .config import ConfigError, allowed_write_accounts, load_rules
    portal = (os.environ.get("HUBSPOT_PORTAL_ID") or "").strip()
    try:
        on = [a for a, m in load_rules()["actions"].items() if m != "off"]
        writes = ("writes on", ui.WARN) if on and portal and portal in allowed_write_accounts() else ("writes off", ui.GOOD)
    except ConfigError:
        writes = ("rules file has a problem", ui.BAD)
    slack = ("Slack set", ui.GOOD) if os.environ.get("SLACK_WEBHOOK_URL") else ("Slack not set", ui.WARN)
    return [writes, slack]


def status_line(parts: list[tuple[str, str]]) -> str:
    """The parts joined; in colour each has its icon beside the word, so colour is never alone."""
    if not ui.colour_on():
        return " | ".join(text for text, _ in parts)
    return " · ".join(ui.paint(f"{ui.icon(tone)} {text}", tone) for text, tone in parts)


# ---------------------------------------------------------------- screens
WIDE_MENU = 80          # from this width on, one row per entry with three columns


def menu_items(columns: int | None = None) -> list[str]:
    """The numbered menu. From 80 columns: number, name, description and label on one row.
    Narrower: the label becomes a short tag after the name, and the description goes on its
    own indented line, cut to fit, so no line is as wide as the terminal."""
    columns = columns or banner.width()
    lines = []
    for n, (name, text, label, _) in enumerate(MENU, 1):
        tag = ui.paint(label, ui.WARN if label == CHANGES else None) if label else ""
        if columns >= WIDE_MENU:
            lines.append(f"  {n}  {name:<10}  {text:<42}  {tag}".rstrip())      # at most 78 columns
            continue
        head = f"  {n}  {name}" + (f" ({tag})" if label else "")
        if len(ui.strip(head)) > columns - 1:
            head = f"  {n}  {banner.cut(name, columns - 6)}"
        lines.append(head)
        lines.append("       " + banner.cut(text, columns - 8))
    return lines


def screen(status: str, columns: int | None = None) -> list[str]:
    columns = columns or banner.width()
    title = ui.paint("Dexraflow", ui.INFO, bold=True) + " " + ui.dim(__version__) if ui.colour_on() else f"Dexraflow {__version__}"
    return ([title, *banner.fit_status(status, columns - 1), ""] + menu_items(columns)
            + ["", banner.cut(banner.HINT, columns - 1)])


def home_screen(status: str, columns: int | None = None) -> list[str]:
    """The home screen: the welcome banner drawn at the terminal's width now, then the menu.
    Without the banner (not a terminal, NO_COLOR, --plain or --no-banner): the plain screen."""
    columns = columns or banner.width()
    if banner.wanted():
        return banner.lines(status, columns) + [""] + menu_items(columns)
    return screen(status, columns)


CLEAR = "\x1b[2J\x1b[3J\x1b[H"           # clear the screen and the scrollback, cursor to the top


NOTES = {"audit": "type `/audit --days 30` for 30 days",
         "run": "always a dry run here; a real run is `dexraflow run`, typed in your shell or run by a schedule",
         "scorecard": "type `/scorecard --days 28` for more days",
         "suggest": "`/suggest apply <id>` applies one",
         "ask": "shows the change and asks before writing rules.yaml"}


def help_lines(columns: int = 80) -> list[str]:
    """What each command does, from the list of commands, at most `columns` wide."""
    wide = max(len(c.name) for c in commands.COMMANDS) + 1
    lines = ["Each command does what it does in the shell. Read-only ones change nothing in",
             "your tools. Type / to see them all, or a command's name."]
    for c in commands.COMMANDS:
        text = c.description + (f"; {NOTES[c.name]}" if c.name in NOTES else "")
        rows, row = [], ""
        for w in text.split(" "):                         # wrapped under the description column
            if row and len(row) + 1 + len(w) > columns - wide - 4:
                rows.append(row)
                row = w
            else:
                row = f"{row} {w}" if row else w
        rows.append(row)
        lines.append(f"  /{c.name}".ljust(wide + 4) + rows[0])
        lines += [" " * (wide + 4) + r for r in rows[1:]]
    return lines + ["",
                    "Every command also works in the shell, for example:",
                    "  dexraflow audit --days 30 --csv followup.csv",
                    "Add --plain for plain text, and --mask to hide the middle of email",
                    "addresses (for screenshots). Nothing is written to HubSpot unless a",
                    "rule is on and the account is in ALLOWED_WRITE_PORTALS."]


def resolve(text: str, *, best_match: bool = False) -> tuple[commands.Command, list[str]] | None:
    """The command for what was typed (with or without "/", by its number on the menu, or by
    its name) and the words after its name. With `best_match`, a part of a name is enough:
    the first command that matches it (what Enter does in the palette)."""
    text = text.strip()
    if text.isdigit():
        n = int(text)
        return (commands.find(MENU[n - 1][0]), []) if 1 <= n <= len(MENU) else None
    try:
        words = shlex.split(text.lstrip("/"))
    except ValueError:
        return None
    if not words:
        return None
    lowered = [w.lower() for w in words]
    for size in (2, 1):                                # "connector list" before "connector"
        found = commands.find(" ".join(lowered[:size])) if len(words) >= size else None
        if found:
            return found, words[size:]
    if best_match and len(words) == 1:
        found = commands.matching(lowered[0])
        if found:
            return found[0], []
    return None


def choose(text: str) -> list[str] | None:
    """The command line for what the user typed, or None when it is not a choice. [] means quit."""
    if text.strip().lower() in QUIT:
        return []
    found = resolve(text)
    if found is None:
        return None
    command, extras = found
    if command.name == "quit":
        return []
    if not command.run:
        return [command.name]                          # the screen's own: clear, help
    args = [*command.run, *[e for e in extras if e not in command.run[1:]]]   # `run --dry-run` once
    if args[0] == "run" and "--dry-run" not in args:
        args.append("--dry-run")                     # the menu never starts a real run
    return args


def _header(status: str, palette: Any) -> list[str]:
    """What the screen starts with: the numbered home screen, or the palette's banner."""
    return palette.header(status) if palette is not None and palette.usable() else home_screen(status)


def menu(*, run: Runner, ask: Ask = input, out: Out = print, status: Callable[[], str], palette: Any = None) -> int:
    """Wait for commands and run them, until /quit. `palette`, when given and usable at the
    terminal's width now, reads commands with the "/" list; otherwise the numbered menu."""
    for line in _header(status(), palette):
        out(line)
    fresh, mode = True, palette is not None and palette.usable()     # fresh: nothing printed since the header
    while True:
        use_palette = palette is not None and palette.usable()
        if use_palette != mode:                        # the window crossed 60 columns: the other way of choosing
            mode, fresh = use_palette, True
            for line in _header(status(), palette):
                out(line)
        try:
            typed = palette.read() if use_palette else ask("> ")
        except (EOFError, KeyboardInterrupt):
            out("")
            return 0
        if use_palette and palette.resized(typed):     # redrawn at the new width while only the header shows
            if fresh:
                out(palette.REDRAW)
                for line in _header(status(), palette):
                    out(line)
                mode = palette.usable()                # the header drawn is already the one for the new width
            continue
        if not typed.strip():
            continue
        fresh = False
        if typed.strip().lower() in HELP:
            for line in help_lines():
                out(line)
            continue
        args = choose(typed) if not use_palette else None
        found = resolve(typed, best_match=use_palette)
        if use_palette and typed.strip().lower() in QUIT:
            args = []
        elif use_palette and found is not None:
            command, extras = found
            fix = command.fix()
            if fix:                                    # not ready here: say what to do instead of failing
                out(ui.paint(f"/{command.name} is not ready.", ui.WARN) + f" {fix}")
                continue
            args = choose(" ".join([command.name] + [shlex.quote(e) for e in extras]))
        if args is None:
            if typed.strip():
                hint = "Type / to see the commands, or ? for help." if use_palette else \
                    f"Type a number from 1 to {len(MENU)}, a command name, or ? for help."
                out(f"'{typed.strip()}' is not a choice. {hint}")
            continue
        if not args:
            out("Bye.")
            return 0
        if args == ["help"]:
            for line in help_lines():
                out(line)
            continue
        if args == ["clear"]:
            if ui.on_terminal():
                out(CLEAR)
            for line in _header(status(), palette):
                out(line)
            fresh = True
            continue
        command, extras = resolve(" ".join(shlex.quote(a) for a in args)) or (None, [])
        for arg in (command.missing(args[len(command.run):]) if command else []):   # asked one at a time
            question = f"{arg.question} (Enter to go back): "
            try:
                answer = (palette.ask(question) if use_palette else ask(question)).strip()
            except (EOFError, KeyboardInterrupt):
                answer = ""
            if not answer:
                args = None
                break
            args += command.answer(arg, answer)
        if args is None:
            continue
        out("")
        out(ui.dim("$ dexraflow " + " ".join(shlex.quote(a) for a in args)))
        try:
            run(args)
        except KeyboardInterrupt:
            out("Stopped.")
        out("")
        if not (palette is not None and palette.usable()):   # the numbered menu comes back after each command,
            for line in home_screen(status()):          # at the width the terminal has now
                out(line)
            mode = False                               # (when the palette is back, the loop draws its header)


def start(*, run: Runner, ask: Ask = input, secret: Ask = getpass.getpass, out: Out = print,
          env_path: Path = Path(".env"), http: Any = None, check: Callable[[], int] | None = None,
          owners_step: Any = "default") -> int:
    """`dexraflow` with no arguments: the wizard when there is no .env, then the palette or the menu."""
    if not env_path.exists():
        from . import setup_wizard
        banner.show(out)                             # before the wizard; the home screen draws it again after
        step = setup_wizard.pick_owners if owners_step == "default" else owners_step
        if setup_wizard.run(ask=ask, secret=secret, out=out, env_path=env_path, check=check, owners_step=step) is None:
            return 1
        out("")
    hubspot = hubspot_status(http)                   # once: it is a call to HubSpot
    palette = None
    if ask is input:                                 # a real terminal session, not a script feeding answers
        from . import palette as palette_module
        palette = palette_module.Palette()
        if not palette.installed():
            if palette_module.terminal_ok():         # it would have been used: say how to get it
                out(ui.dim(palette_module.NOT_INSTALLED))
            palette = None
    return menu(run=run, ask=ask, out=out, status=lambda: status_line([hubspot, *local_status()]), palette=palette)
