"""The journal of approvals in S3, and the few other files that a server in a cloud keeps there.

One object for each note, or for several that belong together, numbered for each customer. Nothing is ever replaced: S3 takes an object only
when none has that name (`If-None-Match`), so of two programs that want the same number one is told so, looks again, and asks again whether
its note is still right. That a bucket keeps versions is what makes a deletion or a replacement visible, so it has to.
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from ..errors import DexraflowError
from ..util import utcnow
from .approvals import SERVER, Journal, _certainly_not, _each, _not_noted, _noted, _unknown, _unusable

WAIT = 8.0                               # seconds for one note or one look, with every try. A request may leave 20 s after the last look at the services
SAY_EVERY = 10.0                         # seconds between two words that a long journal is still being read
AGAIN = 300.0                            # seconds until all names are looked at again, not only the last ones
TOGETHER = 32                            # notes that are read at the same time
BEING_READ = "being_read"
PORTION = 500                            # of so many at a time something is kept, when there is not enough time for all
TAKEN = (409, 412)                       # somebody has the number, or is taking it now
Step = Callable[[int, int], None]        # told how many notes of how many were read. (0, 0) when it begins, (0, -1) when it is through


def client() -> Any:
    """S3, with limits: what waits for the journal is a write that must not come late. The tries again are made here, where it is known what they mean.
    It goes past the worker's way out, which is for the services of customers."""
    try:
        import boto3
        from botocore.config import Config
    except ImportError as e:
        raise DexraflowError("DX102", "An s3:// address needs the AWS package", fix="Run: pip install 'dexraflow[server,aws]'") from e
    return boto3.client("s3", config=Config(connect_timeout=2, read_timeout=4, retries={"total_max_attempts": 1}, max_pool_connections=TOGETHER, proxies={}))


def place(where: str) -> tuple[str, str]:
    """(bucket, the rest) of s3://bucket/the/rest"""
    m = re.fullmatch(r"s3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/([A-Za-z0-9][A-Za-z0-9/_.-]{0,500}?)/?", where)
    if not m:
        raise DexraflowError("DX102", "This is not an address in S3", fix="It looks like s3://bucket/folder.")
    return m[1], m[2]


def open_journal(where: str | Path, clock: Callable[[], datetime] = utcnow, step: Step | None = None) -> Journal | S3Journal:
    """`step` is for a command, which starts with nothing read and has the time: see `patiently`."""
    return S3Journal(client(), *place(str(where)), clock, step) if str(where).startswith("s3://") else Journal(where, clock)


def slowly(say: Callable[[str], None]) -> Step:
    """Tells it when reading takes long, and says nothing when it does not. The notes of many customers, one after the other, are one reading."""
    said = last = time.monotonic()

    def step(n: int, of: int) -> None:
        nonlocal said, last
        now, before, last = time.monotonic(), last, time.monotonic()
        if of == 0 and now - before > 1:        # there was other work in between
            said = now
        if now - said < SAY_EVERY:
            return
        say("The journal of approvals is still being read" + (f": {n} of {of} notes" if of > 0 else ""))
        said = now
    return step


@contextmanager
def patiently(journal: Any, step: Step) -> Iterator[None]:
    """Until it is left, all notes of a customer are read at the first look, however many there are, for as long as S3 answers. Without it a look ends after
    WAIT: that is right for the API and the worker while they work, because a write must not come late."""
    if not isinstance(journal, S3Journal):      # a file is read at once
        yield
        return
    was, journal.step = journal.step, step
    try:
        yield
    finally:
        journal.step = was


def open_file(where: str | Path) -> Path | S3File:
    """The worker's list of approvers."""
    return S3File(client(), *place(str(where))) if str(where).startswith("s3://") else Path(where)


def _status(e: Exception) -> int:
    """What S3 answered. 0 when there was no answer."""
    said = getattr(e, "response", None)
    return int((said.get("ResponseMetadata") or {}).get("HTTPStatusCode") or 0) if isinstance(said, dict) else 0


def _unclear(e: Exception) -> bool:
    """Can the request have been done all the same, or be done at the next try? Anything else is a clear no."""
    return _status(e) in (0, 408, 429) or _status(e) >= 500


@dataclass
class _Seen:
    """What is known of one customer. It only grows."""
    versions: list[str] = field(default_factory=list)       # of each object, in their order
    notes: list[dict] = field(default_factory=list)
    names: set[str] = field(default_factory=set)            # the word that each object got from whoever wrote it
    whole: float = float("-inf")


class S3Journal:
    """The same as `Journal`, for a server whose parts run on different computers. No thread waits for another one."""

    def __init__(self, s3: Any, bucket: str, prefix: str, clock: Callable[[], datetime] = utcnow, step: Step | None = None):
        self._s3, self._bucket, self._prefix, self._clock, self.step = s3, bucket, prefix.strip("/"), clock, step
        self._seen: dict[int, _Seen] = {}
        self._lock, self._sure = threading.Lock(), False

    def add(self, what: str, tenant: int, unless: Callable[[list[dict]], str] | None = None, **more: Any) -> str:
        return self.add_all(tenant, [{"what": what, **more}], unless)

    def add_all(self, tenant: int, notes: list[dict], unless: Callable[[list[dict]], str] | None = None) -> str:
        """All of them or none, with nothing in between. `unless` is asked again whenever somebody else was faster."""
        if not notes:
            return ""
        if not (tenant == 0 and notes[0]["what"] == SERVER):
            self._check()
        self._first(tenant)                     # before the time for the note itself begins
        mine, end, pause, sent = uuid.uuid4().hex, time.monotonic() + WAIT, 0.02, False
        body = json.dumps({"id": mine, "at": self._clock().isoformat(), "tenant": tenant, "notes": notes}).encode("ascii")
        while True:
            try:
                n, known = self._look(tenant, end)
                if mine in self._seen[tenant].names:               # an answer that never came, or a "taken" by our own first try
                    return ""
                if unless is not None and (why := unless(known)):
                    return why
            except DexraflowError as e:
                if sent:
                    raise _unknown(str(e)) from e
                raise _certainly_not(e)
            try:
                said = self._s3.put_object(Bucket=self._bucket, Key=self._key(tenant, n + 1), Body=body, IfNoneMatch="*", ChecksumAlgorithm="SHA256", ContentType="application/json")
            except Exception as e:              # noqa: BLE001  boto3 has many kinds, and only what S3 answered counts
                no = _status(e) not in TAKEN and not _unclear(e)
                sent = sent or _unclear(e)      # it can have been done all the same
                if no or time.monotonic() > end:
                    raise (_unknown if sent else _not_noted)(f"The journal of approvals cannot be written ({_status(e) or type(e).__name__})") from e
                if _status(e) != 412:           # then the number is read. When nobody has it, the same note is sent again for the same number
                    time.sleep(pause)
                    pause = min(pause * 2, 0.5)
                continue
            try:
                self._merge(tenant, {n + 1: (self._version(said), json.loads(body))})
            except DexraflowError as e:         # the bucket took it all the same
                raise _noted(str(e)) from e
            return ""

    def entries(self, tenant: int) -> list[dict]:
        self._check()
        self._first(tenant)
        return self._look(tenant, time.monotonic() + WAIT)[1]

    def tenants(self) -> set[int]:
        """Every customer of whom anything was noted."""
        self._check()
        self._look(0, time.monotonic() + WAIT)
        found, more = set(), {}
        while True:
            page = self._ask(self._s3.list_object_versions, time.monotonic() + WAIT, Prefix=f"{self._prefix}/", Delimiter="/", **more)
            for p in page.get("CommonPrefixes") or []:
                name = p["Prefix"][len(self._prefix) + 1:-1]
                if not re.fullmatch(r"\d{20}", name):
                    raise _unusable("Something that is no note lies in the journal of approvals")
                found.add(int(name))
            if not page.get("IsTruncated"):
                return found - {0}
            more = {"KeyMarker": page["NextKeyMarker"], **({"VersionIdMarker": page["NextVersionIdMarker"]} if page.get("NextVersionIdMarker") else {})}

    def _check(self) -> None:
        """A wrong address, or a folder that was emptied, must not look like a journal in which nothing was cancelled."""
        if not self._sure:
            self._first(0)
            if not any(e["what"] == SERVER for e in self._look(0, time.monotonic() + WAIT)[1]):
                raise _unusable("There is no journal of approvals at this address")
            self._sure = True

    def _key(self, tenant: int, n: int) -> str:
        return f"{self._prefix}/{tenant:020d}/{n:012d}"

    def _first(self, tenant: int) -> None:
        """With patience: everything that there is of this customer, once. What is asked afterwards is short."""
        with self._lock:
            known = tenant in self._seen and self._seen[tenant].whole > float("-inf")
        if self.step and not known:
            self._look(tenant, None)

    def _ask(self, call: Callable[..., Any], end: float | None, **kw: Any) -> Any:
        """A question, which can be asked again. Without `end` it has a time of its own."""
        pause, end = 0.05, time.monotonic() + WAIT if end is None else end
        while True:
            try:
                return call(Bucket=self._bucket, **kw)
            except Exception as e:              # noqa: BLE001
                if not _unclear(e) or time.monotonic() + pause > end:
                    raise _unusable(f"The journal of approvals cannot be read ({_status(e) or type(e).__name__})") from e
            time.sleep(pause)
            pause *= 2

    def _look(self, tenant: int, end: float | None) -> tuple[int, list[dict]]:
        """How many objects there are now, and their notes. Without `end` it goes on for as long as each question is answered."""
        if self.step:
            self.step(0, 0)
        out = self._looked(tenant, end)
        if self.step:
            self.step(0, -1)
        return out

    def _looked(self, tenant: int, end: float | None) -> tuple[int, list[dict]]:
        with self._lock:
            seen = self._seen.setdefault(tenant, _Seen())
            n, started = len(seen.versions), time.monotonic()
            whole = n < 2 or started - seen.whole > AGAIN
        rows = self._list(tenant, "" if whole else self._key(tenant, n - 1), end)
        first = 1 if whole else n
        if len(rows) < n - first + 1 or [x for x, _ in rows] != list(range(first, first + len(rows))):
            raise _unusable("The journal of approvals became shorter, or has a hole")
        if not rows and tenant:                 # nothing was ever noted, or the whole folder is gone
            self._looked(0, end)
        new = [(x, v) for x, v in rows if x > n]
        out = self._merge(tenant, {x: (v, None) for x, v in rows if x <= n})
        for i in range(0, len(new), PORTION):
            if i and end is not None and time.monotonic() > end:        # after a start there can be thousands. What was read is kept, so the next try goes on from there. One portion at least: the names alone can take that long
                raise DexraflowError("DX502", "The journal of approvals is still being read", "That takes a while after a start.", "Try again.", reason=BEING_READ)
            some = new[i:i + PORTION]
            if len(some) > 1:
                with ThreadPoolExecutor(min(TOGETHER, len(some))) as pool:
                    bodies = list(pool.map(lambda r: self._read(tenant, *r, end), some))
            else:
                bodies = [self._read(tenant, *some[0], end)]
            out = self._merge(tenant, {x: (v, b) for (x, v), b in zip(some, bodies)})
            if self.step and end is None:       # what is asked later is short
                self.step(n + i + len(some), n + len(new))
        if whole:
            with self._lock:
                self._seen[tenant].whole = started
        return out

    def _merge(self, tenant: int, found: dict[int, tuple[str, dict | None]]) -> tuple[int, list[dict]]:
        with self._lock:
            seen = self._seen.setdefault(tenant, _Seen())
            for x, (version, body) in sorted(found.items()):
                if x <= len(seen.versions):     # known before, or read by another thread in the meantime
                    if seen.versions[x - 1] != version:
                        raise _unusable("The journal of approvals is not the one that was read before. Every part of the server has to be started again")
                elif x == len(seen.versions) + 1 and body is not None:
                    seen.versions.append(version)
                    seen.names.add(body["id"])
                    seen.notes += _each(body)
                else:
                    raise _unusable("The journal of approvals has a hole")
            return len(seen.versions), list(seen.notes)

    def _list(self, tenant: int, after: str, end: float | None) -> list[tuple[int, str]]:
        """(number, version) of every object after this name. Exactly one version of each, and nothing deleted: S3 would show the newest one only, and say nothing."""
        out, at = [], f"{self._prefix}/{tenant:020d}/"
        more: dict[str, Any] = {"KeyMarker": after} if after else {}
        while True:
            page = self._ask(self._s3.list_object_versions, end, Prefix=at, **more)
            if page.get("DeleteMarkers"):
                raise _unusable("A note was deleted from the journal of approvals")
            for v in page.get("Versions") or []:
                name = v["Key"][len(at):]
                if not re.fullmatch(r"\d{12}", name) or out and out[-1][0] == int(name):
                    raise _unusable("A note in the journal of approvals was replaced, or something else lies there")
                out.append((int(name), self._version(v)))
            if not page.get("IsTruncated"):
                return out
            if self.step and end is None:       # only their names yet
                self.step(0, len(out))
            more = {"KeyMarker": page["NextKeyMarker"], **({"VersionIdMarker": page["NextVersionIdMarker"]} if page.get("NextVersionIdMarker") else {})}

    @staticmethod
    def _version(of: dict) -> str:
        if of.get("VersionId") in (None, "", "null"):
            raise _unusable("The bucket of the journal keeps no versions, so nobody would see that a note was replaced or deleted")
        return str(of["VersionId"])

    def _read(self, tenant: int, n: int, version: str, end: float | None) -> dict:
        body = self._ask(lambda **kw: self._s3.get_object(**kw)["Body"].read(), end, Key=self._key(tenant, n), VersionId=version)
        try:
            e = json.loads(body)
            if e["tenant"] != tenant or not isinstance(e["id"], str) or not e["notes"] or not all(isinstance(x["what"], str) for x in e["notes"]) or not isinstance(e["at"], str):
                raise ValueError("not a note")
        except (ValueError, KeyError, TypeError) as e:
            raise _unusable("The journal of approvals has a note that cannot be read") from e
        return e


