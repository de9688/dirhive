# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Share links: downloading without an account, passwords, limits, collecting files."""

import dataclasses
import io
import threading
import time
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


def test_a_share_cookie_of_any_bytes_is_a_wrong_cookie(db, env):
    """A cookie is whatever the other side sends. One with a byte outside ASCII in it was an
    error of the server (500), for anyone who had a link with a password."""
    made = share(env["ann"], env["loc"], "a", password="open sesame")
    v = env["visitor"]()
    for cookie in (b"dirhive_share=\xe9", b"dirhive_share=abc", "dirhive_share=\u00e9".encode()):
        r = v.get(f"/api/s/{made['token']}/download", params={"path": "one.bin"}, headers={"Cookie": cookie})
        assert r.status_code == 401, cookie


def test_the_password_of_a_link_is_guessed_from_one_ipv6_network_as_from_one_address(db, settings, env, monkeypatch):
    """Every address of a /64 belongs to whoever has one of them: counted one by one, the
    limit for an address was never reached."""
    from dirhive.api.routes import shares as routes

    monkeypatch.setattr(routes, "UNLOCK_MAX_FAILURES", 3)
    made = share(env["ann"], env["loc"], "a", password="open sesame")
    behind_proxy = create_app(dataclasses.replace(settings, trust_proxy_headers=True), db)
    with TestClient(behind_proxy) as v:
        def unlock(password, ip):
            return v.post(f"/api/s/{made['token']}/unlock", json={"password": password},
                          headers={"X-Forwarded-For": ip}).status_code

        assert [unlock(f"guess {i}", f"2001:db8:1:2::{i:x}") for i in range(1, 9)] == [401] * 3 + [429] * 5
        assert unlock("open sesame", "2001:db8:1:2:aaaa::1") == 429
        assert unlock("open sesame", "2001:db8:1:3::1") == 200  # another network is not held up
    with db.sessions() as s:
        rows = s.execute(select(AuditEvent.source, AuditEvent.outcome)
                         .where(AuditEvent.action == "share.unlock")).all()
    assert Counter(rows) == {("2001:db8:1:2::/64", "failure"): 3, ("2001:db8:1:2::/64", "blocked"): 1,
                             ("2001:db8:1:3::/64", "success"): 1}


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


