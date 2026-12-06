"""Change rules.yaml safely: edit only the lines that change (comments survive), show the
difference, record every applied change, and undo it.

History lives next to the rules file in `rules.history.jsonl`, one JSON object per line.
"""
from __future__ import annotations

import difflib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from . import rules_schema as schema
from .util import read_text, write_text

HISTORY_SUFFIX = ".history.jsonl"
YAML_WORDS = {"off", "on", "yes", "no", "true", "false", "null", "y", "n"}


class RulesFileError(RuntimeError):
    pass


def history_path(rules_path: Path) -> Path:
    return rules_path.with_name(rules_path.stem + HISTORY_SUFFIX)


def _scalar(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    v = str(v)
    if re.fullmatch(r"[a-z][a-z_]*", v) and v not in YAML_WORDS:
        return v                       # plain words such as auto and suggest stay unquoted
    return json.dumps(v)               # everything else is quoted ("off" would otherwise be read as false)


def _aligned(m: "re.Match[str]", value: str) -> str:
    """The line with its value replaced and its comment (if any) kept at the same column."""
    prefix, old, rest = m.group(1), m.group(2), m.group(3)
    comment = rest.lstrip(" \t")
    if not comment:
        return prefix + value
    column = len(prefix) + len(old) + (len(rest) - len(comment))         # where the # stood
    return prefix + value + " " * max(1, column - len(prefix) - len(value)) + comment


def set_value(text: str, path: str, value: Any) -> str:
    """Return `text` with one field changed. Only that field's line(s) are touched."""
    if not text.endswith("\n"):
        text += "\n"
    if path == schema.ROTATION:
        block = "rotation_owner_ids: []\n" if not value else \
            "rotation_owner_ids:\n" + "".join(f"  - {_scalar(x)}\n" for x in value)
        pattern = re.compile(r"(?m)^rotation_owner_ids:.*\n(?:[ \t]+-.*\n|[ \t]*#.*\n)*")
        return pattern.sub(lambda m: block, text, count=1) if pattern.search(text) else text + block
    if path == "slack_user_ids":
        block = "slack_user_ids: {}\n" if not value else \
            "slack_user_ids:\n" + "".join(f"  {json.dumps(str(k))}: {v if re.fullmatch(r'[UW][A-Z0-9]+', str(v)) else _scalar(str(v))}\n"
                                       for k, v in value.items())
        pattern = re.compile(r"(?m)^slack_user_ids:.*\n(?:[ \t]+\S.*\n|[ \t]*#.*\n)*")
        if pattern.search(text):
            return pattern.sub(lambda m: block, text, count=1)
        anchor = re.search(r"(?m)^manager_slack_mention:.*\n", text)        # next to the other Slack setting
        return text[:anchor.end()] + block + text[anchor.end():] if anchor else text + block
    if path.startswith("actions."):
        key = path.split(".", 1)[1]
        m = re.search(r"(?m)^actions:[ \t]*(#.*)?\n((?:[ \t]+.*\n|[ \t]*\n)*)", text)
        if not m:
            return text + f"actions:\n  {key}: {_scalar(value)}\n"
        body = m.group(2)
        line = re.compile(rf"(?m)^([ \t]+{re.escape(key)}:[ \t]*)([^#\n]*?)([ \t]*(?:#.*)?)$")
        new_body = line.sub(lambda x: _aligned(x, _scalar(value)), body, count=1) if line.search(body) \
            else body + f"  {key}: {_scalar(value)}\n"
        return text[:m.start(2)] + new_body + text[m.end(2):]
    shown = "[" + ", ".join(_scalar(x) for x in value) + "]" if isinstance(value, list) else _scalar(value)   # a list such as hubspot_form_ids
    line = re.compile(rf"(?m)^({re.escape(path)}:[ \t]*)([^#\n]*?)([ \t]*(?:#.*)?)$")
    if line.search(text):
        return line.sub(lambda x: _aligned(x, shown), text, count=1)
    return text + f"{path}: {shown}\n"


def render(old_text: str, changes: list[dict]) -> str:
    """Apply the changes to the file text and prove the result says exactly what was asked."""
    new_text = old_text
    for c in changes:
        new_text = set_value(new_text, c["path"], c["to"])
    old, new = normalise(yaml.safe_load(old_text) or {}), normalise(yaml.safe_load(new_text) or {})
    expected = schema.apply_changes(old, changes)
    if new != expected:
        raise RulesFileError("the edited rules file does not match the requested change; nothing was written")
    return new_text


def diff(old_text: str, new_text: str, name: str = "rules.yaml") -> str:
    lines = difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), f"{name} (now)", f"{name} (after)",
                                 lineterm="", n=1)
    return "\n".join(lines)


