"""The command-line tool and the built-in demo."""
import re
from datetime import datetime, timedelta, timezone

import pytest

from dexraflow import cli, rulesfile
from dexraflow.config import load_rules
from dexraflow.demo import run_demo
from dexraflow.notify.slack import SlackNotifier, attachment
from tests.conftest import OWNERS
from tests.test_rules import TEXT
from tests.test_suggest import history


def test_demo_runs_the_whole_flow_with_no_accounts_and_no_keys(monkeypatch):
    for key in ("HUBSPOT_ACCESS_TOKEN", "SLACK_WEBHOOK_URL", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("the demo made a network call"))
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("the demo made a network call"))
    out = []
    assert run_demo(out.append) == 0
    text = "\n".join(out)
    for expected in ("would assign owner for blake.sample@example.com", "Owner assigned", "Reminder sent", "Missing contact created",
                     "Escalated: approval needed to reassign", "is now 'undone'", "0 new actions", "Dexraflow scorecard",
                     "Give them to Jo Placeholder", "weekend_owner_id", "before: 60", "Every check would be off", "no lead or contact data"):
        assert expected in text, expected
    emails = set(re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", text))
    assert emails and all(e.endswith("@example.com") for e in emails)            # made-up people only


def test_version_and_help(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0 and "dexraflow 0.1.0" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main([])


def test_run_without_settings_explains_what_to_do(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    for key in ("HUBSPOT_ACCESS_TOKEN", "HUBSPOT_PORTAL_ID", "DEXRAFLOW_CRM"):
        monkeypatch.delenv(key, raising=False)
    assert cli.main(["run", "--dry-run"]) == 1
    out = capsys.readouterr().out
    assert "HUBSPOT_ACCESS_TOKEN" in out and "dexraflow demo" in out


def test_run_and_action_commands_on_the_memory_crm(world):
    world.rules["actions"]["assign_owner"] = "suggest"
    world.lead("stuck@example.com", 45)
    out = []
    engine = world.engine()
    assert cli.cmd_run(engine, True, out.append) == 0 and "would assign owner for stuck@example.com" in out[1] and "Dry run" in out[-1]
    out.clear()
    engine.run = lambda dry_run=False: world.run()                 # the fixed test clock
    assert cli.cmd_run(engine, False, out.append) == 0 and "[suggested] stuck@example.com" in out[1]
    out.clear()
    assert cli.cmd_action(world.engine(), "apply", "1", out.append) == 0 and "is now 'applied'" in out[0]
    assert cli.cmd_action(world.engine(), "undo", "1", out.append) == 0 and cli.cmd_action(world.engine(), "undo", "99", out.append) == 1


def test_slack_card_and_plain_text_fallback():
    card = {"title": "Owner assigned", "sentence": "x had no owner.", "facts": [("Lead", "x"), ("Owner", None)],
            "next_step": "*To undo:* `dexraflow undo 1`", "footer": "Dexraflow action 1 · auto mode", "colour": "fixed"}
    a = attachment("plain", card)
    assert a["color"] == "#0b6e69" and a["fallback"] == "plain" and len(a["blocks"]) == 4 and len(a["blocks"][1]["fields"]) == 1
    sent = []

    class R:
        def __init__(self, code):
            self.status_code = code

    def post(url, json, timeout):
        sent.append(json)
        return R(400 if "attachments" in json else 200)
    assert SlackNotifier("https://hooks.example.com/x", post=post).send("plain", card) is True
    assert list(sent[0]) == ["attachments"] and sent[1] == {"text": "plain"}
    assert SlackNotifier("", post=post).send("plain") is False


def test_suggest_command_lists_applies_and_undoes(world, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    world.rules_path.write_text(TEXT)
    now = datetime.now(timezone.utc)
    base = (now - timedelta(days=now.weekday() + 7)).replace(hour=14, minute=0, second=0, microsecond=0)
    for l in history(base):
        world.storage.upsert_lead(l)
    out = []
    call = lambda *argv: cli.cmd_suggest(list(argv), world.storage, OWNERS, world.rules_path, out.append)   # noqa: E731
    assert call() == 0 and "change: weekend_owner_id: empty -> Jo Placeholder" in "\n".join(out)
    pid = out[0].split("]")[0].lstrip("[")
    assert call("apply", "nope") == 1
    out.clear()
    assert call("apply", pid) == 0 and '+weekend_owner_id: "33"' in "\n".join(out)
    assert load_rules(world.rules_path)["weekend_owner_id"] == "33" and rulesfile.history(world.rules_path)[0]["by"] == "suggest"
    assert call("history") == 0 and call("undo") == 0 and load_rules(world.rules_path)["weekend_owner_id"] is None
    assert call("undo") == 1 and call("nonsense") == 1
