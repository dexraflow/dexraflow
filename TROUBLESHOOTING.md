# Troubleshooting

Every error Dexraflow shows has a code such as `DX201`. Find the code below for the cause
and the fix. Start with the setup check; it finds most problems before a run does.

```bash
dexraflow doctor
```

It is read-only: it creates, changes and sends nothing. `dexraflow doctor --send-test` also
posts one test message to Slack.

## The ten most likely problems

<a id="dx102"></a>
### 1. DX102: a required setting is missing

**You see:** `FAIL  Setting HUBSPOT_ACCESS_TOKEN: is not set.`

**Cause:** there is no `.env` file in the folder you run Dexraflow from, or the line is
missing from it.

**Fix:** copy `.env.example` to `.env`, fill in `HUBSPOT_ACCESS_TOKEN` and
`HUBSPOT_PORTAL_ID`, and run `dexraflow doctor`. Run Dexraflow from the folder that holds
`.env`. To try it with no account at all, run `dexraflow demo`.

<a id="dx301"></a>
### 2. DX301: the HubSpot key lacks a scope

**You see:** `HubSpot scope crm.objects.contacts.write: is not granted`, or an action marked
`blocked: missing scope`.

**Cause:** the HubSpot app was created without a permission the switched-on features need.

**Fix:** open the app in HubSpot, add the scope named in the message, and save. The scopes
are listed in the README. Then run `dexraflow doctor`. A blocked action is tried again on
the next run, or at once with `dexraflow apply <id>`.

<a id="dx201"></a>
### 3. DX201: HubSpot rejected the key (wrong or expired)

**You see:** `HubSpot rejected the access token`, sometimes with `because it has expired`.

**Cause:** the key was mistyped, rotated or deleted, or it has expired. A rotated key stops
working after HubSpot's grace period.

**Fix:** copy the current key from the app in HubSpot into `HUBSPOT_ACCESS_TOKEN` in `.env`,
with no quotes and no spaces around it. Run `dexraflow doctor`. Dexraflow never prints the
key, so a look at the screen will not tell you which key it used: check the file.

<a id="dx302"></a>
### 4. DX302: the write guard refused a change

**You see:** an action marked `refused`, or `ALLOWED_WRITE_PORTALS does not list this account`.

**Cause:** this is the safe default. Dexraflow may only change a CRM account whose id is
listed in `ALLOWED_WRITE_PORTALS`.

**Fix:** when you want Dexraflow to act, add the account id to `ALLOWED_WRITE_PORTALS` in
`.env`. Leave it empty while you are only reading reports.

<a id="dx203"></a>
### 5. DX203: Slack rejected the webhook (revoked)

**You see:** `Slack rejected the webhook (HTTP 404)` from `dexraflow doctor --send-test`, or
messages stop arriving.

**Cause:** the incoming webhook was revoked, the Slack app was removed, or the channel was
deleted or archived.

**Fix:** create a new incoming webhook in Slack and put its address in `SLACK_WEBHOOK_URL`.
Nothing is lost: CRM actions keep running while Slack is down, and each message that could
not be sent is kept and sent at the start of the next run.

<a id="dx401"></a>
### 6. DX401: a service is limiting requests

**You see:** `HubSpot is limiting requests`, and at the end of a run `Skipped 3 item(s)`.

**Cause:** too many requests in a short time, from Dexraflow or from other tools that use
the same HubSpot account. Dexraflow waits and tries each call up to four times, for as long
as the service asks, before it gives up on that item.

**Fix:** usually nothing. Skipped items are picked up on the next run and nothing is left
half-changed. A run that skipped items ends with exit code 3, so a schedule can tell it
from a clean run. If it happens on every run, run less often or lower `lookback_days` in
`rules.yaml`.

<a id="dx101"></a>
### 7. DX101: the rules file is not valid

**You see:** `rules.yaml, line 12, field reply_window_minutes: must be a whole number of
minutes from 0 to 1440, not 'soon'`.

**Cause:** a value has a typing mistake or the wrong type, a setting name is misspelled, or
a line is indented wrongly.

**Fix:** open `rules.yaml` at that line and fix that field. `dexraflow doctor` lists every
mistake at once. A mode is one of `auto`, `suggest` or `"off"`. If you changed the file with
`dexraflow ask` or `dexraflow suggest`, `dexraflow suggest undo` puts the last change back.

<a id="dx104"></a>
### 8. DX104: time zone confusion

**You see:** leads routed to the weekend or after-hours owner at the wrong time, or
``WARN  Time zone: `timezone` is not set in the rules file, so UTC is assumed`` from
`dexraflow doctor`.

**Cause:** weekends and business hours are judged in the `timezone` of `rules.yaml`. They
are not judged in your computer's zone or in HubSpot's. Without a `timezone` line, UTC is
assumed.

**Fix:** set `timezone` to your team's zone, by its IANA name: `Europe/Berlin`,
`America/New_York`, `Asia/Kolkata`. Waiting times (30 minutes without an owner) never
depend on the time zone. If `dexraflow doctor` warns about the clock instead, turn on
automatic date and time on the machine.

