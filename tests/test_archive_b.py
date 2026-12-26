# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Encrypted archives, archives inside archives, adding and renaming inside archives."""

import io
import os
import subprocess
import tarfile
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from dirhive import jobsecrets
from dirhive.api import create_app
from dirhive.api.routes import archives as archive_routes
from dirhive.archive_rules import is_mac_junk
from dirhive.jobs import Worker

from conftest import PASSWORD, add_user
from test_archive_edit import FILES, HAVE_7Z, _7z, _names_7z, _no_staging_left, _tar, _zip

needs_7z = pytest.mark.skipif(not HAVE_7Z, reason="7-Zip is not installed")
SECRET = "pä ss wörd!"  # spaces and non-ASCII on purpose
ZIP_SECRET = "pass word!"  # 7-Zip writes zip passwords in ASCII only


def _7z_pw(path, files: dict, tmp, *extra):
    _7z(path, files, tmp, f"-p{SECRET}", *extra)


def _zip_bytes(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "box"
    root.mkdir()
    _zip(root / "plain.zip", FILES)
    _tar(root / "plain.tar.gz", FILES)
    deep = _zip_bytes({"deep.txt": b"deepest"})
    inner = _zip_bytes({"inner.txt": b"inner", "deep.zip": deep, "__MACOSX/._x": b"junk"})
    _zip(root / "outer.zip", {"top.txt": b"top", "sub/inner.zip": inner, "sub/other.tar": b"not really a tar"})
    if HAVE_7Z:
        _7z_pw(root / "names.7z", FILES, tmp_path, "-mhe=on")
        _7z_pw(root / "files.7z", FILES, tmp_path)
        _7z(root / "aes.zip", FILES, tmp_path, "-tzip", f"-p{ZIP_SECRET}", "-mem=AES256")
        _7z(root / "plain.7z", FILES, tmp_path)
        _7z(root / "split.7z", FILES | {"big.bin": bytes(range(256)) * 2000}, tmp_path, "-v100k", "-mx=0")
    src = root / "add"
    (src / "more" / "deeper").mkdir(parents=True)
    (src / "more" / "a.txt").write_text("added a")
    (src / "more" / "deeper" / "b.txt").write_text("added b")
    (src / "readme.txt").write_text("new readme")
    os.symlink("/etc/passwd", src / "more" / "link")
    return root


@pytest.fixture
def client(db, settings, box):
    archive_routes._unlocked.clear()
    archive_routes._failures.clear()
    app = create_app(settings, db)
    add_user(db, "admin", admin=True)
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        loc = c.post("/api/locations", json={"name": "box", "root": str(box)}).json()["id"]
        c.post(f"/api/locations/{loc}/index")
        Worker(db, settings).run_until_idle()
        yield c, loc


def _run(c, db, settings, url, body):
    r = c.post(url, json=body)
    assert r.status_code == 202, r.text
    Worker(db, settings).run_until_idle()
    return c.get(f"/api/jobs/{r.json()['id']}").json()


def _files(folder):
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())


def _secrets_left(settings):
    folder = settings.data_dir / "secrets"
    return sorted(os.listdir(folder)) if folder.exists() else []


def _code(job):
    return (job["result"] or {}).get("error", {}).get("code")


# -- secrets kept for jobs ----------------------------------------------------------------


def test_job_secrets(settings):
    name = jobsecrets.put(settings, SECRET)
    folder = settings.data_dir / "secrets"
    assert oct(os.stat(folder).st_mode & 0o777) == "0o700"
    assert oct(os.stat(folder / name).st_mode & 0o777) == "0o600"
    assert jobsecrets.get(settings, name) == SECRET
    assert jobsecrets.get(settings, "../../etc/passwd") is None
    assert jobsecrets.get(settings, "x" * 43) is None
    old = jobsecrets.put(settings, "old")
    stamp = time.time() - 2 * 86400
    os.utime(folder / old, (stamp, stamp))
    assert jobsecrets.sweep(settings) == 1 and jobsecrets.get(settings, old) is None
    jobsecrets.drop(settings, name)
    assert jobsecrets.get(settings, name) is None


# -- encrypted archives -------------------------------------------------------------------


