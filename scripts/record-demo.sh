#!/usr/bin/env bash
# Record `dexraflow demo` in a terminal and turn it into demo.gif for the README.
# Needs asciinema (https://asciinema.org) and agg (https://github.com/asciinema/agg).
set -euo pipefail
command -v asciinema >/dev/null || { echo "Install asciinema first: https://asciinema.org"; exit 1; }
command -v agg >/dev/null || { echo "Install agg first: https://github.com/asciinema/agg"; exit 1; }
asciinema rec --overwrite --cols 110 --rows 32 --command "dexraflow demo" demo.cast
agg --speed 1.5 --idle-time-limit 1.5 demo.cast demo.gif
echo "Wrote demo.gif. Move it to docs/demo.gif and update the README."
