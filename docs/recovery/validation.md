# What was tested on what

"It works" can mean very different things, so every claim here has a level:

| Level | Meaning |
|---|---|
| 1. Implemented | The code exists, with unit tests |
| 2. Simulation-validated | Works against simulated services with injected faults |
| 3. Real-service validated | Works against the real service, in a test environment |
| 4. Pilot validated | Works in someone's daily use |
| 5. Production qualified | Proven over time, with monitoring and support |

**Nothing is at level 4 or 5.**

| Part | Level | On what |
|---|---|---|
| Reading n8n executions, retries, crashes, loops, batches | **3** | n8n 2.50.21, self-hosted |
| Recovering each lead of a batch by itself | **3** | Up to 100 made-up leads on the three test accounts, one day, with the process killed. See record 8 |
| Batches with loops, pages, merges or Code nodes in the workflow, several workers on one batch, more than 100 leads | 2 | Simulated services. See record 7 |
| Reading HubSpot contacts, history, owners, tasks | **3** | A HubSpot developer test account |
| Refusing a write to an account that is not allowed | **3** | The same account |
| Writing properties, owner and task, and reading them back | **3** | The same account: two text properties, one owner, one kind of task |
| A whole recovery | **3** | Real n8n and the same account, made-up contacts |
| Dates, numbers, multi-select and custom properties | 2 | Simulated HubSpot |
| n8n Cloud, n8n in queue mode, other n8n versions | 1 | Not tried |
| Sending a missing Slack message, and finding it again | **3** | One private test channel, one app, one day. HubSpot was simulated |
| Slack's own refusals of Dexraflow, rate limits, long channels, other apps' message formats | 2 | Simulated Slack |
| Adding a missing lead to a lemlist campaign, and finding it again | **3** | One trial team, one draft campaign without steps, one day. HubSpot was simulated |
| lemlist campaigns that are running, that launch leads by themselves, or another campaign with the same lead | 2 | Simulated lemlist |
| One recovery in HubSpot, lemlist and Slack | **3** | The three test accounts of the rows above, nine made-up leads, one run |
| Alerts to Slack | 1 | Not tried from `recovery detect` on a real channel |

## Record 1: recovery scenarios on a real n8n and a real HubSpot

The lab ran twice, with the same scenarios: once with a simulated HubSpot, and once with a **real
HubSpot developer test account**. The table holds for both.

- Date: 2026-12-29. Code: `v0.4.0-55-ga0298b2`. Run by [the lab](../../examples/recovery-lab/).
  The run on the real HubSpot used `v0.4.0-57-gdd07137`, with the same engine and a corrected lab.
- n8n 2.50.21 (real, self-hosted, one process).
- How it was checked: job title, company, owner and tasks were read from HubSpot after each scenario,
  and the write requests counted. In scenario 11 only the requests were, as no single contact belongs
  to it.
- On the real HubSpot all 18 contacts and 10 tasks were also read by a separate script that does not use
  Dexraflow. Every value, owner and task was as the table says, and nothing else had been made.
- Machine-readable: [real HubSpot](validation/2026-12-29-n8n-2.50.21-hubspot-test-account.json),
  [simulated HubSpot](validation/2026-12-29-n8n-2.50.21-simulated-hubspot.json).

| # | Scenario | Result | What happened |
|---|---|---|---|
| 1 | Missing CRM qualification | pass | Three writes, read back. A second `apply` wrote nothing |
| 2 | Missing owner | pass | Only the owner and the task were written |
| 3 | Missing downstream notification | **blocked** | Slack was not a recovery destination then. See record 4 |
| 4 | Missing outreach enrollment | **blocked** | No outreach connector then. See record 5 |
| 5 | Duplicate enrollment | **blocked** | No outreach connector then. See record 5 |
| 6 | Lost successful response | pass | HubSpot had the values, so they were not written again |
| 7 | Lost unsuccessful response | pass | Proven missing after the settle time, then written once |
| 8 | Worker crash | pass | Broken off right after the first write. The next `apply` only read |
| 9 | Concurrent manual update | pass | Refused, the newer value kept |
| 10 | Newer workflow execution | pass | Refused while it was still running, and after it |
| 11 | Batch failure | pass | Reported as not supported then, nothing proposed. See record 7 |
| 12 | Missing or invalid credentials | pass, see below | n8n's 401 repaired; a wrong n8n key stops with DX206, a wrong HubSpot key with DX201 |
| 13 | Rate limiting | pass | One 429 from the lab, waited, written once |
| 14 | Missing execution history | pass | The execution was deleted in n8n: DX603, nothing proposed |
| 15 | Policy violation | pass | A value the policy does not allow is not proposed |
| 16 | Concurrent recovery workers | pass | Four at once: one wrote, three were refused |
| 17 | Cross-tenant isolation | **blocked** | There are no tenants |
| 18 | Provider unavailable during verification | pass | Not called recovered until it could be read |

