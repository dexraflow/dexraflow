"""Who gets new demo requests: the owners list, picking reps into rules.yaml, and passing over
deactivated or removed owners. No real HubSpot call: fakes only."""
import io
import re

import pytest

from dexraflow import cli, owners, setup_wizard, ui
from dexraflow.crm.hubspot import HubSpotCRM
from dexraflow.crm.memory import MemoryCRM

from tests.conftest import NOW, OWNERS

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


class Response:
    def __init__(self, status, body=None):
        self.status_code, self._body, self.headers, self.text = status, body or {}, {}, "{...}"

    def json(self):
        return self._body


class Session:
    """HubSpot's owners endpoint: active owners, then archived (deactivated) ones, in pages.
    Every owner carries an email, as HubSpot sends one."""

    def __init__(self, active, archived=(), status=200, page=2):
        self.headers, self.calls = {}, []
        self.rows = {"false": [self._row(*o, False) for o in active], "true": [self._row(*o, True) for o in archived]}
        self.status, self.page = status, page

    @staticmethod
    def _row(oid, first, last, archived):
        return {"id": oid, "firstName": first, "lastName": last, "email": f"{first.lower()}.{last.lower()}@example.com",
                "userId": 9, "archived": archived}

    def request(self, method, url, **kw):
        params = kw.get("params") or {}
        self.calls.append((method, url.split("api.hubapi.com")[-1], dict(params)))
        if self.status != 200:
            return Response(self.status, {"message": "made-up error"})
        rows = self.rows[params.get("archived", "false")]
        start = int(params.get("after") or 0)
        body = {"results": rows[start:start + self.page]}
        if start + self.page < len(rows):
            body["paging"] = {"next": {"after": str(start + self.page)}}
        return Response(200, body)


def hubspot(active, archived=(), **kw):
    s = Session(active, archived, **kw)
    return HubSpotCRM("made-up-token-for-owners", "424242", allowed_writes=set(), session=s), s


ACTIVE = [("101", "Riley", "Example"), ("102", "Sam", "Sample"), ("103", "Jo", "Placeholder")]
GONE = [("104", "Ade", "Former")]


@pytest.fixture(autouse=True)
def plain():
    ui.restore()
    yield
    ui.restore()


def answers(*values):
    it = iter(values)
    return lambda prompt="": next(it)


# ---------------------------------------------------------------- reading the owners
def test_the_owners_list_keeps_id_name_and_active_only_across_pages():
    crm, s = hubspot(ACTIVE, GONE)
    found = crm.owner_list()
    assert [(o.id, o.name, o.active) for o in found] == [("101", "Riley Example", True), ("102", "Sam Sample", True),
                                                         ("103", "Jo Placeholder", True), ("104", "Ade Former", False)]
    assert all(set(vars(o)) == {"id", "name", "active"} for o in found)            # no email is kept
    assert [c[2].get("archived") for c in s.calls] == ["false", "false", "true"]     # two pages of active owners
    assert all(m == "GET" for m, _, _ in s.calls)                                   # read-only
    assert crm.owners() == {"101": "Riley Example", "102": "Sam Sample", "103": "Jo Placeholder"}


def test_parsing_owners_without_names():
    found = owners.parse_hubspot([{"id": 7, "email": "x@example.com"}, {"firstName": "No id"}, {"id": "8", "lastName": "Only"}], active=True)
    assert [(o.id, o.name) for o in found] == [("7", "owner 7"), ("8", "Only")]


