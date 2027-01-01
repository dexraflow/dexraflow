"""One contract for both journals: the file, and the store in S3. And what only the one in S3 can meet."""
import json
import multiprocessing
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg2", reason="the server is an extra")

from made_up_s3 import MadeUpS3, S3Error  # noqa: E402

from dexraflow.errors import DexraflowError  # noqa: E402
from dexraflow.server import approvals as A  # noqa: E402
from dexraflow.server import journal_s3 as S  # noqa: E402
from dexraflow.server.approvals import Journal  # noqa: E402
from dexraflow.server.journal_s3 import S3File, S3Journal  # noqa: E402

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def notes(j, tenant=1):
    return [{k: v for k, v in e.items() if k not in ("at", "tenant")} for e in j.entries(tenant)]


class InAFile:
    def __init__(self, folder):
        self.path = folder / "journal"
        self.path.touch()
        self.open().add("server", 0, id="s")

    def open(self):
        return Journal(self.path, lambda: NOW)

    def away(self):
        self.path.unlink()

    def spoil(self):
        self.path.write_bytes(self.path.read_bytes() + b'{"what": 7}\n')

    def shorten(self):
        self.path.write_bytes(b"".join(self.path.read_bytes().splitlines(True)[:-1]))

    def change(self):
        self.path.write_bytes(self.path.read_bytes().replace(b"RP-2", b"RP-9"))

    def broken(self):
        self.path.chmod(0)


class InS3:
    def __init__(self, folder, **more):
        self.s3 = MadeUpS3(page=2, **more)
        self.open().add("server", 0, id="s")

    def open(self):
        return S3Journal(self.s3, "made-up-bucket", "journal", lambda: NOW)

    def last(self):
        return max(k for k in self.s3.rows if k.startswith(f"journal/{1:020d}/"))

    def away(self):
        self.s3.rows.clear()

    def spoil(self):
        self.s3.put_object(Bucket="made-up-bucket", Key=self.last()[:-1] + "9", Body=b"{", ChecksumAlgorithm="SHA256")

    def shorten(self):
        self.s3.delete_object(Bucket="made-up-bucket", Key=self.last())

    def change(self):
        self.s3.put_object(Bucket="made-up-bucket", Key=self.last(), Body=self.s3.rows[self.last()][0][1].replace(b"RP-2", b"RP-9"), ChecksumAlgorithm="SHA256")

    def broken(self):
        self.s3.trouble = {w: [S3Error(403, "AccessDenied")] * 99 for w in ("put", "get", "list")}


@pytest.fixture(params=[InAFile, InS3], ids=["file", "s3"])
def where(request, tmp_path):
    return request.param(tmp_path)


def unusable(do, *a, **kw):
    with pytest.raises(DexraflowError) as e:
        do(*a, **kw)
    assert e.value.code == "DX502", e.value
    return str(e.value)


# ------------------------------------------------------------ the contract
def test_the_notes_of_a_customer_have_one_order_that_everybody_sees(where):
    one, two = where.open(), where.open()
    for i in range(1, 8):
        assert (one if i % 2 else two).add("cancelled", 1, target=f"RP-{i}") == ""
        assert notes(one) == notes(two) == [{"what": "cancelled", "target": f"RP-{n}"} for n in range(1, i + 1)]       # at once, also through the other one
    assert notes(where.open()) == notes(one) and one.entries(1)[0]["at"] == NOW.isoformat() and one.entries(1)[0]["tenant"] == 1


def test_customers_do_not_see_each_other(where):
    j = where.open()
    j.add("cancelled", 1, target="RP-1")
    j.add("cancelled", 2, target="RP-2")
    j.add("cancelled", 11, target="RP-11")
    assert [notes(where.open(), t) for t in (1, 2, 3, 11)] == [[{"what": "cancelled", "target": "RP-1"}], [{"what": "cancelled", "target": "RP-2"}], [], [{"what": "cancelled", "target": "RP-11"}]]
    assert j.tenants() == where.open().tenants() == {1, 2, 11}
    seen = []
    j.add("sent", 1, lambda known: seen.append(known) or "", plan="x")
    assert [e["target"] for e in seen[0]] == ["RP-1"]


