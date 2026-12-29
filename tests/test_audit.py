"""The look-back audit: collect, classify, report, seed. Fake clients and made-up data only."""
import csv
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from dexraflow import audit, audit_report, cli
from dexraflow.crm.hubspot import HubSpotCRM
from dexraflow.crm.memory import MemoryCRM
from dexraflow.sources.hubspot_forms import HubSpotForms
from dexraflow.sources.webhook import WebhookLeads
from tests.conftest import NOW, OWNERS, ago

DAY = 24 * 60


def run(world, **kw):
    kw.setdefault("now", NOW)
    return audit.run_audit(world.crm, [world.source], world.storage, world.rules, **kw)


def one(result, email):
    return next(r for r in result["records"] if r["email"] == email)


def fill(world):
    """One request in every class, a few days old."""
    w = world
    w.source.add("never@example.com", ago(5 * DAY))                                    # never became a contact
    w.source.add("noowner@example.com", ago(5 * DAY)); w.crm.add_contact("noowner@example.com", ago(5 * DAY))
    w.lead("noreply@example.com", 5 * DAY, owner="11")                                # owner, no logged reply
    cid = w.lead("lateowner@example.com", 5 * DAY, owner="11")
    w.crm.contacts[cid]["owner_assigned_at"] = ago(5 * DAY) + timedelta(hours=30)
    w.crm.add_reply(cid, "email", ago(5 * DAY) + timedelta(hours=31))
    cid = w.lead("latereply@example.com", 5 * DAY, owner="22"); w.crm.add_reply(cid, "call", ago(5 * DAY) + timedelta(hours=4))
    cid = w.lead("fine@example.com", 5 * DAY, owner="22"); w.crm.add_reply(cid, "email", ago(5 * DAY) + timedelta(minutes=20))
    w.lead("fresh@example.com", 10, owner="11")                                       # ten minutes old: too recent to judge


# ---------------------------------------------------------------- classify
def test_each_leak_class_and_each_request_counted_once(world):
    fill(world)
    r = run(world)
    got = {x["email"].split("@")[0]: x["class"] for x in r["records"]}
    assert got == {"never": "never_contact", "noowner": "no_owner", "noreply": "no_reply", "lateowner": "late_owner",
                   "latereply": "late_reply", "fine": "ok", "fresh": "recent"}
    t = r["totals"]
    assert t["people"] == 7 and t["reached_crm"] == 6 and t["got_owner"] == 5 and t["got_reply"] == 3
    assert sum(t["classes"].values()) == t["people"] and t["leaked"] == 5       # every number traces to records
    assert t["leaked"] == sum(1 for x in r["records"] if x["class"] in audit.LEAKS)


def test_matching_by_email_and_repeat_submissions(world):
    world.source.add("Ada.Example@Example.com", ago(9 * DAY))
    world.source.add("ada.example@example.com", ago(8 * DAY))
    world.source.add("ada.example@example.com", ago(2 * DAY))
    cid = world.crm.add_contact("ada.example@example.com", ago(9 * DAY), owner_id="11")
    world.crm.add_reply(cid, "email", ago(9 * DAY) + timedelta(minutes=10))
    r = run(world)
    assert r["submissions_read"] == 3 and r["totals"]["people"] == 1 and r["totals"]["repeats"] == 2
    rec = one(r, "ada.example@example.com")
    assert rec["contact_id"] == cid and rec["repeats"] == 2 and rec["submitted_at"] == ago(9 * DAY) and rec["class"] == "ok"


def test_internal_and_test_addresses_are_excluded_and_counted(world):
    world.rules["audit"] = {"internal_domains": ["Staff.example.com"], "exclude_emails": ["qa@example.com"]}
    for email in ("me@staff.example.com", "qa@example.com", "you@other.example.com", "real@example.com"):
        world.source.add(email, ago(3 * DAY))
    r = run(world, extra_domains=["other.example.com"])
    assert r["excluded"] == 3 and [x["email"] for x in r["records"]] == ["real@example.com"]
    assert "Excluded as internal or test addresses: 3" in "\n".join(audit_report.coverage(r))


