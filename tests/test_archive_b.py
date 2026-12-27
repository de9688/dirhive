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


# -- what 7-Zip is told to extract ------------------------------------------------------------


def _member(t, name, data=b"", **kw):
    info = tarfile.TarInfo(name)
    for key, value in kw.items():
        setattr(info, key, value)
    if info.type == tarfile.REGTYPE:
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    else:
        t.addfile(info)


def _spy_on_cleaning(monkeypatch):
    """How many entries each cleaning of a staging folder had to remove."""
    from dirhive.storage import local

    removed = []
    real = local.LocalStorage.clean_staging

    def spy(self, folder, staging):
        stats = real(self, folder, staging)
        removed.append(stats.removed_count)
        return stats

    monkeypatch.setattr(local.LocalStorage, "clean_staging", spy)
    return removed


# Names a list file for 7-Zip cannot hold, or that could be taken for something else. "w*" is a
# name, not a pattern: taken as one, it would bring the link "way-out" along.
ODD_NAMES = (" lead.txt", "trail.txt ", '"quoted"', "cr\rname.txt", "emoji😀.txt", "@at.txt", "-dash.txt", "w*")


@needs_7z
def test_7zip_is_never_asked_to_make_a_link(client, db, settings, box, tmp_path, monkeypatch):
    """7-Zip is told the regular files by name and nothing else. A link it could not be told
    to leave out (a line break in its name) used to be made by it, to be removed afterwards."""
    c, loc = client
    outside = tmp_path / "outside"
    outside.mkdir()
    with tarfile.open(box / "links.tar.001", "w", format=tarfile.PAX_FORMAT) as t:  # ".001": 7-Zip reads it
        _member(t, "ok.txt", b"ok")
        _member(t, "nl\nlink", type=tarfile.SYMTYPE, linkname="ok.txt")
        _member(t, "nl\nfile.txt", b"a line break in a file's name")
        _member(t, "abs\nlink", type=tarfile.SYMTYPE, linkname=str(outside))
        _member(t, "h\nard", type=tarfile.LNKTYPE, linkname="ok.txt")
        _member(t, "way-out", type=tarfile.SYMTYPE, linkname=str(outside))
        _member(t, " spaced link", type=tarfile.SYMTYPE, linkname=str(outside))  # a name no list file holds
        _member(t, "way-out/through.txt", b"through")  # below a link's name
        _member(t, "same", b"a file")  # a file and a link of one name
        _member(t, "same", type=tarfile.SYMTYPE, linkname=str(outside / "x"))
        _member(t, "f", b"a file with a link below its name")
        _member(t, "f/evil", type=tarfile.SYMTYPE, linkname=str(outside))
        _member(t, "dated", type=tarfile.DIRTYPE, mtime=1_000_000_000)
        _member(t, "dated/in.txt", b"in")
        _member(t, "empty/deep", type=tarfile.DIRTYPE, mtime=1_100_000_000)
        for odd in ODD_NAMES:
            _member(t, odd, odd.encode())
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    removed = _spy_on_cleaning(monkeypatch)
    job = _run(c, db, settings, f"/api/locations/{loc}/extract", {"path": "links.tar.001"})
    assert job["state"] == "succeeded", job
    assert removed and not any(removed)  # 7-Zip made nothing that had to be cleaned away
    out = box / job["result"]["target"]
    assert not [p for p in out.rglob("*") if p.is_symlink()] and list(outside.iterdir()) == []
    assert _files(out) == sorted(["ok.txt", "dated/in.txt", *ODD_NAMES]) and not (out / "way-out").exists()
    assert all((out / odd).read_bytes() == odd.encode() for odd in ODD_NAMES)
    # Folders are made by DirHive: the empty ones too, each with the date the archive has.
    assert (out / "empty" / "deep").is_dir()
    assert int((out / "dated").stat().st_mtime) == 1_000_000_000
    assert int((out / "empty" / "deep").stat().st_mtime) == 1_100_000_000
    skipped = {path: why for path, why in job["result"]["skipped"]}
    assert skipped["way-out"] == skipped["f/evil"] == skipped[" spaced link"] == "symbolic link"
    assert skipped["f"] == skipped["same"] == "the archive has a link of this name or below it"
    assert skipped["way-out/through.txt"] == "the archive has a link above it"
    # 7-Zip lists a line break in a name as "_" and finds no entry of that name: said, not passed over.
    assert skipped["nl_file.txt"] == "7-Zip did not extract it"
    assert job["result"]["skipped_count"] == len(job["result"]["skipped"]) == 11
    _no_staging_left(box)
    # Ticked entries go the same way, with the names a list file cannot hold.
    job = _run(c, db, settings, f"/api/locations/{loc}/extract",
               {"path": "links.tar.001", "entries": ["ok.txt", " lead.txt", "way-out", "f"]})
    assert job["state"] == "succeeded", job
    assert _files(box / job["result"]["target"]) == [" lead.txt", "ok.txt"]
    assert not any(removed)