<a id="dx503"></a>
### 9. DX503: another run is in progress (locked)

**You see:** `Another run is in progress (started 4 min ago, process 81234). Lock file:
dexraflow.db.lock`.

**Cause:** a second `dexraflow run` started before the first finished, for example a
schedule that fires more often than a run takes. Or an earlier run was killed and left its
lock file behind.

**Fix:** wait for the other run. If none is running, delete the lock file named in the
message. Dexraflow removes a lock by itself when its process is gone, or after
`DEXRAFLOW_LOCK_STALE_MINUTES` (default 120).

<a id="dx204"></a>
### 10. DX204: no AI key is set

**You see:** `` `ask` needs an AI key and none is set. ``

**Cause:** `dexraflow ask` uses an AI model and needs `ANTHROPIC_API_KEY`.

**Fix:** add `ANTHROPIC_API_KEY` to `.env`, and install the optional part with
`pip install "dexraflow[ai]"`. Everything else works without a key, including
`dexraflow suggest`.

## Other codes

| Code | Type | What it means | What to do |
|---|---|---|---|
| <a id="dx103"></a>DX103 | configuration | A connector, source or notifier name is not known. | `dexraflow connector list` shows the names you can use. Check `DEXRAFLOW_CRM`, `DEXRAFLOW_NOTIFIER` and `sources` in `rules.yaml`. |
| <a id="dx105"></a>DX105 | configuration | This Python version is too old. | Install Python 3.10 or newer and install Dexraflow again in a new virtual environment. |
| <a id="dx106"></a>DX106 | configuration | The recovery policy is not valid, or there is no such file. | Check the file's name first. `dexraflow recovery validate <file>` names the line and the field. Examples: [docs/recovery](docs/recovery/README.md). |
| <a id="dx202"></a>DX202 | credentials | The HubSpot key belongs to another account. | Set `HUBSPOT_PORTAL_ID` to the account the key was created in, or use that account's key. |
| <a id="dx205"></a>DX205 | credentials | The AI provider rejected the key. | Create a new key and put it in `ANTHROPIC_API_KEY`. |
| <a id="dx206"></a>DX206 | credentials | n8n rejected the API key, or the key may not read executions. | Create a key with `execution:read` and `execution:list` only and put it in `N8N_API_KEY`. |
| <a id="dx207"></a>DX207 | credentials | The mail server did not take the message: it rejected the login or an address, or it offers no encrypted connection with a valid certificate. | Check the `EMAIL_` settings in `.env` against your mail provider's page. The log names the server's reply code. See [the email page](docs/connectors/email.md). |
| <a id="dx208"></a>DX208 | credentials | Slack rejected the bot token used by `dexraflow recovery`. | Copy the Bot User OAuth Token (`xoxb-...`) from the app's OAuth & Permissions page into `SLACK_BOT_TOKEN`, then run `dexraflow doctor`. |
| <a id="dx209"></a>DX209 | credentials | lemlist rejected the API key used by `dexraflow recovery`. | Create a key in lemlist under Settings, Integrations, put it into `LEMLIST_API_KEY`, then run `dexraflow doctor`. |
| <a id="dx303"></a>DX303 | permissions | A recovery plan has no valid approval: not approved, expired, or something changed since. | Run `dexraflow recovery plan` again, review it and approve it. |
| <a id="dx304"></a>DX304 | permissions | The Slack app may not read or post in the channel. | Invite the app to the channel, check the channel id, and give the app `chat:write` and `groups:history` (`channels:history` for a public channel). |
| <a id="dx305"></a>DX305 | permissions | lemlist does not allow this: the key's user is blocked or may not create contacts, or the plan does not include it. | Ask an admin of the lemlist team for the permission, or create the key as an admin. If the plan is the reason, the team needs one with API access. |
| <a id="dx501"></a>DX501 | service unavailable | A service could not be reached, or had a temporary failure. The message names it: `Could not reach HubSpot at api.hubapi.com`. The network library's own text is shown only with `--debug`. | Check the network and the service's status page, then run again. Skipped items are picked up on the next run. |
| <a id="dx502"></a>DX502 | service unavailable | Storage cannot be read or written. | Check `DEXRAFLOW_DB`, free disk space, and that no other program holds the file. Dexraflow stops before changing the CRM when this happens. |
| <a id="dx601"></a>DX601 | bad data | A service sent an answer Dexraflow could not use. | The item was skipped. If it repeats, run `dexraflow report-bug` and open an issue. |
| <a id="dx602"></a>DX602 | bad data | The request could not be carried out as asked. | Check the action id or the value you gave. |
| <a id="dx603"></a>DX603 | bad data | n8n no longer has the execution, never saved its data, or redacted it. | Save failed executions in the workflow's settings. Check this record by hand: Dexraflow does not guess. |
| <a id="dx901"></a>DX901 | internal | A bug in Dexraflow. | Run the command again with `--debug`, run `dexraflow report-bug`, and open an issue with both. |

