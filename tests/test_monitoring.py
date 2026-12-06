"""`dexraflow check`, `report`, `status` and `monitor`: outcomes, stored findings, alerts and health."""
import json
import os
import stat
from datetime import timedelta

import pytest

from conftest import NOW
from dexraflow import cli, connect, health, monitoring, rules_check
from dexraflow.storage import SqliteStorage

# Built from parts so secret scanners do not mistake this placeholder for a real key.
FAKE_TOKEN = "pat-" + "na1-" + "-".join(["00000000", "0000", "0000", "0000", "000000000000"])


def pinned(world, rules_off=False):
    """An engine whose runs use the fixed test clock, with every action off when asked."""
    if rules_off:
        world.rules["actions"] = {k: "off" for k in world.rules["actions"]}
    engine = world.engine()
    real = engine.run
    engine.run = lambda now=None, dry_run=False: real(NOW, dry_run=dry_run)
    return engine


def fresh(world, rules_off=False):
    """Like pinned, with its own connection to the same database, as each monitor round opens one."""
    engine = pinned(world, rules_off)
    engine.ctx.storage = SqliteStorage(world.storage.path)
    return engine


def stored(world):
    return SqliteStorage(world.storage.path)


def stuck_world(world):
    world.lead("nocontact@example.com", 30, contact=False)
    world.lead("noowner@example.com", 45)
    world.lead("answered@example.com", 10, owner="11")
    return world


def clock(start=NOW):
    t = {"now": start}
    return t, (lambda: t["now"])


# ---------------------------------------------------------------- outcomes
def test_the_five_outcomes_and_only_healthy_means_nothing_is_wrong():
    lead = {"email": "a@example.com"}
    finding = {"email": "a@example.com", "lead_key": "k", "check": "no_owner", "action": "assign_owner", "reason": "r"}
    assert health.outcome({"leads": [lead]})[0] == health.HEALTHY
    assert health.outcome({"leads": [lead], "would": [finding]})[0] == health.FINDINGS
    assert health.outcome({"leads": [lead], "skipped_items": [{"code": "DX401"}]})[0] == health.PARTIAL
    assert health.outcome({"leads": [lead], "would": [finding], "skipped_items": [{}]})[0] == health.PARTIAL
    result, why = health.outcome({"leads": []}, sources_ready=False)
    assert result == health.INSUFFICIENT and "hubspot_form_ids" in why
    result, why = health.outcome({"leads": [], "days": 7})
    assert result == health.INSUFFICIENT and "nothing to check" in why
    assert health.outcome(None, RuntimeError("boom"))[0] == health.FAILED
    assert {health.EXIT_CODES[o] for o in health.OUTCOMES} == {0, 1, 3, 4, 5}
    assert [o for o, code in health.EXIT_CODES.items() if code == 0] == [health.HEALTHY]


def test_a_lead_source_counts_as_set_up_only_when_it_can_produce_requests(monkeypatch):
    assert not health.sources_ready({"sources": ["hubspot_forms", "webhook"], "hubspot_form_ids": []})
    assert health.sources_ready({"sources": ["hubspot_forms"], "hubspot_form_ids": ["f1"]})
    monkeypatch.setenv("LEAD_WEBHOOK_SECRET", "s3cret-value")
    assert health.sources_ready({"sources": ["webhook"], "hubspot_form_ids": []})


# ---------------------------------------------------------------- check
def test_check_is_read_only_reports_each_problem_with_its_id_and_stores_the_result(world):
    stuck_world(world)                                  # every action is auto: check must still change nothing
    out = []
    code = monitoring.cmd_check(pinned(world), out=out.append, now=lambda: NOW)
    text = "\n".join(out)
    assert code == 5 and text.startswith("Reliability check: reliability failures detected.")
    assert "GTM-001  form_no_contact" in text and "nocontact@example.com" in text and "GTM-002  no_owner" in text
    assert "answered@example.com" not in text.split("Problems")[1].split("Details")[0]
    assert "Read-only: nothing was changed in the CRM and nothing was sent." in text
    assert world.storage.list_actions() == [] and world.said == []          # no action logged, no message sent
    assert world.crm.contact_by_email("nocontact@example.com") is None      # nothing created in the CRM
    run = world.storage.list_runs()[0]
    assert run["kind"] == "check" and run["outcome"] == health.FINDINGS and run["new_findings"] == run["findings"] > 0
    assert "example.com" not in json.dumps(run)                              # a run row holds counts, not people


