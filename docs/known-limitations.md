# Known limitations

What Dexraflow does not do, or has not been shown to do, as of the current version. Each
connector page in [docs/connectors/](connectors/) has its own list, and every audit report
ends with what it could not see.

## What it can detect

- **Four failure modes, all on the inbound lead path:** no contact, no owner, no logged reply,
  and no reply long after (GTM-001 to GTM-004 in [FAILURE_MODES.md](../FAILURE_MODES.md)).
  GTM-005 (CRM synchronization silently fails) is experimental: it is detected in part during
  `dexraflow run` for form-to-CRM synchronization, and not confirmed on a real account. The
  remaining five (GTM-006 to GTM-010) are proposed, not detected.
- **Promise checks run only in `dexraflow run`,** for the promises of the form-to-reply
  path, from the requests a run already reads
  ([#36](https://github.com/dexraflow/dexraflow/issues/36)). `dexraflow check` and
  `monitor` do not show them yet, and no connector in this repository declares another kind
  of promise.
- **Replies outside HubSpot** that are never logged there look like no reply. Without the
  optional `sales-email-read` scope, logged emails cannot be read either.
- **Contacts with a very long history.** For one lead, `dexraflow run` and `check` read at
  most 2,000 emails, 2,000 calls and 2,000 meetings from HubSpot. If there are more and none of those read is
  a reply, the lead is listed as skipped with the reason: no reminder and no escalation.
- **Form fills HubSpot filed as spam** are not returned by its API, so they are not seen.
- **A lead who used a contact's additional email address.** `dexraflow audit` finds such a lead on
  its HubSpot contact. `dexraflow run` and `check` look at the primary address only, so they can
  report "no contact" for it.
- **Forms and tools that are not connected** are not seen. Any tool that can send a web
  request can use the inbound webhook.

## Integrations

- **One confirmed CRM: HubSpot.** The Salesforce connector is experimental: it passes its
  contract tests but has not been confirmed on a real org
  ([#37](https://github.com/dexraflow/dexraflow/issues/37)). The Pipedrive connector is
  experimental too, not confirmed on a real account, and only reads. Other CRMs need a connector.
- **`generic_webhook`, `calendly`, `email` and `dexraflow ask` are experimental.** The Calendly
  source and the email notifier pass their contract tests but have not been confirmed on a real
  account. `ask` is tested with a stand-in model, not a live one, and needs your own Anthropic key.
- **The inbound webhook** runs on Python's built-in server. Put it behind HTTPS (a reverse
  proxy or a platform that terminates TLS); it does not do that itself.

## Actions

- **Owners are assigned by turns through a list,** with weekend, after-hours and fallback
  owners. Territory, company size and capacity are not supported
  ([#38](https://github.com/dexraflow/dexraflow/issues/38)).
- **A created contact cannot be undone.** Owner changes and reminder tasks can be undone.
- **Reminder-task undo works only on HubSpot, and only while nobody has started the task.**
  A task a rep has started or completed is left in place.
- **Owner undo works only while the owner is still the one Dexraflow set.** If somebody changed
  or cleared the owner since, undo refuses and leaves the contact as it is.
- **An interrupted reminder is not retried by itself.** Dexraflow does not look for an
  existing task before creating one, so after an interrupted run it needs
  `dexraflow apply <id> --force` once you have checked the record.

## Recovery

- **`dexraflow recovery` is experimental.** It is tested on simulated n8n and HubSpot servers, not
  on real accounts. It covers three corrections on one contact at a time.
- **It is not exactly-once.** HubSpot has no conditional update and no idempotency key for these
  writes. What is and is not guaranteed: [recovery/README.md](recovery/README.md#what-is-guaranteed-and-what-is-not).
- **The approver's name is not a login.** It is the user name on the computer, or what `--by` says.
- **Approvals are given on the command line.** Slack can say that a plan waits, not approve it.

## Running it

- **It runs where you run it.** `dexraflow monitor` checks only while its process runs on a
  machine that is on; there is no hosted service. Keep it running with cron, systemd or Docker
  ([monitoring.md](monitoring.md)), and use a heartbeat URL to notice when it stops.
- **Monitoring alerts go to one place:** Slack, email or the terminal. There is no paging
  integration, and no escalation if nobody reads the message.
- **Storage is one local SQLite file.** Two runs never work at the same time (a lock), but
  two machines do not share history.
- **Not on PyPI yet.** Install from a clone. The README's images use paths inside the
  repository, so they would not show on a PyPI project page until that is changed.

## Platforms

| Platform | How it is checked |
|---|---|
| Linux, Python 3.10, 3.11, 3.12 and 3.13 | Every pull request and every push to `main`, in CI. |
| macOS | By the maintainer, locally; in CI only when the workflow is run by hand with "Also run on macOS and Windows". |
| Windows | In CI only when the workflow is run by hand. Install steps checked by contributors on Windows 11: [Installing on Windows](../TROUBLESHOOTING.md#installing-on-windows) ([#33](https://github.com/dexraflow/dexraflow/issues/33)). |
| Python 3.9 and older | Not supported. Checkout installs explain that Python 3.10 or newer is required ([#32](https://github.com/dexraflow/dexraflow/issues/32)). |
| Python 3.14 and newer | Allowed by the package, but not tested in CI and not claimed. |
