"""The storage contract, run against SQLite."""
import pytest

from dexraflow.storage import SqliteStorage, Storage, StorageError, open_storage

ACTION = {"account_id": "acct", "contact_id": "10", "email": "ada@example.com", "lead_key": "acct:ada@example.com",
          "check_name": "no_owner", "action": "assign_owner", "before_value": {"owner_id": None},
          "after_value": {"owner_id": "7"}, "mode": "auto", "status": "suggested", "reason": "no owner after 30 minutes"}


@pytest.fixture
def storage(tmp_path):
    return SqliteStorage(tmp_path / "t.db")


def test_implements_the_interface(storage):
    assert isinstance(storage, Storage) and storage.backend == "sqlite"
    with pytest.raises(TypeError):
        Storage()


def test_one_action_per_lead_and_check(storage):
    a, created = storage.add_action(ACTION)
    b, again = storage.add_action({**ACTION, "reason": "second try"})
    assert created and not again and a["id"] == b["id"] and b["reason"] == "no owner after 30 minutes"
    other, created = storage.add_action({**ACTION, "check_name": "no_reply_remind"})
    assert created and other["id"] != a["id"] and storage.find_action(ACTION["lead_key"], "missing") is None


def test_action_round_trip_update_and_listing(storage):
    a, _ = storage.add_action(ACTION)
    assert storage.get_action(a["id"])["before_value"] == {"owner_id": None}
    assert storage.update_action(a["id"], status="applied", note="x")["status"] == "applied"
    assert storage.get_action(a["id"])["note"] == "x" and storage.get_action(a["id"])["check_name"] == "no_owner"
    storage.add_action({**ACTION, "lead_key": "acct:bo@example.com", "email": "bo@example.com"})
    assert [r["email"] for r in storage.list_actions()] == ["bo@example.com", "ada@example.com"]      # newest first
    assert len(storage.list_actions(limit=1)) == 1 and storage.get_action("nope") is None
    with pytest.raises(StorageError):
        storage.update_action(999, status="applied")


def test_lead_history_upsert_merges_and_orders(storage):
    storage.upsert_lead({"lead_key": "acct:a", "email": "a", "started_at": "2026-11-24T10:00:00+00:00", "fields": {"company": "Example Co"}})
    storage.upsert_lead({"lead_key": "acct:a", "owner_id": "7"})                                       # a partial update keeps the rest
    storage.upsert_lead({"lead_key": "acct:b", "email": "b", "started_at": "2026-11-24T11:00:00+00:00"})
    a = storage.get_lead("acct:a")
    assert a["owner_id"] == "7" and a["email"] == "a" and a["fields"] == {"company": "Example Co"}
    assert [l["lead_key"] for l in storage.list_leads()] == ["acct:b", "acct:a"]
    assert [l["lead_key"] for l in storage.list_leads(since="2026-11-24T10:30:00+00:00")] == ["acct:b"]
    assert storage.get_lead("acct:zzz") is None


def test_data_survives_reopening_and_default_path(tmp_path, monkeypatch):
    path = tmp_path / "keep.db"
    with SqliteStorage(path) as store:
        store.add_action(ACTION)
    assert SqliteStorage(path).find_action(ACTION["lead_key"], "no_owner")["status"] == "suggested"
    monkeypatch.setenv("DEXRAFLOW_DB", str(tmp_path / "env.db"))
    assert isinstance(open_storage(), SqliteStorage) and (tmp_path / "env.db").exists()


def test_close_releases_sqlite_file_and_is_idempotent(tmp_path):
    path = tmp_path / "demo.db"
    with SqliteStorage(path) as store:
        store.add_action(ACTION)
    store.close()
    path.unlink()
    assert not path.exists()
