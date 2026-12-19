# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Repeats found by some columns, keeping the last copy, and tidying many files one by one."""

import os

import pytest

from dirhive import textmerge
from dirhive.textmerge import Stats, dedupe, key_function

import test_texttools
from test_texttools import _job

box = test_texttools.box  # the same fixtures
client = test_texttools.client


def _deduped(lines, **params):
    stats = Stats()
    out = [line for _, line in dedupe(((False, x) for x in lines), stats, key_function(params), 0, "",
                                      params.get("keep") == "last")]
    return out, stats.duplicates


def test_key_columns_keep_the_whole_line():
    lines = ["a@x.com:pw1:111", "b@x.com:pw2:222", "A@x.com :pw3:333", "a@x.com:pw4", "nocolon", "nocolon"]
    out, dups = _deduped(lines, dedupe_key={"separator": ":", "fields": "1"})
    # A line without the separator is its own first column (as cut -f1 has it).
    assert out == ["a@x.com:pw1:111", "b@x.com:pw2:222", "A@x.com :pw3:333", "nocolon"]
    assert dups == 2
    out, _ = _deduped(lines, dedupe_key={"separator": ":", "fields": "1"}, ignore_case=True)
    assert out == ["a@x.com:pw1:111", "b@x.com:pw2:222", "nocolon"]
    out, _ = _deduped(lines, dedupe_key={"separator": ":", "fields": "1"}, ignore_case=True, keep="last")
    assert out == ["b@x.com:pw2:222", "a@x.com:pw4", "nocolon"]
    # Lines without the key column at all are never repeats.
    out, dups = _deduped(["a:b", "a:b", "a:b:c", "x:y:c"], dedupe_key={"separator": ":", "fields": "3"})
    assert out == ["a:b", "a:b", "a:b:c"] and dups == 1
    out, _ = _deduped(["1:a:x", "2:a:x", "3:a:y"], dedupe_key={"separator": ":", "fields": "2-3"})
    assert out == ["1:a:x", "3:a:y"]
    out, _ = _deduped(["x", "y", "x", "z", "y"], keep="last")
    assert out == ["x", "z", "y"]


@pytest.mark.parametrize("big", [False, True])
def test_merge_by_key_keeping_the_last(client, db, settings, box, monkeypatch, big):
    c, loc = client
    if big:
        monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 100)
        monkeypatch.setattr(textmerge, "BUCKET_BYTES", 300)
    rows = [f"user{i % 40}@d.com----pw{i}" for i in range(200)]
    (box / "rows.txt").write_text("\n".join(rows) + "\n")
    job = _job(c, db, settings, loc, "merge", paths=["rows.txt"], name="last.txt", keep="last",
               dedupe_key={"separator": "----", "fields": "1"})
    assert job["state"] == "succeeded", job
    assert job["result"]["duplicates"] == 160
    assert (box / "last.txt").read_text().splitlines() == rows[160:]
    job = _job(c, db, settings, loc, "merge", paths=["rows.txt"], name="first.txt",
               dedupe_key={"separator": "----", "fields": "1"})
    assert (box / "first.txt").read_text().splitlines() == rows[:40]
    assert not list((settings.data_dir / "tmp").glob("merge-*"))


def test_each_file_into_new_files(client, db, settings, box):
    c, loc = client
    (box / "lists").mkdir()
    (box / "lists" / "one.txt").write_text("a\nb\na\n")
    (box / "lists" / "two.txt").write_bytes("中\n中\n文\n".encode("gb18030"))
    (box / "lists" / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n\0\0\0")
    job = _job(c, db, settings, loc, "merge", paths=["lists/one.txt", "lists/two.txt", "lists/pic.png"],
               name="unused.txt", each=True, name_suffix=" (去重)")
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["each"] and r["files"] == 2 and r["duplicates"] == 2 and r["skipped_count"] == 1
    assert r["outputs"][0] == ["lists/one.txt", "lists/one (去重).txt", 3, 2]
    assert (box / "lists" / "one (去重).txt").read_text() == "a\nb\n"
    assert (box / "lists" / "two (去重).txt").read_text(encoding="utf-8") == "中\n文\n"
    assert (box / "lists" / "one.txt").read_text() == "a\nb\na\n"  # left as it was
    assert not (box / "unused.txt").exists()
    # Again: taken names get a number.
    job = _job(c, db, settings, loc, "merge", paths=["lists/one.txt"], name="x.txt", each=True, name_suffix=" (去重)")
    assert job["result"]["outputs"][0][1] == "lists/one (去重) (2).txt"


def test_each_file_in_place_goes_through_the_trash(client, db, settings, box):
    c, loc = client
    (box / "in").mkdir()
    (box / "in" / "sub").mkdir()
    (box / "in" / "a.txt").write_text("x\n x \ny\n\nx\n")
    (box / "in" / "sub" / "b.txt").write_text("k:1\nk:2\nj:3\n")
    (box / "in" / "skip.md").write_text("not chosen\nnot chosen\n")
    c.post(f"/api/locations/{loc}/index")
    from dirhive.jobs import Worker
    Worker(db, settings).run_until_idle()
    job = _job(c, db, settings, loc, "merge", paths=["in"], name="x.txt", each=True, each_mode="replace",
               trim=True, drop_empty=True, dedupe_key={"separator": ":", "fields": "1"})
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["files"] == 2 and r["trashed"] == 2 and r["replace"]
    assert (box / "in" / "a.txt").read_text() == "x\ny\n"
    assert (box / "in" / "sub" / "b.txt").read_text() == "k:1\nj:3\n"
    assert (box / "in" / "skip.md").read_text() == "not chosen\nnot chosen\n"
    trash = c.get(f"/api/locations/{loc}/trash").json()["items"]
    assert sorted(i["original_path"] for i in trash) == ["in/a.txt", "in/sub/b.txt"]
    assert not [n for n in os.listdir(box / "in") if n.startswith(".dirhive")]


def test_each_refusals(client, db, settings, box):
    c, loc = client
    for bad in ({"keep": "middle"}, {"each_mode": "both"}, {"name_suffix": "a/b"},
                {"dedupe_key": {"separator": ":", "fields": "x"}}):
        r = c.post(f"/api/locations/{loc}/text/merge", json={"paths": ["a.txt"], "name": "o.txt", **bad})
        assert r.status_code in (400, 422), (bad, r.text)
    (box / "bin.dat").write_bytes(b"\0\1\2")
    job = _job(c, db, settings, loc, "merge", paths=["bin.dat"], name="o.txt", each=True)
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "no_text_files"
