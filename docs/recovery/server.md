# A Dexraflow server (in development)

> **Status: tested with simulated services only.** No real HubSpot, lemlist or n8n account was changed through a server yet, and nobody runs one for customers. The command line does the same work today without it.

The server runs the same recovery engine as the command line, for several people. A program asks with an API key. A person approves, by signing the plan on their own computer.

| Part | Command | What it holds |
|---|---|---|
| API | `dexraflow-server api` | the public half of the worker's key, a login for the database that cannot begin a write |
| Worker | `dexraflow-server worker` | the secret half, its own list of approvers |
| Way out | `dexraflow-server egress` | nothing. It lets the worker reach public addresses over https only |

All three listen on this computer only. What ends TLS stands in front of the API.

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

## Stop something

| What | How |
|---|---|
| One approval | `dx.recovery.reject("RB-7")` with the login of an approver |
| A person, their keys, jobs and approvals | `dexraflow-server person-off 1 2`, then `dexraflow-server approver 1 2 --remove` |
| An API key | `dexraflow-server key-off 1 3`. Its job ends before the next lead |
| A customer | `dexraflow-server pause 1` |

## What it does not do

- It does not promise "exactly once", and has no undo. [The limits of the engine](README.md) hold here too.
- The journal here is a file. On a server for others it has to be a store in which nothing can be changed or deleted.
- HubSpot is connected with the token of a private app. A login with HubSpot is missing.
- There are no backups, no copy of the audit log and no alarms: they belong to the place where it runs.
