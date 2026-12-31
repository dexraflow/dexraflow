"""Which server is this, and is its database still the one that it was? Two whole servers, every mix of their parts, and a real restore."""
import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")
from pg_server import owner_dsn  # noqa: E402
from server_world import ServerWorld  # noqa: E402

from dexraflow.approval import usable_key  # noqa: E402
from dexraflow.server.admin import set_approver  # noqa: E402

pytestmark = pytest.mark.skipif(owner_dsn() is None, reason="needs PostgreSQL")


@pytest.fixture
def w(tmp_path):
    world = ServerWorld(tmp_path)
    yield world
    world.close()


@pytest.fixture
def two(tmp_path):
    """Two servers with the same customer number, the same people with the same keys, and the same failed execution."""
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    one, two = ServerWorld(tmp_path / "one"), ServerWorld(tmp_path / "two")
    yield one, two
    one.close()
    two.close()


def test_the_approval_of_one_server_is_worth_nothing_at_another_one(two):
    """A test server and the one for customers count the same customers and plans, and the same person approves at both with the same key."""
    a, b = (x.ready() for x in two)
    for c in (a, b):
        c.gtm.batch(2, fails=(2,))
    b.approver.key = a.approver.key                          # the same person, with one key
    pub = a.approver.key.with_suffix(".key.pub").read_text()
    set_approver(two[1].approvers, b.tenant, b.approver.id, pub)
    two[1].pg.sql("update people set signing_key=%s where id=%s", (usable_key(pub), b.approver.id))
    ta, tb = a.planned(), b.planned()
    pa, pb = (c.approver.call("GET", f"/v1/recovery/batches/{t}").json() for c, t in ((a, ta), (b, tb)))
    assert (a.tenant, a.approver.id, ta) == (b.tenant, b.approver.id, tb)
    signed = a.approver.signed(tb, pb["code"])                 # as server one would have it signed, with the very code of server two
    r = b.approver.approve(tb, signed)
    assert r.status_code == 409 and r.json()["reason"] == "other_statement" and not b.approvals(), r.text

    # Somebody who holds the API of server two takes it all the same. The worker does not.
    two[1].settings.server = two[0].identity
    assert b.approver.approve(tb, signed).status_code == 200
    j = b.apply(tb)
    assert not b.gtm.hubspot.writes and "another server" in str(j), j
    two[1].settings.server = two[1].identity
    assert pa["code"] and a.approver.approve(ta).status_code == 200 and a.apply(ta)["status"] == "finished" and a.gtm.hubspot.writes
