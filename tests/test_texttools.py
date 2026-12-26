# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Tidying lines when merging; splitting, comparing and counting text files."""

import codecs
import dataclasses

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


def test_merge_bad_steps_are_refused(client):
    c, loc = client
    for extra in [{"replace": [{"find": "(", "regex": True}]}, {"filter": {"words": ["["], "regex": True}},
                  {"column": {"separator": ":", "fields": "x"}}, {"min_length": 5, "max_length": 2},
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
    assert [d.count(b"\n") for _, d in parts] == [4, 4, 2]
    job = _job(c, db, settings, loc, "split", path="ten.txt", by="bytes", count=13)
    parts = _parts(box / job["result"]["path"])
    assert [d.count(b"\n") for _, d in parts] == [3, 3, 3, 1]
    # UTF-16 comes out as UTF-8.
    job = _job(c, db, settings, loc, "split", path="u16.txt", by="lines", count=2)
    assert job["result"]["encoding"] == "utf-16"
    assert [d for _, d in _parts(box / "u16 (split)")] == [b"x1\ny2\n", b"z3\n"]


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
