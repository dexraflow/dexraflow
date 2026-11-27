# Connectors

A connector is one file that lets Dexraflow talk to one tool. This page explains the three
types, how to build one with a coding agent or by hand, how to try it safely, and how to
contribute it back.

> **A connector you generate is yours to test.** The contract tests run against fixtures,
> not against the real service. Passing them shows the connector keeps Dexraflow's rules
> (paging, retries, no leaked credentials, writes refused unless switched on). It does not
> prove the connector is correct against the real service. Try it on a sandbox account
> before you trust it, and never try writes on production first.

## The three types

| Type | What it does | Interface | Reference example |
|---|---|---|---|
| `crm` | Reads contacts, owners and logged replies. Optionally creates a contact, assigns an owner, creates a task. | `dexraflow/crm/base.py` | `dexraflow/crm/hubspot.py` |
| `source` | Reads form submissions from a form tool or a webhook collector. Never writes. | `dexraflow/sources/base.py` | `dexraflow/sources/hubspot_forms.py` |
| `notifier` | Sends a message to a person or a channel. | `dexraflow/notify/base.py` | `dexraflow/notify/slack.py` |

Each method's docstring states its input, its output, the errors it raises, and whether it
writes.

### Capabilities

A connector declares what it can do, and the engine skips what it cannot.

```python
class AcmeCRM(CRM):
    name = "acme"
    status = "experimental"
    capabilities = frozenset({READ_CONTACTS, READ_OWNERS, READ_REPLIES})   # no writes yet
```

With that declaration, `dexraflow run` still follows every lead, and says:

```text
skipped the check no_owner (assign owner): the acme connector cannot assign owners
```

The names are in `dexraflow/capabilities.py`: `read_contacts`, `read_owners`,
`read_replies`, `create_contact`, `assign_owner`, `create_task`, `read_submissions`,
`send_message`, `rich_messages`, `choose_recipient`.

### Status

`dexraflow connector list` shows every connector with a status.

| Status | Meaning |
|---|---|
| `official` | Maintained in this repository. |
| `community` | Contributed, reviewed, and confirmed by its author on a real sandbox run. |
| `experimental` | Passes the contract tests. Not confirmed against the real service. Every new connector starts here. |

## The ten-minute path, with a coding agent

1. Clone the repository and install it.

   ```bash
   git clone https://github.com/dexraflow/dexraflow.git && cd dexraflow && python -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"
   ```

2. Open your coding agent in the folder. It reads [AGENTS.md](AGENTS.md) by itself
   (Claude Code reads `CLAUDE.md`, which points there).
3. Paste the prompt from [prompts/add-connector.md](prompts/add-connector.md), with the
   tool name and the type filled in.
4. Create a sandbox or developer account with the vendor when the agent asks. Put its
   credentials in `.env` yourself. Do not paste them into the chat.
5. Read what the agent wrote, then run the check yourself.

   ```bash
   dexraflow connector check <name>
   ```

Ten minutes gets you a connector that passes the contract. Checking it against the real
service, below, is the part that is yours.

## The manual path

1. Scaffold it.

   ```bash
   dexraflow connector new acme --type crm
   ```

   This creates the connector file with every method stubbed, a fixtures folder, a test
   file wired to the contract suite, an entry in `.env.example`, and
   `docs/connectors/acme.md`.

2. Read the vendor's current API documentation. Note the auth method, the paging scheme,
   the rate limit answer, and the narrowest permissions.
3. Implement the read methods. Return Dexraflow's own shapes, documented in the interface
   file: timezone-aware datetimes, lower-case emails.
4. Fill in each fixture in `tests/connectors/fixtures/acme/`. A fixture is the list of
   requests the connector should make and the answers it gets, written from the API
   reference with made-up data, plus what the connector should return. The format is at
   the top of `dexraflow/testing/fake_http.py`.
5. Run the check until every line says PASS.

   ```bash
   dexraflow connector check acme
   ```

6. For a CRM, implement the writes last, through `_write`, and add each capability as its
   method starts working. The contract then also checks that each write is refused, with
   no request made, when writes are off.

### What the contract tests cover

Paging, rate limits and retries, wrong or expired credentials (and that the credential
never appears in an error or a log line), empty results, missing fields, time zones, and
that every write is refused unless writes are switched on. No test makes a live call.

## Run it on a sandbox

1. Create a sandbox or developer account with the vendor. Never start with production.
2. Put the sandbox credentials in `.env`. Leave `ALLOWED_WRITE_PORTALS` empty.
3. Select the connector: `DEXRAFLOW_CRM=<name>` for a CRM, `sources: [<name>]` in
   `rules.yaml` for a source, `DEXRAFLOW_NOTIFIER=<name>` for a notifier.
4. Report only. Nothing is changed.

   ```bash
   dexraflow run --dry-run
   ```

   Compare the report with what you see in the tool itself: the same leads, owners, times.
5. To try writes, add the sandbox account id to `ALLOWED_WRITE_PORTALS`, switch one rule to
   `suggest` in `rules.yaml`, run, and approve one action with `dexraflow apply <id>`.
   Check the result in the tool.

## Contribute it back

1. Fill in `docs/connectors/<name>.md`: permissions, settings, the documentation you used,
   and the date and account type of your sandbox run.
2. Keep `status = "experimental"` unless you did a real sandbox run. If you did, say so in
   the pull request and set `status = "community"`.
3. Run `pytest` and `dexraflow connector check <name>`.
4. Open a pull request as described in [CONTRIBUTING.md](CONTRIBUTING.md). Include the
   output of the check. Fixtures must hold made-up data only: no real names, addresses,
   account ids or keys.
