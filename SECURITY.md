# Security

## Reporting a problem

Please do not open a public issue for a security problem.

Email **shakil@dexraflow.com** with:

- what you found and where (file, command or endpoint);
- how to reproduce it;
- what an attacker could do with it.

We aim to reply within three working days and will tell you when a fix is released.
Please give us a reasonable time to fix the problem before you publish details.

## What matters most here

Dexraflow can write to a CRM and reads lead data, so these are the areas we care about most:

- **The write guard.** No write may reach a CRM account that is not listed in
  `ALLOWED_WRITE_PORTALS`.
- **The recovery approval.** `dexraflow recovery apply` must never write anything but a plan that
  was approved, has not expired and has not changed. No other recovery command may write.
- **Lead data and the AI model.** `dexraflow ask` must never send lead or contact data to a
  model. The only place the model's input is built is `build_payload` in `dexraflow/ask.py`.
- **Model output.** It is validated against the rules schema and must never be executed.
- **The inbound webhook.** It must reject requests without the shared secret and must
  never echo lead data back.
- **Secrets.** Tokens and keys must never be logged or written to files that git tracks.

## Supported versions

The latest released version gets security fixes.
