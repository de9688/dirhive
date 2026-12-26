# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Share links: downloading without an account, passwords, limits, collecting files."""

import io
import zipfile
from collections import Counter
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from dirhive.api import create_app
from dirhive.jobs import Worker
from dirhive.models import AuditEvent, Entry, Share, UploadSession
from dirhive.types import utcnow

from conftest import PASSWORD, add_user


@pytest.fixture
def app(db, settings):
    return create_app(settings, db)


@pytest.fixture
def env(db, settings, app, tree):
    """An indexed location of ``tree``; admin, and ann with write access."""
    clients = []

    def login(username):
        c = TestClient(app)
        clients.append(c)
        r = c.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        assert r.status_code == 200, r.text
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        return c

    add_user(db, "admin", admin=True)
    ann_id = add_user(db, "ann")
    admin = login("admin")
    loc = admin.post("/api/locations", json={"name": "private stuff", "root": str(tree)}).json()["id"]
    admin.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    assert admin.put(f"/api/users/{ann_id}/grants/{loc}", json={"level": "write"}).status_code == 200
    ann = login("ann")

    def visitor(**headers):
        c = TestClient(app, headers=headers)
        clients.append(c)
        return c

    yield {"admin": admin, "ann": ann, "loc": loc, "ann_id": ann_id, "visitor": visitor}
    for c in clients:
        c.close()


def share(client, loc, path, **fields):
    r = client.post(f"/api/locations/{loc}/shares", json={"path": path, **fields})
    assert r.status_code == 201, r.text
    return r.json()


def test_a_shared_folder_can_be_browsed_and_downloaded(env, tree):
    ann, loc = env["ann"], env["loc"]
    made = share(ann, loc, "a")
    assert made["url"] == f"/s/{made['token']}" and made["problem"] is None
    v = env["visitor"]()
    base = f"/api/s/{made['token']}"
    info = v.get(base).json()
    assert info["kind"] == "download" and info["name"] == "a" and info["is_dir"] is True
    assert info["entry"]["path"] == "" and info["entry"]["size"] == 600 and info["shared_by"] == "ann"
    assert "private stuff" not in str(info)  # nothing about the location or what is above
    page = v.get(f"{base}/entries").json()
    assert [(e["name"], e["path"]) for e in page["items"]] == [("b", "b"), ("one.bin", "one.bin")]
    assert [e["path"] for e in v.get(f"{base}/entries", params={"path": "b"}).json()["items"]] == ["b/c", "b/two.bin"]
    r = v.get(f"{base}/download", params={"path": "b/two.bin"})
    assert r.status_code == 200 and r.content == b"x" * 200
    assert "attachment" in r.headers["content-disposition"]
    assert r.headers["x-robots-tag"] == "noindex, nofollow"
    for bad in ("../top.txt", "b/../../top.txt", "/top.txt"):
        assert v.get(f"{base}/download", params={"path": bad}).status_code in (400, 404)
    assert v.get(f"{base}/download", params={"path": "b"}).json()["error"]["code"] == "not_a_file"
    # The folder itself is in the zip, as when any folder is downloaded.
    z = zipfile.ZipFile(io.BytesIO(v.get(f"{base}/zip").content))
    assert sorted(z.namelist()) == ["a/", "a/b/", "a/b/c/", "a/b/c/three.bin", "a/b/two.bin", "a/one.bin"]
    assert "attachment; filename=\"a.zip\"" in v.get(f"{base}/zip").headers["content-disposition"]
    z = zipfile.ZipFile(io.BytesIO(v.get(f"{base}/zip", params={"path": "b", "names": ["two.bin"]}).content))
    assert z.namelist() == ["two.bin"]
    # Uploading is something else.
    assert v.post(f"{base}/uploads", json={"name": "x", "size": 1}).status_code == 404
    # Downloads and zips were counted.
    assert ann.get("/api/shares").json()["items"][0]["downloads"] == 4


def test_a_shared_file(env):
    made = share(env["ann"], env["loc"], "a/b/two.bin")
    v = env["visitor"]()
    base = f"/api/s/{made['token']}"
    info = v.get(base).json()
    assert info["is_dir"] is False and info["entry"]["name"] == "two.bin" and info["previews"] is True
    assert v.get(f"{base}/download").content == b"x" * 200
    assert v.get(f"{base}/entries").status_code == 400
    assert v.get(f"{base}/download", params={"path": "x"}).status_code == 404
    assert v.get("/api/s/not-a-real-token-at-all").json()["error"]["code"] == "share_not_found"


