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

It takes about a minute, most of it the settle time after a lost answer.

## With a real HubSpot test account

This **writes**: about 18 made-up contacts named "Dexraflow Test data" at `example.com`, their job
title, company and owner, and about 10 tasks. HubSpot workflows in that account can react to them,
the owner can get notifications, and HubSpot may add a company for `example.com`.

```bash
export HUBSPOT_ACCESS_TOKEN=
export ALLOWED_WRITE_PORTALS=<test account id>
python examples/recovery-lab/lab.py --hubspot real --account <test account id> --owner <owner id>
```

The lab stops before the first write unless the account is in `ALLOWED_WRITE_PORTALS`, the key belongs
to it, and HubSpot says it is a developer test account or a sandbox.

## Afterwards

- If a run broke off, `--contacts FILE.cleanup.json` uses its contacts again and makes no new ones. It
  refuses contacts that are not the lab's, or that something has changed.
- The two workflows are switched off, not deleted. The lab says so if that failed. Their names start with "Dexraflow lab".
- With a real account, the ids of all contacts and tasks it made are in a `.cleanup.json` file next to
  the results, one for each run. Contacts are noted as they are made, so the list is there even if a run
  breaks off. Without that file nothing starts.
  In HubSpot, filter contacts by last name "Test data" and delete them with their tasks. The lab
  deletes nothing in HubSpot.

Results so far: [docs/recovery/validation.md](../../docs/recovery/validation.md).
