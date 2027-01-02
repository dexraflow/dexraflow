# Recovery engine: technical design

Status: experimental. Written on 2026-12-25, before the code, against `main` at `c106f90`.

## The problem

An n8n workflow creates a contact in HubSpot and then fails to write the score, the owner or the
follow-up task. Retrying can repeat what already worked. Not retrying leaves the record half
done. The recovery engine finds out what is true in HubSpot now, proposes the smallest
correction, waits for a person to approve it, makes it once, and reads it back.

It recovers the intended business outcome, not the failed execution. It never resumes, retries
or edits an n8n workflow.

## What the vendors document (checked 2026-12-25)

| Fact | Source | What follows |
|---|---|---|
| `GET /api/v1/executions/{id}?includeData=true`, header `X-N8N-API-KEY`, scopes `execution:read` and `execution:list` | [n8n public API spec](https://github.com/n8n-io/n8n/tree/master/packages/cli/src/public-api/v1/handlers/executions/spec/paths), [authentication](https://docs.n8n.io/api/authentication/) | Those two scopes are all the engine asks for. |
| Lists page with `limit` (at most 250) and `nextCursor` | [pagination](https://docs.n8n.io/api/pagination/) | Every list is bounded, and a list that was cut short is never read as "nothing there". |
| Execution data can be pruned (14 days by default), not saved, redacted (`redactionInfo`), or too large (`dataTooLargeToDisplay`) | [execution data](https://docs.n8n.io/hosting/scaling/execution-data/), API spec | "Cannot see it" is its own answer, never "it did not run". |
| Retry On Fail keeps only the last result of a node | `workflow-execute.ts` in the n8n source | An earlier try may have worked. A failed node with this setting is treated like a lost answer. |
| A crashed execution may not list the node that was running | same | A missing node means "did not run" only when the execution ended in `success` or `error`. It means "should have run" only when nothing in between could have chosen otherwise. |
| With "continue on fail" a failed node still reports success and outputs `{"error": …}` | `HubspotV2.node.ts` | Outputs are read for errors; the node status alone is not trusted. |
| `GET /crm/v3/objects/contacts/{id}` with `properties` and `propertiesWithHistory`; an undefined property is left out, an empty one is `null` | [contacts guide](https://developers.hubspot.com/docs/api-reference/crm-contacts-v3/guide) | A wrong property name and a missing value can be told apart. |
| A history entry has `value`, `timestamp`, `sourceType` | [HubSpot's API specification](https://github.com/HubSpot/HubSpot-public-api-spec-collection) | A change made after the execution started can be seen, and is a conflict. |
| `PATCH` has no version or `If-Match` parameter | same | A small window between the last read and the write remains. It is documented, not hidden. |
| The task endpoint documents no idempotency key | [tasks guide](https://developers.hubspot.com/docs/api-reference/crm-tasks-v3/guide) | A create whose answer was lost is never sent again. |
| Search: "It may take a few moments for newly created or updated CRM objects to appear" | [search guide](https://developers.hubspot.com/docs/api-reference/search/guide) | An empty search is `UNKNOWN`, never "missing". State is read by record id. |
| Slack answers HTTP 200 also when it refuses, with `ok: false` and a word such as `not_in_channel`. After `internal_error` "some aspect of the operation" may have succeeded | [chat.postMessage](https://docs.slack.dev/reference/methods/chat.postMessage) (2026-12-29) | Only words known to mean "not posted" count as a refusal. Any other leaves it open. |
| `chat.postMessage` has no idempotency key, but takes metadata that `conversations.history` returns | same, [message metadata](https://docs.slack.dev/messaging/message-metadata) | Dexraflow's message carries its key, and a lost answer is resolved by reading. |
| lemlist: `POST /campaigns/{id}/leads/` only creates. The same lead gives 409, and with `deduplicate=true` also a lead in another campaign | [create lead](https://developer.lemlist.com/api-reference/endpoints/leads/create-lead-in-campaign) (2026-12-30) | A second enrollment is impossible, so one may be proposed after n8n's lost answer. |
| lemlist: `GET /leads/{email}?version=v2` lists every campaign of an address, with the lead's variables | [get lead](https://developer.lemlist.com/api-reference/endpoints/leads/get-lead-by-email) | The state is read by address, and Dexraflow's lead carries its key as a variable. |
| lemlist: `GET /contacts?idsOrEmails=` returns the contact with its campaigns. `GET /contacts/{email}` does not decode the address (seen on 2026-12-30) | [get many contacts](https://developer.lemlist.com/api-reference/endpoints/contacts/get-many-contacts) | The contact is asked for in the query. An opt-out is read from the contact, from its `unsubEmail` field, and from the unsubscribe list. |
| lemlist: a campaign with auto-review launches new leads. The settings page needs a larger plan (402) | [campaign settings](https://developer.lemlist.com/api-reference/endpoints/campaigns/get-campaign-settings) | The approver is told. "Not known" is shown as "expect emails". |
| Rate limits answer 429 | [usage guidelines](https://developers.hubspot.com/docs/developer-tooling/platform/usage-guidelines) | Bounded waits; a limit that persists stops the attempt. |

HubSpot does not document how soon a read by id shows a write. The engine therefore reads back up
to three times before it says a write did not take effect.

## Reused, extended, new

- **Reused unchanged:** `http.send` (timeouts, `Retry-After`, ambiguous failures), the write guard
  (`ALLOWED_WRITE_PORTALS`), `errors` (codes and masking), the notifiers, the SQLite file and its
  `create table if not exists` convention.
- **Extended:** `HubSpotCRM.write` gets `once=True`, which sends a request a single time. The
  default is as before. `errors.CATALOG`, `commands.COMMANDS` and the CLI parser get new entries.
- **New:** the package `dexraflow/recovery/`.

| Module | What it does |
|---|---|
| `model.py` | The states and records. Knows neither n8n nor HubSpot. |
| `policy.py` | Reads and strictly validates a recovery policy. |
| `fit.py` | Compares a policy with one real run, for `validate`. Reads only, with a ledger in memory. |
| `lastrun.py` | Says whether the workflow ran as often as the policy expects, or that this cannot be told. |
| `sources.py`, `n8n.py` | The evidence interface, and the n8n collector. |
| `items.py` | Takes an execution about several leads apart, into one view for each. |
| `destinations.py`, `hubspot.py`, `lemlist.py`, `slack.py` | The destination interfaces, HubSpot, one lemlist campaign, and one Slack channel. |
| `reconcile.py` | Compares what should be true with what is. Reads only. |
| `classify.py` | Eleven failure classes, by fixed rules. |
| `ledger.py` | Operations, plans, attempts, claims and an append-only event log. |
| `engine.py` | Inspect, plan, approve, apply. |
| `batch.py` | The same for the plans of one batch, one lead after the other. |
| `service.py` | What every way into the engine goes through: which connection may write, splitting into leads, limits, clean words, planning by itself. No recovery logic of its own. |
| `cli.py`, `demo.py` | The commands and the offline demo. The commands go through `service.py`. |

`promises.py` and the reliability contracts stay read-only and know nothing about recovery.

## State

Three separate fields, so that one never stands in for another:

- **execution**: what n8n says. `NOT_EXECUTED`, `EXECUTION_REPORTED_SUCCESS`, `FAILED`, `UNKNOWN`.
- **verification**: what HubSpot shows. `VERIFIED_COMPLETE`, `VERIFIED_INCOMPLETE`, `CONFLICTED`,
  `UNKNOWN`, `OUT_OF_SCOPE`. And `NOT_DUE`, which HubSpot does not show: the policy's `only_when` says no for this lead, and the step did not run.
- **recovery**: what Dexraflow did. `NONE`, `AWAITING_APPROVAL`, `APPROVED`, `RECOVERING`,
  `RECOVERED`, `RECOVERY_FAILED`, `REJECTED`.

An operation is one business outcome for one subject. Its key is built from the account, the
workflow, the first execution of a retry chain, the policy name and the kind of operation. The same
execution seen twice is therefore the same operation.

## Decisions

1. **Later changes win.** If HubSpot's history shows the field was changed after the execution
   started, the engine stops with a conflict, whoever made the change. The one exception is a value
   this execution provably wrote itself, and only if the policy sets `correct_mapping: true`.
2. **Newer executions win.** Before proposing, before writing, and again after any wait, the engine
   looks for later executions about the same subject, also those still running or queued. A retry is as old as the first execution of its chain. If it
   cannot rule one out, it abstains.
3. **Several items are taken apart, or a person decides.** The engine does not guess which item belongs to which lead.
   See [batches](#batches).
4. **An approval is for one exact plan.** The plan is stored with a SHA-256 digest over its content
   and the policy's digest. Any difference, an expired approval, or a changed record stops it.
5. **The attempt is stored before the request is sent.** After a crash the next `apply` reads HubSpot
   and records what it finds. It does not send the write again under the old approval.
6. **One worker per record**, by a claim row taken in an immediate SQLite transaction. A claim is
   taken over when its process is gone, or after two hours, far longer than an `apply` can last. Taking
   over is safe either way: a plan that was already being applied is only checked, and the earlier
   worker, should it wake up, finds that it lost the claim and starts no other write. One
   request that it had already noted and was about to send can still go out: nothing can take that back. It is in the history.
7. **People are reached last.** The lead is added to a campaign, and then the Slack message is sent. Each is proposed only when everything else about the contact is
   right or in the same plan, and done only after those writes were read back. A message cannot be taken
   back, so whenever it may have been sent already, a person decides. A lead that n8n did add and that is gone
   is never put back, and neither is one that opted out.
8. **No model anywhere.** Classification, planning and execution are plain code.

## Batches

Added on 2026-12-30. An execution about several leads becomes one view for each lead: n8n's record, cut down to the
items of that lead. Everything after that is the code for one lead, so every rule above holds for each.

What a real n8n 2.50.21 does (tried, and recorded in `tests/data/n8n/batch_*.json`):

| n8n | What follows |
|---|---|
| When one item's request fails and the step stops, the requests of all items were sent, also with batching in the HTTP node. The step keeps no output and names one item (`itemIndex`) | The named lead failed. All others are `UNKNOWN` at that step, never "not executed" |
| With "continue on fail" the item carries `{"error": …}` and goes on; with an error output it leaves the main line | Each lead has its own result |
| A loop has one run for each round, and stops at the round that failed | A lead whose round never came did not run, and counts as wanted. Not known: whether an earlier round would have handed on nothing, which ends the loop |
| Links between items (`pairedItem`) are right after n8n's own nodes. After a Code node that sorts they are **wrong**, and after one that filters they are missing | Links are followed only through nodes known to keep them. Behind any other, an item has to hold the lead's own address where that address stands, and nobody else's. Until one does, what follows is left to a person. From there on the lead is known again. "Referred by" does not count. A step that was given a single item needs no link |
| A branch can start before the step that lists the leads, and end behind it | What it did is common to all leads only if nothing on the way ever had more than one item, and a loop has all it was given when it began. Else it is `UNKNOWN` |
| "Execute Once", Aggregate and Summarize make one of many | What follows is not due for each lead |
| One branch runs to its end before the next one starts, and an error ends them all | If something was still on its way to the step that lists the leads, the list is not complete. The execution is not taken apart, and counts as possibly about any lead |
| A step can get items of the leads and one item for all of them | Only the way that carries a lead's own item says that the step was wanted for it |

- **Who a lead is:** a hash of its address, part of the operation's key. A retry in n8n, another order or a renamed
  policy leads to the same operation. An address that is there twice names nobody.
- **A second proof:** the contact's address in HubSpot has to be the lead's own. A wrong link would fail here.
- **One contact, one lead.** Two leads that lead to the same contact are both left to a person. A later execution counts as
  about the same contact by the contact's id too, not only by the address.
- **A batch stores only which plans belong together.** Progress is read from the plans, so it cannot say anything else than
  they do. That is also the checkpoint: the next `apply` goes on with the plans still approved.
- **One lead at a time.** The claim on the contact keeps several workers apart. Reads that are the same for all leads are
  shared while looking. Before a write only the list of later executions is shared, for at most 10 seconds.
- **When to stop** is decided by whose fault it is: a failure the next lead would meet too stops the batch.
- **Not chosen:** one approval over a changing set of leads, working on several leads at once, and a queue with workers of its own. None is
  needed to repair a few hundred records, and each makes it harder to say what was approved and what was sent.

### Reading together

Nearly all the time of a recovery is waiting for answers. With `DEXRAFLOW_READ_TOGETHER=1` (experimental, off by default; [`together.py`](../../dexraflow/recovery/together.py)):

- the questions of one look at one lead are sent at the same time, and none is sent twice within that look
- there is still one lead at a time, and one write at a time. Every look asks anew. The look before a write and the one after it stay two looks, and nothing is kept
  for the next look or the next lead: a list of owners or a campaign's settings that was kept for the whole batch led to wrong writes when it changed in between
- the tasks are read in every look. What decides about the next write is read last, right before it: the tasks and owners before a task, lemlist before an enrollment, the Slack channel before a message
- a write is still checked for as long as before: because each look is shorter, it is read back once more, after 5 seconds
- after an answer "too many requests" (HTTP 429) from any service, questions go out one at a time for a minute

Sending several leads at once would be faster still. It is not done, because two leads can share a company, a campaign or a channel, and the stop after three
failures in a row would come too late.

Measured in the simulation, with the answer times that were recorded on the test accounts on 2026-12-30, for 100 leads with five corrections: looking took about 125 seconds
instead of 315, and applying about 430 instead of 1,220. The plans, the writes, their order for each lead and what was in the three services at the end were the same, also
when people changed the leads during it, and when the process died in the middle of a write. On the test accounts, batches of 10, 25 and 100 leads took about half the time, with the same
results: [record 10](validation.md#record-10-found-by-itself-read-together-and-through-a-server).

## The server, in development

`dexraflow/server/` puts the same engine behind an API, with a ledger in PostgreSQL, for several customers and several workers. It was tested on a real PostgreSQL 14, with simulated n8n,
HubSpot, lemlist and Slack, and with batches of 10 leads on test accounts. The command line goes on using SQLite and needs none of this. How to start one: [server.md](server.md).

### The ledger

- **One set of rules.** `PostgresLedger` is the ledger of `ledger.py` with another way to open, lock and ask the database. All recovery tests run on both.
- **One writer for each customer at a time**, by a lock on the customer's row. SQLite works like this, and the rules rely on it.
- **Customers are kept apart three times**: a connection is made for one customer, the customer is part of every key, and PostgreSQL's row security
  hides all other rows. The server's two database users own no table. A user for whom row security does not hold is refused. Row security catches a statement
  that forgets the customer. It is no wall against somebody who can run statements of their own, because both users are shared by all customers. So no statement is put
  together from what a request holds, and each user may change only the columns it needs. Before connections are shared in a pool, `discard all` has to run between two customers.
- **The part that takes requests cannot begin a write to a service.** Its database user may neither note an attempt nor hold a contact.
- **A job belongs to one worker for a limited time** (a lease), which it renews. When the worker dies or freezes, the next one gets the job with a higher number. Every
  note in the ledger is made only while the lease holds, so the first worker can write nothing more, should it wake up. A request that it was sending in this moment can still arrive: as with SQLite,
  nothing can take that back. It is noted before it is sent, and nothing is sent when the last sign of life is older than 60 seconds,
  or when more than 20 seconds went by between the last look and the request, whatever the reason: a slow disk, a slow database, or a computer that slept. The last is true for the command line too.
  The write itself asks nothing and waits for nothing: whose account the key is for, and a login that lasts long enough, are settled before the look that counts. When something of that is missing in the last moment, nothing is sent, and the lead is looked at again.
  A new connection for a write may take 5 seconds for each of its three steps, so the oldest look that a request can rest on is 35 seconds old. That holds with the way out; without it, looking up the name and further addresses come on top. A worker compares its clock with the database's before each job, and takes none when they are more than 30 seconds apart.
- **Whoever waited longest is next**, among the customers and among the jobs of one customer. A customer whose batch is running counts as just served, so their other jobs come after those of the others until it ends. One whose job could not be done lets the others go first for a minute.
- **One job of a customer applies plans at a time, and one looks for failures.** So a batch has one stop, one limit and one pace, and a customer whose services are slow holds one worker, not all.

### The API and the worker

- **The API asks and decides, the worker does.** The API never talks to a customer's service and cannot open their keys. It has no rules of its own about recoveries: those are in the engine, for every caller.
- **An approval is signed on the approver's computer**, with their SSH key, over the code of the plan that was shown there. The worker checks it right before each write: the signature, its own list of
  approvers, the customer, the plan, the time, and a journal outside of the database that says what was cancelled or used. So whoever holds the API or the database cannot approve anything. Whoever
  holds the worker can write: it has the keys.
- **Used means sent.** An approval is noted as used right before the first request goes out, and only the same run may go on with it. The run has a name that never comes back, so this holds after the database was restored as well. The journal is asked for a cancellation in the same moment, under one lock. After a crash the next worker looks, and never sends again.
- **A cancellation counts whatever the database says.** It is noted in the journal first, for every plan and for the batch. The worker noted there which plans belong to the batch when it made it, so a cancelled batch covers a plan that the database leaves out. The API reads the journal too: when it does not find a note of the worker with exactly the plans that were shown, it cancels them and says that the batch is not confirmed.
- **The last look at an approval comes after all notes**, right before the request: whether its signed time is over, whether the approver is still on the worker's list, and whether the journal has a cancellation. The end that counts is the signed one, never the one in the database.
- **What the server shows is not trusted.** The approver's computer works out the code from the plan itself, spells out every character that does not show, and prints the server's own words apart from what is signed.
- **An account belongs to the customer whose key has opened it**, not to the first one who writes down its name.
- **Two lists of approvers**, one in the database and one in the worker's settings. Both have to have the key.
- **The way out** is a proxy that opens only https connections to public addresses, to the four services and to n8n servers that a customer connected. It connects to the address that it checked.
- **What was not chosen:** a queue of its own (the jobs table is enough), keys for programs that may approve, and an event that is believed: it only brings the next look forward.

## Security

- `inspect`, `detect` and `plan` build a destination that cannot write. `demo` writes only to a simulated one.
- `HUBSPOT_WRITE_TOKEN` is optional. When set, only `apply` uses it, so the everyday token can be
  read-only.
- `ALLOWED_WRITE_CHANNELS` names the Slack channels `apply` may post to. The bot token is sent to
  `slack.com` only, and redirects are not followed.
- `ALLOWED_WRITE_CAMPAIGNS` names the lemlist campaigns `apply` may add a lead to. The key is sent to
  `api.lemlist.com` only. It has no scopes, so use a user with few rights.
- The n8n key is sent over HTTPS only, except to this computer.
- Payloads are read, used and dropped. The ledger keeps ids, states, masked error text, and the
  expected and current values of the properties in the policy, which the approver has to see.
- Error text and payloads from outside are data. They are masked, shortened and never interpreted as
  instructions.

## Compatibility

New tables only, no change to existing ones. No existing command, option or exit code changes. No new
dependency.

## Tests

The real n8n, HubSpot, lemlist and Slack adapters run against in-process simulated services with fault injection
(lost answers, refused writes, rate limits, a crash after the write). No test uses the network.
`tests/data/n8n` holds answers recorded from a real n8n, and
[the lab](../../examples/recovery-lab/) runs 14 scenarios on a real one, only when you start it.

## Limits of the first version

HubSpot contacts only. One record per plan, and one plan for each lead of a batch. Five kinds of correction: set properties, assign an
owner, create one follow-up task, add one lead to a lemlist campaign, send one Slack message. The approver's name is what the operating system or `--by` says; it
is a record, not a login. HubSpot was tried on a test account, Slack
in a test channel, lemlist in a campaign without steps: see [validation](validation.md).
