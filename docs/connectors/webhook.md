# Inbound webhook (source)

**Status: official.** Maintained in this repository.

## What it supports

| Feature | Supported |
|---|---|
| Accept a lead as JSON from any form tool or automation | Yes |
| A shared secret in the `X-Dexraflow-Secret` header | Yes, required |
| Extra values under `fields`, used when a missing contact is created | Yes, up to 20 |
| The same four checks as a HubSpot form lead | Yes |

## What it does not support

- Leads without an `email`. They are refused.
- Signed payloads from specific vendors. Only the shared secret is checked.
- Bodies over 16 KB, and unknown top-level fields. Both are refused with a clear answer.
- Running by itself. Start the endpoint with `python -m dexraflow.webhook` behind HTTPS.

## Settings

| Variable | What it is |
|---|---|
| `LEAD_WEBHOOK_SECRET` | The shared secret a sender must put in the header |
| `WEBHOOK_PORT` | Optional. The port, default 8010 |
| `WEBHOOK_HOST` | Optional. The address it listens on, default `127.0.0.1` |

## Who can reach it

The endpoint speaks plain HTTP, so by default it listens on `127.0.0.1`: only programs on the
same computer reach it, such as a reverse proxy or `ngrok http 8010`.

- **The proxy is on another machine,** or a hosting platform sends the requests: set
  `WEBHOOK_HOST` to the address to listen on, or to `0.0.0.0` for every address, and let only the
  proxy through your firewall.
- **Docker:** the image sets `WEBHOOK_HOST=0.0.0.0`, because a published port cannot reach
  `127.0.0.1` inside a container. `-p` decides who can reach it; this keeps it to the host:

```bash
docker run -d --env-file .env -v dexraflow-data:/data -p 127.0.0.1:8010:8010 \
  --entrypoint python dexraflow -m dexraflow.webhook
```

Do not put an empty `WEBHOOK_HOST=` in the `.env` you pass: it replaces the image's setting.
