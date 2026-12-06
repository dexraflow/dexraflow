"""SQLite storage in one local file. No setup and no account."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ..util import utcnow
from .base import ACTION_FIELDS, LEAD_FIELDS, Storage, StorageError


class SqliteStorage(Storage):
    backend = "sqlite"

    def __init__(self, path: Path | str = "dexraflow.db", *, clock: Callable[[], datetime] | None = None):
        self._clock = utcnow if clock is None else clock
        self._lock = threading.Lock()
        self.path = str(path)
        try:
            self._c = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
            self._setup()
        except sqlite3.Error as e:
            raise StorageError(f"The database {self.path} could not be opened ({e})") from e

    def _setup(self) -> None:
        self._c.executescript("""
            create table if not exists actions (
              id integer primary key autoincrement, lead_key text not null, check_name text not null,
              created_at text not null, data text not null, unique (lead_key, check_name));
            create table if not exists leads (
              lead_key text primary key, started_at text, data text not null);
            create table if not exists outbox (
              id integer primary key autoincrement, key text not null unique, created_at text not null, data text not null);
            create table if not exists runs (
              id integer primary key autoincrement, started_at text not null, data text not null);
            create table if not exists findings (
              key text primary key, data text not null);
        """)
        self._c.commit()

    def check(self) -> None:
        """Take the write lock and let go again: proves reading and writing work, changes nothing."""
        with self._lock:
            try:
                self._c.execute("select count(*) from actions").fetchone()
                if self._c.in_transaction:
                    self._c.commit()
                self._c.execute("begin immediate")
                self._c.execute("rollback")
            except sqlite3.Error as e:
                raise StorageError(f"The database {self.path} cannot be read and written right now ({e})") from e

    def lock_path(self):
        return None if self.path == ":memory:" else Path(self.path + ".lock")

    def queue_message(self, key: str, text: str, card: dict | None = None) -> bool:
        with self._lock:
            try:
                self._c.execute("insert into outbox (key, created_at, data) values (?,?,?)",
                                (key, self._clock().isoformat(), json.dumps({"text": text, "card": card}, default=str)))
                self._c.commit()
            except sqlite3.IntegrityError:        # already kept
                self._c.rollback()
                return False
        return True

    def queued_messages(self, limit: int = 50) -> list[dict]:
        rows = self._c.execute("select id, key, data from outbox order by id limit ?", (limit,)).fetchall()
        return [{"id": r[0], "key": r[1], **json.loads(r[2])} for r in rows]

    def delete_message(self, message_id: int | str) -> None:
        with self._lock:
            self._c.execute("delete from outbox where id=?", (int(message_id),))
            self._c.commit()

    @staticmethod
    def _action(r: tuple) -> dict:
        return {**json.loads(r[4]), "id": r[0], "lead_key": r[1], "check_name": r[2], "created_at": r[3]}

    def find_action(self, lead_key: str, check_name: str) -> dict | None:
        r = self._c.execute("select * from actions where lead_key=? and check_name=?", (lead_key, check_name)).fetchone()
        return self._action(r) if r else None

    def add_action(self, row: dict) -> tuple[dict, bool]:
        clean = {k: row.get(k) for k in ACTION_FIELDS}
        clean["updated_at"] = self._clock().isoformat()
        with self._lock:
            try:
                cur = self._c.execute("insert into actions (lead_key, check_name, created_at, data) values (?,?,?,?)",
                                      (clean["lead_key"], clean["check_name"], self._clock().isoformat(), json.dumps(clean, default=str)))
                self._c.commit()
            except sqlite3.IntegrityError:        # this lead already has an action for this check
                self._c.rollback()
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
        body = {k: v for k, v in {**row, **data, "updated_at": self._clock().isoformat()}.items()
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
        clean = {**old, **{k: row[k] for k in LEAD_FIELDS if k in row}, "updated_at": self._clock().isoformat()}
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

    def add_run(self, row: dict) -> dict:
        with self._lock:
            cur = self._c.execute("insert into runs (started_at, data) values (?,?)",
                                  (str(row.get("started_at") or self._clock().isoformat()), json.dumps(row, default=str)))
            self._c.commit()
        return {**row, "id": cur.lastrowid}

    def list_runs(self, limit: int = 20) -> list[dict]:
        rows = self._c.execute("select id, data from runs order by id desc limit ?", (limit,)).fetchall()
        return [{**json.loads(r[1]), "id": r[0]} for r in rows]

    def list_findings(self, open_only: bool = True) -> list[dict]:
        rows = [json.loads(r[0]) for r in self._c.execute("select data from findings order by rowid").fetchall()]
        return [r for r in rows if not (open_only and r.get("resolved_at"))]

    def save_finding(self, row: dict) -> None:
        with self._lock:
            self._c.execute("insert into findings (key, data) values (?,?) on conflict(key) do update set data=excluded.data",
                            (row["key"], json.dumps(row, default=str)))
            self._c.commit()

    def close(self) -> None:
        """Close the SQLite connection. Safe to call more than once."""
        with self._lock:
            if getattr(self, "_c", None) is not None:
                self._c.close()
                self._c = None