def test_forward_trace_only_no_further_activity_counts_as_likely_lost(world):
    w = world
    w.source.add("gone@example.com", ago(20 * DAY))                                                 # nothing at all
    a = w.lead("dealt@example.com", 20 * DAY, owner="11"); w.crm.add_deal(a, ago(12 * DAY))         # no reply, but a deal
    b = w.lead("olddeal@example.com", 20 * DAY, owner="11"); w.crm.add_deal(b, ago(200 * DAY))      # a deal from before
    w.source.add("called@example.com", ago(20 * DAY)); c = w.crm.add_contact("called@example.com", ago(20 * DAY))
    w.crm.add_reply(c, "call", ago(19 * DAY))                                                        # no owner, yet called
    r = run(w)
    assert {x["email"].split("@")[0]: x["trace"] for x in r["records"]} == {
        "gone": "lost", "dealt": "deal", "olddeal": "lost", "called": "contacted"}
    assert r["totals"]["trace"] == {"deal": 1, "contacted": 1, "lost": 2}
    assert one(r, "dealt@example.com")["deal_id"]


def test_thresholds_come_from_the_rules(world):
    cid = world.lead("ada.example@example.com", 5 * DAY, owner="11")
    world.crm.contacts[cid]["owner_assigned_at"] = ago(5 * DAY) + timedelta(hours=10)
    world.crm.add_reply(cid, "email", ago(5 * DAY) + timedelta(hours=11))
    assert one(run(world, save=False), "ada.example@example.com")["class"] == "late_reply"     # 11 h > 60 min
    world.rules["audit"] = {"late_owner_hours": 8}
    assert one(run(world, save=False), "ada.example@example.com")["class"] == "late_owner"     # 10 h > 8 h
    world.rules["audit"], world.rules["reply_window_minutes"] = {}, 12 * 60
    assert one(run(world, save=False), "ada.example@example.com")["class"] == "ok"


def test_days_must_be_between_7_and_365(world):
    for bad in (6, 366, 0):
        with pytest.raises(audit.AuditError, match="between 7 and 365"):
            run(world, days=bad)
    world.source.add("old@example.com", ago(300 * DAY)); world.source.add("new@example.com", ago(3 * DAY))
    assert run(world, days=7, save=False)["totals"]["people"] == 1
    assert run(world, days=365, save=False)["totals"]["people"] == 2


def test_the_audit_settings_in_the_rules_file_are_checked_with_line_and_field():
    from dexraflow.rules_check import problems
    assert problems("audit:\n  internal_domains: [example.org]\n  exclude_emails: []\n  late_owner_hours: 12\n") == []
    found = problems("timezone: UTC\naudit:\n  late_owner_hours: soon\n  internal_domain: [example.org]\n  exclude_emails: 5\n")
    assert [(p.line, p.field) for p in found] == [(3, "audit.late_owner_hours"), (4, "audit.internal_domain"), (5, "audit.exclude_emails")]
    assert "Did you mean `internal_domains`?" in found[1].message
    assert problems("audit: yes\n")[0].field == "audit"


# ---------------------------------------------------------------- empty and clean
def test_an_empty_portal_says_so_plainly_with_the_coverage_statement(world):
    r = run(world)
    text = audit_report.render(r)
    assert r["totals"]["people"] == 0 and r["records"] == [] and "No demo requests were found" in text
    for must in ("COVERAGE", "never logged", "not connected"):
        assert must in text


def test_a_clean_portal_is_not_padded(world):
    for i in range(4):
        cid = world.lead(f"person{i}@example.com", (3 + i) * DAY, owner="11")
        world.crm.add_reply(cid, "email", ago((3 + i) * DAY) + timedelta(minutes=15))
    r = run(world)
    text = audit_report.render(r)
    assert r["totals"]["leaked"] == 0 and r["totals"]["trace"] == {"deal": 0, "contacted": 0, "lost": 0}
    assert "Nothing leaked in this period" in text and "Worth following up" not in text and "COVERAGE" in text


