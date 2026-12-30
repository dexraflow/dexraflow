"""Small helpers shared across the package. Standard library only."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value: Any) -> datetime | None:
    """ISO 8601 text, epoch milliseconds or a datetime -> timezone-aware datetime (UTC if naive)."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)) or str(value).isdigit():
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)
    d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def iso(value: Any) -> str | None:
    d = parse_ts(value)
    return d.isoformat() if d else None


def fmt_minutes(m: float) -> str:
    if m < 1:
        return f"{int(round(m * 60))} seconds"
    if m >= 120 and m % 60 == 0:
        return f"{int(m // 60)} hours"
    return f"{m:g} minute{'' if m == 1 else 's'}"


def elapsed(delta: timedelta) -> str:
    s = max(0, int(delta.total_seconds()))
    if s < 90:
        return f"{s} sec"
    if s < 90 * 60:
        return f"{s // 60} min"
    if s < 36 * 3600:
        return f"{s / 3600:.1f} h".replace(".0", "")
    return f"{s // 86400} days"


def read_text(path: str | Path) -> str:
    """A text file as UTF-8, whatever the system's own default is. Line ends become \\n."""
    return Path(path).read_text(encoding="utf-8-sig")


def write_text(path: str | Path, text: str) -> None:
    """Write UTF-8 text, keeping the file's own line ends (a file edited on Windows stays CRLF)."""
    p = Path(path)
    try:
        newline = "\r\n" if p.exists() and b"\r\n" in p.read_bytes() else "\n"
    except OSError:
        newline = "\n"
    with open(p, "w", encoding="utf-8", newline=newline) as f:
        f.write(text)


def load_dotenv(path: str | Path = ".env") -> None:
    """Read KEY=value lines from a .env file into the environment (existing values win)."""
    p = Path(path)
    if not p.exists():
        return
    for line in read_text(p).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# Characters that Python calls printable, and that show nothing or only change the one before.
_SHOWS_NOTHING = frozenset({0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, *range(0x180B, 0x1810), *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)})


def visible(c: str) -> bool:
    """Does this character show on a screen as itself? Not a line break, a command to the terminal, or an invisible one."""
    return c.isprintable() and ord(c) not in _SHOWS_NOTHING


def spelled(text: str) -> str:
    """`text` with every character that does not show spelled out."""
    return "".join(c if visible(c) else c.encode("unicode_escape").decode() for c in text)
