"""The connector kit: list, new and check."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from dexraflow import cli, connector_kit as kit
from dexraflow.capabilities import STATUSES

ROOT = Path(__file__).resolve().parent.parent


def clone(tmp_path: Path) -> Path:
    """An empty stand-in for a clone of the repository."""
    for folder in ("crm", "sources", "notify"):
        (tmp_path / "dexraflow" / folder).mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "dexraflow"\n')
    (tmp_path / ".env.example").write_text("HUBSPOT_ACCESS_TOKEN=\n")
    return tmp_path


def test_list_shows_every_connector_with_a_status():
    rows = {(r["type"], r["name"]): r for r in kit.all_connectors()}
    assert {("crm", "hubspot"), ("source", "hubspot_forms"), ("source", "webhook"), ("notifier", "slack")} <= set(rows)
    assert all(r["status"] in STATUSES for r in rows.values())
    assert rows[("crm", "hubspot")]["status"] == "official"
    out = []
    assert kit.cmd_list(out.append) == 0
    text = "\n".join(out)
    assert "hubspot" in text and "official" in text and "experimental:" in text


@pytest.mark.parametrize("kind,folder,methods", [
    ("crm", "crm", ["owners", "contacts_created_between", "contact_by_email", "contact_by_id", "_write"]),
    ("source", "sources", ["fetch"]),
    ("notifier", "notify", ["send"]),
])
def test_new_creates_the_five_pieces(tmp_path, kind, folder, methods):
    root, out = clone(tmp_path), []
    assert kit.cmd_new("acme_tool", kind, root=root, out=out.append) == 0
    code = (root / "dexraflow" / folder / "acme_tool.py").read_text()
    compile(code, "acme_tool.py", "exec")                                  # the stub is valid Python
    assert 'status = "experimental"' in code and all(f"def {m}(" in code for m in methods)
    assert "official API documentation" in code
    fixtures = sorted((root / "tests" / "connectors" / "fixtures" / "acme_tool").glob("*.json"))
    assert fixtures and all(json.loads(f.read_text())["exchanges"] == [] for f in fixtures)
    test = (root / "tests" / "connectors" / "test_acme_tool_contract.py").read_text()
    compile(test, "test.py", "exec")
    assert "Contract)" in test and "acme_tool" in test
    env = (root / ".env.example").read_text()
    assert env.startswith("HUBSPOT_ACCESS_TOKEN=\n") and "ACME_TOOL_" in env    # added to, not replaced
    assert all(line.endswith("=") for line in env.splitlines() if line.startswith("ACME_TOOL_"))   # names only, no values
    doc = (root / "docs" / "connectors" / "acme_tool.md").read_text()
    assert "Status: experimental" in doc and "Permissions it needs" in doc and "sandbox" in doc
    assert "dexraflow connector check acme_tool" in "\n".join(out)


def test_new_refuses_a_bad_name_a_bad_type_and_an_existing_connector(tmp_path):
    root = clone(tmp_path)
    for name in ("Bad-Name", "9lives", "", "../escape"):
        with pytest.raises(kit.KitError):
            kit.cmd_new(name, "crm", root=root, out=lambda s: None)
    with pytest.raises(kit.KitError):
        kit.cmd_new("acme", "database", root=root, out=lambda s: None)
    kit.cmd_new("acme", "source", root=root, out=lambda s: None)
    before = (root / "dexraflow" / "sources" / "acme.py").read_text()
    with pytest.raises(kit.KitError, match="already exists"):
        kit.cmd_new("acme", "source", root=root, out=lambda s: None)
    assert (root / "dexraflow" / "sources" / "acme.py").read_text() == before


def test_new_and_check_need_a_clone(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["connector", "new", "acme", "--type", "crm"]) == 1
    assert "inside a clone" in capsys.readouterr().out
    assert cli.main(["connector", "new", "acme"]) == 1 and "--type" in capsys.readouterr().out
    assert cli.main(["connector", "check"]) == 1


def run_check(name: str, root: Path) -> subprocess.CompletedProcess:
    code = f"import sys; from pathlib import Path; from dexraflow import connector_kit as k; sys.exit(k.cmd_check({name!r}, root=Path({str(root)!r})))"
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)


def test_check_prints_a_plain_pass_list_for_a_reference_connector():
    done = run_check("slack", ROOT)
    assert done.returncode == 0, done.stdout + done.stderr
    lines = done.stdout.splitlines()
    assert lines[0].startswith("PASS  ") and not any(line.startswith("FAIL") for line in lines)
    assert "slack: 7 passed, 0 failed" in done.stdout
    assert "does not prove it works against the real service" in done.stdout


def test_check_prints_what_failed_and_exits_non_zero(tmp_path):
    folder = tmp_path / "tests" / "connectors"
    folder.mkdir(parents=True)
    (folder / "test_acme_contract.py").write_text(
        'def test_a():\n    """Paging: it reads every page."""\n\n'
        'def test_b():\n    """Credentials: a rejected credential raises a clear error."""\n    assert 1 == 2, "no error was raised"\n')
    done = run_check("acme", tmp_path)
    assert done.returncode == 1
    assert "PASS  Paging: it reads every page." in done.stdout
    assert "FAIL  Credentials: a rejected credential raises a clear error." in done.stdout and "no error was raised" in done.stdout
    assert "acme: 1 passed, 1 failed." in done.stdout and "contract is kept" not in done.stdout


def test_check_of_an_unknown_connector_says_how_to_create_it(tmp_path):
    with pytest.raises(kit.KitError, match="connector new nothing"):
        kit.cmd_check("nothing", root=clone(tmp_path))
