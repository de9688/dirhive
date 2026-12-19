# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Choosing a location's folder on the server: allowed folders, browsing, moving a location."""

import dataclasses
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from dirhive import roots
from dirhive.api import create_app
from dirhive.api.routes import locations as location_routes
from dirhive.config import Settings, parse_allowed_roots
from dirhive.jobs import QUEUED, Worker
from dirhive.models import Entry, Job, Location, UploadSession
from dirhive.preview import thumb_dir
from dirhive.roots import RootError, check_root

from conftest import PASSWORD, add_location, add_user


# -- the setting --------------------------------------------------------------------------


def test_allowed_roots_are_parsed_like_path(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    env = {"DIRHIVE_DATA_DIR": str(tmp_path / "data"),
           "DIRHIVE_ALLOWED_ROOTS": f"/srv::{tmp_path / 'link'}:/srv: /mnt "}
    settings = Settings.from_env(env)
    assert settings.allowed_roots == (Path("/srv"), tmp_path / "real", Path("/mnt"))
    assert Settings.from_env({"DIRHIVE_DATA_DIR": str(tmp_path)}).allowed_roots == ()
    assert Settings.from_env({"DIRHIVE_DATA_DIR": str(tmp_path), "DIRHIVE_ALLOWED_ROOTS": ""}).allowed_roots == ()


def test_a_relative_allowed_root_is_a_startup_error(tmp_path):
    with pytest.raises(ValueError, match=r"DIRHIVE_ALLOWED_ROOTS.*srv/files"):
        Settings.from_env({"DIRHIVE_DATA_DIR": str(tmp_path), "DIRHIVE_ALLOWED_ROOTS": "/mnt:srv/files"})
    with pytest.raises(ValueError):
        parse_allowed_roots("relative")


# -- check_root ---------------------------------------------------------------------------


def _reason(settings, db, raw, **kw):
    with db.sessions() as s, pytest.raises(RootError) as caught:
        check_root(settings, s, raw, **kw)
    return caught.value


def test_check_root_says_why(db, settings, tmp_path):
    srv = tmp_path / "srv"
    (srv / "files" / "sub").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    (srv / "file.txt").write_text("x")
    limited = dataclasses.replace(settings, allowed_roots=(srv,))
    assert _reason(limited, db, "srv/files").reason == "not_absolute"
    assert _reason(limited, db, str(srv / "missing")).reason == "not_found"
    assert _reason(limited, db, str(srv / "file.txt")).reason == "not_found"
    error = _reason(limited, db, str(tmp_path / "outside"))
    assert error.reason == "not_allowed" and str(srv) in str(error)
    assert _reason(settings, db, str(tmp_path)).reason == "data_dir"  # contains data/
    settings.data_dir.mkdir()
    assert _reason(settings, db, str(settings.data_dir)).reason == "data_dir"

    location = add_location(db, srv / "files")
    assert _reason(limited, db, str(srv / "files" / "sub")).reason == "overlap"
    assert _reason(limited, db, str(srv)).reason == "overlap"
    with db.sessions() as s:  # its own folder does not count when it is the one changed
        assert check_root(limited, s, str(srv / "files" / "sub"), exclude_id=location) == \
            str(srv / "files" / "sub")
        assert check_root(limited, s, f" {tmp_path}/srv/../srv/files ", exclude_id=location) == \
            str(srv / "files")


def test_not_readable_names_the_account_and_the_owner(db, settings, tmp_path, monkeypatch):
    """Runs as root too: the permission test is faked."""
    folder = tmp_path / "folder"
    folder.mkdir()
    folder.chmod(0o750)
    monkeypatch.setattr(roots, "readable", lambda path: path != str(folder))
    error = _reason(settings, db, str(folder))
    assert error.reason == "not_readable"
    st = folder.stat()
    assert f"owned by {roots._account(st.st_uid)}, mode 0750" in str(error)
    assert f"DirHive runs as {roots.server_account()}" in str(error)
    assert f"chown -R {os.getuid()}:{os.getgid()} {folder}" in str(error)
    assert f"gid {os.getgid()}" in roots.server_account()


def test_check_root_explains_an_unreadable_folder(db, settings, tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root can read every folder")
    closed = tmp_path / "closed"
    closed.mkdir()
    closed.chmod(0)
    try:
        error = _reason(settings, db, str(closed))
        assert error.reason == "not_readable"
        message = str(error)
        assert f"uid {os.getuid()}" in message and "mode 0000" in message and "chown -R" in message
        (tmp_path / "open").mkdir()
        closed.chmod(0o600)  # readable but cannot be entered
        assert _reason(settings, db, str(closed)).reason == "not_readable"
    finally:
        closed.chmod(0o700)


# -- the API ------------------------------------------------------------------------------


@pytest.fixture
def site(db, settings, tmp_path):
    """A way to start the app with some allowed roots, signed in as an administrator."""
    add_user(db, "admin", admin=True)
    clients = []

    def start(allowed=(), username="admin"):
        app = create_app(dataclasses.replace(settings, allowed_roots=tuple(allowed)), db)
        c = TestClient(app)
        clients.append(c)
        r = c.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        assert r.status_code == 200, r.text
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        c.settings = app.state.settings
        return c

    yield start
    for c in clients:
        c.close()


def _browse(client, path="", **params):
    return client.get("/api/locations/server-folders", params={"path": path, **params})


def test_browse_lists_the_allowed_roots_first(site, tmp_path):
    srv, mnt = tmp_path / "srv", tmp_path / "mnt"
    srv.mkdir()
    mnt.mkdir()
    admin = site([srv, mnt, tmp_path / "missing"])
    r = _browse(admin)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["path"] == "" and body["parent"] is None and body["truncated"] is False
    assert body["allowed_roots"] == [str(srv), str(mnt), str(tmp_path / "missing")]
    assert [f["path"] for f in body["folders"]] == [str(srv), str(mnt)]  # missing ones are left out
    assert body["current"]["usable"] is False


def test_browse_without_a_limit_starts_at_the_top(site):
    body = _browse(site()).json()
    assert body["path"] == "/" and body["parent"] is None and body["allowed_roots"] == []
    assert any(f["path"] == "/tmp" or f["name"] == "tmp" for f in body["folders"])


def test_browse_lists_folders_with_what_can_be_done(db, site, tmp_path):
    srv = tmp_path / "srv"
    for name in ("Media", "b-used", "c-holder/inner", ".hidden", "apps"):
        (srv / name).mkdir(parents=True)
    (srv / "file.txt").write_text("not a folder")
    (tmp_path / "outside").mkdir()
    (srv / "to-outside").symlink_to(tmp_path / "outside")
    (srv / "to-media").symlink_to(srv / "Media")
    location = add_location(db, srv / "b-used", name="Used")
    inner = add_location(db, srv / "c-holder" / "inner", name="Inner")
    admin = site([srv])
    body = _browse(admin, str(srv)).json()
    assert body["path"] == str(srv) and body["parent"] is None  # an allowed root
    assert [f["name"] for f in body["folders"]] == [".hidden", "apps", "b-used", "c-holder", "Media", "to-media"]
    by_name = {f["name"]: f for f in body["folders"]}
    assert by_name["b-used"]["location"] == {"id": location, "name": "Used"}
    assert by_name["b-used"]["inside_location"] is False
    assert by_name["c-holder"]["location"] is None and by_name["c-holder"]["inside_location"] is True
    assert by_name["apps"] == {"name": "apps", "path": str(srv / "apps"), "readable": True,
                               "writable": True, "location": None, "inside_location": False}
    assert by_name["to-media"]["path"] == str(srv / "to-media")
    assert body["current"] == {"readable": True, "writable": True, "usable": False, "reason": "overlap"}

    inside = _browse(admin, str(srv / "c-holder" / "inner")).json()
    assert inside["parent"] == str(srv / "c-holder") and inside["current"]["reason"] == "overlap"
    mine = _browse(admin, str(srv / "c-holder" / "inner"), exclude_id=inner).json()
    assert mine["current"]["usable"] is True and mine["current"]["reason"] is None
    apps = _browse(admin, str(srv / "apps")).json()
    assert apps["folders"] == [] and apps["parent"] == str(srv) and apps["current"]["usable"] is True


def test_browse_refuses_what_is_outside_or_missing(db, site, tmp_path):
    srv = tmp_path / "srv"
    srv.mkdir()
    (srv / "file.txt").write_text("x")
    admin = site([srv])
    for path, reason in ((str(tmp_path), "not_allowed"), (str(srv / "missing"), "not_found"),
                         (str(srv / "file.txt"), "not_found"), ("relative/path", "not_absolute"),
                         (f"{srv}/../", "not_allowed")):
        r = _browse(admin, path)
        assert r.status_code == 400, path
        error = r.json()["error"]
        assert error["code"] == "invalid_root" and error["details"] == {"reason": reason}, path

    add_user(db, "bob")
    bob = site([srv], username="bob")
    assert _browse(bob, str(srv)).status_code == 403


def test_browse_shows_unreadable_folders_and_refuses_to_open_them(site, tmp_path, monkeypatch):
    srv = tmp_path / "srv"
    (srv / "closed").mkdir(parents=True)
    closed = str(srv / "closed")
    if os.geteuid() == 0:  # root can read every folder: fake it
        monkeypatch.setattr(location_routes, "readable", lambda path: path != closed)
    (srv / "closed").chmod(0)
    try:
        admin = site([srv])
        folders = _browse(admin, str(srv)).json()["folders"]
        assert folders[0]["name"] == "closed" and folders[0]["readable"] is False
        r = _browse(admin, closed)
        assert r.status_code == 400 and r.json()["error"]["details"] == {"reason": "not_readable"}
        assert "DirHive runs as" in r.json()["error"]["message"]
    finally:
        (srv / "closed").chmod(0o700)


def test_browse_lists_at_most_the_limit(site, tmp_path, monkeypatch):
    srv = tmp_path / "srv"
    for name in ("d", "B", "a", "C"):
        (srv / name).mkdir(parents=True)
    monkeypatch.setattr(location_routes, "SERVER_FOLDERS_LIMIT", 3)
    body = _browse(site([srv]), str(srv)).json()
    assert [f["name"] for f in body["folders"]] == ["a", "B", "C"] and body["truncated"] is True


# -- changing a location's folder ----------------------------------------------------------


def _new_location(admin, root, name="media"):
    r = admin.post("/api/locations", json={"name": name, "root": str(root)})
    assert r.status_code == 201, r.text
    return r.json()


def _run_jobs(db, admin):
    Worker(db, admin.settings).run_until_idle()


def test_root_writable_is_shown_to_administrators(db, site, tmp_path):
    (tmp_path / "files").mkdir()
    admin = site()
    location = _new_location(admin, tmp_path / "files")
    assert location["root_writable"] is True
    if os.geteuid() != 0:
        (tmp_path / "files").chmod(0o500)
        try:
            assert admin.get(f"/api/locations/{location['id']}").json()["root_writable"] is False
        finally:
            (tmp_path / "files").chmod(0o700)
    bob_id = add_user(db, "bob")
    admin.put(f"/api/users/{bob_id}/grants/{location['id']}", json={"level": "read"})
    bob = site(username="bob")
    assert "root_writable" not in bob.get(f"/api/locations/{location['id']}").json()


def test_changing_the_folder_builds_the_index_again(db, site, tree, tmp_path):
    other = tmp_path / "other"
    (other / "new").mkdir(parents=True)
    (other / "new" / "file.bin").write_bytes(b"x" * 7)
    admin = site()
    loc = _new_location(admin, tree)["id"]
    admin.post(f"/api/locations/{loc}/index")
    _run_jobs(db, admin)
    thumbs = thumb_dir(admin.settings, loc)
    thumbs.mkdir(parents=True)
    (thumbs / "x.webp").write_bytes(b"x")
    r = admin.post(f"/api/locations/{loc}/uploads", json={"path": "a/up.bin", "size": 10})
    assert r.status_code == 201, r.text
    assert [p.name for p in (tree / "a").iterdir() if p.name.startswith(".dirhive-")]

    r = admin.patch(f"/api/locations/{loc}", json={"root": f"{other}/"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["root"] == str(other) and body["index_job_id"] is not None
    assert body["last_indexed_at"] is None and body["files"] is None
    with db.sessions() as s:
        assert s.scalar(select(func.count(Entry.id)).where(Entry.location_id == loc)) == 0
        assert s.scalar(select(func.count(UploadSession.id))) == 0
        job = s.get(Job, body["index_job_id"])
        assert job.state == QUEUED and job.params == {"location_id": loc}
    assert not thumbs.exists()
    assert (tree / "top.txt").exists()  # the old folder's files are left alone
    assert not [p.name for p in (tree / "a").iterdir() if p.name.startswith(".dirhive-")]

    event = admin.get("/api/audit", params={"action": "location.update"}).json()["items"][0]
    assert event["details"]["changed"] == ["root"]
    assert event["details"]["root"] == {"from": str(tree), "to": str(other)}
    assert event["details"]["index_job_id"] == body["index_job_id"]

    _run_jobs(db, admin)
    entries = admin.get(f"/api/locations/{loc}/entries", params={"path": "new"}).json()["items"]
    assert [e["name"] for e in entries] == ["file.bin"]

    same = admin.patch(f"/api/locations/{loc}", json={"root": str(other), "name": "renamed"})
    assert same.status_code == 200 and same.json()["index_job_id"] is None
    event = admin.get("/api/audit", params={"action": "location.update"}).json()["items"][0]
    assert event["details"] == {"changed": ["name"]}


def test_a_disabled_location_gets_no_index_job(db, site, tree, tmp_path):
    (tmp_path / "other").mkdir()
    admin = site()
    loc = _new_location(admin, tree)["id"]
    r = admin.patch(f"/api/locations/{loc}", json={"root": str(tmp_path / "other"), "enabled": False})
    assert r.status_code == 200 and r.json()["index_job_id"] is None
    with db.sessions() as s:
        assert s.scalar(select(func.count(Job.id))) == 0


def test_the_folder_cannot_change_while_busy_or_with_trash(db, site, tree, tmp_path):
    (tmp_path / "other").mkdir()
    admin = site()
    loc = _new_location(admin, tree)["id"]
    admin.post(f"/api/locations/{loc}/index")  # queued, not run
    r = admin.patch(f"/api/locations/{loc}", json={"root": str(tmp_path / "other")})
    assert r.status_code == 409 and r.json()["error"]["code"] == "job_running"
    _run_jobs(db, admin)

    assert admin.post(f"/api/locations/{loc}/trash", json={"paths": ["top.txt"]}).status_code == 200
    r = admin.patch(f"/api/locations/{loc}", json={"root": str(tmp_path / "other"), "name": "x"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "trash_not_empty"
    with db.sessions() as s:
        location = s.get(Location, loc)
        assert location.root == str(tree) and location.name == "media"  # nothing changed
    assert admin.delete(f"/api/locations/{loc}/trash").status_code == 200
    assert admin.patch(f"/api/locations/{loc}", json={"root": str(tmp_path / "other")}).status_code == 200


def test_a_folder_that_cannot_be_used_is_refused_with_a_reason(db, site, tree, tmp_path):
    srv = tmp_path / "srv"
    (srv / "a" / "sub").mkdir(parents=True)
    (srv / "b").mkdir()
    admin = site([srv])
    loc = _new_location(admin, srv / "a")["id"]
    _new_location(admin, srv / "b", name="b")
    for root, reason in ((str(tree), "not_allowed"), ("rel", "not_absolute"),
                         (str(srv / "missing"), "not_found"), (str(srv / "b"), "overlap")):
        r = admin.patch(f"/api/locations/{loc}", json={"root": root})
        assert r.status_code == 400, root
        assert r.json()["error"]["code"] == "invalid_root"
        assert r.json()["error"]["details"] == {"reason": reason}, root
    r = admin.post("/api/locations", json={"name": "c", "root": str(srv / "a" / "sub")})
    assert r.status_code == 400 and r.json()["error"]["details"] == {"reason": "overlap"}
    r = admin.patch(f"/api/locations/{loc}", json={"root": str(srv / "a" / "sub")})  # inside its own
    assert r.status_code == 200 and r.json()["root"] == str(srv / "a" / "sub")
    assert admin.patch(f"/api/locations/{loc}", json={"root": ""}).status_code == 422


def test_a_location_whose_folder_is_gone_can_be_moved(db, site, tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    (old / "sub").mkdir(parents=True)
    new.mkdir()
    admin = site()
    loc = _new_location(admin, old)["id"]
    admin.post(f"/api/locations/{loc}/index")
    _run_jobs(db, admin)
    r = admin.post(f"/api/locations/{loc}/uploads", json={"path": "sub/up.bin", "size": 10})
    assert r.status_code == 201, r.text
    for item in sorted(old.rglob("*"), reverse=True):
        item.rmdir() if item.is_dir() else item.unlink()
    old.rmdir()
    r = admin.patch(f"/api/locations/{loc}", json={"root": str(new)})
    assert r.status_code == 200, r.text
    assert r.json()["root"] == str(new) and r.json()["index_job_id"] is not None
