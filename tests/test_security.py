# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Attacks found in the security review before the first release: each must fail."""

import base64
import dataclasses
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
from collections import Counter
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from dirhive import jobsecrets, limits, plugins, preview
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
        ctx.add_job("change", lambda ctx, params: {}, access=lambda params: [(params["where"], "write")])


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


def test_a_job_runs_with_the_access_its_starter_has_when_it_runs(db, settings, site):
    """Access was looked at when a job was queued and not again when it ran: a copy left
    waiting was made although an administrator had since taken the location away from
    whoever started it, or turned their account off."""
    from dirhive.tasks import queue_index

    xavier = add_user(db, "xavier")
    site.grant(xavier, site.la, "read")
    site.grant(xavier, site.lb, "write")

    def copy():
        r = site.login("xavier").post(f"/api/locations/{site.la}/copy", json={
            "paths": ["secret.txt"], "target_location_id": site.lb, "target": ""})
        assert r.status_code == 202, r.text
        return r.json()["job"]["id"]

    def run(job_id):
        Worker(db, settings).run_until_idle()
        with db.sessions() as s:
            row = s.get(Job, job_id)
            return row.state, row.error

    job = copy()
    site.grant(xavier, site.la, None)  # the source is taken away
    assert run(job) == ("failed", "not run: xavier, who started this job, no longer has read access to a")
    site.grant(xavier, site.la, "read")
    job = copy()
    site.grant(xavier, site.lb, "read")  # the target may only be read now
    assert run(job) == ("failed", "not run: xavier, who started this job, no longer has write access to b")
    site.grant(xavier, site.lb, "write")
    job = copy()
    assert site.admin.patch(f"/api/locations/{site.la}", json={"enabled": False}).status_code == 200
    assert run(job)[0] == "failed"  # a location that is turned off is nobody's but an administrator's
    assert site.admin.patch(f"/api/locations/{site.la}", json={"enabled": True}).status_code == 200
    job = copy()
    assert site.admin.patch(f"/api/users/{xavier}", json={"is_active": False}).status_code == 200
    assert run(job) == ("failed", "not run: the account that started this job has been turned off")
    assert not (site.b / "secret.txt").exists()

    # An index run is the location's own work and is done whoever asked for it: the one
    # that follows an upload must not be left out because its user has gone since.
    with db.sessions() as s:
        index = queue_index(s, site.lb, "", xavier).id
        s.commit()
    assert run(index)[0] == "succeeded"
    # With the access it was started with, a job runs; so do an administrator's.
    assert site.admin.patch(f"/api/users/{xavier}", json={"is_active": True}).status_code == 200
    assert run(copy())[0] == "succeeded" and (site.b / "secret.txt").read_text() == "secret"
    r = site.admin.post(f"/api/locations/{site.la}/copy", json={
        "paths": ["secret.txt"], "target_location_id": site.lb, "target": "", "on_conflict": "rename"})
    assert run(r.json()["job"]["id"])[0] == "succeeded"

    # A plugin's job that does not say what it needs: its starter must at least still see
    # the location it was started in. One that says so is held to that, and is retried by
    # whoever has it.
    plugins.reset()
    plugins.load(settings, db, found=[_JobPlugin()])
    try:
        def work(kind="jobby.work", **params):
            with db.sessions() as s:
                made = Job(kind=kind, state="queued", params=params, location_id=site.la, created_by=xavier)
                s.add(made)
                s.commit()
                return made.id

        site.grant(xavier, site.la, None)
        assert run(work())[0] == "failed"
        site.grant(xavier, site.la, "read")
        assert run(work())[0] == "succeeded"
        change = work("jobby.change", where=site.la)
        assert run(change) == ("failed", "not run: xavier, who started this job, no longer has write access to a")
        x = site.login("xavier")
        assert x.post(f"/api/jobs/{change}/retry").status_code == 403
        site.grant(xavier, site.la, "write")
        again = x.post(f"/api/jobs/{change}/retry")
        assert again.status_code == 202 and run(again.json()["id"])[0] == "succeeded"
    finally:
        plugins.reset()