What went wrong with the lab on the real HubSpot:

- **A first run broke off.** Its steps gave up after 5 seconds, and 14 leads at once took longer. It made
  the 18 contacts and nothing else. The second run used the same contacts.
- **Scenario 12 is a "fail" in the results.** The recovery had passed, and then the lab caught the refusal
  of a wrong key in the wrong place. After a correction only that part was run again, and it passed.

A recovery with three corrections took about 20 seconds and 40 requests to HubSpot, with up to six
running at once.

Limits of this record:

- One account, one key, one owner, 18 contacts, one day. HubSpot itself never refused a write, never
  lagged and never limited the requests.

- The change by "a person" in scenario 9 was made through the API.
- The 429, the outage and the lost answers were injected by the lab, not by HubSpot.
- The crash in scenario 8 was an error raised in the lab's own process, so the claim on the contact was
  given back. Taking over the claim of a process that is really gone has unit tests only.
- `apply` was called through the engine, not the command line.

## Record 2: how n8n reports failures

- Date: 2026-12-29. n8n 2.50.21 (real). Its steps called a local server that answered with faults.
- 400, 401, 403, 429, 503, a timeout and a dropped connection were each read with the right state and
  class, also when the step was set to continue on fail. A retry was linked to its first execution.
- Thirteen recorded answers are now test data in [tests/data/n8n](../../tests/data/n8n/), without stack
  traces and request headers.

What n8n does that the simulator did not, each a defect in Dexraflow that is now fixed:

| n8n 2.50.21 | What Dexraflow did before |
|---|---|
| Leaves running executions out of its list | Said "no later execution" while one was running |
| Gives a crashed step's start in seconds, all others in milliseconds | Read it as January 1970 |
| After a crash without saved progress, keeps placeholders | Took them for data |
| Records no items for a step that failed | Missed that the step had been handed several |
| Shows one item per step in the first round of a loop | Took a loop over many leads for one lead |
| Copies the steps that worked into a retry, with their old times | Refused the follow-up task after every retry |
| Shows an item on a Wait step that was cancelled before its approval | Proposed what came after the approval |
| Ends every branch when a "Stop and Error" on one of them runs | Took the other branches for missing, and proposed them |
| Runs only a part of the workflow for "Execute step", also when that is retried | Took the rest of the workflow for missing |

## Record 3: reading HubSpot

- Date: 2026-12-29, before record 1. The same HubSpot test account. **Nothing was written.**
- Passed: contact by id and by email, property history with times and sources, owners, tasks, a
  property that does not exist, a contact that does not exist, a wrong account (DX202), a wrong key
  (DX201), and a write refused before anything was sent (DX302).
- `validate`, `inspect`, `plan` and `detect` ran with the real n8n and the real HubSpot together. The
  contact in the execution did not exist there, and Dexraflow said so and proposed nothing.

## Record 4: Slack messages on a real Slack

- Date: 2026-12-29 (UTC). Code: `6b75e1c`, run by [the Slack lab](../../examples/recovery-lab/), which was added after it.
- n8n 2.50.21 (real), one private Slack channel made for this test (real), HubSpot (simulated).
- 9 messages were posted: 6 by Dexraflow, 2 by the lab in the role of n8n, 1 reply in a thread.
- How it was checked: after each scenario the channel was read without Dexraflow's code. Afterwards a separate
  script read it once more: one message for each lead that should have one, and nothing else.