def test_what_somebody_does_with_the_answer_changes_nothing(where):
    j = where.open()
    j.add("cancelled", 1, target="RP-1")
    j.entries(1).clear()
    assert len(j.entries(1)) == 1


def test_a_refusal_notes_nothing_and_its_words_are_the_answer(where):
    j = where.open()
    j.add("cancelled", 1, target="RP-1")
    assert j.add("sent", 1, lambda known: "it was cancelled" if known else "", plan="x") == "it was cancelled"
    assert j.add_all(1, [{"what": "a"}, {"what": "b"}], lambda known: "no") == "no"
    assert len(j.entries(1)) == len(where.open().entries(1)) == 1


def test_an_error_says_when_it_is_certain_that_nothing_was_noted(where, monkeypatch):
    """Only then the worker may try the same approval again in another run."""
    def certain(e):
        return getattr(e.value, "nothing_noted", False)
    j = where.open()
    j.entries(1)

    def silent(known):                                       # the worker's list of approvers does not answer
        raise A._unusable("made up")
    with pytest.raises(DexraflowError) as e:
        j.add("sent", 1, silent, plan="x")
    assert certain(e) and notes(where.open()) == []
    monkeypatch.setattr(S, "WAIT", 0.0)
    if isinstance(where, InAFile):
        monkeypatch.setattr(A.os, "open", lambda *a: (_ for _ in ()).throw(OSError("made up")))
    else:
        where.s3.trouble = {"list": ["silent"]}
    with pytest.raises(DexraflowError) as e:
        j.add("sent", 1, plan="x")
    assert certain(e)
    monkeypatch.undo()
    assert notes(where.open()) == []


def test_a_note_whose_answer_was_lost_is_never_said_to_be_missing(monkeypatch):
    where = InS3(None)
    monkeypatch.setattr(S, "WAIT", 0.3)
    j = where.open()
    where.s3.before = lambda what, kw: what == "put" and where.s3.trouble.update(put=["lost after"], list=["silent"] * 99)
    with pytest.raises(DexraflowError) as e:
        j.add("sent", 1, plan="x")
    assert not getattr(e.value, "nothing_noted", False) and e.value.maybe_noted
    where.s3.trouble, where.s3.before = {}, None
    assert notes(where.open()) == [{"what": "sent", "plan": "x"}]


def test_several_notes_are_all_there_or_none(where):
    j = where.open()
    many = [{"what": "cancelled", "target": f"RP-{i}", "by": 'S}"am', "plans": ["x", "y"]} for i in range(100)]
    assert j.add_all(1, many) == "" and notes(j) == notes(where.open()) == many
    assert {e["at"] for e in j.entries(1)} == {NOW.isoformat()} and j.add_all(1, []) == "" and len(j.entries(1)) == 100
    assert j.add_all(1, [{"what": "one"}]) == "" and notes(j)[-1] == {"what": "one"}


def test_a_note_can_hold_more_than_words(where):
    a, b = where.open(), where.open()
    a.add("made up", 1, kept={"1": 5}, rows=[{"x": "}"}], name="}{")
    a.add("made up", 1)
    assert [(e["what"], e.get("kept"), e.get("rows"), e.get("name")) for e in b.entries(1)] == [("made up", {"1": 5}, [{"x": "}"}], "}{"), ("made up", None, None, None)]


def test_a_journal_that_is_not_there_is_not_an_empty_one(where):
    seen = where.open()
    seen.add("cancelled", 1, target="RP-1")
    where.away()
    for j in (seen, where.open()):
        unusable(j.entries, 1)
        unusable(j.entries, 2)
        unusable(j.add, "sent", 1, plan="x")
        unusable(j.tenants)