def test_a_second_check_finds_nothing_new_and_a_fixed_problem_is_resolved(world):
    stuck_world(world)
    monitoring.cmd_check(pinned(world), out=lambda _: None, now=lambda: NOW)
    first = {f["key"] for f in world.storage.list_findings()}
    world.crm.set_owner(world.crm.contact_by_email("noowner@example.com")["id"], "11")
    out = []
    monitoring.cmd_check(pinned(world), out=out.append, now=lambda: NOW + timedelta(minutes=5))
    text = "\n".join(out)
    assert "New since the last check   0" in text and "Resolved since then" in text
    still = {f["key"] for f in world.storage.list_findings()}
    assert still < first and not any("noowner" in k and "no_owner" in k for k in still)


def test_a_failed_check_is_stored_as_failed_never_as_a_quiet_day(world):
    engine = world.engine()

    def broken(*a, **k):
        raise ConnectionError("HubSpot could not be reached")
    engine.run = broken
    out = []
    assert monitoring.cmd_check(engine, out=out.append, now=lambda: NOW) == 1
    assert "the check failed to run" in "\n".join(out)
    assert world.storage.list_runs()[0]["outcome"] == health.FAILED
    assert world.storage.list_findings() == []


def test_findings_of_a_partly_failed_check_are_not_marked_resolved(world):
    stuck_world(world)
    monitoring.cmd_check(pinned(world), out=lambda _: None, now=lambda: NOW)
    before = world.storage.list_findings()
    engine = pinned(world)
    real = engine.run
    engine.run = lambda now=None, dry_run=False: {**real(NOW, dry_run=dry_run), "leads": [], "would": [],
                                                  "skipped_items": [{"kind": "lead source", "name": "x", "reason": "r",
                                                                     "code": "DX401", "type": "rate limit"}]}
    assert monitoring.cmd_check(engine, out=lambda _: None, now=lambda: NOW) == 3
    assert world.storage.list_findings() == before


def test_check_as_json(world):
    stuck_world(world)
    out = []
    monitoring.cmd_check(pinned(world), out=out.append, as_json=True, now=lambda: NOW)
    data = json.loads(out[0])
    assert data["outcome"] == "findings" and {f["gtm"] for f in data["findings"]} >= {"GTM-001", "GTM-002"}


def test_check_without_a_key_does_not_run_and_is_recorded_as_failed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = []
    assert cli.start_check(out=out.append) == 1
    assert "The check did not run, so nothing was verified." in "\n".join(out)
    with SqliteStorage(tmp_path / "dexraflow.db") as storage:
        assert storage.list_runs()[0]["outcome"] == health.FAILED


# ---------------------------------------------------------------- report and status
def test_report_reads_the_stored_findings_without_the_network(world):
    out = []
    assert monitoring.cmd_report(world.storage, out=out.append) == 1 and "Run `dexraflow check` first" in out[0]
    stuck_world(world)
    monitoring.cmd_check(pinned(world), out=lambda _: None, now=lambda: NOW)
    out = []
    assert monitoring.cmd_report(world.storage, out=out.append) == 0
    text = "\n".join(out)
    assert "reliability failures detected" in text and "GTM-002" in text and "first seen 2026-11-24 12:00" in text


def test_status_is_ok_only_while_checks_succeed_on_time(world):
    rules = world.rules
    out = []
    assert monitoring.cmd_status(world.storage, rules, out=out.append, now=lambda: NOW) == 1 and "Nothing has run yet" in out[0]
    world.lead("answered@example.com", 10, owner="11")
    world.crm.add_reply(world.crm.contact_by_email("answered@example.com")["id"], "email", NOW - timedelta(minutes=5))
    monitoring.execute(pinned(world), "check", dry_run=True, now=lambda: NOW)
    out = []
    assert monitoring.cmd_status(world.storage, rules, out=out.append, now=lambda: NOW + timedelta(minutes=30)) == 0
    assert out[0].endswith(".") and "Monitoring is working" in out[0]
    late = NOW + timedelta(minutes=60 * 2 + 11)                  # default: stale after 2 x 60 + 10 minutes
    out = []
    assert monitoring.cmd_status(world.storage, rules, out=out.append, now=lambda: late) == 1
    assert "Reliability is not being verified right now" in out[0]


def test_status_says_failing_after_a_failed_check_and_counts_the_streak(world):
    monitoring.execute(pinned(world), "check", dry_run=True, now=lambda: NOW)
    engine = world.engine()
    engine.run = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("down"))
    for i in range(2):
        monitoring.execute(engine, "monitor", dry_run=False, now=lambda: NOW + timedelta(minutes=i + 1))
    info = health.status(world.storage.list_runs(), world.rules, NOW + timedelta(minutes=5))
    assert info["state"] == "failing" and info["failures_in_a_row"] == 2


