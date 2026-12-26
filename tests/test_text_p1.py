# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Comparing by columns, joining two files, adding to a master file, counting by column."""

import pytest

from dirhive import textmerge

import test_texttools
from test_texttools import _job

box = test_texttools.box  # the same fixtures
client = test_texttools.client
KEY = {"separator": ":", "fields": "1"}


def _small(monkeypatch, big):
    if big:
        monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 60)
        monkeypatch.setattr(textmerge, "BUCKET_BYTES", 200)


@pytest.mark.parametrize("big", [False, True])
def test_compare_by_a_column(client, db, settings, box, monkeypatch, big):
    c, loc = client
    _small(monkeypatch, big)
    (box / "all.txt").write_text("a@x.com:1\nb@x.com:2\nc@x.com:3\nb@x.com:9\nnocolon\n")
    (box / "used.txt").write_text("b@x.com\nnocolon:zzz\n")
    job = _job(c, db, settings, loc, "compare", a=["all.txt"], b=["used.txt"], name="left.txt", key=KEY)
    assert job["state"] == "succeeded", job
    assert (box / "left.txt").read_text().splitlines() == ["a@x.com:1", "c@x.com:3"]
    job = _job(c, db, settings, loc, "compare", a=["all.txt"], b=["used.txt"], name="in.txt", key=KEY,
               mode="both", dedupe=False)
    assert (box / "in.txt").read_text().splitlines() == ["b@x.com:2", "b@x.com:9", "nocolon"]
    job = _job(c, db, settings, loc, "compare", a=["all.txt"], b=["used.txt"], name="in1.txt", key=KEY,
               mode="both")
    assert (box / "in1.txt").read_text().splitlines() == ["b@x.com:2", "nocolon"]
    assert job["result"]["duplicates"] == 1


@pytest.mark.parametrize("big", [False, True])
def test_join_two_files(client, db, settings, box, monkeypatch, big):
    c, loc = client
    _small(monkeypatch, big)
    (box / "users.txt").write_text("a@x.com:alice\nb@x.com:bob\nc@x.com:carol\nA@X.com:again\n")
    (box / "phones.txt").write_text("b@x.com----555----cn\na@x.com----111----us\na@x.com----999----jp\n")
    other = {"separator": "----", "fields": "1"}
    job = _job(c, db, settings, loc, "join", a=["users.txt"], b=["phones.txt"], key=KEY, key_b=other,
               name="joined.txt")
    assert job["state"] == "succeeded", job
    assert (box / "joined.txt").read_text().splitlines() == [
        "a@x.com:alice:111----us", "b@x.com:bob:555----cn", "c@x.com:carol", "A@X.com:again"]
    assert job["result"]["matched"] == 2 and job["result"]["unmatched"] == 2
    job = _job(c, db, settings, loc, "join", a=["users.txt"], b=["phones.txt"], key=KEY, key_b=other,
               name="whole.txt", take="line", unmatched="drop", ignore_case=True)
    assert (box / "whole.txt").read_text().splitlines() == [
        "a@x.com:alice:a@x.com----111----us", "b@x.com:bob:b@x.com----555----cn",
        "A@X.com:again:a@x.com----111----us"]


@pytest.mark.parametrize("big", [False, True])
def test_append_to_a_master_file(client, db, settings, box, monkeypatch, big):
    c, loc = client
    _small(monkeypatch, big)
    (box / "master.txt").write_bytes(b"old1\r\nold2")
    (box / "new1.txt").write_text("old1\nnew-a\nnew-b\n")
    (box / "new2.txt").write_text("new-a\nnew-c\nold2\n")
    job = _job(c, db, settings, loc, "append", paths=["new1.txt", "new2.txt", "master.txt"], target="master.txt")
    assert job["state"] == "succeeded", job
    assert (box / "master.txt").read_bytes() == b"old1\r\nold2\r\nnew-a\r\nnew-b\r\nnew-c\r\n"
    r = job["result"]
    assert (r["added"], r["already"], r["duplicates"], r["files"]) == (3, 2, 1, 2)
    # Nothing new: the file is left alone.
    before = (box / "master.txt").stat().st_mtime_ns
    job = _job(c, db, settings, loc, "append", paths=["new1.txt"], target="master.txt")
    assert job["result"]["added"] == 0 and (box / "master.txt").stat().st_mtime_ns == before
    # By a column; a GB18030 master stays GB18030, and what is added is in it too.
    (box / "db.txt").write_bytes("张三@x.com:1\nb@x.com:2\n".encode("gb18030"))
    (box / "more.txt").write_text("张三@x.com:changed\n李四@x.com:3\n")
    job = _job(c, db, settings, loc, "append", paths=["more.txt"], target="db.txt", key=KEY)
    assert job["result"]["rewritten"] is False and job["result"]["encoding"] == "gb18030"
    assert (box / "db.txt").read_bytes() == "张三@x.com:1\nb@x.com:2\n李四@x.com:3\n".encode("gb18030")


@pytest.mark.parametrize("big", [False, True])
def test_count_by_column_and_domain(client, db, settings, box, monkeypatch, big):
    c, loc = client
    _small(monkeypatch, big)
    (box / "mails.txt").write_text("a@qq.com:1\nb@QQ.com:2\nc@gmail.com:3\nd@qq.com:4\nnothing\nc@gmail.com:5\n")
    job = _job(c, db, settings, loc, "stats", paths=["mails.txt"], group="domain", save="domains.txt")
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["top"] == [["qq.com", 3], ["gmail.com", 2]] and r["no_value"] == 1 and r["distinct"] == 2
    assert (box / "domains.txt").read_text().splitlines() == ["qq.com\t3", "gmail.com\t2"]
    job = _job(c, db, settings, loc, "stats", paths=["mails.txt"], group="column", column=KEY, top=1)
    r = job["result"]
    # "nothing" has no separator: it is its own first column.
    assert r["top"] == [["c@gmail.com", 2]] and r["distinct"] == 5 and r["saved"] is None
    # Whole lines, saved: every line and its count, the most common first.
    (box / "words.txt").write_text("x\ny\nx\nz\nx\ny\n")
    job = _job(c, db, settings, loc, "stats", paths=["words.txt"], save="counts.txt")
    assert job["result"]["top"] == [["x", 3], ["y", 2]]
    assert (box / "counts.txt").read_text().splitlines() == ["x\t3", "y\t2", "z\t1"]


def test_many_counts_are_sorted(tmp_path):
    from dirhive.texttools import _CountTable

    table = _CountTable(str(tmp_path))
    for n in (1, 70, 2, 63, 64, 1000, 5):
        table.add(f"v{n}", n)
    assert [n for _, n in table.rows()] == [1000, 70, 64, 63, 5, 2, 1]


def test_refusals(client, db, settings, box):
    c, loc = client
    r = c.post(f"/api/locations/{loc}/text/join", json={"a": ["a.txt"], "b": ["b.txt"], "name": "x.txt"})
    assert r.status_code == 422
    r = c.post(f"/api/locations/{loc}/text/join", json={"a": ["a.txt"], "b": ["b.txt"], "name": "x.txt",
                                                        "key": {"separator": ":", "fields": "0"}})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_steps"
    r = c.post(f"/api/locations/{loc}/text/stats", json={"paths": ["a.txt"], "group": "column"})
    assert r.status_code == 400
    job = _job(c, db, settings, loc, "append", paths=["a.txt"], target="nope.txt")
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "not_found"
    job = _job(c, db, settings, loc, "append", paths=["a.txt"], target="a.txt")
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "no_text_files"
