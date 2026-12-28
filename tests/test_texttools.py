# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Tidying lines when merging; splitting, comparing and counting text files."""

import codecs
import dataclasses
import re

import pytest
from fastapi.testclient import TestClient

from dirhive import textmerge, texttools
from dirhive.api import create_app
from dirhive.jobs import Worker
from dirhive.textmerge import Stats, line_steps, parse_fields

from conftest import PASSWORD, add_user


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "box"
    root.mkdir()
    (root / "accounts.txt").write_text(
        "alice@a.com:pw1:x\nbob@b.com----pw2\ncarol@c.com:pw3:y\nshort\n  dave@d.com:pw4:z  \n")
    (root / "nums.txt").write_text("10 ten\n9 nine\napple\n100 hundred\n-1 minus\nBanana\n")
    (root / "a.txt").write_text("one\ntwo\nthree\nTwo\nfour\none\n")
    (root / "b.txt").write_text("two\nfive\n  four \n")
    (root / "gbk.txt").write_bytes("第一行\n第二行\r\n第三行\n".encode("gb18030"))
    (root / "u16.txt").write_bytes(codecs.BOM_UTF16_LE + "x1\ny2\nz3\n".encode("utf-16-le"))
    return root


@pytest.fixture
def client(db, settings, box):
    app = create_app(settings, db)
    add_user(db, "admin", admin=True)
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        loc = c.post("/api/locations", json={"name": "box", "root": str(box)}).json()["id"]
        c.post(f"/api/locations/{loc}/index")
        Worker(db, settings).run_until_idle()
        yield c, loc


def _job(c, db, settings, loc, what, **body):
    r = c.post(f"/api/locations/{loc}/text/{what}", json=body)
    assert r.status_code == 202, r.text
    Worker(db, settings).run_until_idle()
    return c.get(f"/api/jobs/{r.json()['id']}").json()


def _steps(**params):
    stats = Stats()
    step = line_steps(params, stats)
    return step, stats


# -- the steps -------------------------------------------------------------------------------


def test_fields():
    assert parse_fields("2") == [(2, 2)]
    assert parse_fields("1, 3") == [(1, 1), (3, 3)]
    assert parse_fields("2-4,6-") == [(2, 4), (6, None)]
    assert parse_fields("-2") == [(1, 2)]
    for bad in ["", "0", "a", "3-2", "1,,2"]:
        with pytest.raises(ValueError):
            parse_fields(bad)


def test_steps_on_single_lines():
    step, stats = _steps(column={"separator": ":", "fields": "1,3"}, trim=True)
    assert step("  a:b:c ") == "a:c"
    assert step("a:b") == "a"  # what there is of the columns
    assert step("abc") == "abc" and stats.no_column == 0  # column 1 is the whole line
    step, stats = _steps(column={"separator": ":", "fields": "2,3"})
    assert step("abc") is None and stats.no_column == 1  # none of the columns asked for
    step, _ = _steps(column={"separator": "----", "fields": "2-"})
    assert step("u----p----q") == "p----q"
    step, stats = _steps(replace=[{"find": "@", "to": " at "}, {"find": r"(\d+)", "to": r"<\1>", "regex": True}])
    assert step("a@b 12") == "a at b <12>" and step("plain") == "plain" and stats.replaced == 1
    step, _ = _steps(replace=[{"find": "a.c", "to": r"\1"}])  # literal, also the replacement
    assert step("xa.cx abc") == r"x\1x abc"
    step, stats = _steps(filter={"mode": "keep", "words": ["pass", "PW"], "ignore_case": True})
    assert step("my pw") == "my pw" and step("Password") == "Password" and step("none") is None
    step, _ = _steps(filter={"mode": "drop", "words": [r"^\d+$"], "regex": True})
    assert step("123") is None and step("12a") == "12a"
    step, stats = _steps(min_length=3, max_length=5, drop_empty=True)
    assert [step(x) for x in ["ab", "abc", "abcdef", ""]] == [None, "abc", None, None]
    assert stats.by_length == 3 and stats.empty == 0  # "" is too short first