def test_the_owners_command_prints_name_id_and_status_and_never_an_email(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rules.yaml").write_text("rotation_owner_ids: [101, 104]\n", encoding="utf-8")
    crm, _ = hubspot(ACTIVE, GONE)
    out = []
    assert cli.cmd_owners("list", crm=crm, out=out.append) == 0
    text = "\n".join(out)
    assert EMAIL.search(text) is None, f"an owner's email was printed: {EMAIL.search(text).group(0)}"
    rows = [l.split() for l in out if re.match(r"\s+\S.*\s(10\d)\s", l)]
    assert ["Riley", "Example", "101", "active", "yes"] in rows and ["Ade", "Former", "104", "deactivated", "yes"] in rows
    assert ["Sam", "Sample", "102", "active", "no"] in rows
    assert text.startswith("4 owners in hubspot: 3 active, 1 deactivated.")
    assert "rotation_owner_ids lists 104, who is not active, so a run passes over them." in text
    assert "\x1b" not in text                                                      # plain without a terminal


@pytest.mark.parametrize("how", ["plain", "no_color"])
def test_the_owners_command_in_plain_text_and_with_no_color(monkeypatch, tmp_path, how):
    class TTY(io.StringIO):
        def isatty(self):
            return True
    monkeypatch.chdir(tmp_path)
    if how == "plain":
        ui.configure(stream=TTY(), plain=True)
    else:
        monkeypatch.setenv("NO_COLOR", "1")
        ui.configure(stream=TTY())
    crm, _ = hubspot(ACTIVE, GONE)
    out = []
    assert cli.cmd_owners("list", crm=crm, out=out.append) == 0
    assert "\x1b" not in "\n".join(out) and "deactivated" in "\n".join(out)


def test_a_clear_message_when_hubspot_is_not_connected_or_the_key_lacks_access(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    out = []
    assert cli.cmd_owners("list", out=out.append) == 1                              # no key in the environment
    assert out == [owners.NOT_CONNECTED]
    for status, says in ((403, "Add the scope crm.objects.owners.read to the key"), (401, "HubSpot did not accept the key")):
        crm, _ = hubspot(ACTIVE, status=status)
        out = []
        assert cli.cmd_owners("list", crm=crm, out=out.append) == 1
        assert says in out[0] and "made-up-token" not in "\n".join(out)


# ---------------------------------------------------------------- picking reps into rules.yaml
RULES = """# Our rules. This comment must stay.
timezone: Europe/Berlin   # our team
rotation_owner_ids: []            # reps who take new leads in turn
fallback_owner_id: null           # used when the rotation is empty
actions:
  assign_owner: off   # not yet
  remind_owner: suggest
"""


def test_the_wizard_step_writes_the_chosen_ids_and_keeps_every_other_line(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "rules.yaml"
    path.write_text(RULES, encoding="utf-8")
    crm, _ = hubspot(ACTIVE, GONE)
    out = []
    setup_wizard.pick_owners(answers("1,2", "y", "n"), out.append, crm=crm)    # listed by name: 1 Jo, 2 Riley, 3 Sam
    text = path.read_text(encoding="utf-8")
    assert text == RULES.replace("rotation_owner_ids: []            # reps who take new leads in turn\n",
                                 'rotation_owner_ids:\n  - "103"\n  - "101"\n')
    shown = "\n".join(out)
    assert owners.QUESTION in shown and "Ade Former" not in shown                  # only active owners are offered
    assert "Saved: new demo requests go to Jo Placeholder (103), Riley Example (101), taking turns." in shown
    assert "assign_owner is off, so nobody is assigned yet." in shown
    assert EMAIL.search(shown) is None


def test_nothing_is_written_without_a_yes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "rules.yaml"
    path.write_text(RULES, encoding="utf-8")
    crm, _ = hubspot(ACTIVE)
    out = []
    assert owners.pick_and_write(crm, path, ask=answers("2", "n"), out=out.append) == 0
    assert path.read_text(encoding="utf-8") == RULES and "Nothing was written." in out
    assert "+  - \"101\"" in "\n".join(out)                                         # the change was shown first


def test_no_rules_file_is_created_without_a_yes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    crm, _ = hubspot(ACTIVE)
    out = []
    owners.pick_and_write(crm, tmp_path / "rules.yaml", ask=answers("1", ""), out=out.append)
    assert not (tmp_path / "rules.yaml").exists()
    owners.pick_and_write(crm, tmp_path / "rules.yaml", ask=answers("1", "yes", ""), out=out.append)
    assert 'rotation_owner_ids:\n  - "103"\n' in (tmp_path / "rules.yaml").read_text(encoding="utf-8")


def test_an_empty_choice_leaves_assign_owner_off_and_says_why(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "rules.yaml"
    path.write_text(RULES, encoding="utf-8")
    crm, _ = hubspot(ACTIVE)
    out = []
    setup_wizard.pick_owners(answers("0"), out.append, crm=crm)
    assert path.read_text(encoding="utf-8") == RULES
    assert owners.NO_ONE in out and len(owners.NO_ONE.splitlines()) == 1


def test_the_wizard_runs_the_step_and_carries_on_when_owners_cannot_be_read(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    crm, _ = hubspot(ACTIVE, status=403)
    out = []
    code = setup_wizard.run(ask=answers("424242"), secret=answers("made-up-token-for-wizard-0001", ""), out=out.append,
                            env_path=tmp_path / ".env", check=lambda: 0,
                            owners_step=lambda ask, said: setup_wizard.pick_owners(ask, said, crm=crm))
    text = "\n".join(out)
    assert code == 0 and "crm.objects.owners.read" in text and "`dexraflow owners pick`" in text
    assert not (tmp_path / "rules.yaml").exists()


# ---------------------------------------------------------------- at run time
def test_a_deactivated_owner_is_passed_over_and_reported(world):
    world.crm.inactive_owners.add("11")                                      # Riley left the company
    world.lead("new@example.com", 45)
    report = world.run()
    (row,) = report["acted"]
    assert row["action"] == "assign_owner" and row["after_value"]["owner_id"] == "22"
    assert report["owners_passed_over"] == {"11": "deactivated"}
    out = []
    engine = world.engine()
    real_run = engine.run
    engine.run = lambda dry_run=False: real_run(NOW, dry_run=dry_run)
    cli.cmd_run(engine, dry_run=True, out=out.append)
    assert any("passed over: Riley Example (11) is deactivated in the CRM" in l for l in out)


def test_a_removed_owner_is_passed_over_and_the_rotation_order_is_kept(world):
    world.rules["rotation_owner_ids"] = ["11", "99", "22"]                   # 99 is not in the CRM at all
    for n, email in enumerate(("a@example.com", "b@example.com", "c@example.com")):
        world.lead(email, 45 + n)
    report = world.run()
    given = [r["after_value"]["owner_id"] for r in report["acted"] if r["action"] == "assign_owner"]
    assert given == ["11", "22", "11"] and report["owners_passed_over"]["99"] == "missing"


def test_when_every_rep_is_gone_the_fallback_owner_gets_the_lead(world):
    world.crm.inactive_owners.update({"11", "22"})
    world.lead("new@example.com", 45)
    (row,) = world.run()["acted"]
    assert row["after_value"]["owner_id"] == "33"


def test_when_the_owners_cannot_be_read_nobody_is_passed_over(world, monkeypatch):
    from dexraflow.crm.base import CRMError

    def broken():
        raise CRMError("made-up outage")
    monkeypatch.setattr(world.crm, "owner_list", broken)
    world.lead("new@example.com", 45)
    report = world.run()
    assert report["acted"][0]["after_value"]["owner_id"] == "11" and report["owners_passed_over"] == {}


def test_the_memory_crm_lists_inactive_owners():
    crm = MemoryCRM(OWNERS)
    crm.inactive_owners.add("33")
    assert [(o.id, o.active) for o in crm.owner_list()] == [("11", True), ("22", True), ("33", False)]
    assert "33" not in crm.owners()
