# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Copy, moves between disks and locations, resumable uploads, ranges, zip, trash upkeep."""

import dataclasses
import io
import os
import zipfile
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from dirhive import maintenance
from dirhive.api import create_app
from dirhive.jobs import Worker
from dirhive.models import Job, TrashItem, UploadSession
from dirhive.paths import PathError, is_temp_name, new_temp_name, normalize
from dirhive.storage.base import StorageError
from dirhive.storage.local import LocalStorage
from dirhive.types import utcnow

from conftest import PASSWORD, add_user
from test_files import snapshot, totals_match_a_full_reindex


@pytest.fixture
def two(db, settings, tree, tmp_path):
    """Two indexed locations: "media" (the usual tree) and an empty "backup"."""
    other = tmp_path / "other"
    other.mkdir()
    app = create_app(settings, db)
    add_user(db, "admin", admin=True)
    clients = []

    def login(username):
        c = TestClient(app)
        clients.append(c)
        r = c.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        return c

    admin = login("admin")
    loc = admin.post("/api/locations", json={"name": "media", "root": str(tree)}).json()["id"]
    loc2 = admin.post("/api/locations", json={"name": "backup", "root": str(other)}).json()["id"]
    admin.post(f"/api/locations/{loc}/index")
    admin.post(f"/api/locations/{loc2}/index")
    worker = Worker(db, settings)
    worker.run_until_idle()
    yield admin, loc, loc2, other, worker, login
    for c in clients:
        c.close()


def job_of(admin, job_id):
    return admin.get(f"/api/jobs/{job_id}").json()


# -- storage ----------------------------------------------------------------------------


def test_temp_names_are_hidden_and_refused(tree):
    name = new_temp_name()
    assert is_temp_name(name) and not is_temp_name(".dirhive-x.part")
    (tree / "a" / name).write_bytes(b"partial")
    assert name not in [e.name for e in LocalStorage(str(tree)).list_dir("a")]
    with pytest.raises(PathError):
        normalize(f"a/{name}")