- Machine-readable: [real Slack](validation/2026-12-29-n8n-2.50.21-slack-test-channel.json). Without the ids of the messages.

| # | Scenario | Result | What happened |
|---|---|---|---|
| t01 | A failed update kept the message from being sent | pass | Refused while the channel was not allowed. Then fields first, one message, word for word as approved |
| t02 | Slack refused n8n's message | pass | n8n's own Slack node got `invalid_auth` from Slack. Sent once |
| t03 | n8n's message arrived, its answer was lost | pass | Found, nothing sent |
| t04 | n8n's message was lost | pass | Left to a person, also after the settle time |
| t05 | The answer to Dexraflow's post is lost | pass | Found by its id, not sent again |
| t06 | Crash right after the post | pass | The next `apply` only read |
| t07 | Four workers at once | pass | One posted, three were refused |
| t08 | A mention and a link in a value | pass | `<!here>` arrived as plain text and notified nobody |
| t09 | The message was deleted | pass | Not sent again. Slack keeps a placeholder when the message had a reply |
| t10 | Dexraflow's own request never arrives | pass | Not called recovered, not sent a second time |

Limits of this record:

- Lost answers, the crash and the 429 of the update were injected by the lab. Slack itself refused only the
  made-up token, and never limited a request.
- The messages of t03, t04 and t09 went through the lab's relay, not through n8n's Slack node.
- HubSpot was simulated, and `apply` was called through the engine, not the command line. Record 6 has both for real.

## Record 5: leads on a real lemlist

- Date: 2026-12-30 (UTC). Code: `c480bb6`, run by [the lemlist lab](../../examples/recovery-lab/).
- n8n 2.50.21 (real), one lemlist trial team made for this test with one draft campaign (real), HubSpot (simulated).
- The campaign had no steps and did not launch leads by itself, so nothing could be sent, and nothing was.
- 10 made-up leads were added: 6 by Dexraflow, 4 by the lab in the role of n8n or of a person.
- How it was checked: after each scenario that ends with a lead, it was read without Dexraflow's code. Afterwards a
  separate script read the campaign once more: one lead for each person who should have one, all waiting for a review,
  and no activity.
- Machine-readable: [real lemlist](validation/2026-12-30-n8n-2.50.21-lemlist-test-campaign.json). Without the ids of the leads.

| # | Scenario | Result | What happened |
|---|---|---|---|
| l01 | A failed update kept the lead from being added | pass | Refused while the campaign was not allowed. Then fields first, one lead |
| l02 | lemlist refused n8n's request | pass | n8n's own lemlist node was refused by lemlist (made-up key). Added once |
| l03 | n8n's request arrived, its answer was lost | pass | Found, nobody added |
| l04 | n8n's request was lost | pass | Added once, after the settle time |
| l05 | The answer to Dexraflow's request is lost | pass | Found by its mark, not added again |
| l06 | Crash right after the request | pass | The next `apply` only read |
| l07 | Four workers at once | pass | One added the lead, three were refused |
| l08 | A person removed the lead | pass | Not put back |
| l09 | The address in capitals | pass | Found |
| l10 | The person opted out, through the API | pass | Not added |
| l11 | Dexraflow's own request never arrives | pass | Not called recovered, not sent a second time |

**A first run failed**, on `39307b0`, in all eleven scenarios. It added 4 made-up leads, all by the lab. The table is from
a second run, with a corrected Dexraflow and a corrected lab. What the real lemlist did differently from its documentation:

- `GET /contacts/{email}` takes an encoded `@` literally and answers 400, and with another encoded character it can say
  "Contact not found" about somebody who is there. Dexraflow could not read the contact and added nobody. It now asks with
  `GET /contacts?idsOrEmails=`. The simulator had been too kind and now refuses the same way.
- The lab asked to unsubscribe a lead by its id and got 404: lemlist does that only by address. The lab was corrected.
- Found while looking into it: after an opt-out for the address, made through the API, the person has `unsubEmail` in
  the contact's fields and an entry on the unsubscribe list, while the contact's `unsubscribed` stays `false`. Dexraflow asked the list already. It now reads the field too.

