# Roadmap

What is planned, roughly in order. Nothing here is a promise or a date.

| Item | Status |
|---|---|
| HubSpot connector | Done |
| Slack notifications | Done |
| Inbound webhook for any form tool | Done |
| Suggest: rule changes from your history, no AI | Done |
| Ask: change rules in plain words | Done |
| Connector kit: contracts, contract tests, scaffold and check commands | Done |
| Look-back audit: what was lost before Dexraflow was installed | Done |
| Recovery of half-finished n8n-to-HubSpot workflows, with approval ([docs](docs/recovery/README.md)) | Experimental: tested on a real n8n and on test accounts of HubSpot, lemlist and Slack, with made-up leads only |
| Salesforce connector ([#37](https://github.com/dexraflow/dexraflow/issues/37), help wanted) | Experimental |
| Say why a lead went missing (which sync or workflow failed) | Planned |
| Postgres storage | Planned |
| Routing by a CRM property (segments such as company size, [#38](https://github.com/dexraflow/dexraflow/issues/38)) | Planned |
| Run promise checks in `dexraflow run` ([#36](https://github.com/dexraflow/dexraflow/issues/36)) | Done |
| Promise checks in `dexraflow check` and `monitor` | Planned |
| More notifiers (Microsoft Teams, email) | Planned |

## Connectors for other tools

You do not have to wait for us. The connector kit lets you, or your coding agent, build a
connector for your own tool and check it against the same contract tests HubSpot and Slack
pass. See [CONNECTORS.md](CONNECTORS.md). Connectors that have not been confirmed on a real
account are marked experimental.

## Good first issues

Each of these is small, self-contained, and has a clear place in the code. Comment on the
issue before you start, so two people do not do the same work.

1. **A Microsoft Teams notifier** ([#77](https://github.com/dexraflow/dexraflow/issues/77)). Start with `dexraflow connector new teams --type notifier`
   and follow [CONNECTORS.md](CONNECTORS.md).
2. **A Typeform lead source** ([#75](https://github.com/dexraflow/dexraflow/issues/75)). Start with `dexraflow connector new typeform --type source`
   and follow [CONNECTORS.md](CONNECTORS.md).
3. **`dexraflow scorecard --html`** ([#83](https://github.com/dexraflow/dexraflow/issues/83)). Render the scorecard as one self-contained HTML page.
   The numbers already come from `scorecard.weekly()`.
4. **A "stale lead" check.** One new file in `dexraflow/checks/`: a lead with an owner and
   no logged reply after a day gets a note on the contact. There is a sketch in
   `tests/test_checks.py`.
5. **Per-form labels for HubSpot forms** ([#84](https://github.com/dexraflow/dexraflow/issues/84)). Show the form's real name as the source instead
   of "HubSpot form", by reading it once from the forms API.
6. **A `--since` option for `dexraflow run`** ([#85](https://github.com/dexraflow/dexraflow/issues/85)). Follow leads from a given date instead of
   `lookback_days`.
