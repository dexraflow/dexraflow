"""Findings from a real run on a HubSpot test portal, one test (or a few) each. Fakes only."""
import re
from pathlib import Path

import pytest
import yaml

from dexraflow import cli, doctor, rulesfile
from dexraflow.config import load_rules
from tests.conftest import NOW, OWNERS
from tests.test_rules import TEXT

ROOT = Path(__file__).resolve().parent.parent


def cards(world, title):
    return [c for c in world.cards if c and c["title"] == title]


# ---------------------------------------------------------------- 1: the undo card
def test_the_undo_card_shows_the_direction_of_the_undo_and_no_waiting_time(world):
    world.lead("new@example.com", 45)
    world.run()
    (row,) = [r for r in world.storage.list_actions() if r["action"] == "assign_owner"]
    world.engine().undo(row["id"])
    (card,) = cards(world, "Undone")
    facts = dict(card["facts"])
    assert facts["Owner"] == "Riley Example → Nobody" and "is back with *nobody*" in card["sentence"]
    assert facts["Waiting since the request"] is None
    (assigned,) = cards(world, "Owner assigned")
    assert dict(assigned["facts"])["Owner"] == "Nobody → Riley Example"            # the original change, unchanged


# ---------------------------------------------------------------- 2: nothing new to do
def test_a_run_with_nothing_new_says_so_and_lists_who_still_waits_on_a_person(world):
    world.rules["actions"].update(remind_owner="auto", escalate="off")
    world.lead("owned@example.com", 70, owner="11")                    # no reply after 60 minutes
    world.lead("new@example.com", 45)                                  # no owner after 30 minutes
    world.run()
    (assign,) = [r for r in world.storage.list_actions() if r["action"] == "assign_owner"]
    world.engine().undo(assign["id"])                                  # the user undid the assignment
    out = []
    engine = world.engine()
    engine.run = lambda dry_run=False: world.run()
    assert cli.cmd_run(engine, False, out.append) == 0
    text = "\n".join(out)
    assert out[0] == "Nothing new to do. 2 requests still wait on a person."
    assert "are on track" not in text and re.search(r"Still waiting on a person\s+2\b", text)
    assert re.search(r"Stuck\s+2\b", text)                             # still stuck, though nothing new was done
    assert "new@example.com: no owner after 30 minutes. Undone by you, no owner (action" in text
    assert "Dexraflow does not try it again." in text
    assert "owned@example.com: no logged reply after 60 minutes. Already done (remind owner, action" in text


def test_an_undone_action_is_never_retried(world):
    world.lead("new@example.com", 45)
    world.run()
    (row,) = world.storage.list_actions()
    world.engine().undo(row["id"])
    for _ in range(3):
        report = world.run()
        assert report["acted"] == [] and report["waiting"][0]["status"] == "undone"
    assert len(world.storage.list_actions()) == 1 and world.crm.contact_by_email("new@example.com")["owner_id"] is None


def test_on_track_only_when_nothing_waits(world):
    out = []
    engine = world.engine()
    world.lead("fine@example.com", 5, owner="11")
    engine.run = lambda dry_run=False: world.run()
    cli.cmd_run(engine, False, out.append)
    assert out[0] == "Nothing is stuck: the one request is on track."


# ---------------------------------------------------------------- 3: dry runs
def test_a_dry_run_says_it_is_one_and_counts_only_rules_that_are_on(world):
    world.rules["actions"].update(assign_owner="suggest", create_contact="off", remind_owner="off", escalate="off")
    world.lead("new@example.com", 45)                                  # assign_owner: on
    world.lead("form@example.com", 20, contact=False)                  # create_contact: off
    out = []
    engine = world.engine()
    engine.run = lambda dry_run=False: world.run(dry_run=dry_run)
    cli.cmd_run(engine, True, out.append)
    text = "\n".join(out)
    assert out[0] == "Dry run: 2 requests are stuck; nothing was changed, logged or posted."
    assert "because the rules" not in out[0]
    assert re.search(r"Would do \(not done\)\s+1\b", text) and re.search(r"Off in rules.yaml\s+1\b", text)


