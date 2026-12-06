"""`dexraflow doctor`: every check, on a fake HTTP layer. It never creates, changes or sends anything."""
import sqlite3
from datetime import datetime, timezone
from email.utils import format_datetime

import pytest
import requests

from dexraflow import doctor
from dexraflow.storage import SqliteStorage
from dexraflow.testing import FakeHTTP

TOKEN = "made-up-token-for-doctor-tests-0001"
HOOK = "https://hooks.slack.com/services/T00000000/B00000000/" + "y" * 24
ALL = ["crm.objects.contacts.read", "crm.objects.owners.read", "forms", "sales-email-read", "crm.objects.contacts.write"]
INFO = "/oauth/v2/private-apps/get/access-token-info"


def token_info(scopes=ALL, hub=424242, status=200, date=None):
    headers = {"Date": format_datetime(date or datetime.now(timezone.utc), usegmt=True)}
    return {"request": {"method": "POST", "url": INFO, "json_contains": {"tokenKey": TOKEN}},
            "response": {"status": status, "json": {"userId": 1, "hubId": hub, "appId": 2, "scopes": scopes}, "headers": headers}}


def details(status=200, body=None):
    return {"request": {"method": "GET", "url": "/account-info/v3/details"},
            "response": {"status": status, "json": body if body is not None else {"portalId": 424242}}}


def owners(active=(("101", "Riley"),), archived=()):
    """The two read-only owner calls: active owners, then deactivated ones. Each owner has an
    email here, as HubSpot sends one; the doctor must never print it."""
    def page(rows, flag):
        return {"request": {"method": "GET", "url": "/crm/v3/owners"},
                "response": {"status": 200, "json": {"results": [
                    {"id": i, "firstName": n, "lastName": "Example", "email": f"{n.lower()}.rep@example.com", "archived": flag}
                    for i, n in rows]}}}
    return [page(active, False), page(archived, True)]


SLACK_HEAD = {"request": {"method": "HEAD", "url": "https://hooks.slack.com/"}, "response": {"status": 200, "json": {}}}


@pytest.fixture
def setup(monkeypatch, tmp_path):
    """A folder with a rules file where two rules are on, and a made-up key."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rules.yaml").write_text("timezone: Europe/Berlin\nhubspot_form_ids: [form-1]\nrotation_owner_ids: [101]\n"
                                         "actions:\n  assign_owner: auto\n  remind_owner: suggest\n", encoding="utf-8")
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("HUBSPOT_PORTAL_ID", "424242")
    monkeypatch.setenv("ALLOWED_WRITE_PORTALS", "424242")
    return tmp_path


def check(exchanges, **kw):
    http = FakeHTTP(exchanges, where="doctor")
    out = []
    code = doctor.run(http=http, ai_probe=kw.pop("ai_probe", None), out=out.append, **kw)
    http.assert_done()
    return code, "\n".join(out), http


def lines(text, status):
    return [x for x in text.splitlines() if x.startswith(status.upper())]


@pytest.mark.parametrize("ai_installed", [True, False])
def test_with_no_keys_it_fails_helpfully_and_touches_nothing(monkeypatch, tmp_path, ai_installed):
    """The same on every contributor's machine, with or without the optional AI package."""
    import sys
    import types
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "anthropic", types.ModuleType("anthropic") if ai_installed else None)   # None: not installed
    code, text, http = check([])
    assert code == 1 and http.calls == []                                   # no key: nothing is called
    assert "FAIL  Setting HUBSPOT_ACCESS_TOKEN: is not set. [DX102]" in text and "dexraflow demo" in text
    assert "Cause:" in text and "Fix:" in text and "TROUBLESHOOTING.md#dx102" in text and "Traceback" not in text
    assert "PASS  Python" in text and text.splitlines()[0] == "Not ready: 2 checks failed."
    counts = "  4 passed, 5 warnings, 2 failed." if ai_installed else "  5 passed, 4 warnings, 2 failed."
    assert counts in text and text.splitlines()[-1] == "Next: dexraflow connect hubspot  (the guided setup connects HubSpot)"
    assert ("WARN  AI key: is not set" in text) == ai_installed and ("PASS  AI key: is not set up" in text) != ai_installed
    assert list(tmp_path.iterdir()) == []                                   # no database, no log, no lock was created


