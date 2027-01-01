"""What an approver signs, on their own computer, and how a signature is checked.

The text names the server and its environment, the customer, the plan or batch, its full code, who approves, and until when. The code is worked out from the
plan that was shown, so a server cannot show one plan and have another one signed. What was signed for a test server is worth
nothing at one for customers, also when both count the same customers and plans. The signature is an ordinary one of
OpenSSH (`ssh-keygen -Y sign`), made with a key whose secret half never leaves that computer.
"""
from __future__ import annotations

import re
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from .errors import DexraflowError
from .util import parse_ts, spelled

NAMESPACE = "dexraflow-approval"
FIRST, FIELDS = "Dexraflow approval, version 2", ("server", "environment", "customer", "target", "code", "decision", "approver", "from", "until")
KEY = re.compile(r"(ssh-ed25519|ecdsa-sha2-nistp(?:256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com|ssh-rsa) ([A-Za-z0-9+/]{40,2000}={0,2})(?: [^\r\n]*)?")
LONGEST = timedelta(hours=24)
SERVER, ENVIRONMENTS = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"), ("local", "test", "production")


def statement(server: str, environment: str, customer: int, target: str, code: str, approver: str, now: datetime, minutes: float) -> str:
    values = (server, environment, str(customer), target, code, "approve", approver, now.isoformat(), (now + timedelta(minutes=minutes)).isoformat())
    return "\n".join([FIRST, *(f"{k}: {v}" for k, v in zip(FIELDS, values))]) + "\n"


def read(text: str) -> dict[str, str]:
    """The values of a statement, or DX303. Only the exact form counts: nothing more, nothing less, nothing twice."""
    lines = text.split("\n")
    if len(text) < 1000 and len(lines) == len(FIELDS) + 2 and lines[0] == FIRST and lines[-1] == "":
        out = {k: line[len(k) + 2:] for k, line in zip(FIELDS, lines[1:]) if line.startswith(f"{k}: ")}
        if (len(out) == len(FIELDS) and SERVER.fullmatch(out["server"]) and out["environment"] in ENVIRONMENTS and re.fullmatch(r"[1-9]\d{0,17}", out["customer"]) and re.fullmatch(r"R[PB]-[1-9]\d{0,17}", out["target"]) and re.fullmatch(r"[0-9a-f]{64}", out["code"])
                and out["decision"] == "approve" and re.fullmatch(r"p[1-9]\d{0,17}", out["approver"])):
            try:
                if timedelta(0) < parse_ts(out["until"]) - parse_ts(out["from"]) <= LONGEST:
                    return out
            except (TypeError, ValueError, OverflowError):
                pass
    if re.fullmatch(r"Dexraflow approval, version \d{1,3}", lines[0]) and lines[0] != FIRST:       # the same command, typed again, would not help
        raise DexraflowError("DX303", "This approval was signed by another version of Dexraflow, so it does not count here",
                             fix="Update Dexraflow on the computer where you approve: pip install --upgrade dexraflow. Then log in and approve again.", reason="not_a_statement")
    raise DexraflowError("DX303", "The signed text is not an approval that Dexraflow knows", fix="Approve with `dexraflow recovery approve RP-1001 --remote`.", reason="not_a_statement")


def usable_key(line: str) -> str:
    """The key itself, without its comment. Options, such as those that make it a certificate authority, are not taken."""
    m = KEY.fullmatch(line.strip())
    if not m:
        raise DexraflowError("DX602", "This is not a public SSH key", fix="It is the one line in a file such as ~/.ssh/id_ed25519.pub.")
    return f"{m[1]} {m[2]}"


def _run(*args: str, text: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["ssh-keygen", *args], input=text.encode(), capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise DexraflowError("DX102", f"ssh-keygen could not be used ({type(e).__name__})", fix="Install OpenSSH 8.1 or newer.") from e


def sign(text: str, key_file: Path) -> str:
    """The key may be a file, or a public one whose secret half is in the SSH agent."""
    with tempfile.TemporaryDirectory() as folder:
        message = Path(folder, "approval")
        message.write_text(text, encoding="utf-8")
        try:
            done = subprocess.run(["ssh-keygen", "-Y", "sign", "-q", "-f", str(key_file), "-n", NAMESPACE, str(message)], timeout=300, stderr=subprocess.PIPE)      # it may ask for the key's password
        except (OSError, subprocess.TimeoutExpired) as e:
            raise DexraflowError("DX102", f"ssh-keygen could not be used ({type(e).__name__})", fix="Install OpenSSH 8.1 or newer.") from e
        if done.returncode:
            raise DexraflowError("DX102", f"The approval could not be signed with {spelled(str(key_file))}", fix="Check that the key exists and that its password is right.")
        return Path(folder, "approval.sig").read_text(encoding="ascii")


def signed_by(text: str, signature: str, approver: str, keys: list[str]) -> bool:
    """Whether one of these keys signed exactly this text, for this purpose."""
    if not keys or len(signature) > 10_000 or not signature.startswith("-----BEGIN SSH SIGNATURE-----"):
        return False
    with tempfile.TemporaryDirectory() as folder:
        Path(folder, "who").write_text("".join(f'{approver} namespaces="{NAMESPACE}" {usable_key(k)}\n' for k in keys), encoding="ascii")
        try:
            Path(folder, "sig").write_text(signature, encoding="ascii")
        except UnicodeEncodeError:
            return False
        return _run("-Y", "verify", "-f", f"{folder}/who", "-I", approver, "-n", NAMESPACE, "-s", f"{folder}/sig", text=text).returncode == 0
