# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- A login in `~/.netrc` (for the host, or a `default` entry) no longer replaces the key of a connector. The service got
  that password instead of the key, and the call failed. This affected HubSpot, Salesforce, Calendly, the generic webhook,
  Slack in `dexraflow recovery`, `dexraflow doctor` and connectors made with `dexraflow connector new`. Pipedrive and n8n
  got the password on top of the key. For a connector you made earlier, replace `requests.Session()` with `http.own_session()`
  from `dexraflow/http.py`. A proxy and certificates from the environment still count.
- The scorecard now shows HubSpot form names for requests saved by `run` and `audit`.
  Forms with the same name include their ids. If a name cannot be read, the id is shown instead.
- `dexraflow recovery approve --remote` signs for as long as the policy says, and not for 30 minutes at most. It looks for `~/.ssh/dexraflow_approver` first.
- `dexraflow recovery` (experimental), after running it against a real n8n 2.50.21 for the first time:
  - an execution that is running, queued or waiting is no longer missed when looking for a newer one
  - the first round of a loop, and a failed step that was handed several items, count as a batch
  - after a crash of n8n, placeholders are not taken for data and start times are read correctly
  - a Code node, a search or an unknown node may have skipped what follows it, so no task is proposed
  - what follows an approval that was never given, or a branch that was not taken, is not proposed
  - what stood next in line when another step failed is proposed, also in a workflow that fans out
  - the follow-up task can be recovered after a retry in n8n that failed too
  - nothing is proposed after a "Stop and Error", or for a run of only a part of the workflow
  - a follow-up task that was seen in HubSpot and is gone is not made again, also after the policy is renamed
  - also when it came and went while `apply` was correcting the same lead
  - a lead whose data is fine is no longer reported as invalid data when an earlier n8n step failed
  - test runs with pinned data are no evidence, and unsaved executions are not counted as "none"
  - the contact is read again right before a write, however long HubSpot kept Dexraflow waiting
  - a task HubSpot accepted but does not list yet stays open instead of failed, and renaming the
    policy cannot lead to a second one
  - no follow-up task for an inactive owner, or for nobody when the owner is unclear
  - `detect` says how many executions have not ended, the proposal says when n8n crashed or the
    execution was stopped, and HubSpot's reason for a refused write is shown
  - a new database file can only be read by its user
  - an error that a disabled step only handed on from an earlier one is not taken for its own
- `dexraflow recovery` (experimental), tested with simulated services:
  - a HubSpot node of n8n whose operation is left out, because it is the default, is read as what it does. What comes after one
    that creates a deal or a company counts as wanted
  - **a run in which a step outside of the policy failed is not called complete any more.** `inspect`, `detect` and `plan` name the step with n8n's error,
    and end with exit code 4 where they ended with 0. So do plans, batches, the server's daily look and the console. This is about runs that are looked at: one that
    n8n calls successful still needs `check_successful` or `--include-success`. **A plan or a batch from before that does not name the step is made again
    when you run `plan`, and has to be approved again**, so that whoever approves reads it wherever the plan is shown. The daily look does the same with one that still waits. Without a new plan, `apply` still
    writes the values that were approved, but stops at a message or an enrollment whose plan does not name the step before it
  - n8n's sentence for HTTP 429 is understood for HubSpot without the number, which a step that goes on after an error leaves out. The cause was "unknown or unsupported", and nothing was repaired.
    It is "Rate limiting" now
  - "None." is not printed any more where Dexraflow has nothing to propose. The model, memory and output parser of an AI agent are no longer named as steps that can have done the work
  - two `--policy` options in one command are refused. Before, the first one was left out without a word
  - a policy file that does not exist is said to be missing, with a next step that helps
  - `detect` says when n8n shows no execution at all of the policy's `workflow.id`, which is often a wrong id. The exit code stays 0, because a workflow that never failed can look the same when n8n does not save successful runs. With `expect_run_every_hours`, `check_successful`
    or `--include-success` it is 4. The server's look says it under `quiet`, and the console no longer says that nothing was found undone
  - a Slack message or a lemlist enrollment waits for a person when a step before it that writes to a CRM, and that the policy does not cover, failed, is not known to have worked, or was due
    and never ran. Before, "New deal" could be sent about a deal that was never made. **A plan approved before that is now held waits as a whole, its repair of the contact too**
  - a contact that is not in HubSpot because this execution failed to save it is not said to be "deleted or merged". The step and its error are named, and n8n's own retry where no step before it wrote anything.
    For policies with `subject.key: email`
  - a message in Slack that only has the policy's words and a name, a company or a deal is not taken as proof any more: it can be about another lead of the same company. A person has to look,
    unless it has Dexraflow's id for this lead, or n8n kept Slack's. With the lead's own email address in `about` nothing changes
  - a step that did not run is not said to have failed to finish: the workflow may have gone another way
  - a Slack step that asks a question and waits for the answer ("send and wait for response") is not replaced by a message without buttons any more. A person has to look. **A plan approved before stops at `apply`**
  - a follow-up task that n8n made under another title is found by the id in n8n's record. Before, the lead stayed open, and its Slack message and lemlist enrollment with it
  - another task on the contact, made after the execution began, is no longer passed over in silence: the plan says "please check". When one comes after the plan was made, `apply` writes nothing.
    **This holds for plans that are approved already, too**
  - **a follow-up task without an owner is not called done any more when it should have one:** when the policy has `outcome.owner` for this lead, or an owner is filled in at n8n's own HubSpot node. That node leaves
    the owner out, without an error, when the id comes as text. The exit code is 5 where it was 0, a person has to look, and a Slack message or a lemlist enrollment of the same policy waits until the task has an owner.
    When that node takes the owner from the data of the run, and the contact has none either, it is "not known", with exit code 4.
    Nothing changes for a task with any owner, a completed one, and teams whose tasks have none on purpose. Dexraflow does not fill in the owner. Policies keep their digest, and HubSpot needs no new permission.
    **A plan approved before whose message or enrollment now waits stops at `apply`, its repair of the contact too**
  - a task that Dexraflow made is read back for its owner, too