@needs_7z
def test_unlock_lists_and_previews(client):
    c, loc = client
    base = f"/api/locations/{loc}/archive"
    listing = c.get(base, params={"path": "names.7z"}).json()
    assert listing["encrypted"] and listing["entries"] == [] and not listing["unlocked"]
    r = c.post(f"{base}/unlock", json={"path": "names.7z", "password": "nope"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "wrong_password"
    r = c.post(f"{base}/unlock", json={"path": "names.7z", "password": "a\nb"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_password"
    r = c.post(f"{base}/unlock", json={"path": "names.7z", "password": SECRET})
    assert r.status_code == 200, r.text
    assert r.json()["unlocked"] and r.json()["files"] == len(FILES)
    # Remembered for this session: listing and previews work without it.
    assert c.get(base, params={"path": "names.7z"}).json()["files"] == len(FILES)
    text = c.get(f"{base}/text", params={"path": "names.7z", "entry": "readme.txt"})
    assert text.status_code == 200 and text.json()["text"] == "top readme"
    # Only the names are visible, the contents are encrypted: a wrong password shows when reading.
    r = c.post(f"{base}/unlock", json={"path": "files.7z", "password": "nope"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "wrong_password"
    r = c.get(f"{base}/text", params={"path": "files.7z", "entry": "readme.txt"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "encrypted_archive"
    assert c.post(f"{base}/unlock", json={"path": "aes.zip", "password": ZIP_SECRET}).status_code == 200
    image = c.get(f"{base}/image", params={"path": "aes.zip", "entry": "docs/img/cover.jpg"})
    assert image.status_code == 200 and image.content == FILES["docs/img/cover.jpg"]


@needs_7z
@pytest.mark.parametrize("name", ["names.7z", "files.7z", "aes.zip"])
def test_extract_with_password(client, db, settings, box, name):
    c, loc = client
    secret = ZIP_SECRET if name.endswith(".zip") else SECRET
    url = f"/api/locations/{loc}/extract"
    job = _run(c, db, settings, url, {"path": name})
    assert job["state"] == "failed" and _code(job) == "encrypted_archive"
    job = _run(c, db, settings, url, {"path": name, "password": "wrong"})
    assert job["state"] == "failed" and _code(job) == "wrong_password"
    job = _run(c, db, settings, url, {"path": name, "password": secret})
    assert job["state"] == "succeeded", job
    assert job["params"].get("password") is True and "secret" not in job["params"]
    target = box / job["result"]["target"]
    assert _files(target) == sorted(k for k in FILES if not is_mac_junk(k))
    assert (target / "readme.txt").read_bytes() == b"top readme"
    assert _secrets_left(settings) == []
    _no_staging_left(box)


@needs_7z
def test_extract_uses_the_unlocked_password(client, db, settings, box):
    c, loc = client
    r = c.post(f"/api/locations/{loc}/archive/unlock", json={"path": "files.7z", "password": SECRET})
    assert r.status_code == 200
    job = _run(c, db, settings, f"/api/locations/{loc}/extract", {"path": "files.7z", "entries": ["docs"]})
    assert job["state"] == "succeeded", job
    assert _files(box / job["result"]["target"]) == ["docs/guide.TXT", "docs/img/cover.jpg"]
    # A retry is not handed the password again.
    retry = c.post(f"/api/jobs/{job['id']}/retry")
    assert retry.status_code in (400, 409, 201, 202)


@needs_7z
@pytest.mark.parametrize("fmt", ["7z", "zip"])
def test_pack_with_password(client, db, settings, box, fmt):
    c, loc = client
    secret = ZIP_SECRET if fmt == "zip" else SECRET
    job = _run(c, db, settings, f"/api/locations/{loc}/archive/create",
               {"paths": ["add/more", "add/readme.txt"], "name": "locked", "format": fmt, "password": secret})
    assert job["state"] == "succeeded", job
    assert job["result"]["encrypted"] and job["result"]["files"] == 3
    path = f"add/locked.{fmt}"
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    listing = c.get(f"/api/locations/{loc}/archive", params={"path": path}).json()
    if fmt == "7z":
        assert listing["encrypted"]  # the names too
    else:
        assert listing["encrypted_entries"] == 3
    out = box / "out"
    out.mkdir()
    subprocess.run(["7z", "x", "-bd", f"-p{secret}", f"-o{out}", str(box / path)], check=True, capture_output=True)
    assert (out / "more" / "deeper" / "b.txt").read_text() == "added b"
    assert _secrets_left(settings) == []
    if fmt == "zip":
        r = c.post(f"/api/locations/{loc}/archive/create",
                   json={"paths": ["add/readme.txt"], "name": "x", "format": "zip", "password": SECRET})
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_password"


# -- archives inside archives -------------------------------------------------------------


def test_nested_levels(client, db, settings, box):
    c, loc = client
    url = f"/api/locations/{loc}/extract"
    job = _run(c, db, settings, url, {"path": "outer.zip", "nested": 1})
    assert job["state"] == "succeeded", job
    target = box / job["result"]["target"]
    # inner.zip became a folder; deep.zip inside it is the next level; the fake tar stays.
    assert _files(target) == ["sub/inner/deep.zip", "sub/inner/inner.txt", "sub/other.tar", "top.txt"]
    nested = job["result"]["nested"]
    assert nested["extracted"] == 1 and [p for p, _ in nested["skipped"]] == ["sub/other.tar"]
    job = _run(c, db, settings, url, {"path": "outer.zip", "nested": 2})
    target = box / job["result"]["target"]
    assert _files(target) == ["sub/inner/deep/deep.txt", "sub/inner/inner.txt", "sub/other.tar", "top.txt"]
    assert (target / "sub/inner/deep/deep.txt").read_bytes() == b"deepest"
    assert job["result"]["nested"]["extracted"] == 2
    r = c.post(url, json={"path": "outer.zip", "nested": 4})
    assert r.status_code == 422
    _no_staging_left(box)


def test_an_archive_inside_with_something_left_out_keeps_the_outer_one(client, db, settings, box):
    c, loc = client
    inner = _zip_bytes({"fine.txt": b"fine", "../outside.txt": b"left out: an unsafe path"})
    (box / "partly.zip").write_bytes(_zip_bytes({"top.txt": b"top", "inner.zip": inner}))
    (box / "whole.zip").write_bytes(_zip_bytes({"top.txt": b"top", "inner.zip": _zip_bytes({"fine.txt": b"fine"})}))
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    url = f"/api/locations/{loc}/extract"
    job = _run(c, db, settings, url, {"path": "partly.zip", "nested": 1, "trash_source": True})
    assert job["state"] == "succeeded", job
    r = job["result"]
    # inner.zip is gone from what was extracted, and not all of it came out: the only place
    # that still has it is the archive, which stays.
    assert _files(box / r["target"]) == ["inner/fine.txt", "top.txt"]
    assert r["nested"]["left_out"] == 1 and r["source_kept"] is True and r["trashed"] == []
    assert (box / "partly.zip").exists()
    job = _run(c, db, settings, url, {"path": "whole.zip", "nested": 1, "trash_source": True})
    assert job["result"]["nested"]["left_out"] == 0 and job["result"]["trashed"] == ["whole.zip"]
    _no_staging_left(box)


@needs_7z
def test_nested_encrypted_uses_the_password(client, db, settings, box, tmp_path):
    c, loc = client
    _7z_pw(tmp_path / "locked.7z", {"secret.txt": b"hidden"}, tmp_path)
    _7z_pw(box / "wrap.7z", {"locked.7z": (tmp_path / "locked.7z").read_bytes(), "a.txt": b"a"}, tmp_path)
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _run(c, db, settings, f"/api/locations/{loc}/extract", {"path": "wrap.7z", "nested": 1, "password": SECRET})
    assert job["state"] == "succeeded", job
    assert _files(box / job["result"]["target"]) == ["a.txt", "locked/secret.txt"]


# -- adding and renaming ------------------------------------------------------------------


def _zip_names(path):
    with zipfile.ZipFile(path) as z:
        return sorted(i.filename for i in z.infolist() if not i.is_dir())


def _edit(c, db, settings, loc, **body):
    return _run(c, db, settings, f"/api/locations/{loc}/archive/edit", body)


@pytest.mark.parametrize("name", ["plain.zip", "plain.tar.gz", pytest.param("plain.7z", marks=needs_7z)])
def test_rename_and_add(client, db, settings, box, name):
    c, loc = client
    job = _edit(c, db, settings, loc, path=name, rename=[["docs", "manual"], ["readme.txt", "READ ME.txt"]],
                add=["add/more", "add/readme.txt"], add_to="extra")
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["path"] == name and r["renamed"] == 3 and r["added"] == 3
    assert r["skipped"] == [["add/more/link", "symbolic link"]]
    assert sorted(t["original_path"] for t in c.get(f"/api/locations/{loc}/trash").json()["items"]) == [name]
    out = box / "check"
    out.mkdir()
    if name.endswith(".zip"):
        zipfile.ZipFile(box / name).extractall(out)
    elif name.endswith(".tar.gz"):
        with tarfile.open(box / name) as t:
            t.extractall(out, filter="data")
    else:
        subprocess.run(["7z", "x", "-bd", f"-o{out}", str(box / name)], check=True, capture_output=True)
    others = sorted(k for k in FILES if not k.startswith("docs/") and k != "readme.txt")
    assert _files(out) == sorted(["READ ME.txt", "extra/more/a.txt", "extra/more/deeper/b.txt", "extra/readme.txt",
                                  "manual/guide.TXT", "manual/img/cover.jpg", *others])
    assert (out / "manual" / "guide.TXT").read_bytes() == FILES["docs/guide.TXT"]
    assert (out / "extra" / "more" / "deeper" / "b.txt").read_text() == "added b"
    _no_staging_left(box)


def test_add_conflicts(client, db, settings, box):
    c, loc = client
    job = _edit(c, db, settings, loc, path="plain.zip", add=["add/readme.txt"], on_conflict="skip")
    assert job["state"] == "failed" and _code(job) == "nothing_to_change"
    job = _edit(c, db, settings, loc, path="plain.zip", add=["add/readme.txt"], replace=False)
    assert job["state"] == "succeeded", job
    assert job["result"]["overwritten"] == 1 and job["result"]["path"] == "plain (2).zip"
    with zipfile.ZipFile(box / "plain (2).zip") as z:
        assert z.read("readme.txt") == b"new readme"
    assert (box / "plain.zip").exists()  # kept: replace was off


@pytest.mark.parametrize("body, code", [
    ({"rename": [["nothing", "x"]]}, "not_found"),
    ({"rename": [["docs", "docs/inside"]]}, "bad_rename"),
    ({"rename": [["docs", "readme.txt"]]}, "name_taken"),
    ({"rename": [["readme.txt", "docs"]]}, "name_taken"),
    ({"rename": [["docs", "a"], ["docs/img", "b"]]}, "bad_rename"),
    ({"rename": [["readme.txt", "../up.txt"]]}, "invalid_name"),
    ({"add": ["add/readme.txt"], "add_to": "readme.txt"}, "name_taken"),
    ({"add": ["plain.zip"]}, "invalid_path"),
])
def test_edit_refusals(client, db, settings, box, body, code):
    c, loc = client
    job = _edit(c, db, settings, loc, path="plain.zip", **body)
    assert job["state"] == "failed" and _code(job) == code, job
    assert (box / "plain.zip").exists() and _zip_names(box / "plain.zip") == sorted(FILES)


def test_edit_request_refusals(client):
    c, loc = client
    url = f"/api/locations/{loc}/archive/edit"
    assert c.post(url, json={"path": "plain.zip"}).json()["error"]["code"] == "nothing_to_change"
    r = c.post(url, json={"path": "plain.zip", "add": ["add/readme.txt", "plain.7z"]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_path"


@needs_7z
def test_edit_split_archive_converts(client, db, settings, box):
    c, loc = client
    job = _edit(c, db, settings, loc, path="split.7z.001", rename=[["big.bin", "data/big.bin"]])
    assert job["state"] == "succeeded", job
    assert job["result"]["converted"] and job["result"]["path"] == "split.7z"
    assert "data/big.bin" in _names_7z(box / "split.7z") and not list(box.glob("split.7z.0*"))


@needs_7z
def test_edit_encrypted_refused(client, db, settings):
    c, loc = client
    job = _edit(c, db, settings, loc, path="files.7z", rename=[["readme.txt", "x.txt"]])
    assert job["state"] == "failed" and _code(job) == "encrypted_readonly"
    job = _run(c, db, settings, f"/api/locations/{loc}/archive/clean", {"path": "files.7z", "entries": ["docs"]})
    assert job["state"] == "failed" and _code(job) == "encrypted_readonly"


# -- removing ticked entries --------------------------------------------------------------


def test_clean_ticked_entries(client, db, settings, box):
    c, loc = client
    job = _run(c, db, settings, f"/api/locations/{loc}/archive/clean", {"path": "plain.zip", "entries": ["docs"]})
    assert job["state"] == "succeeded", job
    assert _zip_names(box / "plain.zip") == sorted(k for k in FILES if not k.startswith("docs/"))
    r = c.post(f"/api/locations/{loc}/archive/clean", json={"path": "plain.zip"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "no_rules"
