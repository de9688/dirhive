# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Finding the structure of lines (separator, columns, types) and keeping or removing them."""

import pytest

from dirhive.textmerge import structure_check
from dirhive.texttools import guess_type

import test_texttools
from test_texttools import _job

box = test_texttools.box  # the same fixtures
client = test_texttools.client

ROWS = ["https://a.com/login|alice|pw1", "www.b.cn|bob|p:w2", "android://x@com.app/|carol|pw3",
        "10.0.0.1:8080|dave|pw4", "junk line", "e.com|only-two", "f.com|u|p|extra"]


def test_guess_types():
    assert guess_type(["a@x.com", "b@y.cn"]) == "email"
    assert guess_type(["https://a.com", "http://b.cn/x"]) == "url"
    assert guess_type(["www.a.com", "android://x/", "10.0.0.1:80"]) == "address"
    assert guess_type(["13800138000", "13900139000"]) == "mobile_cn"
    assert guess_type(["12", "7"]) == "integer"
    assert guess_type(["alice", "bob"]) == "text"
    assert guess_type(["", " "]) == "text"


def test_structure_check():
    keep = structure_check({"separator": "|", "columns": 3})
    assert [r for r in ROWS if keep(r)] == ROWS[:4]
    typed = structure_check({"separator": "|", "columns": 3, "types": ["url", None, "text"]})
    assert [r for r in ROWS if typed(r)] == ROWS[:1]
    drop = structure_check({"separator": "|", "columns": 3, "mode": "drop"})
    assert [r for r in ROWS if drop(r)] == ROWS[4:]


def test_detect(client, box):
    c, loc = client
    (box / "acc.txt").write_text("\n".join(ROWS[:4] * 5 + ROWS[4:]) + "\n\n")
    r = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["acc.txt"]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["found"], d["separator"], d["columns"], d["matching"], d["lines"]) == (True, "|", 3, 20, 23)
    assert d["types"] == ["address", "text", "text"]
    assert d["samples"][0] == ["https://a.com/login", "alice", "pw1"]
    # Only the separator asked for; one most lines do not have is not found.
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["acc.txt"], "separator": ","}).json()
    assert d["found"] is False
    (box / "mail.txt").write_text("a@x.com----pw1\nb@y.cn----pw2\nc@z.com----p----w3\n")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["mail.txt"]}).json()
    assert (d["found"], d["separator"], d["columns"], d["types"][0]) == (True, "----", 2, "email")
    (box / "prose.txt").write_text("just some words\nmore words here today\none\n")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["prose.txt"]}).json()
    assert d["found"] is False
    # Words of sentences split alike are not taken for columns, unless the separator is chosen.
    (box / "words.txt").write_text("just some words\nmore words here\none\n")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["words.txt"]}).json()
    assert (d["found"], d["unsure"], d["separator"]) == (False, True, " ")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["words.txt"], "separator": " "}).json()
    assert d["found"] is True
    (box / "plain.txt").write_text("".join(f"name{i}|city{i}|job{i}\n" for i in range(9)) + "x\n")
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["plain.txt"]}).json()
    assert (d["found"], d["separator"], d["columns"]) == (True, "|", 3)
    r = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["gbk.txt", "a.txt"], "extensions": ["md"]})
    assert r.status_code == 200
    (box / "sub").mkdir()
    (box / "sub" / "x.bin").write_bytes(b"\0\1")
    r = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["sub"]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "no_text_files"


@pytest.mark.parametrize("mode, expected", [
    ("keep", ["alice|pw1", "bob|p:w2", "carol|pw3", "dave|pw4"]),
    ("drop", ["junk line", "e.com|only-two", "f.com|u|p|extra"]),
])
def test_merge_by_structure(client, db, settings, box, mode, expected):
    c, loc = client
    (box / "acc.txt").write_text("\n".join(ROWS) + "\n")
    body = {"paths": ["acc.txt"], "name": f"{mode}.txt", "structure": {"separator": "|", "columns": 3, "mode": mode}}
    if mode == "keep":
        body["column"] = {"separator": "|", "fields": "2,3"}
    job = _job(c, db, settings, loc, "merge", **body)
    assert job["state"] == "succeeded", job
    assert (box / f"{mode}.txt").read_text().splitlines() == expected
    assert job["result"]["structure"] == (3 if mode == "keep" else 4)


def test_structure_refusals(client):
    c, loc = client
    for bad in ({"separator": "|", "columns": 1}, {"separator": "", "columns": 3},
                {"separator": "|", "columns": 2, "types": ["zip"]}):
        r = c.post(f"/api/locations/{loc}/text/merge", json={"paths": ["a.txt"], "name": "x.txt", "structure": bad})
        assert r.status_code == 422, bad


def test_a_file_for_each_length_of_a_column(client, db, settings, box):
    c, loc = client
    rows = ["a.com|u1|12345678", "b.com|u2|123456789", "junk", "c.com|u3|87654321", "d.com|u4|1", "e.com|u5|12345678"]
    (box / "p.txt").write_text("\n".join(rows) + "\n")
    body = {"paths": ["p.txt"], "name": "pw.txt", "structure": {"separator": "|", "columns": 3}, "by_length": True,
            "column": {"separator": "|", "fields": "3"}, "min_length": 8, "max_length": 9, "dedupe": True}
    r = _job(c, db, settings, loc, "merge", **body)["result"]
    assert r["lengths"] == [[8, "pw-8.txt", 2], [9, "pw-9.txt", 1], [None, "pw-other.txt", 1]]
    assert (box / "pw-8.txt").read_text() == "12345678\n87654321\n"
    assert (r["structure"], r["duplicates"]) == (1, 1)
