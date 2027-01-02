# Recovery: repair the HubSpot side of a half-finished n8n workflow

**Dexraflow — Self-healing infrastructure for GTM systems.** Approval-based recovery of partially
completed n8n-to-HubSpot workflows for supported CRM operations, of a missing lead in a lemlist campaign,
and of the Slack message that tells your team about the lead.

> **Experimental.** Tested on a real n8n 2.50.21 and one HubSpot developer test account, with made-up
> contacts. The Slack message was tested in one private Slack channel, and adding a lead in one
> lemlist test campaign that could not send, for one lead and for up to 100 in one execution. Nobody has used it on real leads yet. See
> [what was tested on what](validation.md). Start with the [sandbox procedure](#try-it-on-a-sandbox).

- [The problem](#the-problem)
- [What it can recover](#what-it-can-recover)
- [See it work, offline](#see-it-work-offline)
- [Set it up](#set-it-up)
- [Write a policy](#write-a-policy)
- [Add a missing lead to a lemlist campaign](#add-a-missing-lead-to-a-lemlist-campaign)
- [Send a missing Slack message](#send-a-missing-slack-message)
- [From detection to a verified repair](#from-detection-to-a-verified-repair)
- [Several leads in one execution](#several-leads-in-one-execution)
- [Get an alert when a step keeps failing](#get-an-alert-when-a-step-keeps-failing)
- [Commands](#commands)
- [What is guaranteed, and what is not](#what-is-guaranteed-and-what-is-not)
- [Failure classes](#failure-classes)
- [Try it on a sandbox](#try-it-on-a-sandbox)
- [Troubleshooting](#troubleshooting)
- [Add a connector](#add-a-connector)

More: [what is supported and what is missing](capabilities.md), [what was tested on what](validation.md),
[test environment](test-environment.md), [technical design](design.md), [benchmark](benchmark.md).

## The problem

An n8n workflow creates a contact in HubSpot, then a later step fails. The contact has no score, no
owner and no follow-up task. Running the workflow again can overwrite newer data or create a second
task. Leaving it alone loses the lead.

Dexraflow recovers the intended business outcome, not the failed execution. It reads what n8n did,
reads what HubSpot shows now, and proposes only what is proven missing. After a person approves
that exact plan, it writes once and reads the result back.

**Repairing a record is not the same as resuming a workflow.** Dexraflow never resumes, retries or
edits an n8n workflow. Steps that send an email or call a tool not listed below stay undone, and the plan lists
them. The cause in the workflow stays too: `dexraflow recovery report` lists what to fix there.

## What it can recover

HubSpot contacts, one record per plan, and for the same lead one lemlist enrollment and one Slack message.
An execution that handled [several leads](#several-leads-in-one-execution) gets one plan for each.

| Situation | What Dexraflow does |
|---|---|
| The contact exists, but its properties were not updated | Proposes the missing values, from the step you name |
| A step timed out, and the write may have worked | Waits, reads HubSpot, and proposes only what is proven missing |
| The owner was not assigned | Proposes the owner from your routing table, only on a contact without an owner |
| The follow-up task was not created | Proposes it only when n8n provably never tried, or HubSpot refused it, and [no other step](#when-the-workflow-handles-a-failure-itself) can have done it |
| A wrong mapping wrote a wrong value | Proposes the right value, only with `correct_mapping: true`, and only when this step's own write is the newest change |
| The lead never got into its lemlist campaign | Proposes it only when lemlist shows the person in no campaign and not opted out. [How it works](#add-a-missing-lead-to-a-lemlist-campaign) |
| The Slack message about the lead was not sent | Proposes it only when n8n provably never sent it, or Slack refused it, and [no other step](#when-the-workflow-handles-a-failure-itself) can have done it. [How it works](#send-a-missing-slack-message) |

**Not supported**, and reported as such: other destinations and objects, creating contacts,
associations, emails, several leads in one execution without `max_batch_size`, looking into sub-workflows, test runs with
pinned data, anything n8n no longer has the data of.

## See it work, offline

```bash
dexraflow recovery demo
```

No account, no key, no network, made-up data. It repairs one lead, runs everything a second time
without another write, handles a timeout whose write had worked, and refuses a case it cannot prove.

## Set it up

1. In n8n, open Settings, then n8n API, and create a key with `execution:read` and
   `execution:list` only. On plans without key scopes the key can do more: keep it safe.
2. In the workflow's settings, save failed and successful executions. Without saved failures there is
   no evidence, and without saved successes Dexraflow cannot rule out a newer one, so it proposes
   nothing. Turn on `Save execution progress` too: without it a crash leaves only placeholders.
   n8n must be recent enough to list executions by start time: 2.35 cannot, 2.40 can.
3. Add to `.env`:

   ```bash
   N8N_API_URL=https://n8n.example.com/api/v1
   N8N_API_KEY=
   ```

   `HUBSPOT_ACCESS_TOKEN` and `HUBSPOT_PORTAL_ID` are the ones the rest of Dexraflow uses.

| Permission | Needed for |
|---|---|
| n8n `execution:read`, `execution:list` | reading executions |
| HubSpot `crm.objects.contacts.read` | reading contacts and their tasks |
| HubSpot `crm.objects.owners.read` | checking that an owner is active |
| HubSpot `crm.objects.contacts.write` | `apply` only |

To keep reading and writing apart, give `HUBSPOT_ACCESS_TOKEN` the read scopes only, and put a second
key in `HUBSPOT_WRITE_TOKEN`. Only `apply` uses that one, for its reads too, so it needs all three
HubSpot scopes above. `apply` also needs the
account's id in `ALLOWED_WRITE_PORTALS`, which is empty by default.

## Write a policy

A policy says which outcome a workflow should have, where each right value comes from, and what
Dexraflow may correct. It is separate from the promises Dexraflow checks, which stay read-only.

- [qualification.yaml](../../examples/recovery/qualification.yaml): properties only. Start here.
- [full-handoff.yaml](../../examples/recovery/full-handoff.yaml): properties, owner and task.
- [slack-message.yaml](../../examples/recovery/slack-message.yaml): a property and a Slack message.
- [lemlist-enrollment.yaml](../../examples/recovery/lemlist-enrollment.yaml): a property and a lemlist enrollment.
- [batch-handoff.yaml](../../examples/recovery/batch-handoff.yaml): several leads in one execution.

```bash
dexraflow recovery validate policy.yaml                        # is the file right? Needs no account
dexraflow recovery validate policy.yaml --execution-id 7001    # does it fit this real run?
```

The examples are short. Most workflows need one or two words more:

| Your workflow | The words for it |
|---|---|
| tells only some people, or about some leads only | [`only_when`](#a-step-that-is-done-only-for-some-leads) |
| has form fields or data about a person that are sometimes empty | [`when_empty: leave_out`](#each-field-by-itself) |
| must not overwrite what a sales rep wrote | [`when_changed` or `when_filled: keep_theirs`](#each-field-by-itself) |
| writes the same value for every lead | [`value`](#each-field-by-itself) |
| makes a task with the lead's name, or with a due date | [`subject_parts`, `due_in_days`](#the-follow-up-task) |
| gives all other regions to one owner | [`otherwise`](#an-owner-for-all-other-values) |
| has a step that may fail, such as a row in a sheet | [`accept_failures_of`](#steps-that-the-policy-does-not-cover) |
| goes on after an error, so that n8n calls the run successful | [`check_successful`](#runs-that-n8n-calls-successful) |
| runs every day, and nobody would see it stop | [`expect_run_every_hours`](#a-workflow-that-stopped-running) |

A policy is always about one contact in HubSpot. It has at most one Slack message, one task and one enrollment. For a second
channel write a second policy, with another name. It cannot describe an email, a deal, a company, a note or a row in a sheet.

### Compare a policy with a real run

Do this before you trust a policy. Choose a run in which every step worked and whose contact is still in HubSpot. With
`only_when`, compare one run of each kind: a hot lead and a cold one. The command only reads. It makes no plan, and it stores nothing. It says, line by line:

- whether the run is of this workflow, and whether each step is there, with names that are near
- whether each value is there and what it is (text, a number, an email address), never the value itself. If it is in
  another place, such as `body.email`, it says where
- whether the values pass the policy's own limits and routes
- whether each [`only_when`](#a-step-that-is-done-only-for-some-leads) says the same as n8n did in this run, and whether `decided_at` leaves out a step that decides too
- which step of the policy n8n left out on purpose, when the policy has no `only_when` for it
- which values the run does not have, and no step that was due needs: that is `look at`. Compare a run in which the step was due too
- whether the contact of the run is in HubSpot, whether HubSpot has each property, whether each owner is active, and whether the Slack channel and the lemlist campaign can be read
- whether the message is a [question that waits for an answer](#send-a-missing-slack-message), which Dexraflow does not send
- which steps that the policy covers go on after an error while [`workflow.check_successful`](#runs-that-n8n-calls-successful) is off
- which other steps can write, as far as their settings tell. Dexraflow does not check those. What code in a step does is not known

| Word | Meaning | Exit code of the command |
|---|---|---|
| `fits` | This is as the policy says | 0, when nothing is wrong or not checked |
| `wrong` | This policy does not work for this run | 1 |
| `not checked` | Dexraflow could not look: no key for that service, no answer, no contact, or the step did not finish in this run | 4, when nothing is wrong |
| `look at` | Nothing wrong, but you should know it | does not count |

"Fits this run" does not mean that the policy is right. Another run can go another way, and nobody can tell from a run
whether the values are the ones you want. It needs `N8N_API_URL` and `N8N_API_KEY`. Without the key of another service,
what only that service knows is "not checked". Tested with simulated services only.

### The settings

| Setting | Meaning |
|---|---|
| `mode` | `approval_required`, or `read_only`, whose plans cannot be approved |
| `workflow.id` | The workflow's id in n8n |
| `workflow.fingerprint` | Optional. Refuse executions of any other version of the workflow. `recovery inspect --execution-id <id> --json` shows it (without `--policy`) |
| `workflow.check_successful` | Optional, `false` by default. `true`: `detect` also checks the runs that n8n calls successful. [What this means](#runs-that-n8n-calls-successful) |
| `workflow.accept_failures_of` | Optional. A list of steps outside of `outcome` that may fail without anybody having to look. [What this means](#steps-that-the-policy-does-not-cover) |
| `workflow.expect_run_every_hours` | Optional, 1 to 336. `detect` says when no run started for longer than this. [What this means](#a-workflow-that-stopped-running) |
| `sources` | A short name for each n8n node a value may come from |
| `subject.key`, `from` | How the contact is found: `hubspot_contact_id` (best), `email`, or `contact_property` |
| `subject.correlation` | A value, such as the email, that tells later executions about other leads apart. Take it from the first node, so that an execution that stops early has it too. Recommended |
| `outcome.step` | The n8n node that should have written the properties |
| `outcome.required_fields` | Each property, its source (`expected_from`) or a fixed `value`, and optionally `type`, `min`, `max`, `one_of`, `when_empty`, `when_changed`, `when_filled`. [What the last three mean](#each-field-by-itself) |
| `outcome.owner` | The node, and either `expected_from` or `route_by` with `routes`, and optionally `otherwise`. [An owner for all other values](#an-owner-for-all-other-values) |
| `outcome.task` | The node, the task's `subject` or `subject_parts`, and optionally its fixed `body` and `due_in_days`. [The follow-up task](#the-follow-up-task) |
| `outcome.enrollment` | The lemlist campaign: see [below](#add-a-missing-lead-to-a-lemlist-campaign) |
| `outcome.message` | The Slack message: see [below](#send-a-missing-slack-message) |
| `only_when` | Optional, for each of these and for the properties: the leads that it is done for. [How it works](#a-step-that-is-done-only-for-some-leads) |
| `preconditions` | Properties that must have a given value, or nothing is proposed. Not one that the plan itself sets, when there is also an owner, a task, an enrollment or a message |
| `recovery.max_batch_size` | How many leads one execution may have, 1 to 1000 (default 1). More than 1 needs `subject.correlation`. A line of `outcome.message.include` cannot be called `Lead` then. With 1, nothing says how many items were refused in front of the lead. [How it works](#several-leads-in-one-execution) |
| `recovery.max_attempts` | 1 to 5, counted per operation, across plans. What was stopped before it was sent does not count |
| `recovery.approval_expiry_minutes` | How long an approval lasts, 1 to 1440 |
| `recovery.settle_minutes` | How long to wait after a lost answer before looking (default 5) |
| `recovery.correct_mapping` | Allow correcting a value this step itself wrote wrongly (default false) |

A policy holds no code: no expressions, templates or commands. Some properties cannot be set by a
recovery, such as the email and the lifecycle stage. An unknown setting is an error, not ignored.

### Each field by itself

Without more words, one field stops all of them: when a source is empty, or somebody changed one of the properties in HubSpot, a person has to look at the contact. With these words the other fields can still be repaired:

```yaml
  required_fields:
    jobtitle:    {expected_from: lead.title, when_empty: leave_out}
    phone:       {expected_from: lead.phone, when_changed: keep_theirs}
    company:     {expected_from: lead.company, when_filled: keep_theirs}
    lead_source: {value: "Website form"}
```

| Words | Meaning |
|---|---|
| `when_empty: leave_out` | The source step ended well and has no value there: the property stays as it is in HubSpot. It is not cleared |
| `when_changed: keep_theirs` | The property was changed or cleared in HubSpot after the execution started, by anybody: that stays |
| `when_filled: keep_theirs` | HubSpot has any other value already, also an old one: that stays. Only an empty property is filled. Alone, a property that somebody cleared after the execution started still needs a person |
| `value: "..."` | The same value for every lead, instead of `expected_from`. Put text in quotes. No templates |

Each of them has only this one word. Without it, all is as before. In `include` of a [lemlist enrollment](#add-a-missing-lead-to-a-lemlist-campaign) or a [Slack message](#send-a-missing-slack-message) a line can have `when_empty` or a fixed value too:

```yaml
    include:
      Score: source.qualification_score
      LinkedIn: {from: lead.linkedin, when_empty: leave_out}
      Source: {value: "Website form"}
```

**Do not leave out a variable that the text of a lemlist email uses.** The email could then be sent with a hole in it.

What you can count on:

- **The plan names each field that it leaves as it is, and why**, under "Not fixed by this plan". That is a part of what you approve. When it is not the same any more at `apply`, nothing is written and you plan again.
- **An empty value and a missing one are two things.** "is empty" means the field is there, with nothing in it. "is not in the output of" means the step gave no such field: it can have another name now, and then it is left out for every lead. `detect` also names a missing field for runs that are otherwise complete.
- **A failed step is never "empty".** When the source step, or any step that began before it, failed or may have failed, the value is "not known", and nothing is proposed for that change. That holds also for a step in `accept_failures_of`.
- When no field at all has a value, the contact is "not known" and never complete.
- **To keep wins over `correct_mapping`.** A property with a keep word is left alone also when this step itself wrote it wrongly.
- What Dexraflow writes has to be there when it reads it back. When something else overwrites it right away, the plan has failed, also for a property with a keep word.
- **When the plan is done, the contact counts as finished for this execution and this policy.** What was left out is not written later, when the source has a value. A property that you add to the policy afterwards is not written either. The plan says so.

It was tested with simulated services only, not with a real account.

### The follow-up task

Many teams have the lead's name in the title of the task, and a due date:

```yaml
  task:
    step: Create follow-up task
    subject_parts:
      - {text: "Follow up with"}
      - {from: lead.First name}
    body: Qualified lead. Reply within one business day.
    due_in_days: 1
```

| Words | Meaning |
|---|---|
| `subject` | The same title for every lead |
| `subject_parts` | In place of `subject`: 1 to 10 parts, in this order. `text` is fixed, in quotes. `from` is a value from `sources`. There is one space between two parts, and none before a text that begins with a sign such as `:` or `)`. No templates |
| `when_empty: leave_out` | Next to `from`: the title is made without this part when the value is empty. The plan names it. Without these words an empty value is "not known", and no task is proposed |
| `due_in_days` | 0 to 365. The task is due so many times 24 hours after Dexraflow makes it. Without it, and with 0, it is due at once |

The plan shows the whole title and when the task is due. Both are a part of what you approve.

**How Dexraflow finds the task that n8n made.** One of these is enough:

- n8n's record has the id that HubSpot gave the task, and the contact has a task with this id. Its title can be another one, also one that somebody changed later.
- The contact has a task with the title from the policy, made after the execution began. Capitals, more than one space and the kind of apostrophe make no difference.
- The task has Dexraflow's own line in its note. So it is found again after a lost answer, on a later day and under another title.

When n8n's record has an id and the contact has no such task, a person has to look: somebody may have deleted it.

**Another task on the contact.** Somebody may have made a task by hand, in other words. Dexraflow cannot know whether it is for the same work. It says so: `please check: the contact has 1 other task from after this execution began, with another title`. Look at the contact before you approve. When such a task comes after the plan was made, `apply` writes nothing and you plan again.

What `due_in_days` does not do:

- It counts from the moment of the write, not from when the lead came in, and not from your approval.
- It knows no time of day, no time zone, no weekend and no holiday. A task made on Friday with `due_in_days: 1` is due on Saturday.
- Dexraflow reads back that the task is there. It does not compare the due date, and does not correct the due date or the owner of a task that exists.

**A task without an owner.** It is in nobody's own list, so it is not "done" when it should have an owner. Dexraflow then shows `CONFLICT` with exit code 5, and a person has to look. What tells that it should have one:

- the policy has `outcome.owner`, and it is due for this lead. Or
- the step is n8n's own HubSpot node, and an owner is filled in there.

n8n's HubSpot node can be the cause. It leaves the owner out, without an error, when `Owner ID` comes as text or is empty, and HubSpot's ids in n8n are text. Put `Number(...)` around it: `{{ Number($json.properties.hubspot_owner_id) }}`. When the contact has no owner, the id stays empty, and the task gets none. Nodes older than version 2.2 do not send it as the task's owner at all. This was read in the source of n8n 2.50.21, not tried there.

| The task | Dexraflow says |
| --- | --- |
| has any owner, also another one than the policy names | done. A colleague may have taken it, and it is never changed |
| is completed | done, with or without an owner |
| has no owner, and neither the policy nor n8n's HubSpot node names one | done, and the line says that it has no owner. This is for teams that share their tasks |
| has no owner, n8n's HubSpot node takes it from the data of the run (`{{ ... }}`), the contact has none either, and the policy names none | not known, exit code 4, a person has to look |
| has no owner, and for another reason it is not known that it should have one | not known, a person has to look |
| HubSpot does not say whether it has one | not known, when it should have one |

- **Your tasks have no owner on purpose, but your contacts do?** Put the task into a policy of its own, without `outcome.owner`.
- **You leave the task to everybody when the contact has no owner?** No word in the policy says that this is meant, so Dexraflow asks at each look. Give the task an owner or complete it. Or make those tasks in n8n with
  a HubSpot node of their own, without an owner, behind an IF node.
- An HTTP Request node is not read for an owner. There only the policy tells.
- Until the task has an owner, a Slack message and a lemlist enrollment of the same policy wait.
- Dexraflow does not fill in the owner. Do it in HubSpot. The next look then says done.
- A task that Dexraflow makes gets the owner that the plan shows. It is read back: when HubSpot shows no owner, the result says so, and the task is not made again.

### An owner for all other values

```yaml
  owner:
    step: Assign owner
    route_by: lead.region
    routes: {emea: "101", amer: "102"}
    otherwise: "103"
```

`otherwise` is the owner for a value that no route names. The plan then says so, with the value: `no route in the policy names 'apac', so this is the owner for all other values`. It is not used when the value is empty or missing, or when it differs from a route only in capitals or spaces, such as `EMEA`: that stays "not known". A route with the name `default` is not this. It is only for leads whose value is the word "default". Use `otherwise` only when your workflow does the same.

### Names of fields with spaces

A form can have a field called "First name". Write it as it is: `lead.First name`. Each space has to be a single one, between two words. Besides letters from a to z, digits, `_`, `-` and these spaces nothing is allowed: a field such as "What is your budget?" needs another name in n8n first, for example with a Set node.

All of this was tested with simulated services only, not with a real account.

### A step that is done only for some leads

Many workflows tell sales about hot leads only. When something before the IF node fails, the message is missing, and n8n does not say whether it was wanted: the IF node never ran. Then Dexraflow leaves it to a person. Write your own rule into the policy, and it can tell:

```yaml
  message:
    destination: slack
    step: Tell sales about a hot lead
    only_when:
      decided_at: ["Hot?"]
      all:
        - {value: lead.tier, is: hot}
        - {value: lead.score, at_least: 80}
```

`only_when` can stand in `outcome.owner`, `task`, `enrollment` and `message`. For the properties it stands in `outcome` itself, next to `outcome.step`. Each has its own.

| Words | Meaning |
|---|---|
| `decided_at` | The steps of the n8n workflow that decide whether this one runs: the IF, Switch or Filter node, and every other step before it that can hand on nothing, such as a Code node or a request that reads. `inspect` prints the names that it found. Put them in quotes: YAML cannot read `[Hot?]` |
| `all` | The lines of the rule. Each one has to hold. There is no "or" and no formula |
| `value` | A value from `sources`, such as `lead.tier` |
| `is`, `is_not`, `one_of` | Exactly this text, number, or true or false |
| `at_least`, `at_most` | A number, with the limit itself |
| `filled` | `true`: there is a value. `false`: the field is there and empty |

There are three answers:

- **Due**: every line holds. The step is checked and planned like any other, also when the IF node never ran. The plan shows the rule and the values: `only when lead.tier is hot (here: "hot"). Decided in n8n at 'Hot?'.` They are a part of what you approve, and are read again before the write. When one is another by then, nothing is written.
- **Not due**: a line clearly does not hold, the step did not run, and a step in `decided_at` was on its way. That is a good end, like "complete": exit code 0, no alert, and nothing to do. In a plan for the rest it stands under "Not due for this lead, so not done".
- **Not known**: all else. A person has to look.

"Not known" is the answer more often than you may think, so that no guess is ever written:

- **Your rule and the workflow do not agree.** The rule says no, and the step ran or failed. Or the rule says yes, and the IF node ran and sent the lead another way. Dexraflow says so and proposes nothing.
- A value differs only in upper and lower case or in spaces, such as `Hot` and `hot`. n8n can have taken them for the same or not.
- A value is missing, is of another kind, or looks like a key. An empty value is only an answer for `filled`. The step that gives it failed, or may have failed.
- "Nobody was found" and "no address" are often a missing field, not an empty one: the step gives `{}`, or no item at all. Then each such run is "not known", with exit code 4. Name a value that the step always gives.
- `decided_at` leaves out a step that could have kept the workflow from this one, or names one that the workflow does not have.
- Two steps in `decided_at` decide, one of them had the value that your rule says no to and let the lead go on, and something failed before the other could decide. Your rule and the one in n8n may not be the same.
  In a run that n8n calls successful, that is a step that failed and went on, and from which the other step can be reached. A step that is set to never fail, such as an HTTP Request node with "Never Error",
  does not count: n8n's record shows it as one that worked.

**What to take care of:**

- **The rule is a copy.** When somebody changes the IF node in n8n, change the policy too. Dexraflow does not read what the IF node asks. It only sees when the two do not agree about a run.
  So [compare the policy](#compare-a-policy-with-a-real-run) with a run of a hot lead and one of a cold lead, now and after each change of the workflow.
- **A wrong rule can send a real message or start a real email** for a lead that should have none, after a failure before the IF node. Your approval is the last stop: read the line "For this lead".
- A step before it that writes to a CRM and that the policy does not cover [still holds the message back](#nobody-is-told-about-a-record-that-was-not-written), also behind the same IF node.
- A failed step that the policy does not cover still needs a person, also when nothing is due for the lead.
- Leads that were open before you wrote the rule are closed when they are looked at again. `detect` looks back 24 hours. For older ones, use `inspect` with the execution.

With [`check_successful`](#runs-that-n8n-calls-successful) this is what keeps healthy runs quiet: a cold lead without a message is "not due", and no longer a skipped step that somebody has to look at.

It was tested with simulated services only, not with a real account.

## Add a missing lead to a lemlist campaign

When a workflow stops half-way, a qualified lead may never reach its outreach campaign. Dexraflow can add
that one person, after the same approval.

> **Adding a lead can start emails to a real person.** So far this was only tested in one campaign without steps,
> so no email was ever sent. Try it first in a lemlist team without a connected mailbox, with an address of yours.

**Set up the key.**

1. In lemlist, create a key under Settings, Integrations. It has no scopes: it can do everything its user can.
2. Add to `.env`:

   ```bash
   LEMLIST_API_KEY=
   ALLOWED_WRITE_CAMPAIGNS=cam_A1B2C3D4E5F6G7H8I
   ```

   The campaign's id is in its address in lemlist. While `ALLOWED_WRITE_CAMPAIGNS` is empty, nobody can be added.
3. Run `dexraflow doctor`. It reads the campaign, says whether new leads launch by themselves, and adds nobody.

**Describe the enrollment** in the policy, and add `enroll_in_campaign` to `recovery.allowed_actions`:

```yaml
  enrollment:
    destination: lemlist
    step: Add to campaign          # the n8n node that should have added the lead
    campaign: cam_A1B2C3D4E5F6G7H8I
    email: lead.email              # must be the contact's email in HubSpot too
    include: {region: source.region}   # variables the campaign's texts use
```

| What lemlist, HubSpot and n8n show | What Dexraflow does |
|---|---|
| The lead is in the campaign | Nothing |
| In no campaign, and the step failed or never ran | Proposes it. After a lost answer only when the settle time is over, with a note to check |
| n8n's record says the lead was added, or that it was in the campaign, and it is not there now | A person has to look. Someone may have removed it |
| Another run of the last 30 days that n8n still has added the same lead, or Dexraflow once saw or added it, and it is not there now | A person has to look, for the same reason |
| lemlist told n8n that the address is in use in another campaign or contact | A person has to look |
| In another campaign | A person has to decide |
| Opted out in HubSpot, unsubscribed in lemlist, or its address or domain is on lemlist's unsubscribe list | Never added |
| Another email address in HubSpot than in the workflow | A person has to look |
| The campaign has ended, is archived or has errors, or the key sees no campaign with this id | Not proposed |
| lemlist refused n8n's request because of the address or the campaign | Not proposed. When it refuses Dexraflow's own request, you can plan and approve it again, up to `max_attempts` |
| lemlist cannot be read completely | Nothing is proposed for the lead. The contact can still be repaired |
| A step before it that writes to a CRM failed, and the policy does not cover it | The lead waits: [why](#nobody-is-told-about-a-record-that-was-not-written) |
| The contact cannot be repaired | The lead waits: nobody is written to on wrong data |
| The execution is more than 30 days old | Not proposed |

- The plan names the campaign, its status, and whether it launches new leads by itself. If any of that
  changes after the approval, nothing is written. When lemlist does not say, the plan tells you to expect emails.
- Dexraflow never launches a lead and never asks lemlist to look up data, which costs credits.
- It is done after the changes in HubSpot and before the Slack message.
- lemlist refuses a lead that is in the campaign already, or in another one. So even when n8n's own request
  arrives late, there is one enrollment.
- A variable can be [left out when it is empty, or have a fixed value](#each-field-by-itself). Do not leave out one that the text of an email uses.
- The lead carries a variable `dexraflowRecovery`, by which it is found again. A request whose answer was
  lost is looked up, and never sent again.
- Values that lemlist already has for the person are kept, and empty ones are filled. A value whose name starts
  with `company` also goes to the company's record, which its other leads share. A value that looks like a template
  is not sent.
- When lemlist knows the person already, the plan asks you to check that nobody removed them from the campaign on
  purpose. It names runs of the last 30 days that may have added this lead.
- For someone Dexraflow added before, lemlist can keep the older `dexraflowRecovery`. If then an answer is lost too,
  Dexraflow says that it cannot tell who added the lead. It does not send again.
- The address is looked up as the workflow wrote it and in small letters. A real lemlist ignored
  capitals, but its documentation does not promise that.
- It can only be undone in part: remove the lead in lemlist. An email that was sent stays sent.

## Send a missing Slack message

When the update of the contact fails, the step that tells the sales channel often never runs. Dexraflow
can send that one message, after the same approval.

> Tested in one private channel, with made-up leads. Use a private test channel first.

**Set up a bot.** The incoming webhook that Dexraflow uses for its own alerts is not enough: it cannot
read the channel, so nobody could check what is there.

1. At <https://api.slack.com/apps>, create an app with the bot scopes `chat:write` and `groups:history`
   (`channels:history` for a public channel). Install it to your workspace and invite it to the channel.
2. Add to `.env`:

   ```bash
   SLACK_BOT_TOKEN=
   ALLOWED_WRITE_CHANNELS=C0123456789
   ```

   The channel's id is at the end of the channel's details in Slack. While `ALLOWED_WRITE_CHANNELS` is
   empty, nothing can be posted.
3. Run `dexraflow doctor`. It reads the channel and posts nothing.

**Describe the message** in the policy, and add `send_channel_message` to `recovery.allowed_actions`:

```yaml
  message:
    destination: slack
    step: Tell the sales channel   # the n8n node that should have sent it
    channel: C0123456789
    text: New qualified lead       # the same words the n8n node uses
    about: lead.email              # a value the n8n node's message has too
    include: {Score: source.qualification_score}
```

`text` and `about` do two things. They are the first two lines of the message, and they are how Dexraflow
recognises the one n8n sent: **a message from an app that has both counts as sent, when `about` is the lead's
own email address.** With a name, a company or a deal it can be about another lead, so a person has to look, unless n8n kept
Slack's id of the message. So use words and a
value that your n8n message really has. If they differ, Dexraflow may not see that message. An email
address is the best `about`: a name can be a part of a longer one, and then a person has to look.

| What the channel and n8n show | What Dexraflow does |
|---|---|
| The message is there | Nothing. More than one is reported as a conflict |
| Not there, and the step never ran, or Slack refused it for its key, permissions or rate limit | Proposes it |
| One there may be it, for example because a person wrote the same words, or `about` is not the lead's email address | A person has to look |
| Not there, but others mention the lead | Proposes it, and says so. One more of them after the approval stops the plan |
| Not there, and the step timed out, or Slack's answer leaves it open | A person has to look. It is never proposed |
| Not there, and the step of n8n is "send and wait for response" | A person has to look. A message from Dexraflow has no buttons, and the workflow would not go on after it. Run the workflow again in n8n |
| n8n says it was sent, and it is not there | A person has to look. Someone may have deleted it |
| The channel cannot be read completely | Nothing is proposed for the message. The contact can still be repaired |
| A step before it that writes to a CRM failed, and the policy does not cover it | The message waits: [nobody is told about a record that was not written](#nobody-is-told-about-a-record-that-was-not-written) |
| The contact cannot be repaired | The message waits: nobody is told about a record that is wrong |
| The execution is more than 30 days old | Not proposed |

- A line of `include` can be [left out when it is empty, or have a fixed value](#each-field-by-itself).
- The message is always the last step of a plan. If a write to HubSpot or lemlist fails, it is not sent.
- It says that Dexraflow sent it, and carries an id by which it is found again.
- A message whose answer was lost is looked for, and never sent again.
- Mentions in values are sent as plain text, so a lead's data cannot notify anyone. A web address in a
  value is shown whole, and Slack makes it a link, so look at it before you approve.
- Replies inside a thread are not seen, and direct messages are not supported. An old message that a reply
  or a share shows again does not count.
- It cannot be undone. An admin can delete it in Slack, but people may have read it.

## From detection to a verified repair

```mermaid
flowchart LR
  n8n[(n8n<br>executions)] -->|read only| E[Collect evidence]
  E --> R[Reconcile]
  HS[(HubSpot)] -->|read only| R
  P[/policy.yaml/] --> R
  R --> C{Classify}
  C -->|proven missing| PL[Plan RP-1001]
  C -->|unknown or conflict| H[Left to a person]
  PL --> A{A person<br>approves}
  A -->|no| X[Rejected]
  A -->|yes| V[Read HubSpot again]
  V -->|anything changed| I[Refused, plan again]
  V -->|unchanged| W[Write once]
  W -->|only here| HS
  W --> B[Read back]
  B --> D[Recovered, failed or uncertain]
  L[(Ledger<br>SQLite)] --- PL & A & W & B
```

```bash
dexraflow recovery detect --policy policy.yaml
dexraflow recovery plan --execution-id 7001 --policy policy.yaml
dexraflow recovery approve RP-1001
dexraflow recovery apply RP-1001
```

**The approval** is for one exact plan. The plan is stored with a digest over its content and the
policy. `approve` shows it and asks you to type its id. Without a terminal, pass `--confirm` with the
code printed under the plan. Approving writes nothing.

`apply` refuses, and asks for a new plan, when the approval expired, the plan or policy was edited,
the record changed, or a later execution is about the same contact. It never makes a new plan and
runs it by itself. `reject` turns a proposal down. `cancel` withdraws an approval not yet applied. It also closes a plan
that was interrupted and cannot be checked any more, for example because n8n removed the execution.
What that plan wrote then stays unknown, so look at the contact first.

The approver's name is the computer's user name or what `--by` says. It is a record, not a login:
anyone who can run the command and read the keys can approve.

## Steps that the policy does not cover

A workflow has more steps than a policy describes: a row in a sheet, a deal, a lookup. Dexraflow does not repair those. When one of them failed, it says so, with n8n's error:

```text
  n8n step Log to sheet: failed, and the policy does not cover it. n8n says: The sheet has no more rows (HTTP 400).
```

- **Such a run is never called complete.** `inspect`, `detect` and `plan` name the step and end with exit code 4 when all else is there. In a batch the lead counts as "not known".
- A plan for the rest names it under "Not fixed by this plan", and that is a part of what you approve.
- Only a step that failed is named in this way. One that did not run is listed in the plan only: the workflow may have gone another way.
- When a step of a batch failed and n8n does not say for which leads, it is named for each lead it can be about.
- n8n's error is shown without keys and email addresses. It can still have another value of the lead in it.
- A run that n8n calls successful is only looked at with [`check_successful`](#runs-that-n8n-calls-successful) or `--include-success`. Without that, a failed step that n8n went on after stays unseen.

If you do not care about a step, say so in the policy:

```yaml
workflow:
  connector: n8n
  id: lead_qualification
  accept_failures_of: [Log to sheet]
```

This holds for every run. A step that `outcome` describes cannot be in the list.

### Nobody is told about a record that was not written

"New deal" in Slack is wrong when the deal was never made. So a Slack message or a lemlist enrollment **waits for a person** when a step before it in the workflow writes to a CRM, the policy does not cover that step, and it

- failed, or
- may have worked or not, and n8n does not say which, or
- was due and never ran, because something before it failed.

What counts as a CRM: n8n's nodes for HubSpot, Salesforce, Pipedrive, Zoho CRM, Copper, Freshworks CRM, Keap, Salesmate, Microsoft Dynamics and HighLevel, and a request to one of them, to Attio or to Close. A read or a search does not count.
A GraphQL request, a request whose server is an expression, a script and a sub-workflow cannot be read, so they are only named with "please check".
A step behind a branch that was not taken does not count either.

- **Another step that writes**, such as a sheet, a database or a request to another address, holds nothing back. The plan names it with "please check".
- The contact is still repaired when nothing else is wrong. Only the message or the enrollment is left out of the plan.
- **A plan that you approved before this version and that is now held waits as a whole.** Nothing of it is written, also not its repair of the contact. It stays approved until it runs out. Plan again to have the contact repaired.
- **A plan from before this version that does not name the failed step is made again when you plan again**, and needs a new approval. This holds for each plan of a batch too. `apply` refuses one whose message or enrollment has such a "please check" now.
- Look at the record first. If the step does not matter for the message, name it in `accept_failures_of`.

## Several leads in one execution

A workflow often gets a list of leads, and only some of them fail. Dexraflow then looks at each lead by itself:
its own evidence, its own plan, its own result.

> Tested with up to 100 made-up leads on a real n8n and test accounts of HubSpot, lemlist and Slack, see
> [record 8](validation.md#record-8-batches-in-a-real-hubspot-lemlist-and-slack). Not used on real leads yet. Start with a few.

n8n does not say what became of every lead. When the request for one item fails, n8n has usually sent the requests of
the others too, keeps no result of any, and names only one that failed. So Dexraflow never takes a failed step to mean
that every lead failed: it calls the others unknown, and reads HubSpot, lemlist and Slack for each.

**Allow it in the policy.** Two settings, as in [batch-handoff.yaml](../../examples/recovery/batch-handoff.yaml):

```yaml
sources:
  lead: Split leads                # the node that hands on one item for each lead
subject:
  correlation: lead.email          # the email address of each lead, in that node
recovery:
  max_batch_size: 200              # an execution with more leads is left to a person
```

Take the **first** node that hands on one item for each lead: outside of any loop, before the first one that writes, and
before the workflow branches. What a branch that starts earlier did cannot be linked to a lead, and is left to a person. An execution with one lead works as before.

```bash
dexraflow recovery plan --execution-id 7001 --policy policy.yaml    # one plan for each lead, together RB-1
dexraflow recovery reject RP-1003                                   # leave one lead out, if you want to
dexraflow recovery approve RB-1                                     # shows every value, for every lead
dexraflow recovery apply RB-1 --max-leads 5                         # start with a few
dexraflow recovery apply RB-1                                       # go on with the rest
```

| A lead is | When | What happens |
|---|---|---|
| complete | Everything is there | Nothing |
| recoverable | Something is proven missing | It gets a plan. What the plan cannot correct is under `not fixed`, and is left to a person |
| with invalid data | A value is empty or outside the policy's limits, and nothing else can be corrected | Listed, with the reason |
| in conflict | Someone changed the contact, or there are duplicates, and nothing else can be corrected | Listed. A person has to look |
| not known | n8n and the services do not settle it | Listed, and never written to |

- **The approval** covers exactly the plans that `approve RB-1` shows. If one is rejected or replaced in between, the code is
  no longer right and you look again.
- **One lead after the other.** Before each, the contact is read again, and n8n's later runs when that list is older than 10
  seconds. A lead that changed, or that another command is working on, is passed over. The others go on.
- **It stops by itself** when the cause is not the lead: a rejected key, a missing permission, a rate limit that does not
  end, an outage, or three leads in a row that could not be done. The rest stays approved. A lead that could not be started
  comes last in the next run.
- **After a stop or a crash**, run `apply RB-1` again. Finished leads are skipped. What was sent and not verified is only read.
  A lead that was interrupted half-way needs a new plan for what is left: run `plan` again. `PARTLY DONE` means that some
  corrections of a lead were written before one failed, and names them. A reason behind `RECOVERED` is something to look at,
  such as a second message, or a contact that was deleted before the next `apply` could look at it again.
- **It can go faster, as an experiment.** `DEXRAFLOW_READ_TOGETHER=1` sends the questions about one lead at the same time. It
  was tried with made-up leads on test accounts only ([record 10](validation.md#record-10-found-by-itself-read-together-and-through-a-server)). See [the design](design.md#reading-together).
- **The approval can end before the batch does.** One lead took about 20 to 27 seconds on the test accounts of
  HubSpot, lemlist and Slack, so 30 minutes are enough for about 65. Raise `approval_expiry_minutes`, or work in parts.
- **Whose contact it is** is checked twice: Dexraflow follows n8n's links only through nodes that are known to keep them, and
  the contact's email address in HubSpot has to be the lead's own. After a Code node that sorts or filters, n8n's links can be
  wrong. An item from there counts only when the lead's own address is in it, under the name it has in `subject.correlation`
  (or as `properties.email`), and the address of no other lead of the batch. So let a Code node hand the address on.
- **An address that is in the batch twice**, or a lead without one, is listed and left to a person. So are a lead that
  n8n's links show to be in the list a second time without its address, or may be there a second time, for example because a step
  before the list had its address twice, two leads that lead to the same contact, and a message whose `about` fits two leads,
  such as their company.
- **One row without an address can hold back a whole batch.** That is so when it is not known whose row it is, and it could be a
  second one of a lead on the list: a Code node, or a node with "Execute Once" such as one lookup of all owners, comes before the
  list together with a Merge, or with a loop that has two ways in or two ways back. Or a second list without addresses is put
  behind the leads. Drop such rows before the Merge.
- **A Merge that joins two different leads into one item**, by position or by a field that they share, mixes them in the workflow
  itself. Dexraflow goes by the address that is left in the item, and cannot see that the rest is about somebody else.
- **What the workflow does once for all leads** is never made for each: a node with "Execute Once", what comes after an
  Aggregate or Summarize node, and a step beside the list that gets one item for all of them, or for several, such as one for each page.
  The same holds for a task, an enrollment or a message of a step in front of the list.
- **A lead that waited for a later round of a loop** counts as "should have run". n8n starts the next round only when the round
  before hands something on. If a filter, an If or a lookup inside the loop can hand on nothing, the loop could have ended
  without this lead, and n8n does not record that. Look at such a plan before you approve it.
  The same holds when two ways lead into one loop and the workflow failed before the loop began: n8n would have let only the
  first way's leads through it.
- **Leads that never got to the list** cannot be seen there. When the workflow stopped before all of them did, for example in
  the second branch of an If in front of it, nothing of that execution is proposed.
  Items that a step in front of the list refused are counted by `detect`, `inspect` and `plan`, and shown again before the approval,
  also when only one lead is left on the list: check in n8n that no lead is missing. The number is a
  hint: when n8n's links do not say what became of an item, it can be too high, and in rare cases too low.
- **Two items of one lead in the step a value comes from**, for example behind a Merge that puts two branches one after the other: when
  they disagree, no value is taken.
- **Take each value from the step that lists the leads, or from one after it.** A place in a list from before it, such as
  `source.body.leads.0.score`, would be the first lead's for everyone, or for everyone on the same page, and is refused.
- **`cancel RB-1`** stops every lead that was not started yet, also while `apply` runs. `reject RB-1` is only for plans that
  still wait for a decision.
- A task or a message that failed for a batch is proposed only for the lead that n8n names. For the others it may have been
  made, so when it is not there a person has to look. If you can, set the step's "On Error" in n8n to **Continue**: then
  n8n keeps a result for each lead, and the others go on.
- **"Continue (using error output)"** also keeps a result for each lead, but one that fails leaves the main path there. Only
  the step that failed is proposed for it. Whether the later steps were wanted is not known, so a person decides.
- **A Slack message that n8n sent and that names two leads of the batch**, such as a lead and who referred it, counts only
  for the one n8n's record names with Slack's id. For the other a person has to look.

## Get an alert when a step keeps failing

Repairing a contact does not fix the workflow. To hear about a step that keeps failing, add
`--notify`:

```bash
dexraflow recovery detect --policy policy.yaml --every 60 --notify
```

When 3 runs in the last 24 hours failed at the same step with the same [cause](#failure-classes),
your Slack channel (`SLACK_WEBHOOK_URL`) gets one message:

```text
Dexraflow: the n8n workflow Lead qualification keeps failing in the same way. In the last 24 hours:
- Update qualification: 3 runs, rate limiting. Turn on Retry On Fail with a longer wait, or send fewer requests at once. Latest execution: 7003
This check changed nothing in HubSpot or n8n. Look at one with `dexraflow recovery inspect --execution-id 7003`
```

- `--alert-after 5` waits for 5 runs. `--lookback-hours 72` counts over three days.
- It counts runs. A retry in n8n is not a second failure, and a repaired contact still counts.
- Only the step that failed is named, also one the policy does not cover. The steps after it are not.
- The same problem is told again after about a day (23 hours) at the earliest, and only when that
  many new runs failed.
- Two causes at one step, such as timeouts and 503 errors, are counted apart.
- Runs that n8n calls successful are looked at only with `--include-success`, or with [`check_successful`](#runs-that-n8n-calls-successful) in the policy.
- At most `--limit` runs are looked at (50 by default), and successful runs count towards it. Raise
  it for a busy workflow.
- A message Slack did not take is sent again by the next look. Run one `detect --notify` per
  workflow: two at the same moment can both send.
- The message names the workflow, the step, the cause and an execution id. It has no contact, value
  or error text. Email addresses and web addresses with a path or port are taken out of the
  workflow's and step's names. Other text in those names is sent as it is. Without Slack it is printed.

It looks only while the command runs, or when cron starts it. **When n8n cannot be read, or HubSpot
rejects the key or cannot be reached at the start, it prints that and sends no message.** So no alert
does not prove that all is well. When only contacts cannot be read, the steps that n8n shows as failed
are still told.

## Runs that n8n calls successful

n8n says that a run was successful when no step stopped it. The contact can still be wrong: a step was set to go on after an error, a branch ended early, or HubSpot said yes and
changed nothing. With this in the policy, `detect` checks those runs too:

```yaml
workflow:
  connector: n8n
  id: lead_qualification
  check_successful: true
```

- **A step that was skipped is shown to you and never planned**, when nothing that failed leads to it. An IF node may have left it out on purpose, and n8n does not say. [`only_when`](#a-step-that-is-done-only-for-some-leads) says for which leads it is due: the others are then "not due", and the run counts as fine.
- **A workflow with two triggers**: a run that the other trigger started did not go through the steps of the policy, so it is "not known" at each look.
- What is planned: a step that failed while the run went on, and a change to the contact that n8n reports as done and HubSpot does not show.
- A task, a message or an enrollment that was reported as made is never made again, whichever step made it.
- A run of which some items were refused before they were on the list of leads is never "confirmed". Dexraflow tells how many, at each look.
- With `--every`, a run that was confirmed once is not read again.
- Tried on test accounts of HubSpot, lemlist and Slack with one kind of workflow: it goes on after a refused request, and n8n calls the run successful. All else was tested with simulated services.

### When the workflow handles a failure itself

Many workflows go on another way after a failure: over the error output of a step, or behind an IF node. That way can make the task, or send the message, in other words than your policy has.
Making it as well would give the lead two.

- **It is left to a person** when a step on such a way ran for this lead and can have done the same: a HubSpot node for tasks, a Slack or lemlist node, a request to one of them, a sub-workflow, or a request whose address cannot be read.
  An expression that only stands for the number of a contact, company, deal or ticket does no harm.
  When such a step shows the same error as the one before it, Dexraflow cannot tell whether it was refused too, and a person looks.
- What counts is the way that this run took, as n8n recorded it, also through a loop, a retry, or one handler for several steps. A step in front of the failure is not another way.
- Two tasks on purpose, with an IF node between them, look the same to Dexraflow. When the first one fails, it is left to a person.
- It is left to a person too when any other step has the service's own answer that it made this, and it is not there any more. Somebody may have removed it.
- A way that only tells somebody, or writes a row, does not stop the recovery. The plan names it.
- **Some steps are only named in the plan, with "please check".** Dexraflow cannot tell whether they did the same, so look before you approve:
  - a step that can do the same and ran beside this one, for example a second branch that looks for the task and makes one when there is none
  - a step that can do the same behind a node that can let only the failed leads through without being drawn as a branch: a Code node, a text classifier, a Merge that
    combines, Remove Duplicates, Limit, Split Out, a Switch, a sub-workflow, a node that is not n8n's own, or anything that looks something up (a GET request, a table, a database, a search).
    So such a line can also stand there for a step that always runs
  - a Code node on another way: what it does cannot be read
  - the workflow's own error workflow, when n8n started it. Dexraflow does not read what it did.
- **A plan without "please check" does not prove that nothing else made it.** Nothing is said of a step that every lead comes to after the failed one, such as a Code node or a sub-workflow right
  behind a step that continues on error. Nor of a Code node, or a request to another service, behind a Code node that lets only failed leads through. A POST request counts as one that hands on every
  lead, also when it only looks something up. If your workflow repairs failures in such a step, look in HubSpot, Slack or lemlist before you approve.

## A workflow that stopped running

A trigger that broke, or a workflow that somebody switched off, leaves no failed execution. So all looks well. Say how often the workflow has to run, and `detect` checks it:

```yaml
workflow:
  connector: n8n
  id: lead_qualification
  expect_run_every_hours: 24
```

| `detect` says | When |
|---|---|
| The workflow runs | A run started in that time, also one that failed or still runs |
| No run started in the last 24 hours | The newest run that n8n shows is older, and n8n was seen to keep this workflow's successful runs |
| It cannot be told | n8n shows no run at all, is told not to save the successful or the failed ones, shows no successful one among the newest 10, has one in its queue, or could not be read |

- **Write the longest time that is normal**, not the usual one. For a workflow that runs on working days, that is about 72, because of the weekend.
- Runs that a person started do not count: a test in the editor or a retry says nothing about the trigger.
- **A workflow that you switch off on purpose** is reported too: Dexraflow cannot see the switch, because its n8n key may only read executions. Take the line out of the policy for that time.
  This changes the policy, so what was approved and not applied has to be planned again.
- If somebody turns off the saving of successful runs after the last one, it looks the same as a workflow that stopped. The text says so: look in n8n first.
- Exit code 5 when it did not run, 4 when it cannot be told. With `--json` it is under `last_run`.
- With `--notify`, your channel is told that it did not run, again after about a day. What cannot be told is only printed.
- Tested with simulated services only.

## Let Dexraflow find and plan by itself

With `--plan`, `detect` also proposes a plan for each execution it can correct, so that only the decision is left to you:

```bash
dexraflow recovery detect --policy policy.yaml --every 60 --plan --notify
```

- **It proposes and nothing more.** Nothing is approved or written. Every plan waits for `recovery approve`,
  and is checked again right before `recovery apply` writes.
- With `--notify`, your Slack channel gets one message for each new plan or batch, without contacts and values. When it
  cannot be sent, the next look tries again.
- The same plan is not proposed or told twice. A plan that waits is replaced only when something else would be written now, when what was seen
  in Slack or lemlist changed, when it is from an earlier version and does not name a step that failed, when the policy changed, or after 24 hours without a decision. The message names the plan it replaces.
- **What a person decided is left to the person.** When any plan for an execution was approved, rejected, cancelled or
  applied, `detect --plan` leaves that execution alone, also after the approval ran out. In a batch this holds for all its leads. Each execution
  left alone is named, with the command that asks for another plan.
- **A plan that waits is not replaced while a part of it cannot be read.** When a service does not answer, or a write may still be on its way,
  the plan stays as it is. Without such a plan, Dexraflow waits until an hour after the execution began, and then proposes what it can read. It
  does so at once when the next look would not list the execution any more, because of `--lookback-hours` or `--limit`. The plan lists the rest
  under what it does not fix. So for a busy workflow, set `--limit` higher than its runs in an hour.
- A lemlist or Slack key that is refused altogether ends the look with an error, and nothing is planned until it works again.
- The policy file is read again before each look. A mistake in it ends only that round.
- The history says who asked for a plan: the name in `--by`, or the user who runs the command.

It looks only while the command runs, or when cron starts it, and at most at `--limit` executions.

## Commands

| Command | Writes to HubSpot | What it does |
|---|---|---|
| `dexraflow recovery demo` | never | The whole flow on simulated servers |
| `dexraflow recovery validate <file>` | never | Checks a policy and names each wrong line. `--execution-id <id>` also [compares it with a real run](#compare-a-policy-with-a-real-run) |
| `dexraflow recovery inspect --execution-id <id> [--policy <file>]` | never | What n8n did and what HubSpot shows |
| `dexraflow recovery detect --policy <file>` | never | Recent unfinished executions. `--lookback-hours`, `--limit`, `--include-success`, `--every <minutes>`. `--notify` sends an [alert](#get-an-alert-when-a-step-keeps-failing) when a step keeps failing. `--plan` also [proposes plans](#let-dexraflow-find-and-plan-by-itself). Says when a workflow [stopped running](#a-workflow-that-stopped-running), if the policy asks for it |
| `dexraflow recovery plan --execution-id <id> --policy <file>` | never | Proposes a correction. `--notify` tells your Slack channel that one waits |
| `dexraflow recovery show <plan>` | never | Shows a plan again |
| `dexraflow recovery approve <plan>` | never | Approves it. `--by`, `--confirm` |
| `dexraflow recovery reject <plan>`, `cancel <plan>` | never | Turns it down, or withdraws the approval. `--reason` |
| `dexraflow recovery apply <plan>` | **yes** | Writes the approved correction, also the lemlist enrollment and the Slack message in it, and reads it back. `--dry-run` only says whether it would, and does not check that the key may write |
| `show`, `approve`, `reject`, `cancel`, `apply` with `RB-1` | only `apply` | The same for all plans of a [batch](#several-leads-in-one-execution). `apply RB-1 --max-leads <n>` starts at most that many |
| `dexraflow recovery status`, `history [<plan> or <batch>]` | never | Counts and open plans, or every event |
| `dexraflow recovery report` | never | Records repaired, what is still open, what to fix in n8n |
| `dexraflow recovery purge [--days 90]` | never | Removes stored values of settled recoveries, with their outcome and the reasons in their history, also those given with `--reason` |

All but `demo` take `--json`.

**Exit codes:** 0 done, or nothing left to recover. 1 an error, a refused or failed correction, or a policy that does not fit the run.
4 not enough evidence, an outcome that could not be confirmed, a failed step that the policy does not cover, or a policy with `expect_run_every_hours` when nobody can tell whether the workflow ran.
It is also 4 when n8n shows no execution at all of `workflow.id`, and successful runs were asked for (`check_successful` or `--include-success`). Without them it is 0, and only the text says it.
5 unfinished outcomes found, leads of a batch still waiting, or a workflow that [did not run](#a-workflow-that-stopped-running).
`apply RB-1` ends with 0 only when no lead of the batch is waiting, uncertain or failed. Leads you rejected or cancelled do not count,
and neither do leads without a plan, nor what a plan lists as `not fixed`: `apply RB-1` names how many there are.

## What is guaranteed, and what is not

Guaranteed by the code, and tested:

- Only `apply` can write, and only a plan that was approved, unexpired and unchanged.
- HubSpot is read again before every write, and every write is read back.
- A plan never repeats a write whose answer was lost. For a property or the owner, a new plan is
  possible after the settle time, if HubSpot still shows nothing, and it needs a new approval. A task, an
  enrollment or a message that Dexraflow may have made is never made again.
- An n8n retry counts from the start of the first execution, so a change made in between is kept, and
  a retry of an older execution does not count as newer.
- The approver sees every value whole. One that is longer than 1000 characters, or that looks like a
  password or key, is not proposed.
- An attempt is stored before it is sent. After a crash, `apply` only reads.
- On one computer, two workers cannot correct the same record at the same time, also when both work on one batch.
- In a batch, what fails for one lead changes nothing for another, and a lead that cannot be told from the others is never written to.
- An empty search, a failed or malformed read, a missing scope or a cut-off list never counts as
  "missing".
- A step that did not run counts as "missing" only when the workflow was certainly on its way to it. A
  step that worked shows on which output it handed something on, and what follows that output was
  next. After a step that failed or never ran, nothing in between may be able to choose not to go on:
  a branch, a Code node, a search, a wait for an approval or for more than an hour, or a node Dexraflow
  does not know. After a failed lookup (an HTTP Request with GET) properties and the owner can be
  proposed, with a note to check, but never a task.
- After a "Stop and Error", a Code node, a sub-workflow or a node that is not n8n's own ended the
  execution, nothing else is proposed: that can have been its purpose.
- A run of only a part of the workflow from the editor ("Execute step") is no evidence.
- A task, an enrollment or a message that Dexraflow once saw is not made again when it is no longer listed.
- A lead is added only to a campaign in `ALLOWED_WRITE_CAMPAIGNS`, and only by `apply`.
- The Slack message is sent only to a channel in `ALLOWED_WRITE_CHANNELS`, and only by `apply`.
- An execution that is running, queued or waiting counts as a later one.
- A look at HubSpot that took more than 10 seconds is not used for a write. It is made again.
- A follow-up task is never created for an inactive owner, or for nobody when the owner is unclear.

Not guaranteed:

- **Exactly once.** HubSpot and Slack offer no idempotency key for these writes. lemlist has none
  either, but refuses the same person twice. A key kept here cannot stop
  another tool, or a request already on its way, from writing too.
- **No race at all.** HubSpot has no conditional update. A change made in the moment between the last
  read and the write is overwritten.
- **Undo.** Dexraflow does not undo a recovery. Property values can be put back by hand from the plan.
  What a HubSpot workflow did because of the change cannot be taken back.
- **Several computers or folders.** Claims and past attempts live in one SQLite file, by default in the
  current folder. Run `apply` from one place, or set `DEXRAFLOW_DB`.
- **Who approved.** The approver's name is what `--by` or the computer says. It is a record, not a login.
- **Executions n8n does not save.** `detect` cannot see them. If saving is off for the whole n8n
  (`EXECUTIONS_DATA_SAVE_ON_SUCCESS=none`) and not in the workflow's own settings, Dexraflow cannot tell.
- **Who made a change, among integrations.** When an answer was lost, "recovered" is only said if
  HubSpot shows the change as made by an integration after the attempt (a task: with Dexraflow's
  mark in its note). That rules out a person, not another integration writing the same value.
- **A lead that was removed on purpose.** Dexraflow looks for one in its own records and in the runs n8n still
  has. n8n deletes finished runs after 14 days by default, and Dexraflow cannot tell that they are missing. After
  `recovery purge` a contact that was deleted and made again is not recognised either.
- **Busy workflows.** To rule out a newer value, every later execution of the workflow is read, up to
  1000. A failure with more than that after it is left to a person, so look soon.
- **HubSpot's values are right.** The value comes from the n8n step you name in the policy.

**What is stored**, until `recovery purge` removes the values, in the same local SQLite file as the rest of Dexraflow: ids, states, times,
workflow and step names, error text with secrets masked, the names of who asked for, decided and applied a plan, and for the properties in the policy the
expected values and the ones HubSpot had. For a lead of a batch also a hash of its address. `inspect`, `detect` and `plan` all store them. The rest of
the payload is not stored. For a Slack message, its text and the values in it are stored too, but no other
message of the channel. For lemlist, the address, the values in the policy and the names of the campaigns the
person is in. HubSpot's own words about a refused write are shown, but not stored. Nothing is sent anywhere but to your n8n and HubSpot,
to lemlist or Slack when the policy has an enrollment or a message, and, with
`--notify`, a message without values or contacts to your Slack channel.

## Failure classes

Fixed rules, no AI. Every write needs an approval, whatever the class.

| Class | Evidence | Can be recovered | Look again first | A person must decide |
|---|---|---|---|---|
| Temporary API failure | 5xx, or never sent | yes | yes | no |
| Rate limiting | 429, or n8n's own sentence for it when it dropped the number | yes | no | no |
| Timeout or lost answer | timeout, reset, 408, 504, crash | when proven missing | yes | for a task or a message |
| Expired or invalid credentials | 401 | yes, with Dexraflow's key | no | no |
| Insufficient permissions | 403 | yes, with Dexraflow's key | no | no |
| Invalid or missing input | empty, or outside the policy's limits | no | no | yes |
| Invalid property mapping | unknown property, or a wrong value this step wrote | yes; a wrong value only with `correct_mapping` | no | no |
| Step did not take effect | did not run because an earlier step failed, or success without a result | yes | no | no |
| Duplicate or conflicting records | several matches, 409, merged | no | no | yes |
| Changed by someone else | a change after the execution started | no | no | yes |
| Unknown or unsupported | anything else | no | yes | yes |

## Try it on a sandbox

Opt-in, by hand, and never on a production account. No test in this repository does this.

1. Use a [HubSpot developer test account](https://developers.hubspot.com/docs/getting-started/account-types)
   and an n8n you can break. Put their keys in a separate folder's `.env`, with only the test
   account's id in `ALLOWED_WRITE_PORTALS`.
2. In HubSpot, create the number property `lead_score` and the text property `qualification_status`.
3. In n8n, build: Manual Trigger, a Set node `Score lead` (`email`, `qualification_score`, `status`),
   a HubSpot node `Create contact`, and an HTTP Request node `Update qualification` that sends the
   PATCH. Use a made-up lead at `example.com`.
4. Break the last node, for example with a wrong token. Run the workflow once. Contact made, rest missing.
5. Copy [qualification.yaml](../../examples/recovery/qualification.yaml), set `workflow.id`, set
   `lead` to `Score lead` (this workflow has no Webhook node), and check that `contact.id` is where
   your HubSpot node puts the id.
6. Run `inspect`, `plan` and `apply` without approving. The last must refuse. HubSpot must be unchanged.
7. Run `approve`, then `apply`. Check the contact and its property history in HubSpot.
8. Run `apply` and `plan` again. Neither may write.
9. Run the workflow again with another lead, plan and approve, then edit the score in HubSpot before
   `apply`. It must refuse.
10. Delete the made-up contacts and both keys.

## Troubleshooting

| You see | Why | What to do |
|---|---|---|
| `DX206` | n8n rejected the key | Create one with the two execution scopes |
| `DX603`, or "no saved detail" | The execution was pruned or never saved | Turn on saving of failed executions |
| "redacted" | The workflow's redaction policy hides values | Allow the key to see them, or repair by hand |
| "it is not clear which contact it is about: …" | The reason follows. Often a later execution stopped before the step `subject.correlation` points to | Point it at the first node. If the later execution began at another trigger of the same workflow, such as its own Error Trigger, that does not help: look at it, and correct the lead by hand. Put the Error Trigger into a workflow of its own to avoid it. An approval you gave stands until it expires |
| "more than 1000 later executions" | Too many to rule out a newer value | Repair by hand |
| "may have skipped this step on purpose" | A branch, or no failed step before it | Decide by hand whether it was wanted. If it is done only for some leads, [say so in the policy](#a-step-that-is-done-only-for-some-leads): `inspect` prints the names for `decided_at` |
| "the rule of the policy and the one in n8n are not the same" | `only_when` says no, and the workflow came to the step all the same | Look at the IF node in n8n and at `only_when`, and correct the one that is wrong |
| "looks like a password or key" | The value resembles a secret | Set it by hand if it is right |
| "several items" | A step handled a batch | Allow it with [`max_batch_size`](#several-leads-in-one-execution), or repair by hand |
| "the policy allows 200" | The execution had more leads | Raise `max_batch_size` if that is right |
| "is in a loop" | `subject.correlation` points into a loop, where leads that did not get there would be missing | Point it at the node before the loop |
| "before all leads got to the step" | The workflow stopped while some leads were still on their way to the list | Point `subject.correlation` at an earlier node |
| "was changed after it ran" | n8n keeps the results of the steps that worked, and somebody changed such a step, or a link into it, before the retry. They could now be read as another lead's | Repair this batch by hand. "Retry On Fail" and "On Error" can be changed without this |
| "what comes after the step … was changed" | Somebody led a step that had already worked to another one before the retry, for example by turning an IF round. n8n does not run that step again, so its leads went the old ways | Repair by hand. A new step in between, or one beside it that leads nowhere else, is fine |
| "are from another execution, which n8n does not name" | The run holds results of another one, and n8n shows nothing of that one, so what they were made with is not known | Repair this batch by hand |
| "once for all leads" | The missing step runs one time for the whole batch | Repair by hand |
| "leads to the same contact", "has the same `message.about`" | Two leads cannot be told apart in HubSpot, or in Slack | Repair by hand. For messages use the email address in `about` |
| "has another email address in HubSpot than this lead" | n8n's link may lead to another lead, or someone changed the address | Repair by hand |
| `DX303` | No valid approval | Plan and approve again |
| `DX302` | The write guard | Add the account to `ALLOWED_WRITE_PORTALS`, the channel to `ALLOWED_WRITE_CHANNELS`, or the campaign to `ALLOWED_WRITE_CAMPAIGNS` |
| `DX208` | Slack rejected the bot token | Copy it again into `SLACK_BOT_TOKEN` |
| `DX209` | lemlist rejected the API key | Create a new one and put it into `LEMLIST_API_KEY` |
| `DX305` | lemlist does not allow this | The key's user needs the permission to create contacts, or another plan is needed |
| `DX304` | The app may not use the channel | Invite it, and check its scopes and the channel's id |
| "nobody is told yet", "the lead is not added yet" | Something about the contact is not settled, or [a record before it was not written](#nobody-is-told-about-a-record-that-was-not-written) | Settle that first, then plan again |
| "This execution did not save it" | HubSpot has no contact with this address, because the step that makes it failed or never ran. Dexraflow never creates a contact | Correct the cause, then save the contact by hand. When the text names n8n's own retry, no step before it wrote anything that n8n shows, and you can [retry the execution](https://docs.n8n.io/workflows/executions/all-executions/) |
| "sent, but not verified yet" | HubSpot could not be read back | Run the same `apply` again: it only reads |
| "The outcome is uncertain" | The write's answer was lost and nothing shows | Look at the contact in HubSpot |

## Add a connector

The engine knows neither n8n nor HubSpot.

- **Where evidence comes from:** implement `EvidenceSource` in
  [sources.py](../../dexraflow/recovery/sources.py). Return the neutral `Execution` of
  [model.py](../../dexraflow/recovery/model.py). Mark what you cannot see as unreadable, never as
  "did not run".
- **Where people are told:** implement `MessageDestination` in the same file as `Destination`.
  [slack.py](../../dexraflow/recovery/slack.py) is the example.
- **Where a person is enrolled:** implement `OutreachDestination`. The service itself has to refuse a second
  enrollment. [lemlist.py](../../dexraflow/recovery/lemlist.py) is the example.
- **Where corrections go:** implement `Destination` in
  [destinations.py](../../dexraflow/recovery/destinations.py). Send a write once, and set `ambiguous`
  on an error when it may have arrived.

[n8n.py](../../dexraflow/recovery/n8n.py) and [hubspot.py](../../dexraflow/recovery/hubspot.py) are
the examples. Test against a simulated server, as in
[recovery_sim.py](../../dexraflow/testing/recovery_sim.py): lost answers before and after the write,
401, 403, 429, 5xx, and a crash. The policy accepts only `n8n`, `hubspot`, `lemlist` and `slack` today, so a new
connector also needs its name there.
