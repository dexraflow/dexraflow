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
| `dexraflow/audit.py`, `audit_report.py` | The read-only look-back audit and its outputs. |
| `dexraflow/cli.py`, `demo.py` | The `dexraflow` command and the built-in demo. |
| `dexraflow/doctor.py` | The setup check, also run at the start of `dexraflow run` and `dexraflow check`. |
| `dexraflow/health.py`, `monitoring.py` | Run outcomes and monitoring health; `check`, `report`, `status` and `monitor`. |
| `dexraflow/connect.py` | `dexraflow connect hubspot` and `dexraflow init`: the guided setup. |
| `dexraflow/errors.py`, `logs.py`, `bugreport.py` | Error codes and masking, the local log file, and `report-bug`. |
| `dexraflow/http.py`, `lock.py` | Timeouts and retries for outside calls, and the run lock. |
| `dexraflow/rules_check.py` | Checks `rules.yaml` and names the line and field of a mistake. |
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

## Describe a failure mode

You do not need to write code to help. Dexraflow grows from a catalogue of the ways GTM
systems fail silently: [FAILURE_MODES.md](FAILURE_MODES.md).

1. Read the catalogue first; your case may be a variant of an existing entry.
2. Open an issue with the **GTM failure mode** template. Describe what should happen, what
   happens instead, why nobody notices, and how it could be detected.
3. Use made-up data only. Do not share real company figures; describe the impact in words.

A maintainer gives it the next free ID (GTM-011 and on) and adds it with status
**Proposed**. The status changes only when the code and tests justify it:

| Status | When |
|---|---|
| Proposed | Described; Dexraflow does not detect it. |
| Reproduced but not yet supported | A reproduction exists (a test, fixture or script), but no check detects it. |
| Experimental | A check detects it and has tests, but it is not confirmed on a real account or not run by a command. |
| Supported | A check run by `dexraflow run` or `dexraflow audit` detects it, with tests. |

A pull request that adds or changes a check updates the matching entry in FAILURE_MODES.md,
including its related tests and source files.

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
- An error a user can see has a code from `dexraflow/errors.py`, with a cause and a next
  step, and an entry in `TROUBLESHOOTING.md`. A test fails if a code has no entry.
- Never print or log a secret. Pass text through `errors.mask()` when in doubt, and do not
  put lead or contact data in a log line.
- Every outside call goes through `dexraflow/http.py`, so it has a timeout and retries.
- No secrets, real email addresses or account ids in code, tests, fixtures or docs. Sample
  people have obviously made-up names and `example.com` addresses.
- No real customer or CRM data in issues, tests or screenshots: no lead names, emails, phone
  numbers, record ids or portal ids. Reproduce a problem with `dexraflow demo` or made-up
  data, and paste `dexraflow report-bug` output, which holds none of these.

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

## Brand files and images

- The brand files (tokens, logos, patterns and fonts) live in `docs/brand/`; the rules are in [docs/brand.md](docs/brand.md).
- The README images are built from HTML in `docs/assets/src/`, using only those files; never edit the PNGs by hand.
- Rebuild them with `pip install playwright`, `python -m playwright install chromium`, then `python scripts/build-brand-assets.py`.
- A terminal recording of `dexraflow demo --short` can be made with `scripts/record-demo.sh` (needs [asciinema](https://asciinema.org) and [agg](https://github.com/asciinema/agg)), or any screen recorder converted with ffmpeg. The README's `docs/assets/demo.gif` is such a recording; replace it when the demo's output changes. Commit only a real recording of the current demo, never an edited one.
- The social preview is `docs/assets/social-preview.png`; upload it in the repository's Settings, General, Social preview.

## Open a pull request

Changes go through pull requests, not direct pushes to `main`. Nobody pushes to `main`
directly, and force-pushes to `main` are not allowed.

1. Open an issue first for anything larger than a small fix, so we can agree on the approach.
2. Create a branch from `main`, named as above. Without write access to the repository, fork
   it on GitHub first, clone your fork, and add this repository as `upstream`:

   ```bash
   git clone https://github.com/<you>/dexraflow.git
   cd dexraflow
   git remote add upstream https://github.com/dexraflow/dexraflow.git
   git fetch upstream && git switch -c fix/<short-name> upstream/main
   ```

   Push the branch to your fork, then open the pull request against `main` here.
3. Make your change, with tests.
4. Run `pytest`, `dexraflow demo` and `dexraflow doctor`. CI runs all three on Linux: Python
   3.12 while a pull request is a draft, and 3.10 to 3.13 once it is ready for review and on
   main. Every pull request runs the full suite; a push to main that changes only
   documentation or images runs only the tests that read those files. For
   a change to paths, terminals or encodings, run the CI workflow by hand ("Run workflow")
   with "Also run on macOS and Windows" ticked.
5. Add a `CHANGELOG.md` entry under "Unreleased".
6. Push and open a pull request. Fill in the template: what changed, why, how it was tested.

Every pull request needs passing tests and a changelog entry before it is merged.

## How pull requests are reviewed

The maintainer reviews every pull request before it is merged (`.github/CODEOWNERS`). The
review looks at, in order:

1. **Safety.** Defaults stay off, writes stay behind the write guard, and no lead or contact
   data reaches a model, a log or a message.
2. **Tests.** New behaviour has tests that run offline; CI is green.
3. **Accuracy.** The README, FAILURE_MODES.md and the docs say only what the code does.
4. **Scope.** One logical change, no unrelated refactoring, no new dependency without a
   reason.
5. **Commits.** Conventional Commits, summary 72 characters or fewer.

Small fixes may be merged as they are. Larger changes usually get comments first, so open an
issue before starting one.

A pull request that touches a write path, the write guard, or anything that handles lead
data needs extra care: the code that writes to a CRM, `ALLOWED_WRITE_PORTALS` and
`write()` in each connector, undo, the engine, `ask.py` and what goes to a model, logs,
masking, the audit and its reports. Say so in the description, keep every default off, and
add tests that show the guard still refuses a write, that undo still works, and that no
lead or contact data reaches a model, a log line or a message where it should not.
