# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
import dataclasses
import json
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from dirhive.api import create_app, deps
from dirhive.indexer import Indexer
from dirhive.jobs import Worker
from dirhive.models import AuditEvent, Entry, TrashItem
from dirhive.storage.local import LocalStorage

from conftest import PASSWORD, add_user


@pytest.fixture
def setup(db, settings, tree):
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
    admin.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    yield admin, loc, login
    for c in clients:
        c.close()


def snapshot(db, loc):
    with db.sessions() as s:
        return {e.path: (e.kind, e.size, e.tree_files, e.tree_dirs)
                for e in s.scalars(select(Entry).where(Entry.location_id == loc))}


def totals_match_a_full_reindex(db, loc, root):
    before = snapshot(db, loc)
    Indexer(db.sessions, loc, LocalStorage(str(root))).run()
    assert snapshot(db, loc) == before


def test_downloads_in_progress_keep_no_database_connection(db, setup, tree):
    """A download takes as long as its client likes. Each kept a connection of the pool until
    its last byte had gone, and with all of them out every other request waited, then failed."""
    import asyncio

    admin, loc, _ = setup
    (tree / "movie.bin").write_bytes(b"m" * 3_000_000)
    cookie = "; ".join(f"{k}={v}" for k, v in admin.cookies.items())

    async def get(path: str, query: str = "", gate=None, started=None) -> dict:
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
                 "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": query.encode(),
                 "root_path": "", "client": ("127.0.0.1", 5), "server": ("t", 80),
                 "headers": [(b"host", b"t"), (b"cookie", cookie.encode())]}
        got = {"bytes": 0}

        async def receive():
            await asyncio.Event().wait()

        async def send(message):
            if message["type"] == "http.response.start":
                got["status"] = message["status"]
                return
            got["bytes"] += len(message.get("body", b""))
            if gate is not None and message.get("more_body"):
                started.set()
                await gate.wait()  # a client that reads no further for now

        await admin.app(scope, receive, send)
        return got

    async def main():
        gate, slow = asyncio.Event(), []
        for _ in range(10):
            started = asyncio.Event()
            slow.append(asyncio.create_task(get(f"/api/locations/{loc}/download", "path=movie.bin", gate, started)))
            await started.wait()
        in_use = db.engine.pool.checkedout()
        other = await get("/api/locations")
        gate.set()
        return in_use, other, await asyncio.gather(*slow)

    in_use, other, done = asyncio.run(main())
    assert in_use == 0 and other["status"] == 200
    assert [(d["status"], d["bytes"]) for d in done] == [(200, 3_000_000)] * 10
    assert db.engine.pool.checkedout() == 0


def test_upload_new_and_replace(db, setup, tree):
    admin, loc, _ = setup
    url = f"/api/locations/{loc}/upload"
    r = admin.put(url, params={"path": "a/new.bin"}, content=b"n" * 1234)
    assert r.status_code == 201 and r.json()["size"] == 1234
    assert (tree / "a" / "new.bin").read_bytes() == b"n" * 1234
    assert admin.put(url, params={"path": "a/new.bin"}, content=b"x").json()["error"]["code"] == "already_exists"
    r = admin.put(url, params={"path": "a/new.bin", "overwrite": "true"}, content=b"y" * 10)
    assert r.status_code == 201 and (tree / "a" / "new.bin").read_bytes() == b"y" * 10
    assert admin.put(url, params={"path": "a"}, content=b"x").json()["error"]["code"] == "is_a_directory"
    assert admin.put(url, params={"path": "../x"}, content=b"x").json()["error"]["code"] == "invalid_path"
    big = admin.put(url, params={"path": "big.bin"}, content=b"z" * (3 * 1024 * 1024 + 5))
    assert big.status_code == 201 and big.json()["size"] == 3 * 1024 * 1024 + 5
    assert not [p for p in tree.rglob("*.part")]
    assert snapshot(db, loc)["a"][1:3] == (610, 4)
    totals_match_a_full_reindex(db, loc, tree)


