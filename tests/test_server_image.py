"""The server's image as it is written down. GitHub builds it and runs it (`server image` in ci.yml); what is here can be seen without Docker."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

try:
    import tomllib
except ImportError:                             # Python 3.10
    tomllib = pytest.importorskip("tomli")

ROOT = Path(__file__).resolve().parent.parent
FILE = (ROOT / "docker" / "server.Dockerfile").read_text(encoding="utf-8")
PINNED = (ROOT / "docker" / "server-requirements.txt").read_text(encoding="utf-8")


def numbers(text):
    return tuple(int(x) for x in re.findall(r"\d+", text)[:3])


def test_everything_that_is_installed_is_named_to_the_exact_file():
    froms = re.findall(r"^FROM (\S+)", FILE, re.M)
    assert len(froms) == 2 and len(set(froms)) == 1 and re.fullmatch(r"python:3\.\d+\.\d+-slim-\w+@sha256:[0-9a-f]{64}", froms[0])
    assert "--require-hashes --only-binary :all:" in FILE and FILE.count(" pip ") == 1
    for added in re.findall(r"^ADD .*$", FILE, re.M):
        assert re.search(r"--checksum=sha256:[0-9a-f]{64} .*https://truststore\.pki\.rds\.amazonaws\.com/", added)
    entries = re.split(r"\n(?=[a-z0-9])", PINNED.split("used.\n", 1)[1])
    assert len(entries) > 20 and all(re.match(r"[a-z0-9.-]+==[0-9][^ ]*( ;[^\\]*)? \\\n +--hash=sha256:[0-9a-f]{64}", e) for e in entries)


def test_the_pinned_versions_are_what_the_package_asks_for():
    """A package that is added to pyproject.toml must not be missing in the image."""
    asked = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    has = {m[1]: numbers(m[2]) for m in re.finditer(r"^([a-z0-9.-]+)==([0-9][^ ]*)", PINNED, re.M)}
    extras = asked["optional-dependencies"]
    for wanted in [*asked["dependencies"], *extras["server"], *extras.get("aws", []), "boto3>=1.35"]:
        name, least = re.match(r"([A-Za-z0-9_.-]+)(?:\[\w+\])?>=([0-9.]+)", wanted).groups()
        assert has.get(name.lower().replace("_", "-"), ()) >= numbers(least), wanted


def test_it_runs_as_nobody_special_and_holds_no_setting():
    last = FILE.rsplit("FROM ", 1)[1]
    assert "\nUSER 10001:10001\n" in last and last.index("USER") > last.index("COPY") and "\nHEALTHCHECK" not in FILE
    said = " ".join(re.findall(r"^(?:ENV|ARG) (?:.*\\\n)*.*$", FILE, re.M))
    assert not re.search(r"DSN|KEY|SECRET|TOKEN|PASSWORD", said)
    for line in re.findall(r"^COPY (?!--from).*$", FILE, re.M):
        assert line.split()[1] in ("docker/server-requirements.txt", "LICENSE", "dexraflow"), line


def test_only_what_is_named_can_get_into_an_image():
    lines = [x for x in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines() if x and x[0] != "#"]
    assert lines[0] == "*" and {x for x in lines if x[0] == "!"} == {"!dexraflow", "!docker/server-requirements.txt", "!pyproject.toml", "!README.md", "!LICENSE"}
    assert {"**/.env*", "**/*.key"} <= set(lines[1:])
    for file in ("Dockerfile", "docker/server.Dockerfile"):         # and each image finds what it copies
        for line in re.findall(r"^COPY (?!--from).*$", (ROOT / file).read_text(encoding="utf-8"), re.M):
            assert all(f"!{x.removeprefix('./')}" in lines for x in line.split()[1:-1]), line


def test_github_builds_it_and_pushes_nothing():
    job = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    assert job["permissions"] == {"contents": "read"}
    mine = job["jobs"]["server-image"]
    text = " ".join(s.get("run", "") for s in mine["steps"])
    assert mine["if"] == "github.event_name == 'pull_request'" and "permissions" not in mine and "docker build" in text and "--read-only" in text and "--cap-drop ALL" in text
    assert not re.search(r"docker (push|login)|secrets\.", str(mine))


@pytest.mark.skipif(os.name != "posix", reason="needs a shell")
@pytest.mark.parametrize("there, taken", [(("17", "18"), "18"), (("16", "17"), "16"), (("9.6", "16", "17", "18"), "18"), (("17",), "17")])
def test_the_recovery_tests_take_another_postgresql_than_the_servers_tests(tmp_path, there, taken):
    """The two steps of the workflow, run here on made-up folders. With 17 alone they still run, and GitHub shows a warning."""
    steps = {s.get("name"): s for s in yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]["server-ledger"]["steps"]}
    for v in there:
        (place := tmp_path / "postgresql" / v / "bin").mkdir(parents=True)
        (place / "initdb").write_text(f"#!/bin/sh\necho 'initdb (PostgreSQL) {v}.1'\n")
        (place / "initdb").chmod(0o755)
    look = steps["Which PostgreSQL the recovery tests take"]["run"]
    use, = [s["run"] for s in steps.values() if s.get("env", {}).get("DEXRAFLOW_TEST_LEDGER") == "postgres"]
    assert list(steps).index("Which PostgreSQL the recovery tests take") > next(n for n, s in enumerate(steps.values()) if "apt-get install" in s.get("run", "") and "postgresql-17" in s["run"])
    run = lambda text, **more: subprocess.run(["bash", "-e", "-c", text.replace("/usr/lib/", f"{tmp_path}/")],      # noqa: E731
                                              env={"PATH": os.environ["PATH"], "GITHUB_ENV": str(tmp_path / "env"), **more}, capture_output=True, text=True)
    done = run(look)
    assert done.returncode == 0 and f"(PostgreSQL) {taken}.1" in done.stdout and ("::warning" in done.stdout) is (taken == "17"), done
    named = dict(x.split("=", 1) for x in (tmp_path / "env").read_text().splitlines())
    first = use.splitlines()[0]                 # before anything of Python
    assert "PATH=" in first and run(first, **named).stdout == f"initdb (PostgreSQL) {taken}.1\n"


def test_the_whole_server_is_started_from_the_image_before_a_merge():
    """docker/test-server.sh cannot run here. That GitHub runs it after the build, as a cloud would, and in a network without a way out, can be seen."""
    path = ROOT / "docker" / "test-server.sh"
    script = path.read_bytes().decode("utf-8")
    steps = [s.get("run", "") for s in yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]["server-image"]["steps"]]
    built, = [n for n, run in enumerate(steps) if "docker build" in run]
    started, = [n for n, run in enumerate(steps) if run.strip() == "bash docker/test-server.sh dexraflow-server"]
    assert built < started and "set -euo pipefail" in script
    assert re.findall(r"^DATABASE_IMAGE=(\S+)$", script, re.M) and all(re.fullmatch(r"postgres:17\.\d+-\w+@sha256:[0-9a-f]{64}", x) for x in re.findall(r"^DATABASE_IMAGE=(\S+)$", script, re.M))
    for word in ("network create --internal", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges", "--user 10001:10001", "--memory 512m"):
        assert word in script, word
    assert not re.search(r"docker (push|login)|--privileged|--publish| -p \d", script)
    if os.name == "posix":
        assert "\r" not in script and subprocess.run(["bash", "-n", str(path)]).returncode == 0


# In the place of Docker: it says yes to everything, answers as the server does, notes the settings that it was given, and has them in every log. What BROKEN names ends with 3.
NO_DOCKER = """
import hashlib, os, re, sys
from pathlib import Path
a, said, broken, notes = sys.argv[1:], " ".join(sys.argv[1:]), os.environ["BROKEN"], Path(os.environ["NOTES"])
with notes.open("a") as f:
    f.writelines(x + "\\n" for x in a if re.match("[A-Z_]+=", x))
    f.writelines(["A_SECRET=dxk_1_" + "ab" * 16 + "\\n"] if " key 1 2 " in said else [])
