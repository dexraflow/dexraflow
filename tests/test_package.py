"""Build the package, install it from the built file, and run it from an empty folder.

This catches a file that is missing from the package (the default rules, a sub-package) and
anything that only works from a checkout. It needs no network. Where the build tools are
missing the test is skipped, unless DEXRAFLOW_REQUIRE_PACKAGE_TEST is set (CI sets it).
"""
import os
import runpy
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MUST_HAVE = ["dexraflow/default_rules.yaml", "dexraflow/assets/dexraflow-mark.svg", "dexraflow/assets/dexraflow-mark-reversed.svg", "dexraflow/assets/dexraflow-mark-mono.svg", "dexraflow/cli.py", "dexraflow/doctor.py", "dexraflow/errors.py",
             "dexraflow/checks/no_owner.py", "dexraflow/crm/hubspot.py", "dexraflow/notify/slack.py",
             "dexraflow/sources/webhook.py", "dexraflow/storage/sqlite.py", "dexraflow/testing/contracts.py",
             "dexraflow/recovery/engine.py", "dexraflow/testing/recovery_sim.py",
             "dexraflow/server/console/index.html", "dexraflow/server/console/app.js", "dexraflow/server/console/style.css"]


def run(args, cwd, env=None):
    return subprocess.run([sys.executable, *args], cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=300)


@pytest.fixture(scope="module")
def installed(tmp_path_factory):
    """(folder the built package was installed into, the built file)."""
    work = tmp_path_factory.mktemp("package")
    src = work / "src"
    src.mkdir()
    for name in ("pyproject.toml", "setup.py", "README.md", "LICENSE"):
        shutil.copy(ROOT / name, src / name)
    shutil.copytree(ROOT / "dexraflow", src / "dexraflow", ignore=shutil.ignore_patterns("__pycache__", "* 2.py"))
    built = run(["-m", "pip", "wheel", str(src), "--no-deps", "--no-build-isolation", "--no-index", "-w", str(work / "dist")], work)
    if built.returncode != 0:
        if os.environ.get("DEXRAFLOW_REQUIRE_PACKAGE_TEST"):
            pytest.fail("the package could not be built:\n" + built.stdout[-2000:] + built.stderr[-2000:])
        pytest.skip("the build tools (pip, setuptools) are not available here")
    (wheel,) = (work / "dist").glob("dexraflow-*.whl")
    site = work / "site"
    done = run(["-m", "pip", "install", "--no-deps", "--no-index", "--target", str(site), str(wheel)], work)
    assert done.returncode == 0, done.stdout + done.stderr
    return site, wheel


@pytest.mark.parametrize(
    ("version_info", "version"),
    [
        ((3, 7, 17), "3.7"),
        ((3, 8, 18), "3.8"),
        ((3, 9, 18), "3.9"),
    ],
)
def test_setup_stops_with_clear_message_on_unsupported_python(monkeypatch, capsys, version_info, version):
    monkeypatch.setattr(sys, "version_info", version_info)
    with pytest.raises(SystemExit) as error:
        runpy.run_path(str(ROOT / "setup.py"))
    assert error.value.code == 1
    assert capsys.readouterr().err.strip() == f"Dexraflow needs Python 3.10 or newer. You have {version}."


def test_the_built_file_holds_every_part(installed):
    _, wheel = installed
    names = set(zipfile.ZipFile(wheel).namelist())
    assert [n for n in MUST_HAVE if n not in names] == []
    entry = next(n for n in names if n.endswith("entry_points.txt"))
    assert "dexraflow = dexraflow.cli:main" in zipfile.ZipFile(wheel).read(entry).decode()
    assert not [n for n in names if n.startswith("tests/") or n.endswith(".env") or " 2." in n]


def test_the_installed_package_runs_from_an_empty_folder_with_no_keys(installed, tmp_path):
    site, _ = installed
    env = {k: v for k, v in os.environ.items() if not any(w in k for w in ("HUBSPOT", "SLACK", "ANTHROPIC", "DEXRAFLOW"))}
    env["PYTHONPATH"] = str(site)
    where = run(["-c", "import dexraflow, sys; sys.stdout.write(dexraflow.__file__)"], tmp_path, env)
    assert Path(where.stdout).resolve().is_relative_to(site.resolve()), where.stdout + where.stderr      # not the checkout
    demo = run(["-m", "dexraflow", "demo"], tmp_path, env)
    assert demo.returncode == 0 and "Dexraflow scorecard" in demo.stdout and "Traceback" not in demo.stdout + demo.stderr
    doctor = run(["-m", "dexraflow", "doctor"], tmp_path, env)
    assert doctor.returncode == 1, doctor.stdout + doctor.stderr                 # no keys: a clear fail, not a crash
    assert "FAIL  Setting HUBSPOT_ACCESS_TOKEN: is not set." in doctor.stdout and "dexraflow demo" in doctor.stdout
    assert "Traceback" not in doctor.stdout + doctor.stderr
    report = run(["-m", "dexraflow", "report-bug"], tmp_path, env)
    assert report.returncode == 0 and "Dexraflow bug report" in report.stdout
    assert list(tmp_path.iterdir()) == []                                        # none of them left a file behind