@pytest.mark.parametrize("how", ["shorten", "change"])
def test_a_history_that_changed_is_an_error_for_whoever_read_it(where, how):
    j = where.open()
    j.add("cancelled", 1, target="RP-1")
    j.add("cancelled", 1, target="RP-2")
    j.entries(1)
    getattr(where, how)()
    unusable(j.entries, 1)
    unusable(j.add, "sent", 1, plan="x")


def test_what_cannot_be_read_as_a_note_is_an_error(where):
    j = where.open()
    j.add("cancelled", 1, target="RP-1")
    where.spoil()
    unusable(j.entries, 1)
    unusable(where.open().entries, 1)


def test_no_right_to_the_journal_is_an_error_at_once(where):
    j = where.open()
    j.add("cancelled", 1, target="RP-1")
    where.broken()
    began = time.monotonic()
    for one in (j, where.open()):
        assert "example.com" not in unusable(one.entries, 1) + unusable(one.add, "sent", 1, plan="x")
    assert time.monotonic() - began < 2


def _sender(path, go, out):
    j = Journal(path)
    go.wait(20)
    out.put([i for i in range(400) if not j.add("sent", 1, lambda known: "over" if any(e["what"] == "cancelled" for e in known) else "", plan=str(i))])


def test_many_processes_note_a_use_until_one_cancels(tmp_path):
    """After the cancellation there is no note of a use, whoever wrote it."""
    where, ctx = InAFile(tmp_path), multiprocessing.get_context("spawn")
    go, out = ctx.Event(), ctx.Queue()
    all_of_them = [ctx.Process(target=_sender, args=(where.path, go, out)) for _ in range(3)]
    for p in all_of_them:
        p.start()
    go.set()
    j = where.open()
    end = time.monotonic() + 30
    while len(j.entries(1)) < 20 and time.monotonic() < end:
        time.sleep(0.002)
    j.add("cancelled", 1)
    said = sum(len(out.get(timeout=30)) for _ in all_of_them)
    for p in all_of_them:
        p.join(20)
    kinds = [e["what"] for e in j.entries(1)]
    assert kinds[-1] == "cancelled" and kinds.count("sent") == said >= 20


def test_many_computers_note_a_use_until_one_cancels():
    """The same in S3, where each has its own view, and some answers are lost."""
    where, said, stop = InS3(None, slow=0.001), [], threading.Event()
    where.s3.page = 100
    where.s3.trouble["put"] = [None] * 9 + ["lost after", "lost before", S3Error(409, "ConditionalRequestConflict"), S3Error(503, "SlowDown")] * 3

    def sender(k):
        j = where.open()
        for i in range(400):
            if j.add("sent", 1, lambda known: "over" if any(e["what"] == "cancelled" for e in known) else "", plan=f"{k}-{i}"):
                return
            said.append(f"{k}-{i}")
    threads = [threading.Thread(target=sender, args=(k,)) for k in range(4)]
    for t in threads:
        t.start()
    j = where.open()
    end = time.monotonic() + 20
    while len(j.entries(1)) < 25 and time.monotonic() < end:
        stop.wait(0.005)
    j.add("cancelled", 1)
    for t in threads:
        t.join(20)
    noted = [e.get("plan") for e in where.open().entries(1)]
    assert noted[-1] is None and sorted(noted[:-1]) == sorted(said) and len(said) >= 24 and not any(t.is_alive() for t in threads)


# ------------------------------------------------------------ S3 only
@pytest.fixture
def s3():
    return InS3(None)


def test_the_names_and_the_condition_of_each_object(s3):
    j = s3.open()
    j.add("cancelled", 7, target="RP-1")
    j.add("cancelled", 7, target="RP-2")
    assert [k for k in sorted(s3.s3.rows)] == ["journal/" + "0" * 20 + "/000000000001", "journal/00000000000000000007/000000000001", "journal/00000000000000000007/000000000002"]
    with pytest.raises(S3Error):          # what the journal relies on
        s3.s3.put_object(Bucket="made-up-bucket", Key="journal/00000000000000000007/000000000002", Body=b"{}", IfNoneMatch="*", ChecksumAlgorithm="SHA256")


