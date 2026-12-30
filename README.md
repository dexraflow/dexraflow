<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.png">
  <img src="docs/assets/banner-light.png" width="100%" alt="Dexraflow. Self-healing infrastructure for GTM systems. Find what failed, approve the repair, verify the result. Example, experimental: an n8n run created a contact but failed to update its qualification. After you approve, qualification_status in HubSpot goes from empty to qualified, and the result is verified.">
</picture>

**Dexraflow is open-source, self-healing infrastructure for GTM systems.** It finds what failed
silently, repairs it by the rules and approvals you set, and checks the result. It starts with
HubSpot inbound leads and n8n workflows.

<a href=".github/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/dexraflow/dexraflow/ci.yml?branch=main&style=flat-square&label=CI&labelColor=0f1a1f&color=0b6e69" alt="CI"></a>
<a href="LICENSE"><img src="https://img.shields.io/badge/licence-MIT-0b6e69?style=flat-square&labelColor=0f1a1f" alt="MIT licence"></a>
<img src="https://img.shields.io/badge/python-3.10%20to%203.13-0b6e69?style=flat-square&labelColor=0f1a1f" alt="Python 3.10 to 3.13">

**What it is:** a command-line tool that finds silent failures in your GTM workflows and helps you
fix them. It follows each inbound demo request from the form to the first logged reply in HubSpot,
tells you which got stuck, and can fix them by your rules. Every fix is off until you turn it on.<br>
**Who it is for:** GTM and RevOps engineers whose demo requests arrive through HubSpot forms,
or through any tool that can send a webhook. Salesforce and Pipedrive can be read too (experimental).<br>
**New, and experimental:** it can also [repair](#recover-a-half-finished-workflow-experimental) a
HubSpot contact that an n8n workflow left half-finished, after you approve the exact change, and
tell Slack when the same step keeps failing. It repairs the record in HubSpot and does not restart
the n8n run.<br>
**Status:** developer preview, version 0.4.0. It runs on your own machine or server. It is not
on PyPI yet: install it from GitHub (below), which gives you the newest code on `main`.

```bash
pipx install "git+https://github.com/dexraflow/dexraflow.git"
dexraflow demo                 # made-up data: no account, no key, no network
dexraflow connect hubspot      # read-only access, permissions explained
dexraflow check                # your first reliability report
dexraflow monitor              # keep checking every hour
```

## Contents

- [Why Dexraflow](#why-dexraflow)
- [Install](#install)
- [Run the demo](#run-the-demo)
- [Connect HubSpot](#connect-hubspot)
- [Run your first check](#run-your-first-check)
- [Keep monitoring](#keep-monitoring)
- [Recover a half-finished workflow](#recover-a-half-finished-workflow-experimental)
- [Customize the checks](#customize-the-checks)
- [Security and permissions](#security-and-permissions)
- [Troubleshooting](#troubleshooting)
- [Contribute](#contribute)
- [Community](#community)
- More: [capabilities](#supported-capabilities), [integrations](#supported-integrations),
  [how it works](#how-it-works), [who gets the lead](#who-gets-the-lead),
  [architecture](#architecture-overview), [failure scenarios](#example-failure-scenarios),
  [what is planned](#what-is-planned), [the guided terminal](#the-guided-terminal),
  [reference](#reference), [FAQ](#faq), [license](#license)

## Why Dexraflow

AI is making GTM systems easier to build: a workflow, an integration or an agent can be wired
up in an afternoon. Building a system and knowing that it works are two different things.

GTM systems rarely fail loudly. Someone fills in your demo form, and then nothing happens. The
form fill never becomes a contact, the contact never gets an owner, or the owner never replies.
Every tool involved still reports that it is working, so nobody notices until the lead has gone
cold. In a third-party study, Clay's September 2026 test of 6,346 demo forms found that about
two-thirds got no reply ([source](https://www.clay.com/blog/claygent-experiment-speed-to-lead)).

You could have a coding agent write a script that checks this. Dexraflow is what that script
becomes once it has to keep working: it checks the outcome, not the status; it stores every
check with an honest outcome, so a failed check is never mistaken for a quiet day; it announces
each problem once; it tells you when it cannot check; it never writes to your CRM unless you
turn a rule on or approve a plan; and its checks, connectors and failure modes are tested and shared in the open.
You keep your workflows as they are: Dexraflow reads them from the outside.

Other failure modes are catalogued in [FAILURE_MODES.md](FAILURE_MODES.md), with what is
supported today and what is only proposed.

## Install

You need Python 3.10, 3.11, 3.12 or 3.13. Check with `python3 --version`; on a Mac without one,
`brew install python@3.12`.

**With pipx** (recommended: the `dexraflow` command in its own environment):

```bash
pipx install "git+https://github.com/dexraflow/dexraflow.git"
```

**With pip**, in a virtual environment:

```bash
python3 -m venv ~/.venvs/dexraflow && source ~/.venvs/dexraflow/bin/activate
pip install "git+https://github.com/dexraflow/dexraflow.git"
```

On Windows, activate it with `%USERPROFILE%\.venvs\dexraflow\Scripts\activate` instead. For a
clone on Windows, follow [Installing on Windows](TROUBLESHOOTING.md#installing-on-windows).

The base install has four dependencies (requests, PyYAML, tzdata, and colorama on Windows).
Extras add what only some commands need: `[terminal]` for the "/" command list, `[ai]` for
`dexraflow ask`, `[dev]` for the tests. For example:
`pipx install "dexraflow[terminal] @ git+https://github.com/dexraflow/dexraflow.git"`.

**From a clone**, to change the code or run the tests:

```bash
git clone https://github.com/dexraflow/dexraflow.git
cd dexraflow
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[ai,dev]"
```

On macOS, keep a virtual environment out of iCloud-synced folders such as ~/Documents: iCloud
can hide its files (`chflags -R nohidden .venv` fixes it). With Python older than 3.10, an
install from a checkout stops with a message such as `Dexraflow needs Python 3.10 or newer.
You have 3.9.` A Docker image is described in [docs/monitoring.md](docs/monitoring.md#keeping-it-running).
`pip install dexraflow` will work once the package is published. To check an install or
upgrade one, follow [docs/install-check.md](docs/install-check.md).

## Run the demo

```bash
dexraflow demo --short
```

It runs the real engine on built-in made-up data: five demo requests, four stuck in different
places. It needs no account, no key and no network, and writes nothing. In a terminal it
unfolds step by step; `--no-delay` prints it at once. `dexraflow demo` without `--short` goes
on to the scorecard, the suggestions, `ask` and the look-back audit.

<img src="docs/assets/demo.gif" width="800" alt="Screen recording of dexraflow demo --short in a terminal: five made-up demo requests, four stuck. A first run only reports what it would do; with the rules on, a second run creates the missing contact, assigns an owner, sends two reminders and asks to approve an escalation; then dexraflow apply 5 approves it, dexraflow undo 2 reverts the owner change, and a final run makes 0 new actions.">

The recording shows `dexraflow demo --short`; the pictures below show each step.

### 1. Detect

`dexraflow run` reports and changes nothing: every write is off until you switch a rule on.

<img src="docs/assets/detect.png" width="740" alt="Terminal output of dexraflow run with every rule off: it followed 5 demo requests, changed nothing, and lists what it would do: create a contact, assign an owner, remind two owners and escalate one request.">

### 2. Act

With the rules on, it creates the missing contact, assigns the owner and reminds the rep; each Slack message says how to undo it, and the escalation waits for your approval.

<img src="docs/assets/act.png" width="740" alt="Terminal output of the second dexraflow run with rules on: Slack messages for a contact created, an owner assigned with dexraflow undo 2, two reminders, and an escalation waiting for dexraflow apply 5, then the five actions, four applied and one suggested.">

### 3. Approve and undo

`dexraflow apply 5` approves the escalation, `dexraflow undo 2` reverts one change, and a second run does nothing twice.

<img src="docs/assets/approve-undo.png" width="740" alt="Terminal output of dexraflow apply 5 reassigning the escalated request, then dexraflow undo 2 putting the owner change back, then a run that makes 0 new actions.">

### 4. Scorecard

`dexraflow scorecard` shows how many requests were answered inside the reply window and who is still waiting.

<img src="docs/assets/scorecard.png" width="707" alt="Terminal output of the dexraflow scorecard for the last 21 days: 60 requests, 43 answered inside 60 minutes, 11 still with no logged reply listed with their owner and wait, and the results by owner, by form and by action.">

### 5. Suggest

`dexraflow suggest` finds patterns in the history with plain code, no AI; you apply one, and `dexraflow suggest undo` reverts it.

<img src="docs/assets/suggest.png" width="694" alt="Terminal output of dexraflow suggest finding that weekend leads wait longer and proposing Jo Placeholder for them, then dexraflow suggest apply showing the one-line change to rules.yaml and saving it as change 2.">

### 6. Ask

`dexraflow ask` changes a rule in plain words; the model sees the rules and totals, never lead or contact data, and a risky change is refused. The demo uses a canned reply, so no AI key is used.

<img src="docs/assets/ask.png" width="706" alt="Terminal output of dexraflow ask changing reply_window_minutes from 60 to 30 after a yes, then refusing dexraflow ask &quot;turn every check off&quot; as risky; both say the model was sent no lead or contact data.">

### 7. Audit

`dexraflow audit --days 90` looks back, read-only, at what was lost before Dexraflow was installed.

<img src="docs/assets/audit.png" width="726" alt="Terminal output of dexraflow audit --days 90: 7 of 36 real requests look lost, a funnel from 36 people to 26 replies, the requests worth following up with how long they have waited, what went wrong, and the results by form and by month.">

<sub>Runs on made-up data. No accounts, no keys, nothing leaves your machine.</sub>

The demo uses a fixed reference date, so it shows the same figures every day.

## Connect HubSpot

```bash
dexraflow connect hubspot
```

It lists the HubSpot scopes and why each is needed, asks for your key (hidden as you type) and
account id, saves them in `.env` readable only by you, checks the key with HubSpot, and lets you
pick the forms your demo requests come from. Detection needs read scopes only, and nothing in
HubSpot is changed: every rule stays off and `ALLOWED_WRITE_PORTALS` stays empty. Slack is
optional; without it, messages are printed in the terminal.

`dexraflow init` does the same, after writing `rules.yaml` to the folder. Without a terminal
(in CI or a container), set `HUBSPOT_ACCESS_TOKEN` and `HUBSPOT_PORTAL_ID` in `.env` or the
environment and list your form ids under `hubspot_form_ids` in `rules.yaml`.
[docs/hubspot-setup.md](docs/hubspot-setup.md) has the scopes, what is read with each, and
where everything is kept.

## Run your first check

```bash
dexraflow check
```

It reads HubSpot and your lead sources, changes nothing and sends nothing, and prints a
reliability report. On the demo's made-up requests (`python examples/synthetic-failures/run.py --check`
in a clone), the report is:

```text
Reliability check: reliability failures detected. 5 problem(s) in 4 request(s).

Summary
  Requests checked           5 (the last 7 days)
  Problems found             5 in 4 request(s)
  New since the last check   5

----------------------------------------
Problems
  GTM-001  form_no_contact    alex.example@example.com: form fill had no contact after 15 minutes
  GTM-002  no_owner           blake.sample@example.com: no owner after 30 minutes
  GTM-003  no_reply_remind    casey.placeholder@example.com: no logged reply after 60 minutes
  GTM-003  no_reply_remind    devon.demo@example.com: no logged reply after 60 minutes
  GTM-004  no_reply_escalate  devon.demo@example.com: no logged reply after 2 hours
----------------------------------------

Details
  - "No logged reply" means no email, call or meeting is recorded on the contact in the CRM. A reply made elsewhere and never logged looks the same.
  - Only connected lead sources are checked. A request from a form or tool that is not connected is not seen, and a form fill the CRM filed as spam is not returned by its API.
Read-only: nothing was changed in the CRM and nothing was sent. The result is stored locally for `dexraflow report` and `dexraflow status`.

Next: dexraflow monitor  (check every hour and get one message per new problem)
```

Every check ends with one of five outcomes: no reliability failures detected (exit code 0),
failures detected (5), not enough data to verify anything (4), partly failed (3) or failed
(1). Zero requests is "not enough data", never "healthy": if no lead source is set up, the
check says so and points to `dexraflow connect hubspot`. `dexraflow report` shows the stored
problems again later, without the network, and `dexraflow check --json` gives them as data.

To look back further, `dexraflow audit --days 90` shows what was lost before Dexraflow was
installed, read-only.

## Keep monitoring

```bash
dexraflow monitor            # a check every hour, until stopped
dexraflow status             # is it working? exit code 0 only when it is
```

`monitor` runs a round every `monitor.every_minutes` (default 60) and sends one message per
newly stuck request, once. It says once when checking stops working and when it is back, and
retries sooner after a failure. It checks only while its process runs: on a laptop that
sleeps, nothing is checked. For checks around the clock, run it on a machine that stays on
(cron, systemd and Docker examples are in [docs/monitoring.md](docs/monitoring.md)), and set
`DEXRAFLOW_HEARTBEAT_URL` to an uptime monitor's check URL so you hear about it if the checks
stop altogether.

## Recover a half-finished workflow (experimental)

An n8n workflow creates a contact and then stops: no score, no owner, no follow-up task. Dexraflow
reads what n8n did and what HubSpot shows, proposes only what is proven missing, and writes it after
you approve that exact plan. Then it reads the result back.

```bash
dexraflow recovery demo        # made-up data: no account, no key, no network
```

It is approval-based recovery of partially completed n8n-to-HubSpot workflows, for contact
properties, the owner and one follow-up task. An execution may handle one lead or, if your policy allows it,
several: then each is repaired by itself. It repairs the HubSpot record. It does not resume or
change the n8n workflow. When it cannot prove what happened, it writes nothing and says why.

On your own workflow, it goes like this (`policy.yaml` says what the workflow should have done; start
from [an example](examples/recovery/qualification.yaml)):

```bash
dexraflow recovery detect --policy policy.yaml                       # what did not finish; read-only
dexraflow recovery plan --execution-id 7001 --policy policy.yaml     # the exact correction; writes nothing
dexraflow recovery approve RP-1001                                   # you approve that plan
dexraflow recovery apply RP-1001                                     # writes it, then reads it back
```

**Let it find and plan by itself.** `dexraflow recovery detect --policy policy.yaml --every 60 --plan`
proposes a plan for each execution it can correct. You still approve every one.

**Get an alert when a step keeps failing.** Repairing a contact does not fix the workflow behind it.
With `--notify`, your Slack channel gets one message when 3 runs in 24 hours failed at the same step
with the same cause:

```bash
dexraflow recovery detect --policy policy.yaml --every 60 --notify
```

```text
Dexraflow: the n8n workflow Lead qualification keeps failing in the same way. In the last 24 hours:
- Update qualification: 3 runs, rate limiting. Turn on Retry On Fail with a longer wait, or send fewer requests at once. Latest execution: 7003
```

The message has no contact data in it. It looks only while the command runs, and it sends nothing when
n8n cannot be read, so no alert does not prove that all is well.

So far this was tested on one real n8n and one test account each of HubSpot, lemlist and Slack, with made-up
leads: one at a time, and up to 100 in one execution. Never on real leads, and no email was ever sent. The alerts
were tested in simulation only, and never sent to a real Slack channel. [What was tested on what](docs/recovery/validation.md). Setup, policies, guarantees and limits:
[docs/recovery](docs/recovery/README.md).

## Customize the checks

Everything is in `rules.yaml` (`dexraflow rules init` writes the defaults; a mistake is
reported with its line and field before anything runs):

```yaml
form_to_contact_minutes: 15     # GTM-001: a form fill with no contact after this
grace_minutes_no_owner: 30      # GTM-002: no owner after this
reply_window_minutes: 60        # GTM-003: no logged reply after this
escalate_after_minutes: 120     # GTM-004: still no logged reply after this
hubspot_form_ids: [00000000-0000-0000-0000-000000000000]
checks:
  no_reply_escalate: false      # turn a check off entirely
monitor:
  every_minutes: 30
  alert_new_findings: true
actions:
  assign_owner: suggest         # off (report only, the default), suggest (wait for approval) or auto
```

Each check's action starts `off`: Dexraflow only reports. Set one to `suggest` or `auto`, and add
your account id to `ALLOWED_WRITE_PORTALS`, to let it fix things. A new check is one Python file
([examples/custom-check](examples/custom-check/)); every key and default is under
[Reference](#reference).

## Security and permissions

- **Read-only by default.** Every action starts off; `run` only reports until you turn a rule
  on. `doctor` and `audit` never change anything in your tools.
- **Every write is behind a rule and the allowlist.** A write needs its rule on and the account
  id in `ALLOWED_WRITE_PORTALS`, and the key must belong to that account. `recovery apply` needs an
  approved plan instead of a rule, and the same allowlist.
- **Undo.** Owner changes and reminders can be undone with `dexraflow undo <id>` (reminder-task undo works
  only on HubSpot, and only while nobody has started the task; an owner somebody changed since is
  left as it is), and any rule change with
  `dexraflow suggest undo [n]` (or `dexraflow ask undo [n]`, the same). An undone action is
  never retried.
- **Nothing twice.** One action per demo request and check, ever; a failed action records what
  was and was not done.
- **No lead or contact data to any AI model.** Only `ask` calls a model, and it sends rules,
  the schema, reps' display names and scorecard totals.
- **No telemetry.** Nothing is sent anywhere except the calls you configure: HubSpot, your Slack
  webhook, your heartbeat URL, the AI provider when you use `ask`, your n8n when you use `recovery`
  (and lemlist or a Slack channel when its policy names one), and Salesforce or another connector when you set one up.
- **Secrets only in .env.** They are masked in errors, in `--debug` output and in the log file.

The HubSpot key needs these scopes (from the code's own checks and calls):

| Use | Scopes |
|---|---|
| Reading demo requests, contacts, calls and meetings (needed) | `crm.objects.contacts.read`, `crm.objects.owners.read`, `forms` |
| Reading logged emails (optional; without it, an email reply can look like no reply) | `sales-email-read` |
| The audit telling which lost requests later became a deal (optional) | `crm.objects.deals.read` |
| Writes: create a contact, assign an owner, create a task (only when a rule is on) | `crm.objects.contacts.write` |

Dexraflow can create a contact, assign an owner and create a task. An approved recovery can also
set contact properties and, when its policy says so, add a lead to a lemlist campaign, which can start
emails to that person, and send one Slack message. The only thing it deletes in your CRM is a HubSpot reminder task that
Dexraflow created itself, when you undo it and nobody has started it. It never deletes records
permanently, edits workflows, property definitions or settings. To report a vulnerability,
follow [SECURITY.md](SECURITY.md); please do not open a public issue.

## Troubleshooting

```bash
dexraflow doctor        # the key, its scopes, rules.yaml, Slack, storage and the clock; read-only
dexraflow status        # whether monitoring is working, and the last error
dexraflow report-bug    # a summary that is safe to paste into an issue
```

Every error has a code, such as `DX201`, with its cause and fix in
[TROUBLESHOOTING.md](TROUBLESHOOTING.md). Add `--debug` to any command for the technical
details (secrets stay masked).

## Contribute

Start with [CONTRIBUTING.md](CONTRIBUTING.md). Contributions that help most right now:

- **Describe a failure mode.** No code needed: open an issue with the failure mode template,
  or improve an entry in [FAILURE_MODES.md](FAILURE_MODES.md).
- **Build a connector** for a CRM, form tool or notifier you use (see below).
- **Add a check** for a failure Dexraflow does not detect yet
  ([docs/architecture.md](docs/architecture.md#adding-a-check)).
- **Pick up a good first issue:** [labelled issues](https://github.com/dexraflow/dexraflow/labels/good%20first%20issue)
  and the list in [ROADMAP.md](ROADMAP.md#good-first-issues).
- **Help finish the Salesforce test.** It has only been tried in part on a real test org.
  [#37](https://github.com/dexraflow/dexraflow/issues/37) lists what is left; comment there first.
- **Improve the docs**, especially where a step did not work for you.

To run the tests (offline; no account or key needed):

```bash
pip install -e ".[ai,dev]"
pytest
```

Commit messages follow Conventional Commits. To report a bug, paste the output of
`dexraflow report-bug` into an issue; it holds no keys, account ids or lead data.

### Adding a connector

A connector is one file that lets Dexraflow talk to one tool: a CRM, a lead source or a
notifier. A coding agent can do this by following [AGENTS.md](AGENTS.md); the full guide is
[CONNECTORS.md](CONNECTORS.md).

1. Scaffold it in a clone: `dexraflow connector new <name> --type crm|source|notifier`.
2. Before any code, write what the tool promises to do in plain words in
   `docs/connectors/<name>.md`, from the vendor's current documentation, with links and the
   date. Reuse a promise type where one fits ([docs/promises.md](docs/promises.md)).
3. Implement the reads first.
4. Implement writes last, through the write guard, off by default.
5. Fill the fixtures with made-up data, including a case where the promise is kept and one
   where it is broken.
6. Run `dexraflow connector check <name>` until every line passes.
7. The status stays experimental until a person confirms the connector on a sandbox account.

### Consultants and agencies

The code is MIT licensed: you may install it for clients and change it for them. Help with
setting it up, or with running an audit, can be requested through
[dexraflow.com](https://www.dexraflow.com).

## Community

- **Questions and ideas:** [GitHub Discussions](https://github.com/dexraflow/dexraflow/discussions).
- **Bugs and feature requests:** [issues](https://github.com/dexraflow/dexraflow/issues), with the templates provided.
- **Conduct:** [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
- **Security problems:** [SECURITY.md](SECURITY.md), not a public issue.
- **Changes in each release:** [CHANGELOG.md](CHANGELOG.md).
- **How adoption is measured** (no telemetry): [docs/adoption.md](docs/adoption.md).

## Supported capabilities

"Works" means it is built and tested. "Experimental" means it is built and passes its tests
but has not been confirmed against the real service.

| Capability | Status | Notes |
|---|---|---|
| `dexraflow` (guided terminal) | Works | Type `/` for the command list (needs a terminal and the `terminal` extra); the numbered menu otherwise. Its run is always a dry run. |
| Setup wizard | Works | Opens from `dexraflow` when there is no `.env`. Never switches writes on. |
| `dexraflow demo` | Works | Made-up data, no account, no key. `--short` shows the first three steps. |
| `dexraflow doctor` | Works | Read-only setup check. `--send-test` posts one test message to Slack. |
| `dexraflow connect hubspot` and `dexraflow init` | Works | The guided HubSpot setup. Never switches writes on. |
| `dexraflow check` | Works | One read-only check, with an honest outcome. |
| `dexraflow monitor` | Works | A check every hour while it runs, and one message per new problem. |
| `dexraflow status` and `dexraflow report` | Works | Is monitoring working, and what it found. No network. |
| `dexraflow run` | Works | Every action starts off. `--dry-run` reports only. |
| `dexraflow apply <id>` and `dexraflow undo <id>` | Works | Undo covers owner changes and reminders (reminder tasks: HubSpot only, before anyone starts the task). |
| `dexraflow scorecard` | Works | |
| `dexraflow audit` | Works | Read-only; keeps a local history file. |
| `dexraflow suggest` | Works | Plain code, no AI. |
| `dexraflow ask` | Experimental | Needs a HubSpot connection and your own Anthropic key. The project's tests use a stand-in model, not a live one. |
| `dexraflow connector list`, `dexraflow connector new <name>`, `dexraflow connector check <name>` | Works | `new` and `check` need a clone of the repository. |
| `dexraflow owners` and `dexraflow owners pick` | Works | Lists owners (name, ID, active), never their emails; `pick` writes `rotation_owner_ids` after asking. |
| `dexraflow report-bug` | Works | Holds no keys, account ids or lead data. |
| `dexraflow rules init` | Works | Never overwrites a rules.yaml. |
| Promise checks | Works | Part of every `dexraflow run`; not yet in `check` or `monitor`. |
| `dexraflow recovery` | Experimental | Approval-based repair of a half-finished n8n-to-HubSpot workflow. Tested on a real n8n and on test accounts of HubSpot, lemlist and Slack, with made-up leads only. |
| `dexraflow recovery detect --notify` | Experimental | One Slack message when the same workflow step keeps failing. |

The failure modes these commands detect are listed under [Example failure scenarios](#example-failure-scenarios).
What Dexraflow does not do, and which platforms are tested, is in
[docs/known-limitations.md](docs/known-limitations.md).

## Supported integrations

The connectors, with the status `dexraflow connector list` shows. "official" means maintained
in this repository; "experimental" means it passes its contract tests but has not been
confirmed against the real service.

| Connector | Kind | Status | Notes |
|---|---|---|---|
| `hubspot` | CRM | official | Reads contacts, owners, logged replies and deals; writes behind the write guard. |
| `salesforce` | CRM | experimental | Reads Leads (or Contacts), owners and logged replies; writes behind the write guard. Set `DEXRAFLOW_CRM=salesforce`. See [its page](docs/connectors/salesforce.md). |
| `pipedrive` | CRM | experimental | Reads persons, users and logged replies; never writes. Set `DEXRAFLOW_CRM=pipedrive`. See [its page](docs/connectors/pipedrive.md). |
| `hubspot_forms` | Lead source | official | The forms listed in `hubspot_form_ids`. |
| `webhook` | Lead source | official | The inbound webhook, `python -m dexraflow.webhook`. |
| `generic_webhook` | Lead source | experimental | Reads submissions from any JSON endpoint. |
| `calendly` | Lead source | experimental | Reads bookings, counted from when they were made. See [its page](docs/connectors/calendly.md). |
| `slack` | Notifier | official | An incoming webhook. |
| `email` | Notifier | experimental | One plain-text email per message, over SMTP with TLS. Set `DEXRAFLOW_NOTIFIER=email`. See [its page](docs/connectors/email.md). |
| `console` | Notifier | official | Prints messages in the terminal. |
| `memory` | CRM and lead source | official | Built in, for the demo and the tests; not for real data. |

`dexraflow recovery` also reads n8n executions (experimental). That is part of the recovery feature,
not a connector in this list.

Other tools can send leads to the inbound webhook, or get their own connector (see
[Contribute](#contribute)).

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/how-it-works-dark.png">
  <img src="docs/assets/how-it-works-light.png" width="1080" alt="How Dexraflow works. A teal bar labelled rules.yaml runs across the top. Below it, six tiles in a row: Form or webhook, Detect, Act, Measure, Suggest and Ask. Arrows run from each of the first five tiles to the next, and an amber dot marks a stuck request between Detect and Act. Lines run down from rules.yaml into Detect and Act, and up from Suggest and Ask into rules.yaml. Below a divider, drawn apart: Past requests feed the Audit, which reads only and changes nothing in your tools.">
</picture>

In words:

- A demo request comes in from a form or a webhook.
- **Detect** runs four checks on it; **Act** fixes or reports a stuck one (off, suggest or auto).
- **Measure** keeps the scorecard; **Suggest** proposes rule changes from that history, without AI.
- **Ask** changes the rules in plain words. Both change `rules.yaml`, which Detect and Act follow.
- Apart from the loop, the **Audit** reads past requests once and changes nothing in your tools.

A run (`dexraflow run`, every hour from cron or a scheduler you choose) detects stuck demo
requests and acts on them as the rules say. The scorecard measures what happened, suggest
proposes rule changes from that history, and ask changes the rules in plain words. The audit
is separate: it looks back once, reads only, and changes nothing in your tools.

### Detect

A run follows every demo request from the last `lookback_days` (default 7) and runs four
checks on each. The clock starts at the form fill, or at the contact's creation when there is
no form fill.

| Check | A demo request is stuck when | Waits for (rules.yaml, default) | Action it leads to |
|---|---|---|---|
| `form_no_contact` | the form was filled in and there is no contact | `form_to_contact_minutes`, 15 | `create_contact` |
| `no_owner` | the contact has no owner | `grace_minutes_no_owner`, 30 | `assign_owner` |
| `no_reply_remind` | the contact has an owner but no logged reply | `reply_window_minutes`, 60 | `remind_owner` |
| `no_reply_escalate` | there is still no logged reply | `escalate_after_minutes`, 120 | `escalate` |

A reply is an email, a call or a meeting logged on the contact in HubSpot. An email from the
lead does not count. Demo requests come from the HubSpot forms listed under
`hubspot_form_ids` and from the inbound webhook (`sources` in rules.yaml). Change any of these
values in rules.yaml, or with `dexraflow suggest` and `dexraflow ask`.

### Act

| Action | What it does | Undo |
|---|---|---|
| `create_contact` | Creates the contact from the form fields (email, first and last name, company, job title, phone, website), unless a contact appeared in the meantime. | No |
| `assign_owner` | Assigns the next rep in `rotation_owner_ids`, or the weekend or after-hours owner when set, or `fallback_owner_id`. It checks first that nobody has set an owner in the meantime. | Yes |
| `remind_owner` | Creates a task for the owner in HubSpot ("Reply to this demo request") and sends a message. | Yes, while the task is not started |
| `escalate` | Tells the manager (`manager_slack_mention`) and reassigns the request to the next rep. With nobody to reassign to, it only tells the manager. | Yes, when it reassigned |

Each action has a mode in rules.yaml:

- **off**: report what it would do. Nothing is changed, logged or sent. **Every action starts off.**
- **suggest**: log the action, send a message, and wait for `dexraflow apply <id>`.
- **auto**: do it, log it and send a message.

Nothing is written to HubSpot unless the action's rule is on **and** the HubSpot account id is
listed in `ALLOWED_WRITE_PORTALS` in `.env` (the write guard). The guard also checks that the
key belongs to that account. `dexraflow undo <id>` puts back the previous owner, or deletes a HubSpot
reminder task the rep has not started. Every action is
recorded once per demo request and check, so nothing is ever done twice, and two runs never
work at the same time. An action you undo is never tried again for that request: later runs
list it as "undone by you" among the requests still waiting on a person. `dexraflow run --dry-run` reports without changing, logging or sending
anything. Messages go to Slack when `SLACK_WEBHOOK_URL` is set, and to the terminal otherwise.

### Measure

`dexraflow scorecard` (the last 7 days; `--days` changes that, `--json` prints the numbers):

| Line | What it means |
|---|---|
| Demo requests received | Requests that started in the period. |
| Reached the CRM | How many have a contact, and how many only because Dexraflow created it. |
| Median time to owner | From the request to the owner being assigned. |
| Median time to first reply | From the request to the first logged reply. |
| Answered inside the reply window | Replies within `reply_window_minutes`. |
| Caught by Dexraflow | Requests with an action done or waiting for approval, and the number of actions. |
| Still with no logged reply | Requests that have not had a logged reply yet. |

Below that: the same figures by owner and by form, what Dexraflow did, the actions waiting for
approval, and the requests still without a reply.

### Suggest

`dexraflow suggest` looks at the last 28 days of history with plain code, without AI, and
proposes a rule change when one of these patterns holds, with the numbers behind it:

- leads that arrive at the weekend, or outside business hours, wait much longer: give them
  to the rep who answers them best (or leave the choice to you when nobody stands out);
- one rep answers far fewer leads on time than the rest of a team of three or more: take
  them out of the rotation;
- most reminders get no reply before the escalation time: tell the manager sooner;
- most stuck leads are stuck at one step: let Dexraflow fix that step by itself, or assign
  an owner sooner.

A pattern needs at least five leads. `dexraflow suggest apply <id>` checks the change
against the rules schema and refuses risky values, shows the difference in rules.yaml, and
writes only the changed lines, only after you answer yes, and records the change.

Every change to rules.yaml follows that rule, whether `suggest apply`, `ask` or `owners pick`
makes it: you see the difference first, and nothing is written without a yes. All of them go
into one history: `dexraflow suggest history` lists it, and `dexraflow suggest undo` reverts
the last change, or `dexraflow suggest undo <n>` change n (`dexraflow ask undo [n]` does the
same).

### Ask

`dexraflow ask "remind reps after 30 minutes, not 60"` turns a request in plain words into a
rule change through an AI model, using your own provider key (`ANTHROPIC_API_KEY`, and
`pip install "dexraflow[ai]"`).

- **What the model is sent:** your request, the current values of the rules that may be
  changed, the rules schema, the display names of your reps, and scorecard totals. Never lead
  or contact data: no emails, names, phone numbers, company names, record ids or form
  answers. A check on every request stops it if any appears.
- **Refused before anything is sent:** a request that contains an email address.
- **Refused after:** an answer that does not fit the rules schema, an owner who is not one of
  your reps, and a risky result, such as a wait under five minutes, every check off, the
  manager told before the owner is reminded, or every lead going to one person.
- **Confirmation:** you see each changed rule before and after, and the difference in
  rules.yaml, and it is applied only when you answer yes. `dexraflow ask undo` reverts it,
  the same as `dexraflow suggest undo`.
- The model's answer is never run as code or as a command.
- `ask` needs a HubSpot connection and an AI key. With neither set, the HubSpot message comes
  first ("Set HUBSPOT_ACCESS_TOKEN and HUBSPOT_PORTAL_ID in .env", exit code 1). With HubSpot
  connected but no AI key, it explains how to add one and exits with code 2. Everything else
  works without an AI key.

### Audit

`dexraflow audit` looks back over the last 90 days (`--days`, 7 to 365) at what happened to
demo requests before Dexraflow was installed. It only reads: nothing is changed in your tools
and nothing is sent. A local history file is kept, and the requests in it are marked as
backfilled so Dexraflow never acts on them (`--no-save` keeps nothing). An interrupted audit
continues where it stopped.

The report shows:

- one verdict, and how submissions became people and real requests, after leaving out your
  own and test addresses (`audit.internal_domains` and `audit.exclude_emails` in rules.yaml);
- a funnel: real people, in the CRM, got an owner, got a reply;
- the requests worth following up now, with how long they have waited and a next step;
- what went wrong, each request counted once: never became a contact, a contact with no
  owner, no logged reply, owner assigned late (`audit.late_owner_hours`, 24), reply later
  than the reply window;
- what happened next to those: later became a deal, contacted another way or late, or no
  further activity (likely lost);
- the same by form or source and by month, when there is more than one row (`--details`
  shows everything);
- the coverage, including what the audit cannot see (listed in full under Reference, below).

`--html` writes a one-page report and `--csv` the requests to follow up; both contain contact
data and stay on your machine. `--summary` prints totals only. An estimate of lost value
appears only when you give your own `--deal-rate` and `--deal-value`.

### Promises

A promise is what a connected tool says it will do: when something goes in (a form fill), what
should come out (a contact) and within what window. Each connector can declare its promises,
and four generic checks can test them from ids and times alone, so a tool that is not
form-to-CRM can be checked for silent breaks too. HubSpot's form, owner and reply path is the
first declared set; see [docs/promises.md](docs/promises.md).

Every `dexraflow run`, dry or not, lists each promise of the connected CRM and lead sources as
kept, broken or not checked. With Slack set up, each finding of a broken promise is posted once a
day, with counts only; a dry run posts nothing. The checks only report. `dexraflow check` and
`dexraflow monitor` do not show promises yet.

## Who gets the lead

- New demo requests go to the reps you choose, taking turns through the list
  (`rotation_owner_ids` in rules.yaml). Choose them during the setup, or later with
  `dexraflow owners pick`; `dexraflow owners` lists your HubSpot owners with their IDs, so
  nobody has to type an ID.
- When `assign_owner` is on, the rep whose turn it is becomes the contact's owner in HubSpot
  (with `suggest`, after you approve it). Requests at the weekend or after hours go to
  `weekend_owner_id` or `after_hours_owner_id` when those are set, and with nobody in the
  list, to `fallback_owner_id`.
- A rep who is deactivated or removed in HubSpot is passed over, and the run says so.
- The rep a message is about is tagged in Slack if you map them to their Slack user id
  (`slack_user_ids`, or when `dexraflow owners pick` offers it).
- Without a mapping, the message uses their name and goes to the channel, as before.
- If the owner has not replied after `reply_window_minutes` (60), `remind_owner` reminds
  them. After `escalate_after_minutes` (120), `escalate` tells the manager and gives the
  request to the next rep in turn.

## Architecture overview

Dexraflow is a Python package you run yourself. Its only server is the optional webhook receiver. A run reads **lead sources**
(`dexraflow/sources/`), looks each request up in the **CRM** (`dexraflow/crm/`), and asks
each **check** (`dexraflow/checks/`) whether the request is stuck. The **engine**
(`dexraflow/engine.py`) follows the mode in `rules.yaml`, records every action in local
SQLite **storage** (`dexraflow/storage/`) and tells people through a **notifier**
(`dexraflow/notify/`). Every write goes through the CRM connector's write guard.

A check is one file with a `Check` subclass, and a connector is one file that passes the
shared contract tests, so neither needs a change to the engine. The full picture, with a
diagram, what each part does and how to add a check or a connector, is in
[docs/architecture.md](docs/architecture.md).

## Example failure scenarios

What Dexraflow detects today, each with an ID from [FAILURE_MODES.md](FAILURE_MODES.md):

| ID | Failure | Detected when | Action it leads to |
|---|---|---|---|
| GTM-001 | A form was filled in, but no contact exists | 15 minutes after the form fill | `create_contact` |
| GTM-002 | The contact has no owner | 30 minutes after the request | `assign_owner` |
| GTM-003 | The owner has not logged a reply | 60 minutes after the request | `remind_owner` |
| GTM-004 | Still no logged reply | 120 minutes after the request | `escalate` |

All four are shown on made-up data by `dexraflow demo`, and by
[examples/synthetic-failures](examples/synthetic-failures/), which prints each one with its ID
and makes no CRM writes. Six more failure modes (GTM-005 to GTM-010) are described in
[FAILURE_MODES.md](FAILURE_MODES.md) with their detection status. GTM-005 (CRM sync silently
fails) is **Experimental**: `dexraflow run` detects it in part for form-to-CRM
synchronization, and it is not yet confirmed on a real account. Other tool pairs need
connectors that can list both sides. The remaining modes (GTM-006 to GTM-010) are **Proposed** — described
for discussion and future work. They are open for discussion and contributions.

More examples: [examples/](examples/), including a [custom check](examples/custom-check/) and
[connector development](examples/connector-development/).

## What is planned

These are plans, not features. None of them exists in the code today, and there are no dates.
The longer list, with status, is [ROADMAP.md](ROADMAP.md).

- **Promise checks in `dexraflow check` and `dexraflow monitor`.** `dexraflow run` has them today.
- **Assignment by territory, company size or capacity** ([#38](https://github.com/dexraflow/dexraflow/issues/38)), beyond taking turns through a list.
- **Goal mode:** say an outcome in plain words and get a plan of rule changes to reach it.
- **A local dashboard** to see the same results in a browser on your machine.
- **A hosted version is planned,** for teams that would rather not run it themselves.
- **More connectors.** The ones we want help with are in the
  [open issues](https://github.com/dexraflow/dexraflow/issues). For another tool, open a connector request first.

## The guided terminal

Run `dexraflow` with nothing after it. In a terminal 60 columns or wider, with colour, the input
line sits at the bottom:

- type `/` and the list of commands opens; type more to filter it (`/aud` finds `/audit`);
- up and down move, Enter runs the selected command (or the first match), Tab completes, Esc
  closes the list;
- a command that needs more asks for it one question at a time, for example `/undo` asks for
  the action's id;
- a command that is not ready here is greyed out with the exact fix beside it, such as
  `Add HUBSPOT_ACCESS_TOKEN and HUBSPOT_PORTAL_ID to .env`. Choosing it prints the fix and
  runs nothing;
- the result prints above the input line, and the input line comes back;
- the screen follows the window when it is resized; under 60 columns it switches to the
  numbered menu.

The list needs a terminal and prompt_toolkit (the `terminal` extra). With `--plain`,
`NO_COLOR`, output to a file or a pipe, under 60 columns, or without prompt_toolkit, the
numbered menu appears instead: type a number or a command's name. `--plain` works everywhere.
Every command in the list runs the same command as in the shell, with the same safety: `/run`
is always a dry run, and nothing is written unless you pick a command that writes and its rule
and the write guard allow it.

| Command | In the terminal | What it does |
|---|---|---|
| `dexraflow demo [--short]` | `/demo` | The whole flow on made-up data. |
| `dexraflow audit [--days N]` | `/audit` | Look back 90 days at what was lost. |
| `dexraflow run [--dry-run]` | `/run` | Dry run: what Dexraflow would do now. |
| `dexraflow scorecard [--days N]` | `/scorecard` | How requests did in the last 7 days. |
| `dexraflow suggest` | `/suggest` | Rule changes found in your history (no AI). |
| `dexraflow ask "<request>"` | `/ask` | Change the rules in plain words (AI). |
| `dexraflow doctor` | `/doctor` | Check the setup. |
| `dexraflow apply <id>` | `/apply` | Do a suggested or blocked action. |
| `dexraflow undo <id>` | `/undo` | Undo an owner change or a reminder. |
| `dexraflow owners` | `/owners` | The CRM's owners: name, ID and whether active. |
| `dexraflow owners pick` | `/owners pick` | Choose who gets new demo requests. |
| `dexraflow connector list` | `/connector list` | The connectors and their status. |
| `dexraflow connector check <name>` | `/connector check` | Check a connector against its contract. |
| `dexraflow connector new <name> --type crm|source|notifier` | `/connector new` | Scaffold a new connector. |
| `dexraflow login --server <url>` | `/login` | Log in to a Dexraflow server (in development). |
| `dexraflow logout` | `/logout` | Forget the login on this computer. |
| `dexraflow report-bug` | `/report-bug` | A summary that is safe to paste into an issue. |
| `dexraflow rules init` | `/rules init` | Write the default rules.yaml to this folder. |
| `dexraflow init` | `/init` | Set up this folder: rules file, then HubSpot. |
| `dexraflow connect hubspot` | `/connect hubspot` | Connect HubSpot, with the permissions explained. |
| `dexraflow check [--json]` | `/check` | Find stuck demo requests now (read-only). |
| `dexraflow report [--all]` | `/report` | The problems found by the last checks. |
| `dexraflow status` | `/status` | Is monitoring working: last check, stale or failing. |
| `dexraflow monitor [--every N] [--once]` | `/monitor` | Check every hour until stopped. |
| `dexraflow recovery demo` | `/recovery demo` | Repair a half-finished n8n workflow, on made-up data. |
| `dexraflow recovery validate <file>` | `/recovery validate` | Check a recovery policy file. |
| `dexraflow recovery detect --policy <file>` | `/recovery detect` | Recent n8n executions that did not finish in HubSpot. |
| `dexraflow recovery inspect --execution-id <id> --policy <file>` | `/recovery inspect` | What one n8n execution did, and what HubSpot shows. |
| `dexraflow recovery plan --execution-id <id> --policy <file>` | `/recovery plan` | Propose the smallest correction (writes nothing). |
| `dexraflow recovery approve <plan>` | `/recovery approve` | Approve one exact plan, for a limited time. |
| `dexraflow recovery apply <plan> [--dry-run]` | `/recovery apply` | Make an approved correction and read it back. |
| `dexraflow recovery status` | `/recovery status` | Recoveries found, approved, attempted and verified. |

## Reference

<details>
<summary><b>Commands, flags and exit codes</b></summary>

| Command | Flags | What it does |
|---|---|---|
| `dexraflow` | | The guided terminal: the "/" command list, or the numbered menu; the setup wizard when there is no `.env`. Only in a terminal. |
| `dexraflow demo` | `--short` | The whole flow on made-up data, or only its first three steps. |
| `dexraflow doctor` | `--send-test` | The setup check. Read-only, except one Slack test message with `--send-test`. |
| `dexraflow run` | `--dry-run`, `--since YYYY-MM-DD` | Follow demo requests and act on the stuck ones. `--since` (with `--dry-run` only) looks at requests from that date, in the rules.yaml time zone, instead of `lookback_days`, for this run only: at most 365 days back, never in the future. Exit 2 for a wrong `--since`. |
| `dexraflow apply <id>` | `--force` | Do a suggested, blocked or failed action. `--force` retries one that was interrupted, after you checked the record. |
| `dexraflow undo <id>` | | Undo an owner change or a reminder task (HubSpot, before it is started). |
| `dexraflow scorecard` | `--days N` (7), `--json`, `--html FILE` | What happened over the last days. |
| `dexraflow audit` | `--days N` (90), `--html FILE`, `--csv FILE`, `--summary`, `--exclude-domain DOMAIN`, `--deal-rate RATE`, `--deal-value AMOUNT`, `--fresh`, `--no-save`, `--details` | The read-only look-back. |
| `dexraflow suggest` | `list`, `apply <id> [owner]`, `undo [n]`, `history` | Rule changes from your history, without AI. |
| `dexraflow ask "<request>"` | `undo [n]` | Rule changes in plain words. |
| `dexraflow connector list` | | The connectors and their status. |
| `dexraflow connector new <name>` | `--type crm\|source\|notifier` | Scaffold a connector. Needs a clone. |
| `dexraflow connector check <name>` | | Run its contract tests and promise checks. Needs a clone. |
| `dexraflow owners` | `pick` | The CRM's owners: name, ID and whether active. `pick` chooses who gets new demo requests and writes `rotation_owner_ids` (after asking). |
| `dexraflow init` | | Write rules.yaml (every action off) if it is missing, then connect HubSpot. |
| `dexraflow connect hubspot` | | The guided HubSpot setup: scopes explained, key saved in `.env` and checked, demo forms picked. Never turns writes on. |
| `dexraflow check` | `--json` | Find stuck demo requests now. Read-only; stores the result. Exit 0 no failures, 5 failures, 4 not enough data, 3 partly failed, 1 failed. |
| `dexraflow report` | `--all`, `--json` | The problems the last checks found, from local storage. `--all` adds resolved ones. |
| `dexraflow status` | `--json` | Whether monitoring is working: last check, last success, stale or failing. Exit 0 only when it works. |
| `dexraflow monitor` | `--every N` (60), `--once` | A round every N minutes until stopped, as `run`, with one message per new problem. `--once` for cron. |
| `dexraflow recovery <action>` | Many: see [docs/recovery](docs/recovery/README.md#commands) | Repair the HubSpot side of an n8n workflow that stopped half-way (experimental). Only `apply` writes, and only an approved plan. Exit 5 unfinished outcomes found, 4 not enough evidence. |
| `dexraflow report-bug` | | A summary that is safe to paste into an issue. |
| `dexraflow rules init` | | Write the default rules.yaml to this folder. |

Every command also takes `--debug` (the technical details of an error, with secrets masked),
`--plain` (no colour), `--mask` (hide the middle of email addresses) and `--no-banner`.

Exit codes: **0** done; **1** an error, or a failed setup check; **2** `ask` has no AI key, or
the command line was not understood; **3** a run or check finished but skipped items because
something outside failed; **4** not enough data or evidence to say (`check`, `monitor --once`, `recovery`);
**5** problems found (the same commands); **130** stopped with Ctrl-C.

</details>

<details>
<summary><b>Settings in .env</b></summary>

From `.env.example`. Secrets live only in `.env`, never in rules.yaml.

| Setting | What it does | Optional |
|---|---|---|
| `HUBSPOT_ACCESS_TOKEN` | Your HubSpot key. | Needed for HubSpot |
| `HUBSPOT_PORTAL_ID` | Your HubSpot account id. | Needed for HubSpot |
| `ALLOWED_WRITE_PORTALS` | Account ids Dexraflow may write to, comma separated. Empty: no write can happen. | Yes |
| `HUBSPOT_APP_DOMAIN` | Your HubSpot app domain, for record links (default `app.hubspot.com`). | Yes |
| `N8N_API_URL`, `N8N_API_KEY` | Your n8n address (ending in `/api/v1`) and a key that can read executions, for `dexraflow recovery` (experimental). | Yes |
| `HUBSPOT_WRITE_TOKEN` | A second HubSpot key, with the read and write scopes, that only `dexraflow recovery apply` uses, so the main one can be read-only. | Yes |
| `SLACK_WEBHOOK_URL` | A Slack incoming webhook. Without it, messages are printed in the terminal. | Yes |
| `SLACK_BOT_TOKEN`, `ALLOWED_WRITE_CHANNELS` | A Slack bot token, and the channel ids `dexraflow recovery apply` may post a missing message to (experimental). Empty: no such message can be sent. | Yes |
| `LEMLIST_API_KEY`, `ALLOWED_WRITE_CAMPAIGNS` | A lemlist API key, and the campaign ids `dexraflow recovery apply` may add a missing lead to (experimental). Empty: nobody can be added. | Yes |
| `LEAD_WEBHOOK_SECRET` | The shared secret of the inbound webhook; the endpoint is off while it is empty. | Yes |
| `WEBHOOK_PORT` | The inbound webhook's port (default 8010). | Yes |
| `WEBHOOK_HOST` | The address the inbound webhook listens on (default `127.0.0.1`, this computer only; `0.0.0.0` in the Docker image). | Yes |
| `ANTHROPIC_API_KEY` | Your AI provider key, for `dexraflow ask` only. | Yes |
| `DEXRAFLOW_AI_MODEL` | The model `ask` uses (default `claude-opus-5-5`). | Yes |
| `DEXRAFLOW_RULES` | Where rules.yaml is (default `./rules.yaml`). | Yes |
| `DEXRAFLOW_DB` | Where the local history is (default `./dexraflow.db`). | Yes |
| `DEXRAFLOW_LOG` | The local log file (default `./dexraflow.log`); `off` for none. Secrets are masked in it. | Yes |
| `DEXRAFLOW_AI_TIMEOUT` | Seconds one AI call may take (default 120). | Yes |
| `DEXRAFLOW_HEARTBEAT_URL` | Requested (a plain GET, no data) after each successful `monitor` round, for an uptime monitor. | Yes |
| `DEXRAFLOW_LOCK_STALE_MINUTES` | Minutes after which a lock left by a killed run is taken over (default 120). | Yes |
| `GENERIC_WEBHOOK_URL`, `GENERIC_WEBHOOK_API_TOKEN` | The `generic_webhook` source (experimental). | Yes |
| `SALESFORCE_ACCESS_TOKEN`, `SALESFORCE_INSTANCE_URL`, `SALESFORCE_ORG_ID` | Your Salesforce token, address and org id, for the `salesforce` connector (experimental). | Needed for Salesforce |
| `SALESFORCE_OBJECT` | `Lead` (default) or `Contact`. | Yes |
| `PIPEDRIVE_API_TOKEN`, `PIPEDRIVE_COMPANY_DOMAIN` | Your Pipedrive API token and the first part of your Pipedrive address, for the `pipedrive` connector (experimental). | Needed for Pipedrive |
| `PIPEDRIVE_UNASSIGNED_USER_IDS` | Pipedrive users who stand for nobody, separated by commas. | Yes |
| `CALENDLY_API_TOKEN` | A Calendly personal access token, for the `calendly` source (experimental). | Needed for Calendly |
| `CALENDLY_SCOPE` | `user` (default) or `organization`. | Yes |
| `EMAIL_HOST`, `EMAIL_USER`, `EMAIL_PASSWORD`, `EMAIL_FROM`, `EMAIL_TO` | The mail server, its login, the sender and the recipients, for the `email` notifier (experimental). | Needed for email |
| `EMAIL_PORT` | The mail server's port (default 587; 465 is encrypted from the start). | Yes |

Also read when set: `DEXRAFLOW_CRM` and `DEXRAFLOW_NOTIFIER` (pick a connector by name),
`DEXRAFLOW_DEBUG` (the same as `--debug`), `DEXRAFLOW_THEME=light` (the terminal colours for a light
background; dark is the default) and `NO_COLOR` (no colour).

</details>

<details>
<summary><b>rules.yaml keys and defaults</b></summary>

Every key is optional; a missing key takes its default. A mistake is reported with its line
and field.

| Key | Default | What it does |
|---|---|---|
| `timezone` | `UTC` | Your team's time zone (IANA name); weekends and business hours are judged in it. |
| `lookback_days` | 7 | How far back a run follows demo requests. |
| `form_to_contact_minutes` | 15 | A form fill with no contact after this is stuck. |
| `grace_minutes_no_owner` | 30 | A contact with no owner after this is stuck. |
| `reply_window_minutes` | 60 | No logged reply after this: remind the owner. |
| `escalate_after_minutes` | 120 | Still no logged reply after this: tell the manager. |
| `rotation_owner_ids` | `[]` | Reps who take new leads in turn. |
| `fallback_owner_id` | `null` | Used when the rotation is empty. |
| `weekend_owner_id` | `null` | Gets leads that arrive on Saturday or Sunday. |
| `after_hours_owner_id` | `null` | Gets leads that arrive outside business hours. |
| `business_hours_start` | 9 | Hour business hours start. |
| `business_hours_end` | 18 | Hour business hours end. |
| `manager_slack_mention` | `""` | Who escalations mention, for example `<@U0123ABCD>`. |
| `slack_user_ids` | `{}` | Optional. HubSpot owner id to Slack user id, such as `"101": U0123ABCD`, so a message about an assigned, reminded or reassigned rep tags them. A Slack user id starts with U or W followed by capital letters and digits. Never sent to an AI model. |
| `sources` | `[hubspot_forms, webhook]` | Where demo requests come from. |
| `hubspot_form_ids` | `[]` | The HubSpot forms that are demo requests. |
| `audit.internal_domains` | `[]` | Your own domains, left out of the audit. |
| `audit.exclude_emails` | `[]` | Single test addresses, left out of the audit. |
| `audit.late_owner_hours` | 24 | An owner assigned later than this counts as late in the audit. |
| `actions.create_contact`, `actions.assign_owner`, `actions.remind_owner`, `actions.escalate` | `off` | Each action's mode: `off`, `suggest` or `auto`. |
| `checks.<name>` | `true` | `false` stops that check entirely (`form_no_contact`, `no_owner`, `no_reply_remind`, `no_reply_escalate`). |
| `monitor.every_minutes` | 60 | Minutes between `dexraflow monitor` rounds, 5 to 1440. |
| `monitor.alert_new_findings` | `true` | One message per newly stuck request, once, even while its rule is off. |
| `monitor.stale_after_minutes` | `null` | `dexraflow status` says stale after this; default 2 x every_minutes + 10. |

</details>

<details>
<summary><b>The audit's coverage and limits</b></summary>

Every audit report ends with its coverage: the period, the forms and sources included, how
many repeat submissions were collapsed, and how many internal or test addresses were left out.
Then what the audit cannot see, printed as:

- Submissions HubSpot blocked as spam. They are not available through the API, and HubSpot
  deletes them after 90 days. (Shown when HubSpot forms are connected; the connector supplies
  this line.)
- Replies made outside the CRM and never logged. They look like no reply.
- Leads from forms or tools that are not connected. They are not counted.

And, when they apply: that some replies or deals could not be read because the key lacks a
scope, that the connected CRM cannot read deals, and that a tool does not expose one side of a
promise, so that promise was not checked.

</details>


## FAQ

<details>
<summary><b>Will it write to my CRM?</b></summary>

Only when you switch an action's rule on in rules.yaml and add your account id to
`ALLOWED_WRITE_PORTALS`. Until then it only reports. In `suggest` mode it waits for your
approval of each action. `dexraflow recovery apply` writes only a plan you approved, to an account in
the same list.

</details>

<details>
<summary><b>Does my data go to an AI model?</b></summary>

No lead or contact data ever does. Only `dexraflow ask` calls a model, with your own key, and it
sends your request, the rules, the schema, your reps' display names and scorecard totals.
Everything else works without AI.

</details>

<details>
<summary><b>What does it cost to run?</b></summary>

The code is free under the MIT licence. It runs on your own machine, so the costs are your
machine, the HubSpot API calls it makes within your HubSpot plan's limits, and, only if you use
`dexraflow ask`, what your AI provider charges for those requests.

</details>

<details>
<summary><b>My tool is not supported. What now?</b></summary>

Any tool that can send a web request can send leads to the inbound webhook
(`python -m dexraflow.webhook`); see the
[Tally webhook recipe](docs/tally-webhook.md) for a step-by-step example. For anything else,
build a connector with the steps under [Adding a connector](#adding-a-connector), with or without a coding agent.

</details>

<details>
<summary><b>How do I undo a change?</b></summary>

`dexraflow undo <id>` puts back the previous owner after an assignment or an escalation, and deletes
a HubSpot reminder task while the rep has not started it (a task they worked on is left in place).
If somebody changed the owner in the CRM since, undo refuses and names the current owner.
`dexraflow suggest undo` reverts the last rule change, whatever made it, and `dexraflow suggest
undo <n>` change n (`dexraflow ask undo [n]` is the same). A created contact is not undone, and
neither is a correction made by `dexraflow recovery apply`; change those in HubSpot if you need to.

</details>

<details>
<summary><b>What can the audit not see?</b></summary>

Form fills HubSpot filed as spam, replies made outside the CRM and never logged, and leads from
forms or tools that are not connected. Every report says so in its coverage.

</details>

---

## License

The code is released under the [MIT licence](LICENSE). The licence covers the code, not the
Dexraflow name or logo: please don't use them in a way that suggests a fork or product is the
official one. Projects built on Dexraflow can say so plainly, for example "built on
Dexraflow". See [docs/brand.md](docs/brand.md).