def test_a_good_setup_passes_and_checks_each_scope(setup):
    code, text, http = check([token_info(), *owners()])
    assert code == 0 and not lines(text, "fail") and text.startswith("Ready")
    assert text.splitlines()[-1] == "Next: dexraflow check  (find stuck demo requests now; read-only)"
    for scope in ALL:
        assert f"PASS  HubSpot scope {scope}: is granted" in text
    assert "PASS  HubSpot key: is valid" in text and "in step with HubSpot's clock" in text
    assert "Europe/Berlin" in text and TOKEN not in text
    assert [c["method"] for c in http.calls] == ["POST", "GET", "GET"]      # read-only questions to HubSpot
    assert "PASS  Rotation: 1 rep takes new demo requests in turn." in text and "@example.com" not in text


def test_only_the_scopes_for_switched_on_features_are_asked_for(setup):
    (setup / "rules.yaml").write_text("timezone: Europe/Berlin\n", encoding="utf-8")       # every action off, no forms
    code, text, _ = check([token_info(["crm.objects.contacts.read", "crm.objects.owners.read", "sales-email-read"])])
    assert code == 0 and "crm.objects.contacts.write" not in text and "HubSpot scope forms" not in text


def test_missing_scopes_are_named_one_per_line(setup):
    code, text, _ = check([token_info(["crm.objects.owners.read"])])
    assert code == 1
    assert "FAIL  HubSpot scope crm.objects.contacts.read: is not granted. It is needed to read contacts, calls and meetings. [DX301]" in text
    assert "WARN  HubSpot scope crm.objects.contacts.write: is not granted. It is needed to carry out the rules that are on (assign_owner, remind_owner). [DX301]" in text
    assert "WARN  HubSpot scope forms" in text and "WARN  HubSpot scope sales-email-read" in text
    assert "Add the scope named above to the app in HubSpot" in text


def test_a_wrong_or_expired_key_fails_without_showing_it(setup):
    code, text, _ = check([token_info(status=401), details(401, {"category": "INVALID_AUTHENTICATION"})])
    assert code == 1 and "FAIL  HubSpot key: HubSpot rejected the access token. [DX201]" in text and TOKEN not in text
    assert "HubSpot scope" not in text                                      # nothing more is asked of a rejected key
    code, text, _ = check([token_info(status=401), details(401, {"category": "EXPIRED_AUTHENTICATION"})])
    assert code == 1 and "because it has expired" in text


def test_a_key_for_another_account_fails(setup):
    code, text, _ = check([token_info(hub=999)])
    assert code == 1 and "belongs to account 999" in text and "[DX202]" in text


def test_a_key_whose_scopes_cannot_be_listed_is_a_warning(setup):
    code, text, _ = check([token_info(status=400), details()])
    assert code == 0 and "PASS  HubSpot key: is valid" in text and "WARN  HubSpot scopes: could not be listed" in text


def test_hubspot_down_is_reported_as_unavailable(setup, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)

    class Down:
        def request(self, *a, **k):
            raise requests.ConnectionError("no route to host")
    out = []
    assert doctor.run(http=Down(), ai_probe=None, out=out.append) == 1
    assert any("HubSpot did not answer" in x and "[DX501]" in x for x in out)


def test_slack_is_only_reached_never_posted_to_unless_asked(setup, monkeypatch):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", HOOK)
    code, text, http = check([token_info(), SLACK_HEAD, *owners()])
    assert code == 0 and "PASS  Slack: hooks.slack.com answers" in text and "--send-test" in text
    assert [c["method"] for c in http.calls] == ["POST", "HEAD", "GET", "GET"] and "y" * 24 not in text
    assert all("hooks.slack.com/services" not in c["url"] for c in http.calls)     # the webhook itself was not used
    sent = {"request": {"method": "POST", "url": "hooks.slack.com/services", "json_contains": {"text": doctor.TEST_MESSAGE}},
            "response": {"status": 200}}
    code, text, _ = check([token_info(), sent, *owners()], send_test=True)
    assert code == 0 and "PASS  Slack: took the test message" in text
    revoked = {**sent, "response": {"status": 404}}
    code, text, _ = check([token_info(), revoked, *owners()], send_test=True)
    assert code == 1 and "FAIL  Slack: rejected the webhook (HTTP 404). [DX203]" in text and "y" * 24 not in text


