# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- A connector kit. Three documented interfaces (CRM connector, lead source, notifier), a
  reusable contract test suite for each that runs on a fake HTTP layer, and the commands
  `dexraflow connector new`, `check` and `list`. See CONNECTORS.md.
- Connectors declare their capabilities and a status (official, community, experimental).
  The engine skips a check the CRM connector cannot support and says which one and why.
- AGENTS.md, CLAUDE.md and `prompts/add-connector.md` for building a connector with a
  coding agent.
- `generic_webhook`, an experimental lead source that reads submissions from any JSON
  endpoint. Built with the kit as its first use.
- `DEXRAFLOW_NOTIFIER` selects a notifier by name. Without it nothing changes: Slack when
  `SLACK_WEBHOOK_URL` is set, the terminal otherwise.

## [0.1.0] - 2026-11-27

### Added

- Four checks on every demo request, each in its own file: a form fill with no contact, a
  contact with no owner, no logged reply (reminder), and still no logged reply (escalation).
- Actions with three modes per rule: `off` (report only), `suggest` (wait for approval) and
  `auto`. Every write is off by default.
- An action log that never acts twice on the same lead for the same check, with undo for
  owner changes.
- `rules.yaml` with a rules schema, safe line-level edits, a change history and undo.
- SQLite storage behind a storage interface.
- A scorecard: requests received, time to owner, time to first reply, and what was caught.
- An inbound webhook that accepts leads from any form tool, guarded by a shared secret.
- `dexraflow suggest`: rule changes proposed from your history with plain code, no AI.
- `dexraflow ask`: rule changes in plain words through a model, validated against the
  schema and applied only after confirmation. The model never sees lead or contact data.
- HubSpot and Slack connectors behind interfaces, with a write guard on every CRM write.
- The `dexraflow` command: `demo`, `run`, `apply`, `undo`, `scorecard`, `suggest`, `ask`.
- `dexraflow demo`: the whole flow on built-in made-up data, with no accounts and no keys.

[Unreleased]: https://github.com/dexraflow/dexraflow/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/dexraflow/dexraflow/releases/tag/v0.1.0
