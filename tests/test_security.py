# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Attacks found in the security review before the first release: each must fail."""

import dataclasses
import io
import json
import os
import shutil
import stat
import sys
import tarfile
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from dirhive import limits, plugins, preview
from dirhive.api import create_app
from dirhive.archives import _parse_slt, _sevenzip_problem, sevenzip_path
from dirhive.config import Settings
from dirhive.db import Database
from dirhive.jobs import FAILED, Worker
from dirhive.models import AuditEvent, Job
from dirhive.paths import PathError, new_temp_name, normalize
from dirhive.storage.base import StorageError
from dirhive.storage.local import LocalStorage

from conftest import PASSWORD, add_user

needs_7z = pytest.mark.skipif(not (shutil.which("7z") or shutil.which("7zz")), reason="7-Zip is not installed")


@pytest.fixture
def site(db, settings, tmp_path):
    """Locations "a" (with secret.txt) and "b", an administrator, and a way to sign in."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "secret.txt").write_text("secret")
    app = create_app(settings, db)
    add_user(db, "admin", admin=True)
    clients = []

    def login(username):
        c = TestClient(app)
        clients.append(c)
        r = c.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        assert r.status_code == 200, r.text
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        return c

    admin = login("admin")
    la = admin.post("/api/locations", json={"name": "a", "root": str(a)}).json()["id"]
    lb = admin.post("/api/locations", json={"name": "b", "root": str(b)}).json()["id"]
    for loc in (la, lb):
        admin.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()

    def grant(user_id, loc, level):
        r = admin.put(f"/api/users/{user_id}/grants/{loc}", json={"level": level})
        assert r.status_code == 200, r.text

    yield SimpleNamespace(app=app, admin=admin, a=a, b=b, la=la, lb=lb, login=login, grant=grant)
    for c in clients:
        c.close()


# -- jobs ---------------------------------------------------------------------------------


def test_a_retry_needs_the_access_the_job_needs_now(db, settings, site):
    xavier, yvonne = add_user(db, "xavier"), add_user(db, "yvonne")
    site.grant(xavier, site.la, "read")
    site.grant(xavier, site.lb, "write")
    site.grant(yvonne, site.lb, "manage")
    x, y = site.login("xavier"), site.login("yvonne")
    r = x.post(f"/api/locations/{site.la}/copy",
               json={"paths": ["secret.txt"], "target_location_id": site.lb, "target": ""})
    job = r.json()["job"]["id"]
    assert x.post(f"/api/jobs/{job}/cancel").status_code == 200

    # Yvonne manages the target but cannot see the source: the copy is not hers to see or redo.
    assert y.get(f"/api/jobs/{job}").status_code == 404
    assert y.post(f"/api/jobs/{job}/retry").status_code == 404
    assert job not in [j["id"] for j in y.get("/api/jobs").json()["items"]]
    assert job in [j["id"] for j in x.get("/api/jobs").json()["items"]]

    # Xavier loses his access to the source: his old job cannot read it for him any more.
    site.grant(xavier, site.la, None)
    r = x.post(f"/api/jobs/{job}/retry")
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
    Worker(db, settings).run_until_idle()
    assert not (site.b / "secret.txt").exists()

    site.grant(xavier, site.la, "read")
    assert x.post(f"/api/jobs/{job}/retry").status_code == 202
    Worker(db, settings).run_until_idle()
    assert (site.b / "secret.txt").read_text() == "secret"


class _JobPlugin:
    name, version, requires, title = "jobby", "1", "", "Jobby"

    def __init__(self, can_retry=None):
        self.can_retry = can_retry

    def setup(self, ctx):
        ctx.add_job("work", lambda ctx, params: {}, can_retry=self.can_retry)


@pytest.mark.parametrize("can_retry, status", [(None, 403), (lambda s, user, job: True, 202)])
def test_plugin_jobs_are_retried_by_admins_unless_the_plugin_says_who_may(db, settings, site, can_retry, status):
    uid = add_user(db, "walt")
    site.grant(uid, site.la, "write")
    plugins.reset()
    plugins.load(settings, db, found=[_JobPlugin(can_retry)])
    try:
        with db.sessions() as s:
            job = Job(kind="jobby.work", state=FAILED, params={}, location_id=site.la, created_by=uid)
            s.add(job)
            s.commit()
            job_id = job.id
        assert site.login("walt").post(f"/api/jobs/{job_id}/retry").status_code == status
        if status == 403:
            assert site.admin.post(f"/api/jobs/{job_id}/retry").status_code == 202
    finally:
        plugins.reset()


# -- files --------------------------------------------------------------------------------


def test_copies_and_extracted_files_are_never_setuid(tree):
    tool = tree / "tool"
    tool.write_bytes(b"#!/bin/sh\n")
    os.chmod(tool, 0o4755)
    folder = tree / "shared"
    folder.mkdir()
    os.chmod(folder, 0o1777)
    adapter = LocalStorage(str(tree))
    adapter.copy_to("tool", adapter, "tool-copy")
    adapter.copy_to("shared", adapter, "shared-copy")
    assert stat.S_IMODE((tree / "tool-copy").stat().st_mode) == 0o755
    assert stat.S_IMODE((tree / "shared-copy").stat().st_mode) == 0o777

    staging, fd = adapter.create_staging("d")
    try:
        os.close(os.open("run", os.O_WRONLY | os.O_CREAT, 0o755, dir_fd=fd))
        os.chmod(f"/proc/self/fd/{fd}/run", 0o4755)
    finally:
        os.close(fd)
    adapter.clean_staging("d", staging)
    adapter.adopt_staging("d", staging, None, "out")
    assert stat.S_IMODE((tree / "d" / "out" / "run").stat().st_mode) == 0o755


def test_reserved_names_in_any_letter_case(tree):
    for path in (".DirHive/trash/x", ".DIRHIVE", f"a/{new_temp_name().upper()}"):
        with pytest.raises(PathError):
            normalize(path)
    (tree / ".DIRHIVE").mkdir()
    assert ".DIRHIVE" not in [e.name for e in LocalStorage(str(tree)).list_dir("")]


def test_linking_refuses_a_file_to_keep_that_changed(tree):
    keep, other = tree / "keep.bin", tree / "other.bin"
    keep.write_bytes(b"x" * 100)
    other.write_bytes(b"x" * 100)
    k, o = keep.stat(), other.stat()
    keep.write_bytes(b"y" * 100)  # changed after the comparison
    os.utime(keep, ns=(k.st_atime_ns, k.st_mtime_ns + 1_000_000_000))
    with pytest.raises(StorageError) as caught:
        LocalStorage(str(tree)).replace_with_link(
            "keep.bin", "other.bin", expect=(o.st_ino, o.st_size, o.st_mtime_ns),
            expect_source=(k.st_ino, k.st_size, k.st_mtime_ns))
    assert caught.value.code == "changed"
    assert other.read_bytes() == b"x" * 100 and other.stat().st_nlink == 1
    assert [p.name for p in tree.iterdir() if p.name.startswith(".dirhive-")] == []


def test_locations_cannot_be_inside_each_other(db, site, tmp_path, monkeypatch):
    (site.a / "sub").mkdir()
    for root in (site.a / "sub", tmp_path, site.a):
        r = site.admin.post("/api/locations", json={"name": f"x{len(str(root))}", "root": str(root)})
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_root", root

    from dirhive.cli import main

    monkeypatch.setenv("DIRHIVE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DIRHIVE_DATABASE_URL", db.url_string())
    for root, why in ((site.a / "sub", "overlaps the location a"), (tmp_path / "data" / "x", "data folder")):
        root.mkdir(exist_ok=True)
        with pytest.raises(SystemExit, match=why):
            main(["add-location", "--name", "other", "--root", str(root)])


# -- signing in ---------------------------------------------------------------------------


def test_sign_in_limits_cannot_be_dodged_or_used_to_lock_others_out(db, settings):
    app = create_app(dataclasses.replace(settings, trust_proxy_headers=True), db)
    add_user(db, "carol")
    with TestClient(app) as c:
        def attempt(ip, password="wrong password", username="carol", spoof="1.2.3.4"):
            # A client can put anything before the proxy's own entry.
            return c.post("/api/auth/login", json={"username": username, "password": password},
                          headers={"X-Forwarded-For": f"{spoof}, {ip}"}).status_code

        assert [attempt("10.0.0.1", spoof=f"6.6.6.{i}") for i in range(3)] == [401] * 3
        assert attempt("10.0.0.1", PASSWORD) == 429
        assert [attempt("10.0.0.1") for _ in range(20)] == [429] * 20
        # Another address can still sign in: the blocked attempts did not count against carol.
        assert attempt("10.0.0.2", PASSWORD) == 200
        # One address trying many names is stopped too (five times the limit).
        assert [attempt("10.0.0.3", username=f"u{i}") for i in range(16)] == [401] * 15 + [429]
    with db.sessions() as s:
        rows = s.execute(select(AuditEvent.ip, AuditEvent.outcome).where(AuditEvent.action == "auth.login")).all()
    assert {ip for ip, _ in rows} == {"10.0.0.1", "10.0.0.2", "10.0.0.3"}
    # Of the attempts that were refused, the log keeps the first from each address: one row
    # for each of them, and whoever kept trying made the database as large as they liked.
    assert Counter(outcome for _, outcome in rows) == {"failure": 18, "blocked": 2, "success": 1}
    assert sorted(ip for ip, outcome in rows if outcome == "blocked") == ["10.0.0.1", "10.0.0.3"]


def test_old_audit_events_go_when_a_time_to_keep_them_is_set(db, settings, monkeypatch):
    from dirhive import audit, maintenance
    from dirhive.types import utcnow

    assert settings.audit_days == 0
    assert Settings.from_env({"DIRHIVE_AUDIT_DAYS": "90"}).audit_days == 90
    with pytest.raises(ValueError):
        Settings.from_env({"DIRHIVE_AUDIT_DAYS": "-1"})
    now = utcnow()
    with db.sessions() as s:
        for days in (0, 5, 29, 31, 31, 31, 31, 400):
            audit.record(s, "auth.login", username="carol").created_at = now - timedelta(days=days, minutes=1)
        s.commit()

    def left() -> int:
        with db.sessions() as s:
            return s.scalar(select(func.count()).select_from(AuditEvent))

    assert maintenance.run(db.sessions, settings)["audit_purged"] == 0 and left() == 8  # kept unless asked
    monkeypatch.setattr(audit, "_PURGE_ROWS", 2)  # a part at a time
    assert maintenance.run(db.sessions, dataclasses.replace(settings, audit_days=30))["audit_purged"] == 5
    assert left() == 3
    assert maintenance.run(db.sessions, dataclasses.replace(settings, audit_days=30))["audit_purged"] == 0


def test_a_password_set_by_an_administrator_revokes_api_tokens(db, site):
    uid = add_user(db, "dora")
    token = site.login("dora").post("/api/auth/tokens", json={"name": "script"}).json()["token"]
    with TestClient(site.app) as anon:
        auth = {"Authorization": f"Bearer {token}"}
        assert anon.get("/api/auth/me", headers=auth).status_code == 200
        r = site.admin.patch(f"/api/users/{uid}", json={"password": "a brand new password"})
        assert r.status_code == 200, r.text
        assert anon.get("/api/auth/me", headers=auth).status_code == 401


# -- plugins ------------------------------------------------------------------------------


class _RoutesPlugin:
    name, version, requires, title = "routes", "1", "", "Routes"

    def setup(self, ctx):
        private, public = APIRouter(), APIRouter()

        @private.get("/hello")
        def hello():
            return {"hi": True}

        @private.post("/change")
        def change():
            return {"changed": True}

        @public.get("/ping")
        def ping():
            return {"pong": True}

        ctx.add_router(private)
        ctx.add_router(public, public=True)


def test_plugin_routes_need_sign_in_unless_public(db, settings):
    plugins.reset()
    plugins.load(settings, db, found=[_RoutesPlugin()])
    try:
        app = create_app(settings, db)
        add_user(db, "erin")
        with TestClient(app) as c:
            assert c.get("/api/plugins/routes/hello").status_code == 401
            assert c.get("/api/plugins/routes/ping").json() == {"pong": True}
            csrf = c.post("/api/auth/login", json={"username": "erin", "password": PASSWORD}).json()["csrf_token"]
            assert c.get("/api/plugins/routes/hello").json() == {"hi": True}
            assert c.post("/api/plugins/routes/change").status_code == 403  # no CSRF header
            assert c.post("/api/plugins/routes/change", headers={"X-CSRF-Token": csrf}).status_code == 200
    finally:
        plugins.reset()


def test_plugins_get_only_their_own_settings(tmp_path):
    s = Settings.from_env({"DIRHIVE_DATA_DIR": str(tmp_path), "DIRHIVE_PLUGINS": "s3, s3_backup",
                           "DIRHIVE_PLUGIN_S3_BUCKET": "photos", "DIRHIVE_PLUGIN_S3_BACKUP_TOKEN": "secret"})

    def settings_of(name):
        return plugins.PluginContext(plugins.LoadedPlugin(name=name, version="1", title={}, obj=None), s).settings

    assert settings_of("s3") == {"bucket": "photos"}
    assert settings_of("s3_backup") == {"token": "secret"}


def test_an_entry_point_must_name_the_plugin_it_loads(settings, db, monkeypatch):
    class EntryPoint:
        def load(self):
            return _RoutesPlugin()  # calls itself "routes"

    monkeypatch.setattr(plugins, "discover", lambda: {"innocent": EntryPoint()})
    plugins.reset()
    try:
        assert plugins.load(dataclasses.replace(settings, plugins=("innocent",)), db) == []
    finally:
        plugins.reset()


# -- the server's own files and helpers ---------------------------------------------------


def test_the_data_folder_and_database_are_private(tmp_path):
    data = tmp_path / "fresh"
    s = Settings(data_dir=data, database_url=f"sqlite:///{data / 'dirhive.db'}")
    s.ensure_data_dir()
    Database(s.database_url).dispose()
    assert stat.S_IMODE(data.stat().st_mode) == 0o700
    assert stat.S_IMODE((data / "dirhive.db").stat().st_mode) == 0o600


def test_helpers_do_not_get_the_servers_environment(monkeypatch):
    monkeypatch.setenv("DIRHIVE_DATABASE_URL", "postgresql+psycopg://dirhive:secret@db/dirhive")
    monkeypatch.setenv("DIRHIVE_PLUGIN_S3_TOKEN", "secret")
    result = limits.run([sys.executable, "-I", "-c", "import json, os; print(json.dumps(dict(os.environ)))"])
    env = json.loads(result.output)
    assert not [k for k in env if k.startswith("DIRHIVE")]
    assert env["LANG"] == "C.UTF-8"


def test_thumbnails_read_only_ordinary_picture_formats(settings, tree):
    from PIL import Image

    Image.new("RGB", (40, 30), (1, 2, 3)).save(tree / "real.png", "PNG")
    Image.new("RGB", (40, 30), (1, 2, 3)).save(tree / "other.png", "TGA")
    with Image.open(tree / "other.png") as guessed:
        assert guessed.format == "TGA"  # what Pillow would have read without a list
    adapter = LocalStorage(str(tree))
    assert preview.thumbnail(settings, 1, adapter, "real.png")[1] == "image/webp"
    with pytest.raises(preview.NoThumbnail):
        preview.thumbnail(settings, 1, adapter, "other.png")


# -- archives -----------------------------------------------------------------------------


def _write(path, banner):
    path.write_text(f"#!/bin/sh\n/bin/cat <<'EOF'\n{banner}\nEOF\n")
    path.chmod(0o755)
    return path


P7ZIP = ("7-Zip [64] 16.02 : Copyright (c) 1999-2016 Igor Pavlov : 2016-05-21\n"
         "p7zip Version 16.02 (locale=C,Utf16=off,HugeFiles=on,64 bits,4 CPUs x64)")


@pytest.mark.parametrize("banner, usable", [
    ("7-Zip 23.01 (x64) : Copyright (c) 1999-2023 Igor Pavlov : 2023-06-20", True),
    ("7-Zip (z) 24.09 (x64) : Copyright (c) 1999-2024 Igor Pavlov : 2024-11-29", True),
    ("7-Zip (a) 22.01 (x64) : Copyright (c) 1999-2022 Igor Pavlov : 2022-07-15", True),
    ("7-Zip 21.07 (x64) : Copyright (c) 1999-2021 Igor Pavlov : 2021-12-26", False),
    (P7ZIP, False),
    ("something else entirely", False),
])
def test_only_a_recent_7zip_is_used(tmp_path, banner, usable):
    fake = _write(tmp_path / "7z", banner)
    assert (_sevenzip_problem(str(fake), fake.stat().st_mtime_ns) is None) == usable


def test_7zz_is_used_when_7z_is_p7zip(tmp_path, settings, monkeypatch):
    _write(tmp_path / "7z", P7ZIP)
    _write(tmp_path / "7zz", "7-Zip (a) 22.01 (x64) : Copyright (c) 1999-2022 Igor Pavlov : 2022-07-15")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert sevenzip_path(settings) == str(tmp_path / "7zz")
    (tmp_path / "7zz").unlink()
    assert sevenzip_path(settings) is None


def test_tar_links_listed_by_7zip_are_links():
    text = ("--\nPath = x.tar\nType = tar\n\n----------\n"
            "Path = s\nSize = 0\nSymbolic Link = target\nHard Link = \n\n"
            "Path = h\nSize = 0\nSymbolic Link = \nHard Link = a\n\n"
            "Path = a\nSize = 3\nSymbolic Link = \nHard Link = \n")
    assert {e["path"]: e["kind"] for e in _parse_slt(text)} == {"s": "link", "h": "link", "a": "file"}


@needs_7z
def test_7zip_archives_must_be_what_their_name_says_and_links_stay_out(db, settings, site):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        def add(name, kind=tarfile.REGTYPE, link="", data=b"fine"):
            info = tarfile.TarInfo(name)
            info.type, info.linkname = kind, link
            if kind == tarfile.REGTYPE:
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
            else:
                t.addfile(info)
        add("ok.txt")
        add("d", tarfile.SYMTYPE, str(site.b))
        add("d/pwned.txt")
        add("h", tarfile.LNKTYPE, "ok.txt")
    (site.a / "disguised.7z").write_bytes(buf.getvalue())
    (site.a / "real.tar.001").write_bytes(buf.getvalue())  # one volume of a split tar: read by 7-Zip
    admin = site.admin
    admin.post(f"/api/locations/{site.la}/index")
    Worker(db, settings).run_until_idle()

    r = admin.get(f"/api/locations/{site.la}/archive", params={"path": "disguised.7z"})
    assert r.status_code == 422 and "not a 7z archive" in r.json()["error"]["message"]

    listing = admin.get(f"/api/locations/{site.la}/archive", params={"path": "real.tar.001"}).json()
    assert {e["path"]: e["kind"] for e in listing["entries"]}["d"] == "link"
    r = admin.post(f"/api/locations/{site.la}/extract", json={"path": "real.tar.001"})
    Worker(db, settings).run_until_idle()
    job = admin.get(f"/api/jobs/{r.json()['id']}").json()
    assert job["state"] == "succeeded", job
    assert ["d", "symbolic link"] in job["result"]["skipped"] and ["h", "symbolic link"] in job["result"]["skipped"]
    out = site.a / "real"
    assert sorted(p.name for p in out.iterdir()) == ["ok.txt"]
    assert not (site.b / "pwned.txt").exists()
