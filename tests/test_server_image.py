"""The server's image as it is written down. GitHub builds it and runs it (`server image` in ci.yml); what is here can be seen without Docker."""
import json
import os
import re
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