def test_runs_and_findings_survive_a_restart(world, tmp_path):
    stuck_world(world)
    monitoring.cmd_check(pinned(world), out=lambda _: None, now=lambda: NOW)
    keys = {f["key"] for f in world.storage.list_findings()}
    world.storage.close()
    with SqliteStorage(tmp_path / "t.db") as reopened:
        assert {f["key"] for f in reopened.list_findings()} == keys and reopened.list_runs()[0]["outcome"] == "findings"


# ---------------------------------------------------------------- monitor
def test_monitor_announces_each_new_problem_once_even_across_rounds(world, monkeypatch):
    monkeypatch.setattr(monitoring, "heartbeat", lambda *a, **k: False)
    stuck_world(world)
    out = []
    for i in range(3):
        monitoring.tick(lambda: fresh(world, rules_off=True), alerts=True, out=out.append, now=lambda: NOW + timedelta(minutes=i))
    found = [m for m in world.said if m.startswith("Dexraflow found a stuck demo request")]
    assert len(found) == len(stored(world).list_findings()) >= 2
    assert all("Nothing was changed" in m for m in found)
    assert world.storage.list_actions() == []                     # rules are off: nothing done in the CRM


def test_monitor_without_alerts_sends_nothing_for_findings(world, monkeypatch):
    monkeypatch.setattr(monitoring, "heartbeat", lambda *a, **k: False)
    stuck_world(world)
    monitoring.tick(lambda: fresh(world, rules_off=True), alerts=False, out=lambda _: None, now=lambda: NOW)
    assert not [m for m in world.said if m.startswith("Dexraflow found")]


def test_an_alert_the_notifier_refuses_is_kept_for_the_next_round(world, monkeypatch):
    monkeypatch.setattr(monitoring, "heartbeat", lambda *a, **k: False)
    stuck_world(world)

    def refusing():
        engine = fresh(world, rules_off=True)
        engine.ctx.notifier.send = lambda text, card=None: False
        return engine
    monitoring.tick(refusing, alerts=True, out=lambda _: None, now=lambda: NOW)
    kept = stored(world).queued_messages()
    assert kept and all(m["key"].startswith("finding:") for m in kept)
    info = health.status(stored(world).list_runs(), world.rules, NOW, len(kept))
    assert info["queued_messages"] == len(kept)
    monitoring.tick(lambda: fresh(world, rules_off=True), alerts=True, out=lambda _: None, now=lambda: NOW + timedelta(minutes=1))
    assert stored(world).queued_messages() == []                   # delivered by the next round
    assert sum(m.startswith("Dexraflow found") for m in world.said) == len(kept)


def test_monitor_says_once_when_checking_stops_working_and_once_when_it_is_back(world, monkeypatch):
    monkeypatch.setattr(monitoring, "heartbeat", lambda *a, **k: False)

    def broken():
        engine = fresh(world)
        engine.run = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("down"))
        return engine
    for i in range(3):
        monitoring.tick(broken, alerts=True, out=lambda _: None, now=lambda: NOW + timedelta(minutes=i))
    assert sum(m.startswith("Dexraflow could not check") for m in world.said) == 1
    monitoring.tick(lambda: fresh(world), alerts=True, out=lambda _: None, now=lambda: NOW + timedelta(minutes=5))
    assert world.said[-1] == "Dexraflow is checking your demo requests again."


def test_a_broken_setup_is_a_failed_round_not_a_crash(world):
    def bad_build():
        raise ValueError("rules.yaml, line 3: wrong")
    out, rows = [], []
    assert monitoring.tick(bad_build, alerts=True, out=out.append, now=lambda: NOW, record=rows.append)["outcome"] == health.FAILED
    assert "check failed before it started" in out[0] and rows[0]["outcome"] == health.FAILED


def test_the_heartbeat_is_pinged_only_after_a_successful_round(world, monkeypatch):
    pings = []
    monkeypatch.setattr(monitoring, "heartbeat", lambda *a, **k: pings.append(1) or True)
    monitoring.tick(lambda: fresh(world), alerts=True, out=lambda _: None, now=lambda: NOW)
    def broken():
        engine = fresh(world)
        engine.run = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("down"))
        return engine
    monitoring.tick(broken, alerts=True, out=lambda _: None, now=lambda: NOW)
    assert pings == [1]


