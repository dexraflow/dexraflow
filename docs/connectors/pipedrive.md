# Pipedrive connector (crm)

**Status: experimental.** It passes the contract tests against fixtures. It has not been
confirmed against a real Pipedrive account. Change the status only after a real run.

## What it does

It follows demo requests that become a person in Pipedrive: whether each one got a rep as its
owner, and whether a rep logged a call, a meeting or an email in time. It only reads.

The requests themselves come from a lead source, such as the inbound webhook. The connector finds
the person by email address. A Pipedrive lead has no email address of its own: one that came from
a demo request is linked to its person.

## What it supports and what it does not

| Feature | Supported |
|---|---|
| Read persons created in the period | Yes. Pipedrive cannot filter by creation date, so it reads the newest first and stops at the start of the period. |
| Find a person by any of their email addresses | Yes. When several persons have the address, the oldest one is followed. |
| Read users (active and deactivated) | Yes |
| Treat a person owned by a chosen user as having no owner | Yes, with `PIPEDRIVE_UNASSIGNED_USER_IDS` |
| Read activities as replies | Yes: type `call`, `meeting` or `email`, marked as done. Your own activity types do not count. |
| Read synced emails as replies | Yes, those a rep sent and the token's user can see |
| When the owner was assigned | No: a person in Pipedrive does not say. The scorecard's time-to-owner is empty. |
| The owner of a lead or a deal | No: only the person's owner is read. |
| Create a contact, assign an owner, create a task | No. `dexraflow run` skips the checks that would need them and says so. A person without an owner still shows up in its Promises section and in the look-back audit. |
| Read deals for the look-back audit | No |
| Read form submissions | No: use the inbound webhook as the lead source. |

### A person always has an owner

Pipedrive gives every person an owner. For a person that a form tool created, that is often the
user whose API token the tool uses. Put the ids of such users in
`PIPEDRIVE_UNASSIGNED_USER_IDS`, and their persons count as having no owner until somebody takes
them over. Without this setting every person counts as owned, so `contact_to_owner` always reads as kept.

## What it promises

The same path as HubSpot, reusing the existing promise types. See [docs/promises.md](../promises.md).

| Part | `contact_to_owner` | `owner_to_reply` |
|---|---|---|
| What goes in | A person is created. Counted from `add_time`; the id is the person's id. | The person is owned by a user. |
| What should come out | Its `owner_id` is a user who is not listed in `PIPEDRIVE_UNASSIGNED_USER_IDS`. | A done activity of type `call`, `meeting` or `email` whose main participant is the person, or a sent email, after the request. |
| Window | 30 minutes (`grace_minutes_no_owner`) | 60 minutes (`reply_window_minutes`) |
| How each side is counted | The persons list, by `add_time`. | Activities by `marked_as_done_time`, else `add_time`; emails with `sent_flag` whose sender is not the person, by `message_time`. |
| Fuzzy, with a minimum rate | No | No |
| What "not kept" looks like | A person still owned by the form tool's user after the window. | An owned person with nothing logged after the window. |
| What it cannot show | When the owner was assigned: an owned person counts as owned from when they were created. | Emails the token's user cannot see, activities where the person is not the main participant, and replies never logged in Pipedrive. |

The form fill that starts the path belongs to the lead source (`form_to_contact`).

Source, read on 29 December 2026:
[Persons](https://developers.pipedrive.com/docs/api/v1/Persons),
[Activities](https://developers.pipedrive.com/docs/api/v1/Activities),
[Users](https://developers.pipedrive.com/docs/api/v1/Users) and the
[OpenAPI files of v2](https://developers.pipedrive.com/docs/api/v1/openapi-v2.yaml) and
[v1](https://developers.pipedrive.com/docs/api/v1/openapi.yaml). Persons and activities are read
through v2; the list of users and a person's emails exist only in v1.

**To confirm on a real account:** the reference does not say more about `sent_flag` than "whether
the mail message has been sent or not". Check that it is set on emails synced from a rep's mailbox
and on those added with Smart BCC.

## Permissions it needs

An API token has no scopes: it sees what its user sees. Use a user of its own for Dexraflow, with
the narrowest permission set that can see all persons, activities and users.

| Use | What the token's user must see |
|---|---|
| Persons | The persons of all reps |
| Activities | The activities of all reps |
| Emails (optional) | The emails that reps share. When Pipedrive refuses to list them, activities still count and the look-back audit names the gap (`mail:read`). |
| Writing | None. This connector never writes. |

Source, read on 29 December 2026:
[Authentication](https://pipedrive.readme.io/docs/core-api-concepts-authentication) and
[Scopes and permissions](https://pipedrive.readme.io/docs/marketplace-scopes-and-permissions-explanations).

## Settings

| Variable | What it is |
|---|---|
| `PIPEDRIVE_API_TOKEN` | The API token of that user |
| `PIPEDRIVE_COMPANY_DOMAIN` | The first part of your Pipedrive address: `yourcompany` for `https://yourcompany.pipedrive.com` |
| `PIPEDRIVE_UNASSIGNED_USER_IDS` | Optional: the ids of users who stand for nobody, separated by commas |
| `DEXRAFLOW_CRM` | Set to `pipedrive` |

## How many requests it makes

Pipedrive counts tokens a day: 30,000 for each seat on the smallest plan, more on the others,
shared by everything that uses the account's API.

| Read | Tokens |
|---|---|
| Users, once a run | 20 |
| Persons created in the period, for each 500 | 10 |
| Finding a person by email, when they were not created in the period | 21 |
| The replies of one person | 30: activities 10, emails 20 |

When Pipedrive answers HTTP 429, the connector waits as long as `x-ratelimit-reset` says, at most
a minute, and tries again, up to four times. Source, read on 29 December 2026:
[Rate limiting](https://pipedrive.readme.io/docs/core-api-concepts-rate-limiting).

## Try it on a test account, never on production

1. Create a [developer sandbox account](https://pipedrive.readme.io/docs/developer-sandbox-account) with Pipedrive and add
   a few persons with made-up names.
2. Put its settings in `.env`, with `DEXRAFLOW_CRM=pipedrive`.
3. Run `dexraflow run --dry-run` and compare the report with the persons in Pipedrive.

## Checked

- [x] `dexraflow connector check pipedrive` passes (19 of 19, 29 December 2026)
- [ ] A real run on a test account worked, on (date), by (who)