def test_a_folder_without_the_servers_own_note_is_no_journal(s3):
    other = S3Journal(s3.s3, "made-up-bucket", "journl")
    assert "no journal" in unusable(other.entries, 1)
    unusable(other.add, "cancelled", 1, target="RP-1")
    unusable(other.tenants)
    assert not [k for k in s3.s3.rows if k.startswith("journl")]
    assert other.add("server", 0, id="new") == "" and other.entries(1) == []


@pytest.mark.parametrize("trouble", [["lost after"], ["lost before"], ["lost before", "lost after"], [S3Error(409, "ConditionalRequestConflict")], [S3Error(500, "InternalError"), "lost after"]], ids=str)
def test_a_note_without_an_answer_is_there_exactly_once(s3, trouble):
    j, asked = s3.open(), []
    j.add("cancelled", 1, target="RP-1")
    s3.s3.trouble["put"] = list(trouble)
    assert j.add("sent", 1, lambda known: asked.append(len(known)) or ("used before" if any(e["what"] == "sent" for e in known) else ""), plan="x") == ""       # its own note is no earlier use
    assert [e["what"] for e in s3.open().entries(1)] == ["cancelled", "sent"] and set(asked) == {1}


def test_whoever_lost_the_number_is_asked_again(s3):
    """Between the look and the note, somebody cancelled."""
    j, other = s3.open(), s3.open()
    j.entries(1), other.entries(1)

    def before(what, kw):
        if what == "put":
            s3.s3.before = None
            other.add("cancelled", 1, target="RP-1")
    s3.s3.before = before
    assert j.add("sent", 1, lambda known: "it was cancelled" if known else "", plan="x") == "it was cancelled"
    assert [e["what"] for e in j.entries(1)] == ["cancelled"]


def test_when_s3_does_not_answer_for_long_the_note_fails(s3, monkeypatch):
    monkeypatch.setattr(S, "WAIT", 0.3)
    j = s3.open()
    j.add("cancelled", 1, target="RP-1")
    for what in ("put", "list"):
        s3.s3.trouble = {what: ["lost before"] * 999}
        began = time.monotonic()
        unusable(j.add, "sent", 1, plan="x")
        assert time.monotonic() - began < 1.5
    s3.s3.trouble = {}
    assert len(j.entries(1)) == 1


def test_a_hole_a_second_version_and_a_foreign_name_are_errors(s3):
    j = s3.open()
    for i in range(5):
        j.add("cancelled", 1, target=f"RP-{i}")
    where, whole = f"journal/{1:020d}/", dict(s3.s3.rows)
    for change in ({where + "000000000003": None}, {where + "000000000003": [("v99", b"{}"), *whole[where + "000000000003"]]}, {where + "note.txt": [("v98", b"{}")]},
                   {where + "000000000003": [("v97", None), *whole[where + "000000000003"]]}):
        s3.s3.rows = {k: v for k, v in {**whole, **change}.items() if v}
        unusable(s3.open().entries, 1)
        unusable(s3.open().add, "sent", 1, plan="x")
    s3.s3.rows = whole
    assert len(s3.open().entries(1)) == 5


def test_an_older_note_that_was_deleted_is_noticed_by_those_who_run(s3, monkeypatch):
    """Between two whole looks only the end is looked at: each look is one request."""
    j = s3.open()
    for i in range(5):
        j.add("cancelled", 1, target=f"RP-{i}")
    s3.s3.delete_object(Bucket="made-up-bucket", Key=f"journal/{1:020d}/000000000002")
    assert len(j.entries(1)) == 5
    monkeypatch.setattr(S, "AGAIN", -1.0)
    unusable(j.entries, 1)


