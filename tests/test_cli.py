"""The command-line tool and the built-in demo."""
import re
from datetime import datetime, timedelta, timezone

import pytest

from dexraflow import __version__, cli, rulesfile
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
                     "Manager told; reassignment waits for your approval", "is now 'undone'", "0 new actions", "Dexraflow scorecard",
                     "Give them to Jo Placeholder", "weekend_owner_id", "before: 60", "Every check would be off", "no lead or contact data"):
        assert expected in text, expected
    emails = set(re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", text))
    assert emails and all(e.endswith("@example.com") for e in emails)            # made-up people only


def test_version_and_help(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0 and f"dexraflow {__version__}" in capsys.readouterr().out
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
    engine.run = lambda dry_run=False: world.run(dry_run=dry_run)     # the fixed test clock, not today's date
    assert cli.cmd_run(engine, True, out.append) == 0
    assert out[0] == "Dry run: 1 request is stuck; nothing was changed, logged or posted."      # the verdict comes first
    assert "would assign owner for stuck@example.com" in "\n".join(out) and "Dry run: nothing was changed" in "\n".join(out)
    assert out[-1] == "Next: dexraflow run  (do it for real)"
    out.clear()
    engine.run = lambda dry_run=False: world.run()                 # the fixed test clock
    assert cli.cmd_run(engine, False, out.append) == 0 and "[suggested] stuck@example.com" in "\n".join(out)
    assert out[-1].startswith("Next: dexraflow apply ")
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
    answer = ["y"]
    call = lambda *argv: cli.cmd_suggest(list(argv), world.storage, OWNERS, world.rules_path, out.append,   # noqa: E731
                                         confirm=lambda prompt: answer[0])
    assert call() == 0 and "change: weekend_owner_id: empty -> Jo Placeholder" in "\n".join(out)
    pid = out[0].split("]")[0].lstrip("[")
    assert call("apply", "nope") == 1
    out.clear()
    answer[0] = "n"                                                       # the change is shown, then nothing is written
    assert call("apply", pid) == 1 and '+weekend_owner_id: "33"' in "\n".join(out) and "Not applied" in out[-1]
    assert load_rules(world.rules_path)["weekend_owner_id"] is None
    answer[0] = "y"
    out.clear()
    assert call("apply", pid) == 0 and '+weekend_owner_id: "33"' in "\n".join(out)
    assert load_rules(world.rules_path)["weekend_owner_id"] == "33" and rulesfile.history(world.rules_path)[0]["by"] == "suggest"
    assert call("history") == 0 and call("undo") == 0 and load_rules(world.rules_path)["weekend_owner_id"] is None
    assert call("undo") == 1 and call("nonsense") == 1


def test_the_demo_explains_the_older_sample_requests_before_the_scorecard():
    out = []
    assert run_demo(out.append) == 0
    text = "\n".join(out)
    m = re.search(r"it also includes\s+(\d+) older sample requests that were already in the history \((\d+) \+ (\d+) = (\d+)\)", text)
    assert m, "the demo does not explain the older sample requests"
    older, older_again, live, total = map(int, m.groups())
    assert older == older_again and live == 5 and older + live == total and older > 0
    assert f"Demo requests received        {total}" in text                 # the same total the scorecard shows
    assert text.index("older sample requests") < text.index("Dexraflow scorecard")
    assert "Followed 5 demo requests" in text
    done = int(re.search(r"  total\s+(\d+)", text).group(1))
    listed = re.search(r"What Dexraflow did.*?\n((?:\s+[a-z ]+\s+\d+\n)+?)\s+total", text, re.S).group(1)
    assert sum(int(n) for n in re.findall(r"(\d+)\s*$", listed, re.M)) == done   # the list adds up to its total
    assert re.search(rf"Caught by Dexraflow\s+\d+ requests: {done} actions done", text)
    assert re.search(r"Reached the CRM\s+\d+ \(100%; 1 created by Dexraflow\)", text)
    assert "Why Jo Placeholder: answered" in text


def test_demo_short_shows_only_the_first_three_steps(capsys):
    out = []
    assert run_demo(out.append, short=True) == 0
    text = "\n".join(out)
    assert " 1. Every write starts off" in text and " 2. Turn the rules on" in text and " 3. Approve the suggestion" in text
    for later in (" 4. ", " 5. ", " 6. ", " 7. ", "Look-back audit", "Dexraflow scorecard", "dexraflow suggest apply", "dexraflow ask \""):
        assert later not in text, later
    assert out[-2].endswith("`dexraflow demo` goes on to the scorecard, the suggestions, `ask` and the look-back audit.")
    assert out[-1] == "Next: dexraflow demo  (the whole walk-through)"
    assert len(out) < 45                                                    # short enough for a recording
    assert cli.main(["demo", "--short"]) == 0
    printed = capsys.readouterr().out
    assert "That is the short version." in printed and "The scorecard" not in printed
    full = []
    run_demo(full.append)
    steps = text[text.index("=" * 72):text.index("\n\nThat is the short version")]
    assert steps in "\n".join(full)                                       # the same first three steps as the full demo
    assert "4. The scorecard" not in text.split("=" * 72)[0] and "4. The scorecard" in "\n".join(full).split("=" * 72)[0]
