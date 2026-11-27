# Contributing to Dexraflow

Thank you for helping. This page covers how to set up, how the code is laid out, how to add
a connector, a form source or a check, and how changes are reviewed.

By taking part you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).

## Set up and run the tests

```bash
git clone https://github.com/dexraflow/dexraflow.git
cd dexraflow
python -m venv .venv && source .venv/bin/activate
pip install -e ".[ai,dev]"
pytest
dexraflow demo
```

The tests use an in-memory CRM, a temporary SQLite file and a fake AI provider. They make no
network calls, and neither may yours.

## How the code is laid out

| Folder or file | What it holds |
|---|---|
| `dexraflow/checks/` | One file per check. Found automatically. |
| `dexraflow/crm/` | One file per CRM connector, behind the `CRM` interface. |
| `dexraflow/sources/` | One file per lead source, behind the `LeadSource` interface. |
| `dexraflow/notify/` | Notifiers (Slack, terminal), behind the `Notifier` interface. |
| `dexraflow/storage/` | The action log and lead history, behind the `Storage` interface. |
| `dexraflow/engine.py` | Runs the checks, applies the mode, logs, notifies, undoes. Knows no specific check or CRM. |
| `dexraflow/rules_schema.py`, `rulesfile.py` | Which rule fields may change, and safe edits of `rules.yaml` with undo. |
| `dexraflow/suggest.py`, `ask.py`, `providers.py` | Suggest (no AI) and ask (AI behind a provider interface). |
| `dexraflow/cli.py`, `demo.py` | The `dexraflow` command and the built-in demo. |
| `dexraflow/capabilities.py` | What a connector can declare it supports, and its status. |
| `dexraflow/connector_kit.py`, `dexraflow/testing/` | The connector kit: scaffold, check, list, the fake HTTP layer and the contract suites. |
| `tests/connectors/` | Each connector's contract test file and fixtures. |

## Add a check

Add one file in `dexraflow/checks/` with a `Check` subclass. You do not edit the engine or
any other check.

```python
from .base import Check

class StaleLead(Check):
    name, action, order = "stale_lead", "flag_stale", 50
    meaning = "A lead with no reply after a day: flag it."

    def due(self, lead, rules, now): ...       # the reason this lead is stuck, or None
    def plan(self, ctx, lead): ...             # (before, after, problem)
    def apply(self, ctx, row): ...             # do it, through the CRM connector
    def wording(self, row, lead_link, ctx): ...  # (title, sentence) in plain words
```

The new action appears under `actions:` in `rules.yaml` and starts `off`. Add a test in
`tests/test_checks.py`. The base class documents each method.

## Add a connector (CRM, lead source or notifier)

Use the connector kit. [CONNECTORS.md](CONNECTORS.md) is the guide, and
[AGENTS.md](AGENTS.md) holds the instructions if a coding agent is doing the work.

```bash
dexraflow connector new <name> --type crm|source|notifier
dexraflow connector check <name>
dexraflow connector list
```

`new` creates the connector file, its fixtures, a test file wired to the contract suite, an
`.env.example` entry and a docs page. `check` runs the contract tests and prints a pass or
fail list.

Rules for every connector:

- **It passes its contract suite** in `dexraflow/testing/contracts.py`, unchanged.
- **Every write goes through a write guard** that refuses unless the account id is in
  `ALLOWED_WRITE_PORTALS`. See `HubSpotCRM.write` in `hubspot.py`.
- **A missing permission raises `MissingScope`** with the name of the permission, so the
  action is logged as blocked instead of crashing.
- **It declares its capabilities and its status.** A new connector is `experimental` until
  its author confirms a real run on a sandbox account.
- **Its docs page lists the permissions it needs**, the narrowest the vendor offers.

## Rules that are never broken

- No lead or contact data reaches an AI model. If you touch `ask.py`, keep
  `test_no_lead_or_contact_data_reaches_the_model` passing and extend it.
- Model output is validated against the rules schema and never executed.
- Every default is off. A new action must do nothing until the user turns it on.
- No telemetry or tracking of any kind.
- No secrets, real email addresses or account ids in code, tests, fixtures or docs. Sample
  people have obviously made-up names and `example.com` addresses.

## Commit messages

We follow [Conventional Commits](https://www.conventionalcommits.org/): `type(scope): short summary`.

- **Types:** `feat`, `fix`, `docs`, `test`, `refactor`, `chore`, `ci`, `build`, `perf`.
- **Summary line:** imperative mood ("add", not "added"), lower case, no full stop, 72
  characters or fewer.
- **Body:** add one when the reason is not obvious. Say what changed and why, wrapped at 72
  characters. Reference issues as `Refs #12` or `Closes #12`.
- **Breaking changes:** put `!` after the type and a `BREAKING CHANGE:` line in the body.

Examples:

```text
feat(webhook): accept inbound leads over HTTP
fix(hubspot): handle contacts with no owner
docs(readme): add quickstart
feat(rules)!: rename grace_minutes to grace_minutes_no_owner

BREAKING CHANGE: rules.yaml files must use the new key.
```

One logical change per commit. Do not mix a feature, a refactor and formatting in one
commit. Tests go in the same commit as the code they test. Never commit generated files,
local databases, `.env` files or editor settings.

CI fails a pull request whose commit messages do not follow this. Check yours before you push:

```bash
scripts/check-commits.sh origin/main..HEAD
```

## Branches and versions

- Branch names: `feat/<short-name>`, `fix/<short-name>`, `docs/<short-name>`.
- Versions follow [Semantic Versioning](https://semver.org/). Releases are tagged `vX.Y.Z`.
- `CHANGELOG.md` follows [Keep a Changelog](https://keepachangelog.com/). Add your entry
  under "Unreleased", in the Added, Changed, Fixed or Removed section.

## Open a pull request

Changes go through pull requests, not direct pushes to `main`.

1. Open an issue first for anything larger than a small fix, so we can agree on the approach.
2. Create a branch from `main`, named as above.
3. Make your change, with tests.
4. Run `pytest` and `dexraflow demo`.
5. Add a `CHANGELOG.md` entry under "Unreleased".
6. Push and open a pull request. Fill in the template: what changed, why, how it was tested.

Every pull request needs passing tests and a changelog entry before it is merged.
