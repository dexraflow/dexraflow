# Instructions for coding agents

You are working in the Dexraflow repository. The most common job here is building a
connector for a tool Dexraflow does not support yet. Follow these steps in order. The full
guide for people is [CONNECTORS.md](CONNECTORS.md).

## Building a connector

1. **Run the scaffold command first.** Do not create the files by hand.

   ```bash
   dexraflow connector new <name> --type crm|source|notifier
   ```

2. **Read the vendor's current official API documentation before writing any call.** Open
   it now. Do not rely on memory: endpoints, paging, auth and permission names change. Put
   the links you used, and the date, in `docs/connectors/<name>.md`.
3. **Implement the read methods first** and fill in the fixtures in
   `tests/connectors/fixtures/<name>/` until the contract tests pass.
4. **Implement writes last.** They stay off by default and every one goes through the
   write guard (`_write` in the scaffolded CRM file, which checks `ALLOWED_WRITE_PORTALS`).
   Never call the vendor's write endpoints any other way. Declare a capability only when
   its method works.
5. **Request the narrowest permissions the vendor offers**, read-only where possible, and
   list each one in `docs/connectors/<name>.md`.
6. **Read credentials from environment variables only.** Never print, log or commit them,
   and never put them in an error message, a URL you log, a test or a fixture.
7. **Never test writes on a production account.** Use the vendor's sandbox or developer
   account. If the user does not have one, stop and tell them to create one.
8. **Run the check and show its output** before you say the work is done.

   ```bash
   dexraflow connector check <name>
   ```

9. **Leave `status = "experimental"`** until the user confirms a real run on a sandbox.
   Passing the contract tests does not prove the connector is correct against the real
   service. Say that to the user in your final message.

## Rules for every change

- Fixtures and tests use made-up data only: obviously fictional names and `example.com`
  addresses. Never paste a real API response. No test makes a network call.
- Do not weaken, skip or delete a contract test to make it pass. If the contract does not
  fit the tool, stop and tell the user.
- Do not change what the HubSpot or Slack connectors do.
- No telemetry. No lead or contact data ever goes to an AI model.
- Run `pytest` before committing. Commit messages follow Conventional Commits, as described
  in [CONTRIBUTING.md](CONTRIBUTING.md).
