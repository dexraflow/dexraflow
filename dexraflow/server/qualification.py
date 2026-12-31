"""The lock on writing. A server for customers writes nothing to their services until it is recorded for this very server that all fifteen security
requirements were shown on it (docs/recovery/security.md).

The record is a small file that people write, at the place that DEXRAFLOW_QUALIFICATION names. It is no part of the database, and no answer of the API or the
database can take its place: the worker reads it by itself, again before each write. Without it, or when it cannot be read, nothing is written. There is no other way to switch
writing on. A `test` server writes only to the accounts on its list, and a `local` one belongs to one customer on this computer: these two have no record.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from ..errors import DexraflowError
from ..util import spelled, utcnow
from .journal_s3 import open_file

SETTING, OFF = "DEXRAFLOW_QUALIFICATION", "writes_off"
WITHOUT = ("test", "local")              # environments without a record. Any other word, also none at all, needs one
REQUIREMENTS = {                         # as they are called in docs/recovery/security.md
    "S1": "Customers cannot reach each other", "S2": "Keys are encrypted, and only the worker opens them", "S3": "No key in a log, answer, error, job or table",
    "S4": "Only a signed-in approver approves", "S5": "A key or person is turned off at once", "S6": "n8n only at public addresses",
    "S7": "An n8n address belongs to one company", "S8": "Connecting HubSpot only in the browser of the admin who began it",
    "S9": "Values of leads only in plans, operations and results", "S10": "Limits for each customer", "S11": "The audit log only grows, and is copied",
    "S12": "Encrypted on the way and at rest, backups too", "S13": "Control and invisible characters are shown, not carried out",
    "S14": "Test and production are apart", "S15": "The server cannot approve by itself",
}
SAYS = ("on", "by", "evidence")
LONGEST = 1000                           # characters of a name or of where the proof is
# What a customer reads. Why exactly is for whoever runs the server: `dexraflow-server qualification`, and the worker's log
NOT_YET = "This server does not write to any service yet"
WORKS = "Looking for failed executions and making plans work as usual. Whoever runs this server switches writing on, after its security requirements were shown."
UNREADABLE = "it cannot be read at the moment whether this server may write"


@dataclass(frozen=True)
class Found:
    """`why` nothing may be written, or "". For whoever runs the server."""
    why: str = ""
    unread: bool = False                 # the store did not answer. That can be over in a minute, everything else stays until somebody changes it
    shown: dict[str, dict[str, str]] = field(default_factory=dict)       # requirement -> what is recorded, when nothing is wrong with it
    wrong: dict[str, str] = field(default_factory=dict)                  # requirement, or "" for the record itself -> what is wrong


def refused(cause: str = "Nothing was written.") -> DexraflowError:
    return DexraflowError("DX302", NOT_YET, cause, WORKS, reason=OFF)


def named() -> Any:
    """The record that the settings name, or None. At a server that has none it is refused: whoever sets it there takes that server for another one."""
    where = os.environ.get(SETTING, "").strip()
    if where and (kind := os.environ.get("DEXRAFLOW_ENVIRONMENT") or "local") in WITHOUT:
        raise DexraflowError("DX102", f"{SETTING} is only for a server with DEXRAFLOW_ENVIRONMENT=production, and this one is {kind}", "It would count for nothing here.",
                             "Remove it. A test server writes to the accounts in DEXRAFLOW_TEST_ACCOUNTS, whatever a record says.")
    return open_file(where) if where else None


def look(record: Any, server: tuple[str, str], clock: Callable[[], datetime] = utcnow) -> Found:
    """May this server write? Read anew each time, like the worker's list of approvers, so that a record that is taken away counts at once."""
    if server[1] in WITHOUT:
        return Found()
    if record is None:
        return Found(f"{SETTING} is not set")
    try:
        text = record.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Found(f"there is no record at {record}")
    except OSError as e:
        return Found(f"the record at {record} cannot be read ({type(e).__name__})", unread=True)
    except ValueError:
        return Found("the record is no text", wrong={"": "it is no text in UTF-8"})
    shown, wrong = check(text, server[0], clock())
    missing = [s for s in REQUIREMENTS if s not in shown and s not in wrong and "" not in wrong]
    said = [*(f"{s}: {why}" if s else why for s, why in wrong.items()), *([f"missing: {', '.join(missing)}"] if missing else [])]
    return Found("; ".join(said), shown=shown, wrong=wrong)