class S3File:
    """One small file that is read each time, such as the list of approvers. It says OSError, as a file does."""

    def __init__(self, s3: Any, bucket: str, key: str):
        self._s3, self._bucket, self._key, self.name = s3, bucket, key, key.rsplit("/", 1)[-1]

    def __str__(self) -> str:
        return f"s3://{self._bucket}/{self._key}"

    def read(self) -> tuple[str, str]:
        """(the text, which one it is). FileNotFoundError when there is none."""
        try:
            said = self._s3.get_object(Bucket=self._bucket, Key=self._key)
            return said["Body"].read().decode("utf-8"), said["ETag"]
        except UnicodeDecodeError:
            raise
        except Exception as e:                  # noqa: BLE001
            raise (FileNotFoundError if _status(e) == 404 else OSError)(f"S3 did not give the file ({_status(e) or type(e).__name__})") from e

    def read_text(self, encoding: str = "utf-8") -> str:
        return self.read()[0]

    def replace(self, text: str, was: str | None) -> None:
        """Only when it still is the one that was read, so that of two changes none is lost."""
        try:
            self._s3.put_object(Bucket=self._bucket, Key=self._key, Body=text.encode("utf-8"), ChecksumAlgorithm="SHA256", ContentType="application/json", **({"IfMatch": was} if was else {"IfNoneMatch": "*"}))
        except Exception as e:                  # noqa: BLE001
            if _unclear(e):                     # it can have been done all the same
                try:
                    if self.read()[0] == text:
                        return
                except (OSError, UnicodeDecodeError):
                    pass
                raise OSError(f"S3 gave no clear answer, so it is not known whether {self.name} was changed. Look at it before you run this again ({_status(e) or type(e).__name__})") from e
            if _status(e) in TAKEN:
                raise DexraflowError("DX503", f"{self.name} was changed by somebody else in this moment", fix="Run this again.") from e
            raise OSError(f"S3 did not take the file ({_status(e) or type(e).__name__})") from e
