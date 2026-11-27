# Roadmap

What is planned, roughly in order. Nothing here is a promise or a date.

| Item | Status |
|---|---|
| HubSpot connector | Done |
| Slack notifications | Done |
| Inbound webhook for any form tool | Done |
| Suggest: rule changes from your history, no AI | Done |
| Ask: change rules in plain words | Done |
| **Salesforce connector** | **In progress** |
| Say why a lead went missing (which sync or workflow failed) | Planned |
| Postgres storage | Planned |
| Routing by a CRM property (segments such as company size) | Planned |
| More notifiers (Microsoft Teams, email) | Planned |

## Good first issues

Each of these is small, self-contained, and has a clear place in the code. Open an issue
to say you are taking one, so two people do not do the same work.

1. **A Microsoft Teams notifier.** One new file in `dexraflow/notify/` with a `Notifier`
   subclass that posts to a Teams incoming webhook. Follow `slack.py`.
2. **A Typeform lead source.** One new file in `dexraflow/sources/` that reads responses
   from the Typeform API and returns submissions. Follow `hubspot_forms.py`.
3. **`dexraflow scorecard --html`.** Render the scorecard as one self-contained HTML page.
   The numbers already come from `scorecard.weekly()`.
4. **A "stale lead" check.** One new file in `dexraflow/checks/`: a lead with an owner and
   no logged reply after a day gets a note on the contact. There is a sketch in
   `tests/test_checks.py`.
5. **Per-form labels for HubSpot forms.** Show the form's real name as the source instead
   of "HubSpot form", by reading it once from the forms API.
6. **A `--since` option for `dexraflow run`.** Follow leads from a given date instead of
   `lookback_days`.
