# Contributors

Thank you to everyone who helps build Dexraflow.

## Maintainers

- Sayyad Shakil ([@deshakil](https://github.com/deshakil))

## Contributors

| Contributor | Contribution |
| --- | --- |
| [@jamesyshd19-cmyk](https://github.com/jamesyshd19-cmyk) | Made `dexraflow demo` show the same figures on every day ([#42](https://github.com/dexraflow/dexraflow/pull/42)) |
| [@extremecoder-rgb](https://github.com/extremecoder-rgb) | Tested the Windows install and fixed the demo leaving its temporary database open after Ctrl+C ([#45](https://github.com/dexraflow/dexraflow/pull/45)); fixed two tests that broke when the date changed ([#48](https://github.com/dexraflow/dexraflow/pull/48)); wrote the Tally webhook recipe ([#52](https://github.com/dexraflow/dexraflow/pull/52)) |
| [@ryanfsgtm](https://github.com/ryanfsgtm) | Added an experimental Salesforce CRM connector ([#54](https://github.com/dexraflow/dexraflow/pull/54)) |
| [@nikhilagarwal03](https://github.com/nikhilagarwal03) | Made installs on Python older than 3.10 stop with a clear message ([#57](https://github.com/dexraflow/dexraflow/pull/57)); added Python 3.13 to the tested versions ([#59](https://github.com/dexraflow/dexraflow/pull/59)) |
| [@Piyush1803](https://github.com/Piyush1803) | Added undo for `remind_owner` so reps can remove unstarted reminders and keep tasks they have already worked on ([#64](https://github.com/dexraflow/dexraflow/pull/64)); pinned a tested Python in the doctor test so it passes on Python 3.14 ([#66](https://github.com/dexraflow/dexraflow/pull/66)); wrote the Windows install steps ([#67](https://github.com/dexraflow/dexraflow/pull/67)); made `dexraflow run` check the promises each connected tool declares ([#68](https://github.com/dexraflow/dexraflow/pull/68)); fixed two problems found by testing the Salesforce connector on a real Salesforce org: `dexraflow doctor` now checks a Salesforce token with Salesforce ([#71](https://github.com/dexraflow/dexraflow/pull/71)), and an owned lead no longer reads as having no owner ([#70](https://github.com/dexraflow/dexraflow/pull/70)); added `--since` to `dexraflow run --dry-run` ([#93](https://github.com/dexraflow/dexraflow/pull/93)) |
| [@Song-d-s](https://github.com/Song-d-s) | Added `dexraflow scorecard --html` to save the scorecard as a one-page report ([#89](https://github.com/dexraflow/dexraflow/pull/89)) |
| [@tanishq-byte](https://github.com/tanishq-byte) | Corrected the docs that still described finished features as missing ([#92](https://github.com/dexraflow/dexraflow/pull/92)) |
| [@Nitjsefnie](https://github.com/Nitjsefnie) | Added the experimental Calendly lead source, which follows bookings as demo requests ([#95](https://github.com/dexraflow/dexraflow/pull/95)); added the experimental email notifier ([#97](https://github.com/dexraflow/dexraflow/pull/97)) and the experimental Pipedrive CRM connector, which only reads ([#98](https://github.com/dexraflow/dexraflow/pull/98)) |

Want to see your name here? Read [CONTRIBUTING.md](CONTRIBUTING.md) and pick an issue labelled [good first issue](https://github.com/dexraflow/dexraflow/labels/good%20first%20issue).
