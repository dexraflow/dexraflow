# Connector development

**Problem.** Your team uses a tool Dexraflow does not connect to yet: a CRM, a form tool (lead
source) or a messaging tool (notifier). You want Dexraflow to read from it, and check it for
silent failures, without changing the engine.

This example runs in a clone of the repository. It needs no account: the connector kit tests a
new connector against recorded, made-up HTTP exchanges (fixtures), not the real service.

## Steps

```bash
dexraflow connector new acme --type source     # or --type crm, or --type notifier
dexraflow connector check acme                 # fails until the connector is filled in
```

`connector new` creates:

- `dexraflow/sources/acme.py`, the connector, with TODO markers where the vendor's API calls go;
- `tests/connectors/fixtures/acme/`, made-up HTTP exchanges, including one where the tool's
  promise is kept and one where it is broken;
- `tests/connectors/test_acme_contract.py`, wired to the contract suite every connector must pass;
- `docs/connectors/acme.md`, the connector's page, starting with what the tool promises to do;
- a line in `.env.example` for its settings.

Then, in this order:

1. Write the promise in `docs/connectors/acme.md` from the vendor's current documentation:
   what goes in, what should come out, and how quickly. See [docs/promises.md](../../docs/promises.md).
2. Implement the reads.
3. Implement writes last, if any, through the write guard and off by default.
4. Fill the fixtures with made-up data (example.com addresses, invented ids).
5. Run `dexraflow connector check acme` until every line is PASS, then `pytest`.

## Expected output

`dexraflow connector check acme` prints one PASS, FAIL or SKIP line per contract test and per
promise check, then a summary. A fresh scaffold fails, because its methods raise "TODO". Each
FAIL line says what is missing.

## Explanation

Every connector passes the same contract tests (`dexraflow/testing/contracts.py`). That is how
HubSpot, the inbound webhook and Slack are tested, so a new connector is held to the same
standard. A new connector stays `experimental` until a person confirms it on a sandbox account.

## Limitations

The check proves the connector against fixtures, not against the live service. Confirm it on a
sandbox account before marking it `official`.

The full guide is [CONNECTORS.md](../../CONNECTORS.md). A coding agent can follow
[AGENTS.md](../../AGENTS.md).