def test_heartbeat_does_nothing_without_a_url_and_never_raises(monkeypatch):
    monkeypatch.delenv(monitoring.HEARTBEAT_ENV, raising=False)
    assert monitoring.heartbeat() is False
    assert monitoring.heartbeat("https://hc.example.com/ping/x", get=lambda: (_ for _ in ()).throw(OSError("no"))) is False
    assert monitoring.heartbeat("https://hc.example.com/ping/x", get=lambda: None) is True


def test_after_a_failure_the_next_round_comes_sooner_but_never_later_than_the_interval():
    hour = timedelta(minutes=60)
    assert monitoring.next_wait(hour, 0) == 3600
    assert [monitoring.next_wait(hour, n) for n in (1, 2, 3, 7, 20)] == [60, 120, 240, 3600, 3600]


def test_monitor_runs_the_given_rounds_and_waits_between_them(world, monkeypatch):
    monkeypatch.setattr(monitoring, "heartbeat", lambda *a, **k: False)
    waits, out = [], []
    code = monitoring.monitor(lambda: fresh(world), {"monitor": {"every_minutes": 15}}, out=out.append,
                              sleep=waits.append, now=lambda: NOW, rounds=2)
    assert code == 0 and sum(waits) == 15 * 60 and len(stored(world).list_runs()) == 2
    assert "Monitoring every 15 minutes" in out[0] and "only while this process runs" in out[1] and out[-1] == "Monitoring stopped."


def test_monitor_once_returns_the_outcome_code(world, monkeypatch):
    monkeypatch.setattr(monitoring, "heartbeat", lambda *a, **k: False)
    stuck_world(world)
    assert monitoring.monitor(lambda: pinned(world, rules_off=True), {}, once=True, out=lambda _: None,
                              sleep=lambda s: None, now=lambda: NOW) == 5


def test_monitor_rejects_an_interval_out_of_range(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["monitor", "--every", "1"]) == 1
    assert "--every must be 5 to 1440 minutes" in capsys.readouterr().out


# ---------------------------------------------------------------- configuration
def test_checks_and_monitor_settings_are_validated_with_line_and_field():
    text = "checks:\n  no_owner: maybe\n  no_ownr: false\nmonitor:\n  every_minutes: 2\n  alert_new_findings: yes please\n  stale_after: 5\n"
    found = {p.field: p for p in rules_check.problems(text, ["assign_owner"], ["webhook"], ["no_owner", "form_no_contact"])}
    assert "must be true" in found["checks.no_owner"].message and found["checks.no_owner"].line == 2
    assert "Did you mean `no_owner`" in found["checks.no_ownr"].message
    assert "from 5 to 1440" in found["monitor.every_minutes"].message
    assert "true or false" in found["monitor.alert_new_findings"].message
    assert "not a monitor setting" in found["monitor.stale_after"].message
    assert rules_check.problems("monitor:\n  every_minutes: 30\n  stale_after_minutes: 20\n", [], [], [])[0].field \
        == "monitor.stale_after_minutes"
    assert rules_check.problems("checks:\n  no_owner: false\nmonitor:\n  every_minutes: 15\n", [], [], ["no_owner"]) == []


def test_a_check_turned_off_is_not_run(world):
    world.rules["checks"] = {"no_owner": False}
    names = [c.name for c in cli.enabled_checks(world.rules)]
    assert "no_owner" not in names and "form_no_contact" in names


# ---------------------------------------------------------------- connect and init
def test_connect_without_a_terminal_or_a_key_says_what_to_set_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = []
    assert connect.connect_hubspot(out=out.append, can_ask=False, env_path=tmp_path / ".env") == 1
    text = "\n".join(out)
    assert connect.NEED_TERMINAL in text and "crm.objects.contacts.read" in text and "needed" in text
    assert "crm.objects.contacts.write" in text and "not needed now" in text
    assert list(tmp_path.iterdir()) == []


