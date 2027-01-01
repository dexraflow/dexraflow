# What was tested on what

The one report about `dexraflow recovery`, state of **2026-12-31**. It first says what holds now. The [records](#the-records)
behind it follow, from 2026-12-29 on, as they were written.

**In short.** On test accounts of HubSpot, lemlist and Slack, with a real self-hosted n8n and made-up leads only, recovery
worked for one lead, across all three tools, and for batches of 10, 25 and 100 leads. In the batches the process was killed 31 times.
Dexraflow wrote no change twice in any run. It found failed runs by itself, also ones that n8n calls successful. A batch of 10 went through a server on the
same computer, with a signed approval. **Nothing was tried with real leads, nobody runs the server for customers, and no email was ever sent.**

- [Levels](#levels)
- [Integrations](#integrations)
- [Capabilities](#capabilities)
- [Results](#results)
- [Speed and requests](#speed-and-requests)
- [What is not solved](#what-is-not-solved)
- [Commits, and how to run it again](#commits-and-how-to-run-it-again)
- [The records](#the-records)

## Levels

"It works" can mean very different things, so every claim here has a level:

| Level | Meaning |
|---|---|
| 1. Implemented | The code exists, with unit tests |
| 2. Simulation-validated | Works against simulated services with injected faults |
| 3. Real-service validated | Works against the real service, in a test environment, and the outcome was checked there |
| 4. Pilot validated | Works in someone's daily use |
| 5. Production qualified | Proven over time, with monitoring and support |

**Nothing is at level 4 or 5.** Level 3 means one test account of each service, on one to three days.

**Which record is which kind of evidence.** A result with simulated services is never counted as one with real services, and neither says that Dexraflow is ready for production.

| Kind | Records | What was real | What it cannot say |
|---|---|---|---|
| Simulation (level 2) | 7, 9, 12, the first run of 1, all unit tests, the [benchmark](benchmark.md) | At most n8n. HubSpot, lemlist and Slack were stand-ins that we wrote | How the real services behave |
| Partly real (level 3 for the service named) | 4: Slack. 5: lemlist | That service and n8n. HubSpot was a stand-in | Anything about HubSpot |
| Real services (level 3) | The second run of 1, and 3, 6, 8, 10, 11 | n8n, and each service that the record names, with test accounts and made-up leads | Real leads, other accounts, daily use, load |
| Pilot, production (levels 4 and 5) | **none** | | |

Record 2 looked at a real n8n alone. In records 8, 10 and 11 the runs with simulated services are named as such, and do not count for level 3.

## Integrations

| Service | Tested on | What it is used for | Level | Not tried |
|---|---|---|---|---|
| n8n | 2.50.21, self-hosted, one process | Reading executions. Dexraflow never writes to n8n | **3** | n8n Cloud, queue mode, other versions, n8n's own HubSpot node |
| HubSpot | One developer test account | Reading contacts, history, owners and tasks. Writing properties, the owner, a follow-up task | **3** | A production account, a second account, HubSpot workflows that react |
| lemlist | One trial team, one draft campaign without steps | Finding a lead, adding a missing one, respecting opt-outs | **3** | A campaign that is running. Sending email |
| Slack, bot token | One private channel | Finding a message, sending a missing one | **3** | Public, long or busy channels |
| Slack, incoming webhook | A stand-in for the sender | Alerts when a step keeps failing | 1 | Any real channel |

Two pairs are easy to mix up:

- **A Slack alert is not a recovered Slack message.** An *alert* (`detect --notify`) tells your team that a workflow step keeps failing. It
  names no lead, and Dexraflow does not check that it arrived. A *recovered message* is the one your workflow should have sent
  about one lead. It needs an approval, is sent once, and is read back. Only the second was tested on a real Slack.
- **Being in a campaign is not getting an email.** Dexraflow adds a missing lead to a lemlist campaign and finds it there. The test campaign was a
  draft without steps, so lemlist sent nothing. Whether, when and what lemlist sends afterwards was **not tested**, and Dexraflow does not check it.

## Capabilities

"Last on real services" is the newest code with which it passed there. `db39d8d` is `main` of 2026-12-31, with the corrections of all reviews. It ran with
10 leads that went as planned. What was corrected for rare failures was tried in simulation only: see [record 11](#record-11-through-a-server-again-with-the-code-on-main).

| Capability | Level | Last on real services | Record | Where it ends |
|---|---|---|---|---|
| Read executions and batches of n8n | **3** | `db39d8d` | 1, 6, 8, 10, 11 | |
| Read n8n's own retries, crashes and loops | **3** | earlier code | 2, 7 | Only read, nothing was written behind them. With `c891bc5` from recorded answers of a real n8n, in unit tests |
| Tell a lost answer from a request that never arrived | **3** | `db39d8d` | 1, 4, 5, 6, 8, 10, 11 | The lab lost the answers, not the services |
| Set contact properties, and read them back | **3** | `db39d8d` | 1, 6, 8, 10, 11 | Text properties |
| Number and custom properties | 2 | never | | |
| Dates and multi-select properties | not tested | never | | Do not use them yet: HubSpot may store them in another form, and a correct write then looks failed |
| Assign the owner | **3** | `db39d8d` | 1, 6, 8, 10, 11 | One owner |
| Create the follow-up task | **3** | `db39d8d` | 1, 6, 8, 10, 11 | One kind of task |
| Send a missing Slack message | **3** | `db39d8d` | 4, 6, 8, 10, 11 | One channel, no threads |
| Add a missing lead to a lemlist campaign | **3** | `db39d8d` | 5, 6, 8, 10, 11 | A draft campaign |
| Delivery of a campaign's emails | not tested | never | | Outside of what Dexraflow does |
| One recovery across HubSpot, lemlist and Slack | **3** | `db39d8d` | 6, 8, 10, 11 | One policy |
| Hold back the lead and the message until the contact is right | **3** | `db39d8d` | 6, 8, 10, 11 | Owner and task are not held back |
| Each lead of a batch by itself, up to 100 | **3** | `0ac1ef0`, 10 leads: `db39d8d` | 8, 10, 11 | One worker, a workflow in one straight line |
| Batches with loops, pages, merges or Code nodes | 2 | never | 7 | |
| Batches of more than 100 leads | 2 | never | 7 | 1,000 in simulation |
| Go on after the process was killed | **3** | `db39d8d` | 8, 10, 11 | On the same computer |
| Find failed runs without being asked | **3** | `db39d8d` | 10, 11 | One policy. Runs that n8n calls failed, and runs that it calls successful where a request was refused |
| Notice that a successful run did not reach its goal, for a reason that n8n's record does not show | 2 | never | | Only what a policy names is looked at |
| Read together, for speed ([how](design.md#reading-together)) | **3** | `db39d8d` | 10, 11 | Off by default |
| Several workers on one plan | **3** | `d1cad52` | 1, 4, 5, 6 | Four threads of one process |
| Several workers on one batch | 2 | never | | Three threads of one process |
| Two Dexraflow processes at the same moment | 1 | never | | The lock is in the code, but was only tried with threads. Not for several computers |
| Keep the value a person has changed | **3** | `db39d8d` | 1, 6, 8, 10, 11 | The change was made through the API. A missing owner and task are still added |
| Respect an opt-out in lemlist | **3** | `db39d8d` | 5, 8, 10, 11 | Opt-outs made through the API |
| Respect an opt-out in HubSpot, or of a whole domain in lemlist | 2 | never | | |
| Refuse an account, channel or campaign that is not allowed | **3** | `d1cad52` | 3, 4, 5, 6 | |
| Alert: count the failures of a step and word the message | 2 | never | | Simulated n8n and HubSpot |
| Alert: send it to Slack | 1 | never | | The tests replace the sender |
| Ledger in PostgreSQL | **3** | `db39d8d` | 10, 11 | PostgreSQL 14 on the same computer, 10 leads |
| API, worker, Python SDK | **3** | `db39d8d` | 10, 11 | All on one computer, with `--local`, 10 leads. A login that the lab made up |
| Approval signed by a person's SSH key, checked before each write | **3** | `db39d8d` | 10, 11 | A key that the lab made. None, a cancelled and an expired approval wrote nothing |
| Another worker goes on after one was killed | **3** | `db39d8d` | 10, 11 | One kill, right after a task was made |
| Several customers in one installation | **3** for one refusal | `db39d8d` | 10, 11 | A second customer saw nothing and could not apply. Two customers with accounts of their own: simulated only |
| Server's way out (proxy), a real login service, connections over the internet | 2 | never | | Not used in records 10 and 11 |
| Hosted service | does not exist | | | |

**What was not repeated on the newest code.** Records 1, 3, 4, 5 and 6 ran on earlier commits, and the engine changed a lot since then. After them
only batches ran on real services. The scenarios of records 1, 4, 5 and 6 passed again on `c891bc5` with a real n8n and **simulated** services
([record 9](#record-9-all-labs-again-on-the-newest-code)), record 3 was not repeated. So for the newest code these are at level 2:

- a lost answer to Dexraflow's own request, and a refusal of it,
- HubSpot not readable after a write,
- a later n8n run about the same lead,
- a wrong key, and an account, channel or campaign that is not allowed,
- another address in HubSpot,
- four workers at once,
- a lead or a message that somebody removed.

## Results

### One lead, and one lead in several tools

| What | Real services | Passed | Failed | Blocked | Record |
|---|---|---|---|---|---|
| One lead, HubSpot | n8n, HubSpot | 14 of 18 | 0, after one part was run again | 4: Slack and lemlist came later, and there are no tenants | 1 |
| Slack messages | n8n, Slack | 10 of 10 | 0 | 0 | 4 |
| lemlist leads | n8n, lemlist | 11 of 11, in the second run | 0 | 0 | 5 |
| HubSpot, lemlist and Slack in one recovery | all four | 9 of 9 | 0 | 0 | 6 |

The first lemlist run failed in all eleven scenarios, because lemlist did not behave as documented. Record 5 says what was corrected.

### Batches

| | 10 leads | 25 leads | 100 leads |
|---|---|---|---|
| Ended as expected | 10 | 25 | 100 |
| In the end complete | 6 | 17 | 87 |
| Left to a person on purpose | 4 | 8 | 13 |
| Changes written | 18 | 91 | 159 |
| Properties, owners, tasks, leads, messages | 3, 5, 5, 3, 2 | 10, 23, 23, 18, 17 | 31, 36, 34, 30, 28 |
| Written twice | 0 | 0 | 0 |

"As expected" is not "recovered": a lead that opted out ends as expected when nobody adds it. Details: [record 8](#record-8-batches-in-a-real-hubspot-lemlist-and-slack).
The same leads ended in the same way in all later runs, with newer code, with faster reading and through a server: [record 10](#record-10-found-by-itself-read-together-and-through-a-server).

### Killed and started again

| | What was done | Result |
|---|---|---|
| `SIGKILL` right after the answer to a write, 8 times | Update, owner, 2 tasks, 2 leads, 2 messages | Found on the service, not written again |
| `SIGKILL` right before a write, 3 times | Task, lead, message | Not there, and left to a person: Dexraflow cannot know that it was never sent |
| An error raised in the same process (records 1, 4, 5, 6) | One time each | The next `apply` only read |

These are the 11 kills in the last series of record 8, all on real services. The first series had the same 11. After each one the same command went on with the other leads.
Record 10 has 19 more, of the same kinds and with the same results. Of these, 2 were workers of a server. Record 11 has 1 more, a worker again.

### Written twice

| Record | Changes Dexraflow wrote on real services | Twice |
|---|---|---|
| 1 | 18 counted, and those of scenario 12, which were not | 0 |
| 4 | 6 messages | 0 |
| 5 | 6 leads | 0 |
| 6 | 25 counted, and the 5 of a01 | 0 |
| 8, last series | 268 | 0 |
| 8, first series | 268 | 0 |
| 10 | 413 | 0 |
| 11 | 18 | 0 |

Checked on the services, not only in Dexraflow's own list. On the same HubSpot, n8n's own retry made a second task in
[one of two cases](#compared-with-n8ns-own-retry). **This is no promise of "exactly once"**: HubSpot and Slack have no key against a second request.

### Who opted out

- **lemlist, real:** nobody who had opted out was added: 1 in record 5, 8 in the batches of record 8 (1, 2 and 1 in each series), 9 in those of record 10 and 1 in record 11. The sales channel was not told
  about those in the batches either. Their contact was still corrected in HubSpot. A script without Dexraflow's code confirmed it.
- **lemlist, real:** a lead that a person had removed was not put back (record 5).
- **Not on a real account:** HubSpot's own "unsubscribed from all email", a whole domain on lemlist's list, and a click on an unsubscribe link. The first two are tested in simulation.
- Dexraflow looks before it adds a lead. Who opts out later is up to lemlist.

### Order, and what depends on what

The order is fixed: properties and owner, then the task, then the lead, then the message. **The lead and the message wait** until everything before
them is right. The owner and the task do not wait: when a person changed a property, Dexraflow keeps that value and still adds a missing owner and task.

| On real services | What happened | Record |
|---|---|---|
| The lab refused the lead in lemlist's place (403) | HubSpot was repaired, **nobody was told** in Slack | 6, a05 |
| The answer about the lead was lost | The message was sent only after the lead had been found | 6, a03 |
| The contact had another address in HubSpot | No lead, no message | 6, a07 |
| Only the last two were missing | Nothing was written to HubSpot | 6, a02 |
| A person had changed the contact | Their value was kept. Owner and task were still added. No lead and no message for it, and the other leads went on | 8 |
| The process was killed before the lead was added | No message for that lead | 8 |

## Speed and requests

Measured on test accounts, with all of Dexraflow's waits. It says nothing about time saved, which was not measured. The batches ran twice in record 8, and the table shows
the last series. The first one, on an earlier version, took 3 min 20 s, 18 min 35 s and 46 min 42 s, so expect the times to vary.

| | One lead, three changes in HubSpot | One lead, five changes in three tools | 10 leads | 25 leads | 100 leads |
|---|---|---|---|---|---|
| Time | about 20 s | 39 s for `apply` | 3 min 33 s | 18 min 22 s | 38 min 15 s |
| `apply` for each lead and round | | | 22 s | 27 s | 22 s |
| Requests in all | about 40, HubSpot only | not counted | 490 | 2,345 | 4,968 |
| HubSpot | about 40 | | 261 | 1,224 | 2,829 |
| lemlist | | | 149 | 743 | 1,560 |
| Slack | | | 17 | 102 | 164 |
| n8n | | | 63 | 276 | 415 |
| Most in one second: HubSpot, lemlist, Slack, n8n | | | 3, 5, 2, 8 | 3, 6, 2, 8 | 3, 5, 2, 8 |
| Refused for too many requests | 0 | not counted | 0 | 0 | 0 |

- The times of the batches are from the first `plan` until nothing was left, with the kills and the second round. n8n's own 25, 28 and 295 seconds are not in them.
- `apply` sent about 28 to 35 requests to HubSpot and 13 to 18 to lemlist for each lead and round: it looks again before every write, and reads every write back.
  A lead that needed a second round counts twice. For each different lead, `apply` took 22, 33 and 23 seconds.
- "Most in one second" is over any stretch of one second. It was counted from the lab's request log, which is not in the repository.
- About 10% of the requests with 100 leads asked again for settings that had not changed.
- **With `DEXRAFLOW_READ_TOGETHER=1`** the same batches took 1 min 53 s, 8 min 49 s and 18 min 28 s, about half, with 465, 2,034 and 4,534 requests and the same results.
  One series on one evening: [record 10](#record-10-found-by-itself-read-together-and-through-a-server).
- A [custom script](benchmark.md) needs about a quarter of the requests, in simulation. It got as many cases right, 6 of 8. In the other two it wrote something
  wrong or twice. Dexraflow got one of those right and left the other to a person, and it also left one to a person that the script got right.

## What is not solved

**Not tried at all**

- Real leads, daily use, a production account, a second account of any service.
- Whether lemlist sends the right email after a lead was added. A running campaign, or one that launches leads by itself.
- Alerts in a real Slack channel.
- n8n Cloud, n8n in queue mode, versions other than 2.50.21.
- n8n's own HubSpot node. Its Slack and lemlist nodes ran in one scenario each, always with a made-up key that was refused. All other steps were HTTP Request nodes.
- Two Dexraflow processes at the same moment on one SQLite file. Several workers of a server on real services.
- A server that is not on the same computer, with a real login service, its proxy, or more than 10 leads.
- Dates and multi-select properties.
- An opt-out in HubSpot, and an unsubscribe link.

**Tried in simulation only**

- Batches with loops, pages, merges or Code nodes, more than 100 leads, several workers on one batch.
- A service that slows down, limits or refuses requests by itself. The lab injected every 429, 503, lost answer and outage, and the 403 of record 6.
- The scenarios named under [Capabilities](#capabilities), with the newest code.

**Cannot be solved here, by the services' design**

- No "exactly once". HubSpot and Slack offer no key against a second request, and HubSpot has no conditional update: a change in the moment between the
  last look and the write is overwritten.
- After a kill, a task or a message that is not there stays with a person, also when it was never sent: a second request could make two. A lead does too, but by
  choice. lemlist would refuse a second one, but somebody may have removed the lead on purpose.
- n8n keeps no result of the other leads when a step stops at an error. What may have been made for them is left to a person.

**Limits of Dexraflow today**

- The command line: one computer, one SQLite file. Two computers do not know of each other. The approver's name is not a login, and whoever can write to the file can forge an approval.
- The [server](server.md) is in development, and has [limits of its own](server.md#what-it-does-not-do). Its console, logins, key service, restore and all it needs to run for others are at **level 2**: [what is tested, and what is still to show](security.md).
- One HubSpot account, one campaign and one channel for each policy.
- **There is no undo.** Property values can be put back by hand from the plan.
- n8n deletes finished runs after 14 days by default. After that, a lead that a person removed can be proposed again.
- Runs that n8n does not save are not seen.
- After a lost answer, a value that another integration wrote counts as Dexraflow's.
- Leads are done one after the other. An approval of 30 minutes is enough for about 65, and with faster reading it should be for about twice as many.
- One row without an address can hold back a whole batch when a Merge comes before the list. A Merge that joins two leads into one item cannot be seen.
- **More mistakes are likely in unusual workflows.** Every review of batches found some, the last one too, each time in rarer ones.

More: [what is guaranteed and what is not](README.md#what-is-guaranteed-and-what-is-not), the [limits of the design](capabilities.md#limits-of-the-design), and
the limits under each record.

## Commits, and how to run it again

Pull requests are squashed, so most tested commits are not in the history of `main`. All can be fetched from their pull request.

| Record | Commit that was tested | Pull request | On `main` as | Is the engine the same there? |
|---|---|---|---|---|
| 1, simulated | `a0298b28d7cfd635ee34a014a722012cc87d0b65` | [100](https://github.com/dexraflow/dexraflow/pull/100) | `e21830f` | yes |
| 1, real | `dd07137b24b4bf5ef5170cf976c2a08ca44bba9a` | 100 | `e21830f` | yes |
| 4 | `6b75e1c7753003724f3b5073102ec2ca05862318`, the lab came right after it | [105](https://github.com/dexraflow/dexraflow/pull/105) | `bec8ac8` | yes, only the simulator changed |
| 5 | `c480bb682be9e046cf1d3de99c2ecaa15f8515f9` | [106](https://github.com/dexraflow/dexraflow/pull/106) | `52eda76` | no: one check was made stricter, see record 5 |
| 6 | `d1cad5247d249d1313f39869b71bfdfcb1d1e494` | [107](https://github.com/dexraflow/dexraflow/pull/107) | `e7e732a` | yes |
| 7, the lab with 5 leads | `78ed9a75315e11c5521656ceed68fc4ffd48a7f0` | [108](https://github.com/dexraflow/dexraflow/pull/108) | with pull request 108 | no: later reviews corrected it |
| 8, first series | `566be698b3e82c576b960acb7d6241c91795015e` | 108 | with pull request 108 | no: see record 8 |
| 8, last series, and 9 | `c891bc5b076cc732e7696eb34ea79177a19e6a2c` | 108 | with pull request 108 | no: corrected after the reviews before the merge, with simulated tests only |
| 10, a and b | `cb516f4125d510276541b3fdf0c3d32a8d421e31` | [111](https://github.com/dexraflow/dexraflow/pull/111) | `9402f5e` | yes |
| 10, c, d, e | `f8d4036587969179b17670e88df5de7df07f69c1`, `f5726fcfeff5c8216054d856706d5fbecc98fd9c`, `0ac1ef0fd1045d345526221be819901a52ffb040` | [116](https://github.com/dexraflow/dexraflow/pull/116) | | corrected afterwards, see record 10 |
| 10, f and g | `a850ccdfaeb9b8c7cd31aee78c7e07dcd07318fa`, `a886adbce39b8944b5d33e615697ea5ff5503a7b` | [116](https://github.com/dexraflow/dexraflow/pull/116) | | corrected afterwards, see record 10 |
| 11 | `db39d8d` | [117](https://github.com/dexraflow/dexraflow/pull/117) | `db39d8d` | yes, it ran on `main` |
| 12, simulated | `37cc5a2` | the last part of the server for a pilot | | yes, only documents came after it |

Records 2 and 3 have no commit: they looked at n8n and HubSpot, before record 1.

```bash
git clone https://github.com/dexraflow/dexraflow.git && cd dexraflow
git fetch origin refs/pull/108/head && git checkout c891bc5b076cc732e7696eb34ea79177a19e6a2c
python3 -m venv .venv && . .venv/bin/activate      # Python 3.10 or newer
python -m pip install -e ".[dev]"
python -m pytest -q                                                  # 1,884 tests, no account needed. 5 are skipped with this install
DEXRAFLOW_LOAD_LEADS=1000 python -m pytest tests/test_recovery_batches.py -k large
```

The instructions for the batch lab came one commit later, so read them [here](../../examples/recovery-lab/README.md) and not in that checkout.

With an n8n on the same computer and [its two keys](../../examples/recovery-lab/README.md#with-a-simulated-hubspot), everything else simulated. One exception: in the Slack and lemlist
labs, n8n asks the real Slack or lemlist once with a made-up key, and is refused. For these two, `N8N_ADMIN_KEY` also needs `credential:create` and `credential:delete`.

```bash
python examples/recovery-lab/lab.py                                  # record 1, and the 5 leads of record 7. Its 100: --batch 100
python examples/recovery-lab/slack_lab.py                            # record 4
python examples/recovery-lab/lemlist_lab.py                          # record 5
python examples/recovery-lab/three_lab.py                            # record 6
python examples/recovery-lab/batch_lab.py --size 10                  # record 8. Then 25, then 100
```

On real test accounts, first set up the [test environment](test-environment.md). **These write, and most of it stays there
until you delete it.** `slack_lab.py` deletes one of its own messages, `lemlist_lab.py` removes one or two of its own leads, and the lemlist and batch labs put one or two
of their own made-up addresses on lemlist's unsubscribe list. Read [what each lab does](../../examples/recovery-lab/README.md) first.

The labs do not read a `.env` file. Export in the same shell what the lab needs: `N8N_API_URL`, `N8N_API_KEY`, `N8N_ADMIN_KEY`, `HUBSPOT_ACCESS_TOKEN`,
`SLACK_BOT_TOKEN`, `LEMLIST_API_KEY`, `ALLOWED_WRITE_PORTALS`, `ALLOWED_WRITE_CHANNELS`, `ALLOWED_WRITE_CAMPAIGNS`.

```bash
python examples/recovery-lab/lab.py --hubspot real --account <test account id> --owner <owner id>
python examples/recovery-lab/slack_lab.py --slack real --channel <channel id>
python examples/recovery-lab/lemlist_lab.py --lemlist real --campaign <campaign id>
python examples/recovery-lab/lemlist_lab.py --lemlist real --campaign <campaign id> --remove <its .leads.json file>   # three_lab.py needs an empty campaign
python examples/recovery-lab/three_lab.py --real --account <test account id> --owner <owner id> --channel <channel id> --campaign <campaign id>
python examples/recovery-lab/batch_lab.py --size 10 --real --account <test account id> --owner <owner id> --channel <channel id> \
  --campaign <campaign id> --earlier <the .leads.json files of earlier runs>
```

The labs check their results themselves. For batches, `batch_check.py` does it without Dexraflow's code. The scripts that counted everything in the accounts
once more, in records 1, 4, 5, 6 and 8, are not in the repository, and neither are the thirteen workflows and the four generators of record 7. No test and no CI job starts any of this.

# The records

What was run on which day. The results, and the files with every scenario, are as they were on that day. Only pointers to later records
were added, in records 1, 4, 5 and 7, and the checks at the end of record 7 were brought up to date. A later record can overtake an earlier one:
"blocked" and "not supported" in record 1 were true on 2026-12-29.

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

### The review before the merge

After the last real run, an independent review went through the whole change once more, on simulated services only. It tried about 636 ways to crash
or disturb a batch, some by really killing the process, and about 52,800 generated workflows. It also compared 1,900 single-lead results with `main`.
No lead was written twice, none got a value of another, and nothing was called done that was not. All single-lead results were the same.

It confirmed nine smaller mistakes. Eight are corrected, each with a test: what the approver of a batch is told about one lead (five), a crash or a switched-off
step that all leads share (two), and a workflow label from before batches that was refused (one). The ninth is a documented limit: a loop that can be
entered in two ways. The corrections change what is shown and which leads are proposed, not how something is written. They were **not** run on real services.

Two more independent reviews, of these corrections, found one serious mistake, made partly by them, and that its first repair was not enough. A retry in n8n keeps the results
of the steps that worked, next to the workflow of today. When a step was switched off, replaced, or no longer set to "Execute Once" in between, the old results were read as
today's workflow describes them. Leads could then get each other's values proposed, in that step and in the ones behind it, and an approval would have written them. Now such
a retry is not taken apart at all: nothing is proposed for it, and the reason names the step that was changed, or the one behind a changed link. A step that stopped the
execution and was repaired before the retry has no old result, so it is no obstacle, unless an earlier run of it kept one, in a loop or when two ways lead to it, or it was set to go on after an error. Settings
such as "Retry On Fail" and "On Error" can be changed. Each case has a test that fails without the correction. That n8n keeps the old results next to the changed workflow was read from its
records and was not tried again on a real n8n for this. One limit is known: when n8n shows nothing of one execution in a chain of retries, and the clocks of its
servers differ by more than the time between them, a change can be missed.
The review before the merge found the same kind of mistake in the ways between the steps: when somebody turned an IF round, moved the outputs of a Switch, or added a link past it before
the retry, a lead that the workflow had sent elsewhere was proposed for the correction, with its own values. Now results from before a retry are followed only on the ways they went then.
This holds for one lead too, also when the IF, Switch or Filter that decided was taken out or renamed before the retry: a second review found that this case was still missed. It was tested in simulation only.
One limit is known for a retry of one lead: a step that was switched off when it ran, and was switched on before the retry, counts as missing and is proposed. With several leads this is refused.

Three smaller mistakes were corrected too: a message with an extra line called "Lead", a list of leads that was cut off without a count, and wrong words in this report.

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

## Record 9: all labs again on the newest code

- Date: 2026-12-30. Code: `v0.4.0-64-gc891bc5`. n8n 2.50.21 (real, self-hosted). **HubSpot, lemlist and Slack were simulated.**
  Only n8n itself asked the real Slack and the real lemlist once each, with a made-up key, and was refused.
- Machine-readable: [all four labs](validation/2026-12-30-n8n-2.50.21-all-labs-simulated-final-code.json).

| Lab | Result |
|---|---|
| One lead, HubSpot | 14 of 18 passed. 3, 4 and 5 are in the labs below, and 17 is blocked: there are no tenants |
| Slack messages | 10 of 10 passed |
| lemlist leads | 11 of 11 passed |
| HubSpot, lemlist and Slack | 9 of 9 passed |

It says that batches broke nothing in the scenarios of records 1, 4, 5 and 6. It says nothing new about the real services.

## Record 10: found by itself, read together, and through a server

- Date: 2026-12-30 and 31. Same n8n, HubSpot test account, lemlist draft campaign and private Slack channel as in record 8. Made-up leads at `example.com` only.
  No email was sent. Nothing was deleted.
- Machine-readable, with the outcome of every lead: [seven runs](validation/2026-12-31-n8n-2.50.21-batch-together-and-server.json).

| | a | b | c | d | e | f | g |
|---|---|---|---|---|---|---|---|
| Leads | 10 | 25 | 10 | 25 | 100 | 10 | 10 |
| Code | `cb516f4` | `cb516f4` | `f8d4036` | `f5726fc` | `0ac1ef0` | `a850ccd` | `a886adb` |
| How | command line | command line | command line | command line | command line | **server** | **server** |
| Reads together | no | no | yes | yes | yes | yes | yes |
| Who found the run | named by hand | named by hand | **`detect`** | **`detect`** | **`detect`** | **the server** | **the server** |
| n8n called the run | successful | failed | **successful** | failed | **successful** | **successful** | **successful** |
| Ended as expected, nothing twice | **pass** | **pass** | **pass** | **pass** | **pass** | **pass** | **pass** |
| In the end complete, left to a person | 6, 4 | 17, 8 | 6, 4 | 17, 8 | 87, 13 | 6, 4 | 6, 4 |
| Changes written by Dexraflow | 18 | 91 | 18 | 91 | 159 | 18 | 18 |
| Killed (`SIGKILL`) | 0 | 6 | 0 | 6 | 5 | 1 | 1 |
| First plan to nothing left | 3 min 13 s | 16 min 41 s | 1 min 53 s | 8 min 49 s | 18 min 28 s | 9 min 16 s | 9 min 18 s |
| Requests to HubSpot, lemlist, Slack, n8n | 261, 149, 17, 51 | 1,224, 743, 102, 248 | 226, 168, 19, 52 | 982, 759, 104, 189 | 2,404, 1,708, 166, 256 | 300, 252, 27, 85 | 300, 252, 27, 85 |
| Refused for too many requests | 0 | 0 | 0 | 0 | 0 | 0 | 0 |

**What a and b say.** The engine was prepared for a server: the same rules, called from one place by the command line and by a program. The results are those of record 8.

**What c, d and e say.** `detect` found the execution without its number, and `plan` made the same plans. In c and e n8n had called the run successful, because the workflow goes on
after a failed request: the refused requests are in n8n's record. With `DEXRAFLOW_READ_TOGETHER=1` the batches took about half the time of record 8. That is one run of each
size, on other hours than record 8, so expect other times.

**What f and g say.** The API, the worker and a PostgreSQL 14 ran as processes of their own on the computer of the lab. The server found the run by itself. A program used the Python SDK.
The approval was signed with an SSH key on the approver's side and checked by the worker before each write. Before the right approval, six things were tried on the real accounts, and none wrote anything:

| What was tried | Answer |
|---|---|
| Apply without an approval | `not_approved` |
| Another customer asks for the batch | `not_found` |
| Another customer applies it | `not_found` |
| Somebody without the role of an approver approves | `role_missing` |
| Apply with an approval that had run out | taken, and every plan ended as `expired` without a write |
| Apply after the approval was taken back | `not_approved` |

Then the batch was approved again, and the worker was killed with `SIGKILL` right after a task had been made. A second worker took over when the lease of the first had ended
(180 seconds, which is part of the longer time), found the task and did not make it again. The journal outside of the database had 4 batches, 18 requests that were sent, and 7 cancellations.
No key and no address of a lead was in the logs.

**How it was checked.** As in record 8, by a script without Dexraflow's code, after each run. A second script then counted everything in the accounts: 481 contacts, 462 tasks, 391 leads and
388 entries in the Slack channel, exactly what was there before plus what these seven runs should have added. No address, lead or message was there twice.

**Corrected in between.** Independent reviews found mistakes in unusual workflows and in rare failures of the database, and most corrections were reviewed again. So a to f ran on code that was corrected
afterwards, and only g on code with nearly all corrections.

**After g** nothing more was run against the real services for this record; [record 11](#record-11-through-a-server-again-with-the-code-on-main) came later. Two more corrections were made first. Then the whole server was reviewed once more, and after that the corrections from this review. A second reviewer
confirmed most of what was found, about 40 mistakes. None of them let anything be written without a valid approval, and nothing was written twice. The most serious ones: a short failure of the database ended a
batch, or cost one interrupted lead after the other; one customer could hold up the others with a policy that takes long to read; an account could be used although its connection was exchanged while the key was
being checked; and in rare drawings a second task was proposed and the plan did not say so. They are corrected, or named as a limit in [server.md](server.md). All 2,706 tests pass with that, those of the recovery
on SQLite, on PostgreSQL and with faster reading. This is simulated only, and the last corrections had no further review. **Each review so far has found something.**

Limits of this record, besides those of record 8:

- The server ran with `--local`: everything on one computer, no proxy between the worker and the services, no TLS, and a login service that the lab made up.
- 10 leads, one worker at a time, one customer with accounts. The second customer had none.
- An execution was found that had a refused request in it. A run in which nothing was refused and something is missing all the same was tried in simulation only.
- The kill was tried once in each run. What a server does when its database, its disk or its journal fails was tried in simulation only.

## Record 11: through a server again, with the code on `main`

- Date: 2026-12-31. The batch of 10 of record 10, run g, once more: the same lab, n8n, HubSpot test account, lemlist draft campaign and private Slack channel, with new made-up leads at `example.com`.
  No email was sent. Nothing was deleted. One of the made-up addresses was put on lemlist's unsubscribe list, as in the earlier runs.
- Kind of evidence: **real services, level 3**, on test accounts. Not a simulation, and not a qualification for production: no real lead, no customer, no load, one computer.
- Why: after g, about 40 mistakes were corrected or named as a limit, and since then nothing had run against the real services.
- Machine-readable, with the outcome of every lead: [run h](validation/2026-12-31-n8n-2.50.21-server-on-main.json).

| | g, for comparison | h |
|---|---|---|
| Code | `a886adb` | `db39d8d`, on `main` |
| Who found the run | the server | the server |
| n8n called the run | successful | successful |
| Ended as expected, nothing twice | **pass** | **pass** |
| In the end complete, left to a person | 6, 4 | 6, 4 |
| Changes written by Dexraflow | 18 | 18 |
| Killed (`SIGKILL`) | 1 | 1 |
| First plan to nothing left | 9 min 18 s | 9 min 19 s |
| Requests to HubSpot, lemlist, Slack, n8n | 300, 252, 27, 85 | 300, 252, 27, 85 |
| Refused for too many requests | 0 | 0 |

The six things of record 10 that must not write anything were tried again before the right approval, with the same answers, and none wrote anything. The next worker found the task of the one that was killed and
did not make it again. No key and no address of a lead was in the logs. The same run had passed with simulated services right before.

**How it was checked.** As in record 10. The second script counted 491 contacts, 472 tasks, 398 leads and 394 entries in the Slack channel: what was there before plus 10, 10, 7 and 6. No address, lead or message
was there twice.

**What it says, and what not.** The corrections broke nothing in a run like this one. It does not show that they work: most are about a database, a journal or a connection that fails, or about unusual workflows, and
nothing of that happened here. All limits of record 10 hold: everything on one computer, a made-up login, one worker at a time, one customer with accounts.

## Record 12: the server for a pilot, simulated

- Date: 2027-01-01. Code: `37cc5a2`, with all ten parts of the server for a pilot.
- Kind of evidence: **simulation, level 2**. n8n was real. HubSpot, lemlist and Slack were stand-ins, the login was made up, and everything ran on one computer. **Nothing of this ran in a cloud or for a customer.**
- Why: the server got logins, projects, connections, a console, a way out and a lock for writes since record 11. None of that has met a real service yet.

| What ran | Result |
|---|---|
| The whole test suite, Python 3.13, PostgreSQL 14 | 3,929 tests, none failed or skipped |
| The server's tests, Python 3.11 | 1,465 tests, none failed, 4 skipped |
| The tests of the recovery with its ledger in PostgreSQL | 1,570 passed, 11 skipped |
| The start of all programs, as the image does it, without Docker | passed: they start, do a job, lose their database and get it back, and end cleanly. 13 secrets were in no log |
| The guide "Start one on your computer", step by step | every command ended with 0 |
| The batch of 10 leads of record 11, through the server | **pass** |

The batch ended as in record 11: 6 leads complete, 4 left to a person, 18 changes written, nothing twice, one worker killed on the way. The six things that must not write anything wrote nothing.
Machine-readable: [the run](validation/2027-01-01-n8n-2.50.21-server-for-a-pilot-simulated.json). What is still missing for a first customer stands in [is it ready?](release-readiness.md)

## Compared with n8n's own retry

Same failure, same data, in record 1 on the real HubSpot. The [benchmark](benchmark.md) compares more
cases, all simulated.

| Case | n8n's retry | Dexraflow |
|---|---|---|
| The task was made, but its answer was lost | **2 tasks** | 1 task, no write |
| The job title was corrected after the failure | **Put the old title back** | Kept it. Only the missing owner and task are still proposed |

Two cases show that it can happen, not how often. The time a person saves was not measured.
