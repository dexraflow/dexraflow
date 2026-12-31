"""How Dexraflow talks in a terminal: colour, a few symbols, plain text, and masking.

Colour is used sparingly and only where it means something, always with a word and an icon
beside it: danger for a problem, success for fine, warning for something that needs
attention. The colours are the brand tokens (see theme.py): the dark theme's by default, the
light theme's with DEXRAFLOW_THEME=light; a terminal with only 16 colours gets the nearest
standard ones. It is switched off, and the output is
plain text, when:
  * the output is not a terminal (a pipe, a file, a schedule, a test),
  * NO_COLOR is set (https://no-color.org), or
  * --plain is given.

--mask hides the middle of every email address on the way to the screen, for screenshots
and demo recordings: ada.example@example.com becomes ad***le@example.com.

Every result a command shows follows one shape (see `result`): a one-sentence verdict, a
short summary, an optional "Worth following up" block, the details, and a "Next:" line.
"""
from __future__ import annotations

import os
import re
import sys
from contextlib import contextmanager
from typing import Any, Iterable, Iterator, TextIO

from . import theme

GOOD, WARN, BAD, INFO = "good", "warn", "bad", "info"
_COLOURS = {GOOD: "32", WARN: "33", BAD: "31", INFO: "36"}                 # for a terminal with only 16 colours
_TOKENS = {GOOD: "success", WARN: "warning", BAD: "danger", INFO: "brand"}
_SYMBOLS = {GOOD: "✔", WARN: "▲", BAD: "✘", INFO: "›"}
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
EMAIL = re.compile(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,24})")

_state: dict[str, Any] = {"colour": False, "mask": False, "streams": None, "terminal": False}


# ---------------------------------------------------------------- mode
@contextmanager
def no_colour() -> Iterator[None]:
    """For text in which nothing may look like a command to the terminal."""
    before, _state["colour"] = _state["colour"], False
    try:
        yield
    finally:
        _state["colour"] = before


def wants_colour(stream: Any, plain: bool = False) -> bool:
    """Colour only for a real terminal, and never with NO_COLOR or --plain."""
    if plain or "NO_COLOR" in os.environ:
        return False
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def configure(plain: bool = False, mask: bool = False, stream: Any = None) -> None:
    """Set the output mode for this process. Call `restore()` when done."""
    stream = stream or sys.stdout
    _state["colour"] = wants_colour(stream, plain)
    try:
        _state["terminal"] = bool(stream.isatty()) and not plain      # a terminal, whatever NO_COLOR says
    except (AttributeError, ValueError):
        _state["terminal"] = False
    _state["mask"] = mask
    if _state["colour"] and os.name == "nt":
        try:                                     # an old Windows console needs telling about colour codes
            import colorama
            colorama.just_fix_windows_console()
        except (ImportError, AttributeError):
            _state["colour"] = False
    if mask and _state["streams"] is None:
        _state["streams"] = (sys.stdout, sys.stderr)
        sys.stdout, sys.stderr = MaskingStream(sys.stdout), MaskingStream(sys.stderr)


def restore() -> None:
    """Undo `configure`: plain text, no masking, the original streams."""
    if _state["streams"] is not None:
        sys.stdout, sys.stderr = _state["streams"]
    _state.update(colour=False, mask=False, streams=None, terminal=False)


def colour_on() -> bool:
    return bool(_state["colour"])


def on_terminal() -> bool:
    """The output is a terminal and --plain was not given (colour may still be off: NO_COLOR)."""
    return bool(_state["terminal"])


# ---------------------------------------------------------------- masking
def mask_email(local: str, domain: str) -> str:
    """The middle of the part before the @ is hidden; the domain stays readable."""
    keep = 2 if len(local) > 6 else 1
    return f"{local[:keep]}***{local[-keep:] if len(local) > 2 else ''}@{domain}"


def mask_text(text: str) -> str:
    return EMAIL.sub(lambda m: mask_email(m.group(1), m.group(2)), text)