def test_a_download_limit_counts_every_download_whatever_its_range_header(env, app, monkeypatch):
    from dirhive.api.routes import shares as routes

    ann = env["ann"]
    made = share(ann, env["loc"], "a/b/two.bin", max_downloads=6)
    base = f"/api/s/{made['token']}"

    def counted():
        return ann.get("/api/shares").json()["items"][0]["downloads"]

    v = env["visitor"]()
    # A Range header that is not followed gets all of the file, and so does one for its
    # last bytes when it has no more than that: each is a download.
    for header in ("x", "Bytes=0-", "bytes=0-5,7-9", "bytes=-999999999"):
        r = v.get(f"{base}/download", headers={"Range": header})
        assert r.status_code in (200, 206) and r.content == b"x" * 200, header
    assert counted() == 4
    # A later part goes on with a download this address began ...
    r = v.get(f"{base}/download", headers={"Range": "bytes=100-"})
    assert r.status_code == 206 and len(r.content) == 100 and counted() == 4
    assert v.get(f"{base}/download", headers={"Range": "bytes=500-"}).status_code == 416 and counted() == 4
    # ... and is a download of its own for an address that began none: all but the first
    # byte of a file is the file.
    with TestClient(app, client=("203.0.113.9", 4000)) as other:
        r = other.get(f"{base}/download", headers={"Range": "bytes=1-"})
        assert r.status_code == 206 and len(r.content) == 199 and counted() == 5
        assert other.get(f"{base}/download", headers={"Range": "bytes=150-"}).status_code == 206 and counted() == 5
    # Nor does it go on for ever.
    monkeypatch.setattr(routes, "RESUME_WINDOW", timedelta(0))
    assert v.get(f"{base}/download", headers={"Range": "bytes=100-"}).status_code == 206 and counted() == 6
    assert v.get(f"{base}/download", headers={"Range": "bytes=100-"}).json()["error"]["code"] == "share_used_up"

    # Without a limit, later parts are not counted, whoever asks.
    free = share(ann, env["loc"], "a/one.bin")
    with TestClient(app, client=("203.0.113.9", 4000)) as other:
        assert other.get(f"/api/s/{free['token']}/download", headers={"Range": "bytes=1-"}).status_code == 206
        assert other.get(f"/api/s/{free['token']}/download", headers={"Range": "x"}).status_code == 200
    assert [i["downloads"] for i in ann.get("/api/shares").json()["items"] if i["id"] == free["id"]] == [1]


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
    assert ann.get("/api/shares").json()["items"][0]["problem"] == "removed"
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
    # The same name again, or a name already there: kept under a new name, nothing
    # replaced. The answer gives the name that was sent: which names are taken is not
    # for a visitor to find out.
    assert upload(v, base, "report.pdf", b"second").json()["file"] == {"name": "report.pdf", "size": 6}
    started = v.post(f"{base}/uploads", json={"name": "four.TXT", "size": 5}).json()
    assert started["name"] == "four.TXT"
    assert v.get(f"{base}/uploads/{started['id']}").json()["name"] == "four.TXT"
    r = v.patch(f"{base}/uploads/{started['id']}", content=b"other", headers={"Upload-Offset": "0"})
    assert r.json()["file"] == {"name": "four.TXT", "size": 5}
    assert (tree / "d/four.TXT").read_bytes() == b"x" * 40 and (tree / "d/four (2).TXT").read_bytes() == b"other"
    assert (tree / "d/report (2).pdf").read_bytes() == b"second"
    (tree / "d/a folder").mkdir()
    assert upload(v, base, "a folder", b"not one").json()["file"]["name"] == "a folder"
    assert (tree / "d/a folder (2)").read_bytes() == b"not one"
    # Empty files, and a name taken while the upload ran.
    assert upload(v, base, "empty.txt", b"").json()["file"] == {"name": "empty.txt", "size": 0}
    started = v.post(f"{base}/uploads", json={"name": "late.txt", "size": 3}).json()
    (tree / "d/late.txt").write_bytes(b"mine")
    r = v.patch(f"{base}/uploads/{started['id']}", content=b"abc", headers={"Upload-Offset": "0"})
    assert r.json()["file"]["name"] == "late.txt" and (tree / "d/late (2).txt").read_bytes() == b"abc"
    assert (tree / "d/late.txt").read_bytes() == b"mine"
    # Bad names.
    for bad in ("../escape.txt", "a/b.txt", ".", ".dirhive-0123456789abcdef0123456789abcdef.part"):
        assert v.post(f"{base}/uploads", json={"name": bad, "size": 1}).status_code == 400, bad
    # In the index at once, and counted.
    with db.sessions() as s:
        names = set(s.scalars(select(Entry.name).where(Entry.location_id == loc, Entry.path.like("d/%"))))
    assert {"report.pdf", "report (2).pdf", "four (2).TXT", "a folder (2)", "empty.txt", "late (2).txt"} <= names
    listed = ann.get("/api/shares").json()["items"][0]
    assert listed["uploads"] == 6 and listed["uploaded_bytes"] == 14 + 6 + 5 + 7 + 0 + 3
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


