"""A second copy of the audit log, where nobody who can change the database can change it.

The database's own users can only add to the log. Its owner can do everything. So once a day what is new goes into files that are never replaced, each with the
sha256 of the one before it, and `check` compares the log with them. Made by a user of the database who can read the log and nothing else.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from ..errors import DexraflowError
from .approvals import CUSTOMER_REMOVED, RESTORED
from .db import Connection
from .journal_s3 import TAKEN, WAIT, _status, _unclear, client, place

SETTLED = 300                            # seconds. A line gets its number before others can see it, so a younger one could still come in between
PORTION = 5000                           # lines in one file
ROW = "id, to_char(at at time zone 'utc', 'YYYY-MM-DD HH24:MI:SS.US'), who, what, about"


def _unusable(what: str) -> DexraflowError:
    return DexraflowError("DX502", what, fix="Look at the copy and at its bucket or folder. Nothing was changed.")


class Folder:
    """On this computer, and the same questions as for `Bucket`."""

    def __init__(self, path: Path):
        self._path = path
        if not path.is_dir():                   # not made here: a wrong path must not look like a copy that is still empty
            raise _unusable(f"There is no folder {path} for the copy of the audit log")

    def names(self, under: str) -> list[str]:
        at = self._path / under
        return sorted(p.name for p in at.iterdir() if not p.name.startswith(".")) if at.is_dir() else []

    def folders(self) -> list[str]:
        return sorted(p.name for p in self._path.iterdir() if p.is_dir())

    def read(self, name: str) -> bytes:
        return (self._path / name).read_bytes()

    def put(self, name: str, body: bytes) -> bool:
        """False when there is one of that name. In one step, so that nobody reads half of it."""
        file = self._path / name
        file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        new = file.with_name(f".{file.name}.{os.getpid()}")
        try:
            with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o400), "wb") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            os.link(new, file)
            return True
        except FileExistsError:
            return False
        finally:
            new.unlink(missing_ok=True)


class Bucket:
    """In S3, taken only when there is none of that name. That a file was deleted shows as a gap, or in the versions of the bucket when it was the last one."""

    def __init__(self, s3: Any, bucket: str, prefix: str):
        self._s3, self._bucket, self._prefix = s3, bucket, prefix.strip("/")

    def _ask(self, call: Any, **kw: Any) -> Any:
        end = time.monotonic() + WAIT
        while True:
            try:
                return call(Bucket=self._bucket, **kw)
            except Exception as e:              # noqa: BLE001  boto3 has many kinds, and only what S3 answered counts
                if _status(e) in TAKEN and "Body" in kw:
                    return None
                if not _unclear(e) or time.monotonic() > end:
                    raise _unusable(f"The copy of the audit log cannot be reached ({_status(e) or type(e).__name__})") from e
            time.sleep(0.2)

    def names(self, under: str) -> list[str]:
        at, out = f"{self._prefix}/{under}/", []
        more: dict[str, Any] = {}
        while True:
            page = self._ask(self._s3.list_object_versions, Prefix=at, **more)
            if page.get("DeleteMarkers"):
                raise _unusable("A file was deleted from the copy of the audit log")
            out += [v["Key"][len(at):] for v in page.get("Versions") or []]
            if not page.get("IsTruncated"):
                if len(set(out)) != len(out):
                    raise _unusable("A file in the copy of the audit log was replaced")
                return sorted(out)
            more = {"KeyMarker": page["NextKeyMarker"], **({"VersionIdMarker": page["NextVersionIdMarker"]} if page.get("NextVersionIdMarker") else {})}

    def folders(self) -> list[str]:
        """Also one in which everything was deleted: its versions are still there."""
        at, out, more = f"{self._prefix}/", set[str](), dict[str, Any]()
        while True:
            page = self._ask(self._s3.list_object_versions, Prefix=at, Delimiter="/", **more)
            out |= {p["Prefix"][len(at):-1] for p in page.get("CommonPrefixes") or []}
            if not page.get("IsTruncated"):
                return sorted(out)
            more = {"KeyMarker": page["NextKeyMarker"], **({"VersionIdMarker": page["NextVersionIdMarker"]} if page.get("NextVersionIdMarker") else {})}

    def read(self, name: str) -> bytes:
        return self._ask(lambda **kw: self._s3.get_object(**kw)["Body"].read(), Key=f"{self._prefix}/{name}")

    def put(self, name: str, body: bytes) -> bool:
        return self._ask(self._s3.put_object, Key=f"{self._prefix}/{name}", Body=body, IfNoneMatch="*", ChecksumAlgorithm="SHA256", ContentType="application/json") is not None


def open_copy(where: str) -> Folder | Bucket:
    return Bucket(client(), *place(where)) if where.startswith("s3://") else Folder(Path(where))


def _files(store: Any, tenant: int) -> list[tuple[str, int, int]]:
    """(name, first number, last number) of each file, in their order."""
    out: list[tuple[str, int, int]] = []
    for name in store.names(f"{tenant:020d}"):
        m = re.fullmatch(r"(\d{12,19})-(\d{12,19})", name)
        if not m or int(m[1]) > int(m[2]) or out and int(m[1]) <= out[-1][2]:
            raise _unusable("Something that does not belong there lies in the copy of the audit log")
        out.append((f"{tenant:020d}/{name}", int(m[1]), int(m[2])))
    return out


def last_number(store: Any, tenant: int) -> int:
    return max((last for _, _, last in _files(store, tenant)), default=0)


def copy(store: Any, dsn: str, schema: str, tenant: int, settled: float = SETTLED) -> int:
    """What came since the last time. How many lines. Two at the same time write the same file, and one of them is told that it is there."""
    n, files = 0, _files(store, tenant)
    before, last = hashlib.sha256(store.read(files[-1][0])).hexdigest() if files else "", files[-1][2] if files else 0
    with closing(Connection(dsn, tenant, schema)) as c:
        while True:
            rows = c.execute(f"select {ROW} from audit_log where id > ? and id < coalesce((select min(id) from audit_log where at > clock_timestamp() - make_interval(secs => ?::double precision)), 9223372036854775807) "
                             "order by id limit ?", (last, settled, PORTION)).fetchall()
            if not rows:
                return n
            body = "\n".join(json.dumps(x) for x in ({"customer": tenant, "before": before}, *(list(r) for r in rows))).encode("ascii") + b"\n"
            if not store.put(f"{tenant:020d}/{rows[0][0]:012d}-{rows[-1][0]:012d}", body):
                return n                        # another run is at it
            before, last, n = hashlib.sha256(body).hexdigest(), rows[-1][0], n + len(rows)


def check(store: Any, dsn: str, schema: str, tenant: int, journal: Any) -> tuple[int, list[str]]:
    """(how many lines were compared, what is wrong). What a restore of the database lost is not wrong: the journal says between which numbers that was."""
    lost = [(int(e["kept"].get(str(tenant), 0)), int(e["next"])) for e in journal.entries(0) if e["what"] == RESTORED]
    before, n, wrong, start = "", 0, [], 0
    with closing(Connection(dsn, tenant, schema)) as c:
        for name, first, last in _files(store, tenant):
            body = store.read(name)
            try:
                head, *rows = [json.loads(x) for x in body.decode("ascii").splitlines()]
                if head != {"customer": tenant, "before": before} or not rows or (rows[0][0], rows[-1][0]) != (first, last):
                    wrong.append(f"The file {name} does not follow the one before it")
            except (ValueError, TypeError, IndexError):
                wrong.append(f"The file {name} cannot be read")
                rows = []
            before, n = hashlib.sha256(body).hexdigest(), n + len(rows)
            then = {r[0]: r for r in rows}
            now = {r[0]: list(r) for r in c.execute(f"select {ROW} from audit_log where id between ? and ? order by id", (start, last)).fetchall()}
            start = last + 1                     # so nothing can hide between two files. A number is free there when an act was rolled back, or was another customer's
            for x in sorted(then.keys() | now.keys()):
                if x not in now and any(kept < x < following for kept, following in lost):
                    continue
                if then.get(x) != now.get(x):
                    wrong.append(f"Line {x} of the audit log {'is gone' if x not in now else 'was added later' if x not in then else 'was changed'}")
    return n, wrong


def vanished(store: Any, there: list[int], journal: Any) -> list[int]:
    """Customers who are in the copy and not in the database any more, without a note that they were removed, and not lost by a restore either."""
    restores = [e for e in journal.entries(0) if e["what"] == RESTORED]
    return [t for t in (int(x) for x in store.folders() if re.fullmatch(r"\d{20}", x)) if t not in there
            and not any(t < int(e.get("next_customer", 0)) and str(t) not in e["kept"] for e in restores)
            and not any(e["what"] == CUSTOMER_REMOVED for e in journal.entries(t))]
