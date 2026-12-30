# Architecture

How Dexraflow is built today, and where new connectors and checks plug in. Planned parts are
in their own section at the end and are marked as planned.

## In one paragraph

Dexraflow is a Python command-line tool that runs on your machine or server. Each run reads
recent demo requests from **lead sources** (HubSpot forms, an inbound webhook), follows each
one into the **CRM** (HubSpot), and asks every **check** whether the request is stuck: no
contact, no owner, no logged reply, or no reply long after. For each stuck request the
**engine** follows the mode set in `rules.yaml` (`off`, `suggest` or `auto`), records the
action in local **storage** (SQLite) and tells people through a **notifier** (Slack or the
terminal). Every write goes through the CRM connector's write guard. There is no server
component and no hosted service.

## Current architecture

```mermaid
flowchart LR
    subgraph Sources["Lead sources (read only)"]
        HF["HubSpot forms<br/>sources/hubspot_forms.py"]
        WH["Inbound webhook<br/>webhook.py + sources/webhook.py"]
        GW["Generic webhook (experimental)<br/>sources/generic_webhook.py"]
        CA["Calendly (experimental)<br/>sources/calendly.py"]
    end

    subgraph Core["Dexraflow (your machine)"]
        CLI["CLI<br/>cli.py"]
        RULES["rules.yaml<br/>rulesfile.py, rules_schema.py"]
        ENG["Engine<br/>engine.py"]
        CHK["Checks<br/>checks/*.py"]
        ST[("Storage<br/>storage/sqlite.py")]
    end

    subgraph CRM["CRM"]
        HS["HubSpot<br/>crm/hubspot.py"]
        SF["Salesforce<br/>crm/salesforce.py"]
        PD["Pipedrive (experimental, reads only)<br/>crm/pipedrive.py"]
        GUARD{{"Write guard<br/>ALLOWED_WRITE_PORTALS"}}
    end

    subgraph Notify["Notifiers"]
        SL["Slack<br/>notify/slack.py"]
        EM["Email (experimental)<br/>notify/email.py"]
        CO["Terminal<br/>notify/console.py"]
    end

    CLI --> ENG
    RULES --> ENG
    HF --> ENG
    CA --> ENG
    WH --> ST
    GW --> ST
    ENG --> CHK
    CHK -- "reads" --> HS
    CHK -- "writes, when a rule is on" --> GUARD --> HS
    ENG <--> ST
    ENG --> SL
    ENG --> EM
    ENG --> CO
```

### Components