def test_a_password_protects_a_share(db, env, monkeypatch):
    from dirhive.api.routes import shares as routes

    ann = env["ann"]
    made = share(ann, env["loc"], "a", password="open sesame")
    base = f"/api/s/{made['token']}"
    v = env["visitor"]()
    assert v.get(base).json() == {"kind": "download", "locked": True, "needs_password": True}
    assert v.get(f"{base}/download", params={"path": "one.bin"}).json()["error"]["code"] == "share_locked"
    assert v.post(f"{base}/unlock", json={"password": "nope"}).json()["error"]["code"] == "wrong_password"
    r = v.post(f"{base}/unlock", json={"password": "open sesame"})
    assert r.status_code == 200 and r.json()["name"] == "a"
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and f"Path=/api/s/{made['token']}" in cookie
    assert v.get(f"{base}/download", params={"path": "one.bin"}).status_code == 200
    # Scripts can send it with every request.
    script = env["visitor"](**{"X-Share-Password": "open sesame"})
    assert script.get(f"{base}/download", params={"path": "one.bin"}).status_code == 200
    assert env["visitor"](**{"X-Share-Password": "nope"}).get(base).json()["locked"] is True
    # A new password locks out those who knew the old one.
    assert ann.patch(f"/api/shares/{made['id']}", json={"password": "new secret"}).status_code == 200
    assert v.get(f"{base}/download", params={"path": "one.bin"}).status_code == 401
    # Removing it opens the link.
    assert ann.patch(f"/api/shares/{made['id']}", json={"password": None}).json()["has_password"] is False
    assert env["visitor"]().get(f"{base}/download", params={"path": "one.bin"}).status_code == 200
    # Guessing pauses (two wrong passwords came from this address above).
    ann.patch(f"/api/shares/{made['id']}", json={"password": "again"})
    monkeypatch.setattr(routes, "UNLOCK_MAX_FAILURES", 5)
    guesser = env["visitor"]()
    answers = [guesser.post(f"{base}/unlock", json={"password": f"guess {i}"}).status_code for i in range(5)]
    assert answers == [401, 401, 401, 429, 429]
    assert guesser.post(f"{base}/unlock", json={"password": "again"}).status_code == 429
    # With every request too.
    script = env["visitor"](**{"X-Share-Password": "guess"})
    assert [script.get(f"{base}/download", params={"path": "one.bin"}).status_code for _ in range(4)] == [429] * 4
    # What is refused does not add a row to the log each time: the first of them shows it.
    with db.sessions() as s:
        outcomes = s.scalars(select(AuditEvent.outcome).where(AuditEvent.action == "share.unlock")).all()
    assert Counter(outcomes) == {"failure": 5, "blocked": 1, "success": 1}


def test_download_limits_and_expiry(db, env):
    ann = env["ann"]
    made = share(ann, env["loc"], "a/b/two.bin", max_downloads=2)
    base = f"/api/s/{made['token']}"
    v = env["visitor"]()
    assert v.get(base).json()["downloads_left"] == 2 and v.get(base).json()["previews"] is False
    assert v.get(f"{base}/download", params={"inline": "true"}).json()["error"]["code"] == "previews_off"
    assert v.get(f"{base}/text").status_code == 403
    assert v.get(f"{base}/download").status_code == 200
    # Resuming a download does not count; starting one again does.
    r = v.get(f"{base}/download", headers={"Range": "bytes=100-"})
    assert r.status_code == 206 and len(r.content) == 100
    assert v.get(f"{base}/download", headers={"Range": "bytes=0-9"}).status_code == 206
    r = v.get(f"{base}/download")
    assert r.status_code == 410 and r.json()["error"]["code"] == "share_used_up"
    assert v.get(base).json()["error"]["code"] == "share_used_up"
    assert ann.get("/api/shares").json()["items"][0]["problem"] == "used_up"
    # The owner can allow more.
    ann.patch(f"/api/shares/{made['id']}", json={"max_downloads": 5})
    assert v.get(f"{base}/download").status_code == 200

    later = share(ann, env["loc"], "a", expires_at=(utcnow() + timedelta(days=1)).isoformat())
    assert v.get(f"/api/s/{later['token']}").status_code == 200
    with db.sessions() as s:
        s.execute(update(Share).where(Share.id == later["id"]).values(expires_at=utcnow() - timedelta(seconds=1)))
        s.commit()
    assert v.get(f"/api/s/{later['token']}").json()["error"]["code"] == "share_expired"
    assert ann.post(f"/api/locations/{env['loc']}/shares",
                    json={"path": "a", "expires_at": "2001-01-01T00:00:00Z"}).status_code == 422


