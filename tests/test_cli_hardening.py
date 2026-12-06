"""The command line when things go wrong: coded errors, --debug, the checks before a run, the lock."""
import os
from pathlib import Path

import pytest

from dexraflow import cli, doctor, logs
from dexraflow.crm.base import CRMError
from dexraflow.crm.memory import MemoryCRM
from tests.conftest import OWNERS

SECRET = "made-up-secret-value-1234567890"


def boom(_args):
    raise RuntimeError(f"unexpected: token={SECRET}")


def test_no_stack_trace_by_default_and_a_masked_one_with_debug(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", SECRET)
    monkeypatch.setattr(cli, "_dispatch", boom)
    assert cli.main(["scorecard"]) == 1
    out = capsys.readouterr().out
    assert "Error DX901 (internal)" in out and "Traceback" not in out and "--debug" in out and SECRET not in out
    for argv in (["--debug", "scorecard"], ["scorecard", "--debug"]):        # the flag works on either side
        assert cli.main(argv) == 1
        out = capsys.readouterr().out
        assert "Traceback" in out and "RuntimeError" in out and SECRET not in out and "***" in out


def test_an_unknown_name_or_a_broken_rules_file_is_explained_not_dumped(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rules.yaml").write_text("reply_window_minutes: soon\n", encoding="utf-8")
    assert cli.main(["scorecard"]) == 1
    out = capsys.readouterr().out
    assert "Error DX101 (configuration)" in out and "line 1" in out and "reply_window_minutes" in out and "Traceback" not in out
    (tmp_path / "rules.yaml").write_text("sources: []\n", encoding="utf-8")
    monkeypatch.setenv("DEXRAFLOW_CRM", "made-up-crm")
    assert cli.main(["apply", "1"]) == 1
    assert "Error DX103 (configuration)" in capsys.readouterr().out


def test_an_error_shown_to_the_user_is_logged_by_code_only(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEXRAFLOW_LOG", "dexraflow.log")
    monkeypatch.setenv("DEXRAFLOW_CRM", "made-up-crm")
    assert cli.main(["apply", "1"]) == 1
    logs.setup(to_file=False)
    assert "Error DX103" in capsys.readouterr().out
    line = (tmp_path / "dexraflow.log").read_text(encoding="utf-8").strip().splitlines()[-1]
    assert line.endswith("code=DX103 type=configuration command=apply")
    assert [(c, n) for c, n, _ in logs.recent_codes()] == [("DX103", 1)]


def test_run_stops_on_a_failed_check_and_lists_limits_otherwise(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    out = []
    bad = doctor.Facts()
    bad.lines.append(doctor.Line(doctor.FAIL, "HubSpot key", "HubSpot rejected the access token.", "c", "f", "DX201"))
    monkeypatch.setattr(doctor, "examine", lambda **kw: bad)
    monkeypatch.setattr(cli, "build_engine", lambda: pytest.fail("the run went on after a failed check"))
    assert cli.start_run(False, out.append) == 1
    assert out[0] == "FAIL  HubSpot key: HubSpot rejected the access token. [DX201]" and "Stopped before reading or changing anything" in out[-1]


def test_run_announces_limits_then_runs_under_a_lock(world, monkeypatch, tmp_path):
    out = []
    facts = doctor.Facts(rules=world.rules, crm="memory", scopes=None, slack=False, writes_allowed=True)
    monkeypatch.setattr(doctor, "examine", lambda **kw: facts)
    engine = world.engine()
    seen = {}
    real = engine.run
    engine.run = lambda dry_run=False: (seen.update(locked=os.path.exists(engine.ctx.storage.lock_path())), real(dry_run=dry_run))[1]
    monkeypatch.setattr(cli, "build_engine", lambda: engine)
    assert cli.start_run(False, out.append) == 0
    assert out[0] == "Before this run, so you know what will not happen:" and "Messages are printed in the terminal" in "\n".join(out[1:4])
    assert seen == {"locked": True} and not os.path.exists(engine.ctx.storage.lock_path())      # held during the run, gone after


class LimitedCRM(MemoryCRM):
    def contacts_created_between(self, since, until):
        raise self._err()

    def contact_by_email(self, email):
        raise self._err()

    @staticmethod
    def _err():
        e = CRMError("HubSpot is limiting requests")
        e.code = "DX401"
        return e


def test_skipped_items_are_printed_at_the_end_with_their_code(world):
    world.crm = LimitedCRM(OWNERS, account_id="acct")
    world.lead("blake.sample@example.com", 300, contact=False)
    out = []
    engine = world.engine()
    engine.run = lambda dry_run=False: world.run()
    assert cli.cmd_run(engine, False, out.append) == cli.EXIT_SKIPPED == 3      # finished, but not everything was handled
    text = "\n".join(out)
    assert "The run finished with skipped items (exit code 3)." in out and out[-1].startswith("Next: dexraflow doctor")
    assert out[0] == "The run finished, but 2 items were skipped because a service failed; nothing was half-changed."
    assert "Skipped 2 items because something outside failed. Nothing was half-changed" in text
    assert "lead blake.sample@example.com: HubSpot is limiting requests [DX401, rate limit] See https://github.com/dexraflow/dexraflow/blob/main/TROUBLESHOOTING.md#dx401" in text
    assert world.crm.writes == []
    doc = (Path(__file__).resolve().parent.parent / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
    assert "| 3 |" in doc and "skipped" in doc.split("| 3 |")[1].splitlines()[0]          # the code is documented


def test_a_clean_run_and_a_dry_run_with_skips_use_the_right_exit_code(world):
    world.lead("ada.example@example.com", 45)
    engine = world.engine()
    engine.run = lambda dry_run=False: world.run()
    assert cli.cmd_run(engine, False, lambda s: None) == 0
    world.crm = LimitedCRM(OWNERS, account_id="acct")
    engine = world.engine()
    assert cli.cmd_run(engine, True, lambda s: None) == cli.EXIT_SKIPPED       # a dry run that could not read everything says so too


def test_an_interrupted_action_is_shown_and_needs_force(world):
    world.rules["actions"] = {**world.rules["actions"], "remind_owner": "suggest"}
    world.lead("ada.example@example.com", 90, owner="11")
    (row,) = [r for r in world.run()["acted"] if r["action"] == "remind_owner"]
    world.storage.update_action(row["id"], status="applying")           # what a killed process leaves behind
    out = []
    engine = world.engine()
    engine.run = lambda dry_run=False: world.run()
    cli.cmd_run(engine, False, out.append)
    assert any("needs a look [applying]" in line and "--force" in line for line in out)
    out.clear()
    assert cli.cmd_action(world.engine(), "apply", str(row["id"]), out.append) == 1 and "--force" in out[0] and world.crm.tasks == {}
    assert cli.cmd_action(world.engine(), "apply", str(row["id"]), out.append, force=True) == 0 and len(world.crm.tasks) == 1


def test_doctor_and_report_bug_are_commands(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["doctor"]) == 1
    assert "FAIL  Setting HUBSPOT_ACCESS_TOKEN" in capsys.readouterr().out
    assert cli.main(["report-bug"]) == 0
    assert "Dexraflow bug report" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []
