<h1 align="center">Dexraflow</h1>

<p align="center">
  <b>Catch the demo requests nobody answered, and fix them before the lead goes cold.</b><br>
  For HubSpot and Slack. Runs on your own machine. Every change it can make starts switched off.
</p>

<p align="center">
  <a href="https://github.com/dexraflow/dexraflow/actions/workflows/ci.yml"><img src="https://github.com/dexraflow/dexraflow/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
</p>

<p align="center">
  <a href="#the-problem">The problem</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#try-it-in-one-minute">Try it</a> ·
  <a href="#run-it-on-your-hubspot">Set up</a> ·
  <a href="#everyday-commands">Commands</a> ·
  <a href="#safety">Safety</a> ·
  <a href="#questions">Questions</a>
</p>

<!-- Demo GIF placeholder. Record it with scripts/record-demo.sh, save it as docs/demo.gif, then uncomment:
![dexraflow demo](docs/demo.gif)
-->

## The problem

Someone fills in your demo form. Then one of four things goes wrong, and nobody notices:

| Where it gets stuck | What the buyer experiences |
|---|---|
| The form never turns into a contact in your CRM | Silence |
| The contact exists, but nobody owns it | Silence |
| A rep owns it, but never replies | Silence |
| The rep was reminded, and still nothing | Silence, and the lead goes to a competitor |

It is common. In Clay's September 2026 test of 6,346 demo forms, about two-thirds of
companies never replied ([source](https://www.clay.com/blog/claygent-experiment-speed-to-lead)).
Nobody sees it, because every tool involved reports that it is working.

**Dexraflow follows each demo request from the form to the rep's first reply, and acts
when it gets stuck.**

## How it works

Every hour (or however often you run it), Dexraflow looks at each recent demo request and
asks four questions. A "no" means the request is stuck, and Dexraflow does the fix next to it.

```mermaid
flowchart LR
    A([Form filled in]) --> B{Contact in the CRM<br/>within 15 min?}
    B -- no --> B1[Create the contact<br/>from the form fields]
    B -- yes --> C
    B1 --> C{Owner within<br/>30 min?}
    C -- no --> C1[Assign the next rep<br/>in your rotation]
    C -- yes --> D
    C1 --> D{Logged reply<br/>within 60 min?}
    D -- yes --> E([Answered])
    D -- no --> D1[Remind the owner<br/>and create a task]
    D1 --> F{Logged reply<br/>within 120 min?}
    F -- yes --> E
    F -- no --> F1[Tell the manager<br/>and reassign]
```

The times are yours to change in `rules.yaml`. A reply is an email, call or meeting logged
on the contact in your CRM.

| A demo request is stuck when | Dexraflow's action | Rule in `rules.yaml` | Can be undone |
|---|---|---|---|
| The form was filled in and there is no contact after 15 minutes | Creates the contact from the form fields | `create_contact` | No |
| The contact has no owner after 30 minutes | Assigns the next rep in your rotation | `assign_owner` | Yes |
| There is no logged reply after 60 minutes | Reminds the owner and creates a task for them | `remind_owner` | No |
| There is still no logged reply after 120 minutes | Tells the manager and reassigns to the next rep | `escalate` | Yes |

### You decide how much it does

Each rule has a mode. Every rule starts at `off`, so on day one Dexraflow only tells you
what it would do.

```mermaid
flowchart LR
    off["off<br/>report only:<br/>change nothing"] --> suggest["suggest<br/>post the fix<br/>and wait for your yes"] --> auto["auto<br/>do the fix, log it,<br/>tell the team"]
```

### Where it sits

Dexraflow is a small program you run yourself, next to the tools you already have. It
keeps its log of actions in a file on your machine.

```mermaid
flowchart LR
    subgraph In["Where demo requests come from"]
        HF[HubSpot forms]
        WH[Any form tool,<br/>by webhook]
    end
    subgraph DX["Dexraflow, on your machine"]
        R[rules.yaml] --> EN[The four checks]
        EN --> LOG[(Action log)]
    end
    subgraph Out["Where it acts and reports"]
        CRM[HubSpot:<br/>contacts, owners, tasks]
        SL[Slack, or<br/>the terminal]
    end
    HF --> EN
    WH --> EN
    EN -- "only rules you turned on,<br/>only accounts you allowed" --> CRM
    EN --> SL
```

## Try it in one minute

No accounts and no keys. The demo runs on built-in made-up data, and nothing leaves your
machine.

```bash
pip install git+https://github.com/dexraflow/dexraflow.git
```

```bash
dexraflow demo
```

You will see five demo requests, four of them stuck in different places, and what
Dexraflow does about each. `dexraflow demo --short` shows only the first three steps:
report, act, approve and undo.

<details>
<summary><b>See what the demo prints</b> (shortened)</summary>

```text
DEXRAFLOW DEMO: made-up data, no accounts, no keys, nothing leaves this machine.
Five demo requests just came in. Four of them are stuck in different places.

 1. Every write starts off: `dexraflow run` only reports
   Followed 5 demo requests. Nothing was changed.
   would create contact for alex.example@example.com: form fill had no contact after 15 minutes
   would assign owner for blake.sample@example.com: no owner after 30 minutes
   would remind owner for casey.placeholder@example.com: no logged reply after 60 minutes
   would escalate for devon.demo@example.com: no logged reply after 2 hours

 2. Turn the rules on, then run again
   [slack] Missing contact created. A Demo request form fill from alex.example@example.com
           never reached the CRM (form fill had no contact after 15 minutes).
   [slack] Owner assigned. blake.sample@example.com had no owner after 30 minutes.
           It now belongs to *Riley Example*. To undo: `dexraflow undo 2`
   [slack] Escalated: approval needed to reassign. devon.demo@example.com has no logged
           reply after 2 hours. Suggested: reassign to *Jo Placeholder*. To approve: `dexraflow apply 5`

 3. Approve the suggestion, and undo one change
   $ dexraflow apply 5
   action 5 is now 'applied'
   $ dexraflow undo 2
   action 2 is now 'undone'
   Run again: 0 new actions. Nothing is ever done twice.
```

The full demo goes on to the scorecard, suggested rule changes, changing rules in plain
words, and a look back at what was lost before Dexraflow was installed.

</details>

## Run it on your HubSpot

```mermaid
flowchart LR
    S1[1. Create a<br/>HubSpot key] --> S2[2. Fill in .env] --> S3[3. Copy rules.yaml] --> S4[4. dexraflow doctor] --> S5[5. dexraflow run<br/>report only] --> S6[6. Turn rules on]
```

1. **Create a HubSpot private app (or service key)** with the scopes for what you want.

   | Use | Scopes |
   |---|---|
   | Read-only (`run` reports, `scorecard`, `suggest`) | `crm.objects.contacts.read`, `crm.objects.owners.read`, `forms` |
   | Optional, to read the details of logged emails | `sales-email-read` |
   | Optional, for the look-back audit to see which lost requests became deals | `crm.objects.deals.read` |
   | Writes (assign an owner, create a missing contact, create a task) | `crm.objects.contacts.write` |

   Scope names are from HubSpot's API reference, checked on 24 November 2026. Tasks have no
   scope of their own; HubSpot lists `crm.objects.contacts.write` for creating one.

2. **Copy the settings file and fill it in.**

   ```bash
   cp .env.example .env
   ```

   Set `HUBSPOT_ACCESS_TOKEN` and `HUBSPOT_PORTAL_ID`. Leave `ALLOWED_WRITE_PORTALS` empty for now.

3. **Copy `rules.yaml`** from this repository and put your demo form's id under
   `hubspot_form_ids`. Set `timezone` to your team's time zone.

4. **Check the setup.** This is read-only: it creates, changes and sends nothing.

   ```bash
   dexraflow doctor
   ```

   Each line says pass, warn or fail, with the cause and the fix. It checks your settings,
   the key, each scope your rules need, Slack, storage and the clock.

5. **Run it.** Nothing is changed: every rule starts off.

   ```bash
   dexraflow run
   ```

6. **Turn rules on** when the report looks right. Add your portal id to
   `ALLOWED_WRITE_PORTALS`, list your reps under `rotation_owner_ids`, and set rules in
   `rules.yaml` to `suggest` or `auto`. Then run `dexraflow run` every hour, for example
   from cron.

Add `SLACK_WEBHOOK_URL` to get messages in Slack. Without it they are printed in the terminal.

## Everyday commands

| Command | What it does | Changes your CRM? |
|---|---|---|
| `dexraflow demo` | The whole flow on made-up data | No |
| `dexraflow doctor` | Checks the setup, with a fix for each problem | No |
| `dexraflow run` | Follows demo requests and acts on the stuck ones | Only rules you turned on |
| `dexraflow run --dry-run` | Reports what a run would do | No |
| `dexraflow apply <id>` | Does an action that is waiting for approval | Yes, that one action |
| `dexraflow undo <id>` | Puts back the previous owner | Yes, that one action |
| `dexraflow scorecard` | Requests, time to owner, time to reply, what was caught | No |
| `dexraflow audit` | Looks back 90 days at what was lost before Dexraflow | No, never |
| `dexraflow suggest` | Rule changes proposed from your history, without AI | No (it changes `rules.yaml` when you apply one) |
| `dexraflow ask "..."` | Changes the rules in plain words | No (it changes `rules.yaml` after you say yes) |
| `dexraflow connector list` | The connectors and their status | No |
| `dexraflow report-bug` | A summary that is safe to paste into an issue | No |

Something went wrong? Every error has a code, a likely cause and a next step. Look the code
up in [TROUBLESHOOTING.md](TROUBLESHOOTING.md), or add `--debug` to the command.

## More it can do

<details>
<summary><b>Look back: what was lost before you installed it</b></summary>

```bash
dexraflow audit --days 90
```

The audit reads up to a year of demo requests (90 days by default) and shows how many
reached the CRM, got an owner and got a reply, and how many leaked at each step. For every
leaked request it checks what happened next: it later became a deal, it was contacted
another way, or nothing happened. Only the last group is counted as likely lost. Each form
is shown by its name in HubSpot.

- **It is strictly read-only.** It never creates, changes or sends anything in your CRM or
  in Slack, whatever your write settings are. Nothing leaves your machine and no AI model is
  called.
- **It is resumable.** If it is interrupted, run the same command again and it continues.
- **It seeds your history.** The audited requests are stored locally and marked as
  backfilled, so the scorecard and `suggest` have data from day one. Dexraflow never acts
  on a backfilled request. Use `--no-save` to skip this.
- **Leave out your own addresses.** List your domains under `audit.internal_domains` in
  `rules.yaml`, or pass `--exclude-domain yourcompany.com`.

```bash
dexraflow audit --html report.html --csv followup.csv   # a one-page report, and who to follow up now
dexraflow audit --summary                                # totals only: no names, emails or record ids
dexraflow audit --deal-rate 20% --deal-value 5000        # an estimate, from your own two figures
```

> **`report.html` and `followup.csv` contain contact data** (email addresses and owner
> names). They are written to your machine and nowhere else. Do not commit them or share
> them without thinking about who will read them. `--summary` is the output that is safe to
> share: Dexraflow never sends it anywhere either.

To also see which lost requests later became a deal, add the read scope
`crm.objects.deals.read` to your HubSpot app. It is optional: without it the audit runs and
says that it cannot tell.

What the audit cannot see, and says so in every output: submissions HubSpot blocked as spam
(they are not available through the API, and HubSpot deletes them after 90 days), replies
made outside the CRM and never logged, and leads from forms or tools that are not connected.

</details>

<details>
<summary><b>Improve your rules: suggestions from your history, or plain words</b></summary>

`dexraflow suggest` finds patterns in your own history with plain code, no AI: for example,
weekend leads that wait far longer than weekday ones. Each suggestion shows the numbers
behind it and the exact change to `rules.yaml`.

```bash
dexraflow suggest                 # list the suggestions
dexraflow suggest apply <id>      # apply one
dexraflow suggest undo            # put the last change back
```

`dexraflow ask` changes the rules in plain words:

```bash
dexraflow ask "remind reps after 30 minutes, not 60"
dexraflow ask undo
```

Both show the change as a before and after, record it, and can undo it. `ask` needs
`pip install "dexraflow[ai]"` and `ANTHROPIC_API_KEY`; everything else works without them.
See [Safety](#safety) for what the AI model is and is not sent.

</details>

<details>
<summary><b>Leads from other form tools</b></summary>

Any tool that can send a web request can send a lead. Start the endpoint with
`python -m dexraflow.webhook` and set `LEAD_WEBHOOK_SECRET`.

```bash
curl -X POST http://localhost:8010/hooks/lead \
  -H "X-Dexraflow-Secret: $LEAD_WEBHOOK_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"email": "ada.example@example.com", "name": "Ada Example", "source": "Typeform: demo request", "submitted_at": "2026-11-27T09:30:00Z", "fields": {"company": "Example Co"}}'
```

`email` is the one required field. A webhook lead goes through the same four checks.

</details>

<details>
<summary><b>Connect another tool</b></summary>

A CRM, a form tool or a place to send messages is one connector file. The connector kit
scaffolds it and checks it against the same tests the HubSpot and Slack connectors pass:

```bash
dexraflow connector new <name> --type crm|source|notifier
dexraflow connector check <name>
```

You can build one by hand or with a coding agent. See [CONNECTORS.md](CONNECTORS.md).

</details>

## Safety

| Promise | How it is kept |
|---|---|
| **Writes are off by default** | Every rule starts as `off`, so `run` only reports what it would do. `--dry-run` forces that for one run. |
| **Only accounts you allow** | A write guard sits in front of the CRM. No write can reach a HubSpot portal that is not listed in `ALLOWED_WRITE_PORTALS`. |
| **Nothing is done twice** | Every action is logged. Dexraflow never acts twice on the same lead for the same check. Owner changes can be undone. |
| **A failure never leaves your CRM half-changed** | Every outside call has a timeout and is retried on a rate limit or a temporary failure. What still fails is skipped, recorded and reported at the end of the run, and the rest continues. An action is recorded as in progress before the CRM is touched, so an interrupted run is never repeated blindly. If storage is unavailable, a run stops before any write. If Slack is down, CRM actions still run and the messages are sent on the next run. Two runs never work at the same time. |
| **Secrets are never printed** | Keys and webhook addresses are masked in errors, in `--debug` output and in the local log file. |
| **No lead data goes to an AI model** | `dexraflow ask` sends the model your request, the rule values that can be changed, the rules schema, the display names of your sales reps, and scorecard totals. It never sends lead or contact data: no emails, names, phone numbers, company names, record ids or form answers. A test builds the model's input from realistic data and fails if any of that appears. |
| **The AI model can only propose** | It can propose a change to a field in the rules schema, and nothing else. Its answer is validated, shown to you as a before and after, and applied only when you answer yes. It is never run as code or as a command. |
| **No telemetry and no crash reporting** | Dexraflow sends nothing anywhere except the calls you configure: your CRM, your Slack webhook, and the AI provider when you use `ask`. The log file stays on your machine. |

## What it does not do yet

- Salesforce (in progress) and other CRMs. You can build a connector for your own tool with
  the [connector kit](CONNECTORS.md).
- Say why a lead went missing. It finds the stuck lead and fixes it; it does not yet tell
  you which sync or workflow failed.
- See form fills that HubSpot filed as spam. HubSpot's API does not return them.
- See replies sent from an inbox that is not connected to your CRM. Every message says
  "no logged reply" for that reason.

See [ROADMAP.md](ROADMAP.md).

## Questions

<details>
<summary><b>Will it change things in my CRM without asking?</b></summary>

Not unless you tell it to. Every rule starts as `off`. A rule set to `suggest` posts the fix
and waits for `dexraflow apply <id>`. Only a rule you set to `auto` acts by itself, and only
on a HubSpot portal listed in `ALLOWED_WRITE_PORTALS`.

</details>

<details>
<summary><b>Does my lead data go to an AI model?</b></summary>

No. The checks, the scorecard, `suggest` and the audit use plain code and no AI. Only
`dexraflow ask` calls a model, and it never sends lead or contact data. See [Safety](#safety).

</details>

<details>
<summary><b>Do I need Slack?</b></summary>

No. Without `SLACK_WEBHOOK_URL`, every message is printed in the terminal instead.

</details>

<details>
<summary><b>What happens if HubSpot or Slack is down during a run?</b></summary>

Dexraflow retries, then skips what still fails, finishes everything else, and lists what it
skipped. The next run picks the skipped items up. A run that skipped something ends with
exit code 3, so a schedule can tell. Messages Slack did not take are sent on the next run.

</details>

<details>
<summary><b>It says "no logged reply", but my rep did reply</b></summary>

Dexraflow only sees replies that are logged on the contact in your CRM: an email, a call or
a meeting. A reply sent from an inbox that is not connected to the CRM looks like no reply.
Connect the rep's inbox to HubSpot, or log the reply on the contact.

</details>

<details>
<summary><b>I use another CRM or form tool</b></summary>

Leads from any form tool can come in through the webhook (see [More it can do](#more-it-can-do)).
For another CRM, a connector is one file: see [CONNECTORS.md](CONNECTORS.md).

</details>

<details>
<summary><b>Something does not work</b></summary>

Run `dexraflow doctor` first: it names the problem and the fix. Every error has a code you
can look up in [TROUBLESHOOTING.md](TROUBLESHOOTING.md). To report a bug, paste the output
of `dexraflow report-bug` into an issue; it holds no keys and no lead data.

</details>

## Hosted version

A hosted version is planned. Contact us for early access at dexraflow.com.

## Contributing and licence

A new CRM connector, a new form source or a new check is one new file. To connect a tool
of your own, with or without a coding agent, follow [CONNECTORS.md](CONNECTORS.md). For
everything else start with [CONTRIBUTING.md](CONTRIBUTING.md), and report security problems
as described in [SECURITY.md](SECURITY.md).

Released under the [MIT licence](LICENSE).
