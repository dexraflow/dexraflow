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

## 3. Slack, for a later step

- **Setup:** <https://api.slack.com/apps>, an internal app in a free workspace.
- **Scopes:** `chat:write`, and `groups:history` to find the message again in a private channel.
- **Records:** one private channel for tests, with the app invited to it.
- **Check:** a message with an id in its metadata is sent, found by that id, and deleted.
- **Scenarios:** 3, 6 and 7 for messages.

## 4. An outreach tool, for a later step

lemlist fits best for a first test: <https://app.lemlist.com>. Its 14-day trial needs no card and
includes the API (<https://help.lemlist.com/en/articles/4941590-lemlist-free-trial-what-s-included-and-how-it-works>).

- **Key:** Settings, Integrations. It has no scopes, so use a team made for this.
- **Nothing may be sent:** no connected mailbox, a campaign without steps, and leads left in review.
- **Records:** one lead, with an address you own.
- **Check:** the lead is found by email with its campaign, and a second enrollment is refused (409).
- **Remove it** with `action=remove`. Without that, lemlist unsubscribes the address.
- **Scenarios:** 4 and 5.

## The plan

| # | Scenario | How it is caused | It passes when | State |
|---|---|---|---|---|
| 1 | Missing CRM qualification | 429 on the update | The values are there, written once | simulated HubSpot |
| 2 | Missing owner | 429 on the owner | Only owner and task are written | simulated HubSpot |
| 3 | Missing downstream notification | The message step fails | One message with the id | needs Slack |
| 4 | Missing outreach enrollment | The enroll step fails | One enrollment, nothing sent | needs an outreach tool |
| 5 | Duplicate enrollment | The answer to an enrollment is lost | Still one enrollment | needs an outreach tool |
| 6 | Lost successful response | The relay writes, then hangs up | No second write | simulated HubSpot |
| 7 | Lost unsuccessful response | The relay hangs up without writing | One write after the settle time | simulated HubSpot |
| 8 | Worker crash | The process stops behind its write | The next run only reads | simulated HubSpot |
| 9 | Concurrent manual update | An edit between approval and apply | Refused, the edit kept | simulated HubSpot |
| 10 | Newer workflow execution | A second run for the same lead | Refused, also while it runs | simulated HubSpot |
| 11 | Batch failure | One of three leads fails | Reported, nothing written | real n8n |
| 12 | Missing or invalid credentials | 401 on the update, then wrong keys | Repaired; wrong keys stop | simulated HubSpot |
| 13 | Rate limiting | 429 with a wait, from the lab only | One more try, one write | simulated HubSpot |
| 14 | Missing execution history | The lab deletes its own execution | DX603, nothing proposed | real n8n |
| 15 | Policy violation | A value the policy does not allow | Not proposed | simulated HubSpot |
| 16 | Concurrent recovery workers | Four `apply` at once | One set of writes | simulated HubSpot |
| 17 | Cross-tenant isolation | Not possible: there are no tenants | | blocked |
| 18 | Provider unavailable during verification | 503 on every read after the write | Not called recovered until read | simulated HubSpot |

Real rate limits are never provoked. Results go into [validation.md](validation.md).