def normalise(rules: dict) -> dict:
    """YAML reads a bare `off` as false; treat it as the mode "off"."""
    acts = rules.get("actions")
    if isinstance(acts, dict):
        rules = {**rules, "actions": {k: ("off" if v is False else v) for k, v in acts.items()}}
    return rules


EMPTY = {schema.ROTATION: [], "slack_user_ids": {}}      # what a missing list or mapping is written back as


def with_from(rules: dict, changes: list[dict]) -> list[dict]:
    def was(path: str):
        v = schema.get(rules, path)
        return EMPTY[path] if v is None and path in EMPTY else v
    return [{"path": c["path"], "from": was(c["path"]), "to": c["to"]} for c in changes]


def history(rules_path: Path) -> list[dict]:
    p = history_path(rules_path)
    if not p.exists():
        return []
    return [json.loads(line) for line in read_text(p).splitlines() if line.strip()]


def _append(rules_path: Path, entry: dict) -> dict:
    with open(history_path(rules_path), "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def apply(rules_path: Path, changes: list[dict], *, by: str, summary: str, evidence: list[str] | None = None) -> dict:
    """Write the change to rules.yaml and record it. Returns the history entry."""
    old_text = read_text(rules_path)
    full = with_from(normalise(yaml.safe_load(old_text) or {}), changes)
    new_text = render(old_text, full)
    write_text(rules_path, new_text)
    return _append(rules_path, {"id": len(history(rules_path)) + 1,
                                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                "by": by, "summary": summary, "evidence": evidence or [], "changes": full})


def last_undoable(rules_path: Path, by: str | None = None) -> dict | None:
    entries = history(rules_path)
    undone = {e["undo_of"] for e in entries if e.get("undo_of")}
    for e in reversed(entries):
        if not e.get("undo_of") and e["id"] not in undone and (by is None or e["by"] == by):
            return e
    return None


def undo(rules_path: Path, entry_id: int | None = None, by: str | None = None) -> dict:
    """Put back the values a recorded change replaced. Refuses if they were changed again since."""
    entries = history(rules_path)
    undone = {e["undo_of"] for e in entries if e.get("undo_of")}
    if entry_id is None:
        target = last_undoable(rules_path, by)
        if not target:
            raise RulesFileError("there is no change to undo")
    else:
        target = next((e for e in entries if e["id"] == entry_id and not e.get("undo_of")), None)
        if not target:
            raise RulesFileError(f"change {entry_id} was not found")
        if target["id"] in undone:
            raise RulesFileError(f"change {entry_id} has already been undone")
    old_text = read_text(rules_path)
    current = normalise(yaml.safe_load(old_text) or {})
    moved = [c["path"] for c in target["changes"] if schema.get(current, c["path"]) != c["to"]]
    if moved:
        raise RulesFileError(f"cannot undo change {target['id']}: {', '.join(moved)} was changed again since")
    back = [{"path": c["path"], "from": c["to"], "to": c["from"]} for c in target["changes"]]
    write_text(rules_path, render(old_text, back))
    return _append(rules_path, {"id": len(entries) + 1, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                "by": "undo", "summary": f"undo of change {target['id']}: {target['summary']}",
                                "evidence": [], "changes": back, "undo_of": target["id"]})
