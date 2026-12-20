# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
import dataclasses

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from dirhive.api import create_app
from dirhive.indexer import Indexer
from dirhive.jobs import Worker
from dirhive.models import Entry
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
