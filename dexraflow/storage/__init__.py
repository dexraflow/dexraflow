"""Storage for the action log and the lead history."""
from __future__ import annotations

from pathlib import Path

from .base import Storage, StorageError
from .sqlite import SqliteStorage

__all__ = ["Storage", "StorageError", "SqliteStorage", "open_storage"]


def open_storage(path: Path | str | None = None) -> Storage:
    """SQLite in a local file (DEXRAFLOW_DB, default ./dexraflow.db)."""
    from ..config import db_path
    return SqliteStorage(path or db_path())
