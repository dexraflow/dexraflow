"""SQLite storage in one local file. No setup and no account."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from ..util import utcnow
from .base import ACTION_FIELDS, LEAD_FIELDS, Storage, StorageError


class SqliteStorage(Storage):
    backend = "sqlite"

    def __init__(self, path: Path | str = "dexraflow.db"):
        self._lock = threading.Lock()
        self._c = sqlite3.connect(str(path), check_same_thread=False)
        self._c.executescript("""
            create table if not exists actions (
              id integer primary key autoincrement, lead_key text not null, check_name text not null,
              created_at text not null, data text not null, unique (lead_key, check_name));
            create table if not exists leads (
              lead_key text primary key, started_at text, data text not null);
        """)
        self._c.commit()

    @staticmethod
    def _action(r: tuple) -> dict:
        return {**json.loads(r[4]), "id": r[0], "lead_key": r[1], "check_name": r[2], "created_at": r[3]}

    def find_action(self, lead_key: str, check_name: str) -> dict | None:
        r = self._c.execute("select * from actions where lead_key=? and check_name=?", (lead_key, check_name)).fetchone()
        return self._action(r) if r else None

    def add_action(self, row: dict) -> tuple[dict, bool]:
        clean = {k: row.get(k) for k in ACTION_FIELDS}
        clean["updated_at"] = utcnow().isoformat()
        with self._lock:
            try:
                cur = self._c.execute("insert into actions (lead_key, check_name, created_at, data) values (?,?,?,?)",
                                      (clean["lead_key"], clean["check_name"], utcnow().isoformat(), json.dumps(clean, default=str)))
                self._c.commit()
            except sqlite3.IntegrityError:        # this lead already has an action for this check
                return self.find_action(clean["lead_key"], clean["check_name"]), False
        return self.get_action(cur.lastrowid), True

    def get_action(self, action_id: int | str) -> dict | None:
        try:
            r = self._c.execute("select * from actions where id=?", (int(action_id),)).fetchone()
        except (TypeError, ValueError):
            return None
        return self._action(r) if r else None

    def update_action(self, action_id: int | str, **data: Any) -> dict:
        row = self.get_action(action_id)
        if not row:
            raise StorageError(f"action {action_id} not found")
        body = {k: v for k, v in {**row, **data, "updated_at": utcnow().isoformat()}.items()
                if k not in ("id", "lead_key", "check_name", "created_at")}
        with self._lock:
            self._c.execute("update actions set data=? where id=?", (json.dumps(body, default=str), row["id"]))
            self._c.commit()
        return self.get_action(action_id)

    def list_actions(self, limit: int = 200, since: str | None = None) -> list[dict]:
        rows = self._c.execute("select * from actions where created_at >= ? order by created_at desc, id desc limit ?",
                               (since or "", limit)).fetchall()
        return [self._action(r) for r in rows]

    def get_lead(self, lead_key: str) -> dict | None:
        r = self._c.execute("select data from leads where lead_key=?", (lead_key,)).fetchone()
        return json.loads(r[0]) if r else None

    def upsert_lead(self, row: dict) -> dict:
        old = self.get_lead(row["lead_key"]) or {}
        clean = {**old, **{k: row[k] for k in LEAD_FIELDS if k in row}, "updated_at": utcnow().isoformat()}
        with self._lock:
            self._c.execute("insert into leads (lead_key, started_at, data) values (?,?,?) "
                            "on conflict(lead_key) do update set started_at=excluded.started_at, data=excluded.data",
                            (clean["lead_key"], clean.get("started_at"), json.dumps(clean, default=str)))
            self._c.commit()
        return clean

    def list_leads(self, since: str | None = None, limit: int = 500) -> list[dict]:
        rows = self._c.execute("select data from leads where coalesce(started_at, '') >= ? order by started_at desc limit ?",
                               (since or "", limit)).fetchall()
        return [json.loads(r[0]) for r in rows]