After the second run two checks were made stricter: a contact without `fields` counts as unreadable, and the lab stops
when lemlist names no sequence. All contacts and the campaign on the real account pass both.

Also seen: lemlist's lookups ignore capitals. A contact stays when its lead is removed, with an empty list of campaigns.
A second request for a lead that is there got 409 "Lead already in the campaign", also in capitals and without
`deduplicate`. That was four requests by a separate script, and no lead was added.

Limits of this record:

- One team, one user, one campaign, one day. No email was ever sent, so when emails start was not tried.
- Lost answers, the crash and the 429 of the update were injected by the lab. lemlist itself refused only the made-up
  key and the leads that were there already. No scenario failed because of a rate limit. Repeated requests were not counted.
- An unsubscribe link in an email was not tried.
- The four leads that Dexraflow did not add came from the lab or its relay, not from n8n's lemlist node.
- HubSpot was simulated, and `apply` was called through the engine, not the command line. Record 6 has both for real.

## Record 6: HubSpot, lemlist and Slack in one recovery

- Date: 2026-12-30 (UTC). Code: `v0.4.0-51-gd1cad52`, run by [the lab for all three](../../examples/recovery-lab/).
- n8n 2.50.21 (real), one HubSpot developer test account, one lemlist team with one draft campaign without steps, one
  private Slack test channel (all real).
- Each scenario is one failed workflow and one policy for contact, owner, task, lead and message.
- Made: 9 contacts, 8 tasks, 7 leads, 7 messages, all about made-up people at `example.com`. No email was sent.
- How it was checked: after each scenario the job title, company, owner, task with its note, lead and message with
  their values were compared with what was approved. lemlist and Slack were read without Dexraflow's code.
  Afterwards a separate script read all three services once more, also HubSpot without Dexraflow's code: the same
  numbers, nothing twice, and no activity in the campaign.
- Machine-readable: [all three real](validation/2026-12-30-n8n-2.50.21-hubspot-lemlist-slack.json). Without full ids.

| # | Scenario | Result | What happened |
|---|---|---|---|
| a01 | Everything is missing, on the command line | pass | `plan`, `approve` and `apply` wrote all five, each once. A second `apply` wrote nothing |
| a02 | Only the lead and the message are missing | pass | One write in lemlist, one in Slack, none in HubSpot |
| a03 | lemlist's answer to Dexraflow is lost | pass | The lead was found by its mark. Only then the message was sent |
| a04 | Crash between lemlist and Slack | pass | The next `apply` only read. A new plan had only the message |
| a05 | lemlist refuses the lead | pass | HubSpot was repaired, **nobody was told**. A new plan added the lead, then the message |
| a06 | A person changed the contact after the approval | pass | Refused. Nothing written in any of the three |
| a07 | The contact has another email address in HubSpot | pass | Contact, owner and task repaired. No lead and no message |
| a08 | Four workers at once, the address in capitals | pass | One did the work, three were refused. Each change once |
| a09 | All of it arrived, only the last answer was lost | pass | All five found, nothing proposed |

In a01 one empty guard, for the account, the campaign or the channel, was enough to refuse the whole plan before the
first write. All five changes, with the reading before and after each, took 39 seconds there.

Limits of this record:

- One run on one day, with one policy and one kind of workflow, on test accounts.
- Lost answers, the crash, the 429 of n8n's step and lemlist's refusal (403) were injected by the lab.
- n8n's requests went through the lab's relay, not through its HubSpot, lemlist and Slack nodes.
- Only a01 used the command line and Dexraflow's normal waits. In the others the lab let Dexraflow wait five times as
  long for a change to show up, so those say nothing about how often the normal waits are too short.
- A contact that opted out in HubSpot was not tried on the real account.

## Record 7: several leads in one execution

**No real HubSpot, lemlist or Slack was written to** in this record; record 8 did that. n8n was real, everything it called was simulated.