KINDS = ("text_merge", "text_split", "text_compare", "text_stats", "text_join", "text_append", "archive_create",
         "archive_clean", "archive_edit", "archive_convert", "extract", "duplicates", "dedupe")


def test_a_job_is_retried_by_whoever_may_start_one_like_it(db, settings, site):
    """Of the jobs users start, only copies, extractions and the duplicate tools could be
    retried by them. For the text and archive tools the button was there all the same, and
    the answer was that only an administrator can."""
    walt = add_user(db, "walt")
    site.grant(walt, site.la, "write")
    w = site.login("walt")
    with db.sessions() as s:
        jobs = {}
        for kind in KINDS:
            job = Job(kind=kind, state=FAILED, params={"location_id": site.la, "path": "a.txt"},
                      location_id=site.la, created_by=walt)
            s.add(job)
            s.flush()
            jobs[kind] = job.id
        s.commit()
    for kind, job_id in jobs.items():
        r = w.post(f"/api/jobs/{job_id}/retry")
        assert r.status_code == 202 and r.json()["kind"] == kind, (kind, r.text)
        assert w.post(f"/api/jobs/{r.json()['id']}/cancel").status_code == 200
    # It needs what starting one needs: with read access alone there is nothing to retry.
    site.grant(walt, site.la, "read")
    for kind, job_id in jobs.items():
        r = w.post(f"/api/jobs/{job_id}/retry")
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden", kind
        assert site.admin.post(f"/api/jobs/{job_id}/retry").status_code == 202


def test_a_retry_is_given_the_password_again(db, settings, site, monkeypatch):
    """A job's password is removed when the job ends. A retry was queued without one and
    could only fail: it opened the encrypted archive with no password, or wrote the new
    archive without the one it was to have."""
    from dirhive.api.routes import jobs as routes

    walt = add_user(db, "walt")
    site.grant(walt, site.la, "write")
    w = site.login("walt")

    def failed(kind, **params):
        with db.sessions() as s:
            job = Job(kind=kind, state=FAILED, params={"location_id": site.la, **params}, location_id=site.la,
                      created_by=walt)
            s.add(job)
            s.commit()
            return job.id

    def retry(job_id, **body):
        r = w.post(f"/api/jobs/{job_id}/retry", json=body or None)
        if r.status_code != 202:
            return r.status_code, r.json()["error"]["code"], r.json()["error"].get("details")
        assert "secret" not in r.json()["params"] and "new_secret" not in r.json()["params"]
        with db.sessions() as s:
            params = s.get(Job, r.json()["id"]).params
        kept = [jobsecrets.get(settings, params.get(name)) for name in ("secret", "new_secret")]
        assert w.post(f"/api/jobs/{r.json()['id']}/cancel").status_code == 200  # which removes them
        return kept

    gone = "A" * 43  # the name of a secret that was removed with its job
    extract = failed("extract", path="x.zip", secret=gone)
    assert retry(extract) == (409, "password_required", {"password": True})
    assert retry(extract, password="pässword 1") == ["pässword 1", None]
    assert retry(extract, password="line\nbreak") == (400, "bad_password", None)
    # A conversion that gave the new archive another password needs both again; one that
    # kept the archive's own needs it once.
    convert = failed("archive_convert", path="x.7z", format="zip", secret=gone, new_secret=gone)
    assert retry(convert) == (409, "password_required", {"password": True, "new_password": True})
    assert retry(convert, password="old") == (409, "password_required", {"new_password": True})
    assert retry(convert, password="old", new_password="nöt for zip")[:2] == (400, "bad_password")
    assert retry(convert, password="old", new_password="new") == ["old", "new"]
    kept = failed("archive_convert", path="x.7z", format="7z", secret=gone, new_secret=gone, same_password=True)
    assert retry(kept) == (409, "password_required", {"password": True})
    assert retry(kept, password="the same") == ["the same", "the same"]
    assert retry(kept, password="the old", new_password="another") == ["the old", "another"]
    packed = failed("archive_create", paths=["secret.txt"], dest="", name="x", format="zip", secret=gone)
    assert retry(packed) == (409, "password_required", {"password": True})
    assert retry(packed, password="nöt for zip")[:2] == (400, "bad_password")
    assert retry(packed, password="for the new zip") == ["for the new zip", None]
    # The password the archive was unlocked with a while ago is used without asking.
    monkeypatch.setattr(routes, "_remembered", lambda p, location_id, rel: "from before" if rel == "x.zip" else None)
    assert retry(extract) == ["from before", None]
    # A job that had none is retried as before.
    assert retry(failed("extract", path="plain.zip")) == [None, None]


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


