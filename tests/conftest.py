"""Shared fixtures: an in-memory CRM, a fixed list of form fills, a temporary SQLite file."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dexraflow.config import load_rules  # noqa: E402
from dexraflow.crm.memory import MemoryCRM  # noqa: E402
from dexraflow.engine import Context, Engine  # noqa: E402
from dexraflow.notify import ConsoleNotifier  # noqa: E402
from dexraflow.sources.memory import MemorySource  # noqa: E402
from dexraflow.storage import SqliteStorage  # noqa: E402

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)      # a Tuesday
OWNERS = {"11": "Riley Example", "22": "Sam Sample", "33": "Jo Placeholder"}
ROOT = Path(__file__).resolve().parent.parent


def ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


class World:
    """Everything a test needs, with every rule switched to auto unless the test says otherwise."""

    def __init__(self, tmp_path: Path):
        self.crm, self.source, self.storage = MemoryCRM(OWNERS, account_id="acct"), MemorySource(), SqliteStorage(tmp_path / "t.db")
        self.rules_path = tmp_path / "rules.yaml"
        self.rules_path.write_text((ROOT / "rules.yaml").read_text())
        self.rules = load_rules(self.rules_path)
        self.rules.update(rotation_owner_ids=["11", "22"], fallback_owner_id="33", manager_slack_mention="<@MGR>")
        self.rules["actions"] = {k: "auto" for k in self.rules["actions"]}
        self.said: list[str] = []
        self.cards: list[dict] = []

    def engine(self) -> Engine:
        notifier = ConsoleNotifier(self.said.append, prefix="")
        send = notifier.send
        notifier.send = lambda text, card=None: (self.cards.append(card), send(text, card))[1]
        return Engine(Context(self.crm, self.storage, notifier, self.rules), [self.source])

    def run(self, now: datetime = NOW, dry_run: bool = False) -> dict:
        return self.engine().run(now, dry_run=dry_run)

    def lead(self, email: str, minutes_ago: float, owner: str | None = None, contact: bool = True, **values) -> str | None:
        self.source.add(email, ago(minutes_ago), **values)
        return self.crm.add_contact(email, ago(minutes_ago) + timedelta(seconds=5), owner_id=owner) if contact else None


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)