- Date: 2026-12-30. n8n 2.50.21 (real, self-hosted). Run by [the lab](../../examples/recovery-lab/), scenario 11.
- Machine-readable: [5 leads, with all other scenarios](validation/2026-12-30-n8n-2.50.21-batch-simulated-hubspot.json).

**What n8n records about a batch.** Thirteen workflows ran with four leads each, one of them refused by a server on the same
computer. For the first three that server also counted the requests that arrived.

| Workflow | Requests that arrived | What n8n kept |
|---|---|---|
| The step stops on an error | all four | One failed item named, nothing about the other three |
| The same, with batching of one item | all four | the same |
| The same, with Retry On Fail | all four, twice | the same |
| Continue on fail, or an error output | not counted | A result for each |
| A loop, one or two leads a round | not counted | A result for each round before the failure, nothing after it |
| A Code node that sorts in front of it | not counted | Links that point to the wrong leads |
| A Code node that filters, or forgets the links | not counted | No links |

Dexraflow placed every lead right in all of them, or called it unknown. Nine are test data in
[tests/data/n8n](../../tests/data/n8n/).

**A recovery.** One execution about 5 leads, and once more with 100. Two updates were refused, of which n8n named one. A person
changed one contact after the approval, and Dexraflow was broken off right after its first write.

| Checked | Result |
|---|---|
| Updates that had worked were found in HubSpot and not written again | pass: 3 of 5, and 98 of 100 |
| After the crash, `apply` went on with the other leads | pass |
| The changed contact was passed over, and the change is still there | pass |
| A second batch did what was left | pass |
| Writes in all: an owner and a task for each lead, the properties of one | pass: 11 for 5 leads, 201 for 100. None twice |

**Simulated load.** `DEXRAFLOW_LOAD_LEADS=1000 python -m pytest tests/test_recovery_batches.py -k large`, everything
simulated: 700 leads complete, 200 with a missing update, 80 with invalid data, 20 whose contact has another address. All were
sorted right, 200 got one write each, and nothing else was touched. This says that the bookkeeping holds, and
nothing about a real service's speed or limits.

**Other checks, all simulated.** Several reviews looked for ways to write something wrong, to write it twice, or to refuse too much.
Each found real mistakes, some of them serious: a value of one lead could reach another, a message could be sent a second time, and a normal batch could be refused as
a whole. They were corrected, and each has a test. The last ones needed rarer and rarer workflows, but the last review still found some, so more may exist.
Four generators, written by different reviewers, compared random workflows with what their simulator
had really sent. In about 40,000 with the last version, no lead got a value of another and nothing that had worked was proposed again, except
in two where the workflow itself had merged two leads into one item. The number of items refused in front of the list was wrong in about 1 of 25.
Where a loop or a merge leaves open whether a step was wanted, the lead is left to a person or, in a loop, shown as "should have run" (see the [limits](README.md)). For a policy with `max_batch_size: 1`, 1,764 results were the same as before batches were added.

Requests to the simulated HubSpot, with 1,000 leads: 3 for each lead to look and plan. To recover the first 300, about 24 for each, with an
owner, a task and for some the properties.

Limits of this record:

- No provider limited, delayed or refused a request by itself. The lab injected the 429, the 503 and the crash.
- In n8n the steps were HTTP Request nodes. Its HubSpot, Slack and lemlist nodes were read in n8n's source, not run with a batch.
- Slack messages and lemlist leads for a batch have tests against the simulated services only.

## Record 8: batches in a real HubSpot, lemlist and Slack

One execution about 10 leads, then one about 25, then one about 100, each recovered on the command line with `plan`,
`approve` and `apply`.

