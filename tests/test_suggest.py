"""Suggest: patterns found in synthetic history with plain code. No AI, no key."""
from datetime import datetime, timedelta, timezone

from dexraflow.config import load_rules
from dexraflow.suggest import find_proposals
from tests.conftest import OWNERS
from tests.test_rules import TEXT

MONDAY = datetime(2026, 11, 16, 14, 0, tzinfo=timezone.utc)


def lead(i, start, owner="11", reply_after=None):
    return {"lead_key": f"acct:l{i}@example.com", "account_id": "acct", "email": f"l{i}@example.com", "owner_id": owner,
            "owner_name": OWNERS.get(owner), "contact_id": str(i), "source": "Demo request form", "started_at": start.isoformat(),
            "owner_assigned_at": (start + timedelta(minutes=2)).isoformat() if owner else None,
            "replied_at": (start + timedelta(minutes=reply_after)).isoformat() if reply_after is not None else None}


def history(base=MONDAY):
    leads = [lead(i, base + timedelta(days=i % 5, minutes=i), owner=("11", "22")[i % 2], reply_after=20 if i % 8 else 200) for i in range(40)]
    saturday = base + timedelta(days=5)
    return leads + [lead(100 + i, saturday + timedelta(minutes=30 * i), owner="33" if i < 3 else "11", reply_after=15 if i < 3 else None) for i in range(8)]


def test_slow_weekends_become_a_proposal_with_evidence(tmp_path):
    p = tmp_path / "rules.yaml"
    p.write_text(TEXT)
    (found,) = [x for x in find_proposals(history(), [], load_rules(p), OWNERS) if x["kind"] == "slow_weekends"]
    assert found["changes"] == [{"path": "weekend_owner_id", "from": None, "to": "33"}] and "Jo Placeholder" in found["title"]
    assert found["evidence"] == ["At the weekend: 3 of 8 answered inside 60 minutes (38%).", "All other times: 35 of 40 (88%)."]
    assert find_proposals(history()[:4], [], load_rules(p), OWNERS) == []           # too little history
