# Measuring adoption

How we judge whether Dexraflow is easy to adopt, and what we can and cannot know. Dexraflow has
no telemetry: it sends nothing to its maintainers, and this page does not change that.

## The funnel

| Step | Done when | What tells you, on your own machine |
|---|---|---|
| 1. Installed | `dexraflow --version` works | The command itself |
| 2. Demo run | `dexraflow demo` says "That is the whole flow." | The command itself |
| 3. CRM connected | `dexraflow doctor` says "Ready" | `dexraflow doctor` |
| 4. First real check | `dexraflow check` ends with an outcome other than "failed" | `dexraflow status` (the first successful check) |
| 5. Monitoring on | `dexraflow monitor` or a scheduled `monitor --once` is running | `dexraflow status` says "Monitoring is working" |
| 6. Used for 7 days | Successful checks on at least 7 different days | `dexraflow status --json` and the stored runs |
| 7. Used for 30 days | Successful checks on at least 30 different days | The same |

Steps 1 to 5 are the adoption journey; 6 and 7 show it stayed useful.

## Targets, and what was measured

These are engineering targets, not claims. "Measured" means timed by hand on one machine, as
noted; nothing here is an average across users.

| Target | Measured | How |
|---|---|---|
| Install in under 2 minutes | 11 to 15 seconds | `pip install` or `pipx install` from the GitHub URL into a new environment, Python 3.12, macOS, a fast connection (December 2026) |
| First demo in under 3 minutes | About 1 to 2 seconds of run time with `--no-delay` | The same machine; a paced demo in a terminal takes longer by design |
| First real report in under 5 minutes once a key exists | Not measured | No real HubSpot account was used. The steps are `connect hubspot` (asks for the key and the forms), then `check` |
| Monitoring with one command | `dexraflow monitor` | Keeping it running across reboots needs cron, systemd or Docker ([monitoring.md](monitoring.md)) |

## What we can see from outside

Without telemetry, the maintainers see only public signals: GitHub issues, discussions, pull
requests and clones. **Stars, forks and clones are not deployments**, and are never reported as
such. A team that wants to tell us it runs Dexraflow can say so in
[Discussions](https://github.com/dexraflow/dexraflow/discussions).

If opt-in usage reporting is ever proposed, it would be off by default, ask first, send counts
only (never CRM records, emails, keys, account ids or company names), say exactly what it sends,
and be discussed in an issue before any code is written.