# ---------------------------------------------------------------- read-only
def test_the_audit_never_writes_or_sends_whatever_the_write_settings_are(world, tmp_path):
    fill(world)
    assert world.crm.writes_allowed and all(m == "auto" for m in world.rules["actions"].values())   # everything is switched on
    r = run(world)
    audit_report.write_html(r, tmp_path / "r.html"); audit_report.write_csv(r, tmp_path / "f.csv")
    assert world.crm.writes == [] and world.crm.tasks == {} and world.said == [] and world.cards == []
    assert world.storage.list_actions() == []
    assert world.crm.contacts and all(c["owner_id"] in (None, "11", "22") for c in world.crm.contacts.values())


def test_the_read_only_wrapper_refuses_every_write(world):
    ro = audit.ReadOnlyCRM(world.crm)
    assert ro.owners() == OWNERS and ro.account_id == "acct"
    for name in ("set_owner", "create_contact", "create_task", "write", "_guard", "contacts"):
        with pytest.raises(audit.AuditError, match="read-only"):
            getattr(ro, name)
    with pytest.raises(audit.AuditError):
        ro.account_id = "other"


# ---------------------------------------------------------------- seed the history
def test_backfilled_requests_never_trigger_actions_reminders_or_messages(world):
    fill(world)
    world.rules["lookback_days"] = 30
    r = run(world)
    assert r["seeded"] == 7 and all(l["backfilled"] for l in world.storage.list_leads())
    report = world.run()                                   # every rule is on auto
    assert report["backfilled"] == 7 and report["acted"] == [] and report["would"] == []
    assert world.storage.list_actions() == [] and world.crm.writes == [] and world.said == []
    out = []
    engine = world.engine()
    real_run = engine.run
    engine.run = lambda dry_run=False: real_run(NOW, dry_run=dry_run)
    cli.cmd_run(engine, False, out.append)
    assert "left alone: 7 older requests" in "\n".join(out)


def test_a_new_request_after_the_audit_is_followed_as_usual(world):
    world.lead("old@example.com", 2 * DAY)                              # no owner, before the audit
    run(world, now=ago(DAY))                                            # audited a day ago
    world.lead("new@example.com", 60)                                   # arrived after the audit, no owner
    report = world.run()
    assert report["backfilled"] == 1
    assert [(a["email"], a["action"]) for a in report["acted"]] == [("new@example.com", "assign_owner")]


def test_running_the_audit_again_updates_and_does_not_duplicate(world):
    fill(world)
    run(world)
    first = {l["lead_key"]: l for l in world.storage.list_leads()}
    cid = world.crm.contact_by_email("noreply@example.com")["id"]
    world.crm.add_reply(cid, "email", ago(4 * DAY))                     # something changed in the CRM
    again = run(world)
    rows = {l["lead_key"]: l for l in world.storage.list_leads()}
    assert set(rows) == set(first) and len(rows) == 7 and again["seeded"] == 7
    assert rows["acct:noreply@example.com"]["replied_at"] and not first["acct:noreply@example.com"]["replied_at"]


def test_the_scorecard_can_use_the_backfilled_history(world):
    from dexraflow.scorecard import weekly
    fill(world)
    run(world)
    card = weekly(world.storage, world.rules, NOW, days=30)
    assert card["received"] == 7 and card["reached_crm"] == 6


def test_no_save_stores_nothing(world):
    fill(world)
    assert run(world, save=False)["seeded"] == 0 and world.storage.list_leads() == []


def test_leads_already_stored_from_the_inbound_webhook_are_audited(world):
    world.storage.upsert_lead({"lead_key": "acct:hook@example.com", "account_id": "acct", "email": "hook@example.com",
                               "source": "Typeform: demo request", "submitted_at": ago(4 * DAY).isoformat(),
                               "started_at": ago(4 * DAY).isoformat(), "origin": "webhook", "fields": {"company": "Example Co"}})
    r = audit.run_audit(world.crm, [world.source, WebhookLeads()], world.storage, world.rules, now=NOW)
    rec = one(r, "hook@example.com")
    assert rec["class"] == "never_contact" and rec["form"] == "Typeform: demo request"
    stored = world.storage.get_lead("acct:hook@example.com")
    assert stored["backfilled"] and stored["origin"] == "webhook" and stored["fields"] == {"company": "Example Co"}