def test_storage_is_proven_readable_and_writable_without_being_changed(setup):
    db = setup / "dexraflow.db"
    SqliteStorage(db).upsert_lead({"lead_key": "424242:ada.example@example.com", "email": "ada.example@example.com"})
    before = db.read_bytes()
    code, text, _ = check([token_info()])
    assert code == 0 and "PASS  Storage: dexraflow.db can be read and written." in text
    assert db.read_bytes() == before and sorted(p.name for p in setup.iterdir()) == ["dexraflow.db", "rules.yaml"]
    holder = sqlite3.connect(db)
    holder.execute("begin exclusive")                                       # another program holds the database
    try:
        code, text, _ = check([token_info()])
    finally:
        holder.rollback()
        holder.close()
    assert code == 1 and "FAIL  Storage" in text and "[DX502]" in text
    (setup / "dexraflow.db.lock").write_text("{}", encoding="utf-8")
    code, text, _ = check([token_info()])
    assert code == 0 and "a run lock is present" in text and "[DX503]" in text


def test_a_broken_rules_file_fails_with_its_line(setup):
    (setup / "rules.yaml").write_text("timezone: UTC\nreply_window_minutes: soon\n", encoding="utf-8")
    code, text, _ = check([token_info()])
    assert code == 1 and "FAIL  Rules file: rules.yaml, line 2, field `reply_window_minutes`" in text and "[DX101]" in text


def test_the_ai_key_is_checked_only_when_it_is_set(setup, monkeypatch):
    pytest.importorskip("anthropic")
    code, text, _ = check([token_info()])
    assert "WARN  AI key: is not set" in text and "[DX204]" in text and code == 0
    monkeypatch.setenv("ANTHROPIC_API_KEY", "made-up-ai-key-000000")
    seen = []
    code, text, _ = check([token_info()], ai_probe=seen.append)
    assert code == 0 and "PASS  AI key: is valid." in text and seen == ["made-up-ai-key-000000"] and "made-up-ai-key" not in text

    class AuthenticationError(Exception):
        pass

    def reject(key):
        raise AuthenticationError(f"bad key {key}")
    code, text, _ = check([token_info()], ai_probe=reject)
    assert code == 1 and "FAIL  AI key: was rejected by the AI provider. [DX205]" in text and "made-up-ai-key" not in text


def test_a_wrong_clock_and_an_unset_time_zone_are_warnings(setup, monkeypatch):
    code, text, _ = check([token_info(date=datetime(2020, 1, 1, tzinfo=timezone.utc))])
    assert code == 0 and "WARN  Clock" in text and "minutes away from HubSpot's clock" in text
    f = doctor.Facts(rules={"timezone": "Not/AZone"})
    doctor.check_clock(f, None)
    assert f.lines[-1].status == doctor.FAIL and f.lines[-1].code == "DX104"


def test_a_time_zone_that_is_not_set_is_a_warning_that_names_the_assumed_zone(setup):
    code, text, _ = check([token_info()])                                   # the fixture's rules file sets Europe/Berlin
    assert "PASS  Time zone: weekends and business hours are judged in Europe/Berlin" in text
    (setup / "rules.yaml").write_text("lookback_days: 7\n", encoding="utf-8")           # a rules file with no timezone line
    code, text, _ = check([token_info()])
    assert code == 0                                                        # a warning, not a failure
    assert "WARN  Time zone: `timezone` is not set in the rules file, so UTC is assumed" in text and "[DX104]" in text
    assert "Add a line such as `timezone: Europe/Berlin`" in text
    (setup / "rules.yaml").write_text("timezone: UTC\n", encoding="utf-8")              # UTC chosen on purpose: no warning
    code, text, _ = check([token_info()])
    assert "PASS  Time zone: weekends and business hours are judged in UTC" in text
    (setup / "rules.yaml").unlink()                                         # no rules file at all
    code, text, _ = check([token_info()])
    assert "so UTC is assumed" in text


def test_weekends_and_business_hours_are_judged_in_the_rules_time_zone(world):
    from datetime import timedelta
    from tests.conftest import NOW
    saturday_morning_utc = NOW.replace(day=28, hour=3)                      # Saturday 03:00 UTC is Friday evening in Los Angeles
    lead = {"started_at": saturday_morning_utc}
    world.rules.update(weekend_owner_id="33", after_hours_owner_id="22", timezone="UTC")
    assert world.engine().ctx.routed_owner(lead) == "33"                    # weekend in UTC
    world.rules["timezone"] = "America/Los_Angeles"
    assert world.engine().ctx.routed_owner(lead) == "22"                    # Friday 19:00 there: after hours, not the weekend
    assert world.engine().ctx.routed_owner({"started_at": saturday_morning_utc - timedelta(hours=5)}) is None   # Friday 14:00: business hours


