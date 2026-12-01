"""The paced demo: step by step in a terminal, all at once everywhere else, the same text either
way. The delay function is replaced, so no test ever sleeps."""
import io
from datetime import datetime, timezone

import pytest

from dexraflow import cli, demo, ui, util

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)


class TTY(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("DEXRAFLOW_NO_DELAY", raising=False)
    ui.restore()
    yield
    ui.restore()


class Screen:
    """Collects what the demo prints, whether whole lines or a command typed a key at a time,
    and every pause asked for, in order."""

    def __init__(self):
        self.lines, self.partial, self.events = [], "", []

    def out(self, text=""):
        self.lines.append(str(text))
        self.events.append(("line", str(text)))

    def write(self, text):
        self.events.append(("key", text))
        self.partial += text
        if self.partial.endswith("\n"):
            self.lines.append(self.partial[:-1])
            self.partial = ""

    def sleep(self, seconds):
        self.events.append(("sleep", seconds))

    def text(self):
        return "\n".join(self.lines)


def paced(short=True, width=None):
    screen = Screen()
    assert demo.run_demo(screen.out, now=NOW, short=short, width=width, pace=True, sleep=screen.sleep,
                         write=screen.write) == 0
    return screen


def plain_text(short=True, width=None):
    out = []
    assert demo.run_demo(out.append, now=NOW, short=short, width=width) == 0
    return "\n".join(out)


# ---------------------------------------------------------------- when it is paced
def test_no_delay_without_a_terminal_with_plain_with_no_delay_or_the_variable(monkeypatch):
    monkeypatch.setattr(demo.sys, "stdout", TTY())
    ui.configure(stream=TTY())
    assert demo.should_pace() is True                                    # an interactive terminal
    assert demo.should_pace(no_delay=True) is False                      # --no-delay
    monkeypatch.setenv("DEXRAFLOW_NO_DELAY", "1")
    assert demo.should_pace() is False                                   # the environment variable
    monkeypatch.delenv("DEXRAFLOW_NO_DELAY")
    ui.configure(stream=TTY(), plain=True)
    assert demo.should_pace() is False                                   # --plain
    ui.configure(stream=io.StringIO())
    monkeypatch.setattr(demo.sys, "stdout", io.StringIO())
    assert demo.should_pace() is False                                   # a pipe or a file


@pytest.mark.parametrize("argv, env", [(["demo", "--short", "--no-delay"], None), (["demo", "--short"], "1"),
                                       (["--plain", "demo", "--short"], None), (["demo", "--short"], None)])
def test_the_command_never_sleeps_unless_paced(monkeypatch, argv, env):
    if env:
        monkeypatch.setenv("DEXRAFLOW_NO_DELAY", env)
    monkeypatch.setattr(demo.time, "sleep", lambda s: pytest.fail("the demo slept"))
    seen = {}
    real = demo.run_demo
    monkeypatch.setattr(demo, "run_demo", lambda **kw: seen.update(kw) or real(out=lambda line: None, **kw))
    assert cli.main(argv) == 0
    assert seen["pace"] is False                                         # tests run without a terminal, too


# ---------------------------------------------------------------- what the pacing does
def test_paced_pauses_after_headers_before_actions_and_messages_and_between_keys():
    events = paced().events
    after_header = [i for i, (k, v) in enumerate(events) if k == "line" and v.startswith(demo.HEADER)]
    assert len(after_header) == 3 and all(events[i + 1] == ("sleep", demo.Pacer.AFTER_HEADER) for i in after_header)
    for prefix, pause in (("   would ", demo.Pacer.BEFORE_LINE), ("   action ", demo.Pacer.BEFORE_LINE),
                          (demo.SLACK_PREFIX, demo.Pacer.BEFORE_MESSAGE)):
        hits = [i for i, (k, v) in enumerate(events) if k == "line" and v.startswith(prefix)]
        assert hits and all(events[i - 1] == ("sleep", pause) for i in hits), prefix
    keys = [i for i, (k, v) in enumerate(events) if k == "key" and len(v) == 1 and v != "\n"]
    assert len(keys) == len("dexraflow apply 5") + len("dexraflow undo 2")
    assert all(events[i - 1] == ("sleep", demo.Pacer.PER_KEY) for i in keys)
    typed = "".join(v for k, v in events if k == "key")
    assert "   $ dexraflow apply 5\n" in typed and "   $ dexraflow undo 2\n" in typed


@pytest.mark.parametrize("short", [True, False])
@pytest.mark.parametrize("width", [None, 80, 100])
def test_the_text_is_the_same_with_and_without_pacing(short, width):
    assert paced(short, width).text() == plain_text(short, width)


@pytest.mark.parametrize("short, budget", [(True, 30), (False, 90)])
def test_the_paced_demo_stays_inside_its_time_budget(short, budget):
    waited = sum(v for k, v in paced(short).events if k == "sleep")
    assert waited < budget, waited


@pytest.mark.parametrize("width", [80, 100])
def test_paced_lines_still_fit_the_terminal(width):
    assert all(len(ui.strip(l)) < width for l in paced(False, width).lines)


# ---------------------------------------------------------------- stopping
def test_ctrl_c_mid_command_ends_the_line_and_stops_cleanly(monkeypatch):
    screen = Screen()
    removed = []
    real_rmtree = demo.shutil.rmtree
    monkeypatch.setattr(demo.shutil, "rmtree", lambda p, **kw: removed.append(p) or real_rmtree(p, **kw))
    keys = []

    def sleep(seconds):
        if seconds == demo.Pacer.PER_KEY:
            keys.append(1)
            if len(keys) == 5:
                raise KeyboardInterrupt                                  # Ctrl-C while "$ dexraflow apply" is typed
    with pytest.raises(KeyboardInterrupt):
        demo.run_demo(screen.out, now=NOW, short=True, pace=True, sleep=sleep, write=screen.write)
    assert screen.partial == "" and screen.lines[-1] == "   $ dexr"      # the half-typed line was ended
    assert removed and not removed[0].exists()                           # the made-up data was cleaned up


def test_ctrl_c_through_the_command_line_exits_130(monkeypatch, capsys):
    def stop(**kw):
        raise KeyboardInterrupt
    monkeypatch.setattr(demo, "run_demo", stop)
    assert cli.main(["demo", "--short"]) == 130 and "Stopped." in capsys.readouterr().out


def test_demo_command_prints_the_same_output_on_different_days(monkeypatch, capsys, tmp_path):
    class WallClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return today.astimezone(tz)

    # Simulate both the demo entry point and the shared clock used by storage.
    monkeypatch.setattr(demo, "datetime", WallClock)
    monkeypatch.setattr(util, "datetime", WallClock)
    output = []
    for today in (datetime(2025, 11, 22, 10, tzinfo=timezone.utc),  # Saturday
                  datetime(2027, 11, 24, 18, tzinfo=timezone.utc)):  # Wednesday
        work = tmp_path / today.date().isoformat()
        work.mkdir()
        monkeypatch.chdir(work)
        assert cli.main(["demo"]) == 0
        captured = capsys.readouterr()
        assert "Dexraflow scorecard" in captured.out
        assert not captured.err
        assert not list(work.iterdir())
        output.append(captured.out)

    assert output[0] == output[1]
