# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Finding duplicate files and removing the extra copies."""

import dataclasses
import os

import pytest
from fastapi.testclient import TestClient

from dirhive.api import create_app
from dirhive.jobs import Worker

from conftest import PASSWORD, add_user

BIG = 200 * 1024  # above the size that is hashed whole at once


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "dup"
    for d in "abcdf":
        (root / d).mkdir(parents=True)
    data = os.urandom(BIG)
    (root / "a" / "one.bin").write_bytes(data)
    (root / "b" / "one-copy.bin").write_bytes(data)
    os.link(root / "a" / "one.bin", root / "c" / "one-link.bin")  # the same file, not a copy
    # Same size, same first and last 64 KiB, different middle: only a full read tells.
    other = bytearray(data)
    other[BIG // 2] ^= 0xFF
    (root / "d" / "other.bin").write_bytes(bytes(other))
    (root / "f" / "s1.txt").write_text("small duplicate\n")
    (root / "f" / "s2.txt").write_text("small duplicate\n")
    (root / "f" / "s3.txt").write_text("small different\n")
    (root / "f" / "empty1").write_bytes(b"")
    (root / "f" / "empty2").write_bytes(b"")
    (root / "unique.bin").write_bytes(os.urandom(5000))
    return root


@pytest.fixture
def client(db, settings, tree):
    app = create_app(settings, db)
    add_user(db, "admin", admin=True)
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        loc = c.post("/api/locations", json={"name": "dup", "root": str(tree)}).json()["id"]
        c.post(f"/api/locations/{loc}/index")
        Worker(db, settings).run_until_idle()
        yield c, loc


def _run(c, db, settings, url, body):
    r = c.post(url, json=body)
    assert r.status_code == 202, r.text
    Worker(db, settings).run_until_idle()
    return c.get(f"/api/jobs/{r.json()['id']}").json()


def _scan(c, db, settings, loc, **body):
    return _run(c, db, settings, f"/api/locations/{loc}/duplicates/scan", body)


def _groups(c, loc, **params):
    return c.get(f"/api/locations/{loc}/duplicates", params=params).json()


@pytest.mark.parametrize("workers", [1, 3])  # hashed here, or by helper processes
def test_finds_duplicates(client, db, settings, workers, monkeypatch):
    from dirhive import duplicates, textparallel

    monkeypatch.setattr(duplicates, "PARALLEL_FILES", 2)
    monkeypatch.setattr(duplicates, "BATCH_FILES", 2)
    started = []
    real = textparallel.Helpers.__init__

    def init(self, count, check):
        started.append(count)
        real(self, count, check)
    monkeypatch.setattr(textparallel.Helpers, "__init__", init)
    c, loc = client
    before = _groups(c, loc)
    assert before["groups"] == 0 and before["last_scan"] is None
    job = _scan(c, db, dataclasses.replace(settings, text_workers=workers), loc)
    assert job["state"] == "succeeded", job
    r = job["result"]
    # one.bin, one-copy.bin, other.bin (one-link.bin is the same inode as one.bin), s1, s2, s3.
    assert r["hashed"] == 6 and r["groups"] == 2 and r["wasted_bytes"] == BIG + 16
    listing = _groups(c, loc)
    assert listing["groups"] == 2 and listing["files"] == 5 and listing["last_scan"]["id"] == job["id"]
    big, small = listing["items"]
    assert big["size"] == BIG and big["copies"] == 2 and big["wasted"] == BIG
    assert [(i["path"], i["linked"]) for i in big["items"]] == [
        ("a/one.bin", True), ("b/one-copy.bin", False), ("c/one-link.bin", True)]
    assert [i["path"] for i in small["items"]] == ["f/s1.txt", "f/s2.txt"]
    # Empty files are never duplicates of interest; nor is the one that differs in the middle.
    assert not any("empty" in i["path"] or "other" in i["path"] for g in listing["items"] for i in g["items"])
    # Only one folder: no group has two copies there.
    assert _groups(c, loc, path="a")["groups"] == 0
    assert started == ([] if workers == 1 else [3])  # started once for the whole scan


def test_second_scan_reads_nothing(client, db, settings):
    c, loc = client
    _scan(c, db, settings, loc)
    again = _scan(c, db, settings, loc)
    assert again["result"]["hashed"] == 0 and again["result"]["read_bytes"] == 0
    assert again["result"]["groups"] == 2


def test_minimum_size(client, db, settings):
    c, loc = client
    job = _scan(c, db, settings, loc, min_size=1000)
    assert job["result"]["groups"] == 1 and job["result"]["hashed"] == 3


def test_trash_the_extra_copies(client, db, settings, tree):
    c, loc = client
    _scan(c, db, settings, loc)
    job = _run(c, db, settings, f"/api/locations/{loc}/duplicates/resolve",
               {"keep": "f/s1.txt", "others": ["f/s2.txt", "f/s3.txt"], "action": "trash"})
    assert job["state"] == "succeeded", job
    assert job["result"]["done"] == ["f/s2.txt"] and job["result"]["skipped"] == [["f/s3.txt", "contents_differ"]]
    assert not (tree / "f" / "s2.txt").exists() and (tree / "f" / "s3.txt").exists()
    assert list((tree / ".dirhive" / "trash").rglob("s2.txt"))
    trash = c.get(f"/api/locations/{loc}/trash").json()["items"]
    assert [t["original_path"] for t in trash] == ["f/s2.txt"]
    assert _groups(c, loc)["groups"] == 1
    audit = c.get("/api/audit", params={"action": "file.dedupe"}).json()["items"]
    assert audit and audit[0]["details"]["action"] == "trash"


def test_replace_with_hard_links(client, db, settings, tree):
    c, loc = client
    _scan(c, db, settings, loc)
    job = _run(c, db, settings, f"/api/locations/{loc}/duplicates/resolve",
               {"keep": "a/one.bin", "others": ["b/one-copy.bin", "c/one-link.bin", "d/other.bin"],
                "action": "link"})
    assert job["state"] == "succeeded", job
    assert job["result"]["done"] == ["b/one-copy.bin"] and job["result"]["freed_bytes"] == BIG
    assert job["result"]["skipped"] == [["c/one-link.bin", "already_linked"], ["d/other.bin", "contents_differ"]]
    a, b = (tree / "a" / "one.bin").stat(), (tree / "b" / "one-copy.bin").stat()
    assert a.st_ino == b.st_ino and a.st_nlink == 3
    assert not [p for p in (tree / "b").iterdir() if p.name != "one-copy.bin"]  # no temporary file left
    # The index knows, and the group is gone (all three are one file now).
    entry = next(e for e in c.get(f"/api/locations/{loc}/entries", params={"path": "b"}).json()["items"])
    assert entry["name"] == "one-copy.bin"
    listing = _groups(c, loc)
    assert listing["groups"] == 1 and listing["items"][0]["size"] == 16


def test_a_changed_file_is_not_touched(client, db, settings, tree):
    c, loc = client
    _scan(c, db, settings, loc)
    # Changed after the scan, before anything was removed: the byte comparison catches it.
    with open(tree / "f" / "s2.txt", "r+b") as f:
        f.write(b"S")
    job = _run(c, db, settings, f"/api/locations/{loc}/duplicates/resolve",
               {"keep": "f/s1.txt", "others": ["f/s2.txt"], "action": "trash"})
    assert job["result"]["done"] == [] and job["result"]["skipped"] == [["f/s2.txt", "contents_differ"]]
    assert (tree / "f" / "s2.txt").exists()
    # Once the index has seen the change, the next scan hashes it again: no longer a duplicate.
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    rescan = _scan(c, db, settings, loc)
    assert rescan["result"]["hashed"] == 1 and rescan["result"]["groups"] == 1


def test_files_changed_since_indexing_are_skipped(client, db, settings, tree):
    c, loc = client
    (tree / "f" / "s2.txt").write_text("small DUPLICATE\n")  # same size, not yet indexed
    os.utime(tree / "f" / "s2.txt", ns=(1, 1))
    job = _scan(c, db, settings, loc)
    assert job["result"]["changed"] == 1 and job["result"]["groups"] == 1
    assert [g["size"] for g in _groups(c, loc)["items"]] == [BIG]


def test_access_and_checks(client, db, settings):
    c, loc = client
    bad = c.post(f"/api/locations/{loc}/duplicates/resolve",
                 json={"keep": "f/s1.txt", "others": ["f/s1.txt"], "action": "trash"})
    assert bad.status_code == 400
    assert c.post(f"/api/locations/{loc}/duplicates/resolve",
                  json={"keep": "f/s1.txt", "others": ["f/s2.txt"], "action": "delete"}).status_code == 422
    uid = add_user(db, "reader")
    c.put(f"/api/users/{uid}/grants/{loc}", json={"level": "read"})
    with TestClient(c.app) as r:
        signed_in = r.post("/api/auth/login", json={"username": "reader", "password": PASSWORD})
        r.headers["X-CSRF-Token"] = signed_in.json()["csrf_token"]
        assert r.get(f"/api/locations/{loc}/duplicates").status_code == 200
        assert r.post(f"/api/locations/{loc}/duplicates/scan", json={}).status_code == 403
        assert r.post(f"/api/locations/{loc}/duplicates/resolve",
                      json={"keep": "f/s1.txt", "others": ["f/s2.txt"], "action": "trash"}).status_code == 403


def test_one_scan_at_a_time(client, db, settings):
    c, loc = client
    first = c.post(f"/api/locations/{loc}/duplicates/scan", json={}).json()
    second = c.post(f"/api/locations/{loc}/duplicates/scan", json={}).json()
    assert first["id"] == second["id"]
    assert _groups(c, loc)["scan"]["id"] == first["id"]


def test_files_removed_while_they_are_read_do_not_fail_the_scan(client, db, settings, monkeypatch):
    """Reading takes hours, and files go to the trash meanwhile. When every file of a part
    that is saved was gone, the part was saved as one row with nothing in it, which the
    database refuses: the scan failed."""
    from dirhive import duplicates

    c, loc = client
    real = duplicates._Hasher.run
    calls = []

    def run(self, todo, quick, stats, on_each):
        out = real(self, todo, quick, stats, on_each)
        calls.append(quick)
        if len(calls) == 2:  # the files are read; before their hashes are saved, they go
            r = c.post(f"/api/locations/{loc}/trash", json={"paths": list("abcdf")})
            assert all(x["ok"] for x in r.json()["results"]), r.text
        return out

    monkeypatch.setattr(duplicates._Hasher, "run", run)
    job = _scan(c, db, settings, loc)
    assert job["state"] == "succeeded" and len(calls) == 2, job["error"]
    assert _groups(c, loc)["groups"] == 0


def test_a_file_is_not_removed_between_the_look_for_it_and_the_saving_of_its_hash(client, db, settings):
    """PostgreSQL: a hash hangs on its file's row. The rows that are there were looked up
    and the hashes of those saved, and a row that was removed in between failed the scan."""
    from sqlalchemy import event, text

    if db.dialect != "postgresql":
        pytest.skip("SQLite lets nobody else write between the two")
    c, loc = client
    held = []

    def remove_one(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO content_hashes") and not held:
            held.append(None)
            with db.engine.connect() as other:  # an index run that finds the file gone
                other.execute(text("SET lock_timeout = 300"))
                try:
                    other.execute(text("DELETE FROM entries WHERE location_id = :loc AND path = 'a/one.bin'"),
                                  {"loc": loc})
                    other.commit()
                    held[0] = False
                except Exception:
                    held[0] = True  # it waits until the hashes are saved

    event.listen(db.engine, "before_cursor_execute", remove_one)
    try:
        job = _scan(c, db, settings, loc)
    finally:
        event.remove(db.engine, "before_cursor_execute", remove_one)
    assert held == [True] and job["state"] == "succeeded", (held, job["error"])
