# GTM failure modes

A shared catalogue of how GTM systems fail silently: the tool reports success, nothing
errors, and the business outcome still does not happen. Each entry says what should happen,
what goes wrong, how to detect it, and whether Dexraflow can detect it today.

Anyone can add a failure mode, with or without code: open an issue with the
[failure mode template](.github/ISSUE_TEMPLATE/failure_mode.md).

## Status

| Status | Meaning |
|---|---|
| **Supported** | Dexraflow detects it today, in `dexraflow run` and `dexraflow audit`, with tests. |
| **Experimental** | Detection exists and is tested, but has not been confirmed on a real account, or is not yet run by a command. |
| **Reproduced but not yet supported** | A reproduction exists, but Dexraflow does not detect it yet. |
| **Proposed** | Described here so it can be discussed and built. Dexraflow does not detect it. |

Each status was set by reading the code and its tests, not from intent. Reproducing a failure
does not mean Dexraflow can detect it.

## Overview

| ID | Failure mode | Status |
|---|---|---|
| [GTM-001](#gtm-001-form-submitted-but-no-crm-contact) | Form submitted but expected CRM contact missing | Supported |
| [GTM-002](#gtm-002-contact-created-without-an-owner) | Contact created without an owner | Supported |
| [GTM-003](#gtm-003-inbound-lead-receives-no-logged-reply) | Inbound lead receives no logged reply | Supported |
| [GTM-004](#gtm-004-lead-exceeds-the-escalation-window) | Lead exceeds the escalation window | Supported |
| [GTM-005](#gtm-005-crm-synchronization-silently-fails) | CRM synchronization silently fails | Experimental |
| [GTM-006](#gtm-006-ai-agent-writes-incorrect-crm-data) | AI agent writes incorrect CRM data | Proposed |
| [GTM-007](#gtm-007-enrichment-workflow-silently-stops) | Enrichment workflow silently stops | Proposed |
| [GTM-008](#gtm-008-duplicate-contacts-across-systems) | Duplicate contacts across systems | Proposed |
| [GTM-009](#gtm-009-routing-rules-assign-the-wrong-territory) | Routing rules assign the wrong territory | Proposed |
| [GTM-010](#gtm-010-automation-reports-success-without-the-outcome) | Automation reports success without completing its intended outcome | Proposed |

To see GTM-001 to GTM-004 detected on made-up data, run `dexraflow demo` or
[examples/synthetic-failures](examples/synthetic-failures/).

---

## GTM-001: Form submitted but no CRM contact

| | |
|---|---|
| **Status** | Supported |
| **Description** | Someone fills in a demo form, but no contact for that email ever appears in the CRM. |
| **Expected outcome** | Every real form submission becomes a CRM contact within minutes. |
| **Failure condition** | A submission is older than `form_to_contact_minutes` (default 15) and no contact with that email exists. |
| **Business impact** | Nobody sees the request, so nobody follows it up. The team cannot know how many were lost without comparing the two systems. |
| **Integrations** | HubSpot forms (`hubspot_forms`), the inbound webhook (`webhook`) or the experimental `generic_webhook` and `calendly` sources; HubSpot CRM. |
| **Detection signals** | Form submissions with their time and email; CRM contacts by email. |
| **Detection method** | For each submission past the window, look the email up in the CRM. No contact: stuck. |
| **Reproduce** | `dexraflow demo` (alex.example@example.com), or `python examples/synthetic-failures/run.py`. |
| **Corrective action** | `create_contact` creates the contact from the form fields (off by default; `suggest` waits for approval). It checks again first that no contact appeared in the meantime. |
| **Limitations** | Form fills HubSpot filed as spam are not returned by its API. Forms and tools that are not connected are not seen. A created contact cannot be undone by Dexraflow. |
| **Source and tests** | [`dexraflow/checks/form_no_contact.py`](dexraflow/checks/form_no_contact.py); `tests/test_checks.py::test_missing_contact_is_created_then_owned_on_the_next_run`. |

## GTM-002: Contact created without an owner

| | |
|---|---|
| **Status** | Supported |
| **Description** | The contact exists, but no rep owns it, so it sits in no one's queue. |
| **Expected outcome** | Every new inbound contact gets an owner soon after it is created. |
| **Failure condition** | The contact has no owner `grace_minutes_no_owner` (default 30) after the request started. |
| **Business impact** | The lead waits with nobody responsible for replying. |
| **Integrations** | HubSpot CRM, plus any lead source above. |
| **Detection signals** | The contact's owner field and its creation (or form fill) time. |
| **Detection method** | Owner empty after the grace time: stuck. |
| **Reproduce** | `dexraflow demo` (blake.sample@example.com), or the synthetic-failures example. |
| **Corrective action** | `assign_owner` gives it to the next rep in `rotation_owner_ids`, or to the weekend, after-hours or fallback owner. It checks first that nobody set an owner meanwhile, and passes over deactivated reps. It can be undone with `dexraflow undo <id>`. |
| **Limitations** | It takes turns through a list; territory, size or capacity rules are not supported (see [#38](https://github.com/dexraflow/dexraflow/issues/38)). |
| **Source and tests** | [`dexraflow/checks/no_owner.py`](dexraflow/checks/no_owner.py); `tests/test_checks.py::test_no_owner_is_assigned_logged_and_announced`, `::test_never_acts_twice_and_rotation_moves_on`, `::test_weekend_and_after_hours_owners`; `tests/test_owners.py`. |

## GTM-003: Inbound lead receives no logged reply

| | |
|---|---|
| **Status** | Supported |
| **Description** | The lead has an owner, but no reply is logged within the reply window. |
| **Expected outcome** | The owner replies, and the reply is logged on the contact, within the window. |
| **Failure condition** | No outbound email, call or meeting logged on the contact `reply_window_minutes` (default 60) after the request. |
| **Business impact** | The lead goes cold while every tool reports that it is working. |
| **Integrations** | HubSpot CRM (logged emails, calls and meetings); Slack for the reminder message. |
| **Detection signals** | The first logged email, call or meeting on the contact after the request. Emails sent by the lead do not count. |
| **Detection method** | No logged reply after the window: stuck. |
| **Reproduce** | `dexraflow demo` (casey.placeholder@example.com), or the synthetic-failures example. |
| **Corrective action** | `remind_owner` creates a HubSpot task for the owner and sends a message, tagging the rep in Slack when `slack_user_ids` maps them. |
| **Limitations** | Replies made outside HubSpot and never logged look like no reply. Without the `sales-email-read` scope, logged emails cannot be read. Undo deletes the reminder task only on HubSpot, and only while nobody has started it. |
| **Source and tests** | [`dexraflow/checks/no_reply_remind.py`](dexraflow/checks/no_reply_remind.py); `tests/test_checks.py::test_reminder_creates_a_task_once`, `::test_reply_is_detected_and_stops_everything`. |

## GTM-004: Lead exceeds the escalation window

| | |
|---|---|
| **Status** | Supported |
| **Description** | Even after the reminder window, the lead still has no logged reply. |
| **Expected outcome** | A lead never waits past the escalation window without someone being told. |
| **Failure condition** | No logged reply `escalate_after_minutes` (default 120) after the request. |
| **Business impact** | The reminder did not work, and the lead keeps waiting. |
| **Integrations** | HubSpot CRM; Slack (`manager_slack_mention`). |
| **Detection signals** | The same as GTM-003, against the longer window. |
| **Detection method** | No logged reply after the escalation window: stuck. |
| **Reproduce** | `dexraflow demo` (devon.demo@example.com), or the synthetic-failures example. |
| **Corrective action** | `escalate` tells the manager and reassigns the lead to the next rep. In `suggest` mode the manager is told at once and the reassignment waits for approval; with nobody to reassign to, the manager is told and nothing waits. Requests one contact made under several of its addresses get one escalation until a reply is logged. The reassignment can be undone. |
| **Limitations** | As GTM-003. |
| **Source and tests** | [`dexraflow/checks/no_reply_escalate.py`](dexraflow/checks/no_reply_escalate.py); `tests/test_checks.py::test_escalation_reassigns_in_auto_and_waits_in_suggest`, `::test_escalation_suggest_and_nobody_to_reassign_to`; `tests/test_real_run_findings.py`. |

## GTM-005: CRM synchronization silently fails

| | |
|---|---|
| **Status** | Experimental |
| **Description** | A sync between two tools (for example a form tool and the CRM) stops: records stop arriving, with no error anywhere. |
| **Expected outcome** | Records keep arriving in the target system at the usual rate. |
| **Failure condition** | Items keep going in at the source, but nothing comes out at the target after the window; or the daily volume falls far below the usual for that weekday. |
| **Business impact** | Every record during the outage is missing downstream until someone notices. |
| **Integrations** | Form-to-CRM sync (HubSpot forms, inbound webhook, generic webhook, Calendly). Other tool pairs need a connector that can list both sides. |
| **Detection signals** | Ids and times of items on both sides, and daily counts. |
| **Detection method** | `dexraflow run` checks the promise `form_to_contact` with `nothing_came_out` and `volume_dropped` ([`dexraflow/promise_run.py`](dexraflow/promise_run.py), [#36](https://github.com/dexraflow/dexraflow/issues/36)), so a form-to-CRM sync that stops, or form fills that stop arriving, are reported. Other pairs of tools need a connector that can list both sides, so they are not detected yet. GTM-001 covers the form-to-CRM case for a single request. |
| **Reproduce** | Not yet. |
| **Corrective action** | Report the gap and the time it started; re-sync is up to the tool. |
| **Limitations** | Needs a connector that can list both sides. |
| **Source and tests** | [`dexraflow/promise_run.py`](dexraflow/promise_run.py), [`dexraflow/promise_checks.py`](dexraflow/promise_checks.py), `tests/test_promise_run.py::test_a_drop_in_requests_is_reported_once_on_the_first_step`, [`docs/promises.md`](docs/promises.md). |

## GTM-006: AI agent writes incorrect CRM data

| | |
|---|---|
| **Status** | Proposed |
| **Description** | An AI agent updates CRM records (owners, stages, fields) with values that are wrong, and nothing checks them. |
| **Expected outcome** | Agent writes stay within agreed rules, and wrong writes are caught and can be undone. |
| **Failure condition** | A write by an agent breaks a rule, for example an owner who is not in the team or a stage moved backwards. |
| **Business impact** | Bad data spreads into routing, reporting and forecasts. |
| **Integrations** | The CRM, and the agent's own log if it has one. |
| **Detection signals** | Field-change history, with who or what made each change. |
| **Detection method** | Not designed yet. Dexraflow's own AI feature (`dexraflow ask`) is guarded differently: its output is checked against the rules schema and never written without a yes. That protects Dexraflow's rules, not CRM data written by other agents. |
| **Reproduce** | Not yet. |
| **Corrective action** | Report, and undo where the CRM keeps the previous value. |
| **Limitations** | Needs field history from the CRM. |
| **Source and tests** | None yet. |

## GTM-007: Enrichment workflow silently stops

| | |
|---|---|
| **Status** | Proposed |
| **Description** | An enrichment tool stops filling in new contacts (an expired key, a removed mapping), and the share of enriched contacts drops. |
| **Expected outcome** | Most new contacts are enriched within a day. |
| **Failure condition** | Nothing enriched for a day, or the enriched share over enough contacts falls below a minimum. |
| **Business impact** | Routing and scoring that depend on enriched fields quietly degrade. |
| **Integrations** | The CRM and an enrichment tool. |
| **Detection signals** | Contacts created; contacts with the enrichment field set. |
| **Detection method** | `docs/promises.md` describes it as a fuzzy promise ("contact_enriched"), using the `fill_rate_low` and `nothing_came_out` checks. These checks exist in the tested library, but there is no enrichment connector that exposes the enrichment field, so the detection path for this promise is not implemented. |
| **Reproduce** | Not yet. |
| **Corrective action** | Report the drop and when it started. |
| **Limitations** | A single unenriched contact is normal; only a sustained drop is a failure. |
| **Source and tests** | Building blocks only: [`dexraflow/promise_checks.py`](dexraflow/promise_checks.py), `tests/test_promise_checks.py::test_fill_rate_below_the_declared_minimum`. |

## GTM-008: Duplicate contacts across systems

| | |
|---|---|
| **Status** | Proposed |
| **Description** | The same person exists more than once (in one CRM or across tools), so activity and ownership split. |
| **Expected outcome** | One record per person, or duplicates merged quickly. |
| **Failure condition** | Two or more records match the same person. |
| **Business impact** | Two reps contact the same lead, or the history of a lead is split. |
| **Integrations** | The CRM and any connected tools. |
| **Detection signals** | Normalised emails and other identifiers across records. |
| **Detection method** | Not built. The look-back audit counts repeat form submissions from the same person once, which is not the same as finding duplicate CRM records. |
| **Reproduce** | Not yet. |
| **Corrective action** | Report the duplicates; merging is left to the CRM. |
| **Limitations** | Matching people without an email needs care to avoid false matches. |
| **Source and tests** | None yet. |

## GTM-009: Routing rules assign the wrong territory

| | |
|---|---|
| **Status** | Proposed |
| **Description** | Routing gives a lead to a rep outside the right territory or segment. |
| **Expected outcome** | Each lead goes to a rep whose territory or segment matches the lead. |
| **Failure condition** | The assigned owner does not match the rule for the lead's region or size. |
| **Business impact** | Slow or wrong follow-up, and disputes between reps. |
| **Integrations** | The CRM, with territory fields. |
| **Detection signals** | The lead's region or size and the owner's territory. |
| **Detection method** | Not built. Dexraflow assigns by turns through a list; assignment by territory, company size or capacity is a design discussion ([#38](https://github.com/dexraflow/dexraflow/issues/38)). |
| **Reproduce** | Not yet. |
| **Corrective action** | Report, and suggest the right owner. |
| **Limitations** | Needs territory data that is itself correct. |
| **Source and tests** | None yet. |

## GTM-010: Automation reports success without the outcome

| | |
|---|---|
| **Status** | Proposed |
| **Description** | A workflow, integration or agent run shows "success", but the business outcome it exists for never happens. |
| **Expected outcome** | Success means the outcome happened, not just that the run finished. |
| **Failure condition** | The outcome is missing after its window, whatever the run status says. |
| **Business impact** | The hardest failures to notice, because every dashboard is green. |
| **Integrations** | Any. |
| **Detection signals** | The outcome itself, read from the system where it should appear, not the automation's status. |
| **Detection method** | This is the idea behind all of Dexraflow: check the outcome, not the status. GTM-001 to GTM-004 are supported instances for inbound leads, detected during `dexraflow run`. A general way to declare an outcome for any automation is the promise model in [`docs/promises.md`](docs/promises.md). |
| **Reproduce** | For the supported instances, `dexraflow demo`. |
| **Corrective action** | Depends on the outcome. |
| **Limitations** | Each outcome needs a way to read it. |
| **Source and tests** | See GTM-001 to GTM-004 and GTM-005. |

---

Impacts above describe what can go wrong, not measured losses. Dexraflow's audit reports
counts from your own data. It estimates lost value only when you give it your own deal rate
and deal value, and calls that an estimate.