def test_a_share_needs_its_owner_s_access_and_follows_moves(db, env):
    admin, ann, loc = env["admin"], env["ann"], env["loc"]
    made = share(ann, loc, "a/b")
    base = f"/api/s/{made['token']}"
    v = env["visitor"]()
    # Renamed and moved through DirHive: the link follows.
    assert ann.post(f"/api/locations/{loc}/rename", json={"path": "a", "name": "A2"}).status_code == 200
    assert v.get(base).json()["name"] == "b"
    assert v.get(f"{base}/download", params={"path": "two.bin"}).status_code == 200
    assert ann.post(f"/api/locations/{loc}/move", json={"paths": ["A2/b"], "target": "d"}).status_code == 200
    assert ann.get("/api/shares").json()["items"][0]["path"] == "d/b"
    assert v.get(f"{base}/download", params={"path": "c/three.bin"}).status_code == 200
    # In the trash it is gone; restored, it is back.
    assert ann.post(f"/api/locations/{loc}/trash", json={"paths": ["d/b"]}).status_code == 200
    assert v.get(base).json()["error"]["code"] == "share_not_found"
    assert ann.get("/api/shares").json()["items"][0]["problem"] == "missing"
    trash = admin.get(f"/api/locations/{loc}/trash").json()["items"]
    assert admin.post(f"/api/locations/{loc}/trash/{trash[0]['id']}/restore").status_code == 200
    assert v.get(base).status_code == 200
    # The owner loses access: the link stops working.
    admin.put(f"/api/users/{env['ann_id']}/grants/{loc}", json={"level": None})
    assert v.get(base).json()["error"]["code"] == "share_not_found"
    assert ann.get("/api/shares").json()["items"][0]["problem"] == "owner_lost_access"
    admin.put(f"/api/users/{env['ann_id']}/grants/{loc}", json={"level": "read"})
    assert v.get(base).status_code == 200
    # Sharing turned off for the location.
    assert admin.patch(f"/api/locations/{loc}", json={"sharing": False}).json()["sharing"] is False
    assert v.get(base).status_code == 404
    assert ann.post(f"/api/locations/{loc}/shares", json={"path": "a"}).json()["error"]["code"] == "sharing_off"


def test_listing_changing_and_deleting_shares(env):
    admin, ann, loc = env["admin"], env["ann"], env["loc"]
    mine = share(ann, loc, "top.txt", note="for the accountant")
    share(admin, loc, "d")
    assert [s["name"] for s in ann.get("/api/shares").json()["items"]] == ["top.txt"]
    assert ann.get("/api/shares", params={"all": "true"}).status_code == 403
    everyone = admin.get("/api/shares", params={"all": "true"}).json()["items"]
    assert sorted(s["name"] for s in everyone) == ["d", "top.txt"]
    by_path = ann.get("/api/shares", params={"location_id": loc, "path": "top.txt"}).json()["items"]
    assert [s["note"] for s in by_path] == ["for the accountant"]
    theirs = next(s for s in everyone if s["name"] == "d")
    assert ann.patch(f"/api/shares/{theirs['id']}", json={"note": "x"}).status_code == 404
    assert ann.delete(f"/api/shares/{theirs['id']}").status_code == 404
    assert ann.delete(f"/api/shares/{mine['id']}").status_code == 204
    assert env["visitor"]().get(f"/api/s/{mine['token']}").status_code == 404
    assert admin.delete(f"/api/shares/{theirs['id']}").status_code == 204
    # Only folders collect files, and it takes write access.
    assert ann.post(f"/api/locations/{loc}/shares", json={"path": "top.txt", "kind": "upload"}).status_code == 400
    assert ann.post(f"/api/locations/{loc}/shares", json={"path": "nowhere"}).status_code == 404


def upload(v, base, name, data: bytes, chunk=7):
    r = v.post(f"{base}/uploads", json={"name": name, "size": len(data)})
    if r.status_code != 201:
        return r
    started = r.json()
    if started["complete"]:
        return r
    offset = 0
    while offset < len(data):
        part = data[offset:offset + chunk]
        r = v.patch(f"{base}/uploads/{started['id']}", content=part, headers={"Upload-Offset": str(offset)})
        assert r.status_code == 200, r.text
        offset = r.json()["offset"]
    return r


