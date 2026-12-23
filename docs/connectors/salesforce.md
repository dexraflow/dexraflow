# Salesforce connector (crm)

**Status: experimental.** It passes the contract tests against fixtures. It has not been
confirmed against the real service. Change the status only after a real run on a sandbox.

## What it does

It follows demo requests that arrive in Salesforce as Leads (or as Contacts, if your org
creates those instead): whether each one got a rep as its owner, and whether that rep logged
an email, a call or a meeting on it in time. With a rule switched on, it can move a lead
from a queue to a rep, create a missing lead, or create a reminder task.

## What it supports and what it does not

| Feature | Supported |
|---|---|
| Read leads (or contacts) created in the period | Yes |
| Read owners (active and deactivated users) | Yes |
| Treat a lead owned by a queue as having no owner | Yes |
| Read logged emails and calls (Tasks) and meetings (Events) as replies | Yes |
| Create a missing lead or contact | Yes, off by default |
| Move a lead to a rep (assign owner) | Yes, off by default |
| Create a reminder task | Yes, off by default |
| Undo an owner change | No: Salesforce never leaves the owner empty, so undo cannot put a lead back in its queue. Reassign it in Salesforce. |
| When the owner was assigned | No: Salesforce keeps this only in field history. The scorecard's time-to-owner is empty for Salesforce. |
| Read form submissions | No: use the inbound webhook (`docs/tally-webhook.md` shows the pattern) as the lead source. |
| Refresh an expired access token | No: give it a fresh token (see Settings). |
| Read deals for the look-back audit | No |

Replies it cannot see: emails captured only by Einstein Activity Capture (they are not Task
records), and replies made outside Salesforce and never logged there. Both look like no
reply. A mass email (Task subtype `ListEmail`) is not counted as a reply.

## What it promises

The same path as HubSpot, reusing the existing promise types.

| Part | `contact_to_owner` | `owner_to_reply` |
|---|---|---|
| What goes in | A Lead (or Contact) is created. Counted from `CreatedDate`; the id is the record id. | The record is owned by a user. |
| What should come out | Its `OwnerId` is a user, not a queue. | A Task with subtype Email or Call, or an Event, whose `WhoId` is the record, created after the request. |
| Window | 30 minutes (`grace_minutes_no_owner`) | 60 minutes (`reply_window_minutes`) |
| How each side is counted | SOQL on the Lead object; queues are ids starting with `00G`. | SOQL on Task and Event; the time is `CreatedDate`, when it was logged. |
| Fuzzy, with a minimum rate | No | No |
| What "not kept" looks like | A lead still in a queue after the window. | An owned lead with no logged email, call or meeting after the window. |
| What it cannot show | When the owner was assigned (field history only): an owned record counts as owned from when it was created. | Replies not logged as a Task or Event. |

The form fill that starts the path belongs to the lead source (`form_to_contact`).

Source: the Salesforce REST API Developer Guide (query, sObject rows, status codes) and the
Object Reference (Lead, Contact, Task, Event, Organization, User),
https://developer.salesforce.com/docs/atlas.en-us.api_rest.meta/api_rest/ and
https://developer.salesforce.com/docs/atlas.en-us.object_reference.meta/object_reference/.
**To do before review:** the author's tooling could not load these pages on 2026-12-04 (the
site refused automated reads). A person must read them and confirm the field names, the
`TaskSubtype` values and the error codes used here, and update this line with the date.

## Permissions it needs

Use a dedicated integration user with the narrowest profile your org offers (for example the
Salesforce Integration user license with an API-only profile), plus a permission set with:

| Use | Permission |
|---|---|
| Reading | API Enabled; Read on Lead (or Contact), Task and Event; read access to the User and Organization objects |
| Assign an owner (optional, off by default) | Edit on Lead (or Contact); Transfer Leads (or Transfer Record) |
| Create a lead or contact (optional, off by default) | Create on Lead (or Contact) |
| Create a reminder task (optional, off by default) | Edit Tasks |

Field-level security must let the user read `Email`, `FirstName`, `LastName`, `OwnerId` and
`CreatedDate` on the object, and `TaskSubtype` and `WhoId` on Task.

## Settings

| Variable | What it is |
|---|---|
| `SALESFORCE_ACCESS_TOKEN` | An OAuth access token for the integration user. Tokens expire with the session; for scheduled runs, fetch a fresh one before each run (for example with the OAuth client credentials flow of a connected app). |
| `SALESFORCE_INSTANCE_URL` | Your org's address, such as `https://yourcompany.my.salesforce.com` (a sandbox is `https://yourcompany--sandboxname.sandbox.my.salesforce.com`). |
| `SALESFORCE_ORG_ID` | Your org id (Setup, Company Information, Salesforce.com Organization ID). This is the id to list in `ALLOWED_WRITE_PORTALS`. |
| `SALESFORCE_OBJECT` | Optional: `Lead` (default) or `Contact`. |
| `SALESFORCE_API_VERSION` | Optional: the REST API version, default `62.0`. |
| `DEXRAFLOW_CRM` | Set to `salesforce`. |

## How it behaves when something fails

- Every call has a 30 second timeout, and goes through `dexraflow/http.py`.
- An HTTP 429 or a temporary failure is retried up to four times. A used-up daily API limit
  (`REQUEST_LIMIT_EXCEEDED`) is reported as a rate limit (DX401) and not retried.
- An expired or wrong token is reported as DX201. The token is never printed or logged.
- Before its first write, it checks that the token belongs to `SALESFORCE_ORG_ID`. A
  permission error on a write is reported with the permission to add.

## Try it on a sandbox, never on production

1. Create a Developer Edition org or a sandbox: https://developer.salesforce.com/signup
2. Put that org's settings in `.env`, with `DEXRAFLOW_CRM=salesforce`.
3. Run `dexraflow run --dry-run` and compare the report with the leads in Salesforce.
4. Only then switch a rule on in `rules.yaml`, with `ALLOWED_WRITE_PORTALS` set to the sandbox
   org id, and approve one action with `dexraflow apply <id>`.

## Checked

- [x] `dexraflow connector check salesforce` passes
- [ ] A real run on a sandbox account worked, on (date), by (who)