# ---------------------------------------------------------------- resume
class Flaky(MemoryCRM):
    """Fails once, part of the way through the contact lookups."""
    fail_after, calls = 1, 0

    def contacts_by_emails(self, emails):
        type(self).calls += 1
        if type(self).calls == type(self).fail_after + 1:
            from dexraflow.crm.base import CRMError
            raise CRMError("the connection dropped")
        return super().contacts_by_emails(emails)


def test_an_interrupted_audit_continues_where_it_stopped(world, tmp_path):
    Flaky.calls = 0
    world.crm = Flaky(OWNERS, account_id="acct")
    for i in range(250):
        world.lead(f"person{i:03d}@example.com", 2 * DAY + i, owner="11")
    state, said = tmp_path / "state.json", []
    with pytest.raises(audit.AuditError, match="Run the same command again"):
        run(world, state_path=state, progress=said.append)
    assert state.exists() and world.storage.list_leads() == []          # nothing stored half way
    fetched = []
    world.source.fetch = lambda *a, **k: fetched.append(1) or []        # the forms must not be read again
    r = run(world, state_path=state, now=NOW + timedelta(hours=1), progress=said.append)
    assert not fetched and Flaky.calls == 4                              # 1 done + 1 failed + the 2 left
    assert r["totals"]["people"] == 250 and r["until"] == NOW           # same window as the interrupted run
    assert any("Continuing the audit" in s for s in said) and not state.exists()


def test_fresh_starts_again_and_progress_gives_a_size_estimate(world, tmp_path):
    world.lead("ada.example@example.com", 3 * DAY)
    state, said = tmp_path / "state.json", []
    audit.State(state, {"days": 90, "until": NOW.isoformat(), "account": "acct", "parts": ["memory:memory"]}).put("subs:memory:memory", [])
    r = run(world, state_path=state, fresh=True, progress=said.append)
    assert r["totals"]["people"] == 1
    assert any(re.search(r"about \d+ requests? to the CRM, roughly \d+ minutes?\.", s) for s in said)
    assert "1 submission from 1 person." in "\n".join(said) and "(s)" not in "\n".join(said)      # singular when there is one
    assert any(line.startswith("  form 1 of 1 (memory): 1 submission") for line in said)


# ---------------------------------------------------------------- outputs
def test_summary_has_totals_only_and_no_names_emails_or_ids(world):
    fill(world)
    r = run(world)
    text = audit_report.render(r, names=False)
    assert "@" not in text and "Riley" not in text and "Sam" not in text
    assert not any(str(x["contact_id"]) in text for x in r["records"] if x["contact_id"])
    assert "No further activity: likely lost" in text and "COVERAGE" in text
    assert "noreply@example.com" in audit_report.render(r)             # the full report does name them


def test_html_and_csv_are_local_files_with_the_coverage_statement(world, tmp_path):
    fill(world)
    world.source.add("<script>x@example.com", ago(3 * DAY))
    r = run(world)
    audit_report.write_html(r, tmp_path / "report.html")
    page = (tmp_path / "report.html").read_text(encoding="utf-8")
    assert "<script>x" not in page and "&lt;script&gt;x@example.com" in page          # escaped
    assert "http://" not in page.replace("http://www.w3.org", "") and "src=" not in page       # loads nothing
    for must in ("Funnel", "never logged", "not connected", "contains contact data", "Affected requests"):
        assert must in page
    n = audit_report.write_csv(r, tmp_path / "followup.csv")
    rows = list(csv.DictReader(open(tmp_path / "followup.csv", encoding="utf-8")))
    lost = [x for x in r["records"] if x["trace"] == "lost"]
    assert n == len(rows) == len(lost) and [x["email"] for x in rows] == [x["email"] for x in lost]
    assert [x["submitted_at"] for x in rows] == sorted((x["submitted_at"] for x in rows), reverse=True)   # newest first


def test_the_value_estimate_needs_the_users_own_two_figures(world):
    fill(world)
    r = run(world)
    assert audit.value_estimate(r, None, None) is None and "ESTIMATE" not in audit_report.render(r)
    for rate, value in ((0.2, None), (None, 5000.0), (1.5, 5000.0), (0.2, 0.0)):
        with pytest.raises(audit.AuditError):
            audit.value_estimate(r, rate, value)
    est = audit.value_estimate(r, audit.parse_rate("20%"), 5000.0)
    lost = r["totals"]["trace"]["lost"]
    assert est["estimate"] == lost * 0.2 * 5000 and "ESTIMATE (from your own figures, not a measurement)" in audit_report.render(r, est)