def test_a_replaced_upload_goes_to_the_trash(db, setup, tree):
    admin, loc, login = setup
    uid = add_user(db, "writer")
    admin.put(f"/api/users/{uid}/grants/{loc}", json={"level": "write"})
    writer = login("writer")
    os.chmod(tree / "top.txt", 0o750)
    url = f"/api/locations/{loc}/upload"
    r = writer.put(url, params={"path": "top.txt", "overwrite": "true"}, content=b"the new version")
    assert r.status_code == 201 and (tree / "top.txt").read_bytes() == b"the new version"
    assert (tree / "top.txt").stat().st_mode & 0o777 == 0o750  # a replaced file keeps its permissions
    # The old version can be restored, and only someone who manages the location can delete it.
    items = admin.get(f"/api/locations/{loc}/trash").json()["items"]
    assert [(t["original_path"], t["kind"], t["size"], t["files"]) for t in items] == [("top.txt", "file", 10, 1)]
    with db.sessions() as s:
        item = s.get(TrashItem, items[0]["id"])
        assert (tree / item.trash_path).read_bytes() == b"x" * 10
        event = s.scalars(select(AuditEvent).where(AuditEvent.action == "file.upload")).all()[-1]
        assert event.details["trash_id"] == item.id
    assert writer.delete(f"/api/locations/{loc}/trash/{items[0]['id']}").status_code == 403
    # Nothing to keep: a new name, and an empty file.
    assert writer.put(url, params={"path": "fresh.txt", "overwrite": "true"}, content=b"1").status_code == 201
    (tree / "empty.txt").write_bytes(b"")
    assert writer.put(url, params={"path": "empty.txt", "overwrite": "true"}, content=b"2").status_code == 201
    assert len(admin.get(f"/api/locations/{loc}/trash").json()["items"]) == 1
    assert snapshot(db, loc)["top.txt"][:2] == ("file", 15)
    totals_match_a_full_reindex(db, loc, tree)


def test_upload_limit(db, settings, tree):
    limited = dataclasses.replace(settings, max_upload_bytes=100)
    app = create_app(limited, db)
    add_user(db, "admin", admin=True)
    c = TestClient(app)
    signed_in = c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
    c.headers["X-CSRF-Token"] = signed_in.json()["csrf_token"]
    loc = c.post("/api/locations", json={"name": "m", "root": str(tree)}).json()["id"]
    r = c.put(f"/api/locations/{loc}/upload", params={"path": "x.bin"}, content=b"x" * 101)
    assert r.status_code == 413 and not (tree / "x.bin").exists()
    assert not [p for p in tree.rglob("*.part")]


def test_a_body_that_is_no_upload_may_be_so_large_and_no_larger(db, setup, tree, monkeypatch):
    """A JSON body was read whole into memory and made into objects whatever its size,
    before anyone had looked at who sent it: one request could take all the memory."""
    admin, loc, _ = setup
    monkeypatch.setattr(deps, "MAX_BODY", 2000)
    anonymous = TestClient(admin.app)
    big = json.dumps({"username": "admin", "password": "x" * 3000}).encode()
    as_json = {"Content-Type": "application/json"}
    r = anonymous.post("/api/auth/login", content=big, headers=as_json)
    assert r.status_code == 413 and r.json()["error"]["code"] == "too_large", r.text
    r = anonymous.post("/api/auth/login", content=iter([big[:1500], big[1500:]]), headers=as_json)  # no length
    assert r.status_code == 413 and r.json()["error"]["code"] == "too_large", r.text
    r = admin.post(f"/api/locations/{loc}/trash", json={"paths": ["a/one.bin", "x" * 3000]})
    assert r.status_code == 413 and (tree / "a" / "one.bin").exists()
    small = anonymous.post("/api/auth/login", json={"username": "admin", "password": "x" * 100})
    assert small.status_code == 401
    # A body nobody asked for breaks no answer.
    r = admin.request("GET", f"/api/locations/{loc}/download", params={"path": "top.txt"}, content=big)
    assert r.status_code == 200 and r.content == (tree / "top.txt").read_bytes()

    # Uploads go to disk a piece at a time and have their own limit: in one request, in
    # parts, to a share link, and over WebDAV.
    data = os.urandom(5000)
    r = admin.put(f"/api/locations/{loc}/upload", params={"path": "one.bin"}, content=data)
    assert r.status_code == 201 and (tree / "one.bin").read_bytes() == data
    started = admin.post(f"/api/locations/{loc}/uploads", json={"path": "parts.bin", "size": 5000}).json()
    r = admin.patch(f"/api/locations/{loc}/uploads/{started['id']}", content=data, headers={"Upload-Offset": "0"})
    assert r.status_code == 200 and (tree / "parts.bin").read_bytes() == data
    link = admin.post(f"/api/locations/{loc}/shares", json={"path": "d", "kind": "upload"}).json()
    started = anonymous.post(f"/api/s/{link['token']}/uploads", json={"name": "shared.bin", "size": 5000}).json()
    r = anonymous.patch(f"/api/s/{link['token']}/uploads/{started['id']}", content=data,
                        headers={"Upload-Offset": "0"})
    assert r.status_code == 200 and (tree / "d" / "shared.bin").read_bytes() == data
    token = admin.post("/api/auth/tokens", json={"name": "laptop", "scope": "dav"}).json()["token"]
    r = anonymous.put("/dav/media/dav.bin", content=data, auth=("admin", token))
    assert r.status_code == 201 and (tree / "dav.bin").read_bytes() == data