def test_the_addresses_of_one_ipv6_network_count_as_one(db, settings):
    """Whoever has one IPv6 address has every address of its /64. Counted one by one, each
    guess came from an address never seen before: no limit for an address was reached, and
    the one that was left, for the user name from anywhere, locked the user out instead."""
    from dirhive import audit

    assert (audit.source_of("2001:db8:1:2::5") == audit.source_of("2001:DB8:1:2:ffff:ffff:ffff:ffff")
            == "2001:db8:1:2::/64")
    assert audit.source_of("2001:db8:1:3::5") == "2001:db8:1:3::/64"
    assert audit.source_of("::ffff:198.51.100.7") == audit.source_of("198.51.100.7") == "198.51.100.7"
    assert audit.source_of("fe80::1%eth0") == "fe80::/64"
    assert audit.source_of("unknown") == "unknown" and audit.source_of("") == ""
    app = create_app(dataclasses.replace(settings, trust_proxy_headers=True), db)
    add_user(db, "carol")
    with TestClient(app) as c:
        def attempt(ip, password="wrong password", username="carol"):
            return c.post("/api/auth/login", json={"username": username, "password": password},
                          headers={"X-Forwarded-For": ip}).status_code

        assert [attempt(f"2001:db8:1:2::{i:x}") for i in range(1, 41)] == [401] * 3 + [429] * 37
        # Carol can still sign in, from her own address and from another network.
        assert attempt("198.51.100.7", PASSWORD) == 200
        assert attempt("2001:db8:1:3::1", PASSWORD) == 200
        # Many names from one network are stopped as from one address (five times the limit).
        assert [attempt(f"2001:db8:9:9::{i:x}", username=f"u{i}") for i in range(1, 17)] == [401] * 15 + [429]

        # WebDAV counts its sign-ins the same way.
        def dav(ip):
            basic = "Basic " + base64.b64encode(b"carol:dh_wrong").decode()
            return c.request("PROPFIND", "/dav/", headers={"Authorization": basic, "X-Forwarded-For": ip}).status_code

        assert [dav(f"2001:db8:5:5::{i:x}") for i in range(1, 8)] == [401] * 3 + [429] * 4
    with db.sessions() as s:
        rows = s.execute(select(AuditEvent.ip, AuditEvent.source, AuditEvent.outcome)
                         .where(AuditEvent.action == "auth.login")).all()
    assert Counter(outcome for _, _, outcome in rows) == {"failure": 18, "blocked": 2, "success": 2}
    # The log keeps each address as it was, and of what was refused one row for the network.
    assert sorted(ip for ip, source, _ in rows if source == "2001:db8:1:2::/64") == [
        f"2001:db8:1:2::{i}" for i in (1, 2, 3, 4)]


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


def test_settings_of_the_machine_do_not_reach_the_tests(tmp_path):
    """Run inside the Docker image, which sets DIRHIVE_ALLOWED_ROOTS, the test above that
    adds a location with the command line was refused its folder."""
    env = {**os.environ, "DIRHIVE_ALLOWED_ROOTS": "/srv:/mnt:/media", "DIRHIVE_DATA_DIR": str(tmp_path),
           "DIRHIVE_PLUGINS": "*", "DIRHIVE_TEST_PG_URL": "kept"}
    code = "import os, conftest; print(sorted(n for n in os.environ if n.startswith('DIRHIVE_')))"
    done = subprocess.run([sys.executable, "-c", code], env=env, cwd=Path(__file__).parent,
                          capture_output=True, text=True)
    assert done.stdout.strip() == "['DIRHIVE_TEST_PG_URL']", done.stderr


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
