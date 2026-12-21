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



def test_lines_of_another_length_to_a_second_file(client, db, settings, box):
    c, loc = client
    (box / "n.txt").write_text("12345678\n123456789\n1234\n123456789\n87654321\n1234567890\n")
    job = _merge(c, db, settings, loc, paths=["n.txt"], name="eight.txt", min_length=8, max_length=8,
                 length_rest="other.txt")
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert (box / "eight.txt").read_text() == "12345678\n87654321\n"
    # Repeats are removed among them too, in the order read.
    assert (box / "other.txt").read_text() == "123456789\n1234\n1234567890\n"
    assert r["by_length"] == 4 and r["lines_out"] == 2
    assert r["rest_path"] == "other.txt" and r["rest_lines"] == 3 and r["rest_duplicates"] == 1
    assert c.get(f"/api/locations/{loc}/entry", params={"path": "other.txt"}).status_code == 200
    # Only longer than 8: the short ones stay in the first file.
    job = _merge(c, db, settings, loc, paths=["n.txt"], name="short.txt", max_length=8, length_rest="other.txt",
                 sort="asc")
    assert (box / "short.txt").read_text() == "1234\n12345678\n87654321\n"
    assert job["result"]["rest_path"] not in ("other.txt", "short.txt")  # a taken name gets a number
    assert (box / job["result"]["rest_path"]).read_text() == "123456789\n1234567890\n"


def test_lines_of_another_length_need_a_length(client, db, settings, box):
    c, loc = client
    for body in ({"length_rest": "x.txt"},
                 {"length_rest": "x.txt", "max_length": 8, "each": True},
                 {"length_rest": "../x.txt", "max_length": 8}):
        r = c.post(f"/api/locations/{loc}/text/merge", json={"paths": ["lists"], "name": "y.txt", **body})
        assert r.status_code == 400, (body, r.text)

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


def test_originals_to_the_trash_afterwards(client, db, settings, box):
    c, loc = client
    job = _merge(c, db, settings, loc, paths=["lists"], name="all.txt", trash_sources=True)
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert (r["files"], r["trashed"], r["trash_left"]) == (3, 3, 1)
    assert (box / "all.txt").read_text("utf-8").startswith("apple\nbanana\n")
    left = sorted(p.name for p in (box / "lists").rglob("*") if p.is_file())
    assert left == ["image.txt", "skip.csv"]  # the unreadable one and the one not taken
    items = c.get(f"/api/locations/{loc}/trash").json()["items"]
    assert sorted(i["original_path"] for i in items) == ["lists/a.txt", "lists/b.txt", "lists/more/c.TXT"]
    assert c.get(f"/api/locations/{loc}/entry", params={"path": "lists/a.txt"}).status_code == 404
    item = next(i for i in items if i["original_path"] == "lists/a.txt")
    assert c.post(f"/api/locations/{loc}/trash/{item['id']}/restore").status_code == 200
    assert (box / "lists" / "a.txt").read_bytes() == b"apple\nbanana\r\napple\n\ncherry"


def test_originals_stay_when_nothing_was_written_or_they_changed(client, db, settings, box, monkeypatch):
    c, loc = client
    body = {"paths": ["lists/a.txt", "lists/b.txt"], "trash_sources": True}
    r = _merge(c, db, settings, loc, name="none.txt", min_length=500, **body)["result"]
    assert (r["lines_out"], r["trashed"], r["trash_left"]) == (0, 0, 2)
    real = textmerge._tidy

    def tidy(*args, **kwargs):
        n = real(*args, **kwargs)
        with open(box / "lists" / "a.txt", "ab") as f:
            f.write(b"\nadded meanwhile")
        return n

    monkeypatch.setattr(textmerge, "_tidy", tidy)
    r = _merge(c, db, settings, loc, name="some.txt", **body)["result"]
    assert (r["trashed"], r["trash_left"]) == (1, 1)
    assert (box / "lists" / "a.txt").exists() and not (box / "lists" / "b.txt").exists()
    # Not asked for: nothing moves. Not with "each".
    r = _merge(c, db, settings, loc, paths=["lists/a.txt"], name="kept.txt")["result"]
    assert "trashed" not in r and (box / "lists" / "a.txt").exists()
    r = c.post(f"/api/locations/{loc}/text/merge", json={"name": "x.txt", "each": True, **body})
    assert r.status_code == 400


def test_a_merge_written_before_the_worker_stopped_is_not_done_again(client, db, settings, box, monkeypatch):
    c, loc = client
    calls = []

    def record(ctx, location, items):
        calls.append(items)
        raise RuntimeError("the worker stopped here")

    monkeypatch.setattr("dirhive.archives.record_trashed", record)
    job = _merge(c, db, settings, loc, paths=["lists/a.txt", "lists/b.txt"], name="m.txt", trash_sources=True)
    assert job["state"] == "failed" and len(calls) == 1
    ctx = type("Ctx", (), {"resume": job["result"]})()
    assert textmerge.merge(ctx, {})["path"] == "lists/m.txt"
    assert [p.name for p in (box / "lists").glob("m*.txt")] == ["m.txt"]


