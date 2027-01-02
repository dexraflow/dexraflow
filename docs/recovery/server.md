# A Dexraflow server (in development)

> **Status: in development.** Batches of 10 made-up leads went through an earlier version of this server on one computer to test accounts of HubSpot, lemlist and Slack ([records 10](validation.md#record-10-found-by-itself-read-together-and-through-a-server) and [11](validation.md#record-11-through-a-server-again-with-the-code-on-main)).
> **The way out, a real login service, the login in the browser, HubSpot's login, projects of one's own, the console, the key service, the journal in S3, the daily work and the restore came after that, and were tested with simulated services only.** The same holds for several customers
> and workers. It never ran in a cloud, and nobody runs one for customers. The [fifteen security requirements](security.md) say what is tested and what is still to show. The command line does the same work today without a server.

The server runs the same recovery engine as the command line, for several people. A program asks with an API key, a person in the browser. A person approves, by signing the plan on their own computer.

| Part | Command | What it holds |
|---|---|---|
| API and console | `dexraflow-server api` | the half of the worker's key that locks, a login for the database that cannot begin a write |
| Worker | `dexraflow-server worker` | the half that opens, its own list of approvers |
| Way out | `dexraflow-server egress` | a login for the database that can only ask whether an n8n address belongs to any customer. It lets the others reach public addresses over https only |
| Daily work | `dexraflow-server daily` | runs once a day and ends |

- [Start one on your computer](#start-one-on-your-computer)
- [The console](#the-console)
- [Use it from Python](#use-it-from-python)
- [Connect HubSpot with a login](#connect-hubspot-with-a-login)
- [Failures are found without anybody asking](#failures-are-found-without-anybody-asking)
- [Stop something](#stop-something)
- [Each day](#each-day)
- [The lock on writing](#the-lock-on-writing)
- [After the database was put back](#after-the-database-was-put-back)
- [Run it for others](#run-it-for-others)
- [What it does not do](#what-it-does-not-do)

Two guides beside this one: [from the invitation to the first plan](onboarding.md), for a customer of a server, and [is it ready for a first customer?](release-readiness.md), for whoever runs one.

## Start one on your computer

You need PostgreSQL 14 or newer, OpenSSH 8.1 or newer, and `pip install "dexraflow[server] @ git+https://github.com/dexraflow/dexraflow.git"`. The package is not on PyPI yet.

1. Make the four users of the server in PostgreSQL. `DEXRAFLOW_OWNER_DSN` is the login of whoever may make users and tables. The passwords need at least 16 characters:

   ```
   DEXRAFLOW_OWNER_DSN=... DEXRAFLOW_API_PASSWORD=... DEXRAFLOW_WORKER_PASSWORD=... DEXRAFLOW_EGRESS_PASSWORD=... DEXRAFLOW_AUDIT_PASSWORD=... dexraflow-server users
   ```

2. Every command from here on is written down with the name of who runs it. Then make the tables and the files:

   ```
   export DEXRAFLOW_STAFF="Sam Sample" DEXRAFLOW_OWNER_DSN=... DEXRAFLOW_ENVIRONMENT=local
   dexraflow-server init ./dexraflow-server
   export DEXRAFLOW_JOURNAL=./dexraflow-server/journal DEXRAFLOW_APPROVERS=./dexraflow-server/approvers.json DEXRAFLOW_WORKER_PUB=./dexraflow-server/worker.pub
   ```

   Give `worker.key` and `approvers.json` to the worker alone.

3. Add a customer and people. `--subject` is the person's number at your login service:

   ```
   dexraflow-server customer "Example"
   dexraflow-server person 1 "Sam Sample" --issuer https://login.example.com --subject 1234 --role viewer --role approver --signing-key sam.pub
   dexraflow-server approver 1 1 --signing-key sam.pub
   dexraflow-server person 1 "Jo Placeholder" --issuer https://login.example.com --subject 5678 --role viewer --role operator --role admin
   dexraflow-server key 1 2 "our program" --role viewer --role operator
   dexraflow-server allow 1 hubspot 12345678
   ```

   `person` and `approver` change two different lists. An approval counts only when both have the key, so let two people do it.

4. Start `dexraflow-server api --local` and `dexraflow-server worker --local`, each with its settings:

| Setting | API | Worker | Way out | What it is |
|---|---|---|---|---|
| `DEXRAFLOW_API_DSN`, `_WORKER_DSN`, `_EGRESS_DSN` | its own | its own | its own | The login at the database. The password can stand apart, as `DEXRAFLOW_API_PASSWORD` and so on |
| `DEXRAFLOW_WORKER_PUB` | `worker.pub` | | | |
| `DEXRAFLOW_WORKER_KEY` | **never** | `worker.key` | | Several with `:` between them, the newest first |
| `DEXRAFLOW_APPROVERS` | | `approvers.json` | | |
| `DEXRAFLOW_JOURNAL` | yes | yes | | |
| `DEXRAFLOW_ENVIRONMENT` | yes | the same | | `local`, `test` or `production`, as at `init` |
| `DEXRAFLOW_LOGIN_ISSUER`, `_AUDIENCE`, `_CLIENT_ID` | yes | | | Your login service, the name of this API there, and the client id of `dexraflow login`. The address has to be letter by letter the one that the service puts into its tokens: some end with `/` (Auth0), and then `--issuer` of `person` needs it too |
| `DEXRAFLOW_LOGIN_CLIENTS` | if you like | | | The only clients whose tokens count. Without it, all of that service with the right audience |
| `DEXRAFLOW_CONSOLE_CLIENT_ID`, `_SECRET` | for the console | | | A client of its own at the login service |
| `DEXRAFLOW_HUBSPOT_CLIENT_ID`, `_SECRET` | for HubSpot's login | the same | | Your app at HubSpot |
| `DEXRAFLOW_EGRESS` | with a login service or HubSpot's login, unless `--local` | yes, unless `--local` | | The address of the way out: port 8711 for the worker, and the one of `--api-port` for the API |
| `DEXRAFLOW_TEST_ACCOUNTS` | only for `test` | the same | | `hubspot:12345678,n8n:n8n.example.com` |
| `DEXRAFLOW_QUALIFICATION` | only for `production` | the same | | [The record](#the-lock-on-writing) without which nothing is written, a file or `s3://...` |

A test server uses the accounts on its list and no other. A server for customers has no such list, and neither starts without saying which one it is. API and worker also do not start when the database, the journal and the worker's key are not of the same server.

With `--local`, for one customer on this computer, n8n may be at `http://localhost`, the worker needs no way out, and Slack can be connected. Without it Slack cannot: whether its terms allow this is not confirmed.

## The console

It stands at `/console/` of the API. At your login service, register a confidential client with the redirect address `<your address>/auth/callback`. It has to use PKCE, and its client id must differ from the audience.
Access tokens have to end within 24 hours. The login service sees to a second factor: Dexraflow does not ask for one.

| Role | What it can do there |
|---|---|
| Viewer | see plans, jobs, policies, connections and the history |
| Operator | look at an execution, apply an approved plan, stop a job |
| Admin | connect tools, write policies, make and turn off keys |
| Approver | reject a plan or batch, take an approval back, or put a closed proposal away. **Not approve** |

**Nobody can approve in the browser.** The page shows what would change and the command to approve it, because only the approver's own computer has the key that signs. Where Dexraflow may write, and who is an approver, is set by the operator of the server.

- **A project of one's own.** `dexraflow-server signup invite` lets somebody with an invite (`dexraflow-server invite "for whom"`) make a project and become its admin. `signup open` lets anybody who can log in, and `signup off` nobody. It begins with `off`.
- **API keys** belong to whoever makes them, have only roles that this person has, last 1 to 366 days (90 when nothing is said), and are shown once. When the answer got lost, a key can be there that nobody has seen: turn it off in the list.
- **A new version of a policy closes the open plans of the old one.** The page says how many before it is stored. The next look proposes anew what is still undone, when the execution is of the last 24 hours and nobody decided about any of its leads. The leads of the other closed plans stand on the overview under *Needs a person*, until somebody asks for a new plan. To switch a policy off is a decision: a plan that is closed by that is not listed, also not after the policy is switched on again. What was approved or sent before, and needed a person, stays listed. When the answer is an error, store the same again: that closes what the first try left open. When a colleague stored another version while you wrote, nothing is stored: you see theirs and choose.
- A text that is not stored is kept as long as the tab is open, also when the session ends: sign in in a new tab, come back, and go on.
- **The overview** says what waits for an approver, what was approved and not applied, and what needs a person. What needed a person and was corrected by hand leaves it after the next look at its execution, if the policy still covers that change. A newer plan takes the place of an older one only for the changes that it holds itself, or that it says somebody made in the meantime. A plan that waits stays until its 24 hours are over, or until an approver rejects it. Then nothing brings it back. What *needs a person*, and for how long:

  | The plan | Is listed until |
  |---|---|
  | *uncertain*: it was sent, and nobody knows whether it was written | a look finds that very change right, or somebody approves or rejects a plan that holds that change, **after** this one became uncertain. A newer plan that only names it under *Not fixed by this plan* settles nothing. After 90 days its values are removed, and the plan with them from this list |
  | *failed*, or approved and then closed or run out | a look finds it right, a newer plan takes its place, or somebody approves or rejects another plan with the same change after this one had ended |
  | *no longer fit*, and nobody had approved it | the same, or the policy does not cover the change any more, only looks (`read_only`) or is switched off, or an approver **puts it away**. That ends it as rejected, with a line in the audit log. It takes older plans along only when nobody had approved them either, and only for the changes for which it was listed itself. What somebody had approved, and what is uncertain, stays listed. A plan that had run out of its 24 hours, or that a newer one replaced, is not listed and cannot be put away |

  What was said before does not count: when a policy has two names for a while, each makes a plan, and a no to the second one says nothing about a first one that is lost later. Nobody can take an *uncertain* plan off the list by hand. In these cases no new plan with its change comes, so nobody can decide about one either. Then the plan leaves the list only when a look finds all of its changes right, or when its values are removed after 90 days:

  - when what was lost is something new: a task, a lead for a lemlist campaign or a Slack message. Dexraflow never proposes to make it a second time. When it is there, or a person makes the task by hand, the next look finds it,
  - when the attempts that the policy allows (`max_attempts`) are used up,
  - after the database was [put back](#after-the-database-was-put-back): what began before that is not repaired any more,
  - when the rule for the change was taken out of the policy: no look asks about that change until the rule is back,
  - when a person set the value to something else on purpose: no look will find it right, and Dexraflow does not write over it,
  - when the policy was switched off or has another name now: only a look with the old name counts, also when one with the new name finds all right. Switch the old one on, look, and switch it off again,
  - when n8n does not have the execution any more: no look can find anything. By itself n8n deletes old executions after some time, so look before that.

- All tabs of a browser have one login. When somebody else signs in, a tab that still shows the first person does nothing more for them, and says so.
- A session ends after an hour without a request, and after 12 hours at most. A page about a job asks by itself, and stops when nobody did anything there for 15 minutes. Signing out ends the session here, not at the login service.
- A request without an answer is given up after 45 seconds. Nobody knows then whether it arrived. Press the button again: it sends the same request, not a second one.

## Use it from Python

```python
from dexraflow.client import Dexraflow

dx = Dexraflow("https://dexraflow.example.com", api_key=...)
found = dx.recovery.plan(policy="lead-handoff", execution="8812").wait()
print("To approve:", found.approve_with)
```

A person looks at the whole plan and signs it:

```
dexraflow login --server https://dexraflow.example.com
dexraflow recovery approve RB-7 --remote
```

Then `dx.recovery.apply("RB-7").wait()`. **A finished job does not mean that every lead is recovered**: look at the `status` of each.

`dx.policies.store(text, instead_of=3)` stores a text only when version 3 is still the newest one. Without `instead_of` the last one who stores wins.

## Connect HubSpot with a login

Without an app of your own at HubSpot, an admin connects it with a service key, or with the token of a private app that is there already: HubSpot lets nobody make new private apps since October 2026. Service keys were not tried with the server yet. With an app, they log in at HubSpot, see which account was opened, and say yes to it:

1. Make an app at HubSpot (today a project of [its command line tool](https://developers.hubspot.com/docs/apps/developer-platform/build-apps/create-an-app)) with the redirect address `<your address>/connect/hubspot/callback` and the scopes `crm.objects.contacts.read`, `crm.objects.contacts.write` and `crm.objects.owners.read`. HubSpot adds `oauth` by itself.
2. Give its client id and secret to the API and the worker.
3. Whatever stands in front of the API must not log the query of that address: it holds a code.

This follows HubSpot's documentation, and was **not tried at the real HubSpot**. One login reads and writes: HubSpot has no separate one for reading. How many accounts can install an app that is not in HubSpot's marketplace is limited by HubSpot.

**Removing it.** When an admin disconnects HubSpot, the worker withdraws the login there too, also while the customer is paused. It tries five times in about an hour and a half. Then it forgets the login, and the job says when somebody has to remove
Dexraflow by hand, at HubSpot under Settings, Integrations, Connected apps. **By hand is also the only way** after `release`, `remove-customer` and `restored`, and for a login that another login or a key took the place of.

**What failed before an account was connected is not proposed**, because nobody here knows what was done about it since. A retry counts by its first execution. A new key for the same account does not change that moment.

## Failures are found without anybody asking

A stored policy is looked at every 15 minutes, and within about a minute after n8n sends an event to `/v1/executions/events`. After a look that took too long the next one comes an hour later. With `mode: approval_required`, what can be corrected becomes a plan that waits for an approver. With `read_only` there is no plan, and
`only_seen` says how many leads are undone. Nothing is approved or written by itself. `dx.policies.list()` says under `last_look` when that was, whether something went wrong, under `for_a_person` what no plan can correct, under
`failed_elsewhere` which [steps that the policy does not cover](README.md#steps-that-the-policy-does-not-cover) failed, with n8n's error, and under
`missing_fields`, when there is one, which [field the policy left out](README.md#each-field-by-itself) because the step in n8n did not give it at all, and under
`refused_before_the_list` how many items were refused before they were on the list of leads: check in n8n that no lead is missing there. With
[`check_successful`](README.md#runs-that-n8n-calls-successful) the runs that n8n calls successful are checked too. A step that is [not due for a lead](README.md#a-step-that-is-done-only-for-some-leads) counts as fine: no plan, and nothing for a person. `dx.recovery.get(...)` names it under `not_due`. With
[`expect_run_every_hours`](README.md#a-workflow-that-stopped-running) the look also says, as `quiet`, that the workflow did not run, or that this cannot be told. Without it `quiet` is only filled when n8n shows no execution at all of the policy's `workflow.id`, which is often a wrong id: then nothing was checked. What the look found is shown beside it.

The event is a hint and never evidence: it only makes the next look come earlier. It needs a key with the role `events`, which can do nothing else. `operator` alone is not enough. In n8n it is an *HTTP Request* step in the workflow for errors, with the numbers of the execution and of the workflow as n8n shows them:

```
curl -X POST https://api.example.com/v1/executions/events \
  -H "Authorization: Bearer $DEXRAFLOW_API_KEY" -H "Content-Type: application/json" \
  -d '{"execution": "4711", "workflow": "aBcD1234"}'
```

`202` says that it arrived, and `404` that no policy of this project that is switched on is for this workflow.

## Stop something

| What | How |
|---|---|
| One approval | `dx.recovery.reject("RB-7")` with the login of an approver, or in the console |
| A person, their sessions, keys, jobs and approvals | `dexraflow-server person-off 1 2`, then `dexraflow-server approver 1 2 --remove` |
| Some of a person's rights | `dexraflow-server roles 1 2 --role viewer` |
| An API key | in the console, or `dexraflow-server key-off 1 3`. Its job ends before the next lead |
| A customer | `dexraflow-server pause 1`. A batch ends after the lead it is at, and goes on after `resume` |
| Writes to one account | `dexraflow-server forbid 1 hubspot 12345678`, or disconnect it. A batch ends after the lead it is at |
| Approving what one asked for oneself | `dexraflow-server four-eyes 1 on`. It also covers the plan that a look makes in place of one that was closed, lapsed or put away, but not when the policy has another name by then |
| A customer for good | `dexraflow-server remove-customer 1 --yes-delete "Example"`. When it ends with an error, run it again until it ends without one. Take its approvers off the list too. Let an admin disconnect HubSpot first, so that the login ends there |

What takes something away is written to the journal before it is done. When that is not possible, the command fails and nothing changed. When the answer of the journal or of the list of approvers got lost, the command says that it does not know: run it again until it ends without an error.
A lead is never left half done for a stop: once something of it was written it is done to its end, also when it has to wait for some minutes in between. Before its first change the job asks once more. A lead that ends there keeps its approval, unless the use was noted already: then it ends as failed and needs a new plan.
When an account has to go to another customer: `dexraflow-server release hubspot 12345678`. When two customers are one company and share an n8n: `dexraflow-server company 1 2`.

## Each day

Run `dexraflow-server daily` once a day. It closes what was interrupted long ago, takes the values of leads out of what ended more than 90 days ago (`--days`), and copies the audit log to `DEXRAFLOW_AUDIT_COPY`.
What was done stays known, so that it is not done again. It needs the logins of the worker and of `dexraflow_audit` (`DEXRAFLOW_AUDIT_DSN`), and not that of the owner. `dexraflow-server audit-check` compares the audit log with its copy, and ends with 1 when a line was changed, taken out or put in between. It cannot see
a line that the owner of the database adds at the end, after the last copy.

**One contact**: `dexraflow-server forget 1 <number of the contact at HubSpot>` takes its values out everywhere. Remove it from HubSpot and n8n first, or the next look brings them back. It ends with 1 and names each job that still reads leads, and each plan that a worker still has to close: run it again until it ends with 0. For a customer who is paused that waits until they are resumed.

## The lock on writing

**A server for customers (`DEXRAFLOW_ENVIRONMENT=production`) writes to no service of a customer until all [fifteen security requirements](security.md) are recorded as shown on this very server.** Finding, looking and planning work without that.
`approve` and `apply` are refused with 409 and the reason `writes_off`, the console says so in place of the command to approve, and `GET /v1/project` and `GET /v1/me` have `"writes": false`.

`DEXRAFLOW_QUALIFICATION` names the record, for the API, the worker and the commands of the staff. People write it, no part of the server does:

```json
{
  "server": "<the server's number>",
  "requirements": {
    "S1": {"on": "2027-01-15", "by": "Kim Keeper", "evidence": "where the proof is"},
    "S2": {"on": "2027-01-15", "by": "Kim Keeper", "evidence": "where the proof is"}
  }
}
```

1. `dexraflow-server qualification --template > qualification.json` prints an empty one with the number of this server and all fifteen, S1 to S15.
2. Show each requirement on this server, and fill in the day (in UTC), who looked and where the proof is.
3. Put it where `DEXRAFLOW_QUALIFICATION` says. `dexraflow-server qualification` shows what counts and what is missing. It ends with 0 only when all fifteen count, with 1 when not, and with 2 when the command itself failed. It needs the login of the worker, not that of the owner.

- A key that does not belong there or comes twice, a day in the future, an empty name or proof, or the number of another server: it does not count, and the command says what is wrong.
- **The worker decides, and believes neither the API nor the database.** It reads the record anew before it opens anything for writing, before each lead and right before each change, like its list of approvers. Take the record away, and writing stops without a restart, also in the middle of a batch. What was approved stays so until the approval ends, and a new job goes on with it.
- When the record cannot be read, nothing is written. The job is tried again for about half an hour. Once the use of an approval is noted, right before the first change of a lead, only the running job may go on with it: before each change it asks again up to four times, in half a minute or more, and then this lead ends as failed and needs a new plan.
  The same goes for the journal and the list of approvers, which can lie in the same store, and when HubSpot is busy or away and does not say whose a new token is. Only when nobody knows whether the use was noted, nothing is tried again.
  Waiting makes no approval last longer: a plan whose approval ended meanwhile is not applied. When HubSpot says how long to wait, the tries can take longer than half an hour. Before the first change a job does not wait when HubSpot refuses the token, says that it is for another account, or gives no new one, or when another worker has been renewing the login for a minute: it ends. When HubSpot falls silent after the first change of a lead, this lead ends as failed and the job ends with it. The other leads of the batch stay approved, and a new job goes on with them.
- **The record knows the server by its number only, and the number stays when what is under it changes.** So take the record away *first*, show the requirements that the change touches again, enter their new day and proof, and only then put the record back. The program does not notice any of these:
  - a move to another database service, account, region, key service or store (of the journal, the copy of the audit log, the list of approvers or the record itself);
  - an upgrade that touches one of the fifteen;
  - a [restore](#after-the-database-was-put-back): the old record goes on fitting.
- What had left before is still read back and noted, over connections that cannot write. For that alone `apply` is taken while the lock is on.
- It holds back what a plan writes. Withdrawing a login at HubSpot that an admin removed works all the same.
- API and worker need the right to read the record, and no right to change it. **Whoever can change it, or the settings of the worker, can switch writing on.** The program does not see whether a proof is true.
- A `test` server writes only to the accounts in `DEXRAFLOW_TEST_ACCOUNTS`, and a `local` one to those of its one customer. Neither has a record, and with `DEXRAFLOW_QUALIFICATION` they do not start: whoever sets it there takes the server for another one.

## After the database was put back

A backup also brings back access that was taken away, and forgets what was sent since. The server notices it by its journal, and then does nothing for anybody.

1. `dexraflow-server restored` repeats what the journal knows, turns every API key off, ends every session and login, closes the open plans and pauses every customer. A plan of which something was sent since the backup ends as *uncertain*, and stands on the overview of its customer: the journal knows that it was sent, and nobody knows how it ended. Each of its changes that the database does not know to be done is shown as unknown, never as not attempted. Look into the services yourself. It stays listed until a look finds all of it right, or for 90 days. When it does not end with 0, run it again. Give nothing back by hand before the last run: the next one takes it away.
2. Compare people, roles and accounts with what should be there.
3. `dexraflow-server checked` ends the hold. Connect the accounts again, make new keys, and let each customer go on with `dexraflow-server resume 1`.

The server keeps its number, so the [record of its requirements](#the-lock-on-writing) still fits. It opens nothing by itself: everything is held until `checked`, every customer is paused until `resume`, and no approval from before counts. `dexraflow-server qualification` names what was shown before the restore.
So take the record away before `checked`, show again what the restore touches, S12 above all, and put it back with the new days and proofs before the first `resume`.

What began before the restore is not repaired any more. A plan that was made after the backup is gone, also when something of it was sent: the overview cannot name it. Logins at HubSpot that were removed since the backup have to be removed there by hand. **Do not run `restored` on a server that is well**: it does all of this there too.

## Run it for others

`docker/server.Dockerfile` describes one image for all parts. The image runs as a user without rights and needs one folder it can write to, `/work`. For each pull request it is built, and `docker/test-server.sh` starts all parts from it with a database, in a network without a way to the internet: it sends requests, stops the database, freezes the worker and ends the programs. **It has not run in a cloud yet.**

| Setting | What it is |
|---|---|
| `DEXRAFLOW_LISTEN` | The address to listen on. Without it, only this computer. Anything else needs `DEXRAFLOW_PUBLIC_URL` and `DEXRAFLOW_PROXIES` |
| `DEXRAFLOW_PUBLIC_URL` | The https address of the server, for example `https://app.example.com`: the console, the login in the browser and HubSpot's way back. Without the next setting, also for programs. The server answers to no other name |
| `DEXRAFLOW_API_URL` | An address of its own for programs and the command line, for example `https://api.example.com`. Another name, and not only another port. Not with `--local` |
| `DEXRAFLOW_PROXIES` | The networks of what stands in front and ends TLS. Only what they say about a sender is believed |
| `DEXRAFLOW_LOGIN_HOSTS` | For the way out: the servers of your login service. Start it with `dexraflow-server egress --api-port <port>`, and the API can reach these and HubSpot through that port, and nothing else |
| `DEXRAFLOW_KMS_KEY`, `AWS_REGION` | A key at the key service of AWS in place of the worker's key file (needs `[server,aws]` in place of `[server]` at the installation) |
| `DEXRAFLOW_JOURNAL`, `DEXRAFLOW_APPROVERS`, `DEXRAFLOW_AUDIT_COPY`, `DEXRAFLOW_QUALIFICATION` | `s3://...` in place of a file |
| `DEXRAFLOW_HEARTBEAT` | A file that the worker touches between its steps. `dexraflow-server health worker` reads it |

- **Network.** The API and the worker may reach the database, the way out and the services of the cloud, and nothing else. The program cannot see to that.
- **Two names.** With `DEXRAFLOW_API_URL` each name does its own work only, so that what was stolen or set up for one is no use at the other. The one for programs answers `/v1/` with an `Authorization` header, and `/v1/login`, which
  `dexraflow login` asks first. It has no page, reads no cookie and sets none. The one for people has the console, and refuses a request with an `Authorization` header with a text that names the other address (421, `other_address`). Both names
  lead to the same program, whose limits count them together, and both answer `/healthz`. Each answer tells a browser to come back by https only, for a year. On the command line it is
  `dexraflow login --server https://api.example.com`, and an n8n that sends events sends them there too. At HubSpot and at the login service the ways back stay at the name for people. Whoever changes a server from one name to two tells everybody:
  logins and programs have the old address.
- **Database.** On another computer only over a checked connection: `sslmode=verify-full` with `sslrootcert`. Not through a pooler that changes the connection between two transactions: the locks do not hold there.
- **It writes nothing at first.** See [the lock on writing](#the-lock-on-writing).
- **The key of the key service.** The API may only make data keys (`kms:GenerateDataKey`), the worker may also open them (`kms:Decrypt`).
- **The journal in S3.** The bucket keeps versions and is locked against deleting. A lock alone is not enough: the rights have to refuse writing over an object, and deleting it.
- **In front of the API** only a load balancer may stand that passes on whole requests: the API does not limit connections that send nothing. It answers at `/healthz` only when it has read the whole journal, so give it more time at its start than that takes.
- **A stop.** After SIGTERM the API answers what it has taken for up to 25 seconds. It ends with 0 when every request that arrived whole had its answer, and with 1 when one was cut off: whoever sent that one looks what became of it. Half an upload does not count.
- **`health` says that a part runs, not that all is well.** Set an alarm on lines with ` ERROR `, and on the absence of `the worker is at work`, which comes every 5 minutes.

**Exchange the worker's key:** make a new pair in a new folder (`python -c "from pathlib import Path; from dexraflow.server.vault import make_key; make_key(Path('new'))"`), give the worker both files with the new one first. Then
`export DEXRAFLOW_WORKER_PUB=new/worker.pub`, which stays so for every command of the staff from now on, and run `dexraflow-server upgrade --new-worker-key`. It refuses a key that counts already, and says since when it does. When it is not known whether the new key was noted, run it again: when it then says that the journal names this key already, it was. Then
give the API the new `worker.pub`, start both again, run `dexraflow-server reseal 1` for each customer (with both files in `DEXRAFLOW_WORKER_KEY`, the new one first), and once more after 30 minutes. It locks only with the key that the journal names, and changes nothing with the old file alone or in front. It names each connection that it cannot open and ends with 1. Take the old key away only when it ended with 0 for every customer.
A key at the key service cannot be exchanged for another one yet, and `upgrade` refuses it. That AWS renews it each year changes nothing. Do not delete the old one.

**From an earlier version:** the order counts.

1. Stop the API and the worker, and make a backup. There is no way back to the earlier version but this backup.
2. Run `dexraflow-server users` with all four passwords, as [above](#start-one-on-your-computer): the first version had only two users. `upgrade` refuses while one is missing.
3. Run `dexraflow-server upgrade`, and start the parts of the new version. A part of the earlier version that was forgotten gets no rows any more: its API answers 401, its worker writes nothing. Its `dexraflow-server` still works as the owner, so remove it.
4. The approvers run `pip install --upgrade --force-reinstall "git+https://github.com/dexraflow/dexraflow.git"` and log in again. API keys, policies, connections, the history and plans that wait stay. What was approved before the upgrade and not applied yet does not count any more: an approver takes the approval back in the console, or the worker does when somebody starts it, without a write. Then ask for the plan again, and approve the new one.
5. A server with `production` writes nothing any more until it has [its record](#the-lock-on-writing). If it has one already and the upgrade touches one of the fifteen, take the record away before step 1 and show those again.

## What it does not do

- It does not promise "exactly once", and has no undo. [The limits of the engine](README.md) hold here too.
- A journal in a file can be put back or replaced. Every part of the server that had read it then refuses until it is started again. A part that starts afterwards cannot know. On a server for others it has to be a store in which nothing can be changed or deleted.
- The journal only grows. Each cancellation is noted, also one that comes twice (only a policy that is stored or switched off again within two minutes does not repeat them), so an approver can make it long on purpose. A part of the server that starts reads all of it first, and needs about 7 times its size as memory. The others wait for that, but at most 5 seconds: with a file from about 300 MB on, approvals, cancellations and writes of every customer can be refused in that time.
- A cancellation that arrives after the last look into the journal, while the request leaves, comes too late for that one change. These are milliseconds, or up to 15 seconds when a new connection to the service has to be made and the network is slow. The next change is not sent. Without the way out (`--local`, and Dexraflow on the command line) it can be longer: the time to look up the service's name comes on top and has no limit of Dexraflow's, and each further address of the service can add 5 seconds.
- `batch_not_confirmed` when a batch is approved: the worker has not noted it in the journal yet, for example because it was ended in that moment. The next look notes it, or ask for a plan of the execution again.
- When a batch is rejected and the answer is `batch_not_confirmed`, what was shown is cancelled, but the journal does not confirm that these are all of its plans. Look at every open plan, and pause the customer if it comes again.
- Whoever loses the role of an approver and gets it back can approve again two minutes later.
- The address of the database names one host. Several are refused.
- That whoever asked for a plan cannot approve it (`four-eyes`) is checked by the API alone. Whoever holds the API, or its login to the database, can get around it. The signature of an approver is needed all the same.
- When the database does not answer a worker again and again, a job is tried once a minute and says so under `problem`. After about half an hour without any lead done it ends as failed, and can be asked for again. When three leads in a row failed or were interrupted, or their end could not be noted, a job begins no further one, also after a restart. It only looks at what was interrupted, and says so under `stopped`. The others stay approved until their approval ends, and a new job goes on with them. The look for failures goes on. Set an alarm on the worker's log.
- One worker does one job at a time. Looks and plans end after 5 minutes when a service is slow. What applies plans has no such limit, because what was sent has to be read back.
- The numbers of people are counted over all customers, so somebody can guess from theirs how many there are.
- The journal in S3 grows by at least one note an hour, and whatever starts reads all of it, with one request for each note. When that takes more than 10 seconds it says so. Let it go on.
- The limits count for each process of the API. It takes 300 requests at once. Of one customer 20 can be on their way, and 5 of them are worked on: a further one is refused with 429, and can be sent again. One customer can send 300 a minute. Of people nobody knows yet it takes 20 from one address and 100 in all. Each counts until its answer has left, and an answer that nobody takes is cut off after 20 seconds.
- People nobody knows yet have 240 requests a minute from one address, and a refused login counts as 10. A whole office behind one address shares them. Somebody is known for a minute after each login that was checked, also when their key is turned off in that minute: it opens nothing any more, but still counts for its customer.
- A login at HubSpot that nobody said yes to is not withdrawn there. At most two people can come back from HubSpot in the same moment. Another one is asked to load the page again.
- An n8n server needs an https address with a name. The number of a computer in place of a name is refused.
- When HubSpot gives a new secret and the answer gets lost, that login is over, and an admin has to connect HubSpot again.
- A backup that is put back within an hour, and after a change that was made through the API, may not be noticed. Run `restored` after every restore.
- There are no backups and no alarms: they belong to the place where it runs.
