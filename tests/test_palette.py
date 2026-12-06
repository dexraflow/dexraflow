"""The "/" palette: one list of commands, readiness with the exact fix, the fallbacks, and a real
run in a pseudo-terminal."""
import io
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from dexraflow import cli, commands, home, palette, theme, ui

ROOT = Path(__file__).resolve().parent.parent


class TTY(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for name in ("NO_COLOR", "ANTHROPIC_API_KEY", "HUBSPOT_ACCESS_TOKEN", "HUBSPOT_PORTAL_ID", "DEXRAFLOW_CRM", "DEXRAFLOW_RULES"):
        monkeypatch.delenv(name, raising=False)
    ui.restore()
    yield
    ui.restore()


# ---------------------------------------------------------------- the one list
def test_every_cli_command_is_in_the_list():
    parser = cli._parser()
    names = set(next(a for a in parser._actions if a.dest == "command").choices)
    covered = {c.cli for c in commands.COMMANDS if c.cli}
    assert names - covered == set(), f"CLI commands missing from commands.COMMANDS: {sorted(names - covered)}"
    for c in commands.COMMANDS:
        if c.run:
            assert c.run[0] in names, c.name
        assert c.description[0].isupper() and not c.description.endswith(".") and "!" not in c.description


def test_the_home_menu_help_and_readme_read_from_the_list():
    assert [m[0] for m in home.MENU] == [c.name for c in commands.COMMANDS if c.menu]
    help_text = "\n".join(home.help_lines())
    for c in commands.COMMANDS:
        assert f"/{c.name}" in help_text and c.description in help_text
    assert max(len(l) for l in home.help_lines()) <= 80
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert commands.readme_table() in readme, "the README's command table is not the one made from commands.COMMANDS"


def test_the_list_filters_by_what_is_typed():
    assert [c.name for c in commands.matching("")] == [c.name for c in commands.COMMANDS]
    assert [c.name for c in commands.matching("doc")] == ["doctor"]
    assert [c.name for c in commands.matching("con")][:3] == ["connector list", "connector check", "connector new"]
    assert [c.name for c in commands.matching("check")] == ["check", "connector check"]   # a name, then inside a name
    assert palette.rows("doctor") == [] and palette.rows("/audit --days") == []         # no list without "/", or for arguments
    assert [c.name for c, _ in palette.rows("/su")] == ["suggest"]


def test_a_command_that_is_not_ready_says_the_fix_package_first(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    ask = commands.find("ask")
    real = commands.importlib.util.find_spec
    monkeypatch.setattr(commands.importlib.util, "find_spec", lambda name: None if name == "anthropic" else real(name))
    assert ask.fix() == 'Install the ai extra: pip install "dexraflow[ai]"'           # the package before the key
    monkeypatch.setattr(commands.importlib.util, "find_spec", real)
    if real("anthropic") is not None:
        assert ask.fix() == "Add ANTHROPIC_API_KEY to .env (your own AI provider key)"   # then the key
        monkeypatch.setenv("ANTHROPIC_API_KEY", "made-up-key")
        assert ask.fix() == "Create the rules file: /rules init (writes rules.yaml)"     # then the rules file
        (tmp_path / "rules.yaml").write_text("{}\n", encoding="utf-8")
        assert ask.fix() is None
    assert commands.find("audit").fix() == "Add HUBSPOT_ACCESS_TOKEN and HUBSPOT_PORTAL_ID to .env (your HubSpot key and account id)"
    monkeypatch.setenv("DEXRAFLOW_CRM", "memory")
    assert commands.find("audit").fix() is None and commands.find("doctor").fix() is None


def test_arguments_are_asked_one_at_a_time():
    new = commands.find("connector new")
    assert [a.name for a in new.missing([])] == ["name", "--type"]
    assert [a.name for a in new.missing(["mytool"])] == ["--type"]
    assert new.missing(["mytool", "--type", "crm"]) == []
    assert new.answer(new.args[1], "crm") == ["--type", "crm"]
    ran, out = [], []
    answers = iter(["connector new", "mytool", "source", "/undo", "", "/quit"])
    home.menu(run=lambda a: ran.append(a) or 0, ask=lambda p="": next(answers), out=out.append, status=lambda: "s")
    assert ran == [["connector", "new", "mytool", "--type", "source"]]               # undo was left with Enter: nothing ran


def test_selecting_a_command_that_is_not_ready_prints_the_fix_instead(monkeypatch):
    class Fake:
        REDRAW = ""
        def __init__(self, typed):
            self.typed = iter(typed)
        def usable(self):
            return True
        def header(self, status):
            return ["header"]
        def read(self):
            return next(self.typed)
        def resized(self, value):
            return False
        def ask(self, question):
            return ""
    out = []
    home.menu(run=lambda a: pytest.fail(f"ran {a}"), out=out.append, status=lambda: "s",
              palette=Fake(["/audit", "/aud", "/quit"]))
    fixes = [ui.strip(l) for l in out if "is not ready" in ui.strip(l)]
    assert fixes == ["/audit is not ready. Add HUBSPOT_ACCESS_TOKEN and HUBSPOT_PORTAL_ID to .env (your HubSpot key and account id)"] * 2


# ---------------------------------------------------------------- the brand
def test_the_list_uses_the_brand_tokens_and_no_amber():
    for name, tokens in (("dark", theme.DARK), ("light", theme.LIGHT)):
        rules = palette.style_rules({k: theme.rgb(v) for k, v in tokens.items()})
        assert rules["completion-menu.completion.current"] == f"noreverse bg:{tokens['brand']} fg:{tokens['on-brand']}"
        assert rules["prompt"].startswith(f"fg:{tokens['brand']}")
        assert tokens["signal"] not in " ".join(rules.values())                          # the one signal stays the logo's node
    assert "!" not in palette.HINT + palette.NOT_INSTALLED


# ---------------------------------------------------------------- the fallbacks
def test_the_numbered_menu_without_a_terminal_with_plain_or_no_color(monkeypatch):
    p = palette.Palette()
    ui.configure(stream=io.StringIO())                                   # not a terminal
    assert not p.usable()
    ui.configure(stream=TTY(), plain=True)                               # --plain
    assert not p.usable()
    monkeypatch.setenv("NO_COLOR", "1")
    ui.configure(stream=TTY())                                           # NO_COLOR
    assert not p.usable()


def test_under_60_columns_the_numbered_menu(monkeypatch):
    monkeypatch.setattr(palette, "terminal_ok", lambda: True)
    monkeypatch.setattr(palette.Palette, "installed", staticmethod(lambda: True))
    p = palette.Palette()
    monkeypatch.setenv("COLUMNS", "59")
    assert not p.usable()
    monkeypatch.setenv("COLUMNS", "60")
    assert p.usable()


def test_plain_and_piped_runs_show_the_numbered_menu(tmp_path):
    (tmp_path / ".env").write_text("DEXRAFLOW_CRM=memory\n", encoding="utf-8")
    env = dict(os.environ, DEXRAFLOW_CRM="memory", DEXRAFLOW_LOG="off", PYTHONPATH=str(ROOT))
    for argv in (["--plain"], []):
        done = subprocess.run([sys.executable, "-c", "import sys\nfrom dexraflow import cli, home\n"
                               "cli.interactive = lambda: True\nsys.exit(cli.main(sys.argv[1:]))", *argv],
                              input="/quit\n", capture_output=True, text=True, cwd=tmp_path, env=env, timeout=60)
        assert done.returncode == 0, done.stderr
        assert "1  demo" in done.stdout and "Bye." in done.stdout and "Type / to see" not in done.stdout


def test_the_other_commands_never_import_prompt_toolkit(tmp_path):
    env = dict(os.environ, DEXRAFLOW_CRM="memory", DEXRAFLOW_LOG="off", PYTHONPATH=str(ROOT))
    code = ("import sys\nfrom dexraflow import cli\n"
            "for argv in (['doctor'], ['run', '--dry-run'], ['audit', '--summary', '--no-save'], ['undo', '1'], ['report-bug']):\n"
            "    cli.main(argv)\n"
            "print('LOADED' if 'prompt_toolkit' in sys.modules or 'dexraflow.palette' in sys.modules else 'CLEAN')")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=tmp_path, env=env, timeout=120)
    assert done.stdout.strip().endswith("CLEAN"), done.stdout[-500:] + done.stderr[-500:]


# ---------------------------------------------------------------- a real terminal
@pytest.mark.skipif(sys.platform == "win32", reason="pseudo-terminals are POSIX only")
def test_in_a_real_terminal_slash_opens_filters_selects_and_runs_doctor(tmp_path):
    pytest.importorskip("prompt_toolkit")
    import fcntl
    import pty
    import select
    import struct
    import termios

    (tmp_path / ".env").write_text("DEXRAFLOW_CRM=memory\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("COLUMNS", "LINES", "NO_COLOR")}
    env.update(TERM="xterm-256color", COLORTERM="truecolor", PROMPT_TOOLKIT_NO_CPR="1", DEXRAFLOW_LOG="off",
               DEXRAFLOW_CRM="memory", PYTHONPATH=str(ROOT))
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
    proc = subprocess.Popen([sys.executable, "-m", "dexraflow"], stdin=slave, stdout=slave, stderr=slave,
                            cwd=tmp_path, env=env, start_new_session=True)
    os.close(slave)
    seen = []

    def until(pattern: str, timeout: float = 20) -> str:
        end = time.time() + timeout
        while time.time() < end:
            text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", b"".join(seen).decode("utf-8", "replace"))
            if re.search(pattern, text):
                return text
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    seen.append(os.read(master, 65536))
                except OSError:
                    break
        raise AssertionError(f"never saw {pattern!r}; the screen ended with:\n{text[-1500:]}")

    def send(keys: str, then: str) -> None:
        seen.clear()
        os.write(master, keys.encode())
        until(then)

    try:
        until(r"Type / to see the commands")
        send("/", r"/scorecard.*How requests did")                       # the list opens with every command
        text = until(r"/doctor\s+Check the setup")
        assert "not ready" in text                                       # audit and ask need keys here
        send("doc", r"/doctor\s+Check the setup")                        # typing filters it
        assert "/scorecard" not in until(r"/doctor")
        send("\x1b[B", r"/doctor")                                       # down selects the row
        send("\r", r"Settings for memory")                               # Enter runs /doctor; its output prints above
        send("n\r", r"›")                                                # no to the audit offer; the input line comes back
        send("/quit\r", r"Bye\.")
        assert proc.wait(timeout=20) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        os.close(master)