- Date: 2026-12-30. Code: `v0.4.0-64-gc891bc5`. Run by [the batch
  lab](../../examples/recovery-lab/README.md#one-batch-about-10-25-or-100-leads).
- n8n 2.50.21 (real, self-hosted). One HubSpot developer test account, one lemlist campaign (a draft without steps),
  one private Slack channel.
- Made-up leads at `example.com` only. No email was sent. Nothing was deleted.
- Machine-readable, with the outcome of every lead: [three
  runs](validation/2026-12-30-n8n-2.50.21-batch-hubspot-lemlist-slack.json).

| | 10 leads | 25 leads | 100 leads |
|---|---|---|---|
| After a failed request the workflow | goes on | stops (n8n's default) | goes on |
| Expected: each lead ends as its case demands, nothing twice | **pass**, 10 of 10 | **pass**, 25 of 25 | **pass**, 100 of 100 |
| Found at first: complete, can be recovered, a person has to look | 3, 6, 1 | 0, 23, 2 | 38, 57, 5 |
| In the end: complete, left to a person | 6, 4 | 17, 8 | 87, 13 |
| Changes written by Dexraflow | 18 | 91 | 159 |
| The same change written twice for a lead | 0 | 0 | 0 |
| Process killed (`SIGKILL`) and started again | not tried | 6 times | 5 times |
| Rounds of `plan` and `apply` | 1 | 2 | 2 |
| From the first plan to nothing left, with all waiting | 3 min 33 s | 18 min 22 s | 38 min 15 s |
| Requests to HubSpot, lemlist, Slack, n8n | 261, 149, 17, 63 | 1,224, 743, 102, 276 | 2,829, 1,560, 164, 415 |
| Refused for too many requests | 0 | 0 | 0 |

**What was mixed.** Requests that arrived, that were refused (429, 503), that arrived without an answer, and that
never arrived, for all five kinds of change. Contacts that a person changed before the plan and after the approval,
leads that opted out, a value the policy does not allow, and an address that is in the batch twice.

**What was left to a person, on purpose.** In the run with 100: two leads changed before the plan and two after the
approval, one opt-out, one value that is not allowed, two with the same address, and five whose task, lead or message
may have been made but is not there.

**The kills.** Right after the answer to a write (8 times: update, owner, two tasks, two leads, two messages) and
right before a write (3 times: task, lead, message). The next `apply` went on with the other leads each time. After a
kill the new process does not know whether the request went out. In the 8 cases where the change was there, it was
found and not made again. In the 3 cases where the request had never left, the task, lead or message was not there. It
was left to a person, with what would have come after it, and not sent: Dexraflow cannot tell this from a request that
is still on its way.

**How it was checked.** A script that uses none of Dexraflow's code read HubSpot, lemlist and Slack after each run,
and compared the values, owner, task, lead and message of every lead with what its case demands. Each lead had a title
and a region of its own, so a value that went to the wrong lead would have been seen. A third script then counted
everything in the accounts, also from the three earlier runs below: 294 contacts, 281 tasks, 237 leads and 241
messages, exactly what was there before plus what should have been added.

**Repeated operations.** No write was repeated. Reads are, by design: Dexraflow looks again before every write. About
10% of all requests (496 of 4,968 with 100 leads) asked again for settings that had not changed: the owners, the
campaign and the opt-out of the whole domain. That costs time and is safe.

**Two series.** The same three runs had passed on `v0.4.0-61-g566be69`. A review then found mistakes in unusual
workflows, which were corrected, so all three were repeated. n8n's records of the first series gave the same answers
with both versions.

Limits of this record:

- One day, one account of each service, one n8n on the same computer. At most 100 leads, not the 1,000 that a policy
  can allow.
- The lab injected all failures between n8n and the services. No service refused, delayed or limited a request by
  itself.
- In n8n the steps were HTTP Request nodes, in one straight line behind the list. Loops, pages, merges and Code nodes
  were tried in simulation only.
- One process at a time. Several workers on one batch were tried in simulation only.
- The campaign was a draft: whether lemlist would have sent the right email was not tried.
- `apply` took about 20 to 27 seconds for each lead. Real leads can have more tasks and a longer history.

## Compared with n8n's own retry

Same failure, same data, in record 1 on the real HubSpot. The [benchmark](benchmark.md) compares more
cases, all simulated.

| Case | n8n's retry | Dexraflow |
|---|---|---|
| The task was made, but its answer was lost | **2 tasks** | 1 task, no write |
| The job title was corrected after the failure | **Put the old title back** | Kept it. Only the missing owner and task are still proposed |

Two cases show that it can happen, not how often. The time a person saves was not measured.