def test_with_every_rule_off_it_says_the_rules_are_off(world):
    world.rules["actions"] = {k: "off" for k in world.rules["actions"]}
    world.lead("new@example.com", 45)
    out = []
    engine = world.engine()
    real_run = engine.run
    engine.run = lambda dry_run=False: real_run(NOW, dry_run=dry_run)
    cli.cmd_run(engine, False, out.append)
    assert out[0] == "1 request is stuck; nothing was changed because the rules for it are off."
    assert re.search(r"Would do \(not done\)\s+0\b", "\n".join(out))


# ---------------------------------------------------------------- 4: suggest counts requests
def test_the_stuck_step_counts_each_request_once():
    from dexraflow.suggest import find_proposals
    rules = load_rules(ROOT / "dexraflow" / "default_rules.yaml")
    actions = [{"check_name": c, "lead_key": f"k{i}", "status": "applied"}
               for i in range(11) for c in ("no_owner", "no_reply_remind")]     # 11 requests, each stuck at two steps
    actions = actions[:-1]                                                       # the last one only at no_owner
    found = [p for p in find_proposals([], actions, rules, OWNERS, "UTC") if p["kind"] == "stuck_step"]
    assert found and "11 of 11 stuck requests were stuck waiting for an owner" in found[0]["evidence"][0]


# ---------------------------------------------------------------- 5: escalate in suggest mode
def test_escalate_in_suggest_mode_says_the_manager_was_told_and_the_reassignment_waits(world):
    world.rules["actions"].update(escalate="suggest", remind_owner="off")
    world.lead("late@example.com", 200, owner="11")
    out = []
    engine = world.engine()
    engine.run = lambda dry_run=False: world.run()
    cli.cmd_run(engine, False, out.append)
    (card,) = cards(world, "Manager told; reassignment waits for your approval")
    assert "Nothing changes in the CRM until you approve it." in card["sentence"]
    text = "\n".join(out)
    assert "waits for your approval, late@example.com: Manager told; reassignment waits for your approval" in text
    assert re.search(r"Done by this run\s+0\b", text)                            # the reassignment is not counted as done
    assert world.crm.contact_by_email("late@example.com")["owner_id"] == "11"


def test_escalate_in_suggest_mode_with_one_rep_tells_the_manager_at_once_and_waits_for_nothing(world):
    world.rules.update(rotation_owner_ids=["11"], fallback_owner_id=None)     # one rep: nobody to reassign to
    world.rules["actions"].update(escalate="suggest", remind_owner="off")
    world.lead("late@example.com", 200, owner="11")
    out = []
    engine = world.engine()
    engine.run = lambda dry_run=False: world.run()
    cli.cmd_run(engine, False, out.append)
    text = "\n".join(out)
    (said,) = [s for s in world.said if "Manager told" in s]                 # the manager message went out at once
    assert said.startswith("Manager told; no other rep to reassign to. <@MGR> late@example.com")
    assert "nothing waits for your approval" in said
    assert re.search(r"Waiting for your approval\s+0\b", text) and re.search(r"Done by this run\s+1\b", text)
    assert "waits for your approval" not in text.replace("Waiting for your approval", "")
    assert "dexraflow apply" not in text and "[applied] late@example.com: Manager told; no other rep to reassign to" in text
    (row,) = world.storage.list_actions()
    assert row["status"] == "applied" and row["after_value"]["owner_id"] is None
    assert world.crm.contact_by_email("late@example.com")["owner_id"] == "11"   # nothing changed in the CRM