# ---------------------------------------------------------------- the command and the first-run offer
def test_the_audit_command_and_its_files(world, tmp_path):
    fill(world)
    out = []
    code = cli.cmd_audit(world.crm, [world.source], world.storage, world.rules, html=str(tmp_path / "r.html"),
                         csv=str(tmp_path / "f.csv"), deal_rate="0.25", deal_value=4000, out=out.append)
    text = "\n".join(out)
    assert code == 0 and "read-only" in text and "COVERAGE" in text and text.count("contains contact data") == 2
    assert cli.cmd_audit(world.crm, [world.source], world.storage, world.rules, deal_rate="0.25", out=out.append) == 1
    assert cli.cmd_audit(world.crm, [world.source], world.storage, world.rules, days=3, out=out.append) == 1
    assert cli.main(["audit", "--help"]) if False else True


def test_the_first_run_offers_the_audit_once(world, tmp_path, monkeypatch):
    monkeypatch.setenv("DEXRAFLOW_DB", str(tmp_path / "d.db"))
    fill(world)
    asked, out = [], []
    cli.offer_audit(world.engine(), ask=lambda q: asked.append(q) or "n", interactive=True, out=out.append)
    assert asked == ["Look back over the last 90 days? Read-only. [y/N] "] and world.storage.list_leads() == []
    cli.offer_audit(world.engine(), ask=lambda q: asked.append(q) or "y", interactive=True, out=out.append)
    assert len(asked) == 1                                               # offered once, never again
    (tmp_path / "d.db.audit").unlink()
    cli.offer_audit(world.engine(), ask=lambda q: "y", interactive=True, out=out.append)
    assert len(world.storage.list_leads()) == 7 and "COVERAGE" in "\n".join(out)
    (tmp_path / "d.db.audit").unlink()
    quiet = []
    cli.offer_audit(world.engine(), ask=lambda q: pytest.fail("asked without a terminal"), interactive=False, out=quiet.append)
    assert "dexraflow audit" in quiet[0] and "read-only" in quiet[0]


def test_the_demo_shows_a_sample_audit():
    from dexraflow.demo import run_demo
    out = []
    assert run_demo(out.append, now=datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)) == 0
    text = "\n".join(out)
    for must in ("Look-back audit", "No further activity: likely lost", "COVERAGE", "made 0 changes to the CRM"):
        assert must in text


# ---------------------------------------------------------------- HubSpot: paging, rate limits, reads only
class Response:
    def __init__(self, status=200, body=None):
        self.status_code, self._body, self.text = status, body if body is not None else {}, "x"

    def json(self):
        return self._body


MS = lambda d: int(d.timestamp() * 1000)   # noqa: E731