def test_folder_rename_move_trash_restore_purge(db, setup, tree):
    admin, loc, _ = setup
    base = f"/api/locations/{loc}"
    assert admin.post(f"{base}/folders", json={"path": "d/sub"}).status_code == 201
    assert admin.post(f"{base}/folders", json={"path": "d/sub"}).json()["error"]["code"] == "already_exists"

    r = admin.post(f"{base}/rename", json={"path": "a/b", "name": "renamed"})
    assert r.status_code == 200 and r.json()["path"] == "a/renamed"
    snap = snapshot(db, loc)
    assert "a/renamed/c/three.bin" in snap and "a/b" not in snap
    assert admin.post(f"{base}/rename", json={"path": "a/one.bin", "name": "x/y"}).status_code == 400

    r = admin.post(f"{base}/move", json={"paths": ["a/renamed", "top.txt", "nope", "../etc"], "target": "d/sub"})
    results = {x["path"]: x for x in r.json()["results"]}
    assert results["a/renamed"]["ok"] and results["top.txt"]["ok"]
    assert results["nope"]["error"]["code"] == "not_found"
    assert results["../etc"]["error"]["code"] == "invalid_path"
    assert (tree / "d" / "sub" / "renamed" / "c" / "three.bin").exists()
    snap = snapshot(db, loc)
    assert snap["d"][1:] == (40 + 500 + 10, 4, 3) and snap["a"][1:] == (100, 1, 0)
    totals_match_a_full_reindex(db, loc, tree)

    r = admin.post(f"{base}/trash", json={"paths": ["d/sub/renamed", "d/four.TXT"]})
    assert all(x["ok"] for x in r.json()["results"])
    assert not (tree / "d" / "sub" / "renamed").exists()
    trash = admin.get(f"{base}/trash").json()["items"]
    assert {(t["original_path"], t["kind"], t["size"], t["files"]) for t in trash} == {
        ("d/sub/renamed", "dir", 500, 2), ("d/four.TXT", "file", 40, 1)}
    assert snapshot(db, loc)[""][1:] == (110, 2, 3)
    totals_match_a_full_reindex(db, loc, tree)

    folder = next(t for t in trash if t["kind"] == "dir")
    r = admin.post(f"{base}/trash/{folder['id']}/restore")
    assert r.status_code == 200 and r.json()["job"]["params"]["path"] == "d/sub/renamed"
    Worker(db, settings_of(admin)).run_until_idle()
    assert snapshot(db, loc)["d/sub/renamed/c/three.bin"][1] == 300
    totals_match_a_full_reindex(db, loc, tree)

    (tree / "d" / "four.TXT").write_bytes(b"new")  # something took the old name
    file_item = next(t for t in trash if t["kind"] == "file")
    assert admin.post(f"{base}/trash/{file_item['id']}/restore").json()["error"]["code"] == "already_exists"
    assert admin.delete(f"{base}/trash/{file_item['id']}").status_code == 204
    assert admin.get(f"{base}/trash").json()["items"] == []
    assert list((tree / ".dirhive" / "trash").iterdir()) == []


def settings_of(client):
    return client.app.state.settings


def test_write_access_is_required(db, setup, tree):
    admin, loc, login = setup
    uid = add_user(db, "viewer")
    admin.put(f"/api/users/{uid}/grants/{loc}", json={"level": "read"})
    viewer = login("viewer")
    base = f"/api/locations/{loc}"
    assert viewer.post(f"{base}/folders", json={"path": "x"}).status_code == 403
    assert viewer.put(f"{base}/upload", params={"path": "x.bin"}, content=b"x").status_code == 403
    assert viewer.post(f"{base}/trash", json={"paths": ["top.txt"]}).status_code == 403
    assert viewer.post(f"{base}/index", json={"path": "a"}).status_code == 403
    admin.put(f"/api/users/{uid}/grants/{loc}", json={"level": "write"})
    assert viewer.post(f"{base}/index", json={"path": "a"}).status_code == 202
    assert viewer.post(f"{base}/index").status_code == 403  # a full index needs manage
    trashed = viewer.post(f"{base}/trash", json={"paths": ["top.txt"]}).json()["results"][0]
    assert viewer.delete(f"{base}/trash/{trashed['trash_id']}").status_code == 403  # emptying needs manage
    assert not (tree / "top.txt").exists()


