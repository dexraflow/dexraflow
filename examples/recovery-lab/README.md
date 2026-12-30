# Recovery lab

Runs `dexraflow recovery` against a **real n8n**, one failure scenario at a time, and writes the
results to a JSON file. Nothing starts it but you: no test and no CI job does.

n8n runs two workflows the lab makes. Their steps call a relay on your computer, which passes each
request on to HubSpot, or refuses it, or loses its answer. So the failure n8n records is real, and
your HubSpot key never enters n8n.

## With a simulated HubSpot

You need an n8n on the same computer that you can break, such as `npx n8n`, and two API keys: one
that can only read executions, for Dexraflow, and one that can create workflows and delete
executions, for the lab.

```bash
export N8N_API_URL=http://127.0.0.1:5678/api/v1
export N8N_API_KEY=       # scopes execution:read and execution:list
export N8N_ADMIN_KEY=     # workflow:create, workflow:activate, workflow:deactivate, execution:delete, execution:retry
python examples/recovery-lab/lab.py
```

It takes about a minute, most of it the settle time after a lost answer. Scenario 11 is one execution about 5 leads.
`--batch 100` makes it 100, with a real HubSpot at most 10.

## With a real HubSpot test account

This **writes**: about 20 made-up contacts named "Dexraflow Test data" at `example.com`, their job
title, company and owner, and about 15 tasks. HubSpot workflows in that account can react to them,
the owner can get notifications, and HubSpot may add a company for `example.com`.

```bash
export HUBSPOT_ACCESS_TOKEN=
export ALLOWED_WRITE_PORTALS=<test account id>
python examples/recovery-lab/lab.py --hubspot real --account <test account id> --owner <owner id>
```

The lab stops before the first write unless the account is in `ALLOWED_WRITE_PORTALS`, the key belongs
to it, and HubSpot says it is a developer test account or a sandbox.

## With Slack messages

`slack_lab.py` tries ten ways a message can go missing, with a real n8n and a simulated HubSpot. It
needs `credential:create` and `credential:delete` on `N8N_ADMIN_KEY` as well, for a credential with a
made-up token: n8n's own Slack node asks Slack with it, and Slack refuses. That happens in both modes.

```bash
python examples/recovery-lab/slack_lab.py                 # a simulated Slack
```

With a real Slack it **posts at most 10 messages** to one channel, each with "Dexraflow test" in it. One is
a reply in a thread, and it deletes the message above that reply. Use a private channel only you are in:

```bash
export SLACK_BOT_TOKEN=
export ALLOWED_WRITE_CHANNELS=<channel id>
python examples/recovery-lab/slack_lab.py --slack real --channel <channel id>
```

The ids of its messages are in a `.messages.json` file next to the results, noted as they are posted. Those messages stay until you delete them.

## With lemlist leads

`lemlist_lab.py` tries eleven ways a lead can go missing from a campaign, with a real n8n and a simulated
HubSpot. It needs `credential:create` and `credential:delete` too, for n8n's own lemlist node with a made-up
key: lemlist refuses it. That happens in both modes.

```bash
python examples/recovery-lab/lemlist_lab.py               # a simulated lemlist
```

With a real lemlist it **adds at most 12 made-up leads** at `example.com` to one campaign, removes one or two of
them and unsubscribes one. It never launches a lead. Use a team made for this, with no mailbox connected. The lab
stops before the first write unless the campaign is empty, has no steps, and does not launch leads by itself:

```bash
export LEMLIST_API_KEY=
export ALLOWED_WRITE_CAMPAIGNS=<campaign id>
python examples/recovery-lab/lemlist_lab.py --lemlist real --campaign <campaign id>
```

The ids of its leads are in a `.leads.json` file next to the results. The same command with `--remove FILE.leads.json`
takes them out of the campaign. Their contacts, and the one opt-out, stay in lemlist until you delete them there.

## All three together

`three_lab.py` breaks nine workflows that write to HubSpot, lemlist and Slack, and recovers each with one plan. The first
goes through the command line: plan, approve, apply. `N8N_ADMIN_KEY` needs no more than for `lab.py`.

