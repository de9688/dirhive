# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Large merges with helper processes write the same file as one process does."""

import codecs
import dataclasses
import random

import pytest
from fastapi.testclient import TestClient

from dirhive import textmerge, textparallel
from dirhive.api import create_app
from dirhive.jobs import Worker

from conftest import PASSWORD, add_user


def _lines(rng: random.Random, n: int) -> list[str]:
    words = ["apple", "Apple", " apple ", "banana", "香蕉", "cherry", "", "a@b.com", "x@y.org", "12", "3.5",
             "-7", "10", "a|b|c", "a|B|c", "q|b|z", "1|2", "date 2026-12-19", "http://x.com/a", "zz"]
    out = []
    for _ in range(n):
        w = rng.choice(words)
        if rng.random() < 0.3:
            w = f"{w}{rng.randrange(50)}"
        if rng.random() < 0.1:
            w = f"{rng.randrange(40)}|{w}|{rng.randrange(5)}"
        out.append(w)
    return out


@pytest.fixture
def box(tmp_path):
    rng = random.Random(7)
    root = tmp_path / "box"
    (root / "d" / "sub").mkdir(parents=True)
    (root / "d" / "u8.txt").write_bytes("\n".join(_lines(rng, 900)).encode() + b"\n")
    (root / "d" / "crlf.txt").write_bytes("\r\n".join(_lines(rng, 700)).encode() + b"\r\n")
    (root / "d" / "cr.txt").write_bytes("\r".join(_lines(rng, 300)).encode())  # no line end at the end
    (root / "d" / "gb.txt").write_bytes(("\n".join(_lines(rng, 600)) + "\n").encode("gb18030"))
    (root / "d" / "sub" / "le.txt").write_bytes(codecs.BOM_UTF16_LE
                                                + "\r\n".join(_lines(rng, 500)).encode("utf-16-le"))
    (root / "d" / "sub" / "be.txt").write_bytes(codecs.BOM_UTF16_BE
                                                + ("\n".join(_lines(rng, 500)) + "\n").encode("utf-16-be"))
    (root / "d" / "sub" / "sig.txt").write_bytes(codecs.BOM_UTF8 + "\n".join(_lines(rng, 400)).encode())
    (root / "d" / "sub" / "empty.txt").write_bytes(b"")
    (root / "d" / "sub" / "nl.txt").write_bytes(b"\n")
    (root / "d" / "sub" / "img.txt").write_bytes(b"\x89PNG\x00\x00\x00binary")
    (root / "d" / "sub" / "long.txt").write_bytes(b"x" * 5000 + b"\napple\n" + b"y" * 3000)
    for i in range(30):  # many small files, sharing pieces
        (root / "d" / "sub" / f"s{i:02}.txt").write_bytes("\n".join(_lines(rng, 5)).encode() + b"\n")
    return root


@pytest.fixture
def client(db, settings, box, monkeypatch):
    monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 100)
    monkeypatch.setattr(textmerge, "BUCKET_BYTES", 700)
    app = create_app(settings, db)
    add_user(db, "admin", admin=True)
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        loc = c.post("/api/locations", json={"name": "box", "root": str(box)}).json()["id"]
        c.post(f"/api/locations/{loc}/index")
        Worker(db, settings).run_until_idle()
        yield c, loc


def _run(c, db, settings, loc, workers: int, body: dict) -> dict:
    r = c.post(f"/api/locations/{loc}/text/merge", json=body)
    assert r.status_code == 202, r.text
    Worker(db, dataclasses.replace(settings, text_workers=workers)).run_until_idle()
    job = c.get(f"/api/jobs/{r.json()['id']}").json()
    assert job["state"] == "succeeded", job
    return job["result"]


