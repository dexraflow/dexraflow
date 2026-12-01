# A custom reliability check

**Problem.** Your team's rule is that an owned demo request must get a logged reply within a
day, and you want Dexraflow to flag the ones that do not, next to its built-in checks.

**Configuration.** None for the example. In a real setup the new action gets a line under
`actions:` in `rules.yaml`, and it starts `off` like every action.

**Sample input.** Two made-up requests at a fixed time: `old.lead@example.com`, owned for two
days with no logged reply, and `fresh.lead@example.com`, owned for 20 minutes.

**Run it** (from a clone, with Dexraflow installed):

```bash
python examples/custom-check/stale_lead.py
```

**Expected output:**

```text
no_reply_remind    old.lead@example.com       no logged reply after 60 minutes
no_reply_escalate  old.lead@example.com       no logged reply after 2 hours
stale_lead         old.lead@example.com       no logged reply after a day
```

**What it shows.** [`stale_lead.py`](stale_lead.py) defines `StaleLead`, a subclass of
`Check` (from [`dexraflow/checks/base.py`](../../dexraflow/checks/base.py)) with four methods:
`due` says whether a lead is stuck and why, `plan` what would change, `apply` does it through
the CRM connector, and `wording` says it in plain words. The engine adds modes (off, suggest,
auto), the action log, never acting twice, undo and messages. The new check runs after the
four built-in ones (`order = 50`) and only `old.lead` is old enough for it. `fresh.lead` is
inside every waiting time, so nothing is reported for it.

**Making it part of Dexraflow.** Put the class in its own file in `dexraflow/checks/` (checks
there are found automatically) and add tests to `tests/test_checks.py`.
`test_a_new_check_needs_no_change_to_the_engine_or_other_checks` is a model.
CONTRIBUTING.md, "Add a check", has the details.

**Limitations.** The example's `apply` writes nothing. A real check that writes must go
through the CRM connector, so the write guard (`ALLOWED_WRITE_PORTALS`) applies.
`tests/test_examples.py` runs this script and checks its output.