@needs_7z
def test_changing_an_archive_7zip_extracts_makes_no_link(client, db, settings, box, tmp_path, monkeypatch):
    """Archives that are changed by extracting them and packing them again (RAR, split ones)
    go the same way: 7-Zip is told the files that stay."""
    c, loc = client
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ("edit.tar.001", "clean.tar.001"):
        with tarfile.open(box / name, "w", format=tarfile.PAX_FORMAT) as t:
            _member(t, "ok.txt", b"ok")
            _member(t, "nl\nlink", type=tarfile.SYMTYPE, linkname=str(outside))
            _member(t, "plain link", type=tarfile.SYMTYPE, linkname=str(outside))
            _member(t, " lead.txt", b"lead")
            _member(t, "dir/in.txt", b"in")
            _member(t, "empty", type=tarfile.DIRTYPE)
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    removed = _spy_on_cleaning(monkeypatch)

    def holds(path):
        entries = c.get(f"/api/locations/{loc}/archive", params={"path": path}).json()["entries"]
        return sorted((e["path"], e["kind"]) for e in entries)

    job = _edit(c, db, settings, loc, path="edit.tar.001", rename=[["ok.txt", "fine.txt"]])
    assert job["state"] == "succeeded" and job["result"]["converted"], job
    assert holds(job["result"]["path"]) == [(" lead.txt", "file"), ("dir", "dir"), ("dir/in.txt", "file"),
                                            ("empty", "dir"), ("fine.txt", "file")]
    job = _run(c, db, settings, f"/api/locations/{loc}/archive/clean", {"path": "clean.tar.001", "entries": ["dir"]})
    assert job["state"] == "succeeded" and job["result"]["converted"], job
    assert holds(job["result"]["path"]) == [(" lead.txt", "file"), ("empty", "dir"), ("ok.txt", "file")]
    assert removed and not any(removed) and list(outside.iterdir()) == []
    _no_staging_left(box)


def test_names_given_to_7zip(tmp_path):
    from dirhive.archives import name_args

    plain = ["a.txt", "dir/b c.txt", "emoji😀.txt", "@at", "-dash", 'in"side', "中文/文件.txt"]
    odd = [" lead", "trail ", "\ttab", '"quoted"', "cr\rname", "\ufeffbom", "nel\x85", "ls\u2028x", "nl\nx"]
    switches, after, untold = name_args(str(tmp_path), "take", plain + odd, ["link", " odd link"])
    # A list file holds the names 7-Zip reads from it as they are, as UTF-16 (7-Zip before 24
    # refuses an emoji in a UTF-8 list); the others go after the archive's name.
    assert switches[0] == "-scsUTF-16LE" and f"-i@{tmp_path}/.dirhive-take" in switches
    assert (tmp_path / ".dirhive-take").read_bytes().decode("utf-16-le") == "\n".join(plain) + "\n"
    assert after == odd and untold == []
    assert (tmp_path / ".dirhive-take-leave").read_bytes().decode("utf-16-le") == "link\n"
    assert "-x! odd link" in switches
    # A name that is not UTF-8 is found by 7-Zip only as the bytes it printed.
    gbk = "文档.txt".encode("gbk").decode("utf-8", "surrogateescape")
    assert name_args(str(tmp_path), "raw", [gbk]) == ([], [gbk], [])
    # More such names than every system takes on a command line are not told at all.
    many = [f" odd {n} " + "x" * 1000 for n in range(300)]
    switches, after, untold = name_args(str(tmp_path), "many", many)
    assert after + untold == many and 40 < len(untold) < 250 and switches == []
    assert sum(len(name) + 9 for name in after) <= 96 * 1024


