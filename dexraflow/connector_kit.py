"""The connector kit: list connectors, scaffold a new one, and check it against its contract.

  dexraflow connector list
  dexraflow connector new <name> --type crm|source|notifier
  dexraflow connector check <name>

`new` and `check` work inside a clone of the repository, because they create and run files
there. Read CONNECTORS.md and AGENTS.md before building a connector.
"""
from __future__ import annotations

import contextlib
import io
import re
from pathlib import Path
from typing import Callable

from .capabilities import IN_WORDS

TYPES = {"crm": ("crm", "CRMContract", "CRM"), "source": ("sources", "LeadSourceContract", "LeadSource"),
         "notifier": ("notify", "NotifierContract", "Notifier")}
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
Out = Callable[[str], None]


class KitError(RuntimeError):
    pass


def find_repo(start: Path | None = None) -> Path:
    """The root of a Dexraflow clone at or above `start`."""
    here = (start or Path.cwd()).resolve()
    for folder in (here, *here.parents):
        toml = folder / "pyproject.toml"
        if toml.exists() and (folder / "dexraflow").is_dir() and re.search(r'^name\s*=\s*"dexraflow"', toml.read_text(), re.M):
            return folder
    raise KitError("Run this inside a clone of the Dexraflow repository: git clone https://github.com/dexraflow/dexraflow.git")


# ---------------------------------------------------------------- list
def all_connectors() -> list[dict]:
    from . import crm, notify, sources
    rows = []
    for kind, found in (("crm", crm.connectors()), ("source", sources.available()), ("notifier", notify.available())):
        for name, cls in sorted(found.items()):
            rows.append({"type": kind, "name": name, "status": cls.status, "capabilities": sorted(cls.capabilities),
                         "env_vars": list(cls.env_vars), "module": cls.__module__})
    return rows


def cmd_list(out: Out = print) -> int:
    out(f"{'type':9} {'name':18} {'status':13} can")
    for r in all_connectors():
        out(f"{r['type']:9} {r['name']:18} {r['status']:13} {', '.join(IN_WORDS.get(c, c) for c in r['capabilities'])}")
    out("\nofficial: maintained in this repository. community: contributed and reviewed. "
        "experimental: not yet confirmed against the real service.")
    return 0