def test_a_note_of_another_customer_does_not_count_here(s3):
    j = s3.open()
    j.add("cancelled", 1, target="RP-1")
    s3.s3.rows[f"journal/{2:020d}/000000000001"] = [("v77", s3.s3.rows[f"journal/{1:020d}/000000000001"][0][1])]
    unusable(j.entries, 2)


def test_a_bucket_that_keeps_no_versions_is_refused():
    s3 = MadeUpS3(versioning=False)
    assert "versions" in unusable(S3Journal(s3, "made-up-bucket", "journal").add, "server", 0, id="s")


def test_a_note_that_is_in_the_bucket_is_not_called_nothing():
    """Somebody suspended the versions. The bucket takes the note, and only then the journal sees that it cannot be used."""
    s3 = MadeUpS3()
    S3Journal(s3, "made-up-bucket", "journal").add("server", 0, id="s")
    s3.versioning = False
    j = S3Journal(s3, "made-up-bucket", "journal")
    with pytest.raises(DexraflowError) as e:
        j.add("paused", 1, on=True)
    assert json.loads(s3.rows[f"journal/{1:020d}/{1:012d}"][0][1])["notes"] == [{"what": "paused", "on": True}]
    assert "versions" in str(e.value) and "The note was written" in e.value.fix and "Nothing" not in e.value.fix and not getattr(e.value, "nothing_noted", False)
    assert "Nothing was written" in str(pytest.raises(DexraflowError, j.entries, 1).value.fix)          # a look writes nothing


def test_a_lead_with_five_corrections_is_well_within_the_time_of_the_engine(s3):
    """Eleven looks and five notes, at 50 ms for each request. LATE is 20 seconds."""
    j = s3.open()
    for i in range(30):
        j.add("cancelled", 1, target=f"RP-{i}")
    j = s3.open()
    j.entries(1)
    s3.s3.slow, s3.s3.page, s3.s3.calls = 0.05, 1000, []
    began = time.monotonic()
    for i in range(5):
        j.entries(1)
        j.add("sent", 1, lambda known: "", plan=str(i))
        j.entries(1)
    j.entries(1)
    assert time.monotonic() - began < 2 and len(s3.s3.calls) == 21


def test_the_first_look_reads_many_notes_at_the_same_time(s3):
    j = s3.open()
    for i in range(100):
        j.add("cancelled", 1, target=f"RP-{i}")
    s3.s3.slow, s3.s3.page = 0.05, 1000
    began = time.monotonic()
    assert [e["target"] for e in s3.open().entries(1)] == [f"RP-{i}" for i in range(100)]
    assert time.monotonic() - began < 2


def test_a_first_look_that_is_too_long_goes_on_at_the_next_try(monkeypatch):
    """Thousands of notes after a start. What was read counts, and half of it is never taken for the whole."""
    s3 = MadeUpS3()
    a = S3Journal(s3, "made-up-bucket", "journal")
    a.add("server", 0, id="made-up")
    for i in range(10):
        a.add("made up", 1, n=i)
    fresh, now = S3Journal(s3, "made-up-bucket", "journal"), [0.0]
    fresh.entries(0)
    monkeypatch.setattr(S, "PORTION", 4)
    monkeypatch.setattr(S, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=time.sleep))
    s3.before = lambda what, kw: now.__setitem__(0, now[0] + (S.WAIT / 5 if what == "get" else 0))
    tries = 0
    while True:
        tries += 1
        try:
            found = fresh.entries(1)
            break
        except DexraflowError as e:
            assert e.code == "DX502" and tries < 10
    assert [e["n"] for e in found] == list(range(10)) and tries > 1


# ------------------------------------------------------------ a journal of years
def long_one(monkeypatch, n=20, each=S.WAIT / 5):
    """A journal of `n` notes of the server and of a customer, where each note takes `each` seconds. The store and the clock."""
    s3, now = MadeUpS3(page=7), [0.0]
    j = S3Journal(s3, "made-up-bucket", "journal")
    j.add("server", 0, id="made-up")
    for i in range(n):
        j.add("made up", 1, n=i)
        j.add("marker", 0, n=i)
    monkeypatch.setattr(S, "PORTION", 4)
    monkeypatch.setattr(S, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)))
    s3.before = lambda what, kw: now.__setitem__(0, now[0] + (each if what == "get" else 0))
    return s3, now


