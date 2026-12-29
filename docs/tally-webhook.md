# Recipe: Send Tally form fills to the inbound webhook

Send new submissions from a free [Tally](https://tally.so) form to Dexraflow's inbound
webhook (`python -m dexraflow.webhook`).

## Why a relay is needed

Tally's built-in webhook (`Integrations -> Webhooks`) posts Tally's own JSON shape
(`eventId`, `eventType`, `createdAt`, `data.fields[]`). Dexraflow's `POST /hooks/lead`
endpoint only accepts `email`, `name`, `source`, `submitted_at` and `fields`, and refuses
unknown top-level keys with `400`.

Putting a free automation relay such as [Make](https://www.make.com) in between maps
Tally's fields into the JSON shape Dexraflow expects.

## 1. Start Dexraflow's inbound webhook

Set `LEAD_WEBHOOK_SECRET` in `.env` (for example `LEAD_WEBHOOK_SECRET=replace-with-a-random-secret`),
make sure `webhook` is listed under `sources` in `rules.yaml` (it is by default), and start
the endpoint behind an HTTPS URL (such as a reverse proxy, or `ngrok http 8010` while
testing):

```bash
python -m dexraflow.webhook
```

It listens on `POST http://localhost:8010/hooks/lead` (change the port with `WEBHOOK_PORT`).
Only programs on the same computer can reach it. If your reverse proxy runs on another machine,
see [who can reach it](connectors/webhook.md#who-can-reach-it).

## 2. Connect Tally to Make

1. In Tally, create and publish a form with **Name** (field 1) and **Email** (field 2).
2. In Make, create a new scenario with **Webhooks -> Custom webhook**, click **Add**, and
   copy the webhook URL.
3. In Tally, open **Integrations -> Webhooks**, paste Make's webhook URL under
   **Endpoint URL**, and click **Connect**.
4. In Make, click **Run once**, then submit the Tally form once with made-up data (such as
   `Alex Example` and `alex.example@example.com`) so Make captures `data.fields[]`.

## 3. Map the fields and forward to Dexraflow

Add an **HTTP -> Make a request** module after the webhook trigger:

- **URL:** `https://<your-dexraflow-host>/hooks/lead`
- **Method:** `POST`
- **Authentication type:** No authentication
- **Headers:** `X-Dexraflow-Secret`: `<your LEAD_WEBHOOK_SECRET>`
- **Body content type:** `application/json`
- **Body input method:** `JSON string`
- **Body content:**

```json
{
  "email": "{{1.data.fields[2].value}}",
  "name": "{{1.data.fields[1].value}}",
  "source": "Tally demo form"
}
```

| Dexraflow field | Tally source | Notes |
|---|---|---|
| `email` | `data.fields[2].value` | Required. Adjust `[2]` to match your Email field's position in the form. |
| `name` | `data.fields[1].value` | Optional. Split on the first space into `firstname` and `lastname` when creating a contact. |
| `source` | `"Tally demo form"` | Optional. Shown in runs, the scorecard and the audit. |

You can also include optional `"submitted_at"` (ISO 8601) and `"fields": {"company": "..."}`
keys for extra form answers.

## 4. Check that a test submission arrived

1. Save the Make scenario, click **Run once** (or turn scheduling on), and submit your Tally
   form with a made-up address such as `alex.example@example.com`.
2. In the `python -m dexraflow.webhook` terminal, confirm Dexraflow accepted it with `202`:

```text
INFO dexraflow.webhook: webhook lead accepted from source 'Tally demo form'
127.0.0.1 - - [02/Dec/2026 14:41:40] "POST /hooks/lead HTTP/1.1" 202 22
```

3. Run `dexraflow run --dry-run` to confirm the lead is picked up by the `webhook` source
   (submitting the same email a second time returns `200` `duplicate`).

Tested end to end on 2026-12-02 with a free Tally account, Make and `python -m dexraflow.webhook`.