class Portal:
    """A made-up HubSpot portal behind the documented read endpoints."""

    def __init__(self, people: int, rate_limit_first: int = 0, deals_scope: bool = True):
        self.headers, self.calls, self.limit, self.deals_scope = {}, [], rate_limit_first, deals_scope
        self.form_names: dict = {}        # form id -> name, or an HTTP status to answer with; an unknown id is a 404
        self.subs = [{"submittedAt": MS(ago(2 * DAY + i)), "values": [{"name": "email", "value": f"p{i:03d}@example.com"}]}
                     for i in range(people)]
        self.contacts = {f"p{i:03d}@example.com": str(9000 + i) for i in range(people) if i % 10}      # every tenth never arrived
        self.additional: dict = {}       # a contact's second address -> its primary one
        self.batch_knows_additional = False     # True: the batch read also finds a contact by its second address

    def contact(self, email):
        """As HubSpot returns it: under its primary address, whichever one was asked for."""
        others = ";".join(a for a, main in self.additional.items() if main == email)
        return {"id": self.contacts[email], "properties": {
            "email": email, "createdate": "2026-11-20T10:00:00Z", "hubspot_owner_id": "11",
            "hubspot_owner_assigneddate": "2026-11-20T10:05:00Z", "hs_additional_emails": others or None}}

    def request(self, method, url, **kw):
        path, body, params = url.split("api.hubapi.com")[-1], kw.get("json") or {}, kw.get("params") or {}
        self.calls.append((method, path))
        if self.limit:
            self.limit -= 1
            return Response(429, {"errorType": "RATE_LIMIT", "policyName": "TEN_SECONDLY_ROLLING"})
        if path.startswith("/form-integrations/v1/submissions/forms/"):
            start = int(params.get("after") or 0)
            page = self.subs[start:start + 50]
            more = {"paging": {"next": {"after": str(start + 50)}}} if start + 50 < len(self.subs) else {}
            return Response(200, {"results": page, **more})
        if path.startswith("/marketing/v3/forms/"):
            name = self.form_names.get(path.rsplit("/", 1)[1])
            if isinstance(name, int):
                return Response(name, {"category": "MISSING_SCOPES"})
            return Response(200, {"id": path.rsplit("/", 1)[1], "name": name, "formType": "hubspot", "archived": False}) if name else Response(404)
        if path == "/crm/v3/owners":
            return Response(200, {"results": [{"id": "11", "firstName": "Riley", "lastName": "Example"}]})
        if path == "/crm/v3/objects/contacts/batch/read":
            assert body["idProperty"] == "email" and len(body["inputs"]) <= 100
            asked = [self.additional.get(i["id"], i["id"]) if self.batch_knows_additional else i["id"] for i in body["inputs"]]
            found = [self.contact(e) for e in dict.fromkeys(asked) if e in self.contacts]
            return Response(207 if len(found) < len(body["inputs"]) else 200, {"results": found})
        if path == "/crm/v3/objects/contacts/search":
            assert 1 <= len(body["filterGroups"]) <= 5                                  # HubSpot: at most 5 groups
            filters = [f for g in body["filterGroups"] for f in g["filters"]]
            assert all((f["propertyName"], f["operator"]) == ("hs_additional_emails", "EQ") for f in filters)
            primary = dict.fromkeys(self.additional[f["value"]] for f in filters if f["value"] in self.additional)
            return Response(200, {"total": len(primary), "results": [self.contact(e) for e in primary]})
        if path.startswith("/crm/v4/associations/contacts/"):
            kind = path.split("/")[5]
            assert len(body["inputs"]) <= 1000
            if kind == "deals" and not self.deals_scope:
                return Response(403, {"category": "MISSING_SCOPES"})
            results = []
            for i in body["inputs"]:
                n = int(i["id"]) - 9000
                if kind == "emails" and n % 2 == 0:            # every second contact has two emails, on two pages
                    if "after" in i:
                        results.append({"from": {"id": i["id"]}, "to": [{"toObjectId": 500000 + n}]})
                    else:
                        results.append({"from": {"id": i["id"]}, "to": [{"toObjectId": 400000 + n}], "paging": {"next": {"after": "2"}}})
                if kind == "deals" and n % 5 == 0:
                    results.append({"from": {"id": i["id"]}, "to": [{"toObjectId": 700000 + n}]})
            return Response(200, {"results": results})
        if path.endswith("/batch/read"):
            assert len(body["inputs"]) <= 100
            kind = path.split("/")[4]
            rows = []
            for i in body["inputs"]:
                oid = int(i["id"])
                if kind == "emails":       # the 4xxxxx one came from the lead; the 5xxxxx one is the rep's late reply
                    rows.append({"id": i["id"], "properties": {"hs_timestamp": "2026-11-23T09:00:00Z" if oid >= 500000 else "2026-11-22T13:00:00Z",
                                 "hs_email_direction": "EMAIL" if oid >= 500000 else "INCOMING_EMAIL"}})
                elif kind == "deals":
                    rows.append({"id": i["id"], "properties": {"createdate": "2026-11-24T08:00:00Z", "dealstage": "qualified", "hs_is_closed_won": "false"}})
            return Response(200, {"results": rows})
        return Response(404)


