# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Merging text files and removing repeated lines."""

import codecs

import pytest
from fastapi.testclient import TestClient

from dirhive import textmerge
from dirhive.api import create_app
from dirhive.jobs import Worker
from dirhive.textmerge import detect_encoding

from conftest import PASSWORD, add_user


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "box"
    (root / "lists" / "more").mkdir(parents=True)
    (root / "lists" / "a.txt").write_bytes(b"apple\nbanana\r\napple\n\ncherry")
    (root / "lists" / "b.txt").write_bytes("Banana\n  cherry  \n香蕉\n".encode("gb18030"))
    (root / "lists" / "more" / "c.TXT").write_bytes(codecs.BOM_UTF16_LE + "date\napple\n".encode("utf-16-le"))
    (root / "lists" / "more" / "skip.csv").write_bytes(b"not,taken\n")
    (root / "lists" / "image.txt").write_bytes(b"\x89PNG\x00\x00binary")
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


def _merge(c, db, settings, loc, **body):
    r = c.post(f"/api/locations/{loc}/text/merge", json=body)
    assert r.status_code == 202, r.text
    Worker(db, settings).run_until_idle()
    return c.get(f"/api/jobs/{r.json()['id']}").json()


def test_detect_encoding():
    assert detect_encoding(b"plain") == "utf-8"
    assert detect_encoding("中文".encode()) == "utf-8"
    assert detect_encoding("中文".encode()[:-1]) == "utf-8"  # cut in the middle of a character
    assert detect_encoding("中文".encode("gb18030")) == "gb18030"
    assert detect_encoding(codecs.BOM_UTF8 + b"x") == "utf-8-sig"
    assert detect_encoding(codecs.BOM_UTF16_BE + "x".encode("utf-16-be")) == "utf-16"
    assert detect_encoding(b"\x00\x01\x02") is None


def test_merge_a_folder_removing_repeats(client, db, settings, box):
    c, loc = client
    job = _merge(c, db, settings, loc, paths=["lists"], name="all.txt")
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["path"] == "all.txt"  # next to the folder
    # a.txt, b.txt, then more/c.TXT (sorted by path); the binary file is skipped, the csv not taken.
    assert (box / "all.txt").read_text("utf-8") == (
        "apple\nbanana\n\ncherry\nBanana\n  cherry  \n香蕉\ndate\n")
    assert r["files"] == 3 and r["lines_in"] == 10 and r["lines_out"] == 8 and r["duplicates"] == 2
    assert r["skipped"] == [["lists/image.txt", "binary"]]
    assert r["encodings"] == {"utf-8": 1, "gb18030": 1, "utf-16": 1}
    entry = c.get(f"/api/locations/{loc}/entry", params={"path": "all.txt"}).json()
    assert entry["size"] == r["bytes_out"]


def test_merge_options(client, db, settings, box):
    c, loc = client
    job = _merge(c, db, settings, loc, paths=["lists/a.txt", "lists/b.txt"], name="x.txt", dest="",
                 ignore_case=True, trim=True, drop_empty=True, newline="crlf")
    assert job["state"] == "succeeded", job
    assert (box / "x.txt").read_bytes() == "apple\r\nbanana\r\ncherry\r\n香蕉\r\n".encode()
    assert job["result"]["empty"] == 1 and job["result"]["duplicates"] == 3
    # Without dedupe, with headers, not below subfolders: everything, and a name that is free.
    job = _merge(c, db, settings, loc, paths=["lists"], name="x.txt", dest="", dedupe=False, headers=True,
                 recursive=False)
    assert job["result"]["path"] == "x (2).txt"
    text = (box / "x (2).txt").read_text()
    assert text.startswith("==> lists/a.txt <==\napple\nbanana\napple\n\ncherry\n==> lists/b.txt <==\n")
    assert "date" not in text and job["result"]["lines_out"] == 8


def test_one_file_deduplicated_into_a_new_one(client, db, settings, box):
    c, loc = client
    job = _merge(c, db, settings, loc, paths=["lists/a.txt"], name="a.txt")
    assert job["state"] == "succeeded" and job["result"]["path"] == "lists/a (2).txt"
    assert (box / "lists" / "a.txt").read_bytes() == b"apple\nbanana\r\napple\n\ncherry"  # untouched
    assert (box / "lists" / "a (2).txt").read_text() == "apple\nbanana\n\ncherry\n"


def test_large_inputs_go_through_buckets(client, db, settings, box, monkeypatch):
    c, loc = client
    monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 100)
    monkeypatch.setattr(textmerge, "BUCKET_BYTES", 2000)
    lines = [f"line {i % 700}" for i in range(5000)]
    (box / "big.txt").write_text("\n".join(lines) + "\n")
    (box / "big2.txt").write_text("\n".join(reversed(lines)) + "\nextra\n")
    job = _merge(c, db, settings, loc, paths=["big.txt", "big2.txt"], name="out.txt", headers=True)
    assert job["state"] == "succeeded", job
    expected = ["==> big.txt <=="] + [f"line {i}" for i in range(700)] + ["==> big2.txt <==", "extra"]
    assert (box / "out.txt").read_text().splitlines() == expected
    assert job["result"]["duplicates"] == 10000 - 700
    assert not list((settings.data_dir / "tmp").glob("merge-*"))


def test_merge_refusals(client, db, settings, box):
    c, loc = client
    job = _merge(c, db, settings, loc, paths=["lists/more"], name="x.txt", extensions=["md"])
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "no_text_files"
    bad = c.post(f"/api/locations/{loc}/text/merge", json={"paths": ["lists"], "name": "a/b.txt"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_name"
    job = _merge(c, db, settings, loc, paths=["lists/more"], name="all.txt", extensions=["*"])
    assert job["state"] == "succeeded" and job["result"]["files"] == 2