```bash
python examples/recovery-lab/three_lab.py                 # the three services simulated
```

With `--real` it writes to one HubSpot test account, one Slack channel and one lemlist campaign: **at most 9 made-up
contacts** with a task each, **9 leads and 9 messages**. The safeguards of the three labs above all have to hold first. It
needs the keys and the three `ALLOWED_WRITE_...` settings from above:

```bash
python examples/recovery-lab/three_lab.py --real --account <test account id> --owner <owner id> \
  --channel <channel id> --campaign <campaign id>
```

It removes nothing. What it made is in three files next to the results: `.cleanup.json` (HubSpot), `.leads.json`, which
`lemlist_lab.py --remove` takes, and `.messages.json`.

## One batch about 10, 25 or 100 leads

`batch_lab.py` runs one execution about many made-up leads. Some arrive, some are refused, some lose the answer, some are
changed by a person, opted out or in the batch twice. Dexraflow then recovers them on the command line. With 25 and 100 leads
its process is **killed** (`SIGKILL`) six and five times, right before or right after a write.

```bash
python examples/recovery-lab/batch_lab.py --size 10       # or 25, or 100. The three services simulated
python examples/recovery-lab/batch_lab.py --size 10 --find   # Dexraflow gets the policy only, and has to find the run by itself
```

With `--real` it writes to one HubSpot test account, one Slack channel and one lemlist campaign: **at most one contact, one task,
one lead and one message for each lead**, and it puts one or two of its own addresses on lemlist's unsubscribe list. The safeguards
of the labs above all have to hold first, and it needs the same keys and settings as `three_lab.py`. Start with 10:

```bash
python examples/recovery-lab/batch_lab.py --size 10 --real --account <test account id> --owner <owner id> \
  --channel <channel id> --campaign <campaign id> --earlier <the .leads.json files of earlier runs>
```

The campaign may only hold leads that the lab made: name the files of all earlier runs behind `--earlier`. In our runs 10 leads took
about 6 minutes, 25 about 22 and 100 about an hour.

Three programs keep an eye on each other:

- `batch_lab.py` breaks the workflow, plays the person who changes things, and kills the process.
- `counted.py` starts Dexraflow and notes every request in a `.requests.jsonl` file, without contents. It stops a write to
  anything outside the lab, and then the lab fails.
- `batch_check.py` uses **none of Dexraflow's code**. It reads HubSpot, lemlist and Slack at the end, and compares each lead with
  what should be there: the right values, each thing once, and nothing for who opted out.

It removes nothing. The three files that name what it made are the same as for `three_lab.py`.

## The same batch through a server

`server_lab.py` sends the batch through a Dexraflow server on this computer: a PostgreSQL that you name, the API and a worker as
processes of their own, the Python SDK, and an approver who signs with an SSH key. It takes the options of `batch_lab.py`.

```bash
pip install -e '.[server]'
DEXRAFLOW_OWNER_DSN="host=localhost user=postgres dbname=lab" python examples/recovery-lab/server_lab.py --size 10 --find
```

The worker finds the run by itself. Before the recovery the lab tries what must write nothing: no approval, an operator who approves, another
customer, an approval that ran out, and one that was taken back. Then it kills the worker right after a task was made, and another worker goes on.
Only the login is made up. Nothing listens outside of this computer. With 10 leads it takes about 8 minutes, most of it waiting.

## Afterwards

- If a run broke off, `--contacts FILE.cleanup.json` uses its contacts again and makes no new ones. It
  refuses contacts that are not the lab's, or that something has changed.
- The workflows are switched off, not deleted. The lab says so if that failed. Their names start with "Dexraflow lab".
- With a real account, the ids of all contacts and tasks it made are in a `.cleanup.json` file next to
  the results, one for each run. Contacts are noted as they are made, so the list is there even if a run
  breaks off, with the address each was asked for. Without that file nothing starts.
  In HubSpot, filter contacts by last name "Test data" and delete them with their tasks. The lab
  deletes nothing in HubSpot.

Results so far: [docs/recovery/validation.md](../../docs/recovery/validation.md).