### Added

- The recovery ledger in PostgreSQL, for several customers and workers (in development, `pip install "dexraflow[server]"`). The command
  line does not use it. Tested on a real PostgreSQL with simulated services, and with 10 made-up leads on test accounts.
- A server around the recovery engine (in development, [how to start one](docs/recovery/server.md)): an API, a worker, approvals that are signed on the approver's computer, encrypted keys, and a guarded
  way out. With it come `dexraflow.client`, a Python SDK, and `dexraflow login`, `logout` and `recovery approve --remote`. Tested with simulated services. An earlier version ran with 10 made-up leads on test accounts, without the way out and without a real login service. Not ready for real customers.
- The parts that server needs to run for others (in development, tested with simulated services only, never in a cloud):
  - a login in the browser at your own login service, projects of one's own with an invite, and API keys that people make and turn off themselves
  - a [console](docs/recovery/server.md#the-console) to connect tools, write policies and look at plans. Nobody can approve in it: an approver signs on their own computer, as before
  - a login at HubSpot in place of a private app's token, renewed by the worker. Not tried at the real HubSpot
  - an address of its own for programs and the command line (`DEXRAFLOW_API_URL`), beside the one for people. A login or key does nothing at the address for people, and a session of the browser nothing at the other. Without the setting nothing changes
  - customers' keys locked by the key service of AWS (`pip install "dexraflow[server,aws]"`), and an exchange of the worker's key
  - a way out for the API too, health checks, and a description of one image for all parts
  - a journal and a list of approvers in S3, daily work with a copy of the audit log, commands to forget a contact and to remove a customer, and a restore after which nothing old counts
  - [the fifteen security requirements](docs/recovery/security.md), each with its tests and with what is still to show
  - [a lock on writing](docs/recovery/server.md#the-lock-on-writing): a server for customers writes to none of their services until a record says that all fifteen were shown on that very server. Finding and planning work without it. New: `DEXRAFLOW_QUALIFICATION` and `dexraflow-server qualification`
  - [the way of a customer from the invitation to the first plan](docs/recovery/onboarding.md), and [a list of what has to be shown before a first customer](docs/recovery/release-readiness.md)
  Plans that wait and are closed by a new version of their policy end as `invalidated`, no longer as `cancelled`. The next look proposes what is still undone again when the execution is of the last 24 hours and nobody decided about any of its leads. The console names the others until somebody asks for a new plan, their policy does not cover them any more, or an approver puts them away. What nobody approved within its 24 hours ends as `expired` and does not come back.
  Whoever runs the server from the main branch has to make its four users, run `dexraflow-server upgrade`, name themselves in `DEXRAFLOW_STAFF`, and approvers need this version of the command line
  ([the order](docs/recovery/server.md#run-it-for-others)). What was approved before and not applied yet has to be planned and approved again.
- New words for a recovery policy (experimental, tested with simulated services). [Which ones you need](docs/recovery/README.md#write-a-policy). Everything they do or leave out is in the plan, and a part of what is approved.
  A policy and a plan without them keep their digest and their approvals:
  - [each field by itself](docs/recovery/README.md#each-field-by-itself): `when_empty: leave_out`, `when_changed: keep_theirs` and `when_filled: keep_theirs` leave one property as it is, and the others are still repaired.
    `value: "..."` gives every lead the same value. `include` of a Slack message or a lemlist enrollment can have `when_empty` and `value` too. What was left out is not written later. A failed step is never taken for an empty value
  - [`only_when`](docs/recovery/README.md#a-step-that-is-done-only-for-some-leads): the team's own rule for a step that is done only for some leads, such as a Slack message about hot leads. It can stand at the message, the task, the lemlist
    enrollment, the owner and the properties. A step that is missing because the workflow failed before its IF node can now be proposed. A lead for whom it is not due gets the new answer `NOT_DUE` ("not due"): exit code 0,
    no alert, no plan. When the rule and the workflow do not agree, or a value is not clear, a person has to look
  - [the follow-up task](docs/recovery/README.md#the-follow-up-task): `subject_parts` makes its title from fixed texts and values of the lead, and `due_in_days` gives it a due date
  - [`otherwise`](docs/recovery/README.md#an-owner-for-all-other-values) names the owner for a value that no route names, and a path can have a [field name with single spaces](docs/recovery/README.md#names-of-fields-with-spaces), such as `lead.First name`
  - [`workflow.accept_failures_of`](docs/recovery/README.md#steps-that-the-policy-does-not-cover): steps outside of the policy that may fail without anybody having to look
  - [`workflow.expect_run_every_hours: 24`](docs/recovery/README.md#a-workflow-that-stopped-running): `detect` says when no run of the workflow started for that long, with exit code 5, and with `--notify` tells your channel.
    When n8n does not keep successful runs or does not show enough, it says that this cannot be told (exit code 4)
- `dexraflow recovery validate policy.yaml --execution-id 7001` (experimental, tested with simulated services) [compares a policy with a real run](docs/recovery/README.md#compare-a-policy-with-a-real-run) before you trust it: the steps,
  the values and their types, each `only_when` with what n8n did, the HubSpot properties, the owners, the Slack channel and the lemlist campaign. It names steps that go on after an error, and steps that can write and are not covered.
  It only reads and stores nothing. What it could not look at is "not checked" (exit code 4).
- `workflow.check_successful: true` in a recovery policy (experimental): `detect` also checks the runs that n8n calls successful, and finds those that did not do what the policy
  says. Off by default, and an existing policy keeps its approvals. Tested with simulated services, and on test accounts with one kind of workflow.
- `dexraflow recovery` (experimental): `DEXRAFLOW_READ_TOGETHER=1` sends the questions about one lead at the same time.
  Off by default. It took about half the time on test accounts. Everything is still checked, one lead and one write at a time.
- `dexraflow recovery detect --plan` (experimental) also proposes a plan for what can be corrected, with `--every` and
  `--notify` too. It approves and writes nothing, and leaves alone what a person has decided. Tested on simulated services only.
- For programs that use the recovery engine (experimental): `dexraflow/recovery/service.py` holds the rules that every
  caller has to go through, and the command line uses it. Every refused plan or approval (DX303) has a `reason` code. A policy can come from a
  store of versions instead of a file. A worker can check an approval by itself, before it starts and again before every write. A batch can be stopped between two leads.
  The history keeps who planned and applied, and how each change ended. The commands do what they did before.
- A key given to the HubSpot, n8n, lemlist or Slack connector is now removed from errors and logs, not only one that is in the environment.
- A lab that recovers one failed workflow in HubSpot, lemlist and Slack at once: `examples/recovery-lab/three_lab.py`.
  It ran on one test account of each: [record 6](docs/recovery/validation.md). Dexraflow itself did not change for it.
- `dexraflow recovery` (experimental) can add a lead to a lemlist campaign that a workflow did not add.
  A policy names it under `outcome.enrollment`. It is proposed only when lemlist shows the person in no
  campaign and not opted out, in lemlist or in HubSpot. The plan says whether emails can start by themselves.
  Tested in one real lemlist campaign without steps, with made-up leads, so no email was sent. New settings: `LEMLIST_API_KEY` and
  `ALLOWED_WRITE_CAMPAIGNS`, which is empty by default, so nobody can be added. `dexraflow doctor` checks
  both and adds nobody. New error codes: DX209 and DX305.
  What changes for policies without an enrollment:
  - a step after a failed lemlist node that adds a lead counts as wanted, so it can be proposed
  - an approved plan with only a Slack message is closed when a person changes the contact after the approval
  - a Slack message is not sent when something before it in the plan is no longer right
  - `recovery purge` also removes the outcome of old plans and the reasons in their history
- `dexraflow recovery` (experimental) can recover an execution that handled several leads. Each lead is looked at,
  proposed, corrected and checked by itself: what worked for one is not written again, and what fails for one stops
  none of the others. A policy allows it with `recovery.max_batch_size`; the default stays 1, and then nothing
  changes. `plan` puts the plans together as `RB-1`, which `show`, `approve`, `reject`, `cancel` and `apply` accept.
  `apply RB-1` stops by itself when the cause is not the lead, goes on after a stop or a crash, and takes `--max-leads`.
  Tested with 10, 25 and 100 made-up leads on test accounts of HubSpot, lemlist and Slack, with the process killed on the way:
  nothing was written twice. Not used on real leads yet.
- `dexraflow recovery` (experimental) can send a Slack message that a workflow provably did not send.
  A policy names it under `outcome.message`. It is sent last, once, after the same approval, and found
  again in the channel by its id. When n8n may have sent it, a person has to look. Tested in one
  private Slack channel, with made-up leads. New settings: `SLACK_BOT_TOKEN` and
  `ALLOWED_WRITE_CHANNELS`, which is empty by default, so nothing can be posted. `dexraflow doctor`
  checks both without posting. New error codes: DX208 and DX304. Policies without a message work as before.
- `examples/recovery-lab`: an opt-in script that runs the recovery engine against your own test n8n,
  scenario by scenario, with a simulated HubSpot or a HubSpot test account. All 14 scenarios that
  Dexraflow supports passed on both. `slack_lab.py` next to it does the same for Slack messages: ten of
  ten passed in a real test channel. `lemlist_lab.py` does it for lemlist leads: eleven of
  eleven passed in a real test campaign. `batch_lab.py` does it for one execution about 10, 25 or 100 leads, kills the process on the way, and has a
  separate script without Dexraflow's code check every lead. All results are in one report: `docs/recovery/validation.md`.
- `email`, an experimental notifier that sends each message as one plain-text email through your
  mail server, with the same facts as in Slack. It needs an encrypted connection (TLS on port
  465, STARTTLS on every other one) and checks the server's certificate; otherwise nothing is
  sent. Switch it on with `DEXRAFLOW_NOTIFIER=email`. New settings: `EMAIL_HOST`, `EMAIL_PORT`,
  `EMAIL_USER`, `EMAIL_PASSWORD`, `EMAIL_FROM` and `EMAIL_TO`. New error code: DX207.
  `dexraflow doctor` says whether the notifier in `DEXRAFLOW_NOTIFIER` is set up, instead of
  asking for a Slack webhook. For connector tests, `FakeSMTP` plays a mail session from the same
  fixtures as `FakeHTTP` (#78).
- `pipedrive`, an experimental CRM connector that only reads. It follows the person in Pipedrive:
  whether they got an owner, and a logged reply, which is a call, meeting or email activity marked
  as done or a synced email a rep sent. A person in Pipedrive always has an owner, so
  `PIPEDRIVE_UNASSIGNED_USER_IDS` names the users who stand for nobody. It declares the
  `contact_to_owner` and `owner_to_reply` promises. New settings: `PIPEDRIVE_API_TOKEN`,
  `PIPEDRIVE_COMPANY_DOMAIN` and the optional `PIPEDRIVE_UNASSIGNED_USER_IDS` (#79).
- `calendly`, an experimental lead source that follows Calendly bookings like form fills. The
  clock starts when the booking was made, not when the meeting takes place. A cancelled booking
  still counts, and a rescheduled one counts once, from the first booking. It reads the bookings
  of the token's user, or of the organization with `CALENDLY_SCOPE=organization`, and declares
  the `form_to_contact` promise. New settings: `CALENDLY_API_TOKEN` and the optional
  `CALENDLY_SCOPE` (#76).
- `dexraflow run --dry-run --since YYYY-MM-DD`: one dry run looks at the requests from that date,
  read in the rules.yaml time zone, instead of `lookback_days`, without changing rules.yaml. The
  report names the period. A date in the future, more than 365 days ago or not a real date is
  refused, and so is `--since` without `--dry-run`, before anything is read (exit 2) (#85).
- `dexraflow scorecard --html FILE`: write the scorecard as one self-contained HTML page from
  `scorecard.weekly()`, with escaped CRM text and no external scripts, fonts or images (#83).
- `dexraflow recovery detect --notify` (experimental): one Slack message when the same step of an
  n8n workflow keeps failing with the same cause, 3 runs in the last 24 hours by default
  (`--alert-after`, `--lookback-hours`). It names the workflow, the step and what to fix, never a
  contact. It repeats after about a day at the earliest, and only for new failures.
  `dexraflow recovery report` now also shows how often each cause was seen.
- `dexraflow recovery` (experimental): approval-based repair of the HubSpot side of an n8n
  workflow that stopped half-way. It reads the n8n execution and the contact, proposes missing
  properties, a missing owner or a missing follow-up task as one exact plan, and writes only
  after `recovery approve`. It reads HubSpot again before each write and back after it, never
  resends a write whose answer was lost, and never resumes the n8n workflow. New settings:
  `N8N_API_URL`, `N8N_API_KEY` and the optional `HUBSPOT_WRITE_TOKEN`. New error codes: DX106,
  DX206, DX303 and DX603. Try it offline with `dexraflow recovery demo`.
- `dexraflow run` and `run --dry-run` check the promises the connected CRM and lead sources
  declare (form fill to contact, contact to owner, owner to reply) and list each as kept,
  broken or not checked in a new Promises section. Windows come from rules.yaml; a stuck step
  a per-request check already reports is marked "covered by" that check; volume drops are
  judged on the first step only. With Slack set up, each finding of a broken promise is
  posted once a day, counts only. Reports only: no new writes (#36).
- `dexraflow undo <id>` now works for `remind_owner`: it deletes the reminder task while it is
  still not started, through the write guard. A task the rep started or completed is left in
  place, and the undo says so. CRM connectors get an optional `delete_task` write
  (`DELETE_TASK`); HubSpot and the memory CRM implement it (#35).
- `dexraflow check`: a read-only reliability check now, with a report of each stuck request
  and its failure-mode ID, and one of five outcomes: no failures (exit 0), failures (5), not
  enough data (4), partly failed (3) or failed (1). Zero requests is never reported as
  healthy. The result is stored locally.
- `dexraflow monitor`: a round every `monitor.every_minutes` (default 60) until stopped, or
  `--once` for cron. One message per newly stuck request, once; one when checking stops
  working and one when it is back; sooner retries after a failure; an optional heartbeat
  (`DEXRAFLOW_HEARTBEAT_URL`). Rounds and findings survive a restart.
- `dexraflow status` (is monitoring working, stale or failing; exit 0 only when it works) and
  `dexraflow report` (the stored problems), both without the network.
- `dexraflow connect hubspot`: the guided setup with each scope explained, the key checked, and
  the demo forms picked from a list, so the first check has requests to look at.
  `dexraflow init` writes rules.yaml first.
- rules.yaml: `checks` (turn a check off) and `monitor` (interval, alerts, staleness), both
  validated with line and field.
- `docs/monitoring.md` and `docs/hubspot-setup.md`.

- An experimental Salesforce CRM connector (`DEXRAFLOW_CRM=salesforce`): reads Leads, or
  Contacts with `SALESFORCE_OBJECT=Contact`, owners and logged replies (Email and Call
  Tasks, and Events); a lead owned by a queue counts as having no owner. Assigning an owner,
  creating a lead and creating a reminder task go through the write guard, which also checks
  that the token belongs to `SALESFORCE_ORG_ID`. Declares the `contact_to_owner` and
  `owner_to_reply` promises. Not yet confirmed on a real org. Refs #37.
- `FAILURE_MODES.md`: a catalogue of ten silent GTM failure modes (GTM-001 to GTM-010), each
  with how to detect it, how to reproduce it, its limits and its status. GTM-001 to GTM-004
  are supported by the four checks; the other six are proposed. A test keeps it in step with
  the checks and the tests it cites.
- `docs/architecture.md`: the parts of Dexraflow, one run step by step, the safety boundaries,
  and how to add a check or a connector.
- `examples/`: synthetic failure detection and a custom check, both runnable and tested, plus
  guides for HubSpot inbound leads and connector development.
- Issue templates for a failure mode, a connector request and a documentation problem;
  questions go to GitHub Discussions and security reports to SECURITY.md.
- `docs/known-limitations.md` and `docs/install-check.md`.
- `docs/tally-webhook.md`: step-by-step recipe for sending Tally form fills to the inbound
  webhook (`python -m dexraflow.webhook`), linked from the README.
- A screen recording of `dexraflow demo --short` at the top of the README's "See it work".
- Install steps for Windows (PowerShell and Command Prompt) in TROUBLESHOOTING.md, with the
  usual problems and their fixes (#33).

### Changed

- The README's banner and first lines now say "Self-healing infrastructure for GTM systems", the
  line the recovery docs use, and describe repairing as well as detecting. The banner and the
  social preview are redrawn: they show one failed step, the approval and the verified repair.
- The README and the connector request template no longer say that a connector must be asked
  for twice before it is built. The README points to the open issues instead.
- The README leads with installing from GitHub with pipx or pip (no clone needed), the demo,
  connecting HubSpot, the first check and monitoring. Its sample report is generated by the
  engine and checked by a test.
- Every `run` (not a dry run) is stored with its outcome, so `dexraflow status` sees runs
  started by cron too.
- Links to TROUBLESHOOTING.md in errors are full web addresses, so they work without a clone.
- `dexraflow doctor` points to `dexraflow connect hubspot` and then to `dexraflow check`.

- Python 3.13 is included in the tested range while keeping Python 3.10 as the minimum.
  Refs #56.
- The README is reorganised around Dexraflow as reliability infrastructure for GTM
  engineers, with sections for capabilities, integrations, architecture, failure scenarios,
  security and permissions, and community. It says plainly that the package is not on PyPI
  yet.
- The package metadata uses an SPDX licence string and the new description.
- CONTRIBUTING describes how to contribute a failure mode and how pull requests are reviewed.

### Fixed

- `dexraflow undo` no longer overwrites an owner somebody chose after Dexraflow acted. For an
  assignment and for an escalation it now reads the current owner first, and refuses, naming that
  owner, when it is no longer the one Dexraflow set or when the contact is gone.
- With HubSpot, Dexraflow missed a reply that was not among the first 100 emails, calls or
  meetings listed on a contact, and could remind or escalate although somebody had replied. It now
  reads every page, up to 2,000 of each. If there are more and no reply was found, the lead is
  skipped with the reason instead of being reported as "no reply".
- `dexraflow audit` no longer reports a lead as missing when its address is one of a HubSpot
  contact's additional email addresses. For the addresses it does not find as a primary one, it now
  also searches the additional ones: one more read request for every five, and no new scope.
- `dexraflow run`, `check` and `monitor` find such a lead too. They reported "no contact" for it, and
  an automatic or approved action could try to create a second contact. The same search now asks
  for the primary and the additional addresses, so there is no extra request and no new scope. A
  contact with the address as its primary one is preferred.
- A contact that asked under two of its email addresses gets one reminder task instead of one per
  address. The other request is still listed as stuck, with the id of that reminder. After a logged
  reply, a new unanswered request gets its own reminder.
- The inbound webhook (`python -m dexraflow.webhook`) listened on every network address while the
  docs said `localhost`. It now listens on `127.0.0.1`. **If something on another machine sends to
  it, such as a proxy or a hosting platform, set the new `WEBHOOK_HOST`** (for example `0.0.0.0`).
  The Docker image sets it, so containers behave as before.
- With Salesforce, the contact-to-owner promise no longer reads "broken: not one owner assigned"
  on every run. Salesforce gives no time for when an owner was assigned, so an owned record now
  counts as owned from when it was created, and the owner-to-reply promise is checked for it
  instead of being skipped (#37).
- `dexraflow doctor` now checks a Salesforce token with Salesforce (one read-only query): a
  wrong or expired token, or a token for another org than SALESFORCE_ORG_ID, fails instead of
  showing "Ready". The clock line names the connected CRM instead of always HubSpot (#37).
- Checkout installs on Python versions below 3.10 select a compatible build backend so the
  setup script can show the minimum-version error. Refs #32.
- ROADMAP listed a Salesforce connector as in progress; no code exists, so it is planned (#37).
- The HubSpot connector page said deals are not supported; the audit reads them.
- Tests calling `cli.cmd_run` now pin the run clock to the test fixture date instead of using wall-clock time.
- `dexraflow demo` closes its temporary SQLite connections before removing the temporary folder, fixing cleanup on Windows.
- `dexraflow demo` shows the same figures every day by using a fixed reference date.
- FAILURE_MODES, the README and docs/known-limitations now give GTM-005's real detection
  status: Experimental, detected in part during `dexraflow run` for form-to-CRM
  synchronization only; other tool pairs need connectors that can list both sides.
- The README, FAILURE_MODES, docs/architecture and docs/known-limitations now describe
  reminder-task undo correctly: it works only on HubSpot and only while nobody has started
  the task, and that reminder task is the only CRM record Dexraflow deletes (it never edits
  workflows, properties or settings).
- The ROADMAP's Good first issues link to their GitHub issues and ask contributors to
  comment on the issue before they start.

## [0.4.0] - 2026-11-29

### Added

- `dexraflow demo` unfolds step by step in a terminal, so a screen recording shows it working:
  a pause after each section, actions and Slack messages one by one, and commands typed out.
  A pipe, a file, `--plain`, `--no-delay` or `DEXRAFLOW_NO_DELAY` print it all at once, with
  the same text.
- Slack messages tag the rep they are about (an owner assigned, a reminder sent, a lead
  reassigned by an escalation) when the optional `slack_user_ids` in rules.yaml maps the
  HubSpot owner id to a Slack user id; without a mapping they name the rep as before.
  `dexraflow owners` shows the mapped ids, `dexraflow owners pick` offers to add them one rep
  at a time, and `dexraflow doctor` warns about reps in the rotation Slack cannot tag. Slack
  user ids are never sent to an AI model.
- `dexraflow owners` lists the CRM's owners with name, ID and whether they are active (never
  their emails), and `dexraflow owners pick` (also `/owners pick`) lets you tick the reps who
  get new demo requests and writes them to `rotation_owner_ids` after showing the change and
  asking. The setup wizard asks "Who should get new demo requests?" the same way.
- A rep in rules.yaml who is deactivated or removed in the CRM is passed over at run time (the
  order of the rotation is kept) and the run says so. `dexraflow doctor` warns when
  `assign_owner` is on with an empty rotation, and when reps in the rotation are deactivated
  or gone.
- The guided terminal has a "/" command list: type "/" and the commands open under the input
  line, typing filters them, up and down move, Enter runs, Tab completes and Esc closes. A
  command that needs more asks one question at a time, and one that is not ready here is
  greyed out with the exact fix beside it. Output prints above the input line. It follows
  the window when it is resized, and needs a terminal and the new `terminal` extra
  (prompt_toolkit); otherwise the numbered menu appears as before.
- One list of commands (`dexraflow/commands.py`) feeds the numbered menu, the "/" list, the
  help and the README's command table; a test fails if a CLI command is missing from it.

### Changed

- With nothing set up, `dexraflow doctor` points to the guided setup (`dexraflow` with no
  arguments) as well as `.env.example`, ends with "Next: dexraflow", and prints each fix once:
  "Worth following up" names the checks that share a fix together, and the details point to it.
- The README starts with "Try it in a minute", puts the demo before connecting HubSpot, and
  says what `ask` needs and which message comes first.
- `dexraflow suggest apply` shows the change and writes it only after a yes, like `ask` and
  `owners pick`: every change to rules.yaml now asks first.
- `dexraflow suggest undo [n]` and `dexraflow ask undo [n]` both undo from the one history of
  rules changes, whatever made the change, and both take an optional change number.
- The setup check passes Python 3.10 to 3.12, the versions the tests run on, and warns on a
  newer one instead of calling it supported.
- An escalation waiting for approval says "Manager told; reassignment waits for your approval".
- With no other rep to reassign to, an escalation says "Manager told; no other rep to reassign to":
  the message goes out at once and nothing waits for approval.
- CI runs on Linux only, with Python 3.12 for draft pull requests and 3.10 to 3.12 for pull
  requests ready for review and for main; macOS and Windows run when the workflow is started
  by hand. A newer commit cancels the older run, pip downloads are cached, and a change to
  documentation or images runs only the tests that read those files.

### Fixed

- `dexraflow demo` fits the terminal: every line wraps to its width (up to 100 columns), the
  Slack messages read as plain words without Slack's asterisks, and output to a file or a
  pipe keeps whole lines.
- The Slack card for an undo shows the owner going back (Riley Example → Nobody) and no
  waiting time.
- A run with nothing new to do says so and lists the requests still waiting on a person,
  including those you undid ("undone by you, no owner"), instead of calling them on track. An
  undone action is never retried.
- A dry run says it is one even when some rules are off, and "Would do (not done)" counts only
  rules that are on.
- The stuck-step suggestion counts each request once ("11 of 11 stuck requests").
- Changing a value in rules.yaml keeps the comment after it in the same column.
- HubSpot owners are read across every page, not only the first 100.

## [0.3.0] - 2026-11-28

### Added

- Promises: a connector can declare what its tool promises to do (what goes in, what should
  come out, the window, how each side is counted, and whether a single miss is normal), so
  tools that are not form-to-CRM can be checked for silent breaks. See docs/promises.md.
  HubSpot's form, owner and reply path is the first declared set; what it does is unchanged.
- Four checks for any promise that read only ids and times: nothing came out, volume
  dropped against the same weekday, items stuck past their window, and a fill rate below
  the declared minimum for fuzzy promises.
- The audit and the setup check say which promises could not be checked because a tool
  does not expose one side, and never count that as a failure. The spam-filter note comes
  from the HubSpot forms connector.
- `dexraflow connector new` scaffolds a promise and two promise fixtures, and
  `dexraflow connector check` fails without a promise or without a kept and a broken case.
- `dexraflow rules init` writes the packaged default `rules.yaml` to the current folder, and
  never overwrites one that is there.

### Changed

- The welcome banner follows the terminal's width, read each time it is drawn: the full
  mark at 100 columns or more, a smaller mark from 80 to 99, and one line below 80. The
  logo mark is sampled from the app icon SVG, now shipped in the package. The banner is
  drawn again whenever the home screen comes back, and a new `clear` menu entry clears the
  screen and redraws it. It is left out with `NO_COLOR`.
- The audit's progress is one dim line, rewritten in place on a terminal and cleared when
  the result prints; plain mode keeps one line each. "You can run the same command again"
  is shown only when an audit is stopped.
- The audit's funnel starts at real people, with bars on one scale and the count and share
  on each row; how submissions became requests is one dim line under the verdict. Rows
  with a zero count and tables with one row are left out; `audit --details` shows them.
  The coverage block is dim.
- The audit's follow-up list says how long each request has waited and what to do next,
  instead of repeating the reason. The audit header names the period it covers.
- The home menu says the scorecard covers "the last 7 days" in those words.
- `suggest`, `ask` and `doctor` say the same thing when there is no rules file: create one
  with `dexraflow rules init`, or copy rules.yaml from the repository.
- The home screen takes `?`, `help` and `/help` alike, and the banner and the menu end with
  the same hint: "Type a number or a command name, or ? for help."

## [0.2.0] - 2026-11-28

### Added

- `dexraflow` with no arguments opens a home screen: the version, one status line (HubSpot
  connected or not, writes on or off, Slack set or not) and a numbered menu of demo, audit,
  run (always a dry run), scorecard, suggest, ask and doctor, each marked read-only or able
  to change things. Pick by number or name; `/help` and `/quit` work.
- On the first run, with no `.env`, a setup wizard asks for the HubSpot access token (hidden
  input), the portal id and an optional Slack webhook, writes `.env` readable by its owner
  only with just those values, and runs the setup check. It never sets
  `ALLOWED_WRITE_PORTALS`.
- A welcome banner on the home screen and before the setup wizard, once per session: the
  DEXRAFLOW wordmark and the logo mark drawn from the app icon, in the website's brand
  colours (truecolor, or the nearest 256 colours), and one short line on terminals narrower
  than 80 columns. It is left out with `--no-banner`, `--plain`, or when the output is not
  a terminal, and has no colour when `NO_COLOR` is set.
- `--plain` for plain text and `--mask` to hide the middle of email addresses. Plain text is
  also used when the output is not a terminal or `NO_COLOR` is set.
- `dexraflow audit`: a read-only look back over the last 7 to 365 days (90 by default). It
  shows how many demo requests reached the CRM, got an owner and got a reply, the count in
  each leak class per form and per month, and what happened next to each leaked request.
  It can write a one-page HTML report and a follow-up CSV, print totals only with
  `--summary`, resume after an interruption, and store the audited requests as backfilled
  history. Backfilled requests never trigger actions or messages.
- Optional CRM reads used by the audit: contacts by email in bulk, first replies in bulk,
  and the deals linked to a contact (capability `read_deals`). HubSpot implements them with
  batch reads.
- The first `dexraflow run` on a new install offers the audit once, and `dexraflow demo`
  ends with a sample audit.
- `dexraflow demo --short` shows only the first three steps, for the README recording.
- A connector kit. Three documented interfaces (CRM connector, lead source, notifier), a
  reusable contract test suite for each that runs on a fake HTTP layer, and the commands
  `dexraflow connector new`, `check` and `list`. See CONNECTORS.md.
- Connectors declare their capabilities and a status (official, community, experimental).
  The engine skips a check the CRM connector cannot support and says which one and why.
- AGENTS.md, CLAUDE.md and `prompts/add-connector.md` for building a connector with a
  coding agent.
- `generic_webhook`, an experimental lead source that reads submissions from any JSON
  endpoint. Built with the kit as its first use.
- `dexraflow doctor`: a read-only setup check of the Python version, the rules file, each
  setting, the HubSpot key and each scope the switched-on rules need, Slack, storage, the AI
  key, and the clock and time zone. `dexraflow run` makes the same checks first and stops
  on a failure.
- Error codes. Every error states what happened, the likely cause and the next step, with a
  code that is an anchor in the new TROUBLESHOOTING.md. `--debug` shows the stack trace.
- `rules.yaml` is checked when it is loaded, and a mistake is reported with its line and field.
- A list of what a run will skip and why, printed before the run, and a page per connector
  listing what it supports and what it does not.
- A run lock, so two runs never work on the same storage at the same time.
- Messages Slack did not take are kept and sent on the next run.
- A local rotating log file (`dexraflow.log`), off the screen, with secrets masked.
- `dexraflow report-bug`: a summary that is safe to paste into an issue.
- `dexraflow run` exits with code 3 when it finished but skipped items. The exit codes are
  listed in TROUBLESHOOTING.md.
- `dexraflow doctor` warns when the rules file sets no `timezone` and names the zone assumed.
- AI calls have an explicit timeout (`DEXRAFLOW_AI_TIMEOUT`, default 120 seconds).
- CI on Linux, macOS and Windows, with a test that builds the package and installs it from
  the built file.
- `DEXRAFLOW_NOTIFIER` selects a notifier by name. Without it nothing changes: Slack when
  `SLACK_WEBHOOK_URL` is set, the terminal otherwise.

### Changed

- `demo`, `audit`, `run`, `scorecard` and `doctor` start with a one-sentence verdict, then a
  short summary, a highlighted "Worth following up" block, the details and a "Next:" line.
  Colour (red, green, yellow) is used only in a terminal. Exit codes are unchanged.
- The audit shows a funnel (submissions, real people, in the CRM, got an owner, got a
  reply), says why submissions became people, calls a webhook a source rather than a form,
  uses singular words for one request, and its header says that nothing is changed in your
  tools and a local history file is kept.
- On Windows, `colorama` is installed to show colour in older consoles.
- The look-back audit shows each HubSpot form by its name instead of its id. If a name
  cannot be read, the id is shown and the report says why. This uses the `forms` scope the
  audit already needs.
- The README explains what Dexraflow is for before setup, with diagrams of how it works,
  a table of commands, folding sections and common questions. It no longer says a hosted
  version exists; one is planned.
- The scorecard's "Reached the CRM" line says how many requests only reached it because
  Dexraflow created the contact.
- The scorecard's "Caught by Dexraflow" line states the requests caught, the actions done
  and the actions waiting for approval, and "What Dexraflow did" has a total. An undone
  action still counts as done and is shown as undone. Actions on requests older than the
  period are counted on a line of their own.
- A suggestion that names a rep states why, with the numbers. When no rep clearly stands
  out, the suggestion leaves the rep open: `dexraflow suggest apply <id> <owner>`.
- The demo says how many older sample requests the scorecard includes.
- Every outside call has a timeout and is retried on a rate limit or a temporary failure,
  waiting as long as the service's `Retry-After` header asks. A call that creates a record
  is repeated only when the service clearly did not act on it.
- When a source or a lead cannot be read, it is skipped, recorded and reported at the end
  of the run and in Slack, and the rest of the run continues. A lead whose contact could
  not be looked up is never treated as having no contact.
- An action is marked as in progress before the CRM is touched. A failed action records
  what was and was not done; one that changed nothing is tried again by later runs in
  `auto` mode, up to five times.
- A run stops before any CRM write when storage is unavailable.
- Warnings are no longer printed to the screen; they go to the log file, or to the screen
  with `--debug`.
- Text files are read and written as UTF-8 on every system, and an edit of `rules.yaml`
  keeps the file's own line endings.

### Fixed

- A message that was already kept, or an action that already existed, left a database
  transaction open.

## [0.1.0] - 2026-11-27

### Added

- Four checks on every demo request, each in its own file: a form fill with no contact, a
  contact with no owner, no logged reply (reminder), and still no logged reply (escalation).
- Actions with three modes per rule: `off` (report only), `suggest` (wait for approval) and
  `auto`. Every write is off by default.
- An action log that never acts twice on the same lead for the same check, with undo for
  owner changes.
- `rules.yaml` with a rules schema, safe line-level edits, a change history and undo.
- SQLite storage behind a storage interface.
- A scorecard: requests received, time to owner, time to first reply, and what was caught.
- An inbound webhook that accepts leads from any form tool, guarded by a shared secret.
- `dexraflow suggest`: rule changes proposed from your history with plain code, no AI.
- `dexraflow ask`: rule changes in plain words through a model, validated against the
  schema and applied only after confirmation. The model never sees lead or contact data.
- HubSpot and Slack connectors behind interfaces, with a write guard on every CRM write.
- The `dexraflow` command: `demo`, `run`, `apply`, `undo`, `scorecard`, `suggest`, `ask`.
- `dexraflow demo`: the whole flow on built-in made-up data, with no accounts and no keys.

[Unreleased]: https://github.com/dexraflow/dexraflow/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/dexraflow/dexraflow/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/dexraflow/dexraflow/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/dexraflow/dexraflow/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/dexraflow/dexraflow/releases/tag/v0.1.0