def test_filter_words_are_each_looked_for_as_written():
    """They were put into one expression. There a word cannot begin with flags of its own,
    two cannot name a group alike (the job failed on both), and "\\1" in a word meant the
    group of the word before it: its lines were not found, and nothing said so."""
    step, _ = _steps(filter={"mode": "keep", "words": ["(?i)admin", "root"], "regex": True})
    assert step("ADMIN:1") == "ADMIN:1" and step("root:2") == "root:2" and step("ROOT:3") is None
    step, _ = _steps(filter={"mode": "keep", "words": ["(?P<x>foo)", "(?P<x>bar)"], "regex": True})
    assert step("a bar") == "a bar" and step("baz") is None
    step, stats = _steps(filter={"mode": "drop", "words": ["(foo|bar)baz", r"(\w)\1"], "regex": True})
    assert step("hello") is None and step("foobaz") is None and step("abc") == "abc" and stats.filtered == 2
    # Words without groups are still looked for in one go, next to the others.
    assert isinstance(textmerge.compile_filter({"words": ["a+", "b"], "regex": True})[1], re.Pattern)
    step, _ = _steps(filter={"mode": "keep", "words": ["a+b", r"(\d)\1", "c$"], "regex": True})
    assert [step(x) for x in ["aab", "x77", "abc", "a1b2", "c d"]] == ["aab", "x77", "abc", None, None]
    assert len(textmerge.compile_filter({"words": ["a+b", r"(\d)\1", "c$"], "regex": True})[1].patterns) == 2


def test_merge_bad_steps_are_refused(client):
    c, loc = client
    for extra in [{"replace": [{"find": "(", "regex": True}]}, {"filter": {"words": ["["], "regex": True}},
                  {"column": {"separator": ":", "fields": "x"}}, {"min_length": 5, "max_length": 2},
                  {"each": True, "name_suffix": "a\0b"},  # no file can be named so: the job failed
                  {"replace": [{"find": "a", "to": r"\2", "regex": True}]}]:
        r = c.post(f"/api/locations/{loc}/text/merge", json={"paths": ["a.txt"], "name": "x.txt", **extra})
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_steps", extra


# -- merging with the steps ------------------------------------------------------------------


def test_merge_takes_a_column_and_filters(client, db, settings, box):
    c, loc = client
    job = _job(c, db, settings, loc, "merge", paths=["accounts.txt"], name="emails.txt", trim=True,
               column={"separator": ":", "fields": "1"}, filter={"mode": "drop", "words": ["carol"]},
               min_length=6)
    assert job["state"] == "succeeded", job
    # "bob@b.com----pw2" has no ":" so it stays whole (one column); "short" is too short.
    assert (box / "emails.txt").read_text() == "alice@a.com\nbob@b.com----pw2\ndave@d.com\n"
    r = job["result"]
    assert r["filtered"] == 1 and r["by_length"] == 1 and r["lines_out"] == 3


def test_merge_sorts(client, db, settings, box):
    c, loc = client
    job = _job(c, db, settings, loc, "merge", paths=["nums.txt"], name="s.txt", sort="asc", sort_numeric=True)
    assert (box / "s.txt").read_text().splitlines() == ["-1 minus", "9 nine", "10 ten", "100 hundred",
                                                        "Banana", "apple"]
    job = _job(c, db, settings, loc, "merge", paths=["nums.txt"], name="s.txt", sort="desc", ignore_case=True,
               headers=True)
    assert job["result"]["path"] == "s (2).txt"
    # No header when sorting; case ignored for the order.
    assert (box / "s (2).txt").read_text().splitlines() == ["Banana", "apple", "9 nine", "100 hundred",
                                                            "10 ten", "-1 minus"]