def test_files_can_be_collected_into_a_folder(db, env, tree):
    ann, loc = env["ann"], env["loc"]
    made = share(ann, loc, "d", kind="upload", upload_limit_mb=1)
    base = f"/api/s/{made['token']}"
    v = env["visitor"]()
    info = v.get(base).json()
    assert info["kind"] == "upload" and info["name"] == "d" and info["entry"] is None
    assert info["upload_bytes_left"] == 1024 * 1024
    # Visitors cannot see what is in the folder.
    assert v.get(f"{base}/entries").status_code == 404
    assert v.get(f"{base}/download", params={"path": "four.TXT"}).status_code == 404
    r = upload(v, base, "report.pdf", b"%PDF-1.4 hello")
    assert r.json()["complete"] is True and r.json()["file"] == {"name": "report.pdf", "size": 14}
    assert (tree / "d/report.pdf").read_bytes() == b"%PDF-1.4 hello"
    # The same name again, or a name already there: a new name, nothing replaced.
    assert upload(v, base, "report.pdf", b"second").json()["file"]["name"] == "report (2).pdf"
    assert upload(v, base, "four.TXT", b"other").json()["file"]["name"] == "four (2).TXT"
    assert (tree / "d/four.TXT").read_bytes() == b"x" * 40
    # Empty files, and a name taken while the upload ran.
    assert upload(v, base, "empty.txt", b"").json()["file"] == {"name": "empty.txt", "size": 0}
    started = v.post(f"{base}/uploads", json={"name": "late.txt", "size": 3}).json()
    (tree / "d/late.txt").write_bytes(b"mine")
    r = v.patch(f"{base}/uploads/{started['id']}", content=b"abc", headers={"Upload-Offset": "0"})
    assert r.json()["file"]["name"] == "late (2).txt"
    assert (tree / "d/late.txt").read_bytes() == b"mine"
    # Bad names.
    for bad in ("../escape.txt", "a/b.txt", ".", ".dirhive-0123456789abcdef0123456789abcdef.part"):
        assert v.post(f"{base}/uploads", json={"name": bad, "size": 1}).status_code == 400, bad
    # In the index at once, and counted.
    with db.sessions() as s:
        names = set(s.scalars(select(Entry.name).where(Entry.location_id == loc, Entry.path.like("d/%"))))
    assert {"report.pdf", "report (2).pdf", "four (2).TXT", "empty.txt", "late (2).txt"} <= names
    listed = ann.get("/api/shares").json()["items"][0]
    assert listed["uploads"] == 5 and listed["uploaded_bytes"] == 14 + 6 + 5 + 0 + 3
    # The limit counts uploads in progress too.
    big = v.post(f"{base}/uploads", json={"name": "big.bin", "size": 1024 * 1024 - 100})
    assert big.status_code == 201
    r = v.post(f"{base}/uploads", json={"name": "more.bin", "size": 100})
    assert r.status_code == 413 and r.json()["error"]["code"] == "share_full"
    assert v.delete(f"{base}/uploads/{big.json()['id']}").status_code == 204
    assert v.post(f"{base}/uploads", json={"name": "more.bin", "size": 100}).status_code == 201
    # Signed-in upload routes do not reach a share's uploads, nor the other way round.
    with db.sessions() as s:
        some = s.scalar(select(UploadSession.id).where(UploadSession.share_id == made["id"]))
    assert ann.get(f"/api/locations/{loc}/uploads/{some}").status_code == 404
    mine = ann.post(f"/api/locations/{loc}/uploads", json={"path": "d/own.bin", "size": 5}).json()["id"]
    assert v.get(f"{base}/uploads/{mine}").status_code == 404
    # Deleting the link removes its unfinished uploads (ann's own stays).
    assert ann.delete(f"/api/shares/{made['id']}").status_code == 204
    with db.sessions() as s:
        assert s.scalar(select(UploadSession.id).where(UploadSession.share_id == made["id"])) is None
        own_temp = s.get(UploadSession, mine).temp_name
    assert [p.name for p in (tree / "d").iterdir() if p.name.startswith(".dirhive-")] == [own_temp]


def test_collecting_needs_write_access(db, env):
    admin, loc = env["admin"], env["loc"]
    made = share(env["ann"], loc, "d", kind="upload")
    admin.put(f"/api/users/{env['ann_id']}/grants/{loc}", json={"level": "read"})
    v = env["visitor"]()
    assert v.get(f"/api/s/{made['token']}").status_code == 404
    assert env["ann"].post(f"/api/locations/{loc}/shares", json={"path": "d", "kind": "upload"}).status_code == 403