def test_a_command_reads_a_long_journal_to_its_end(monkeypatch):
    """It is a new program each time: what one that gave up had read is lost, and trying again never helps."""
    s3, now = long_one(monkeypatch)
    unusable(S3Journal(s3, "made-up-bucket", "journal").entries, 0)
    steps = []
    j = S3Journal(s3, "made-up-bucket", "journal", step=lambda *n: steps.append(n))
    assert [e["n"] for e in j.entries(1)] == list(range(20)) and now[0] > 3 * S.WAIT
    assert steps[0] == (0, 0) and (0, 14) in steps and (21, 21) in steps and [n for n in steps if n[1] > 0][-1] == (20, 20) and steps[-1] == (0, -1)
    fresh = S3Journal(s3, "made-up-bucket", "journal", step=lambda *n: None)
    s3.trouble["put"] = [S3Error(412, "PreconditionFailed")]                 # the time for the note begins after the reading
    assert fresh.add("made up", 1, n=20) == "" and fresh.tenants() == {1}


def test_patience_ends_when_s3_does_not_answer(monkeypatch):
    s3, now = long_one(monkeypatch)
    s3.trouble["get"] = [None] * 9 + [S3Error(503, "SlowDown")] * 1000
    assert "cannot be read (503)" in unusable(S3Journal(s3, "made-up-bucket", "journal", step=lambda *n: None).entries, 0)
    assert len(s3.trouble["get"]) > 500


def test_patience_is_only_for_the_start(monkeypatch):
    s3, now = long_one(monkeypatch)
    j = S3Journal(s3, "made-up-bucket", "journal")
    with S.patiently(j, lambda *n: None):
        assert len(j.entries(0)) == 21
    assert "still being read" in unusable(j.entries, 1)


def test_each_look_reads_something_also_when_the_names_alone_take_too_long(monkeypatch):
    s3, now = long_one(monkeypatch, each=0)
    s3.before = lambda what, kw: now.__setitem__(0, now[0] + (S.WAIT if what == "list" else 0))
    j, tries = S3Journal(s3, "made-up-bucket", "journal"), 0
    while tries < 20:
        tries += 1
        try:
            assert len(j.entries(1)) == 20
            break
        except DexraflowError as e:
            assert e.reason == S.BEING_READ
    assert tries < 20


def test_whoever_waits_is_told_every_ten_seconds(monkeypatch):
    now, said = [0.0], []
    monkeypatch.setattr(S, "time", SimpleNamespace(monotonic=lambda: now[0]))
    step = S.slowly(said.append)
    now[0] = 60                                             # the work before it does not count
    step(0, 0)
    for n in range(1, 25):
        now[0] += 1
        step(n, 24)
    assert said == ["The journal of approvals is still being read: 10 of 24 notes", "The journal of approvals is still being read: 20 of 24 notes"]


def test_many_short_journals_one_after_the_other_are_one_long_reading(monkeypatch):
    now, said = [0.0], []
    monkeypatch.setattr(S, "time", SimpleNamespace(monotonic=lambda: now[0]))
    step = S.slowly(said.append)
    for _ in range(50):
        step(0, 0)
        now[0] += 0.5
        step(3, 3)
    assert len(said) == 2 and said[0].startswith("The journal of approvals is still being read")


def a_clock(monkeypatch):
    now, said = [0.0], []
    monkeypatch.setattr(S, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=lambda s: None))
    made_up = MadeUpS3()
    S.S3Journal(made_up, "made-up-bucket", "j").add("server", 0)
    return now, said, made_up