def test_big_sort_goes_through_runs(client, db, settings, box, monkeypatch):
    c, loc = client
    monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 100)
    monkeypatch.setattr(textmerge, "BUCKET_BYTES", 3000)
    lines = [f"k{(i * 7919) % 2000:05d}" for i in range(4000)]
    (box / "big.txt").write_text("\n".join(lines) + "\n")
    job = _job(c, db, settings, loc, "merge", paths=["big.txt"], name="sorted.txt", sort="asc")
    assert job["state"] == "succeeded", job
    assert (box / "sorted.txt").read_text().splitlines() == sorted(set(lines))
    job = _job(c, db, settings, loc, "merge", paths=["big.txt"], name="all.txt", sort="desc", dedupe=False)
    assert (box / "all.txt").read_text().splitlines() == sorted(lines, reverse=True)
    assert not list((settings.data_dir / "tmp").glob("merge-*"))


# -- splitting -------------------------------------------------------------------------------


def _parts(folder):
    return [(p.name, p.read_bytes()) for p in sorted(folder.iterdir())]


def test_split_by_lines_keeps_the_bytes(client, db, settings, box):
    c, loc = client
    job = _job(c, db, settings, loc, "split", path="gbk.txt", by="lines", count=2)
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["path"] == "gbk (split)" and r["files"] == 2 and r["lines"] == 3
    assert _parts(box / "gbk (split)") == [("gbk-001.txt", "第一行\n第二行\r\n".encode("gb18030")),
                                          ("gbk-002.txt", "第三行\n".encode("gb18030"))]
    assert (box / "gbk.txt").exists()
    entry = c.get(f"/api/locations/{loc}/entry", params={"path": "gbk (split)/gbk-001.txt"})
    assert entry.status_code == 200  # indexed


def test_split_by_parts_and_bytes(client, db, settings, box):
    c, loc = client
    (box / "ten.txt").write_text("".join(f"line{i}\n" for i in range(10)))  # 6 bytes a line
    job = _job(c, db, settings, loc, "split", path="ten.txt", by="parts", count=3, name="three")
    parts = _parts(box / "three")
    assert len(parts) == 3 and b"".join(d for _, d in parts) == (box / "ten.txt").read_bytes()
    # Each part ends with the line that reaches its third of the file (20 and 40 of 60 bytes).
    assert [d.count(b"\n") for _, d in parts] == [4, 3, 3]
    job = _job(c, db, settings, loc, "split", path="ten.txt", by="bytes", count=13)
    parts = _parts(box / job["result"]["path"])
    assert [d.count(b"\n") for _, d in parts] == [3, 3, 3, 1]
    # UTF-16 comes out as UTF-8.
    job = _job(c, db, settings, loc, "split", path="u16.txt", by="lines", count=2)
    assert job["result"]["encoding"] == "utf-16"
    assert [d for _, d in _parts(box / "u16 (split)")] == [b"x1\ny2\n", b"z3\n"]
    # By parts it is measured as it is in the file, the byte order mark and two bytes a character.
    job = _job(c, db, settings, loc, "split", path="u16.txt", by="parts", count=3, name="u16-3")
    assert [d for _, d in _parts(box / "u16-3")] == [b"x1\n", b"y2\n", b"z3\n"]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_split_into_parts_makes_as_many_as_asked(client, db, settings, box, encoding):
    """A part ends with a whole line, so it is a little longer than its share. Measured from
    where each part began, the file ran out before the last ones were made (199 of 200);
    and a UTF-16 file, measured in the UTF-8 bytes written, gave half of them."""
    c, loc = client
    text = "".join(f"user{i}@mail.com:{'p' * (4 + i * 7 % 17)}\n" for i in range(10_000))
    (box / "many.txt").write_bytes(text.encode(encoding))
    job = _job(c, db, settings, loc, "split", path="many.txt", by="parts", count=200)
    parts = _parts(box / "many (split)")
    assert job["result"]["files"] == len(parts) == 200
    assert b"".join(d for _, d in parts).decode() == text
    sizes = [len(d) for _, d in parts]
    assert max(sizes) - min(sizes) < 100  # about the same size: they differ by a line or two