def check(text: str, server: str, now: datetime) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """(what is shown, what is wrong). As strict as it can be: what somebody mistyped must not count for something, and must not be passed over."""
    def once(pairs: list[tuple[str, Any]]) -> dict:
        out = dict(pairs)
        if len(out) < len(pairs):               # JSON takes the last one, and a person reads the first
            names = [k for k, _ in pairs]
            raise KeyError(next(k for k in names if names.count(k) > 1))
        return out
    try:
        said = json.loads(text, object_pairs_hook=once)
    except KeyError as e:
        return {}, {"": f"{_word(e.args[0])} is in it twice"}
    except (ValueError, RecursionError) as e:
        return {}, {"": "it is not JSON" + (f" (line {e.lineno})" if isinstance(e, json.JSONDecodeError) else "")}
    if not isinstance(said, dict):
        return {}, {"": "it has to be an object with `server` and `requirements`"}
    if odd := [k for k in said if k not in ("server", "requirements")]:
        return {}, {"": f"{_word(odd[0])} does not belong in it"}
    if said.get("server") != server:
        return {}, {"": "it does not say for which server it is" if not said.get("server") else f"it is for another server ({_word(said['server'])}), and this one is {server}"}
    rows = said.get("requirements")
    if not isinstance(rows, dict):
        return {}, {"": "`requirements` is missing, or is not an object"}
    if odd := [k for k in rows if k not in REQUIREMENTS]:
        return {}, {"": f"there is no requirement {_word(odd[0])}: they are S1 to S15"}
    begun = {s: row for s, row in rows.items() if row != dict.fromkeys(SAYS, "")}          # one of the template that nobody filled in yet is missing, not wrong
    wrong = {s: why for s, row in begun.items() if (why := _row(row, now))}
    return {s: begun[s] for s in REQUIREMENTS if s in begun and s not in wrong}, wrong


def _row(row: Any, now: datetime) -> str:
    """What is wrong with one requirement, or ""."""
    if not isinstance(row, dict):
        return "it has to be an object with `on`, `by` and `evidence`"
    if odd := [k for k in row if k not in SAYS]:
        return f"{_word(odd[0])} does not belong in it"
    for k in SAYS:
        if not isinstance(row.get(k), str) or not row[k].strip():
            return f"`{k}` is empty or no text"
        if len(row[k]) > LONGEST or spelled(row[k]) != row[k]:       # it is shown in a terminal
            return f"`{k}` is too long, or has a character that does not show"
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", row["on"]):
            raise ValueError
        on = datetime.strptime(row["on"], "%Y-%m-%d").date()
    except ValueError:
        return "`on` is not a day like 2027-01-15"
    return f"`on` is {on}, and that is in the future (days count in UTC)" if on > now.astimezone(timezone.utc).date() else ""


def _word(x: Any) -> str:
    return f"`{spelled(str(x))[:80]}`"


def template(server: str) -> str:
    """To be filled in. As it is it counts for nothing: every field is empty."""
    rows = ",\n".join(f'    "{s}": {json.dumps(dict.fromkeys(SAYS, ""))}' for s in REQUIREMENTS)
    return f'{{\n  "server": "{server}",\n  "requirements": {{\n{rows}\n  }}\n}}'


def report(found: Found, server: tuple[str, str], put_back: str = "", held: str = "") -> list[str]:
    """For `dexraflow-server qualification`. `put_back` is the last day on which the database was put back, `held` why nothing is done at the moment."""
    lines = [f"Server {server[0]} ({server[1]})", ""]
    for s, name in REQUIREMENTS.items():
        row = found.shown.get(s)
        stands = f"shown on {row['on']} by {row['by']}: {row['evidence']}" if row else f"WRONG: {found.wrong[s]}" if s in found.wrong else "not known" if found.unread or "" in found.wrong else "not shown"
        lines.append(f"  {s:<4}{name}\n      {stands}")
    lines.append("")
    if put_back and (old := [s for s, row in found.shown.items() if row["on"] <= put_back]):
        lines += [f"The database was put back on {put_back}. Shown on that day or before: {', '.join(old)}. Look whether they still hold for this database, S12 above all."]
    if held:
        lines += [f"Nothing is done on this server at the moment: {held}."]
    if found.why:
        lines += [f"{len(found.shown)} of {len(REQUIREMENTS)} count. This server writes to no service of a customer: {found.why}."]
    else:
        lines += [f"All {len(REQUIREMENTS)} are recorded for this server, so it may write what an approver signed."]
    return lines