key = "dxk_1_" + "ab" * 16
if a[0] == "network":
    print("true" if "Internal" in said else "10.0.0.0/24")
elif a[0] == "logs":
    print(notes.read_text(), a[1].split("-")[-1], "says so")
elif a[0] == "inspect":
    print("false" if a[-1].endswith("-" + broken) else "true", "then 0")
elif a[0] == "run" and f" dexraflow-server {broken} " in said + " " and "-d" not in a:
    sys.exit(print("made-up reason of", broken, file=sys.stderr) or 3)
elif " customer A made-up" in said:
    print("Customer 1")
elif " key 1 2 " in said:
    print(key)
elif "k.hex()" in said:
    print("cd" * 32, "c2VjcmV0" * 5)
elif "audit_log" in said:
    print("staff Sam Sample | customer_new | 1\\na made-up program | job_inspect | job 7")
elif "putrequest" in said:
    host, path = a[a.index("api") + 5], a[a.index("api") + 3]
    file = {"/console/": "server/console/index.html", "/console/app.js": "server/console/app.js", "/console/style.css": "server/console/style.css",
            "/console/mark.svg": "assets/dexraflow-mark.svg", "/console/mark-reversed.svg": "assets/dexraflow-mark-reversed.svg"}.get(path)
    kind = "text/html" if path == "/console/" else {"js": "text/javascript", "css": "text/css", "svg": "image/svg+xml"}.get(path.split(".")[-1], "application/json")
    status, body = ((200, "") if file else (200, '{"ok":true}') if path == "/healthz" else (421, "other_host") if "evil" in host else (503, '"status":503') if path == "/auth/login" else
                    (401, '"status":401') if "Authorization: Bearer " + key not in a else (403, "role_missing") if path == "/v1/audit" else (202, '{"id":7,"kind":"inspect"}') if path.endswith("/inspect") else
                    (200, '{"id":7,"status":"failed","result":{"code":"DX501"}}') if "/jobs/" in path else (200, '"environment":"test"'))
    print(status, kind, hashlib.sha256((Path(os.environ["PACKAGE"]) / file).read_bytes()).hexdigest() if file else "none")
    print(body)