def test_split_reads_damaged_utf16_as_merging_does(client, db, settings, box):
    """With a replacement character for what is no character. The job failed on it."""
    c, loc = client
    text = "a1\nb2\n".encode("utf-16-le")
    (box / "odd.txt").write_bytes(codecs.BOM_UTF16_LE + text + b"c")  # half a character at its end
    job = _job(c, db, settings, loc, "split", path="odd.txt", by="lines", count=2)
    assert job["state"] == "succeeded", job
    assert [d for _, d in _parts(box / "odd (split)")] == [b"a1\nb2\n", "\ufffd".encode()]
    (box / "lone.txt").write_bytes(codecs.BOM_UTF16_LE + b"\x00\xd8" + text)  # half a pair at its start
    job = _job(c, db, settings, loc, "split", path="lone.txt", by="rule", rule="first_char")
    assert job["state"] == "succeeded", job
    assert dict(_parts(box / "lone (split)")) == {"other.txt": "\ufffda1\n".encode(), "b.txt": b"b2\n"}


def test_split_by_a_long_value_makes_names_that_fit(client, db, settings, box):
    """A name was cut to 100 characters, which may be 300 bytes or more: no file can be
    named so, and the job failed."""
    c, loc = client
    long = "字" * 90
    (box / "wide.txt").write_text(f"{long}:1\nshort:2\n{long}:3\n")
    job = _job(c, db, settings, loc, "split", path="wide.txt", by="rule", rule="column", separator=":", field=1)
    assert job["state"] == "succeeded", job
    assert dict(_parts(box / "wide (split)")) == {
        "short.txt": b"short:2\n", "字" * 83 + ".txt": f"{long}:1\n{long}:3\n".encode()}  # 253 bytes
    assert texttools.group_name("\U0001f600" * 100, ".txt") == "\U0001f600" * 62 + ".txt"  # whole characters
    assert texttools.group_name("a" * 300, ".txt") == "a" * 100 + ".txt"  # as before


def test_names_made_of_a_long_name_are_cut_to_fit(client, db, settings, box):
    """"name (tidy).txt", "name-001.txt", "name (split)", "name-8.txt" of a name that is as
    long as a name may be are too long: the job failed on them."""
    c, loc = client
    long = "n" * 251 + ".txt"  # 255 bytes
    (box / long).write_text("b:1\naa:22\nb:1\n")
    job = _job(c, db, settings, loc, "merge", paths=[long], name="x", each=True)
    assert job["state"] == "succeeded", job
    tidy = job["result"]["outputs"][0][1]
    assert tidy == "n" * 237 + " (tidy).txt" and (box / tidy).read_text() == "b:1\naa:22\n"
    job = _job(c, db, settings, loc, "merge", paths=[long], name="x", each=True, by_length=True,
               min_length=1, max_length=9)
    assert job["state"] == "succeeded", job
    assert sorted(p.name for p in box.iterdir() if p.name.startswith("nn") and p.name not in (long, tidy)) == [
        "n" * 242 + "-3.txt", "n" * 242 + "-5.txt"]
    job = _job(c, db, settings, loc, "split", path=long, by="lines", count=2)
    assert job["state"] == "succeeded", job
    assert job["result"]["path"] == "n" * 240 + " (split)"
    assert job["result"]["names"] == ["n" * 240 + "-001.txt", "n" * 240 + "-002.txt"]
    job = _job(c, db, settings, loc, "split", path=long, by="rule", rule="first_char", dest="")
    assert job["state"] == "succeeded", job
    assert job["result"]["path"] == "n" * 240 + " (split) (2)"
    # Whole characters are left, and a name that fits is as it was.
    assert textmerge.fit_name("名" * 100, "-0001", ".txt") == "名" * 79 + "-0001.txt"  # 239 bytes are left
    assert textmerge.fit_name("short", " (tidy)", ".txt") == "short (tidy).txt"


