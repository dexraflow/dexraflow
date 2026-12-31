# A Dexraflow server (in development)

> **Status: in development.** Batches of 10 made-up leads went through a server on one computer to test accounts of HubSpot, lemlist and Slack ([records 10](validation.md#record-10-found-by-itself-read-together-and-through-a-server) and [11](validation.md#record-11-through-a-server-again-with-the-code-on-main)).
> Everything else about it was tested with simulated services only: its proxy, a real login service, several customers and workers. Nobody runs one for customers. The command line does the same work today without it.

The server runs the same recovery engine as the command line, for several people. A program asks with an API key. A person approves, by signing the plan on their own computer.

| Part | Command | What it holds |
|---|---|---|
| API | `dexraflow-server api` | the public half of the worker's key, a login for the database that cannot begin a write |
| Worker | `dexraflow-server worker` | the secret half, its own list of approvers |
| Way out | `dexraflow-server egress` | nothing. It lets the worker reach public addresses over https only |

All three listen on this computer only. What ends TLS stands in front of the API. It also has to take in a whole request before it passes it on, end one that does not arrive within seconds, and
limit the connections of each address: the API does not limit those of somebody without a login.

## Start one on your computer

You need PostgreSQL 14 or newer, OpenSSH 8.1 or newer, and `pip install "dexraflow[server]"`.

1. Make the two users of the server in PostgreSQL. They may not be superusers, and own nothing: `create role dexraflow_api login password '...'`, and the same for `dexraflow_worker`.
2. Make the tables and the files: `DEXRAFLOW_OWNER_DSN=... dexraflow-server init ./dexraflow-server`. Give `worker.key` and `approvers.json` to the worker alone.
3. Add a customer and people. `--subject` is the person's number at your login service:

   ```
   dexraflow-server customer "Example"
   dexraflow-server person 1 "Sam Sample" --issuer https://login.example.com --subject 1234 --role viewer --role approver --signing-key sam.pub
   dexraflow-server approver 1 1 --signing-key sam.pub
   dexraflow-server person 1 "Jo Placeholder" --issuer https://login.example.com --subject 5678 --role viewer --role operator
   dexraflow-server key 1 2 "our program" --role viewer --role operator
   dexraflow-server allow 1 hubspot 12345678
   ```

   `person` and `approver` change two different lists. An approval counts only when both have the key, so let two people do it.
4. Start the parts:

| Setting | API | Worker | Way out |
|---|---|---|---|
| `DEXRAFLOW_API_DSN` | yes | | |
| `DEXRAFLOW_WORKER_DSN` | | yes | yes |
| `DEXRAFLOW_WORKER_PUB` | `worker.pub` | | |
| `DEXRAFLOW_WORKER_KEY` | **never** | `worker.key` | |
| `DEXRAFLOW_APPROVERS` | | `approvers.json` | |
| `DEXRAFLOW_JOURNAL` | `journal` | `journal` | |
| `DEXRAFLOW_LOGIN_ISSUER`, `_AUDIENCE`, `_CLIENT_ID` | yes | | |
| `DEXRAFLOW_EGRESS` | | `http://127.0.0.1:8711` | |
| `DEXRAFLOW_ENVIRONMENT` | `test` or `production` | the same | |
| `DEXRAFLOW_TEST_ACCOUNTS` | only for `test`: `hubspot:12345678,n8n:n8n.example.com` | the same | |

A test server uses the accounts on its list and no other. A server for customers has no such list, and neither starts without saying which one it is.

With `--local`, for one customer on this computer, n8n may be at `http://localhost`, the worker needs no way out, and Slack can be connected. Without it Slack cannot: whether its terms allow this is not confirmed.

## Use it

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

## Failures are found without anybody asking

A stored policy is looked at every 15 minutes, and within about a minute after n8n sends an event to `/v1/executions/events`. After a look that took too long the next one comes an hour later. What can be corrected becomes a plan that waits for an approver. Nothing is
approved or written by itself. `dx.policies.list()` says under `last_look` when that was, whether something went wrong, under `for_a_person` what no plan can correct, and under
`refused_before_the_list` how many items were refused before they were on the list of leads: check in n8n that no lead is missing there. With
[`check_successful`](README.md#runs-that-n8n-calls-successful) the runs that n8n calls successful are checked too.

## Stop something

| What | How |
|---|---|
| One approval | `dx.recovery.reject("RB-7")` with the login of an approver |
| A person, their keys, jobs and approvals | `dexraflow-server person-off 1 2`, then `dexraflow-server approver 1 2 --remove` |
| An API key | `dexraflow-server key-off 1 3`. Its job ends before the next lead |
| A customer | `dexraflow-server pause 1`. A batch ends after the lead it is at, and goes on after `resume` |
| Writes to one account | `dexraflow-server forbid 1 hubspot 12345678`, or disconnect it. A batch ends after the lead it is at |

## Remove old values

`dexraflow-server purge 1 --days 90` takes the values of leads out of plans, results and reasons that ended more than 90 days ago. What was done stays known, so that it is not done again.
Run it every day. The answers of a job that was asked to look at an execution hold what the look found, until then.

When an account has to go to another customer: `dexraflow-server release hubspot 12345678`.

## What it does not do

- It does not promise "exactly once", and has no undo. [The limits of the engine](README.md) hold here too.
- The journal here is a file. On a server for others it has to be a store in which nothing can be changed or deleted. When the file was put back or replaced, every part of the server that had read it refuses until it is started again. A part that starts afterwards cannot know.
- The journal only grows. Each cancellation is noted, also one that comes twice, so an approver can make it long on purpose. A part of the server that starts reads all of it first, and needs about 7 times its size as memory. The others wait for that, but at most 5 seconds: from about 300 MB on, approvals, cancellations and writes of every customer can be refused in that time.
- HubSpot is connected with the token of a private app. A login with HubSpot is missing.
- A cancellation that arrives after the last look into the journal, while the request leaves, comes too late for that one change. These are milliseconds, or up to 15 seconds when a new connection to the service has to be made and the network is slow. The next change is not sent. Without the way out (`--local`, and Dexraflow on the command line) it can be longer: the time to look up the service's name comes on top and has no limit of Dexraflow's, and each further address of the service can add 5 seconds.
- `batch_not_confirmed` when a batch is approved: the worker has not noted it in the journal yet, for example because it was ended in that moment. The next look notes it, or ask for a plan of the execution again.
- When a batch is rejected and the answer is `batch_not_confirmed`, what was shown is cancelled, but the journal does not confirm that these are all of its plans. Look at every open plan, and pause the customer if it comes again.
- Whoever loses the role of an approver and gets it back can approve again two minutes later.
- The address of the database names one host. Several are refused.
- That whoever asked for a plan cannot approve it is checked by the API alone, and no command switches it on yet. Whoever holds the API, or its login to the database, can get around it. The signature of an approver is needed all the same.
- When the database does not answer a worker again and again, a job is tried once a minute and says so under `problem`. After about half an hour without any lead done it ends as failed, and can be asked for again. When three leads in a row failed or were interrupted, or their end could not be noted, a job begins no further one, also after a restart. It only looks at what was interrupted, and says so under `stopped`. The others stay approved until their approval ends, and a new job goes on with them. The look for failures goes on. Set an alarm on the worker's log.
- One worker does one job at a time. Looks and plans end after 5 minutes when a service is slow. What applies plans has no such limit, because what was sent has to be read back.
- The numbers of people are counted over all customers, so somebody can guess from theirs how many there are.
- There are no backups, no copy of the audit log and no alarms: they belong to the place where it runs.