def test_copy_tree_keeps_times_modes_and_links(tree, tmp_path):
    src = LocalStorage(str(tree))
    os.chmod(tree / "a" / "one.bin", 0o640)
    os.utime(tree / "a" / "b", ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
    os.symlink("../../etc/passwd", tree / "a" / "link")
    os.mkfifo(tree / "a" / "pipe")
    seen = []
    info, stats = src.copy_to("a", src, "a-copy", on_bytes=seen.append)
    assert info.kind == "dir" and info.path == "a-copy"
    assert (stats.files, stats.dirs, stats.links, stats.bytes) == (3, 3, 1, 600)
    assert stats.skipped_count == 1 and "a/pipe" in stats.skipped[0]
    assert sum(seen) == 600
    copy = tree / "a-copy"
    assert (copy / "b" / "c" / "three.bin").read_bytes() == b"x" * 300
    assert oct((copy / "one.bin").stat().st_mode & 0o777) == "0o640"
    assert (copy / "b").stat().st_mtime_ns == 1_600_000_000_000_000_000
    assert os.readlink(copy / "link") == "../../etc/passwd"
    assert not (copy / "pipe").exists()


def test_copy_refuses_itself_and_cleans_up_when_stopped(tree):
    src = LocalStorage(str(tree))
    with pytest.raises(StorageError) as exc:
        src.copy_to("a", src, "a/b/inside")
    assert exc.value.code == "invalid_move"
    with pytest.raises(StorageError) as exc:
        src.copy_to("a", src, "d")
    assert exc.value.code == "already_exists"
    calls = []

    def stop():
        calls.append(1)
        if len(calls) > 3:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        src.copy_to("a", src, "a2", check=stop)
    assert sorted(os.listdir(tree)) == ["a", "d", "top.txt"]  # no partial copy, no temp


def test_move_between_locations_and_remove(tree, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    src, dst = LocalStorage(str(tree)), LocalStorage(str(other))
    info = src.move_to("a/b", dst, "b")
    assert info.path == "b" and (other / "b" / "c" / "three.bin").exists() and not (tree / "a" / "b").exists()
    with pytest.raises(StorageError) as exc:
        src.move_to("d", dst, "b")
    assert exc.value.code == "already_exists"
    dst.remove("b")
    assert not (other / "b").exists()
    with pytest.raises(StorageError):
        dst.remove("b")


def test_makedirs_and_clear_trash(tree):
    st = LocalStorage(str(tree))
    made = st.makedirs("a/x/y")
    assert [e.path for e in made] == ["a/x", "a/x/y"]
    assert st.makedirs("a/x/y") == []
    with pytest.raises(StorageError):
        st.makedirs("top.txt/z")
    st.move_to_trash("d")
    assert (tree / ".dirhive" / "trash").is_dir()
    st.clear_trash()
    assert not (tree / ".dirhive").exists()
    st.clear_trash()  # nothing there: fine


def test_resumable_temp_file(tree):
    st = LocalStorage(str(tree))
    temp = st.create_temp("a/big.bin")
    h = st.open_temp("a/big.bin", temp, 0)
    with pytest.raises(StorageError) as exc:
        st.open_temp("a/big.bin", temp, 0)  # one writer at a time
    assert exc.value.code == "upload_busy"
    h.write(b"12345")
    h.close()
    with pytest.raises(StorageError) as exc:
        st.open_temp("a/big.bin", temp, 0)
    assert exc.value.code == "offset_mismatch" and exc.value.offset == 5
    assert st.temp_size("a/big.bin", temp) == 5
    h = st.open_temp("a/big.bin", temp, 5)
    h.write(b"678")
    h.close()
    info = st.commit_temp("a/big.bin", temp)
    assert info.size == 8 and (tree / "a" / "big.bin").read_bytes() == b"12345678"
    with pytest.raises(StorageError):
        st.create_temp("a/big.bin")  # exists, no overwrite
    with pytest.raises(PathError):
        st.temp_size("a/big.bin", "../../etc/passwd")
    temp = st.create_temp("a/gone.bin")
    st.discard_temp("a/gone.bin", temp)
    assert not [n for n in os.listdir(tree / "a") if is_temp_name(n)]


# -- copy and move jobs ----------------------------------------------------------------


def test_copy_within_and_between_locations(db, two, tree):
    admin, loc, loc2, other, worker, _ = two
    r = admin.post(f"/api/locations/{loc}/copy", json={"paths": ["a", "top.txt"], "target": "d"})
    assert r.status_code == 202
    job = r.json()["job"]
    assert job["kind"] == "transfer" and job["state"] == "queued"
    worker.run_until_idle()
    job = job_of(admin, job["id"])
    assert job["state"] == "succeeded", job
    assert job["result"]["done"] == 2 and job["progress"]["done"] == 610
    assert (tree / "d" / "a" / "b" / "c" / "three.bin").exists() and (tree / "a").exists()
    snap = snapshot(db, loc)
    assert snap["d"][1:3] == (650, 5) and snap["d/a/b/c/three.bin"][1] == 300
    totals_match_a_full_reindex(db, loc, tree)

    # Same folder again: copies get "(2)" names; skip and fail do what they say.
    admin.post(f"/api/locations/{loc}/copy", json={"paths": ["top.txt", "a"], "target": ""})
    worker.run_until_idle()
    assert (tree / "top (2).txt").exists() and (tree / "a (2)" / "one.bin").exists()
    r = admin.post(f"/api/locations/{loc}/copy",
                   json={"paths": ["top.txt"], "target": "", "on_conflict": "skip"}).json()
    worker.run_until_idle()
    assert job_of(admin, r["job"]["id"])["result"]["skipped"] == 1
    r = admin.post(f"/api/locations/{loc}/copy",
                   json={"paths": ["top.txt"], "target": "", "on_conflict": "fail"}).json()
    worker.run_until_idle()
    failed = job_of(admin, r["job"]["id"])
    assert failed["state"] == "failed" and failed["result"]["items"][0]["error"]["code"] == "already_exists"

    # To another location.
    r = admin.post(f"/api/locations/{loc}/copy",
                   json={"paths": ["a"], "target": "", "target_location_id": loc2}).json()
    worker.run_until_idle()
    assert job_of(admin, r["job"]["id"])["state"] == "succeeded"
    assert (other / "a" / "b" / "two.bin").read_bytes() == b"x" * 200
    assert snapshot(db, loc2)[""][1:3] == (600, 3)
    totals_match_a_full_reindex(db, loc2, other)

    bad = admin.post(f"/api/locations/{loc}/copy", json={"paths": ["a"], "target": "top.txt"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "not_a_directory"
    bad = admin.post(f"/api/locations/{loc}/copy", json={"paths": [""], "target": "d"})
    assert bad.json()["error"]["code"] == "invalid_path"


def test_move_to_another_location(db, two, tree):
    admin, loc, loc2, other, worker, _ = two
    r = admin.post(f"/api/locations/{loc}/move",
                   json={"paths": ["a/b", "top.txt"], "target": "", "target_location_id": loc2}).json()
    assert r["results"] == [] and r["job"]["kind"] == "transfer"
    worker.run_until_idle()
    assert job_of(admin, r["job"]["id"])["state"] == "succeeded"
    assert (other / "b" / "c" / "three.bin").exists() and not (tree / "a" / "b").exists()
    assert not (tree / "top.txt").exists()
    assert "a/b" not in snapshot(db, loc) and snapshot(db, loc)[""][1:3] == (140, 2)
    totals_match_a_full_reindex(db, loc, tree)
    totals_match_a_full_reindex(db, loc2, other)


def test_move_falls_back_to_copy_across_disks(db, two, tree, monkeypatch):
    admin, loc, _, _, worker, _ = two
    real = LocalStorage.rename

    def rename(self, src, dst):
        if src == "a":
            raise StorageError(src, "on another disk", code="cross_device", status=409)
        return real(self, src, dst)

    def move_to(self, src, dest, dst):
        raise StorageError(src, "on another disk", code="cross_device", status=409)

    monkeypatch.setattr(LocalStorage, "rename", rename)
    monkeypatch.setattr(LocalStorage, "move_to", move_to)
    r = admin.post(f"/api/locations/{loc}/move", json={"paths": ["a", "top.txt"], "target": "d"}).json()
    assert [x.get("queued", False) for x in r["results"]] == [True, False]
    assert r["job"] is not None
    worker.run_until_idle()
    assert job_of(admin, r["job"]["id"])["state"] == "succeeded"
    assert (tree / "d" / "a" / "b" / "c" / "three.bin").exists() and not (tree / "a").exists()
    assert snapshot(db, loc)["d"][1:3] == (650, 5)
    totals_match_a_full_reindex(db, loc, tree)


def test_move_keeps_the_original_when_the_copy_is_incomplete(db, two, tree, monkeypatch):
    admin, loc, loc2, other, worker, _ = two
    os.mkfifo(tree / "a" / "pipe")  # cannot be copied
    r = admin.post(f"/api/locations/{loc}/move",
                   json={"paths": ["a"], "target": "", "target_location_id": loc2}).json()
    monkeypatch.setattr(LocalStorage, "move_to", lambda *a, **k: (_ for _ in ()).throw(
        StorageError("a", "x", code="cross_device", status=409)))
    worker.run_until_idle()
    job = job_of(admin, r["job"]["id"])
    assert job["state"] == "failed" and job["result"]["items"][0]["error"]["code"] == "incomplete_copy"
    assert (tree / "a" / "one.bin").exists() and (other / "a" / "one.bin").exists()


def test_retry_resumes_where_the_transfer_stopped(db, two, tree):
    admin, loc, _, _, worker, _ = two
    r = admin.post(f"/api/locations/{loc}/copy",
                   json={"paths": ["top.txt", "a/one.bin"], "target": "d", "on_conflict": "fail"}).json()
    with db.sessions() as s:  # pretend the first item was done before the job failed
        s.execute(update(Job).where(Job.id == r["job"]["id"]).values(
            state="failed", result={"op": "copy", "items": [
                {"path": "top.txt", "state": "done", "to": "d/top.txt"},
                {"path": "a/one.bin", "state": "failed"}]}))
        s.commit()
    new = admin.post(f"/api/jobs/{r['job']['id']}/retry").json()
    worker.run_until_idle()
    assert job_of(admin, new["id"])["state"] == "succeeded"
    assert (tree / "d" / "one.bin").exists() and not (tree / "d" / "top.txt").exists()


def test_cross_location_needs_write_on_both(db, two):
    admin, loc, loc2, _, _, login = two
    uid = add_user(db, "reader")
    admin.put(f"/api/users/{uid}/grants/{loc}", json={"level": "read"})
    admin.put(f"/api/users/{uid}/grants/{loc2}", json={"level": "write"})
    reader = login("reader")
    r = reader.post(f"/api/locations/{loc}/copy", json={"paths": ["a"], "target": "", "target_location_id": loc2})
    assert r.status_code == 202  # read the source, write the target
    r = reader.post(f"/api/locations/{loc}/move", json={"paths": ["a"], "target": "", "target_location_id": loc2})
    assert r.status_code == 403
    r = reader.post(f"/api/locations/{loc2}/copy", json={"paths": ["x"], "target": "", "target_location_id": loc})
    assert r.status_code == 403


# -- uploads --------------------------------------------------------------------------


def test_resumable_upload(db, two, tree):
    admin, loc, _, _, _, _ = two
    base = f"/api/locations/{loc}/uploads"
    data = os.urandom(3 * 1024 * 1024 + 17)
    r = admin.post(base, json={"path": "new/deep/file.bin", "size": len(data), "mkdirs": True})
    assert r.status_code == 201, r.text
    up = r.json()
    assert up["offset"] == 0 and not up["complete"]
    url = f"{base}/{up['id']}"
    assert admin.patch(url, content=data[:1000], headers={"Upload-Offset": "0"}).json() == {
        "offset": 1000, "complete": False}
    r = admin.patch(url, content=data[1000:2000], headers={"Upload-Offset": "0"})
    assert r.status_code == 409 and r.json()["error"]["details"]["offset"] == 1000
    assert admin.get(url).json()["offset"] == 1000
    assert not (tree / "new" / "deep" / "file.bin").exists()
    assert [e.name for e in LocalStorage(str(tree)).list_dir("new/deep")] == []
    r = admin.patch(url, content=data[1000:], headers={"Upload-Offset": "1000"}).json()
    assert r["complete"] and r["entry"]["size"] == len(data)
    assert (tree / "new" / "deep" / "file.bin").read_bytes() == data
    assert admin.get(url).status_code == 404
    assert snapshot(db, loc)["new"][1:4] == (len(data), 1, 1)
    totals_match_a_full_reindex(db, loc, tree)

    # Too much data, other users' uploads, giving up, empty files.
    up = admin.post(base, json={"path": "x.bin", "size": 3}).json()
    r = admin.patch(f"{base}/{up['id']}", content=b"12345", headers={"Upload-Offset": "0"})
    assert r.json()["error"]["code"] == "too_much_data"
    assert admin.delete(f"{base}/{up['id']}").status_code == 204
    assert not [n for n in os.listdir(tree) if is_temp_name(n)]
    r = admin.post(base, json={"path": "empty.bin", "size": 0}).json()
    assert r["complete"] and (tree / "empty.bin").read_bytes() == b""
    assert admin.post(base, json={"path": "a", "size": 1}).json()["error"]["code"] == "is_a_directory"
    assert admin.post(base, json={"path": "top.txt", "size": 1}).json()["error"]["code"] == "already_exists"
    assert admin.post(base, json={"path": "top.txt", "size": 1, "overwrite": True}).status_code == 201


def test_resumable_upload_belongs_to_its_user(db, two):
    admin, loc, _, _, _, login = two
    uid = add_user(db, "writer")
    admin.put(f"/api/users/{uid}/grants/{loc}", json={"level": "write"})
    up = admin.post(f"/api/locations/{loc}/uploads", json={"path": "x.bin", "size": 3}).json()
    writer = login("writer")
    assert writer.get(f"/api/locations/{loc}/uploads/{up['id']}").status_code == 404


def test_upload_limit_applies_to_resumable_uploads(db, settings, tree):
    app = create_app(dataclasses.replace(settings, max_upload_bytes=100), db)
    add_user(db, "admin", admin=True)
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        loc = c.post("/api/locations", json={"name": "m", "root": str(tree)}).json()["id"]
        r = c.post(f"/api/locations/{loc}/uploads", json={"path": "big.bin", "size": 101})
        assert r.status_code == 413


def test_folder_upload_creates_parents(db, two, tree):
    admin, loc, _, _, _, _ = two
    r = admin.put(f"/api/locations/{loc}/upload", params={"path": "up/one/two/f.txt", "mkdirs": "true"},
                  content=b"hello")
    assert r.status_code == 201 and (tree / "up" / "one" / "two" / "f.txt").read_bytes() == b"hello"
    r = admin.put(f"/api/locations/{loc}/upload", params={"path": "nope/f.txt"}, content=b"x")
    assert r.status_code == 404
    assert admin.post(f"/api/locations/{loc}/folders", json={"path": "p/q/r", "parents": True}).status_code == 201
    assert (tree / "p" / "q" / "r").is_dir()
    snap = snapshot(db, loc)
    assert snap["up/one/two"][1:3] == (5, 1) and "p/q/r" in snap
    totals_match_a_full_reindex(db, loc, tree)

    # Another upload of the same folder made "album" on disk but has not indexed it yet.
    (tree / "album").mkdir()
    r = admin.put(f"/api/locations/{loc}/upload", params={"path": "album/sub/x.txt", "mkdirs": "true"},
                  content=b"xyz")
    assert r.status_code == 201
    snap = snapshot(db, loc)
    assert snap["album"][1:4] == (3, 1, 1) and snap["album/sub/x.txt"][1] == 3
    totals_match_a_full_reindex(db, loc, tree)
    assert admin.get(f"/api/locations/{loc}/trash").json()["retention_days"] == 30


# -- downloads -----------------------------------------------------------------------


def test_range_download(two, tree):
    admin, loc, _, _, _, _ = two
    (tree / "nums.txt").write_bytes(b"0123456789")
    url = f"/api/locations/{loc}/download"
    full = admin.get(url, params={"path": "nums.txt"})
    assert full.status_code == 200 and full.headers["accept-ranges"] == "bytes"
    etag = full.headers["etag"]
    r = admin.get(url, params={"path": "nums.txt"}, headers={"Range": "bytes=2-5"})
    assert r.status_code == 206 and r.content == b"2345" and r.headers["content-range"] == "bytes 2-5/10"
    r = admin.get(url, params={"path": "nums.txt"}, headers={"Range": "bytes=7-"})
    assert r.content == b"789"
    r = admin.get(url, params={"path": "nums.txt"}, headers={"Range": "bytes=-3"})
    assert r.content == b"789"
    r = admin.get(url, params={"path": "nums.txt"}, headers={"Range": "bytes=4-100"})
    assert r.content == b"456789" and r.headers["content-range"] == "bytes 4-9/10"
    r = admin.get(url, params={"path": "nums.txt"}, headers={"Range": "bytes=10-"})
    assert r.status_code == 416 and r.headers["content-range"] == "bytes */10"
    r = admin.get(url, params={"path": "nums.txt"}, headers={"Range": "bytes=2-5", "If-Range": etag})
    assert r.status_code == 206
    r = admin.get(url, params={"path": "nums.txt"}, headers={"Range": "bytes=2-5", "If-Range": '"old"'})
    assert r.status_code == 200 and r.content == b"0123456789"
    r = admin.get(url, params={"path": "nums.txt"}, headers={"Range": "bytes=0-1,4-5"})
    assert r.status_code == 200  # several ranges: the whole file


def test_zip_download(two, tree):
    admin, loc, _, _, _, _ = two
    os.symlink("/etc/passwd", tree / "a" / "link")
    url = f"/api/locations/{loc}/zip"
    r = admin.get(url, params={"dir": "a"})
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert "a.zip" in r.headers["content-disposition"]
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert z.testzip() is None
    names = sorted(z.namelist())
    assert names == ["DIRHIVE-ERRORS.txt", "a/", "a/b/", "a/b/c/", "a/b/c/three.bin", "a/b/two.bin", "a/one.bin"]
    assert z.read("a/b/c/three.bin") == b"x" * 300
    assert b"a/link" in z.read("DIRHIVE-ERRORS.txt")

    r = admin.get(url, params={"dir": "", "names": ["top.txt", "d"]})
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert sorted(z.namelist()) == ["d/", "d/four.TXT", "top.txt"]
    assert "media.zip" in r.headers["content-disposition"]
    r = admin.get(url, params={"dir": ""})
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert "a/b/two.bin" in z.namelist() and not any(n.startswith(".dirhive") for n in z.namelist())
    assert admin.get(url, params={"dir": "", "names": ["../x"]}).status_code == 400
    assert admin.get(url, params={"dir": "", "names": ["a/one.bin"]}).status_code == 400
    assert admin.get(url, params={"dir": "top.txt"}).status_code == 400


# -- trash upkeep and location removal ------------------------------------------------


def test_empty_trash_and_retention(db, two, tree, settings):
    admin, loc, _, _, _, _ = two
    admin.post(f"/api/locations/{loc}/trash", json={"paths": ["d", "top.txt"]})
    assert len(admin.get(f"/api/locations/{loc}/trash").json()["items"]) == 2
    with db.sessions() as s:  # make one of them old
        old = s.scalars(select(TrashItem).where(TrashItem.original_path == "d")).one()
        old.deleted_at = old.deleted_at - timedelta(days=31)
        s.commit()
    done = maintenance.run(db.sessions, settings)
    assert done == {"trash_purged": 1, "uploads_expired": 0, "thumbnails_purged": 0,
                    "notifications_purged": 0, "secrets_removed": 0}
    items = admin.get(f"/api/locations/{loc}/trash").json()["items"]
    assert [i["original_path"] for i in items] == ["top.txt"]
    assert maintenance.run(db.sessions, dataclasses.replace(settings, trash_days=0))["trash_purged"] == 0

    r = admin.delete(f"/api/locations/{loc}/trash")
    assert r.status_code == 200 and r.json() == {"purged": 1}
    assert admin.get(f"/api/locations/{loc}/trash").json()["items"] == []
    assert not (tree / ".dirhive").exists()
    actions = [e["action"] for e in admin.get("/api/audit").json()["items"]]
    assert "file.empty_trash" in actions


def test_abandoned_uploads_expire(db, two, tree, settings):
    admin, loc, _, _, _, _ = two
    up = admin.post(f"/api/locations/{loc}/uploads", json={"path": "x.bin", "size": 10}).json()
    admin.patch(f"/api/locations/{loc}/uploads/{up['id']}", content=b"123", headers={"Upload-Offset": "0"})
    assert maintenance.run(db.sessions, settings)["uploads_expired"] == 0
    with db.sessions() as s:
        s.execute(update(UploadSession).values(updated_at=utcnow() - timedelta(hours=25)))
        s.commit()
    assert maintenance.run(db.sessions, settings)["uploads_expired"] == 1
    assert not [n for n in os.listdir(tree) if is_temp_name(n)]
    assert admin.get(f"/api/locations/{loc}/uploads/{up['id']}").status_code == 404


def test_deleting_a_location_empties_its_trash(db, two, tree):
    admin, loc, _, _, _, _ = two
    admin.post(f"/api/locations/{loc}/trash", json={"paths": ["d"]})
    admin.post(f"/api/locations/{loc}/uploads", json={"path": "x.bin", "size": 10})
    admin.post(f"/api/locations/{loc}/folders", json={"path": "d2"})
    job = admin.post(f"/api/locations/{loc}/copy", json={"paths": ["a"], "target": "d2"}).json()["job"]
    assert admin.delete(f"/api/locations/{loc}").status_code == 409  # its job is queued
    admin.post(f"/api/jobs/{job['id']}/cancel")
    assert admin.delete(f"/api/locations/{loc}").status_code == 204
    assert sorted(os.listdir(tree)) == ["a", "d2", "top.txt"]  # files stay; trash and temp files go
