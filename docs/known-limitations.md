# Known limitations

What Dexraflow does not do, or has not been shown to do, as of the current version. Each
connector page in [docs/connectors/](connectors/) has its own list, and every audit report
ends with what it could not see.

## What it can detect

- **Four failure modes, all on the inbound lead path:** no contact, no owner, no logged reply,
  and no reply long after (GTM-001 to GTM-004 in [FAILURE_MODES.md](../FAILURE_MODES.md)).
  The other six catalogued failure modes are proposed, not detected.
- **Promise checks are a library only.** `nothing_came_out`, `volume_dropped`, `stuck` and
  `fill_rate_low` are tested, but no command runs them yet
  ([#36](https://github.com/dexraflow/dexraflow/issues/36)).
- **Replies outside HubSpot** that are never logged there look like no reply. Without the
  optional `sales-email-read` scope, logged emails cannot be read either.
- **Form fills HubSpot filed as spam** are not returned by its API, so they are not seen.
- **Forms and tools that are not connected** are not seen. Any tool that can send a web
  request can use the inbound webhook.

## Integrations

- **One confirmed CRM: HubSpot.** The Salesforce connector is experimental: it passes its
  contract tests but has not been confirmed on a real org
  ([#37](https://github.com/dexraflow/dexraflow/issues/37)). Other CRMs need a connector.
- **`generic_webhook` and `dexraflow ask` are experimental.** `ask` is tested with a stand-in
  model, not a live one, and needs your own Anthropic key.
- **The inbound webhook** runs on Python's built-in server. Put it behind HTTPS (a reverse
  proxy or a platform that terminates TLS); it does not do that itself.

## Actions

- **Owners are assigned by turns through a list,** with weekend, after-hours and fallback
  owners. Territory, company size and capacity are not supported
  ([#38](https://github.com/dexraflow/dexraflow/issues/38)).
- **A created contact or task is not undone.** Owner changes are.
- **An interrupted reminder is not retried by itself.** Dexraflow does not look for an
  existing task before creating one, so after an interrupted run it needs
  `dexraflow apply <id> --force` once you have checked the record.

## Running it

- **It runs where you run it.** `dexraflow monitor` checks only while its process runs on a
  machine that is on; there is no hosted service. Keep it running with cron, systemd or Docker
  ([monitoring.md](monitoring.md)), and use a heartbeat URL to notice when it stops.
- **Monitoring alerts go to one place:** Slack or the terminal. There is no email or paging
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
