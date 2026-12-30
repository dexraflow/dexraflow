# Examples

| Example | Runs without an account | What it shows |
|---|---|---|
| [synthetic-failures](synthetic-failures/) | Yes: `python examples/synthetic-failures/run.py` | The four supported inbound-lead failures detected on made-up data, read-only. |
| [custom-check](custom-check/) | Yes: `python examples/custom-check/stale_lead.py` | Adding your own reliability check next to the built-in ones. |
| [connector-development](connector-development/) | Yes, in a clone: `dexraflow connector new` and `check` | Building a connector for a tool Dexraflow does not support yet. |
| [recovery-benchmark](recovery-benchmark/) | Yes: `python examples/recovery-benchmark/run.py` | Ways to finish a half-finished n8n workflow, compared on simulated servers. |
| [recovery-lab](recovery-lab/) | Yes, with your own test n8n: `python examples/recovery-lab/lab.py` | The recovery engine against a real n8n, scenario by scenario. `three_lab.py` does it for HubSpot, lemlist and Slack at once. |
| [recovery](recovery/) | `validate` does: `dexraflow recovery validate examples/recovery/qualification.yaml` | Three recovery policies to start from. |
| [hubspot-inbound](hubspot-inbound/) | No: needs a HubSpot token | The read-only setup on a real HubSpot account, then turning fixes on. |

Every example uses made-up data with example.com addresses. The scripts are run by
the tests, so their expected output stays true. Run them from the root of a
clone, after installing Dexraflow as in the README's quick start.