def test_customers_without_notes_are_read_too_and_slowly(monkeypatch):
    now, said, made_up = a_clock(monkeypatch)
    made_up.before = lambda *a: now.__setitem__(0, now[0] + 0.6)
    j = S.S3Journal(made_up, "made-up-bucket", "j", step=S.slowly(said.append))
    for t in range(100, 130):
        j.entries(t)
    assert len(said) >= now[0] // 15 > 1, (now, said)


def test_one_new_note_after_other_work_is_not_a_long_reading(monkeypatch):
    now, said, made_up = a_clock(monkeypatch)
    mine = S.S3Journal(made_up, "made-up-bucket", "j", step=S.slowly(said.append))
    mine.entries(0)
    now[0] += 40
    S.S3Journal(made_up, "made-up-bucket", "j").add("marker", 0, n=1)
    assert len(mine.entries(0)) == 2 and said == []


def test_one_that_waits_for_s3_holds_up_no_other_customer(s3):
    j, free = s3.open(), threading.Event()
    j.add("cancelled", 1, target="RP-1")
    j.add("cancelled", 2, target="RP-1")
    s3.s3.before = lambda what, kw: free.wait(10) if f"{1:020d}" in (kw.get("Key") or kw["Prefix"]) else None
    slow = threading.Thread(target=lambda: j.entries(1))
    slow.start()
    began = time.monotonic()
    assert j.add("cancelled", 2, target="RP-2") == "" and time.monotonic() - began < 1
    free.set()
    slow.join(10)


# ------------------------------------------------------------ the settings
def test_where_a_journal_is(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "client", MadeUpS3)
    assert isinstance(S.open_journal(tmp_path / "journal"), Journal)
    j = S.open_journal("s3://made-up-bucket/one/journal/")
    assert isinstance(j, S3Journal) and j._key(1, 1) == f"one/journal/{1:020d}/{1:012d}"
    for bad in ("s3://", "s3://bucket", "s3://bucket/", "s3://Bu/x", "s3://bucket/../x", "s3://bucket/a b"):
        with pytest.raises(DexraflowError):
            S.open_journal(bad)


def test_a_file_in_s3_is_changed_only_when_it_is_the_one_that_was_read():
    s3 = MadeUpS3()
    f = S3File(s3, "made-up-bucket", "approvers.json")
    with pytest.raises(FileNotFoundError):
        f.read()
    f.replace("{}", None)
    text, was = f.read()
    assert text == "{}" == f.read_text()
    with pytest.raises(DexraflowError):
        f.replace("[]", None)
    f.replace('{"1": {}}', was)
    with pytest.raises(DexraflowError):
        f.replace("[]", was)
    s3.trouble["get"] = ["lost before"]
    with pytest.raises(OSError):
        f.read_text()
    assert f.read_text() == '{"1": {}}'


def test_a_change_of_a_file_whose_answer_got_lost_is_looked_at():
    s3 = MadeUpS3()
    f = S3File(s3, "made-up-bucket", "approvers.json")
    s3.trouble["put"] = ["lost after"]
    f.replace("{}", None)                                   # it was done
    s3.trouble["put"] = ["lost before"]
    with pytest.raises(OSError, match="not known whether approvers.json was changed"):
        f.replace("[]", f.read()[1])
    assert f.read_text() == "{}"
    was = f.read()[1]
    s3.trouble.update(put=["lost after"], get=[S3Error(503, "SlowDown")])
    with pytest.raises(OSError, match="not known"):
        f.replace("[]", was)
    s3.trouble["put"] = [S3Error(403, "AccessDenied")]
    with pytest.raises(OSError, match="did not take"):
        f.replace("{}", "x")


def test_a_worker_reads_its_list_from_s3_each_time():
    s3 = MadeUpS3()
    f = S3File(s3, "made-up-bucket", "approvers.json")
    mine = A.Approvals(f, None, 1, "a run")
    unusable(mine._keys, "p1")
    f.replace(json.dumps({"1": {"p1": ["a key"]}}), None)
    assert mine._keys("p1") == ["a key"] and mine._keys("p2") == []
    f.replace("{}", f.read()[1])
    assert mine._keys("p1") == []
