# Recovery: what exists, what is missing

State of 2026-12-30. The level of each capability, and the evidence behind it, is in [validation.md](validation.md#capabilities).

## Capabilities and gaps

| Capability | State | Gap |
|---|---|---|
| Find failed n8n executions | Works | Polls. n8n does not list what it does not save |
| Compare a policy with a real run, also each `only_when` with what n8n did | Works in simulation: `validate --execution-id` | One run only, and only on the command line. Does not know what code in a step writes, and never says that a policy is right |
| Say that a workflow stopped running | Works in simulation: `workflow.expect_run_every_hours` | Cannot see whether it was switched off on purpose. "Cannot be told" when n8n does not keep successful runs |
| Propose plans for what was found, without being asked | Works in simulation: `detect --plan` | Polls while the command runs. A person still approves each plan |
| Rebuild what each step did | Works | Also for each lead of a batch, when the policy allows several. What happens inside a sub-workflow is not seen |
| Name a failed step that the policy does not cover | Works in simulation | It is named with n8n's error, never repaired. A policy can accept it |
| Check the outcome in HubSpot | Works | Contacts only |
| Tell a lost answer from a failure | Works | |
| Propose the smallest correction | Works | One contact per plan, one plan for each lead |
| Correct properties, owner, follow-up task | Works | On a HubSpot test account so far, not on real leads. Text properties there, numbers in simulation |
| Repair some properties when another is empty or was changed | Works in simulation | Only where the policy says so for that property: [the words](README.md#each-field-by-itself). What is left out is not written later |
| Tell for which leads a step is due | Works in simulation | Only by the rule in the policy, which has to be kept the same as the one in n8n: [`only_when`](README.md#a-step-that-is-done-only-for-some-leads). All lines have to hold, there is no "or" |
| Put the lead's name into the title of the follow-up task, and give it a due date | Works in simulation | [Fixed texts and values, no templates](README.md#the-follow-up-task). Due in whole days of 24 hours: no time of day, time zone or weekend. The due date is not read back |
| Say that a follow-up task has no owner | Works in simulation | [When the policy or n8n's own HubSpot node names one](README.md#the-follow-up-task). A person gives it one: Dexraflow does not |
| Know a follow-up task under another title | Works in simulation | By the id in n8n's record, or by Dexraflow's own line. Without them another task is only shown to you |
| Approve one exact plan, for a limited time | Works | The approver's name is not a login |
| Write once, read back, keep a record | Works | SQLite, one computer |
| Send a missing Slack message | Works in a real test channel | One message per policy, no threads |
| Recover an outreach enrollment | Works in a real lemlist test campaign | That is being in the campaign, not getting an email: none was sent there. One campaign per policy |
| Tell a Slack channel that a step keeps failing | Counting and wording work in simulation | Sending was tried only with a stand-in, never in a real channel. It is not the message about a lead above, and nobody checks that it arrived |
| Recover part of a batch | Works on test accounts of HubSpot, lemlist and Slack, with up to 100 leads | Not on real leads yet. A policy can allow 1000, one after the other. Loops, pages and merges in the workflow only in simulation |
| Run without a person's yes, for safe cases | Missing, on purpose | |
| Evidence from Make, Zapier or others | Missing | n8n only |
| Developer API or SDK | Missing | Command line only |
| Hosted service, several customers | Missing | See below |

## Connectors

| Service | Read | Write | Check a write | Protects against duplicates | Level |
|---|---|---|---|---|---|
| n8n | executions | never | not needed | not needed | 3 |
| HubSpot | contacts, history, owners, tasks | 3 kinds, contacts only | yes | no key: Dexraflow reads first, and never sends a task twice | 3 |
| Slack, bot token | messages of one channel | one message per plan | yes, by an id in the message | no key: Dexraflow reads first, and never sends a message twice | 3 |
| Slack, incoming webhook | no | alerts only | no: it answers "ok" and nothing else | no | 1 |
| lemlist | one address and one campaign | one lead per plan | yes, by address and a variable on the lead | yes: lemlist refuses a second one | 3 |
| Smartlead, Instantly, Apollo | no | no | no | not built | none |

What the official documentation says about services that are not built yet (read on 2026-12-29, not
tried):

- **Instantly** has an idempotency key, but its trial has no API. **Smartlead** has one for 24 hours.
  **Apollo** needs a connected mailbox, and creating a contact twice makes two.

## Supported operations

| Operation | Supported when | Otherwise |
|---|---|---|
| Set contact properties | HubSpot shows them missing and unchanged since the execution started. A property can be left out when the policy says so | Conflict or unknown |
| Assign an owner | The contact has none, and the policy's table, or its `otherwise`, names an active owner | Left alone |
| Create a follow-up task | n8n provably did not create it, and its owner is active. With no owner rule and no owner, the task has none | Left to a person |
| Add a lead to a lemlist campaign | The person is in no campaign and has not opted out, n8n's record does not say it was added, and no write to a CRM before it is open, and the contact is right or put right first | Left to a person |
| Send a Slack message | n8n provably did not send it, the channel has no such message, the step does not wait for an answer, no write to a CRM before it is open, and the contact is right or put right first | Left to a person |

A failed sub-workflow or script counts as a lost answer, because it may have done part of its work:
properties, the owner and a lemlist enrollment can be proposed after the settle time, a task or a message never.

Unsupported, and never attempted: creating, merging or deleting records, companies, deals,
associations, emails, launching or removing a lead in lemlist, changing or resuming a workflow.

## Limits of the design

- **One SQLite file.** Claims and past attempts are only known on that computer.
- **The ledger is a concrete class.** Another database needs an interface and migrations first.
- **A plan is about one HubSpot contact.** `Destination` in
  [destinations.py](../../dexraflow/recovery/destinations.py) speaks of fields, tasks and owners, and
  `MessageDestination` of messages, `OutreachDestination` of enrollments. The lead is always the contact's email.
- **What n8n keeps about a batch is little.** When a step fails, it names one lead and keeps no result of the others. They
  are read from the services. A task or a message that is not there is then left to a person, although it often was never sent.
- **A batch is not faster than its leads.** They are done one after the other, by design: no more requests at once than for
  one lead. 100 leads, 57 of them to recover, took 38 minutes on the test accounts, with five kills. About 10% of the requests ask again for
  settings that did not change, such as the owners: they could be kept for one run. With 1,000 simulated leads, the plan took 3 requests to HubSpot for each lead, and a recovery with an owner, a task and
  sometimes properties about 24.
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
| 1. Existing recovery, proven | Done on a HubSpot test account. A pilot with real leads comes later |
| 2. Several tools | Done on test accounts of HubSpot, lemlist and Slack, also in one recovery. One campaign and one channel per policy |
| 3. Batches | Done on test accounts, with 10, 25 and 100 made-up leads. A pilot with real leads comes later |
| 4. API and SDK | A login for approvers, a policy that is not a local file |
| 5. Hosted pilot | A tenant on every row, another database, encrypted keys, an audit log that cannot be edited |