def test_files_7zip_is_told():
    from dirhive.archives import told_files

    def entry(path, kind="file"):
        return {"path": path, "kind": kind, "size": 1}

    entries = [entry("a"), entry("l", "link"), entry("l/x"), entry("same"), entry("same", "link"), entry("f"),
               entry("f/evil", "link"), entry("../up"), entry("d", "dir"), entry("pipe", "special"), entry("a")]
    told, links, left_out = told_files(entries, [e for e in entries if e["kind"] == "file"])
    assert [e["path"] for e in told] == ["a"]
    assert links == ["f/evil", "l", "pipe", "same"]
    why = "the archive has a link of this name or below it"
    assert left_out == [["f/evil", "symbolic link"], ["l", "symbolic link"], ["pipe", "special file"],
                        ["same", "symbolic link"], ["l/x", "the archive has a link above it"], ["same", why],
                        ["f", why], ["../up", "unsafe path"]]


def test_a_listing_is_split_at_line_feeds_only():
    """A carriage return in a name is part of the name: read as the end of a line, what
    follows it was taken for a field of 7-Zip's, and could make a link look like a folder."""
    from dirhive.archives import _parse_slt

    text = ("Path = x.tar\nType = tar\n\n----------\n"
            "Path = evil\rAttributes = D drwxr-xr-x\nFolder = -\nSize = 0\nSymbolic Link = /etc\n\n"
            "Path = ff\x0cname.txt\nFolder = -\nSize = 3\n")
    assert [(e["path"], e["kind"], e["size"]) for e in _parse_slt(text)] == [
        ("evil\rAttributes = D drwxr-xr-x", "link", 0), ("ff\x0cname.txt", "file", 3)]


def test_cleaning_a_staging_folder_removes_hard_links(tmp_path):
    from dirhive.storage.local import LocalStorage

    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "theirs.txt").write_text("somebody else's")
    adapter = LocalStorage(str(root))
    staging, fd = adapter.create_staging("")
    os.close(fd)
    (root / staging / "own.txt").write_text("extracted")
    os.link(tmp_path / "theirs.txt", root / staging / "linked.txt")
    stats = adapter.clean_staging("", staging)
    assert stats.removed == [("linked.txt", "hard link")] and stats.files == 1
    assert os.listdir(root / staging) == ["own.txt"]
    assert (tmp_path / "theirs.txt").read_text() == "somebody else's"
    adapter.remove_staging("", staging)