# ---------------------------------------------------------------- 6: one undo
def test_suggest_undo_and_ask_undo_share_one_history_and_take_a_number(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text(TEXT, encoding="utf-8")
    rulesfile.apply(path, [{"path": "reply_window_minutes", "to": 30}], by="suggest", summary="faster reminders")
    rulesfile.apply(path, [{"path": "escalate_after_minutes", "to": 90}], by="ask", summary="faster escalation")
    rulesfile.apply(path, [{"path": "lookback_days", "to": 14}], by="owners", summary="longer look-back")
    out = []
    assert cli.cmd_ask(["undo", "1"], provider_factory=lambda: 1 / 0, owners={}, path=path, out=out.append) == 0
    assert load_rules(path)["reply_window_minutes"] == 60 and out[-1] == "Undone change 1: faster reminders"
    assert cli.cmd_suggest(["undo"], None, {}, path, out.append) == 0                        # the latest, whoever made it
    assert load_rules(path)["lookback_days"] == 7
    assert cli.cmd_ask(["undo"], provider_factory=lambda: 1 / 0, owners={}, path=path, out=out.append) == 0
    assert load_rules(path)["escalate_after_minutes"] == 120
    assert cli.cmd_suggest(["undo", "x"], None, {}, path, out.append) == 1 and "is not a change number" in out[-1]
    from dexraflow.cli import __doc__ as help_text
    assert "dexraflow suggest undo [n]" in help_text and "`ask undo [n]` is the same" in help_text


# ---------------------------------------------------------------- 7: the writer keeps comments aligned
@pytest.mark.parametrize("path, value", [("reply_window_minutes", 120), ("reply_window_minutes", 5),
                                         ("actions.remind_owner", "suggest"), ("timezone", "America/New_York")])
def test_a_changed_value_keeps_its_comment_in_the_same_column(path, value):
    text = ("timezone: UTC                     # the team\nreply_window_minutes: 60          # remind\n"
            "actions:\n  remind_owner: off               # remind the owner\n")
    new = rulesfile.set_value(text, path, value)
    assert yaml.safe_load(new) is not None
    for old, line in zip(text.splitlines(), new.splitlines()):
        if "#" not in old:
            continue
        if line.index("#") != old.index("#"):                       # only when the value no longer fits before it
            assert line[:line.index("#")].endswith(" ") and not line[:line.index("#")].endswith("  ")
            assert len(line[:line.index("#")].rstrip()) >= old.index("#") - 1
        assert line[line.index("#"):] == old[old.index("#"):]           # the comment itself is untouched


# ---------------------------------------------------------------- 8: Python versions agree
def test_the_tested_python_versions_agree_everywhere():
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    matrix = ci["jobs"]["tests"]["strategy"]["matrix"]["python-version"]
    tested = sorted(set(re.findall(r"3\.\d+", matrix)))
    assert tested == [f"{a}.{b}" for a, b in doctor.TESTED_PYTHON]
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"You need Python {', '.join(tested[:-1])} or {tested[-1]}." in readme
    assert f"python-{tested[0]}%20to%20{tested[-1]}" in readme
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert all(f"Python :: {v}\"" in pyproject for v in tested)


@pytest.mark.parametrize("version, status", [((3, 13, 0), doctor.PASS), ((3, 12, 4), doctor.PASS),
                                              ((3, 10, 0), doctor.PASS),
                                              ((3, 15, 0), doctor.WARN), ((3, 9, 18), doctor.FAIL)])
def test_the_setup_check_judges_python_by_the_tested_versions(version, status):
    f = doctor.Facts()
    doctor.check_python(f, version)
    (line,) = f.lines
    assert line.status == status and "3.10 to 3.13" in line.text


# ---------------------------------------------------------------- 9: every rules change asks first
def test_suggest_apply_writes_nothing_without_a_yes(world, monkeypatch):
    world.rules_path.write_text(TEXT)
    proposal = {"id": "p1", "kind": "x", "title": "Remind sooner.", "evidence": ["made up"],
                "changes": [{"path": "reply_window_minutes", "from": 60, "to": 45}]}
    monkeypatch.setattr(cli, "find_proposals", lambda *a, **k: [proposal])
    out = []

    def eof(prompt):
        raise EOFError                                                   # no terminal: no answer
    assert cli.cmd_suggest(["apply", "p1"], world.storage, OWNERS, world.rules_path, out.append, confirm=eof) == 1
    assert world.rules_path.read_text() == TEXT and "Not applied. rules.yaml is unchanged." in out