# ---------------------------------------------------------------- new
def _camel(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_"))


def _templates(name: str, kind: str) -> dict[str, str]:
    cls, upper = _camel(name), name.upper()
    if kind == "crm":
        code = f'''"""{cls}: a CRM connector. EXPERIMENTAL until confirmed on a real sandbox account.

Before writing any call, read the vendor's current official API documentation. Do not rely
on memory. Implement the reads first; implement writes last. See AGENTS.md.

Environment: {upper}_API_TOKEN, {upper}_ACCOUNT_ID, ALLOWED_WRITE_PORTALS.
"""
from __future__ import annotations

import os
import time
from datetime import datetime
from typing import Any

import requests

from ..capabilities import READ_CONTACTS, READ_OWNERS  # add READ_REPLIES, ASSIGN_OWNER, CREATE_CONTACT, CREATE_TASK as you implement them
from ..config import allowed_write_accounts
from .base import CRM, CRMError, WriteRefused

API = "https://api.example.com"   # TODO: the vendor's API base address, from their documentation


class {cls}CRM(CRM):
    name = "{name}"
    status = "experimental"
    capabilities = frozenset({{READ_CONTACTS, READ_OWNERS}})   # declare a capability only once its method works
    env_vars = ("{upper}_API_TOKEN", "{upper}_ACCOUNT_ID", "ALLOWED_WRITE_PORTALS")

    def __init__(self, token: str, account_id: str, allowed_writes: set[str] | None = None, session: Any = None):
        self.account_id = str(account_id)
        self._allowed = allowed_write_accounts() if allowed_writes is None else {{str(x) for x in allowed_writes}}
        self._s = session or requests.Session()
        self._s.headers.update({{"Authorization": f"Bearer {{token}}"}})   # TODO: the vendor's auth header

    @classmethod
    def from_env(cls) -> "{cls}CRM":
        token, account = os.environ.get("{upper}_API_TOKEN", ""), os.environ.get("{upper}_ACCOUNT_ID", "")
        if not token or not account:
            raise CRMError("Set {upper}_API_TOKEN and {upper}_ACCOUNT_ID in .env (see .env.example).")
        return cls(token, account)

    # -- transport: every request goes through here ------------------------------
    def _call(self, method: str, url: str, **kw: Any) -> dict:
        """One request. Retries on a rate limit or a server error; raises CRMError otherwise.
        Never put the token in an error message or a log line."""
        for attempt in range(4):
            r = self._s.request(method, url, timeout=30, **kw)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                raise CRMError(f"{{method}} {{url.split('?')[0]}} -> HTTP {{r.status_code}}")
            return r.json() if r.text else {{}}
        raise CRMError(f"{{method}} {{url.split('?')[0]}} failed after retries")

    def _write(self, method: str, url: str, *, action: str, **kw: Any) -> dict:
        """THE write guard: every change to the CRM goes through here. Do not bypass it."""
        if not self.account_id or self.account_id not in self._allowed:
            raise WriteRefused(f"write refused ({{action}}): account {{self.account_id or '<unknown>'}} is not in ALLOWED_WRITE_PORTALS")
        return self._call(method, url, **kw)

    # -- reads: implement these first ---------------------------------------------
    def owners(self) -> dict[str, str]:
        raise NotImplementedError("TODO: return {{owner id: display name}}")

    def contacts_created_between(self, since: datetime, until: datetime) -> list[dict]:
        raise NotImplementedError("TODO: every page of contacts created in the window, as contact dicts (see crm/base.py)")

    def contact_by_email(self, email: str) -> dict | None:
        raise NotImplementedError("TODO: one contact dict, or None")

    def contact_by_id(self, contact_id: str) -> dict | None:
        raise NotImplementedError("TODO: one contact dict, or None")

    # -- optional: uncomment, implement, then add the capability above -------------
    # def first_reply(self, contact_id: str, after: datetime) -> dict | None:        # READ_REPLIES
    # def set_owner(self, contact_id: str, owner_id: str | None) -> None:            # ASSIGN_OWNER, via self._write
    # def create_contact(self, properties: dict[str, str]) -> dict:                  # CREATE_CONTACT, via self._write
    # def create_task(self, contact_id, owner_id, subject, body="") -> str:          # CREATE_TASK, via self._write
'''
        make = f'''    def make_connector(self, http, writes_on):
        return {cls}CRM(self.CREDENTIAL, "424242", allowed_writes={{"424242"}} if writes_on else set(), session=http)'''
        imports = f"from dexraflow.crm.{name} import {cls}CRM"
        scenarios = {"owners": {"owners": {"101": "Riley Example"}},
                     "contacts_paged": {"since": "2026-11-24T00:00:00Z", "until": "2026-11-25T00:00:00Z", "emails": ["ada.example@example.com"], "first_created_at": "2026-11-24T10:00:01+00:00"},
                     "contacts_empty": {"since": "2026-11-24T00:00:00Z", "until": "2026-11-25T00:00:00Z"},
                     "contacts_missing_fields": {"since": "2026-11-24T00:00:00Z", "until": "2026-11-25T00:00:00Z", "contacts": [{"id": "301", "email": "", "owner_id": None}]},
                     "contact_by_email": {"email": "Ada.Example@example.com", "id": "201"},
                     "contact_by_id": {"id": "201", "email": "ada.example@example.com"}, "contact_not_found": {},
                     "rate_limited": {"owners": {"101": "Riley Example"}}, "bad_credentials": {}}
    elif kind == "source":
        code = f'''"""{cls}: a lead source. EXPERIMENTAL until confirmed on a real sandbox account.

Before writing any call, read the vendor's current official API documentation. Do not rely
on memory. A source only reads. See AGENTS.md.

Environment: {upper}_API_TOKEN.
"""
from __future__ import annotations

import os
import time
from datetime import datetime
from typing import Any

import requests

from .base import LeadSource, SourceError

API = "https://api.example.com"   # TODO: the vendor's API base address, from their documentation


class {cls}(LeadSource):
    name = "{name}"
    status = "experimental"
    env_vars = ("{upper}_API_TOKEN",)

    def __init__(self, token: str | None = None, session: Any = None):
        self._token = token if token is not None else os.environ.get("{upper}_API_TOKEN", "")
        self._s = session or requests.Session()

    def _get(self, url: str, **params: Any) -> dict:
        """One read. Retries on a rate limit or a server error; raises SourceError otherwise.
        Never put the token in an error message or a log line."""
        if not self._token:
            raise SourceError("Set {upper}_API_TOKEN in .env (see .env.example).")
        for attempt in range(4):
            r = self._s.request("GET", url, params=params or None, headers={{"Authorization": f"Bearer {{self._token}}"}}, timeout=30)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                raise SourceError(f"GET {{url.split('?')[0]}} -> HTTP {{r.status_code}}")
            return r.json() if r.text else {{}}
        raise SourceError(f"GET {{url.split('?')[0]}} failed after retries")

    def fetch(self, since: datetime, until: datetime, ctx: Any) -> list[dict]:
        raise NotImplementedError("TODO: every page of submissions inside the window, as submission dicts (see sources/base.py)")
'''
        make = f'''    def make_source(self, http):
        return {cls}(token=self.CREDENTIAL, session=http), SimpleNamespace(crm=None, storage=None, rules={{}})'''
        imports = f"from types import SimpleNamespace\n\nfrom dexraflow.sources.{name} import {cls}"
        w = {"since": "2026-11-24T00:00:00Z", "until": "2026-11-25T00:00:00Z"}
        scenarios = {"submissions_paged": {**w, "emails": ["ada.example@example.com"], "check_email": "ada.example@example.com", "check_submitted_at": "2026-11-24T09:15:00+00:00"},
                     "submissions_empty": w, "submissions_missing_fields": {**w, "emails": ["blake.sample@example.com"]},
                     "rate_limited": {**w, "emails": ["blake.sample@example.com"]}, "bad_credentials": w}
    else:
        code = f'''"""{cls}: a notifier. EXPERIMENTAL until confirmed on a real test channel.

Before writing any call, read the vendor's current official API documentation. Do not rely
on memory. See AGENTS.md.

Environment: {upper}_WEBHOOK_URL.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import requests

from ..capabilities import SEND_MESSAGE  # add RICH_MESSAGES or CHOOSE_RECIPIENT once they work
from .base import Notifier

log = logging.getLogger("dexraflow.{name}")


class {cls}Notifier(Notifier):
    name = "{name}"
    status = "experimental"
    capabilities = frozenset({{SEND_MESSAGE}})
    env_vars = ("{upper}_WEBHOOK_URL",)

    def __init__(self, url: str | None = None, post: Any = requests.post):
        self.url = url if url is not None else os.environ.get("{upper}_WEBHOOK_URL", "")
        self._post = post

    def send(self, text: str, card: dict | None = None, to: str | None = None) -> bool:
        if not self.url:
            return False                      # not configured: send nothing
        raise NotImplementedError("TODO: post the message. Return True when accepted, False otherwise. "
                                  "Never raise, and never log self.url: it is a secret.")
'''
        make = f'''    def make_notifier(self, http, configured):
        return {cls}Notifier(f"https://hooks.example.com/services/{{self.CREDENTIAL}}" if configured else "", post=http.post)'''
        imports = f"from dexraflow.notify.{name} import {cls}Notifier"
        t = "Owner assigned. A lead had no owner after 30 minutes."
        scenarios = {"send": {"text": t}, "rate_limited": {"text": t, "returns": False}, "bad_credentials": {"text": t, "returns": False},
                     "server_error": {"text": t, "returns": False}}
    folder, contract, _ = TYPES[kind]
    test = f'''"""{name}: the {kind} contract. Generated by `dexraflow connector new`. Do not weaken these tests."""
from pathlib import Path

{imports}
from dexraflow.testing import {contract}


class Test{cls}({contract}):
    fixtures = Path(__file__).parent / "fixtures" / "{name}"

{make}
'''
    env_names = {"crm": [f"{upper}_API_TOKEN", f"{upper}_ACCOUNT_ID"], "source": [f"{upper}_API_TOKEN"], "notifier": [f"{upper}_WEBHOOK_URL"]}[kind]
    doc = f'''# {cls} connector ({kind})

**Status: experimental.** It passes the contract tests against fixtures. It has not been
confirmed against the real service. Change the status only after a real run on a sandbox.

## What it does

TODO: one or two sentences.

## Permissions it needs

List the narrowest permissions the vendor offers that make this work, read-only first.

| Use | Permission |
|---|---|
| Reading | TODO |
| Writing (optional, off by default) | TODO |

Source: TODO link to the vendor's official documentation, and the date you read it.

## Settings

| Variable | What it is |
|---|---|
''' + "".join(f"| `{v}` | TODO |\n" for v in env_names) + f'''
## Try it on a sandbox, never on production

1. Create a sandbox or developer account with the vendor: TODO link.
2. Put that account's credentials in `.env`.
3. Run `dexraflow run --dry-run` and read the report.
4. Only then switch a rule on in `rules.yaml`, with `ALLOWED_WRITE_PORTALS` set to the sandbox account.

## Checked

- [ ] `dexraflow connector check {name}` passes
- [ ] A real run on a sandbox account worked, on (date), by (who)
'''
    return {"code": code, "test": test, "doc": doc, "scenarios": scenarios, "env": env_names, "folder": folder}


def cmd_new(name: str, kind: str, root: Path | None = None, out: Out = print) -> int:
    if kind not in TYPES:
        raise KitError(f"--type must be one of: {', '.join(TYPES)}")
    if not NAME_RE.match(name or ""):
        raise KitError("The name must be lower case letters, digits and underscores, starting with a letter, e.g. pipedrive")
    root = root or find_repo()
    t = _templates(name, kind)
    code_path = root / "dexraflow" / t["folder"] / f"{name}.py"
    fixtures = root / "tests" / "connectors" / "fixtures" / name
    test_path = root / "tests" / "connectors" / f"test_{name}_contract.py"
    doc_path = root / "docs" / "connectors" / f"{name}.md"
    for p in (code_path, test_path, doc_path, fixtures):
        if p.exists():
            raise KitError(f"{p.relative_to(root)} already exists. Pick another name, or delete it first.")
    import json
    code_path.write_text(t["code"])
    fixtures.mkdir(parents=True)
    for scenario, expect in t["scenarios"].items():
        (fixtures / f"{scenario}.json").write_text(json.dumps({
            "description": "TODO: describe this scenario",
            "_todo": "Fill 'exchanges' from the vendor's API reference, with made-up data and example.com addresses only. "
                     "Then make 'expect' match. See dexraflow/testing/fake_http.py for the format.",
            "exchanges": [], "expect": expect}, indent=2) + "\n")
    test_path.parent.mkdir(parents=True, exist_ok=True)
    test_path.write_text(t["test"])
    doc_path.parent.mkdir(parents=True, exist_ok=True)
    doc_path.write_text(t["doc"])
    env_path = root / ".env.example"
    existing = env_path.read_text() if env_path.exists() else ""
    env_path.write_text(existing.rstrip("\n") + f"\n\n# {name} ({kind} connector, experimental)\n" + "".join(f"{v}=\n" for v in t["env"]))
    out(f"Created a {kind} connector named '{name}' (status: experimental):")
    for p in (code_path, test_path, fixtures, doc_path, env_path):
        out(f"  {p.relative_to(root)}{'/' if p.is_dir() else ''}")
    out("\nNext:")
    out("  1. Read the vendor's current official API documentation.")
    out(f"  2. Implement the read methods in {code_path.relative_to(root)} and fill in the fixtures.")
    out(f"  3. Run: dexraflow connector check {name}")
    out("  4. Implement writes last, behind the write guard. Test them on a sandbox account only." if kind == "crm"
        else "  4. Try it on a sandbox or test account, never on production.")
    return 0


# ---------------------------------------------------------------- check
class _Collector:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []
        self.labels: dict[str, str] = {}

    def pytest_itemcollected(self, item) -> None:      # noqa: ANN001
        doc = (getattr(item, "function", None).__doc__ or item.name).strip().splitlines()[0]
        extra = f" [{item.callspec.id}]" if getattr(item, "callspec", None) else ""
        self.labels[item.nodeid] = doc + extra

    def pytest_runtest_logreport(self, report) -> None:   # noqa: ANN001
        label = self.labels.get(report.nodeid, report.nodeid)
        if report.failed:
            crash = getattr(report.longrepr, "reprcrash", None)
            reason = (crash.message if crash else str(report.longrepr)).strip().splitlines()[0][:220]
            self.rows.append(("FAIL", label, reason))
        elif report.when == "call" and report.passed:
            self.rows.append(("PASS", label, ""))


def cmd_check(name: str, root: Path | None = None, out: Out = print) -> int:
    root = root or find_repo()
    test_path = root / "tests" / "connectors" / f"test_{name}_contract.py"
    if not test_path.exists():
        raise KitError(f"No contract tests for '{name}' ({test_path.relative_to(root)} is missing). "
                       f"Create the connector with: dexraflow connector new {name} --type crm|source|notifier")
    try:
        import pytest
    except ImportError as e:
        raise KitError('pytest is needed for this. Install it with: pip install -e ".[dev]"') from e
    collector = _Collector()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        code = pytest.main([str(test_path), "-q", "-p", "no:cacheprovider", "--rootdir", str(root)], plugins=[collector])
    for status, label, reason in collector.rows:
        out(f"{status}  {label}" + (f"\n      {reason}" if reason else ""))
    passed, failed = sum(1 for r in collector.rows if r[0] == "PASS"), sum(1 for r in collector.rows if r[0] == "FAIL")
    if not collector.rows:
        out(f"No tests ran for '{name}'. The test file could not be loaded: run pytest {test_path.relative_to(root)} to see why.")
        return 1
    out(f"\n{name}: {passed} passed, {failed} failed." + ("" if failed or code else " The contract is kept against the fixtures."))
    if not failed and not code:
        out("This does not prove it works against the real service. Try it on a sandbox account before trusting it.")
    return 0 if not failed and code == 0 else 1