CASES = [
    {},
    {"keep": "last"},
    {"dedupe": False},
    {"dedupe": False, "headers": True},
    {"headers": True, "keep": "last"},
    {"trim": True, "drop_empty": True, "ignore_case": True, "newline": "crlf", "prefix": "<", "suffix": ">"},
    {"column": {"separator": "|", "fields": "2-3"}, "case": "upper"},
    {"replace": [{"find": "a(p+)", "to": "A\\1", "regex": True}], "filter": {"mode": "drop", "words": ["zz"]}},
    {"min_length": 3, "max_length": 12, "filter": {"mode": "keep", "words": ["[a-z]"], "regex": True}},
    {"dedupe_key": {"separator": "|", "fields": "2"}, "keep": "last"},
    {"check": {"format": "email", "keep": "invalid"}},
    {"structure": {"separator": "|", "columns": 3, "mode": "keep"}},
    {"sort": "asc"},
    {"sort": "desc", "ignore_case": True},
    {"sort": "asc", "sort_numeric": True, "dedupe": False},
    {"sort": "desc", "sort_numeric": True, "dedupe": False, "prefix": "-"},
]


@pytest.mark.parametrize("extra", CASES, ids=[str(i) for i in range(len(CASES))])
def test_same_file_with_helpers(client, db, settings, box, extra):
    c, loc = client
    body = {"paths": ["d"], "dest": "", "name": "out.txt", **extra}
    one = _run(c, db, settings, loc, 1, body)
    many = _run(c, db, settings, loc, 3, body)
    assert (box / one["path"]).read_bytes() == (box / many["path"]).read_bytes()
    assert one["path"] != many["path"]
    for r in (one, many):
        r.pop("path")
    assert one == many
    assert one["lines_in"] > 4000
    assert not list((settings.data_dir / "tmp").glob("merge-*"))


def test_shuffle_with_helpers(client, db, settings, box):
    c, loc = client
    body = {"paths": ["d"], "dest": "", "name": "out.txt", "sort": "shuffle"}
    one = _run(c, db, settings, loc, 1, body)
    many = _run(c, db, settings, loc, 3, body)
    a = (box / one["path"]).read_text().split("\n")
    b = (box / many["path"]).read_text().split("\n")
    assert sorted(a) == sorted(b) and a != b
    assert one["lines_out"] == many["lines_out"] and one["duplicates"] == many["duplicates"]


def test_each_file_with_helpers(client, db, settings, box):
    c, loc = client
    body = {"paths": ["d/u8.txt", "d/sub/le.txt"], "each": True, "name": "x.txt", "trim": True}
    one = _run(c, db, settings, loc, 1, {**body, "name_suffix": " one"})
    many = _run(c, db, settings, loc, 3, {**body, "name_suffix": " many"})
    for (_src, a, *_), (_src2, b, *_) in zip(one["outputs"], many["outputs"], strict=True):
        assert (box / a).read_bytes() == (box / b).read_bytes()
    assert one["lines_out"] == many["lines_out"] and one["duplicates"] == many["duplicates"]


def test_pieces_end_after_a_line_end(tmp_path):
    path = tmp_path / "f"
    data = b"".join(f"{'x' * (i % 37)}\n".encode() for i in range(2000))
    path.write_bytes(data)
    with open(path, "rb") as f:
        cuts = textparallel._cuts(f.fileno(), len(data), 300, b"\n")
    assert sum(n for _, n in cuts) == len(data)
    assert all(data[o + n - 1:o + n] == b"\n" for o, n in cuts)
    text = "ab\n中\n" * 500
    path.write_bytes(codecs.BOM_UTF16_LE + text.encode("utf-16-le"))
    raw = path.read_bytes()
    with open(path, "rb") as f:
        cuts = textparallel._cuts(f.fileno(), len(raw), 101, b"\n\x00")
    assert "".join(raw[o:o + n].decode("utf-16-le") for o, n in cuts) == "\ufeff" + text
    assert all(o % 2 == 0 for o, _ in cuts)


def test_workers_setting(settings):
    assert textparallel.workers_for(dataclasses.replace(settings, text_workers=5)) == 5
    assert textparallel.workers_for(settings) >= 1
