# Slack (notifier)

**Status: official.** Maintained in this repository.

## What it supports

| Feature | Supported |
|---|---|
| Post a message to the webhook's channel | Yes |
| Structured messages (title, facts, next step) with a plain-text fallback | Yes |
| Keep a message Slack did not take and send it on the next run | Yes |

## What it does not support

- Choosing a channel or a person per message. An incoming webhook posts to its own channel.
- Buttons. A message names the command to run, for example `dexraflow apply 12`.
- Retrying inside one run. A message Slack refuses or rate-limits is kept and sent at the
  start of the next run, so CRM actions never wait for Slack.
- Proving the webhook works without posting. `dexraflow doctor` only checks that Slack's
  server answers; `dexraflow doctor --send-test` posts one test message.

## Settings

| Variable | What it is |
|---|---|
| `SLACK_WEBHOOK_URL` | The address of a Slack incoming webhook. It is a secret: Dexraflow never prints or logs it. |

Without it, messages are printed in the terminal.

[`dexraflow recovery`](../recovery/README.md#send-a-missing-slack-message) (experimental) can also send a
message that an n8n workflow did not send. That is not this notifier: it needs a bot token,
`SLACK_BOT_TOKEN`, and the allowed channel ids in `ALLOWED_WRITE_CHANNELS`.