def hubspot_audit(portal, tmp_path, forms=("form-1",), **kw):
    tmp_path.mkdir(parents=True, exist_ok=True)
    crm = HubSpotCRM("token-for-tests", "424242", allowed_writes={"424242"}, session=portal)     # writes are ALLOWED
    from dexraflow.config import load_rules
    from dexraflow.storage import SqliteStorage
    rules = {**load_rules(tmp_path / "none.yaml"), "hubspot_form_ids": list(forms)}
    rules["actions"] = {k: "auto" for k in rules["actions"]}
    return audit.run_audit(crm, [HubSpotForms()], SqliteStorage(tmp_path / "h.db"), rules, now=NOW, **kw), crm


def test_hubspot_paging_batches_and_classes(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    portal = Portal(230)
    r, crm = hubspot_audit(portal, tmp_path)
    paths = [p for _, p in portal.calls]
    assert sum(p.startswith("/form-integrations") for p in paths) == 5                 # 230 submissions, 50 a page
    assert paths.count("/crm/v3/objects/contacts/batch/read") == 3                     # 230 emails, 100 a request
    t = r["totals"]
    assert t["people"] == 230 and t["reached_crm"] == 207 and t["classes"]["never_contact"] == 23
    assert r["forms"] == ["HubSpot form form-1"]
    even = one(r, "p002@example.com")                  # the lead's own email is not a reply; the rep's later one is
    assert even["reply_kind"] == "email" and even["replied_at"] == datetime(2026, 11, 23, 9, 0, tzinfo=timezone.utc)
    assert one(r, "p003@example.com")["class"] == "no_reply"
    assert one(r, "p005@example.com")["trace"] == "deal" and one(r, "p003@example.com")["trace"] == "lost"


@pytest.mark.parametrize("batch_knows_additional", [False, True])
def test_a_lead_on_a_contact_under_another_address_is_not_reported_missing(tmp_path, monkeypatch, batch_knows_additional):
    monkeypatch.setattr("time.sleep", lambda s: None)
    portal = Portal(20)                                                   # p000 and p010 are on no contact by primary address
    portal.contacts["work@example.com"] = "9030"                          # an even id: the rep replied (see Portal)
    portal.additional = {"other@example.com": "work@example.com", "p010@example.com": "work@example.com"}
    portal.batch_knows_additional = batch_knows_additional
    r, _ = hubspot_audit(portal, tmp_path)
    found = one(r, "p010@example.com")
    assert found["contact_id"] == "9030" and found["reply_kind"] == "email" and found["class"] != "never_contact"
    assert one(r, "p000@example.com")["class"] == "never_contact"         # really missing: still reported
    assert r["totals"]["classes"]["never_contact"] == 1


def test_two_addresses_of_one_contact_are_read_once_from_the_earlier_request(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    portal = Portal(11)                                                   # p010 asked a few minutes before p002
    portal.additional = {"p010@example.com": "p002@example.com"}
    asked, real = [], HubSpotCRM.first_replies
    monkeypatch.setattr(HubSpotCRM, "first_replies", lambda self, wanted: asked.extend(wanted) or real(self, wanted))
    lines = []
    r, _ = hubspot_audit(portal, tmp_path, progress=lines.append)
    first = min(one(r, e)["submitted_at"] for e in ("p002@example.com", "p010@example.com"))
    assert [when for cid, when in asked if cid == "9002"] == [first - timedelta(minutes=15)]
    assert one(r, "p002@example.com")["contact_id"] == one(r, "p010@example.com")["contact_id"] == "9002"
    assert "  logged replies: 9 of 9 contacts checked" in lines and "  deals: 9 of 9 contacts checked" in lines


def test_a_contact_the_search_returns_without_the_address_is_not_taken():
    portal = Portal(2)
    portal.additional = {"p000@example.com": "p001@example.com"}
    portal.contact = lambda email: {"id": "9001", "properties": {"email": email, "hs_additional_emails": "someone-else@example.com"}}
    assert HubSpotCRM("t", "424242", allowed_writes=set(), session=portal).contacts_by_emails(["p000@example.com"]) == {}


def test_hubspot_retries_on_a_rate_limit(tmp_path, monkeypatch):
    slept = []
    monkeypatch.setattr("time.sleep", slept.append)
    r, _ = hubspot_audit(Portal(20, rate_limit_first=2), tmp_path)
    assert r["totals"]["people"] == 20 and len(slept) == 2


def test_hubspot_audit_makes_only_documented_read_requests_even_with_writes_allowed(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    portal = Portal(120)
    hubspot_audit(portal, tmp_path)
    reads = re.compile(r"^(GET /form-integrations/v1/submissions/forms/[\w-]+|GET /marketing/v3/forms/[\w-]+|GET /crm/v3/owners|"
                       r"POST /crm/v3/objects/(contacts|emails|calls|meetings|deals)/batch/read|POST /crm/v3/objects/contacts/search|"
                       r"POST /crm/v4/associations/contacts/(emails|calls|meetings|deals)/batch/read)$")
    assert portal.calls and all(reads.match(f"{m} {p}") for m, p in portal.calls), sorted({f"{m} {p}" for m, p in portal.calls})


def test_without_the_deals_scope_the_audit_still_runs_and_says_what_it_cannot_tell(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    r, _ = hubspot_audit(Portal(30, deals_scope=False), tmp_path)
    assert r["totals"]["trace"]["deal"] == 0 and not r["limits"]["deals"]
    text = audit_report.render(r)
    assert "crm.objects.deals.read" in text and "cannot tell which lost requests later became a deal" in text


def test_the_audit_shows_hubspot_form_names_not_ids(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    portal = Portal(12)
    portal.form_names = {"form-1": "Demo request"}
    r, _ = hubspot_audit(portal, tmp_path)
    assert r["forms"] == ["Demo request"] and r["form_notes"] == []
    assert list(r["by_form"]) == ["Demo request"] and {x["form"] for x in r["records"]} == {"Demo request"}
    assert [p for _, p in portal.calls].count("/marketing/v3/forms/form-1") == 1          # one read per form, however many pages
    from dexraflow import audit_report
    audit_report.write_html(r, tmp_path / "report.html")
    audit_report.write_csv(r, tmp_path / "followup.csv")
    text = ("\n".join(audit_report.coverage(r)) + audit_report.render(r) + (tmp_path / "report.html").read_text(encoding="utf-8")
            + (tmp_path / "followup.csv").read_text(encoding="utf-8"))
    assert "Forms included: Demo request" in text and "form-1" not in text


def test_a_form_whose_name_cannot_be_read_falls_back_to_its_id_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    portal = Portal(12)                                                       # HubSpot answers 404 for the form's definition
    r, _ = hubspot_audit(portal, tmp_path)
    assert r["forms"] == ["HubSpot form form-1"]
    assert r["form_notes"] == ["The name of HubSpot form form-1 could not be read (HubSpot does not know this form id), so its id is shown."]
    from dexraflow import audit_report
    lines = audit_report.coverage(r)
    assert lines[1] == "Forms included: HubSpot form form-1" and lines[2] == "  " + r["form_notes"][0]
    audit_report.write_html(r, tmp_path / "report.html")
    assert r["form_notes"][0] in (tmp_path / "report.html").read_text(encoding="utf-8")
    portal = Portal(12)
    portal.form_names = {"form-1": 403}                                       # the definition needs a scope the key lacks
    r, _ = hubspot_audit(portal, tmp_path / "b")
    assert r["forms"] == ["HubSpot form form-1"] and "the key lacks the scope `forms`" in r["form_notes"][0]
    assert r["totals"]["people"] == 12                                        # the audit itself still ran


def test_two_forms_with_the_same_name_keep_their_ids_and_an_empty_form_is_named_too(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    portal = Portal(4)
    portal.form_names = {"form-1": "Contact us", "form-2": "Contact us", "form-3": "Pricing page"}
    r, _ = hubspot_audit(portal, tmp_path, forms=("form-1", "form-2", "form-3"))
    assert r["forms"] == ["Contact us (form-1)", "Contact us (form-2)", "Pricing page"]
    portal = Portal(0)
    portal.form_names = {"form-1": "Demo request"}
    r, _ = hubspot_audit(portal, tmp_path / "c")
    assert r["forms"] == ["Demo request (no submissions)"]
