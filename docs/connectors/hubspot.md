# HubSpot connector (crm)

**Status: official.** Maintained in this repository.

## What it supports

| Feature | Supported | Needs the scope |
|---|---|---|
| Read contacts created in the period | Yes | `crm.objects.contacts.read` |
| Read owners (your reps' names) | Yes | `crm.objects.owners.read` |
| Read logged calls and meetings as replies | Yes | `crm.objects.contacts.read` |
| Read logged emails as replies | Yes | `sales-email-read` |
| Create a missing contact | Yes, off by default | `crm.objects.contacts.write` |
| Assign or change an owner | Yes, off by default | `crm.objects.contacts.write` |
| Create a reminder task | Yes, off by default | `crm.objects.contacts.write` |

## What it promises

See [docs/promises.md](../promises.md).

| Promise | What goes in | What should come out | Window | Fuzzy |
|---|---|---|---|---|
| `contact_to_owner` | A contact is created | It gets an owner | 30 minutes (`grace_minutes_no_owner`) | No |
| `owner_to_reply` | A contact gets an owner | A reply is logged on it | 60 minutes (`reply_window_minutes`) | No |

The form fill that starts the path is the HubSpot forms connector's promise, `form_to_contact`.

## What it does not support

- Replies made outside HubSpot and never logged there. They look like no reply.
- Form fills HubSpot filed as spam. HubSpot's API does not return them.
- A contact's additional email addresses in `dexraflow run` and `check`: they look a lead up by the
  primary address only. `dexraflow audit` looks at the additional ones too.
- Creating or changing workflows, properties or settings. It never touches them.
- Companies and tickets. Deals are only read, by `dexraflow audit`, to show which lost
  requests had a deal (needs the optional `crm.objects.deals.read` scope). Nothing checks or
  changes deals.
- Checking for an existing reminder task before creating one. After an interrupted run a
  task is therefore never created again without `dexraflow apply <id> --force`.

## Settings

| Variable | What it is |
|---|---|
| `HUBSPOT_ACCESS_TOKEN` | The key of your HubSpot app |
| `HUBSPOT_PORTAL_ID` | Your HubSpot account id |
| `ALLOWED_WRITE_PORTALS` | Account ids Dexraflow may change. Empty means none. |
| `HUBSPOT_APP_DOMAIN` | Optional, for record links. Default `app.hubspot.com`. |

## How it behaves when something fails

- Every call has a 30 second timeout.
- A rate limit or a temporary failure is retried up to four times, waiting as long as
  HubSpot's `Retry-After` header says, or 1, 2 and 4 seconds without one.
- A call that creates a record is repeated only when HubSpot clearly did not act on it.
- `dexraflow doctor` checks the key, the account it belongs to, and each scope the
  switched-on features need. HubSpot reports scopes for private app tokens; for other keys
  the scopes are not checked and a missing one shows up as a blocked action.
