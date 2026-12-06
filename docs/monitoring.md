# Continuous monitoring

`dexraflow check` looks once. To keep looking, run `dexraflow monitor`: a round now, then one
every `monitor.every_minutes` (default 60), until you stop it.

```bash
dexraflow monitor              # every 60 minutes, in the foreground
dexraflow monitor --every 15   # every 15 minutes (5 to 1440)
dexraflow monitor --once       # one round, then stop: for cron or another scheduler
```

Each round does what `dexraflow run` does: it follows the modes in `rules.yaml`, so with the
default rules (every action `off`) it only detects. On top of that it:

- stores the round's outcome and findings in `dexraflow.db`, so `dexraflow status` and
  `dexraflow report` can show them;
- sends one message for each newly stuck request, once, even while its rule is off
  (`monitor.alert_new_findings: false` turns this off);
- sends one message when checking stops working, and one when it works again;
- after a failed round, tries again sooner (1, 2, 4 ... minutes, never later than the interval);
- pings `DEXRAFLOW_HEARTBEAT_URL`, if set, after every successful round.

Messages go to Slack when `SLACK_WEBHOOK_URL` is set, and to the terminal otherwise. A message
Slack refuses is kept and sent again by the next round; `dexraflow status` counts them.

## What a round can conclude

| Outcome | Meaning | `dexraflow check` exit code |
|---|---|---|
| healthy | Requests were checked and none is stuck. | 0 |
| findings | At least one request is stuck. | 5 |
| insufficient | There was nothing to check (no lead source set up, or no requests in the period), so nothing was verified. | 4 |
| partial | Something outside failed (for example a rate limit), so some requests could not be checked. | 3 |
| failed | The check itself failed (for example HubSpot refused the key). | 1 |

Only **healthy** means nothing is wrong. A failed or partial round is never shown as a quiet
day, and a finding is marked resolved only by a round that could read everything.

## It runs only where you run it

`dexraflow monitor` checks only while its process runs on a machine that is on and online.
On a laptop that sleeps, nothing is checked while it sleeps. For checks around the clock, run
it on a server, a small cloud machine, or a scheduler that is always on, and watch it from
outside (below).

## Keeping it running

These are starting points. The Linux and cron examples follow standard practice but were not
run as part of Dexraflow's tests, and the Docker image was not built in this release's checks.
Run each in the folder that holds `.env` and `rules.yaml`, or set `DEXRAFLOW_RULES` and
`DEXRAFLOW_DB`.

**cron** (Linux and macOS), one round every 15 minutes:

```text
*/15 * * * * cd /home/you/dexraflow && /home/you/.local/bin/dexraflow monitor --once >> monitor.log 2>&1
```

Use the full path to `dexraflow` (`which dexraflow` shows it): cron does not read your shell's
PATH. Two rounds never overlap: a run lock is taken for each.

**systemd** (Linux), as a user service that restarts after a crash or a reboot. Save as
`~/.config/systemd/user/dexraflow.service`:

```ini
[Unit]
Description=Dexraflow monitor

[Service]
WorkingDirectory=%h/dexraflow
ExecStart=%h/.local/bin/dexraflow monitor
Restart=on-failure
RestartSec=60

[Install]
WantedBy=default.target
```

Then `systemctl --user enable --now dexraflow` and, so it runs while you are logged out,
`loginctl enable-linger $USER`. `journalctl --user -u dexraflow` shows its output.

**Docker**, with the image from the repository's `Dockerfile`:

```bash
docker build -t dexraflow .
docker run -d --name dexraflow --restart unless-stopped --env-file .env \
  -v "$PWD/rules.yaml:/data/rules.yaml" -v dexraflow-data:/data dexraflow monitor
```

`docker logs dexraflow` shows each round; the volume keeps `dexraflow.db` across restarts.

## Watching the watcher

Dexraflow must not become another silent failure. Three ways to notice when it stops:

1. **A heartbeat.** Set `DEXRAFLOW_HEARTBEAT_URL` to a check URL from a service such as
   healthchecks.io or your uptime monitor. Every successful round requests that URL (a plain
   GET, with no data). When the pings stop, because rounds fail, the process died or the
   machine is off, that service alerts you. This is the only way to notice that the whole
   process is gone.
2. **`dexraflow status`.** It exits with 0 only when the last round succeeded and the last
   successful round is recent (within `monitor.stale_after_minutes`, default twice the
   interval plus 10 minutes). Run it from another scheduler, or in a container health check.
   `dexraflow status --json` gives the same as data.
3. **The failure message.** When a round fails after working, monitor says so once, with the
   error code, and says again when it is back.

## Settings

In `rules.yaml`:

```yaml
checks:                     # turn a check off entirely
  no_reply_escalate: false
monitor:
  every_minutes: 30         # 5 to 1440
  alert_new_findings: true  # one message per newly stuck request
  stale_after_minutes: 70   # status says stale after this; default 2 x every_minutes + 10
```

In `.env` or the environment: `DEXRAFLOW_HEARTBEAT_URL` (optional), plus the usual HubSpot
and Slack settings. A mistake in `rules.yaml` is reported with its line and field before
anything runs.
