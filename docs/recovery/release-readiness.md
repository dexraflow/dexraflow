# Is the server ready for a first customer?

> **Today: no.** The parts are written and tested with simulated services on one computer (level 2 of [five](validation.md#levels)). It was never deployed, and no customer has used it.

One list for everything between today and a controlled pilot with one customer. A box is ticked only for what was shown, and the line says where. What is planned, assumed or written in a document stays open.

**Three gates, in this order.** Each needs a yes of its own from the owner of the server, and none follows from the one before:

1. **A test environment** in a cloud. It costs money and has a public address. Made-up leads and test accounts only.
2. **A pilot that only reads.** A customer's real tools. It finds and plans, and [the lock](server.md#the-lock-on-writing) keeps it from writing.
3. **A pilot that writes**, after all fifteen security requirements were shown in that very environment.

## Before gate 1: the program

| | What | Where it is shown |
|---|---|---|
| [x] | Recovery of leads, single and in batches, at HubSpot, lemlist and Slack test accounts | [validation record](validation.md), level 3 |
| [x] | The server with its database, signed approvals, a worker that was killed, on the same test accounts | [record 11](validation.md), level 3, on one computer, with a made-up login and without the way out |
| [x] | Logins in the browser, projects by invite, API keys, connections, policies, plans, in a real browser | `test_server_journey.py`, `test_server_console*.py`, simulated |
| [x] | Each of the fifteen requirements has tests | [security record](security.md), simulated |
| [x] | Nothing is written for a customer without the record of all fifteen | `test_server_lock.py`, simulated |
| [x] | API, SDK, command line, console, worker and database agree on names, fields and states | `test_server_contract.py`, `test_server_story.py` |
| [x] | An upgrade of the database keeps what is there, and a part of the earlier version does nothing any more | `test_server_schema.py`, and once by hand |
| [x] | All of it together, once more at the end | [record 12](validation.md#record-12-the-server-for-a-pilot-simulated), simulated |
| [x] | The oldest allowed and the newest versions of all libraries, PostgreSQL 14 and 17 | once, on one computer. CI holds PostgreSQL 17 from now on |
| [x] | The image is built, starts, does a job, survives the loss of its database, and ends cleanly | The CI job "server image" with `docker/test-server.sh`. It was green on 2027-01-01 on [the part before the last](https://github.com/dexraflow/dexraflow/pull/127), and runs for every change |
| [ ] | The one browser test that failed once is explained | **Not explained.** For about 36 seconds the browser, the test or its database stood still. It never came back. If it does, CI keeps what the browser and the server showed |
| [ ] | Every change since the last release is reviewed, merged and released | |

## Before gate 1: people and accounts

| | What | Who |
|---|---|---|
| [ ] | A yes to the costs, with an amount at which the cloud warns | owner |
| [ ] | Two separate accounts at the cloud, one for the test and one for the pilot, with a second factor | owner |
| [ ] | Two people who keep the list of approvers and the record of the requirements. Neither approves for a customer | owner |
| [ ] | A login service with sign-up off, a client for the console and one for the command line | owner |
| [ ] | An app at HubSpot for the test and another for the pilot, with three scopes and no more | owner |
| [ ] | The two names and their certificate | owner |

## Before gate 2: shown in the test environment

| | What | Why only there |
|---|---|---|
| [ ] | The two stores refuse to change or delete an entry before its time, also for an administrator (S11, S15) | the lock is the cloud's |
| [ ] | The API's role cannot open a customer's key (S2) | the rights are the cloud's |
| [ ] | The API and the worker reach nothing outside but through the way out (S6) | the wall is the network's |
| [ ] | A login in the console and one on the command line, with the real login service (S4) | it was made-up until now |
| [ ] | A login at the real HubSpot, renewed after more than 30 minutes, and withdrawn (S8) | it was made-up until now |
| [ ] | The numbers of senders and of requests behind the real load balancer (S10) | |
| [ ] | No key and no marked value of a lead in any log, backup or copy (S3, S9) | |
| [ ] | The database, its backups and the stores are encrypted, looked at in the cloud and not in a file (S12) | the encryption is the cloud's |
| [ ] | One restore and one change to the standby, both during work, with the time they took (S12) | |
| [ ] | A key, a login and an approval of the test do nothing in the pilot, and the other way round (S14) | needs two real environments |
| [ ] | Ten made-up leads from start to end, and 25 while a new version is started | |
| [ ] | Every alarm arrives once | |
| [ ] | Stopping everything, and how long that takes | |
| [ ] | The last run of all of this uses the image and the sizes of the pilot | |

## Before gate 2: the customer

| | What |
|---|---|
| [ ] | The customer is named, with one workflow, and knows that this is a pilot |
| [ ] | An agreement on data: which values are kept, where and how long, who can see them, and how they are deleted. For customers in the EU also a contract on processing. **This is for a lawyer** |
| [ ] | How many days the journal and the audit copy are locked. **Nobody can shorten it later** |
| [ ] | Who confirms that two projects belong to one company (S7) |
| [ ] | HubSpot's warning about an app that is not reviewed was explained beforehand, and also that the consent covers more than Dexraflow uses |
| [ ] | Whom the customer calls when something is wrong, and when somebody answers |
| [ ] | The [way from the invitation to the first plan](onboarding.md) was walked once with somebody who had not seen it before |
| [ ] | Slack and lemlist: only what their terms allow. Slack cannot be connected on a server for others |

## Before gate 3: writing

| | What |
|---|---|
| [ ] | At least two weeks of only reading. For each plan somebody wrote down whether they would have approved it, and why not |
| [ ] | No plan was wrong in that time, or its cause was found and corrected, and the two weeks began again |
| [ ] | Each of S1 to S15 was shown **in the pilot's own environment**, and stands in the record with its day, a name and the proof |
| [ ] | The keepers put the record there, and somebody else switched it on |
| [ ] | The customer's approver has a key of their own, compared on the phone, and is on both lists |
| [ ] | A workflow of HubSpot that a change could start is known and agreed |
| [ ] | The first write is one lead, with both sides watching. Then five, then a batch |

**What stops the pilot at once:** a write that nobody approved, a value that is not the one in the plan, something made twice, anything of another customer seen, or a job whose end nobody can explain. Take the record away, or `dexraflow-server pause`. Then find out why, before anything goes on.

## Known limits that a first customer accepts, or not

- An approval that is taken back while a request is leaving comes too late for that one change. The next is not sent.
- An answer that never came is not sent again. The lead is `uncertain`, and a person has to look.
- That whoever asked for a plan does not approve it is checked by the API alone, and has to be switched on (`four-eyes`).
- A restore can lose up to the last minutes of the database. What was approved and written in them is known from the journal, and everything is held until a person has looked.
- An admin cannot add colleagues. The operator of the server does it.
- One way out in one place: when it is gone, nothing is repaired until it is back.
- HubSpot has announced ends of support for addresses that Dexraflow uses: the associations of version 4 in 2027, the others of version 3 later in the same year. They have to be changed before a pilot runs that long.
- [What the server does not do](server.md#what-it-does-not-do) has the rest.

## After the pilot has begun

Every week: the alarms of the week, the jobs without a clear end, how many plans were rejected and why, the cost, and one look at the record. After each new version: does what it changes touch one of the fifteen? Then that one has to be shown again, and until then its line comes out of the record. The same holds after a restore, and after a move to another database, account, region, key or store: the record knows a server only by its number, and goes on fitting. [The rule](server.md#the-lock-on-writing).
