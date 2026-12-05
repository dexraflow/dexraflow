# Checking an install, and upgrading

Use this after installing Dexraflow, after an upgrade, or before a release. Every step is
read-only or uses made-up data, unless it says otherwise.

## Check an install

Run these in a new virtual environment, from a folder outside the clone so nothing is picked up
by accident.

1. **Python version.** `python --version` shows 3.10, 3.11, 3.12 or 3.13.
2. **Install.** From a clone: `pip install -e ".[ai,dev]"`. It finishes without errors.
3. **The command exists.** `dexraflow --version` prints the version in `pyproject.toml`.
4. **The demo runs.** `dexraflow demo --no-delay` ends with "That is the whole flow." and
   exits with code 0. It needs no account or network and writes no file.
5. **Rules.** `dexraflow rules init` writes `rules.yaml` with every action off; run it again
   and it refuses to overwrite the file.
6. **Connectors.** `dexraflow connector list` shows `hubspot`, `hubspot_forms`, `webhook`,
   `slack` and `console` as official, and `generic_webhook` as experimental.
7. **Tests** (in a clone): `pytest` passes, with no network.
8. **With a HubSpot account** (optional): `dexraflow doctor` ends with "Ready", and
   `dexraflow run --dry-run` reports without changing anything.

## Check a release build

Maintainers, before tagging a release:

```bash
python -m pip install build twine
python -m build --outdir /tmp/dexraflow-dist .
python -m twine check /tmp/dexraflow-dist/*
python -m venv /tmp/dexraflow-check && /tmp/dexraflow-check/bin/pip install /tmp/dexraflow-dist/*.whl
cd /tmp && /tmp/dexraflow-check/bin/dexraflow demo --no-delay
```

The build should show no warnings, and `twine check` should pass for both files. Then go
through "Check an install" with the installed wheel.

## Upgrade

Dexraflow keeps its state in three files in the folder you run it from: `.env`, `rules.yaml`
and `dexraflow.db` (the action log and history). An upgrade changes none of them.

1. Read the version's section in [CHANGELOG.md](../CHANGELOG.md), especially any line marked
   **BREAKING CHANGE**.
2. Copy `dexraflow.db` and `rules.yaml` somewhere safe.
3. In the clone: `git pull`, then `pip install -e ".[ai,dev]"` in the same virtual
   environment.
4. Run `dexraflow doctor`. It checks the rules file and reports a mistake with its line and
   field.
5. Run `dexraflow run --dry-run` and compare with what you expect before the next scheduled
   run.

To go back, check out the previous tag (`git checkout v0.4.0`, for example), install again,
and restore the two files you copied.