def test_an_index_run_without_the_disk_fails_and_keeps_the_index(db, setup, tree, tmp_path):
    admin, loc, _ = setup
    before = snapshot(db, loc)
    # The disk drops out: what is left at the path is the empty folder it was mounted on.
    os.rename(tree, tmp_path / "the-disk")
    os.mkdir(tree)
    r = admin.post(f"/api/locations/{loc}/index")
    Worker(db, settings_of(admin)).run_until_idle()
    job = admin.get(f"/api/jobs/{r.json()['job']['id']}").json()
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "another_folder", job
    assert snapshot(db, loc) == before
    # Only the whole location is indexed "all the same", and only when that is asked for.
    r = admin.post(f"/api/locations/{loc}/index", json={"accept_empty": True})
    assert r.json()["job"]["params"] == {"location_id": loc, "accept_empty": True}
    Worker(db, settings_of(admin)).run_until_idle()
    assert admin.get(f"/api/jobs/{r.json()['job']['id']}").json()["state"] == "succeeded"
    assert set(snapshot(db, loc)) == {""}


def test_refresh_one_folder(db, setup, tree):
    admin, loc, _ = setup
    (tree / "a" / "b" / "outside-change.bin").write_bytes(b"o" * 50)
    r = admin.post(f"/api/locations/{loc}/index", json={"path": "a/b"})
    assert r.status_code == 202 and r.json()["job"]["params"] == {"location_id": loc, "path": "a/b"}
    Worker(db, settings_of(admin)).run_until_idle()
    snap = snapshot(db, loc)
    assert "a/b/outside-change.bin" in snap and snap[""][1:3] == (700, 6)
    assert admin.post(f"/api/locations/{loc}/index", json={"path": "nope"}).status_code == 404
    folders = admin.get(f"/api/locations/{loc}/entries", params={"dirs_only": "true"}).json()["items"]
    assert [f["name"] for f in folders] == ["a", "d"]


def test_web_interface_is_served(db, settings, tmp_path):
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True)
    (web / "index.html").write_text("<!doctype html><title>DirHive</title>")
    (web / "assets" / "app-1234.js").write_text("console.log(1)")
    (web / "favicon.svg").write_text("<svg/>")
    c = TestClient(create_app(dataclasses.replace(settings, web_dir=web), db))
    for page in ("/", "/files/1/a/b", "/admin/users"):
        r = c.get(page)
        assert r.status_code == 200 and "<title>DirHive</title>" in r.text
    asset = c.get("/assets/app-1234.js")
    assert asset.status_code == 200 and "immutable" in asset.headers["cache-control"]
    assert c.get("/favicon.svg").text == "<svg/>"
    assert c.get("/api/nope").json()["error"]["code"] == "not_found"
    assert c.get("/api/health").json()["status"] == "ok"
    # Monitoring tools ask with HEAD, which was answered 405: the same answer without the page.
    for page in ("/", "/files/1/a/b", "/favicon.svg", "/assets/app-1234.js"):
        r = c.head(page)
        assert r.status_code == 200 and r.content == b"", page
        assert r.headers["content-length"] == c.get(page).headers["content-length"]
    assert c.head("/api/health").status_code == 200
    # Nothing else changed: the API does not take HEAD, and a page only GET and HEAD.
    assert [c.head(p).status_code for p in ("/api/nope", "/api/auth/me", "/api/jobs")] == [405] * 3
    assert c.post("/").status_code == 405 and c.head("/api/nope").headers["allow"] == "GET"


def test_path_limits(db, setup):
    """Moving and trashing take 1,000 paths a request; copying, a job, 10,000."""
    c, loc, _ = setup
    many = [f"x{i}" for i in range(1001)]
    assert c.post(f"/api/locations/{loc}/trash", json={"paths": many}).status_code == 422
    assert c.post(f"/api/locations/{loc}/move", json={"paths": many, "target": ""}).status_code == 422
    r = c.post(f"/api/locations/{loc}/copy", json={"paths": [f"x{i}" for i in range(10_001)], "target": ""})
    assert r.status_code == 422
    r = c.post(f"/api/locations/{loc}/copy", json={"paths": many, "target": ""})
    assert r.status_code != 422, r.text
