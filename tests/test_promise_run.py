"""The promise checks during `dexraflow run` (#36): kept, broken, covered, not checked.

Every lead here is made up. Nothing in these tests writes to a CRM.
"""
from datetime import timedelta

from dexraflow import checks as checks_pkg
from dexraflow import cli
from dexraflow.capabilities import CRM_ALL, READ_REPLIES
from dexraflow.engine import Engine, lead_key, to_row
from dexraflow.notify import SlackNotifier
from dexraflow.promise_run import declared
from tests.conftest import NOW, ago


def promises(world, engine=None, dry_run=True):
    engine = engine or world.engine()
    report = engine.run(NOW, dry_run=True)                 # the requests, with nothing done to them
    return {p["name"]: p for p in engine.check_promises(report["leads"], NOW, dry_run)}


def with_slack(world, up=True):
    """An engine whose notifier is Slack (a made-up webhook), and the messages it posted."""
    posted: list[str] = []

    class Slack(SlackNotifier):
        def __init__(self):
            super().__init__("https://hooks.example.com/services/made-up", post=None)

        def send(self, text, card=None, to=None):
            if up:
                posted.append(text)
            return up

    engine = world.engine()
    engine.ctx.notifier = Slack()
    return engine, posted


def answered(world, email, minutes_ago, reply_after=20):
    cid = world.lead(email, minutes_ago, owner="11")
    world.crm.add_reply(cid, "email", ago(minutes_ago - reply_after))


def test_the_path_is_checked_in_order_from_form_fill_to_reply(world):
    names = [p.name for p in declared([world.crm, world.source])]
    assert names == ["form_to_contact", "contact_to_owner", "owner_to_reply"]


def test_every_promise_is_kept_when_each_request_moved_on(world):
    for i in range(4):
        answered(world, f"kept{i}@example.com", 200 + i)
    found = promises(world)
    assert [p["status"] for p in found.values()] == ["kept", "kept", "kept"]
    assert all(p["findings"] == [] for p in found.values())


def test_no_reply_at_all_breaks_owner_to_reply_and_says_nothing_came_out(world):
    for i in range(3):
        world.lead(f"silent{i}@example.com", 120 + i, owner="11")
    found = promises(world)
    reply = found["owner_to_reply"]
    assert reply["status"] == "broken" and [f["check"] for f in reply["findings"]] == ["nothing_came_out"]
    assert "Nothing came out: 3 × owner assigned, and not one reply logged within 1 hour." in reply["findings"][0]["text"]
    assert found["form_to_contact"]["status"] == found["contact_to_owner"]["status"] == "kept"


def test_a_step_a_check_already_reports_is_marked_covered_not_reported_twice(world):
    for i in range(3):
        answered(world, f"ok{i}@example.com", 200 + i)
    world.lead("waiting@example.com", 90, owner="11")      # one request past the reply window
    reply = promises(world)["owner_to_reply"]
    assert reply["status"] == "kept" and reply["covered_by"] == "no_reply_remind"


def test_without_the_covering_check_a_stuck_request_is_reported_here(world):
    for i in range(3):
        answered(world, f"ok{i}@example.com", 200 + i)
    world.lead("waiting@example.com", 90, owner="11")
    engine = Engine(world.engine().ctx, [world.source], [c for c in checks_pkg.all_checks() if c.name != "no_reply_remind"])
    reply = promises(world, engine)["owner_to_reply"]
    assert reply["status"] == "broken" and reply["covered_by"] is None
    assert [(f["check"], f["count"]) for f in reply["findings"]] == [("stuck", 1)]


def test_the_window_comes_from_rules_yaml(world):
    world.rules["reply_window_minutes"] = 180
    for i in range(3):
        world.lead(f"silent{i}@example.com", 120 + i, owner="11")
    assert promises(world)["owner_to_reply"]["status"] == "kept"          # not due yet


def test_an_old_contact_counts_from_the_request_not_from_when_it_was_created(world):
    for i in range(3):
        email = f"returning{i}@example.com"
        world.source.add(email, ago(60))
        cid = world.crm.add_contact(email, NOW - timedelta(days=200), owner_id="11")
        world.crm.add_reply(cid, "call", ago(30))
    found = promises(world)
    assert [p["status"] for p in found.values()] == ["kept", "kept", "kept"]


def test_a_drop_in_requests_is_reported_once_on_the_first_step(world):
    for week in range(1, 5):                              # four earlier Mondays with six requests each
        monday = NOW - timedelta(days=1, weeks=week)
        for i in range(6):
            at = monday.replace(hour=10, minute=i)
            world.storage.upsert_lead(to_row({"lead_key": lead_key("acct", f"w{week}r{i}@example.com"), "account_id": "acct",
                                              "email": f"w{week}r{i}@example.com", "submitted_at": at, "created_at": at,
                                              "started_at": at, "owner_assigned_at": at, "replied_at": at}))
    answered(world, "only@example.com", 60 * 26)          # yesterday (Monday): one request
    found = promises(world)
    drops = [(name, f["text"]) for name, p in found.items() for f in p["findings"] if f["check"] == "volume_dropped"]
    assert drops == [("form_to_contact", "Volume dropped: 1 × form submitted on Monday 23 Nov, against a usual 6 on Mondays.")]