class MaskingStream:
    """A text stream that hides the middle of email addresses before writing."""

    def __init__(self, inner: TextIO):
        self._inner = inner

    def write(self, text: str) -> int:
        self._inner.write(mask_text(text))
        return len(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


# ---------------------------------------------------------------- pieces
def paint(text: str, tone: str | None = None, bold: bool = False) -> str:
    if not colour_on() or (tone is None and not bold):
        return text
    mode = theme.depth()
    if tone not in _COLOURS:
        codes = []
    elif mode == "16":
        codes = [_COLOURS[tone]]
    else:
        codes = [theme.sgr(theme.palette()[_TOKENS[tone]], mode)]
    codes += ["1"] if bold else []
    return f"\x1b[{';'.join(codes)}m{text}\x1b[0m"


def dim(text: str) -> str:
    return f"\x1b[2m{text}\x1b[0m" if colour_on() else text


def strip(text: str) -> str:
    return _ANSI.sub("", text)


def plural(n: int, word: str, many: str | None = None) -> str:
    """1 request, 2 requests; 1 person, 3 people."""
    return f"{n} {word if n == 1 else (many or word + 's')}"


def verdict(text: str, tone: str) -> str:
    """The one sentence a result starts with."""
    if not colour_on():
        return text
    return f"{paint(_SYMBOLS[tone], tone)} {paint(text, tone, bold=True)}"


def heading(text: str) -> str:
    return paint(text, bold=True)


def icon(tone: str) -> str:
    """The symbol that goes beside a coloured word, so colour is never the only sign."""
    return _SYMBOLS.get(tone, "")


def status(word: str, tone: str) -> str:
    """A status word such as PASS, WARN or FAIL, coloured when colour is on."""
    return paint(word, tone, bold=tone == BAD)


_EIGHTHS = " ▏▎▍▌▋▊▉"


def bar(n: int, whole: int, width: int = 28) -> str:
    """A bar `width` characters long at most, on one scale (`whole`): '#' in plain text, and
    in colour solid blocks with an eighth-block end, so short differences still show."""
    share = n / whole if whole else 0
    if not colour_on():
        filled = round(width * share)
        return "#" * filled + " " * (width - filled)
    eighths = round(width * 8 * share)
    full, part = divmod(eighths, 8)
    text = "█" * full + (_EIGHTHS[part] if part else "")
    return text + " " * (width - len(text))


class Progress:
    """Progress while a command works. On a terminal: one dim line, rewritten in place and
    cleared before the result prints. Otherwise (plain mode, a pipe, a file): one line each,
    as before, through `out`."""

    def __init__(self, out: Any = print, stream: Any = None):
        self.out, self.stream = out, stream
        self.live = on_terminal() and stream is None and out is print
        self._shown = False

    def __call__(self, text: str) -> None:
        if not self.live:
            self.out(text)
            return
        import shutil
        limit = max(10, shutil.get_terminal_size((80, 24)).columns - 1)
        line = text.strip()
        line = line if len(line) <= limit else line[:limit - 1] + "…"
        sys.stdout.write("\r\x1b[2K" + dim(line))
        sys.stdout.flush()
        self._shown = True

    def clear(self) -> None:
        if self.live and self._shown:
            sys.stdout.write("\r\x1b[2K")
            sys.stdout.flush()
            self._shown = False


def next_line(command: str, why: str = "") -> str:
    """The last line of a result: the most useful command to run now."""
    text = f"Next: {command}" + (f"  ({why})" if why else "")
    return paint(text, INFO) if colour_on() else text


def follow_up(title: str, lines: Iterable[str]) -> list[str]:
    """A highlighted block: a yellow bar down its left side in colour, a plain frame without."""
    lines = list(lines)
    if colour_on():
        edge = paint("┃", WARN)
        return [f"{edge} {paint(title, WARN, bold=True)}"] + [f"{edge} {line}" for line in lines]
    rule = "-" * max(len(title), 40)
    return [rule, title] + lines + [rule]


def result(verdict_text: str, tone: str, summary: list[str], *, summary_title: str | None = "Summary",
           note: list[str] | None = None, follow: tuple[str, list[str]] | None = None, details: list[str] | None = None,
           details_title: str = "Details", next_command: str | None = None, next_why: str = "") -> list[str]:
    """One result in the shape every command uses: verdict (with an optional dim note under
    it), summary, follow-up, details, next. No summary title when `summary_title` is None."""
    out = [verdict(verdict_text, tone)] + [dim(n) for n in note or []] + [""]
    out += ([heading(summary_title)] if summary_title else []) + summary
    if follow and follow[1]:
        out += [""] + follow_up(*follow)
    if details:
        out += ["", heading(details_title)] + details
    if next_command:
        out += ["", next_line(next_command, next_why)]
    return out
