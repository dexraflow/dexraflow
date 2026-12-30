# Test environment

What is needed to try every scenario on real services, and how each step is checked. Use accounts made
for testing. Never use a production account, a real lead, or an email address that is not yours.

Put keys into the `.env` file of a separate folder. Never into a chat, an issue or a commit.

## 1. n8n

- **Setup:** <https://docs.n8n.io/connect/n8n-api/authentication>. A self-hosted Community edition is
  free and has the API. The free trial of n8n Cloud has no API.
- **Keys:** one with `execution:read` and `execution:list` for Dexraflow, one for the
  [lab](../../examples/recovery-lab/).
- **Settings:** save failed and successful executions, and the execution progress.
- **Check:** `dexraflow recovery detect` lists executions without an error.
- **Scenarios:** all.

## 2. HubSpot test account

- **Setup:** <https://developers.hubspot.com/docs/getting-started/account-types>. A developer test
  account is free.
- **Key:** a service key
  (<https://developers.hubspot.com/docs/apps/developer-platform/build-apps/authentication/account-service-keys>)
  with `crm.objects.contacts.read`, `crm.objects.contacts.write` and `crm.objects.owners.read`.
- **Custom properties:** none for the lab, which uses job title and company. For the
  [examples](../../examples/recovery/), create `lead_score` (number) and `qualification_status` (text).
- **Records:** none. The lab makes its own, at `example.com`.
- **Before you start:** switch off HubSpot workflows that react to new contacts or owners, and pick an
  owner who may get notifications.
- **Check:** the lab asks HubSpot for the kind of account and stops if it is not a test account.
- **Scenarios:** 1, 2, 6 to 16, 18.

## 3. Slack

- **Setup:** <https://api.slack.com/apps>, an internal app in a free workspace. Its bot token goes into
  `SLACK_BOT_TOKEN`, the channel's id into `ALLOWED_WRITE_CHANNELS`.
- **Scopes:** `chat:write`, and `groups:history` to find the message again in a private channel.
- **Records:** one private channel for tests, with the app invited to it.
- **Check:** `dexraflow doctor` reads the channel and posts nothing.
- **Scenarios:** 3, 6 and 7 for messages.

## 4. lemlist

- **Setup:** <https://app.lemlist.com>. Its 14-day trial needs no card and
  includes the API (<https://help.lemlist.com/en/articles/4941590-lemlist-free-trial-what-s-included-and-how-it-works>).
- **Plan:** outside the trial, lemlist answers every request with 402 below its Email Pro plan. Seen on 2026-12-30.
- **Key:** Settings, Integrations, into `LEMLIST_API_KEY`. It has no scopes, so use a team made for this. The
  campaign's id goes into `ALLOWED_WRITE_CAMPAIGNS`.
- **Nothing may be sent:** no connected mailbox, a campaign without steps, and leads left in review.
- **Records:** up to 12 made-up leads at `example.com`, added by [the lab](../../examples/recovery-lab/).
- **Check:** `dexraflow doctor` reads the campaign and adds nobody.
- **Remove it** with `action=remove`. Without that, lemlist unsubscribes the person when you name the address.
- **Scenarios:** 4 and 5.

## The plan

| # | Scenario | How it is caused | It passes when | State |
|---|---|---|---|---|
| 1 | Missing CRM qualification | 429 on the update | The values are there, written once | passed |
| 2 | Missing owner | 429 on the owner | Only owner and task are written | passed |
| 3 | Missing downstream notification | The message step fails | One message with the id | passed |
| 4 | Missing outreach enrollment | The enroll step fails | One enrollment, nothing sent | passed |
| 5 | Duplicate enrollment | The answer to an enrollment is lost | Still one enrollment | passed |
| 6 | Lost successful response | The relay writes, then hangs up | No second write | passed |
| 7 | Lost unsuccessful response | The relay hangs up without writing | One write after the settle time | passed |
| 8 | Worker crash | An error right behind the write | The next run only reads | passed |
| 9 | Concurrent manual update | An edit between approval and apply | Refused, the edit kept | passed |
| 10 | Newer workflow execution | A second run for the same lead | Refused, also while it runs | passed |
| 11 | Batch failure | Two of five leads fail, a person changes one, a crash | Each lead recovered by itself, nothing twice | passed; with up to 100 leads by `batch_lab.py`, also on the test accounts |
| 12 | Missing or invalid credentials | 401 on the update, then wrong keys | Repaired; wrong keys stop | passed |
| 13 | Rate limiting | 429 with a wait, from the lab only | One more try, one write | passed |
| 14 | Missing execution history | The lab deletes its own execution | DX603, nothing proposed | passed |
| 15 | Policy violation | A value the policy does not allow | Not proposed | passed |
| 16 | Concurrent recovery workers | Four `apply` at once | One set of writes | passed |
| 17 | Cross-tenant isolation | Not possible: there are no tenants | | blocked |
| 18 | Provider unavailable during verification | 503 on every read after the write | Not called recovered until read | passed |

Real rate limits are never provoked. Results go into [validation.md](validation.md).
