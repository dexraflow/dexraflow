"""The rules schema and safe, undoable edits of rules.yaml."""
import pytest
import yaml

from dexraflow import rules_schema as schema
from dexraflow import rulesfile
from dexraflow.config import ConfigError, load_rules
from tests.conftest import ROOT

OWNERS = {"11", "22", "33"}
TEXT = (ROOT / "rules.yaml").read_text().replace("rotation_owner_ids: []", 'rotation_owner_ids:\n  - "11"\n  - "22"').replace(
    "fallback_owner_id: null", 'fallback_owner_id: "33"').replace('assign_owner: "off"', "assign_owner: auto").replace(
    'remind_owner: "off"', "remind_owner: auto").replace('escalate: "off"', "escalate: suggest").replace('create_contact: "off"', "create_contact: auto")


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "rules.yaml"
    p.write_text(TEXT)
    return p


def ch(p, to):
    return [{"path": p, "to": to}]


def test_shipped_rules_and_packaged_copy_match_and_are_all_off():
    assert (ROOT / "rules.yaml").read_text() == (ROOT / "dexraflow" / "default_rules.yaml").read_text()
    assert set(load_rules(ROOT / "rules.yaml")["actions"].values()) == {"off"}


def test_bad_rules_file_is_a_clear_error(tmp_path):
    p = tmp_path / "rules.yaml"
    p.write_text("actions:\n  escalate: maybe\n")
    with pytest.raises(ConfigError, match="actions.escalate"):
        load_rules(p)
    p.write_text("actions:\n  escalate: off\n")                    # YAML reads a bare off as false
    assert load_rules(p)["actions"]["escalate"] == "off"


def test_schema_lists_every_changeable_field():
    assert "actions.assign_owner" in schema.paths() and "reply_window_minutes" in schema.paths()
    assert "manager_slack_mention" not in schema.paths() and set(schema.describe()) == set(schema.paths())


def test_valid_changes_pass():
    r = yaml.safe_load(TEXT)
    for change in (ch("reply_window_minutes", 30), ch("actions.escalate", "auto"), ch("actions.remind_owner", "off"),
                   ch("weekend_owner_id", "22"), ch(schema.ROTATION, ["22", "11", "33"])):
        assert schema.validate(change, r, OWNERS) == [], change


@pytest.mark.parametrize("change, expect", [
    (ch("manager_slack_mention", "@x"), "not a field that can be changed"), (ch("__class__", "x"), "not a field"),
    (ch("actions.delete_everything", "auto"), "not a field"), (ch("reply_window_minutes", "30"), "whole number"),
    (ch("reply_window_minutes", -5), "whole number"), (ch("reply_window_minutes", True), "whole number"),
    (ch("actions.escalate", "maybe"), "one of"), (ch("weekend_owner_id", "999"), "known owner"),
    (ch(schema.ROTATION, ["11", "11"]), "twice"), (ch("business_hours_start", 20), "start before"),
    (ch("reply_window_minutes", 60), "would not change anything"),
    ([{"path": "reply_window_minutes", "to": 30, "run": "rm -rf /"}], "exactly"), ("x=1", "no changes"),
])
def test_invalid_changes_are_rejected(change, expect):
    errors = schema.validate(change, yaml.safe_load(TEXT), OWNERS)
    assert errors and any(expect in e for e in errors), errors


def test_risky_changes_are_named():
    r = yaml.safe_load(TEXT)
    risk = lambda change: schema.risks(r, schema.apply_changes(r, change), len(OWNERS))   # noqa: E731
    assert "act before your tools" in risk(ch("reply_window_minutes", 0))[0]
    assert "Every check would be off" in risk([{"path": f"actions.{a}", "to": "off"} for a in schema.actions()])[0]
    assert "one person" in risk(ch(schema.ROTATION, ["11"]))[0]
    assert "before, or at the same moment" in risk(ch("escalate_after_minutes", 60))[0]
    assert risk(ch("reply_window_minutes", 30)) == []


def test_edit_touches_only_that_line_and_keeps_comments(path):
    new = rulesfile.render(TEXT, ch("reply_window_minutes", 30) + ch("actions.escalate", "off") + ch(schema.ROTATION, ["22"]))
    assert "reply_window_minutes: 30          # no logged reply: remind the owner" in new and 'escalate: "off"' in new
    assert "# Dexraflow rules." in new and yaml.safe_load(new)["rotation_owner_ids"] == ["22"]
    d = rulesfile.diff(TEXT, new)
    assert "-reply_window_minutes: 60" in d and "+reply_window_minutes: 30" in d and "-timezone" not in d


def test_apply_records_history_and_undo_restores(path):
    e = rulesfile.apply(path, ch("reply_window_minutes", 30), by="suggest", summary="remind sooner", evidence=["x"])
    assert e["id"] == 1 and e["changes"] == [{"path": "reply_window_minutes", "from": 60, "to": 30}]
    rulesfile.apply(path, ch("actions.escalate", "auto"), by="ask", summary="auto escalate")
    assert rulesfile.undo(path)["undo_of"] == 2 and load_rules(path)["actions"]["escalate"] == "suggest"
    rulesfile.undo(path, 1)
    assert path.read_text() == TEXT
    with pytest.raises(rulesfile.RulesFileError):
        rulesfile.undo(path)
    rulesfile.apply(path, ch("reply_window_minutes", 30), by="ask", summary="a")
    rulesfile.apply(path, ch("reply_window_minutes", 45), by="ask", summary="b")
    with pytest.raises(rulesfile.RulesFileError, match="changed again"):
        rulesfile.undo(path, 5)