def test_a_file_for_each_length(client, db, settings, box):
    c, loc = client
    (box / "n.txt").write_text("12345678\n123456789\n1234\n123456789\n87654321\n\u4e2d\u6587\u4e2d\u6587\n", "utf-8")
    body = {"paths": ["n.txt"], "by_length": True, "length_suffix": "-{n}\u4f4d", "other_suffix": "-rest"}
    r = _merge(c, db, settings, loc, name="all.txt", prefix="<<", suffix=">", newline="crlf", **body)["result"]
    assert r["lengths"] == [[4, "all-4\u4f4d.txt", 2], [8, "all-8\u4f4d.txt", 2], [9, "all-9\u4f4d.txt", 1]]
    assert (r["lines_out"], r["duplicates"], r["path"]) == (5, 1, "all-4\u4f4d.txt")
    # Characters, not bytes; what is put around the line does not count.
    assert (box / "all-4\u4f4d.txt").read_bytes() == "<<1234>\r\n<<\u4e2d\u6587\u4e2d\u6587>\r\n".encode()
    assert not (box / "all.txt").exists() and not list(box.glob(".dirhive-*tmp*"))
    # A range: the others together, nothing dropped. A taken name gets a number.
    r = _merge(c, db, settings, loc, name="all.txt", min_length=8, max_length=8, sort="desc",
               trash_sources=True, **body)["result"]
    assert r["lengths"] == [[8, "all-8\u4f4d (2).txt", 2], [None, "all-rest.txt", 3]]
    assert (box / "all-8\u4f4d (2).txt").read_text() == "87654321\n12345678\n"
    assert r["trashed"] == 1 and not (box / "n.txt").exists() and r["by_length"] == 0
    assert c.get(f"/api/locations/{loc}/entry", params={"path": "all-rest.txt"}).status_code == 200


def test_each_file_by_length(client, db, settings, box):
    c, loc = client
    body = {"paths": ["lists"], "name": "x.txt", "each": True, "by_length": True, "min_length": 5, "max_length": 6}
    job = _merge(c, db, settings, loc, **body)
    r = job["result"]
    assert r["files"] == 3 and r["length_files"] == 7 and r["skipped"] == [["lists/image.txt", "binary"]]
    assert (box / "lists" / "a-5.txt").read_text() == "apple\n"
    assert (box / "lists" / "a-6.txt").read_text() == "banana\ncherry\n"
    assert (box / "lists" / "a-other.txt").read_text() == "\n"
    assert (box / "lists" / "a.txt").exists()
    r = _merge(c, db, settings, loc, **{**body, "paths": ["lists/a.txt"], "each_mode": "replace"})["result"]
    assert r["trashed"] == 1 and not (box / "lists" / "a.txt").exists()
    assert (box / "lists" / "a-5 (2).txt").exists()


def test_each_skips_a_file_with_no_line_left(client, db, settings, box):
    c, loc = client
    # Keep only lines with "apple": lists/a.txt has one, lists/b.txt has none.
    body = {"paths": ["lists/a.txt", "lists/b.txt"], "each": True,
            "filter": {"mode": "keep", "words": ["apple"]}}
    before_b = (box / "lists" / "b.txt").read_bytes()
    # replace: b.txt, with no line left, is skipped and kept, not emptied or trashed.
    r = _merge(c, db, settings, loc, name="x.txt", each_mode="replace", **body)["result"]
    assert (r["files"], r["trashed"]) == (1, 1)
    assert ["lists/b.txt", "empty"] in r["skipped"]
    assert (box / "lists" / "a.txt").read_text() == "apple\n"  # a.txt replaced with its apple line
    assert (box / "lists" / "b.txt").read_bytes() == before_b  # untouched
    trashed = [i["original_path"] for i in c.get(f"/api/locations/{loc}/trash").json()["items"]]
    assert trashed == ["lists/a.txt"]  # only a.txt, not b.txt
    # new: no empty file is written next to b.txt.
    r = _merge(c, db, settings, loc, name="x.txt", each_mode="new", name_suffix=" (f)", **body)["result"]
    assert ["lists/b.txt", "empty"] in r["skipped"]
    assert (box / "lists" / "a (f).txt").read_text() == "apple\n"
    assert not (box / "lists" / "b (f).txt").exists()


def test_by_length_limits(client, db, settings, box, monkeypatch):
    c, loc = client
    for bad in ({"length_rest": "r.txt", "max_length": 8}, {"each": True}, {"each": True, "min_length": 1},
                {"each": True, "min_length": 1, "max_length": 102}, {"length_suffix": "-x"},
                {"length_suffix": "/{n}"}, {"other_suffix": " "}):
        body = {"paths": ["lists"], "name": "y.txt", "by_length": True, **bad}
        r = c.post(f"/api/locations/{loc}/text/merge", json=body)
        assert r.status_code == 400, (bad, r.text)
    # More lengths than files allowed: the ones with the fewest lines join the others.
    monkeypatch.setattr(textmerge, "MAX_LENGTHS", 2)
    (box / "m.txt").write_text("a\nb\nccc\ndd\nee\nffff\n")
    r = _merge(c, db, settings, loc, paths=["m.txt"], name="m.txt", by_length=True)["result"]
    assert r["lengths"] == [[1, "m-1.txt", 2], [2, "m-2.txt", 2], [None, "m-other.txt", 2]]
    job = _merge(c, db, settings, loc, paths=["m.txt"], name="none.txt", by_length=True, trash_sources=True,
                 filter={"mode": "keep", "words": ["zzz"]})
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "no_lines_left"
    assert (box / "m.txt").exists() and not list(box.glob("none*"))