| Part | Where | What it does |
|---|---|---|
| CLI | [`dexraflow/cli.py`](../dexraflow/cli.py), [`commands.py`](../dexraflow/commands.py) | Every `dexraflow` command; `commands.py` is the single list the help, the README table and the `/` palette are built from. |
| Engine | [`dexraflow/engine.py`](../dexraflow/engine.py) | Follows each request, asks each check, applies the mode, logs, notifies, undoes. Knows no specific check, CRM or source. |
| Checks | [`dexraflow/checks/`](../dexraflow/checks/) | One file per failure: `form_no_contact`, `no_owner`, `no_reply_remind`, `no_reply_escalate`. Each is a `Check` subclass ([`base.py`](../dexraflow/checks/base.py)) found automatically. |
| CRM connectors | [`dexraflow/crm/`](../dexraflow/crm/) | `CRM` interface ([`base.py`](../dexraflow/crm/base.py)); HubSpot ([`hubspot.py`](../dexraflow/crm/hubspot.py)); an in-memory CRM for tests and the demo ([`memory.py`](../dexraflow/crm/memory.py)). |
| Lead sources | [`dexraflow/sources/`](../dexraflow/sources/) | `LeadSource` interface ([`base.py`](../dexraflow/sources/base.py)), read only. HubSpot forms, the inbound webhook, the experimental generic webhook and Calendly sources, and an in-memory source. |
| Notifiers | [`dexraflow/notify/`](../dexraflow/notify/) | `Notifier` interface; Slack, the terminal and the experimental email notifier. |
| Storage | [`dexraflow/storage/`](../dexraflow/storage/) | `Storage` interface; SQLite in one local file. Holds followed requests, the action log and queued messages. |
| Rules | [`rulesfile.py`](../dexraflow/rulesfile.py), [`rules_schema.py`](../dexraflow/rules_schema.py), [`default_rules.yaml`](../dexraflow/default_rules.yaml) | Waiting times, modes, owners. Every action is `off` by default. |
| Monitoring | [`health.py`](../dexraflow/health.py), [`monitoring.py`](../dexraflow/monitoring.py) | `check`, `report`, `status` and `monitor`. Classifies each run as healthy, findings, partial, insufficient or failed, stores runs and findings in storage, announces new findings once, and reports its own health. See [monitoring.md](monitoring.md). |
| Guided setup | [`connect.py`](../dexraflow/connect.py) | `connect hubspot` and `init`: scopes explained, key saved and checked, demo forms picked. Never turns writes on. |
| Audit | [`audit.py`](../dexraflow/audit.py), [`audit_report.py`](../dexraflow/audit_report.py) | Read-only look back over past requests. Opens the CRM read-only: it has no write methods. |
| Promises | [`promises.py`](../dexraflow/promises.py), [`promise_checks.py`](../dexraflow/promise_checks.py) | A model of what each tool promises, and generic checks for it. [`promise_run.py`](../dexraflow/promise_run.py) runs them during `dexraflow run` ([#36](https://github.com/dexraflow/dexraflow/issues/36)). |
| Recovery (experimental) | [`recovery/`](../dexraflow/recovery/) | Repairs the HubSpot side of an n8n workflow that stopped half-way, after an approval. Separate from checks, rules and promises, with its own tables in the same SQLite file. See [recovery/design.md](recovery/design.md). |
| Connector kit | [`connector_kit.py`](../dexraflow/connector_kit.py), [`testing/contracts.py`](../dexraflow/testing/contracts.py) | `dexraflow connector new/check/list`, and the contract tests every connector passes. |

### One run, step by step

1. `dexraflow run` loads `.env` and `rules.yaml`, takes a lock so two runs never overlap,
   and opens storage.
2. Each lead source returns submissions in the look-back window. Webhook leads are already
   in storage.
3. The engine looks each request up in the CRM: contact, owner, first logged reply.
4. Each check, in `order`, says whether the request is due and why (`due`), and what would
   fix it (`plan`).
5. The engine follows the mode for that action:
   - `off`: report only; nothing is written and nothing is logged;
   - `suggest`: log the action, tell people, and wait for `dexraflow apply <id>`;
   - `auto`: check the record again, apply through the CRM connector, log, tell people.
6. Every action is one row in the action log, at most one per request and check, so nothing
   is done twice. An action is marked `applying` before the CRM is touched.
7. If a connector or the network fails, that request is skipped and reported, and the run
   goes on.

`dexraflow run --dry-run` does steps 1 to 4 and reports; it writes, logs and sends nothing.

### Safety boundaries

- **Writes are off by default.** Every action starts `off` in `rules.yaml`.
- **The write guard.** The HubSpot connector refuses every write unless the account id is in
  `ALLOWED_WRITE_PORTALS`, and also when the token belongs to another account
  ([`crm/hubspot.py`](../dexraflow/crm/hubspot.py)). The connector kit generates the same
  guard for new connectors.
- **Read-only commands.** `audit`, `doctor`, `scorecard`, `owners` (without `pick`),
  `suggest` and `run --dry-run` do not write to the CRM. The audit opens the CRM through a
  wrapper that refuses every write (`tests/test_audit.py`).
- **Recovery writes only approved plans.** `recovery apply` is its one command that can write, through
  the same guard. The others open HubSpot read-only (`tests/test_recovery_engine.py`).
- **Narrow writes.** Dexraflow can create a contact, set an owner and create a task. An approved
  recovery can also set the contact properties its policy names, add a lead to a lemlist campaign (which can
  start emails) and send one Slack message. It does not delete CRM records,
  except for a HubSpot reminder task that Dexraflow created itself, when you request undo before
  anyone has started the task. It never edits workflows, properties or settings.
- **AI is optional.** Only `dexraflow ask` sends anything to a model: the rules and totals,
  never lead or contact data ([`ask.py`](../dexraflow/ask.py), `tests/test_ask.py`).

See [SECURITY.md](../SECURITY.md) for reporting and the threat model.

## Adding a check

A check is one file in `dexraflow/checks/`, with a `Check` subclass:

```python
from dexraflow.checks import Check

class StaleLead(Check):
    name = "stale_lead"       # unique
    action = "flag_stale"     # the key under actions: in rules.yaml
    order = 50                # after the four built-in checks

    def due(self, lead, rules, now): ...          # None, or the reason it is stuck
    def plan(self, ctx, lead): ...                # (before, after, problem or None)
    def apply(self, ctx, row): ...                # do it, through ctx.crm
    def wording(self, row, lead_link, ctx): ...   # plain words for the log and messages
```

The engine adds modes, the action log, idempotency, messages and undo. A runnable version is
[`examples/custom-check/`](../examples/custom-check/). Add tests to `tests/test_checks.py`;
`test_a_new_check_needs_no_change_to_the_engine_or_other_checks` is a model. Add the failure
it catches to [FAILURE_MODES.md](../FAILURE_MODES.md).

## Adding a connector

```bash
dexraflow connector new acme --type source     # or crm, or notifier
dexraflow connector check acme
```

The scaffold creates the connector, made-up HTTP fixtures, a contract test and a docs page.
Implement reads first, then writes (if any) behind the generated write guard. A new
connector is `experimental` until someone confirms it on a sandbox account. The full guide is
[CONNECTORS.md](../CONNECTORS.md); a walk-through is
[`examples/connector-development/`](../examples/connector-development/).

## Tests

`pytest` runs the whole suite offline. The CRM, sources and notifiers are replaced by the
in-memory versions or by recorded, made-up HTTP exchanges
([`testing/fake_http.py`](../dexraflow/testing/fake_http.py)), and a mail server by the same kind of
exchanges ([`testing/fake_smtp.py`](../dexraflow/testing/fake_smtp.py)). No test calls HubSpot, Slack or
an AI model. CI runs the suite on Linux with Python 3.10, 3.11, 3.12 and 3.13.

## Planned, not built

These are directions, not commitments. See [ROADMAP.md](../ROADMAP.md).

- **Promise checks in `check` and `monitor`**, after `run` (#36), and for connectors that
  can list both sides of other promises, so failures such as a stopped enrichment (GTM-007)
  can be detected.
- **CRM connectors**, starting with Salesforce (#37) through the same `CRM` interface. Salesforce is experimental (`DEXRAFLOW_CRM=salesforce`): it reads Leads or Contacts, owners and logged replies; writes behind the write guard. Declares `contact_to_owner` and `owner_to_reply` promises but has no `DELETE_TASK` capability.
- **Routing by territory or segment** (#38), as a design discussion first.
- **Postgres storage**, behind the same `Storage` interface.
- **More notifiers** (Microsoft Teams, email).
