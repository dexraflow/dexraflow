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
| Reading HubSpot contacts, history, owners, tasks | **3** | A HubSpot developer test account |
| Refusing a write to an account that is not allowed | **3** | The same account |
| Writing properties, owner and task, and reading them back | **3** | The same account: two text properties, one owner, one kind of task |
| A whole recovery | **3** | Real n8n and the same account, made-up contacts |
| Dates, numbers, multi-select and custom properties | 2 | Simulated HubSpot |
| n8n Cloud, n8n in queue mode, other n8n versions | 1 | Not tried |
| Sending a missing Slack message, and finding it again | 2 | Simulated Slack, after Slack's documentation. No real workspace yet |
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
| 3 | Missing downstream notification | **blocked** | Slack was not a recovery destination then. It is now, on a simulated Slack only |
| 4 | Missing outreach enrollment | **blocked** | No outreach connector |
| 5 | Duplicate enrollment | **blocked** | No outreach connector |
| 6 | Lost successful response | pass | HubSpot had the values, so they were not written again |
| 7 | Lost unsuccessful response | pass | Proven missing after the settle time, then written once |
| 8 | Worker crash | pass | Broken off right after the first write. The next `apply` only read |
| 9 | Concurrent manual update | pass | Refused, the newer value kept |
| 10 | Newer workflow execution | pass | Refused while it was still running, and after it |
| 11 | Batch failure | pass | Reported as not supported, nothing proposed |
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

## Compared with n8n's own retry

Same failure, same data, in record 1 on the real HubSpot. The [benchmark](benchmark.md) compares more
cases, all simulated.

| Case | n8n's retry | Dexraflow |
|---|---|---|
| The task was made, but its answer was lost | **2 tasks** | 1 task, no write |
| The job title was corrected after the failure | **Put the old title back** | Kept it. Only the missing owner and task are still proposed |

Two cases show that it can happen, not how often. The time a person saves was not measured.
