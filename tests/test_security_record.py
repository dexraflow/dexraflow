"""The record of the fifteen requirements names tests. Each of them has to be there."""
import re
from pathlib import Path

HERE = Path(__file__).parent
TEXT = (HERE.parent / "docs/recovery/security.md").read_text(encoding="utf-8")


def test_every_test_that_the_record_names_is_there():
    file, named = "test_server_security.py", []             # what stands without a file in the table at the end is from this one
    for word in re.findall(r"`(test_\w+(?:\.py)?)`", TEXT):
        if word.endswith(".py"):
            file = word
        else:
            named.append((file, word))
    assert len(named) > 80
    there = {f: set(re.findall(r"^def (test_\w+)", (HERE / f).read_text(encoding="utf-8"), re.M)) for f in {f for f, _ in named}}
    assert [(f, t) for f, t in named if t not in there[f]] == []


def test_every_requirement_has_its_tests():
    parts = dict(re.findall(r"^## S(\d+): .*?\n(.*?)(?=^## |\Z)", TEXT, re.M | re.S))
    assert sorted(map(int, parts)) == list(range(1, 16))
    assert [n for n, text in parts.items() if not re.search(r"`test_\w+`", text)] == []
    assert len(re.findall(r"^\| \[S\d+\]\(#s\d+-", TEXT, re.M)) == 15


def test_every_test_that_is_named_after_a_requirement_is_in_the_record():
    ours = {t for f in HERE.glob("test_server_*.py") for t in re.findall(r"^def (test_s\d+_\w+)", f.read_text(encoding="utf-8"), re.M)}
    assert len(ours) > 25 and sorted(t for t in ours if f"`{t}`" not in TEXT) == []


def test_the_links_of_the_table_lead_somewhere():
    def anchor(title):
        return re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")
    there = {anchor(t) for t in re.findall(r"^## (.+)$", TEXT, re.M)}
    assert [a for a in re.findall(r"\]\(#([\w-]+)\)", TEXT) if a not in there] == []