def test_a_collecting_link_has_limits_and_many_uploads_begun_at_once_keep_to_them(db, env, app, tree, monkeypatch):
    from dirhive import shares as rules

    ann, loc = env["ann"], env["loc"]
    # A link made without limits gets some: anyone who has it can upload.
    made = share(ann, loc, "d", kind="upload")
    assert made["max_uploads"] == 1000 and made["upload_limit_bytes"] == 10 * 1024 ** 3
    info = env["visitor"]().get(f"/api/s/{made['token']}").json()
    assert info["uploads_left"] == 1000 and info["upload_bytes_left"] == 10 * 1024 ** 3
    none = share(ann, loc, "d", kind="upload", max_uploads=None, upload_limit_mb=None)
    assert none["max_uploads"] is None and none["upload_limit_bytes"] is None
    r = ann.post(f"/api/locations/{loc}/shares", json={"path": "a", "max_uploads": 5})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_share"

    # Files are counted, also empty ones, which take none of the bytes, and begun ones.
    made = share(ann, loc, "d", kind="upload", max_uploads=3, upload_limit_mb=1)
    base = f"/api/s/{made['token']}"
    v = env["visitor"]()
    for n in range(2):
        assert upload(v, base, f"empty{n}", b"").json()["complete"] is True
    begun = v.post(f"{base}/uploads", json={"name": "begun", "size": 10})
    assert begun.status_code == 201 and v.get(base).json()["uploads_left"] == 0
    r = v.post(f"{base}/uploads", json={"name": "one more", "size": 0})
    assert r.status_code == 413 and r.json()["error"]["code"] == "share_full"
    assert r.json()["error"]["details"] == {"files_left": 0}
    assert v.delete(f"{base}/uploads/{begun.json()['id']}").status_code == 204
    assert upload(v, base, "third", b"").json()["complete"] is True
    assert v.post(f"{base}/uploads", json={"name": "fourth", "size": 0}).status_code == 413
    assert [i["problem"] for i in ann.get("/api/shares").json()["items"] if i["id"] == made["id"]] == ["full"]
    assert sorted(p.name for p in (tree / "d").iterdir()) == ["empty0", "empty1", "four.TXT", "third"]
    assert ann.patch(f"/api/shares/{made['id']}", json={"max_uploads": 12}).json()["max_uploads"] == 12

    # Uploads that begin at the same moment: each must see what the others took.
    real = rules.pending_uploads

    def slow(s, share):
        found = real(s, share)
        time.sleep(0.2)  # the others get here meanwhile, unless one begins at a time
        return found

    monkeypatch.setattr(rules, "pending_uploads", slow)
    answers, together = [], threading.Barrier(8)

    def begin(n, size):
        with TestClient(app) as c:
            together.wait()
            answers.append(c.post(f"{base}/uploads", json={"name": f"big{n}", "size": size}).status_code)

    for size, fit in ((1024 * 1024, 1), (0, 8)):  # all of the space; then the files that are left
        answers.clear()
        threads = [threading.Thread(target=begin, args=(n, size)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(answers) == [201] * fit + [413] * (8 - fit), (size, answers)
    with db.sessions() as s:
        row = s.get(Share, made["id"])
        assert row.uploads == 11 and rules.pending_uploads(s, row) == (1024 * 1024, 1)


def test_which_names_are_taken_cannot_be_found_out_through_a_collecting_link(env, tree, monkeypatch):
    from dirhive.api.routes import shares as routes

    made = share(env["ann"], env["loc"], "d", kind="upload")
    base = f"/api/s/{made['token']}"
    v = env["visitor"]()
    (tree / "d/a folder").mkdir()
    answers = []
    for name in ("four.TXT", "nothing of that name.TXT", "a folder"):
        r = v.post(f"{base}/uploads", json={"name": name, "size": 1})
        assert r.status_code == 201, r.text
        status = v.get(f"{base}/uploads/{r.json()['id']}").json()
        assert v.delete(f"{base}/uploads/{r.json()['id']}").status_code == 204
        answers.append((r.json()["name"] == name, status["name"] == name, r.json()["complete"], status["offset"]))
    assert answers == [(True, True, False, 0)] * 3
    assert sorted(p.name for p in (tree / "d").iterdir()) == ["a folder", "four.TXT"]

    # The other name was taken as well when the file came to be put in place (another
    # upload of the same name ended at that moment): one more is tried, and nothing is told.
    real, tried = routes.free_name, []

    def taken_once(adapter, folder, name, is_dir):
        tried.append(name)
        return name if len(tried) == 1 else real(adapter, folder, name, is_dir)

    monkeypatch.setattr(routes, "free_name", taken_once)
    r = upload(v, base, "four.TXT", b"mine")
    assert r.status_code == 200 and r.json()["file"] == {"name": "four.TXT", "size": 4}, r.text
    assert tried == ["four.TXT", "four.TXT"] and (tree / "d/four (2).TXT").read_bytes() == b"mine"

    # Nor where the folder is: an error names no path of the location.
    for made, missing in ((share(env["ann"], env["loc"], "a/b"), "nothing here.bin"),):
        for url in ("download", "text", "thumb"):
            r = v.get(f"/api/s/{made['token']}/{url}", params={"path": missing})
            assert r.status_code == 404 and "a/b" not in r.text and "details" not in r.json()["error"], r.text
    r = env["ann"].get(f"/api/locations/{env['loc']}/download", params={"path": "a/b/nothing here.bin"})
    assert r.json()["error"]["details"] == {"path": "a/b/nothing here.bin"}  # someone who is signed in is


def test_a_link_does_not_pass_to_what_comes_to_be_at_its_path_later(db, env, settings, tree, monkeypatch):
    from dirhive import shares as rules

    admin, ann, loc = env["admin"], env["ann"], env["loc"]
    v = env["visitor"]()

    def state(made):
        row = next(i for i in ann.get("/api/shares").json()["items"] if i["id"] == made["id"])
        return row["problem"], row["path"], v.get(f"/api/s/{made['token']}").status_code

    # A shared folder goes to the trash, and somebody makes another one of its name.
    folder = share(ann, loc, "d")
    inside = share(ann, loc, "a/b/c")
    assert admin.post(f"/api/locations/{loc}/trash", json={"paths": ["d"]}).json()["results"][0]["ok"]
    assert state(folder) == ("removed", "d", 404)
    assert admin.post(f"/api/locations/{loc}/folders", json={"path": "d"}).status_code == 201
    r = admin.put(f"/api/locations/{loc}/upload", params={"path": "d/payroll.txt"}, content=b"secret")
    assert r.status_code == 201, r.text
    assert state(folder) == ("removed", "d", 404)
    assert v.get(f"/api/s/{folder['token']}/download", params={"path": "payroll.txt"}).status_code == 404
    # The new folder moves on: the old link is not its link, and stays behind.
    assert admin.post(f"/api/locations/{loc}/rename", json={"path": "d", "name": "d2"}).status_code == 200
    assert state(folder) == ("removed", "d", 404)
    # Another folder is renamed to the name: not what was shared either.
    assert admin.post(f"/api/locations/{loc}/rename", json={"path": "d2", "name": "d"}).status_code == 200
    assert state(folder) == ("removed", "d", 404)
    # Its owner can say that the link is to share what is there now, when something is.
    assert ann.patch(f"/api/shares/{folder['id']}", json={"relink": True}).json()["problem"] is None
    assert v.get(f"/api/s/{folder['token']}/download", params={"path": "payroll.txt"}).content == b"secret"
    with db.sessions() as s:  # it is written down who did
        event = s.scalars(select(AuditEvent).where(AuditEvent.action == "share.update")
                          .order_by(AuditEvent.id.desc())).first()
        assert event.username == "ann" and event.details == {"changed": [], "relinked_to": "d"}
    assert admin.post(f"/api/locations/{loc}/trash", json={"paths": ["d"]}).json()["results"][0]["ok"]
    r = ann.patch(f"/api/shares/{folder['id']}", json={"relink": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "missing"

    # What was in a folder that went to the trash is lost with it, and back with it;
    # the link of something else that was at the same path before is not.
    assert admin.post(f"/api/locations/{loc}/trash", json={"paths": ["a"]}).json()["results"][0]["ok"]
    assert state(inside) == ("removed", "a/b/c", 404)
    listed = admin.get(f"/api/locations/{loc}/trash").json()["items"]  # the last deleted first
    assert [i["original_path"] for i in listed] == ["a", "d", "d"]
    assert admin.post(f"/api/locations/{loc}/trash/{listed[0]['id']}/restore").status_code == 200
    Worker(db, settings).run_until_idle()
    assert state(inside) == (None, "a/b/c", 200)
    # The folder the link was first of comes back: the link is of the other one since.
    assert admin.post(f"/api/locations/{loc}/trash/{listed[2]['id']}/restore").status_code == 200
    Worker(db, settings).run_until_idle()
    assert state(folder) == ("removed", "d", 404)
    assert admin.post(f"/api/locations/{loc}/rename", json={"path": "d", "name": "the first d"}).status_code == 200
    assert admin.post(f"/api/locations/{loc}/trash/{listed[1]['id']}/restore").status_code == 200
    Worker(db, settings).run_until_idle()
    assert state(folder) == (None, "d", 200)
    assert v.get(f"/api/s/{folder['token']}/download", params={"path": "payroll.txt"}).content == b"secret"

    # Found gone by an index run, and something of the same name found by a later one.
    file = share(ann, loc, "top.txt")
    (tree / "top.txt").unlink()
    (tree / "a/b/c").rename(tree / "elsewhere")
    admin.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    assert state(file) == ("removed", "top.txt", 404) and state(inside) == ("removed", "a/b/c", 404)
    (tree / "top.txt").write_bytes(b"another file")
    (tree / "a/b/c").mkdir()
    admin.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    assert state(file) == ("removed", "top.txt", 404) and state(inside) == ("removed", "a/b/c", 404)
    assert ann.patch(f"/api/shares/{file['id']}", json={"relink": True}).json()["lost_at"] is None

    # A file put in the place of a shared file is its new version: the link stays.
    r = admin.put(f"/api/locations/{loc}/upload", params={"path": "top.txt", "overwrite": "true"}, content=b"v2")
    assert r.status_code == 201, r.text
    assert state(file) == (None, "top.txt", 200) and v.get(f"/api/s/{file['token']}/download").content == b"v2"
    assert admin.post(f"/api/locations/{loc}/trash", json={"paths": ["top.txt"]}).json()["results"][0]["ok"]
    r = admin.put(f"/api/locations/{loc}/upload", params={"path": "top.txt"}, content=b"v3")
    assert r.status_code == 201 and v.get(f"/api/s/{file['token']}/download").content == b"v3"
    # Not when it comes later: then it is another file.
    monkeypatch.setattr(rules, "REPLACE_WINDOW", timedelta(0))
    assert admin.post(f"/api/locations/{loc}/trash", json={"paths": ["top.txt"]}).json()["results"][0]["ok"]
    time.sleep(0.01)
    assert admin.put(f"/api/locations/{loc}/upload", params={"path": "top.txt"}, content=b"v4").status_code == 201
    assert state(file) == ("removed", "top.txt", 404)


def test_a_file_an_archive_replaces_keeps_its_link(db, env, settings, tree):
    admin, ann, loc = env["admin"], env["ann"], env["loc"]
    with zipfile.ZipFile(tree / "new.zip", "w") as z:
        z.writestr("a/one.bin", b"from the archive")
        z.writestr("a/b/two.bin", b"this one too")
    admin.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    links = [share(ann, loc, path) for path in ("a/one.bin", "a/b/two.bin", "new.zip")]
    r = admin.post(f"/api/locations/{loc}/extract",
                   json={"path": "new.zip", "into_folder": False, "on_conflict": "replace", "trash_source": True})
    assert r.status_code == 202, r.text
    Worker(db, settings).run_until_idle()
    assert admin.get(f"/api/jobs/{r.json()['id']}").json()["state"] == "succeeded"
    v = env["visitor"]()
    assert v.get(f"/api/s/{links[0]['token']}/download").content == b"from the archive"
    assert v.get(f"/api/s/{links[1]['token']}/download").content == b"this one too"
    # The archive itself went to the trash: that link is of nothing now.
    assert v.get(f"/api/s/{links[2]['token']}").status_code == 404
    listed = {i["path"]: i["problem"] for i in ann.get("/api/shares").json()["items"]}
    assert listed == {"a/one.bin": None, "a/b/two.bin": None, "new.zip": "removed"}


def test_collecting_needs_write_access(db, env):
    admin, loc = env["admin"], env["loc"]
    made = share(env["ann"], loc, "d", kind="upload")
    admin.put(f"/api/users/{env['ann_id']}/grants/{loc}", json={"level": "read"})
    v = env["visitor"]()
    assert v.get(f"/api/s/{made['token']}").status_code == 404
    assert env["ann"].post(f"/api/locations/{loc}/shares", json={"path": "d", "kind": "upload"}).status_code == 403
