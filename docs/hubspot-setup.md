# Connecting HubSpot

`dexraflow connect hubspot` walks through this in the terminal. This page says the same, for
reading first or for setting it up without a terminal.

## 1. Create a key

In HubSpot, create a private app or a service key (HubSpot settings, Integrations; HubSpot's
own documentation has the current steps). Give it these scopes:

| Scope | Needed? | Why | What Dexraflow reads with it |
|---|---|---|---|
| `crm.objects.contacts.read` | Yes | Find the contact for each request, its owner, and logged calls and meetings. | Contacts' email, name, create date and owner; the dates of logged calls and meetings. |
| `crm.objects.owners.read` | Recommended | Show reps by name and pass over deactivated ones. | Owners' names, ids and whether they are active (never their emails). |
| `forms` | Recommended | Read your demo form fills, and list forms so you can pick them. | Form names; the fields and time of each submission to the forms you pick. |
| `sales-email-read` | Optional | Count a logged email as a reply. Without it, an email reply looks like no reply. | The dates of emails logged on a contact. |
| `crm.objects.deals.read` | Optional | Show which lost requests later became a deal, in `dexraflow audit`. | Deals linked to those contacts: stage and dates. |
| `crm.objects.contacts.write` | No, not for detection | Only when you later let Dexraflow create contacts, assign owners or create tasks. | Nothing; it allows those writes. |

Detection needs read scopes only. Without `forms`, form fills cannot be read; send your demo
requests to the inbound webhook instead (`python -m dexraflow.webhook`, see
[connectors/webhook.md](connectors/webhook.md)).

## 2. Give Dexraflow the key

Either run `dexraflow connect hubspot` (the key is typed hidden and saved for you), or put two
lines in `.env` in the folder you run Dexraflow from, or set them in the environment:

```text
HUBSPOT_ACCESS_TOKEN=<your key>
HUBSPOT_PORTAL_ID=<your account id, digits only>
```

## 3. Say which forms are demo requests

Dexraflow follows requests from the forms you name, not every contact. `dexraflow connect
hubspot` lists your forms and writes the ones you pick. By hand, in `rules.yaml`:

```yaml
hubspot_form_ids: [00000000-0000-0000-0000-000000000000]   # the id from the form's address in HubSpot
```

Without any form (and without the webhook), a check has nothing to look at and says so: its
outcome is "insufficient", never "healthy".

## 4. Check it

```bash
dexraflow doctor    # the key, its scopes, the rules file, Slack and storage; read-only
dexraflow check     # the first reliability check; read-only
```

## Where things are kept

| What | Where |
|---|---|
| The key | `.env` in that folder, readable by your user only (created by `connect`), or your environment. Never printed or logged; masked in errors. |
| Results, findings, the action log | `dexraflow.db` in that folder (`DEXRAFLOW_DB` changes it). |
| Rules | `rules.yaml` in that folder (`DEXRAFLOW_RULES` changes it). |
| The log | `dexraflow.log` (`DEXRAFLOW_LOG=off` for none). Keys and tokens are masked in it. |

Nothing is sent anywhere except to HubSpot, your Slack webhook if you set one, your heartbeat
URL if you set one, your n8n if you use `dexraflow recovery` (and lemlist or Slack if its policy names them), and the AI provider only if you use
`dexraflow ask`. There is no telemetry.

## What it checks

| ID | Check | Stuck when (default) |
|---|---|---|
| GTM-001 | `form_no_contact` | a form fill has no contact after 15 minutes |
| GTM-002 | `no_owner` | the contact has no owner after 30 minutes |
| GTM-003 | `no_reply_remind` | no logged reply after 60 minutes |
| GTM-004 | `no_reply_escalate` | still no logged reply after 120 minutes |

"No logged reply" means no email, call or meeting is recorded on the contact. A reply made
outside HubSpot and never logged looks the same: Dexraflow sees missing records, not what
happened in the real world. Form fills HubSpot filed as spam are not returned by its API, so
they are not seen. See [FAILURE_MODES.md](../FAILURE_MODES.md) and
[known-limitations.md](known-limitations.md).

## Slack is optional

Without `SLACK_WEBHOOK_URL`, messages are printed in the terminal, and every command works.
Add it later in `.env` and run `dexraflow doctor --send-test` to post one test message.