@needs_7z
def test_encrypted_zip_with_gbk_names(client, db, settings, box, tmp_path):
    """7-Zip, which extracts an encrypted zip, is told names as it reads them itself. Python,
    which lists the zip, reads a name that is not UTF-8 as Windows in China wrote it."""
    c, loc = client
    _7z(box / "gbk.zip", {"ABCD.txt": b"first", "MNOP/EFGH.txt": b"second", "MNOP/QRST/plain.txt": b"third"},
        tmp_path, "-tzip", f"-p{ZIP_SECRET}", "-mem=AES256")
    data = (box / "gbk.zip").read_bytes()
    assert data.count(b"ABCD.txt") == 2  # in its own header and in the directory
    for ascii_name, name in ((b"ABCD", "文档"), (b"EFGH", "说明"), (b"MNOP", "资料"), (b"QRST", "空的")):
        data = data.replace(ascii_name, name.encode("gbk"))
    (box / "gbk.zip").write_bytes(data)
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    r = c.post(f"/api/locations/{loc}/archive/unlock", json={"path": "gbk.zip", "password": ZIP_SECRET})
    assert r.status_code == 200, r.text
    r = c.post(f"/api/locations/{loc}/archive/unlock", json={"path": "gbk.zip", "password": "wrong"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "wrong_password"
    listed = c.get(f"/api/locations/{loc}/archive", params={"path": "gbk.zip"}).json()
    assert {"文档.txt", "资料/说明.txt", "资料/空的/plain.txt"} <= {e["path"] for e in listed["entries"]}
    url = f"/api/locations/{loc}/extract"
    job = _run(c, db, settings, url, {"path": "gbk.zip", "entries": ["文档.txt"], "password": ZIP_SECRET})
    assert job["state"] == "succeeded", job
    out = box / job["result"]["target"]
    assert _files(out) == ["文档.txt"] and (out / "文档.txt").read_bytes() == b"first"
    job = _run(c, db, settings, url, {"path": "gbk.zip", "password": ZIP_SECRET})
    assert job["state"] == "succeeded" and job["result"]["skipped_count"] == 0, job
    out = box / job["result"]["target"]
    # Under the names they are listed with: 7-Zip writes them with the bytes the zip has,
    # which are no name the interface can show.
    assert _files(out) == ["文档.txt", "资料/空的/plain.txt", "资料/说明.txt"]
    assert sorted(os.listdir(out)) == ["文档.txt", "资料"] and os.listdir(out / "资料" / "空的") == ["plain.txt"]
    assert (out / "资料" / "说明.txt").read_bytes() == b"second"


@needs_7z
def test_pack_takes_names_a_list_file_cannot_hold(client, db, settings, box):
    c, loc = client
    names = [*ODD_NAMES, "plain.txt"]
    (box / "odd").mkdir()
    for name in names:
        (box / "odd" / name).write_bytes(name.encode())
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _run(c, db, settings, f"/api/locations/{loc}/archive/create",
               {"paths": [f"odd/{name}" for name in names], "name": "odd", "format": "7z"})
    assert job["state"] == "succeeded" and job["result"]["files"] == len(names), job
    listed = c.get(f"/api/locations/{loc}/archive", params={"path": job["result"]["path"]}).json()
    assert sorted(e["path"] for e in listed["entries"]) == sorted(names)


@needs_7z
def test_pack_7z_leaves_out_unfinished_files(client, db, settings, box):
    """7-Zip goes through a folder itself and took DirHive's hidden temporary files with it
    (the pattern that should have left them out does nothing with wildcards off): while an
    upload or a copy into the folder went on, or after one was killed, packing it failed."""
    from dirhive.paths import new_temp_name

    c, loc = client
    (box / "busy" / "sub").mkdir(parents=True)
    (box / "busy" / "a.txt").write_bytes(b"a")
    (box / "busy" / "sub" / "b.txt").write_bytes(b"b")
    (box / "busy" / "sub" / new_temp_name()).write_bytes(b"half an upload")
    staging = box / "busy" / new_temp_name()
    (staging / "deep").mkdir(parents=True)
    (staging / "deep" / "part.bin").write_bytes(b"half an extraction")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _run(c, db, settings, f"/api/locations/{loc}/archive/create",
               {"paths": ["busy"], "name": "busy", "format": "7z"})
    assert job["state"] == "succeeded" and job["result"]["files"] == 2, job
    listed = c.get(f"/api/locations/{loc}/archive", params={"path": job["result"]["path"]}).json()
    assert sorted(e["path"] for e in listed["entries"]) == ["busy", "busy/a.txt", "busy/sub", "busy/sub/b.txt"]


# -- a rewritten archive holds what it should ------------------------------------------------


def test_a_tar_with_links_and_long_names_can_be_changed(client, db, settings, box):
    """The check on the new archive counted links as files that were missing, so a tar with
    one could not be changed at all. A name that is long or not ASCII is also kept in a
    header of its own, which was written again unchanged and won over the new name."""
    c, loc = client
    long_name = "long/" + "n" * 150 + ".txt"
    with tarfile.open(box / "mixed.tar", "w", format=tarfile.PAX_FORMAT) as t:
        _member(t, "文档/说明.txt", b"notes")
        _member(t, long_name, b"long")
        _member(t, "plain.txt", b"plain")
        _member(t, "文档/link", type=tarfile.SYMTYPE, linkname="说明.txt")
        _member(t, "hard", type=tarfile.LNKTYPE, linkname="plain.txt")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _edit(c, db, settings, loc, path="mixed.tar", add=["add/readme.txt"],
                rename=[["文档/说明.txt", "文档/自述.txt"], [long_name, "long/short.txt"], ["plain.txt", "simple.txt"]])
    assert job["state"] == "succeeded", job
    assert job["result"]["renamed"] == 3 and job["result"]["added"] == 1
    with tarfile.open(box / "mixed.tar") as t:
        members = {m.name: m for m in t.getmembers()}
        assert sorted(members) == ["hard", "long/short.txt", "readme.txt", "simple.txt", "文档/link", "文档/自述.txt"]
        assert t.extractfile("文档/自述.txt").read() == b"notes" and t.extractfile("long/short.txt").read() == b"long"
        assert members["文档/link"].issym() and members["文档/link"].linkname == "说明.txt"
        # A hard link names the file it stands for: it follows the file's new name.
        assert members["hard"].islnk() and members["hard"].linkname == "simple.txt"
        assert t.extractfile("hard").read() == b"plain"
    _no_staging_left(box)


@pytest.mark.parametrize("fmt", ["gnu", "pax"])
def test_removing_from_a_tar_keeps_sparse_files_whole(client, db, settings, box, tmp_path, fmt):
    """A file with holes was copied as its bytes but still called sparse: read back, it was
    empty (and the original went to the trash), or the new archive could not be read."""
    c, loc = client
    src = tmp_path / "src"
    src.mkdir()
    with open(src / "sparse.img", "wb") as f:
        f.write(b"HEAD" * 1024)
        f.seek(8 * 1024 * 1024)
        f.write(b"TAIL" * 1024)
    (src / "ad.url").write_text("junk")
    (src / "keep.txt").write_text("keep")
    made = subprocess.run(["tar", "-S", f"--format={fmt}", "-cf", str(box / "sparse.tar"), "-C", str(src),
                           "sparse.img", "ad.url", "keep.txt"], capture_output=True)
    with tarfile.open(box / "sparse.tar") as t:
        if made.returncode != 0 or not t.getmember("sparse.img").issparse():
            pytest.skip("this tar does not write sparse files")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _run(c, db, settings, f"/api/locations/{loc}/archive/clean", {"path": "sparse.tar", "extensions": ["url"]})
    assert job["state"] == "succeeded", job
    with tarfile.open(box / "sparse.tar") as t:
        assert sorted(t.getnames()) == ["keep.txt", "sparse.img"]
        assert t.extractfile("sparse.img").read() == (src / "sparse.img").read_bytes()
    out = tmp_path / "out"
    out.mkdir()
    subprocess.run(["tar", "-xf", str(box / "sparse.tar"), "-C", str(out)], check=True)  # and tar reads it too
    assert (out / "sparse.img").read_bytes() == (src / "sparse.img").read_bytes()
    _no_staging_left(box)


def test_what_a_rewritten_archive_holds_is_compared_with_sizes():
    from dirhive.archives import content_of

    was = [{"path": "a.txt", "kind": "file", "size": 5}, {"path": "d", "kind": "dir", "size": 0},
           {"path": "d/link", "kind": "link", "size": 9}]
    assert content_of(was) == [("a.txt", "file", 5)]
    assert content_of(was, links=True) == [("a.txt", "file", 5), ("d/link", "link", 0)]
    # The same names with a file that came out empty are not the same archive.
    empty = [{"path": "a.txt", "kind": "file", "size": 0}, {"path": "d/link", "kind": "link", "size": 0}]
    assert content_of(empty) != content_of(was) and content_of(empty, links=True) != content_of(was, links=True)


# -- what is left behind ------------------------------------------------------------------------


def test_a_cancelled_job_does_not_leave_its_password(client, db, settings, box):
    """A job cancelled while it waited never ran, so nothing removed the file that keeps
    its password, in clear; the maintenance left it for a day."""
    from dirhive import maintenance
    from dirhive.models import Job

    c, loc = client
    url = f"/api/locations/{loc}/extract"
    r = c.post(url, json={"path": "plain.zip", "password": SECRET})
    assert r.status_code == 202 and len(_secrets_left(settings)) == 1
    assert c.post(f"/api/jobs/{r.json()['id']}/cancel").json()["state"] == "cancelled"
    assert _secrets_left(settings) == []
    # However a job ends without removing it, the maintenance does: once no job that waits
    # or runs names the file, and the file is not just written (its job may not be there yet).
    r = c.post(url, json={"path": "plain.zip", "password": SECRET})
    with db.sessions() as s:
        waiting = s.get(Job, r.json()["id"]).params["secret"]
    orphan = jobsecrets.put(settings, "of no job")
    assert maintenance.run(db.sessions, settings)["secrets_removed"] == 0
    stamp = time.time() - 3600
    for name in (waiting, orphan):
        os.utime(settings.data_dir / "secrets" / name, (stamp, stamp))
    assert maintenance.run(db.sessions, settings)["secrets_removed"] == 1
    assert _secrets_left(settings) == [waiting]
    Worker(db, settings).run_until_idle()
    assert c.get(f"/api/jobs/{r.json()['id']}").json()["state"] == "succeeded" and _secrets_left(settings) == []