def test_names_no_file_can_have_are_refused_at_once(client):
    """The job was started, and failed on them."""
    c, loc = client
    wide = "名" * 86 + ".txt"  # 262 bytes
    writing = ".dirhive-" + "a" * 32 + ".part"  # the name of a file DirHive is still writing
    for what, body in [
        ("merge", {"paths": ["a.txt"], "name": wide}),
        ("merge", {"paths": ["a.txt"], "name": writing}),
        ("merge", {"paths": ["a.txt"], "name": "m.txt", "min_length": 4, "length_rest": wide}),
        ("split", {"path": "a.txt", "name": "名" * 86}),
        ("compare", {"a": ["a.txt"], "b": ["b.txt"], "name": "x\0y.txt"}),
        ("join", {"a": ["a.txt"], "b": ["b.txt"], "key": {"separator": ":", "fields": "1"}, "name": wide}),
        ("stats", {"paths": ["a.txt"], "save": writing}),
    ]:
        r = c.post(f"/api/locations/{loc}/text/{what}", json=body)
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_path", (what, body, r.text)
    # With each, every file has a name of its own and this one is not used.
    r = c.post(f"/api/locations/{loc}/text/merge", json={"paths": ["a.txt"], "name": writing, "each": True})
    assert r.status_code == 202, r.text


def test_split_refusals(client, db, settings, box):
    c, loc = client
    (box / "empty.txt").write_bytes(b"")
    job = _job(c, db, settings, loc, "split", path="empty.txt", by="lines", count=5)
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "empty_file"
    assert not (box / "empty (split)").exists()
    (box / "bin.txt").write_bytes(b"\x00\x01")
    job = _job(c, db, settings, loc, "split", path="bin.txt", by="lines", count=5)
    assert job["result"]["error"]["code"] == "binary_file"
    job = _job(c, db, settings, loc, "split", path="a.txt", by="bytes", count=1)
    assert job["state"] == "succeeded" and job["result"]["files"] == 6
    r = c.post(f"/api/locations/{loc}/text/split", json={"path": "a.txt", "by": "parts", "count": 20000})
    assert r.status_code == 400


# -- comparing -------------------------------------------------------------------------------


@pytest.mark.parametrize("big", [False, True])
def test_compare(client, db, settings, box, monkeypatch, big):
    c, loc = client
    if big:
        monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 5)
        monkeypatch.setattr(textmerge, "BUCKET_BYTES", 10)
    job = _job(c, db, settings, loc, "compare", a=["a.txt"], b=["b.txt"], name="only_a.txt")
    assert job["state"] == "succeeded", job
    assert (box / "only_a.txt").read_text() == "one\nthree\nTwo\n"  # "four" matches "  four " (trimmed)
    assert job["result"]["duplicates"] == 1 and job["result"]["lines_a"] == 6 and job["result"]["lines_b"] == 3
    job = _job(c, db, settings, loc, "compare", a=["a.txt"], b=["b.txt"], name="both.txt", mode="both",
               ignore_case=True)
    assert (box / "both.txt").read_text() == "two\nfour\n"
    job = _job(c, db, settings, loc, "compare", a=["a.txt"], b=["b.txt"], name="only_b.txt", mode="only_b",
               dedupe=False)
    assert (box / "only_b.txt").read_text() == "five\n"
    assert not list((settings.data_dir / "tmp").glob("compare-*"))


