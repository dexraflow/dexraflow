# Benchmark: ways to finish a half-finished workflow

```bash
python examples/recovery-benchmark/run.py
```

It needs a checkout, no account and no network. The numbers below were measured on 2026-12-29, on
simulated servers with made-up data. They say how each way behaves in eight situations chosen by the
authors of Dexraflow. They are not customer results, and they do not say how often a situation occurs.

| Way | What it is here |
|---|---|
| A. n8n retry | n8n's retry from the failed node, with the data it already had |
| B. By hand | A person looks and edits. Not run by the program |
| C. Custom script | [A competent script](../../examples/recovery-benchmark/custom_script.py) for this one workflow. It reads first, respects newer changes, checks for the task, and reads back |
| D. Dexraflow | The recovery engine, with an approval |

## Measured

| Situation | A. n8n retry | C. custom script | D. Dexraflow |
|---|---|---|---|
| Rate limit, nothing written after it | correct | correct | correct |
| Timeout, but the update had worked | correct | correct | correct |
| Timeout, and the task arrives late | duplicate | duplicate | correct |
| A rep corrected the score since | wrong | correct | left to a person |
| A later run has a newer score | wrong | wrong | left to a person |
| An old score is still there | correct | correct | correct |
| The recovery's own answer is lost | duplicate | correct | correct |
| The recovery is killed half-way, then rerun | duplicate | correct | correct |

| | A. n8n retry | C. custom script | D. Dexraflow |
|---|---|---|---|
| Correct | 3 | 6 | 6 |
| Left to a person, nothing damaged | 0 | 0 | 2 |
| Wrong value or duplicate task | 5 | 2 | 0 |
| Write requests | 26 | 15 | 16 |
| Values written again for nothing | 5 | 0 | 0 |
| All API requests | 26 | 72 | 285 |
| Enrichment calls repeated | 0 | 0 | 0 |
| Set up once per workflow | nothing | 70 lines of Python | 24 lines of YAML |

"Left to a person" with "a rep corrected the score" is a cost: both filled in the owner and the task
there, but Dexraflow also left the qualification status to a person, and the script set it. In "the
task arrives late" Dexraflow did nothing, and n8n's own request arrived. Had it been lost, a person
would have had to create the task.

## By design, not measured

| | A. n8n retry | B. By hand | C. custom script | D. Dexraflow |
|---|---|---|---|---|
| Steps for a person, per case (estimate) | 1 to 2 | about 6: find the execution, compare, look up the owner, edit, add the task, check | 1 | 3: plan, approve, apply |
| Approval before a write | no | the person | no | yes, for one exact plan |
| An approval that went stale | none | none | none | refused |
| Record of who approved what, and why | no | no, only HubSpot's history | no | yes |
| After a restart | runs the step again | starts over | reads HubSpot again | reads HubSpot, never repeats a write |

**Time to a verified recovery was not measured.** On a simulated server it would mean nothing, and for
a person it depends on the person. No time saving is claimed.

## What to conclude

- For a rate limit with nothing written, n8n's own retry is enough and simpler.
- A good script gets most cases right. It fails where the answer is not in the record itself: a create
  still on its way, or a later run.
- Dexraflow damages nothing here. It pays with about four times as many API requests as the script, an
  approval, and cases it leaves to a person.