def test_a_side_no_connector_can_supply_is_not_checked_and_never_a_failure(world):
    world.crm.capabilities = CRM_ALL - {READ_REPLIES}
    for i in range(3):
        world.lead(f"silent{i}@example.com", 120 + i, owner="11")
    reply = promises(world)["owner_to_reply"]
    assert reply["status"] == "not checked" and reply["findings"] == []
    assert reply["why"] == 'The memory connector does not expose "reply logged", so the promise "owner to reply" was not checked.'


def test_a_dry_run_posts_nothing_and_stores_nothing(world):
    for i in range(3):
        world.lead(f"silent{i}@example.com", 120 + i, owner="11")
    promises(world, dry_run=True)
    assert world.said == [] and world.storage._c.execute("select count(*) from sent").fetchone()[0] == 0
    assert world.storage.list_leads() == [] and world.storage.list_actions() == []


def test_a_broken_promise_is_posted_once_a_day_however_often_the_run_is(world):
    for i in range(3):
        world.lead(f"silent{i}@example.com", 120 + i, owner="11")
    engine, sent = with_slack(world)
    for _ in range(3):
        engine.check_promises(engine.run(NOW, dry_run=True)["leads"], NOW, dry_run=False)
    posted = [s for s in sent if s.startswith("Promise broken")]
    assert posted == ["Promise broken: owner to reply. Nothing came out: 3 × owner assigned, and not one reply logged "
                      "within 1 hour. Dexraflow changed nothing for this; look at the tool that should have done it."]
    assert "@example.com" not in posted[0]                 # counts only: no addresses in Slack
    engine.check_promises(engine.run(NOW + timedelta(days=1), dry_run=True)["leads"], NOW + timedelta(days=1), dry_run=False)
    assert len([s for s in sent if s.startswith("Promise broken")]) == 2     # the next day says it again


def test_a_message_that_could_not_be_sent_is_tried_again_next_run(world):
    for i in range(3):
        world.lead(f"silent{i}@example.com", 120 + i, owner="11")
    engine, _ = with_slack(world, up=False)
    engine.check_promises(engine.run(NOW, dry_run=True)["leads"], NOW, dry_run=False)
    assert not world.storage.sent_before(f"promise:{NOW.date()}:owner_to_reply:nothing_came_out")


def test_without_slack_a_broken_promise_is_not_printed_again(world):
    for i in range(3):
        world.lead(f"silent{i}@example.com", 120 + i, owner="11")
    engine = world.engine()                                # the terminal notifier
    found = {p["name"]: p for p in engine.check_promises(engine.run(NOW, dry_run=True)["leads"], NOW, dry_run=False)}
    assert found["owner_to_reply"]["status"] == "broken"   # still in the Promises section of the run
    assert not [s for s in world.said if s.startswith("Promise broken")]
    assert world.storage._c.execute("select count(*) from sent").fetchone()[0] == 0


def test_promise_checks_write_nothing_to_the_crm(world):
    for i in range(3):
        world.lead(f"silent{i}@example.com", 120 + i, owner="11")
    engine = world.engine()
    before = (dict(world.crm.contacts), dict(world.crm.tasks))
    engine.check_promises(engine.run(NOW, dry_run=True)["leads"], NOW, dry_run=False)
    assert (world.crm.contacts, world.crm.tasks) == before


def test_run_dry_run_prints_the_promises_section(world):
    for i in range(3):
        world.lead(f"silent{i}@example.com", 120 + i, owner="11")
    engine = world.engine()
    real_run = engine.run
    engine.run = lambda dry_run=False: real_run(NOW, dry_run=dry_run)
    out: list[str] = []
    cli.cmd_run(engine, True, out.append)
    text = "\n".join(out)
    assert "Promises (what each connected tool should do next" in text
    assert "  owner to reply: broken. Stuck requests: covered by no_reply_remind." in text
    assert "    Nothing came out: 3 × owner assigned, and not one reply logged within 1 hour." in text
    assert world.said == []


def test_an_owner_whose_assignment_time_is_unknown_still_counts_as_assigned(world):
    """Salesforce keeps when an owner was assigned only in field history, so its connector gives no
    time: an owned record must not read as "not one owner assigned", and its reply is still checked."""
    for i in range(3):
        cid = world.crm.add_contact(f"owned{i}@example.com", ago(200 + i), owner_id="11", owner_assigned_at=None)
        world.source.add(f"owned{i}@example.com", ago(200 + i) - timedelta(seconds=5))
        world.crm.add_reply(cid, "call", ago(190 + i))
    world.crm.add_contact("queued@example.com", ago(150), owner_id=None)
    world.source.add("queued@example.com", ago(150) - timedelta(seconds=5))
    found = promises(world)
    owner = found["contact_to_owner"]
    assert not any(f["check"] == "nothing_came_out" for f in owner["findings"])
    assert owner["status"] == "kept"                       # the queued request is reported by no_owner, not here
    reply = found["owner_to_reply"]
    assert reply["status"] == "kept" and reply["findings"] == []


def test_owned_requests_with_no_assignment_time_are_still_checked_for_a_reply(world):
    for i in range(3):
        world.crm.add_contact(f"quiet{i}@example.com", ago(120 + i), owner_id="11", owner_assigned_at=None)
        world.source.add(f"quiet{i}@example.com", ago(120 + i) - timedelta(seconds=5))
    reply = promises(world)["owner_to_reply"]
    assert reply["status"] == "broken" and [f["check"] for f in reply["findings"]] == ["nothing_came_out"]