def test_limits_are_listed_before_a_run_in_plain_words(setup, monkeypatch):
    monkeypatch.setenv("ALLOWED_WRITE_PORTALS", "")
    code, text, _ = check([token_info(["crm.objects.contacts.read", "crm.objects.owners.read"])])
    assert code == 0 and "With this setup, a run will work with these limits:" in text
    assert "The rule `assign_owner` is on, but every assign owner will be blocked: the key lacks the scope crm.objects.contacts.write." in text
    assert "HubSpot form fills cannot be read: the key lacks the scope forms." in text
    assert "a reply sent by email may look like no reply" in text and "Messages are printed in the terminal" in text
    f = doctor.Facts(rules={"actions": {"assign_owner": "auto"}, "sources": ["hubspot_forms"]}, scopes=set(ALL), slack=True)
    assert doctor.limits(f) == ["The rule `assign_owner` is on, but every assign owner will be refused: this account is not in ALLOWED_WRITE_PORTALS.",
                                "No HubSpot form fills are read: `hubspot_form_ids` in rules.yaml is empty."]
    f.writes_allowed, f.rules["hubspot_form_ids"] = True, ["form-1"]
    assert doctor.limits(f) == []


# ---------------------------------------------------------------- who gets new demo requests
def test_it_warns_when_assign_owner_is_on_with_an_empty_rotation(setup):
    (setup / "rules.yaml").write_text("timezone: Europe/Berlin\nrotation_owner_ids: []\nactions:\n  assign_owner: suggest\n",
                                      encoding="utf-8")
    code, text, http = check([token_info()])                             # nothing to look up: no owner call
    assert code == 0 and "WARN  Rotation: rotation_owner_ids is empty while assign_owner is suggest, so no owner can be assigned." in text
    assert "WARN  Rotation: Run `dexraflow owners pick`" in text            # the fix, once, under "Worth following up"
    (setup / "rules.yaml").write_text("timezone: Europe/Berlin\nrotation_owner_ids: []\n", encoding="utf-8")
    code, text, _ = check([token_info()])                                # assign_owner off: no warning
    assert "Rotation" not in text


def test_it_warns_when_every_rep_in_the_rotation_is_deactivated_or_gone(setup):
    (setup / "rules.yaml").write_text("timezone: Europe/Berlin\nrotation_owner_ids: [101, 999]\nactions:\n  assign_owner: auto\n",
                                      encoding="utf-8")
    code, text, _ = check([token_info(), *owners(active=[("102", "Sam")], archived=[("101", "Riley")])])
    assert "WARN  Rotation: every rep in rotation_owner_ids is deactivated or no longer in HubSpot: " \
           "101 (deactivated), 999 (not in HubSpot)." in text
    assert "@example.com" not in text and "riley.rep" not in text
    code, text, _ = check([token_info(), *owners(active=[("101", "Riley")])])
    assert "WARN  Rotation: 999 (not in HubSpot) is passed over: deactivated or no longer in HubSpot." in text


def test_with_nothing_set_up_it_points_to_the_guided_setup_and_says_each_fix_once(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    code, text, _ = check([])
    assert code == 1
    assert text.count(doctor.GUIDED_SETUP) == 1                              # once, not once per setting and block
    assert ("FAIL  Setting HUBSPOT_ACCESS_TOKEN, Setting HUBSPOT_PORTAL_ID: Run `dexraflow connect hubspot` for the guided "
            "setup, or set HUBSPOT_ACCESS_TOKEN and HUBSPOT_PORTAL_ID in .env or the environment.") in text
    details = text.split("\nDetails\n", 1)[1]
    assert "FAIL  Setting HUBSPOT_ACCESS_TOKEN: is not set. [DX102]" in details    # each setting is still named
    assert "FAIL  Setting HUBSPOT_PORTAL_ID: is not set. [DX102]" in details
    assert details.count('Fix: see "Worth following up" above.') >= 2 and "Copy .env.example" not in text
    fixes = [l.split(": ", 1)[1] for l in text.split("Worth following up", 1)[1].split("----", 1)[0].splitlines() if ": " in l]
    assert len(fixes) == len(set(fixes))                                      # every fix in the list is different


def test_with_one_setting_missing_the_fix_is_the_usual_one(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HUBSPOT_PORTAL_ID", "424242")
    code, text, _ = check([])
    assert doctor.GUIDED_SETUP not in text and "Copy .env.example to .env, fill in the setting" in text
    assert text.splitlines()[-1].startswith("Next: dexraflow doctor")


def test_the_run_check_keeps_the_full_fix(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    f = doctor.examine(network=False)
    shown = "\n".join(doctor.render(f, only_failures=True))                  # what `dexraflow run` prints before stopping
    assert "Fix: Run `dexraflow connect hubspot` for the guided setup" in shown and "see \"Worth following up\"" not in shown
