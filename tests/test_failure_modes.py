"""FAILURE_MODES.md must stay true to the code: what it cites exists, and every check is in it."""
import re
from pathlib import Path

from dexraflow import checks

ROOT = Path(__file__).resolve().parent.parent
TEXT = (ROOT / "FAILURE_MODES.md").read_text(encoding="utf-8")
STATUSES = {"Supported", "Experimental", "Reproduced but not yet supported", "Proposed"}


def _entries() -> dict[str, str]:
    parts = re.split(r"^## (GTM-\d{3}): .*$", TEXT, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def test_every_cited_test_and_source_file_exists():
    for path, name in re.findall(r"`(tests/[\w/]+\.py)::(\w+)`", TEXT):
        source = (ROOT / path).read_text(encoding="utf-8")
        assert f"def {name}(" in source, f"FAILURE_MODES.md cites {path}::{name}, which does not exist"
    for name in re.findall(r"`::(\w+)`", TEXT):
        assert any(f"def {name}(" in p.read_text(encoding="utf-8") for p in (ROOT / "tests").rglob("test_*.py")), name
    for path in re.findall(r"\]\((?!https?://|#)([^)#\s]+)", TEXT):
        assert (ROOT / path).exists(), f"FAILURE_MODES.md links to {path}, which does not exist"


def test_each_entry_has_one_known_status_that_matches_the_overview():
    entries = _entries()
    assert list(entries) == [f"GTM-{n:03d}" for n in range(1, len(entries) + 1)]
    overview = dict(re.findall(r"^\| \[(GTM-\d{3})\]\(#[^)]+\) \| [^|]+ \| ([^|]+?) \|$", TEXT, re.M))
    assert set(overview) == set(entries), "every entry is in the overview table, and only those"
    for gid, body in entries.items():
        status = re.search(r"^\| \*\*Status\*\* \| (.+?) \|$", body, re.M).group(1)
        assert status in STATUSES, f"{gid}: unknown status {status!r}"
        assert overview.get(gid) == status, f"{gid}: the overview says {overview.get(gid)!r}, the entry {status!r}"


def test_every_built_in_check_is_the_detection_of_a_supported_failure_mode():
    supported = "".join(b for b in _entries().values() if "| **Status** | Supported |" in b)
    for check in checks.all_checks():
        assert f"dexraflow/checks/{check.name}.py" in supported, f"no supported failure mode names the {check.name} check"
