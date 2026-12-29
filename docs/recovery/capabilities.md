# Recovery: what exists, what is missing

State of 2026-12-29. For the evidence behind each line see [validation.md](validation.md).

## Capabilities and gaps

| Capability | State | Gap |
|---|---|---|
| Find failed n8n executions | Works | Polls. n8n does not list what it does not save |
| Rebuild what each step did | Works | Loops and batches are recognised and left to a person. What happens inside a sub-workflow is not seen |
| Check the outcome in HubSpot | Works | Contacts only |
| Tell a lost answer from a failure | Works | |
| Propose the smallest correction | Works | One contact per plan |
| Correct properties, owner, follow-up task | Works on a simulated HubSpot | Not yet tried on a real one |
| Approve one exact plan, for a limited time | Works | The approver's name is not a login |
| Write once, read back, keep a record | Works | SQLite, one computer |
| Recover a Slack message | Missing | Slack is used for alerts only |
| Recover an outreach enrollment | Missing | No connector |
| Recover part of a batch | Missing | One item per step |
| Run without a person's yes, for safe cases | Missing, on purpose | |
| Evidence from Make, Zapier or others | Missing | n8n only |
| Developer API or SDK | Missing | Command line only |
| Hosted service, several customers | Missing | See below |

## Connectors

| Service | Read | Write | Check a write | Protects against duplicates | Level |
|---|---|---|---|---|---|
| n8n | executions | never | not needed | not needed | 3 |
| HubSpot | contacts, history, owners, tasks | 3 kinds, contacts only | yes | no key: Dexraflow reads first, and never sends a task twice | reads 3, writes 2 |
| Slack | no | alerts only | no: an incoming webhook answers "ok" and nothing else | no | 1 |
| lemlist, Smartlead, Instantly, Apollo | no | no | no | not built | none |

What the official documentation says about services that are not built yet (read on 2026-12-29, not
tried):

- **Slack** can be checked with a bot token: `chat.postMessage` can carry metadata with an id, and
  `conversations.history` finds it again. It has no key against duplicates.
- **lemlist** refuses the same lead in the same campaign (409), and shows a lead's campaigns by email.
- **Instantly** has an idempotency key, but its trial has no API. **Smartlead** has one for 24 hours.
  **Apollo** needs a connected mailbox, and creating a contact twice makes two.

## Supported operations

| Operation | Supported when | Otherwise |
|---|---|---|
| Set contact properties | HubSpot shows them missing and unchanged since the execution started | Conflict or unknown |
| Assign an owner | The contact has none, and the policy's table names an active owner | Left alone |
| Create a follow-up task | n8n provably did not create it, and its owner is active. With no owner rule and no owner, the task has none | Left to a person |

A failed sub-workflow or script counts as a lost answer, because it may have done part of its work:
properties and the owner can be proposed after the settle time, a task never.

Unsupported, and never attempted: creating, merging or deleting records, companies, deals,
associations, emails, changing or resuming a workflow.

## Limits of the design

- **One SQLite file.** Claims and past attempts are only known on that computer.
- **The ledger is a concrete class.** Another database needs an interface and migrations first.
- **A plan is about one HubSpot contact.** `Destination` in
  [destinations.py](../../dexraflow/recovery/destinations.py) speaks of fields, tasks and owners. Slack or
  an outreach tool needs operations such as "send this message" and "enroll this lead", each with its
  own way to check and to recognise a duplicate.
- **HubSpot has no conditional write.** A change in the moment between the last read and the write is
  overwritten.
- **The simulator accepts what the real HubSpot may convert**, such as dates and multi-select values.
  A correct write of one can look failed. Use text and number properties for now.

## Security limits

- Whoever can run the command can plan, approve and apply. Nothing separates the roles.
- Whoever can write to the SQLite file can forge an approval. The digest shows changes, not who made them.
- Keys come from the process environment. There is no store for the keys of several customers.

## What can be reused

The policy format, the evidence model, the classification rules, the plan digest with its expiry, the
attempt that is stored before the request, and the read-back do not depend on n8n or HubSpot.

## What the next steps need

| Step | Has to exist first |
|---|---|
| 1. Existing recovery, proven | Scenarios 1, 2, 6 to 10, 12, 13, 15, 16 and 18 on a HubSpot test account |
| 2. Several tools | Operations per destination, a Slack bot, one outreach connector |
| 3. Batches | One operation per item, with a key that identifies it, and partial results |
| 4. API and SDK | A login for approvers, a policy that is not a local file |
| 5. Hosted pilot | A tenant on every row, another database, encrypted keys, an audit log that cannot be edited |
