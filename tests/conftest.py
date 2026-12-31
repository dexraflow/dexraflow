"""Shared fixtures: an in-memory CRM, a fixed list of form fills, a temporary SQLite file."""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parent.parent), str(Path(__file__).resolve().parent)]

if os.environ.get("DEXRAFLOW_TEST_LEDGER") == "postgres":      # the same recovery tests, with the server's ledger
    import pg_server  # noqa: E402
    pg_server.use_everywhere()

from dexraflow.config import load_rules  # noqa: E402
from dexraflow.crm.memory import MemoryCRM  # noqa: E402
from dexraflow.engine import Context, Engine  # noqa: E402
from dexraflow.notify import ConsoleNotifier  # noqa: E402
from dexraflow.sources.memory import MemorySource  # noqa: E402
from dexraflow.storage import SqliteStorage  # noqa: E402

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)      # a Tuesday
OWNERS = {"11": "Riley Example", "22": "Sam Sample", "33": "Jo Placeholder"}
ROOT = Path(__file__).resolve().parent.parent
# The packaged default rules, not the repository's rules.yaml: a contributor may have edited
# their own rules.yaml to try Dexraflow, and the tests must not depend on that.
DEFAULT_RULES = ROOT / "dexraflow" / "default_rules.yaml"


def ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


class World:
    """Everything a test needs, with every rule switched to auto unless the test says otherwise."""

    def __init__(self, tmp_path: Path):
        self.crm, self.source, self.storage = MemoryCRM(OWNERS, account_id="acct"), MemorySource(), SqliteStorage(tmp_path / "t.db")
        self.rules_path = tmp_path / "rules.yaml"
        self.rules_path.write_text(DEFAULT_RULES.read_text(encoding="utf-8"), encoding="utf-8")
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


@pytest.fixture(autouse=True)
def clean_settings(monkeypatch, tmp_path_factory):
    """No test sees the developer's own keys, and none writes a log file into the repository or a login into the home folder."""
    for name in ("HUBSPOT_ACCESS_TOKEN", "HUBSPOT_PORTAL_ID", "ALLOWED_WRITE_PORTALS", "SLACK_WEBHOOK_URL", "SLACK_BOT_TOKEN", "ALLOWED_WRITE_CHANNELS", "LEMLIST_API_KEY", "ALLOWED_WRITE_CAMPAIGNS", "ANTHROPIC_API_KEY",
                 "LEAD_WEBHOOK_SECRET", "DEXRAFLOW_CRM", "DEXRAFLOW_NOTIFIER", "DEXRAFLOW_RULES", "DEXRAFLOW_DB", "DEXRAFLOW_DEBUG", "DEXRAFLOW_AI_TIMEOUT",
                 "N8N_API_URL", "N8N_API_KEY", "HUBSPOT_WRITE_TOKEN",
                 "EMAIL_HOST", "EMAIL_PORT", "EMAIL_USER", "EMAIL_PASSWORD", "EMAIL_FROM", "EMAIL_TO"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEXRAFLOW_LOG", "off")
    monkeypatch.setenv("DEXRAFLOW_LOGIN_FILE", str(tmp_path_factory.getbasetemp() / uuid.uuid4().hex / "login.json"))


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    """A test of the console in a real browser that fails leaves behind what could be seen then, and says where."""
    report = yield
    look = sys.modules.get("browser_evidence")
    if look and report.failed and "tab" in item.fixturenames:
        report.sections.append(("evidence", f"What the browser and the server showed is in {look.tried(lambda: look.keep(item.nodeid, report.when, item.funcargs['tmp_path']))}"))
    return report