@pytest.mark.parametrize("what", ["compare", "append"])
def test_the_bigger_side_decides_whether_keys_go_to_disk(client, db, settings, box, monkeypatch, what):
    """The keys of the lines written are kept to find the repeats among them, so a small
    second side (or master file) does not make a large first one fit in memory."""
    c, loc = client
    settings = dataclasses.replace(settings, text_workers=1)  # the job does it all itself
    lines = [f"line {i % 700}" for i in range(1000)]
    (box / "many.txt").write_text("\n".join(lines) + "\n")
    (box / "few.txt").write_text("line 3\nline 5\n")
    monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 100)
    monkeypatch.setattr(textmerge, "BUCKET_BYTES", 300)
    monkeypatch.setattr(textmerge, "MAX_BUCKETS", 3)
    said, real = [], texttools._against

    def against(*args, **kwargs):
        said.append(kwargs["big"])
        return real(*args, **kwargs)

    again, split = [], textmerge.split_again

    def split_again(*args):
        again.append(args[0])
        return split(*args)

    monkeypatch.setattr(texttools, "_against", against)
    monkeypatch.setattr(textmerge, "split_again", split_again)
    want = [line for line in dict.fromkeys(lines) if line not in ("line 3", "line 5")]
    if what == "compare":
        job = _job(c, db, settings, loc, "compare", a=["many.txt"], b=["few.txt"], name="out.txt")
        assert job["state"] == "succeeded", job
        assert (box / "out.txt").read_text().split("\n") == [*want, ""]
        # Without removing repeats nothing of the first side is kept: it is only read.
        job = _job(c, db, settings, loc, "compare", a=["many.txt"], b=["few.txt"], name="all.txt", dedupe=False)
        assert job["state"] == "succeeded", job
        assert said == [True, False]
    else:
        job = _job(c, db, settings, loc, "append", target="few.txt", paths=["many.txt"])
        assert job["state"] == "succeeded", job
        assert (box / "few.txt").read_text().split("\n") == ["line 3", "line 5", *want, ""]
        assert said == [True]
    assert job["result"]["duplicates"] == (0 if what == "compare" else 298)  # two are in the master file
    # With three buckets at most they came out too big, and were split again.
    assert again and not list((settings.data_dir / "tmp").glob("*"))


@pytest.mark.parametrize("keep_last", [False, True])
@pytest.mark.parametrize("lines", [
    [f"line {i % 900}" for i in range(3000)],
    ["the same"] * 2500 + ["another"],  # nothing splits these: one key
    [f"{i % 40}|{i}" for i in range(2000)],
], ids=["many keys", "one key", "by a column"])
def test_buckets_that_came_out_too_big_are_split_again(tmp_path, monkeypatch, lines, keep_last):
    """Past MAX_BUCKETS times BUCKET_BYTES of input the buckets grow with it, and so would
    what is kept in memory of each."""
    monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 100)
    monkeypatch.setattr(textmerge, "BUCKET_BYTES", 200)
    monkeypatch.setattr(textmerge, "MAX_BUCKETS", 2)
    seen = []
    split = textmerge.split_again
    monkeypatch.setattr(textmerge, "split_again", lambda *args: seen.append(args[0]) or split(*args))
    key_of = textmerge.key_function({"dedupe_key": {"separator": "|", "fields": "1"}} if "|" in lines[0] else {})
    marked = [(i % 500 == 0, line) for i, line in enumerate(lines)]  # some are headers: never repeats
    total = sum(len(line) + 1 for line in lines)
    work = tmp_path / "work"
    got = list(textmerge.dedupe(iter(marked), textmerge.Stats(), key_of, total, str(work), keep_last))
    stats = textmerge.Stats()
    monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 10 ** 9)
    assert got == list(textmerge.dedupe(iter(marked), stats, key_of, total, str(tmp_path / "none"), keep_last))
    assert len(got) < len(lines) and stats.duplicates == len(lines) - len(got)
    assert seen and sorted(p.name for p in work.iterdir()) == ["out-0", "out-1"]


# -- counting --------------------------------------------------------------------------------


@pytest.mark.parametrize("big", [False, True])
def test_stats(client, db, settings, box, monkeypatch, big):
    c, loc = client
    if big:
        monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 5)
        monkeypatch.setattr(textmerge, "BUCKET_BYTES", 10)
    (box / "s.txt").write_text("x\ny\nx\n\nz\nx\ny\nlonger line\n")
    job = _job(c, db, settings, loc, "stats", paths=["s.txt"], top=2)
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert (r["lines"], r["empty"], r["distinct"], r["repeated"], r["longest"]) == (8, 1, 5, 3, 11)
    assert r["top"] == [["x", 3], ["y", 2]]
    assert r["average"] == round(sum(len(x) for x in ["x", "y", "x", "", "z", "x", "y", "longer line"]) / 8, 1)
    assert not (box / "s.txt").with_suffix(".stats").exists()
