# Synthetic failure detection

**Problem.** You want to see how Dexraflow detects the four inbound-lead failures it supports
(see [FAILURE_MODES.md](../../FAILURE_MODES.md)), with your own eyes and without a CRM account.

**Configuration.** None. The script uses the packaged default rules, where every action is off,
an in-memory CRM, an in-memory lead source and a temporary SQLite file.

**Sample input.** Five made-up demo requests at a fixed time, 24 November 2026 12:00 UTC:

| Request | Situation | Expected finding |
|---|---|---|
| alex.example@example.com | Form filled 25 minutes ago, no contact | GTM-001 |
| blake.sample@example.com | Contact 50 minutes old, no owner | GTM-002 |
| casey.placeholder@example.com | Owned, no logged reply after 95 minutes | GTM-003 |
| devon.demo@example.com | Owned, no logged reply after 190 minutes | GTM-003 and GTM-004 |
| emery.test@example.com | Owned, call logged after 12 minutes | none |

**Run it** (from a clone, with Dexraflow installed as in the README's quick start):

```bash
python examples/synthetic-failures/run.py
```

**Expected output** (the same on every run):

```text
Followed 5 demo requests at 2026-11-24 12:00 UTC. Every action is off, so nothing was changed.
  alex.example@example.com         GTM-001 form submitted, no CRM contact
                                   why: form fill had no contact after 15 minutes; Dexraflow would create contact if this rule were on.
  blake.sample@example.com         GTM-002 contact has no owner
                                   why: no owner after 30 minutes; Dexraflow would assign owner if this rule were on.
  casey.placeholder@example.com    GTM-003 no logged reply inside the reply window
                                   why: no logged reply after 60 minutes; Dexraflow would remind owner if this rule were on.
  devon.demo@example.com           GTM-003 no logged reply inside the reply window
                                   why: no logged reply after 60 minutes; Dexraflow would remind owner if this rule were on.
  devon.demo@example.com           GTM-004 still no logged reply after the escalation window
                                   why: no logged reply after 2 hours; Dexraflow would escalate if this rule were on.
Not reported: emery.test@example.com (answered in time).
CRM writes made: 0.
```

**What it shows.** The engine follows each request from the form to the first logged reply and
runs the four checks on it. Each finding names the waiting time from `rules.yaml` that was
passed (15, 30, 60 and 120 minutes by default). A request can be stuck in two ways at once:
devon.demo has passed both the reminder and the escalation windows. Because every action is
off, nothing is created, assigned or sent: `CRM writes made: 0`.

**As a check.** `python examples/synthetic-failures/run.py --check` passes the same requests
through `dexraflow check` and prints its reliability report (exit code 5: failures detected).
The README's "Run your first check" shows that output, and a test keeps the two the same.

**Limitations.** The data is made up and lives in memory. A real run reads HubSpot, and only
sees replies that are logged in HubSpot as an email, call or meeting.
`tests/test_examples.py` runs this script and checks its output.