## The "/" command list does not open

`dexraflow` with nothing after it opens the "/" command list only in a real terminal, 60
columns or wider, with colour, and with prompt_toolkit installed. Otherwise it shows the
numbered menu, which does the same: type a number or a command's name. `--plain` works
everywhere.

| What you see | Why | What to do |
|---|---|---|
| "The "/" command list needs prompt_toolkit" | The `terminal` extra is not installed. | `pip install "dexraflow[terminal]"` (a clone: `pip install -e ".[terminal]"`). |
| The numbered menu in a narrow window | The window is under 60 columns. | Widen it; the list comes back after the next command. |
| The numbered menu with `--plain`, `NO_COLOR`, or when the output goes to a file or a pipe | The list needs a terminal with colour. | Leave out `--plain` and unset `NO_COLOR`, or use the numbered menu. |
| A command is greyed out with "not ready" beside it | Something it needs is missing here. | Do what the line says, in that order: the package first, then the key, then the rules file. |
| Odd characters or a frozen prompt in an IDE's output panel | That panel is not a full terminal. | Run `dexraflow` in a real terminal, or use `dexraflow --plain`. |

## Installing on Windows

These steps were checked on Windows 11 in PowerShell, with Python 3.12 and 3.14 (#33). They
differ from the README's in three places: the `py` launcher, the activate script, and
PowerShell's script policy.

```powershell
cd $HOME
git clone https://github.com/dexraflow/dexraflow.git
cd dexraflow
py --list
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[ai,dev]"
dexraflow demo --short
python -m pytest -q
```

| What you see | Why | What to do |
|---|---|---|
| `No suitable Python runtime found` from `py -3.12` | That version is not installed. | `py --list` shows the versions you have; use one of them in place of `3.12`. |
| `pip install` works, but your prompt does not start with `(.venv)` | The virtual environment was not created or not activated, so pip installed into the global Python. | Fix the step that failed, activate, and install again. `pip uninstall dexraflow` outside the environment removes the global copy. |
| `.venv\Scripts\Activate.ps1 cannot be loaded because running scripts is disabled` | PowerShell's script policy blocks the activate script. | `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` allows it for this window only. In Command Prompt, use `.venv\Scripts\activate.bat`. |
| The clone is in `C:\WINDOWS\system32` | PowerShell opened as Administrator starts there. | Use a normal (not Administrator) window and clone under your user folder, as above. |
| `python -m dexraflow` works but `dexraflow` is not found | The environment's `Scripts` folder is not on `PATH`. | Activate the environment first; `python -m dexraflow` works either way. |

A full `pytest` run is slower on Windows than on Linux or macOS (about 17 minutes, against
under a minute). Python 3.14 installs every dependency, but it is newer than the versions
Dexraflow is tested on, so `dexraflow doctor` shows a WARN for it.

## Exit codes

A schedule or a monitor can tell a clean run from one that needs a look.

| Code | Meaning | What to do |
|---|---|---|
| 0 | The command did what was asked. | Nothing. |
| 1 | An error stopped the command, or a setup check failed. Nothing was half-changed. | Read the error code printed with it. |
| 2 | `dexraflow ask` was run with no AI key. | See [DX204](#dx204). |
| 3 | A run finished, but skipped one or more items because something outside failed. Everything else was handled. | Usually nothing: the next run picks the skipped items up. If it is 3 every time, read the codes printed at the end of the run. |

## An action that failed or was interrupted

A run prints `action 12 needs a look [failed]` when an action could not be finished. The
note says what was and was not done.

- **"Nothing was changed in the CRM."** The next run tries again by itself, up to five
  times. To try now: `dexraflow apply 12`.
- **"It is not known whether the change reached the CRM."** The request was sent and no
  answer came back. Look at the record in the CRM. Owner changes and new contacts are
  checked before they are made, so `dexraflow apply 12` is safe. A reminder task cannot be
  checked, so Dexraflow will not create it again by itself: if there is no new task on the
  contact, run `dexraflow apply 12 --force`.

## The log file, --debug and bug reports

- **Log file.** Dexraflow writes `dexraflow.log` in the folder you run it from, and nothing
  to the screen. The file rotates at 1 MB and three old copies are kept. Keys, webhook
  addresses and email addresses are masked before a line is written, and every web address
  is cut down to its server, so no record id from a request reaches the file. Set `DEXRAFLOW_LOG` to
  another path, or to `off` for no file.
- **`--debug`.** Add it to any command to see the technical details of an error, including
  the stack trace. Secrets are still masked.
- **`dexraflow report-bug`.** Prints versions, your operating system, which features are
  on, and recent error codes. It holds no keys, no account ids and no lead or contact data,
  and it sends nothing: you paste it into an issue yourself.

Dexraflow has no telemetry and no crash reporting. Nothing about an error leaves your
machine unless you paste it somewhere.