"""


@pytest.mark.skipif(os.name != "posix" or not all(map(shutil.which, ("bash", "perl", "shasum"))), reason="needs bash, perl and shasum")
@pytest.mark.parametrize("broken, code, at, why", [("worker", 1, "The three programs start", "NOT OK: worker ended by itself"), ("daily", 3, "A job goes through everything", "made-up reason of daily"),
                                                   ("person", 3, "The staff's commands", "made-up reason of person")])
def test_a_whole_server_that_does_not_work_says_why(tmp_path, broken, code, at, why):
    """What GitHub shows is all there is. Each of these ends in the middle of a command whose own output goes into a file. And in the logs of the programs a key can stand: none may be shown."""
    (tmp_path / "docker.py").write_text(NO_DOCKER)
    (tmp_path / "docker").write_text(f"#!/bin/sh\nexec '{sys.executable}' -I '{tmp_path}/docker.py' \"$@\"\n")
    (tmp_path / "docker").chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "TMPDIR": str(tmp_path), "BROKEN": broken, "NOTES": str(tmp_path / "notes"), "PACKAGE": str(ROOT / "dexraflow")}
    done = subprocess.run(["bash", str(ROOT / "docker" / "test-server.sh"), "dexraflow-server"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
    said = done.stdout
    assert done.returncode == code and why in said and f"FAILED at: {at}" in said, said
    assert all(f"the log of: {name}\n" in said for name in ("staff", "database", "egress", "api", "worker")) and "worker says so" in said, said
    secrets = set(re.findall(r"^(?:\w*_(?:PASSWORD|SECRET))=(.+)$", (tmp_path / "notes").read_text(), re.M))
    assert len(secrets) == {"person": 6}.get(broken, 9) and not [x for x in secrets if x in said] and "DEXRAFLOW_API_PASSWORD=(a secret)" in said, said
    assert not list(tmp_path.glob("dexraflow-test-*"))


def test_its_folder_in_memory_belongs_to_the_one_who_writes_there():
    """Docker gives a tmpfs the mode of the folder under it, 700, but not its owner: without uid= only root could write to /work."""
    for file in ("docker/server.Dockerfile", "docker/test-server.sh", ".github/workflows/ci.yml"):
        given = re.findall(r"--tmpfs (/work\S*)", (ROOT / file).read_text(encoding="utf-8"))
        assert given and all({"uid=10001", "gid=10001", "mode=700"} <= set(x.split(":", 1)[-1].split(",")) for x in given), file


def test_without_settings_the_api_says_what_is_missing(tmp_path):
    """What the job looks for in the words of the program, without Docker: the same command, in an environment that holds only what the image and the job set."""
    for name in ("fastapi", "psycopg2", "uvicorn"):
        pytest.importorskip(name)
    job = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]["server-image"]
    line, = re.findall(r'^code=0; run ((?:-e \S+ )*)dexraflow-server (.+?) > out\.txt 2>&1 \|\| code=\$\?; cat out\.txt; test "\$code" -eq (\d+); grep -q "([^"]+)" out\.txt$', "\n".join(s.get("run", "") for s in job["steps"]), re.M)
    given, command, code, words = line
    python, *start = json.loads(re.findall(r"^ENTRYPOINT (.+)$", FILE, re.M)[-1])
    assert python == "python"
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1", "DEXRAFLOW_LOG": "off", **dict(x.split("=", 1) for x in given.replace("-e ", "").split())}
    done = subprocess.run([sys.executable, *start, *command.split()], env=env, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
    assert done.returncode == int(code) and re.search(words, done.stdout), done.stdout
