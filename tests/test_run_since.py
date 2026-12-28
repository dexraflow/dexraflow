"""`dexraflow run --dry-run --since DATE` (#85): one run looks at requests from a given date
instead of lookback_days, without changing rules.yaml."""
from datetime import datetime, timedelta, timezone

import pytest

from dexraflow import cli
from tests.conftest import NOW


def dry_run_since(world, text: str) -> list[str]:
    """`cmd_run` as `start_run` calls it for `--dry-run --since`, on the fixed test clock."""
    engine = world.engine()
    real_run = engine.run
    engine.run = lambda dry_run=False, since=None: real_run(NOW, dry_run=dry_run, since=since)
    start = cli.since_start(text, world.rules, NOW)
    out: list[str] = []
    assert cli.cmd_run(engine, True, out.append, since=start) == 0
    return out


def test_since_follows_requests_older_than_lookback_days(world):
    world.lead("recent@example.com", 60)
    world.lead("older@example.com", 20 * 24 * 60)            # 20 days ago: outside lookback_days (7)
    assert [lead["email"] for lead in world.run(dry_run=True)["leads"]] == ["recent@example.com"]

    out = "\n".join(dry_run_since(world, "2026-11-01"))
    assert "Followed 2 demo requests since 2026-11-01 (UTC, set with --since)." in out
    assert world.rules["lookback_days"] == 7                  # the rules are not changed


def test_without_since_the_report_still_names_lookback_days(world):
    world.lead("recent@example.com", 60)
    out: list[str] = []
    engine = world.engine()
    real_run = engine.run
    engine.run = lambda dry_run=False: real_run(NOW, dry_run=dry_run)
    assert cli.cmd_run(engine, True, out.append) == 0
    assert "Followed 1 demo request from the last 7 days." in "\n".join(out)


def test_since_starts_at_midnight_in_the_rules_time_zone():
    start = cli.since_start("2026-11-20", {"timezone": "America/New_York"}, NOW)
    assert start.astimezone(timezone.utc) == datetime(2026, 11, 20, 5, 0, tzinfo=timezone.utc)
    assert cli.period_text({}, start) == "since 2026-11-20 (America/New_York, set with --since)"


def test_today_in_the_rules_time_zone_decides_what_is_in_the_future():
    late = datetime(2026, 11, 24, 23, 30, tzinfo=timezone.utc)      # already Nov 25 in Berlin
    assert cli.since_start("2026-11-25", {"timezone": "Europe/Berlin"}, late).date().isoformat() == "2026-11-25"
    with pytest.raises(cli.SinceError, match="in the future"):
        cli.since_start("2026-11-25", {"timezone": "UTC"}, late)


@pytest.mark.parametrize("text,why", [
    ("2026-13-01", "is not a date"),
    ("01-11-2026", "is not a date"),
    ("yesterday", "is not a date"),
    ("2026-11-25", r"is in the future: today is 2026-11-24 \(UTC\)"),
    ((NOW.date() - timedelta(days=366)).isoformat(), "more than 365 days ago"),
])
def test_a_date_the_run_cannot_use_is_refused(text, why):
    with pytest.raises(cli.SinceError, match=why):
        cli.since_start(text, {"timezone": "UTC"}, NOW)


def test_the_oldest_allowed_date_is_365_days_ago():
    oldest = (NOW.date() - timedelta(days=365)).isoformat()
    assert cli.since_start(oldest, {"timezone": "UTC"}, NOW).date().isoformat() == oldest


def test_since_without_dry_run_stops_before_reading_anything(monkeypatch):
    monkeypatch.setattr("dexraflow.doctor.examine", lambda **_: pytest.fail("nothing may be read"))
    out: list[str] = []
    assert cli.start_run(False, out.append, since="2026-11-01") == cli.EXIT_USAGE
    assert out[0].startswith("--since works only with --dry-run") and "Nothing was read or changed" in out[0]


def test_a_wrong_since_stops_before_reading_anything(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("dexraflow.doctor.examine", lambda **_: pytest.fail("nothing may be read"))
    out: list[str] = []
    assert cli.start_run(True, out.append, since="2026-02-30") == cli.EXIT_USAGE
    assert "is not a date" in out[0] and "Nothing was read or changed" in out[0]


def test_the_run_command_takes_since(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "start_run", lambda dry_run, since=None: seen.update(dry_run=dry_run, since=since) or 0)
    assert cli.main(["run", "--dry-run", "--since", "2026-11-01"]) == 0
    assert seen == {"dry_run": True, "since": "2026-11-01"}
