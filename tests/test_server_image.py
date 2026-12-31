"""The server's image as it is written down. GitHub builds it and runs it (`server image` in ci.yml); what is here can be seen without Docker."""
import re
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