def test_connect_with_a_rejected_key_is_not_connected(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("HUBSPOT_PORTAL_ID", "12345")

    class Rejecting:
        def request(self, method, url, **kw):
            class R:
                status_code, headers, text = 401, {}, ""

                def json(self):
                    return {"message": "expired"}
            return R()
    out = []
    assert connect.connect_hubspot(out=out.append, can_ask=False, http=Rejecting()) == 1
    text = "\n".join(out)
    assert "HubSpot is not connected yet" in text and FAKE_TOKEN not in text


def test_update_env_keeps_other_lines_and_is_private(tmp_path):
    env = tmp_path / ".env"
    env.write_text("SLACK_WEBHOOK_URL=https://hooks.example.com/x\nHUBSPOT_PORTAL_ID=1\n")
    connect.update_env(env, {"HUBSPOT_ACCESS_TOKEN": "tok-value", "HUBSPOT_PORTAL_ID": "2"})
    lines = env.read_text().splitlines()
    assert lines == ["SLACK_WEBHOOK_URL=https://hooks.example.com/x", "HUBSPOT_ACCESS_TOKEN=tok-value", "HUBSPOT_PORTAL_ID=2"]
    if os.name == "posix":
        assert stat.S_IMODE(env.stat().st_mode) == 0o600


class FormsCRM:
    def __init__(self, forms=None, error=None):
        self.forms, self.error = forms or [], error

    def list_forms(self):
        if self.error:
            raise self.error
        return self.forms


FORMS = [{"id": "f-demo", "name": "Demo request"}, {"id": "f-news", "name": "Newsletter"}, {"id": "f-trial", "name": "Trial"}]


def test_pick_forms_writes_the_chosen_forms_after_a_yes(tmp_path):
    path = tmp_path / "rules.yaml"
    answers = iter(["1,3", "y"])
    out = []
    assert connect.pick_forms(FormsCRM(FORMS), path, ask=lambda _: next(answers), out=out.append) is True
    from dexraflow.config import load_rules
    assert load_rules(path)["hubspot_form_ids"] == ["f-demo", "f-trial"]
    assert set(load_rules(path)["actions"].values()) == {"off"}           # a new rules file starts with every action off
    assert "Saved: demo requests come from Demo request, Trial." in "\n".join(out)


def test_pick_forms_writes_nothing_on_no_or_a_bad_answer(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text("hubspot_form_ids: []\n")
    answers = iter(["2", "n"])
    assert connect.pick_forms(FormsCRM(FORMS), path, ask=lambda _: next(answers), out=lambda _: None) is False
    assert path.read_text() == "hubspot_form_ids: []\n"
    answers = iter(["9", "0", "x"])
    assert connect.pick_forms(FormsCRM(FORMS), path, ask=lambda _: next(answers), out=lambda _: None) is False


def test_pick_forms_explains_a_missing_forms_scope(tmp_path):
    err = RuntimeError("forbidden")
    err.status = 403
    out = []
    assert connect.pick_forms(FormsCRM(error=err), tmp_path / "rules.yaml", ask=lambda _: "", out=out.append) is False
    assert "the key lacks the scope `forms`" in out[0] and not (tmp_path / "rules.yaml").exists()


def test_init_writes_the_rules_file_then_connects(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    calls, out = [], []
    assert connect.init(out=out.append, can_ask=False, connect=lambda **k: calls.append(k) or 0) == 0
    assert (tmp_path / "rules.yaml").exists() and calls
    out.clear()
    connect.init(out=out.append, can_ask=False, connect=lambda **k: 0)
    assert "already here; it was left as it is" in out[0]


def test_list_forms_reads_every_page(monkeypatch):
    from dexraflow.crm.hubspot import HubSpotCRM
    crm = HubSpotCRM(FAKE_TOKEN, "12345", allowed_writes=set())
    pages = iter([{"results": [{"id": "1", "name": "Demo"}], "paging": {"next": {"after": "a"}}},
                  {"results": [{"id": "2", "name": ""}]}])
    seen = []
    monkeypatch.setattr(crm, "_call", lambda method, url, **kw: seen.append((method, kw.get("params"))) or next(pages))
    assert crm.list_forms() == [{"id": "1", "name": "Demo"}, {"id": "2", "name": "form 2"}]
    assert [m for m, _ in seen] == ["GET", "GET"] and seen[1][1]["after"] == "a"


def test_status_and_report_create_nothing_before_the_first_check(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["status"]) == 1 and cli.main(["report"]) == 1
    assert "Nothing has run here yet" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_a_round_that_finds_another_run_holding_the_lock_is_recorded_and_the_monitor_goes_on(world, monkeypatch):
    from dexraflow.lock import RunLock
    monkeypatch.setattr(monitoring, "heartbeat", lambda *a, **k: False)
    held = RunLock(world.storage.lock_path())
    with held:
        out = []
        done = monitoring.tick(lambda: fresh(world), alerts=True, out=out.append, now=lambda: NOW,
                               lock=lambda storage: RunLock(storage.lock_path()))
    assert done["outcome"] == health.FAILED and "this round did not run" in out[0]
    assert stored(world).list_runs()[0]["outcome"] == health.FAILED
