# HubSpot inbound lead reliability

**Problem.** Demo requests arrive through a HubSpot form. Some never become a contact, some
never get an owner, and some never get a reply, while HubSpot reports that everything works.
You want to know which ones, and later have Dexraflow fix them.

This example needs a HubSpot account and a private-app or service-key token. It is not run by
the tests, because the tests never call HubSpot. For a run without an account, use
[synthetic-failures](../synthetic-failures/).

## Required configuration

`.env` in the folder you run from (the setup, `dexraflow` with no arguments, writes it for you).
Never commit it:

```text
HUBSPOT_ACCESS_TOKEN=<your token>
HUBSPOT_PORTAL_ID=<your account id, digits only>
```

The token needs these scopes: `crm.objects.contacts.read`, `crm.objects.owners.read` and
`forms`. `sales-email-read` is optional: without it, an email reply looks like no reply.
`crm.objects.deals.read` is optional, for the audit. Writes need `crm.objects.contacts.write`,
and only once you turn a rule on.

`rules.yaml` (`dexraflow rules init` writes the default). Add your demo form and your own
domains. The values below are placeholders:

```yaml
timezone: America/New_York
hubspot_form_ids: [00000000-0000-0000-0000-000000000000]   # your demo form's id, from the form's URL in HubSpot
audit:
  internal_domains: [yourcompany.com]                       # your own and test addresses are left out of the audit
```

## Run it, read-only

```bash
dexraflow doctor            # checks the token, its scopes, the rules file, Slack and storage
dexraflow audit --days 90   # what happened to demo requests over the last 90 days
dexraflow run --dry-run     # what Dexraflow would do now; changes, logs and sends nothing
dexraflow owners            # your HubSpot owners with their ids (never their emails)
```

## Expected output

- **`doctor`** ends with "Ready" when the token and scopes are fine. Otherwise each FAIL line
  says the cause and the fix.
- **`audit`** gives one verdict ("N of M real requests look lost"), a funnel from real people
  to requests that got a reply, the requests worth following up now, and what went wrong.
- **`run --dry-run`** lists every stuck request with a reason, such as "would assign owner for
  …: no owner after 30 minutes". With every rule off, it says nothing was changed because the
  rules are off.

The terminal screenshots in the README show the same output on made-up data.

## Turning on fixes

1. Choose who gets new requests: `dexraflow owners pick` writes `rotation_owner_ids` after asking.
2. Set one action to `suggest` in `rules.yaml`, for example `assign_owner: suggest`.
3. Add your account id to `ALLOWED_WRITE_PORTALS` in `.env`. Without it, no write can happen.
4. `dexraflow run` then logs each fix and waits for `dexraflow apply <id>`, and
   `dexraflow undo <id>` puts an owner back.

## Limitations

- Replies made outside HubSpot and never logged there look like no reply.
- Form fills HubSpot filed as spam are not returned by its API, so they are not seen.
- Dexraflow never edits HubSpot workflows, properties or settings.
- See [FAILURE_MODES.md](../../FAILURE_MODES.md) for what each check can and cannot see.
