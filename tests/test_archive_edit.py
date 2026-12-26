# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Extracting only some entries of an archive, and removing entries from one."""

import io
import os
import shutil
import subprocess
import tarfile
import zipfile

import pytest
from fastapi.testclient import TestClient

from dirhive import archives
from dirhive.api import create_app
from dirhive.archive_rules import Rules, is_mac_junk
from dirhive.jobs import Worker

from conftest import PASSWORD, add_user

HAVE_7Z = shutil.which("7z") is not None
needs_7z = pytest.mark.skipif(not HAVE_7Z, reason="7-Zip is not installed")

FILES = {
    "readme.txt": b"top readme",
    "docs/guide.TXT": b"guide",
    "docs/img/cover.jpg": b"\xff\xd8jpeg",
    "ads/visit.url": b"[InternetShortcut]",
    "ads/more/promo.html": b"<p>buy</p>",
    "deep/readme.txt": b"another readme",
    "__MACOSX/._readme.txt": b"resource fork",
    "data.bin": b"\x00" * 5000,
}


class _GbkInfo(zipfile.ZipInfo):
    """What Windows zip tools in China write: GBK bytes and no UTF-8 flag."""

    def _encodeFilenameFlags(self):
        return self.filename.encode("gb18030"), self.flag_bits & ~0x800


def _zip(path, files: dict, *, gbk=False):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            info = (_GbkInfo if gbk else zipfile.ZipInfo)(name, date_time=(2024, 5, 6, 7, 8, 10))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)


def _tar(path, files: dict, mode="w:gz"):
    with tarfile.open(path, mode) as t:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 1_700_000_000
            t.addfile(info, io.BytesIO(data))


def _7z(path, files: dict, tmp, *extra):
    src = tmp / f"src-{path.name}"
    for name, data in files.items():
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        (src / name).write_bytes(data)
    subprocess.run(["7z", "a", "-bd", *extra, str(path), "."], cwd=src, check=True, capture_output=True)
    shutil.rmtree(src)


def _names_zip(path):
    with zipfile.ZipFile(path) as z:
        return sorted(i.filename for i in z.infolist() if not i.is_dir())


def _names_7z(path):
    out = subprocess.run(["7z", "l", "-slt", "-ba", str(path)], capture_output=True, check=True, text=True).stdout
    names, folder = [], False
    for block in out.split("\n\n"):
        fields = dict(line.split(" = ", 1) for line in block.splitlines() if " = " in line)
        folder = fields.get("Folder") == "+" or fields.get("Attributes", "").startswith("D")
        if "Path" in fields and not folder:
            names.append(fields["Path"])
    return sorted(names)


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "box"
    root.mkdir()
    _zip(root / "mixed.zip", FILES)
    _tar(root / "mixed.tar.gz", FILES)
    _zip(root / "中文.zip", {"文档/说明.txt": "中文".encode("gb18030"), "广告/点我.url": b"x"}, gbk=True)
    if HAVE_7Z:
        _7z(root / "mixed.7z", FILES, tmp_path)
        _7z(root / "split.7z", FILES | {"big.bin": bytes(range(256)) * 2000}, tmp_path, "-v100k", "-mx=0")
    return root


@pytest.fixture
def client(db, settings, box):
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


def _no_staging_left(root):
    assert [p for p in root.rglob("*") if p.name.startswith(".dirhive-") and "trash" not in str(p)] == []


# -- the rules -----------------------------------------------------------------------------


def _entries(paths, dirs=()):
    return [{"path": p, "kind": "file"} for p in paths] + [{"path": d, "kind": "dir"} for d in dirs]


def test_rules_choose_by_extension_name_and_path():
    entries = _entries(FILES)
    pick = lambda **kw: sorted(Rules.parse(kw.get("e"), kw.get("p")).select(entries))  # noqa: E731
    assert pick(e=["txt"]) == ["__MACOSX/._readme.txt", "deep/readme.txt", "docs/guide.TXT", "readme.txt"]
    assert pick(e=[".JPG", "*.url"]) == ["ads/visit.url", "docs/img/cover.jpg"]
    # A name matches at any depth; a folder takes what is below it, listed or not.
    assert pick(p=["readme.txt"]) == ["deep/readme.txt", "readme.txt"]
    assert pick(p=["ads"]) == ["ads/more/promo.html", "ads/visit.url"]
    assert pick(p=["__macosx/"]) == ["__MACOSX/._readme.txt"]
    assert pick(p=["readme.txt/"]) == []  # only folders
    # With a slash the whole path is matched, from the top.
    assert pick(p=["readme.txt", "docs/*"]) == ["deep/readme.txt", "docs/guide.TXT", "docs/img/cover.jpg",
                                                "readme.txt"]
    assert pick(p=["/readme.txt"]) == ["deep/readme.txt", "readme.txt"]
    assert pick(p=["deep/readme.txt"]) == ["deep/readme.txt"]
    assert pick(p=["*.htm?"]) == ["ads/more/promo.html"]
    assert Rules.parse([], ["  ", ""]).select(entries) == set()
    tar_like = [{"path": "./a/b.txt", "kind": "file"}, {"path": "./a", "kind": "dir"}]
    assert Rules.parse([], ["a"]).select(tar_like) == {"./a/b.txt", "./a"}
    with pytest.raises(ValueError):
        Rules.parse([f"e{i}" for i in range(201)], [])


# -- extracting some entries ---------------------------------------------------------------


@pytest.mark.parametrize("name", ["mixed.zip", "mixed.tar.gz", pytest.param("mixed.7z", marks=needs_7z)])
def test_extract_only_matching(client, db, settings, box, name):
    c, loc = client
    job = _run(c, db, settings, f"/api/locations/{loc}/extract",
               {"path": name, "extensions": ["txt"], "patterns": ["__MACOSX"], "dest": "", "into_folder": True,
                "skip_junk": False})
    assert job["state"] == "succeeded", job
    out = box / job["result"]["target"]
    got = sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file())
    assert got == ["__MACOSX/._readme.txt", "deep/readme.txt", "docs/guide.TXT", "readme.txt"]
    assert job["result"]["chosen"] == 4
    _no_staging_left(box)


@pytest.mark.parametrize("name", ["mixed.zip", pytest.param("mixed.7z", marks=needs_7z)])
def test_extract_flat(client, db, settings, box, name):
    c, loc = client
    job = _run(c, db, settings, f"/api/locations/{loc}/extract",
               {"path": name, "extensions": ["txt"], "flatten": True})
    assert job["state"] == "succeeded", job
    out = box / job["result"]["target"]
    assert sorted(p.name for p in out.iterdir()) == ["guide.TXT", "readme (2).txt", "readme.txt"]
    assert job["result"]["junk_skipped"] == 1
    assert all(p.is_file() for p in out.iterdir())
    # Straight into the folder, without a new one: taken names get a number there too.
    job = _run(c, db, settings, f"/api/locations/{loc}/extract",
               {"path": name, "patterns": ["cover.jpg"], "flatten": True, "into_folder": False})
    assert job["state"] == "succeeded" and (box / "cover.jpg").read_bytes() == b"\xff\xd8jpeg"
    _no_staging_left(box)


def test_extract_no_match_is_an_error(client, db, settings, box):
    c, loc = client
    job = _run(c, db, settings, f"/api/locations/{loc}/extract", {"path": "mixed.zip", "extensions": ["docx"]})
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "no_match"
    long = c.post(f"/api/locations/{loc}/extract", json={"path": "mixed.zip", "patterns": ["x" * 600]})
    assert long.status_code == 400 and long.json()["error"]["code"] == "bad_rules"


MAC = {
    "photos/a.jpg": b"jpeg",
    "photos/._a.jpg": b"fork",
    "photos/.DS_Store": b"settings",
    "__MACOSX/photos/._a.jpg": b"fork",
    "notes.txt": b"notes",
}


def test_mac_junk_names():
    assert [n for n in ["__MACOSX/x/._a.jpg", "__macosx", "a/.DS_Store", "./a/._b", "a/b._c", "a/.hidden",
                        "macosx/a.txt", "DS_Store"] if is_mac_junk(n)] == ["__MACOSX/x/._a.jpg", "__macosx",
                                                                       "a/.DS_Store", "./a/._b"]


@pytest.mark.parametrize("kind", ["zip", "tar.gz", pytest.param("7z", marks=needs_7z)])
def test_extract_skips_mac_junk(client, db, settings, box, tmp_path, kind):
    c, loc = client
    name = f"mac.{kind}"
    if kind == "zip":
        _zip(box / name, MAC)
        with zipfile.ZipFile(box / name, "a") as z:
            z.writestr("empty/", b"")  # an empty folder stays
    elif kind == "tar.gz":
        _tar(box / name, MAC)
    else:
        _7z(box / name, MAC, tmp_path)
    url = f"/api/locations/{loc}/extract"

    job = _run(c, db, settings, url, {"path": name})  # everything: the clutter is left out
    assert job["state"] == "succeeded", job
    out = box / job["result"]["target"]
    assert sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()) == ["notes.txt", "photos/a.jpg"]
    assert not (out / "__MACOSX").exists()
    assert (out / "empty").is_dir() == (kind == "zip")
    assert job["result"]["junk_skipped"] == 3 and job["result"]["chosen"] is None

    job = _run(c, db, settings, url, {"path": name, "extensions": ["jpg"], "flatten": True})  # with rules too
    assert job["state"] == "succeeded", job
    assert [p.name for p in (box / job["result"]["target"]).iterdir()] == ["a.jpg"]
    assert job["result"]["chosen"] == 1 and job["result"]["junk_skipped"] == 2

    job = _run(c, db, settings, url, {"path": name, "patterns": ["__MACOSX"]})  # only clutter chosen
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "no_match"

    job = _run(c, db, settings, url, {"path": name, "skip_junk": False})  # asked for: all of it
    out = box / job["result"]["target"]
    assert len([p for p in out.rglob("*") if p.is_file()]) == 5 and job["result"]["junk_skipped"] == 0
    _no_staging_left(box)


# -- removing entries ----------------------------------------------------------------------


def _clean(c, db, settings, loc, path, **kw):
    return _run(c, db, settings, f"/api/locations/{loc}/archive/clean", {"path": path, **kw})


def _trash(c, loc):
    return {i["original_path"] for i in c.get(f"/api/locations/{loc}/trash").json()["items"]}


def test_clean_zip_replaces_it_and_keeps_the_old_one_in_the_trash(client, db, settings, box):
    c, loc = client
    before = (box / "mixed.zip").stat().st_size
    job = _clean(c, db, settings, loc, "mixed.zip", extensions=["url", "html"], patterns=["__MACOSX", "data.bin"])
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["path"] == "mixed.zip" and r["removed"] == 4 and r["kept"] == 4 and r["replaced"]
    assert r["old_size"] == before and r["new_size"] < before
    assert _names_zip(box / "mixed.zip") == ["deep/readme.txt", "docs/guide.TXT", "docs/img/cover.jpg",
                                             "readme.txt"]
    with zipfile.ZipFile(box / "mixed.zip") as z:
        assert z.read("docs/guide.TXT") == b"guide" and z.getinfo("readme.txt").date_time == (2024, 5, 6, 7, 8, 10)
        assert z.testzip() is None
    assert _trash(c, loc) == {"mixed.zip"}
    listed = c.get(f"/api/locations/{loc}/archive", params={"path": "mixed.zip"}).json()
    assert listed["files"] == 4
    entry = c.get(f"/api/locations/{loc}/entry", params={"path": "mixed.zip"}).json()
    assert entry["size"] == r["new_size"]
    _no_staging_left(box)


def test_clean_gbk_zip_matches_the_names_as_shown(client, db, settings, box):
    c, loc = client
    job = _clean(c, db, settings, loc, "中文.zip", patterns=["广告"])
    assert job["state"] == "succeeded", job
    assert _names_zip(box / "中文.zip") == ["文档/说明.txt"]


def test_clean_tar_keeps_its_compression(client, db, settings, box):
    c, loc = client
    job = _clean(c, db, settings, loc, "mixed.tar.gz", patterns=["ads/", "*.bin"], replace=False)
    assert job["state"] == "succeeded", job
    assert job["result"]["path"] == "mixed (2).tar.gz" and not job["result"]["replaced"]
    with tarfile.open(box / "mixed (2).tar.gz", "r:gz") as t:
        assert sorted(t.getnames()) == ["__MACOSX/._readme.txt", "deep/readme.txt", "docs/guide.TXT",
                                        "docs/img/cover.jpg", "readme.txt"]
        assert t.extractfile("readme.txt").read() == b"top readme"
    assert (box / "mixed.tar.gz").exists() and _trash(c, loc) == set()


@needs_7z
def test_clean_7z(client, db, settings, box):
    c, loc = client
    original = (box / "mixed.7z").read_bytes()
    job = _clean(c, db, settings, loc, "mixed.7z", patterns=["ads", "__MACOSX", "deep/readme.txt"], replace=False)
    assert job["state"] == "succeeded", job
    assert (box / "mixed.7z").read_bytes() == original  # never written to
    assert _names_7z(box / "mixed (2).7z") == ["data.bin", "docs/guide.TXT", "docs/img/cover.jpg", "readme.txt"]
    job = _clean(c, db, settings, loc, "mixed.7z", extensions=["bin"])
    assert job["state"] == "succeeded" and job["result"]["path"] == "mixed.7z"
    assert "data.bin" not in _names_7z(box / "mixed.7z") and _trash(c, loc) == {"mixed.7z"}
    _no_staging_left(box)


@needs_7z
def test_clean_split_archive_becomes_one_7z(client, db, settings, box):
    c, loc = client
    volumes = sorted(p.name for p in box.glob("split.7z.*"))
    assert len(volumes) > 1
    job = _clean(c, db, settings, loc, "split.7z.002", patterns=["ads", "*.bin"])
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["converted"] and r["format"] == "7z" and r["path"] == "split.7z"
    assert _names_7z(box / "split.7z") == ["__MACOSX/._readme.txt", "deep/readme.txt", "docs/guide.TXT",
                                           "docs/img/cover.jpg", "readme.txt"]
    assert not list(box.glob("split.7z.0*")) and _trash(c, loc) == set(volumes)
    # Or as zip.
    _7z(box / "again.7z", FILES, box.parent, "-v1k")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _clean(c, db, settings, loc, "again.7z.001", extensions=["url"], convert_to="zip")
    assert job["state"] == "succeeded", job
    assert job["result"]["path"] == "again.zip" and len(_names_zip(box / "again.zip")) == len(FILES) - 1
    _no_staging_left(box)


def test_clean_refuses_what_it_cannot_do(client, db, settings, box):
    c, loc = client
    none = c.post(f"/api/locations/{loc}/archive/clean", json={"path": "mixed.zip"})
    assert none.status_code == 400 and none.json()["error"]["code"] == "no_rules"
    job = _clean(c, db, settings, loc, "mixed.zip", extensions=["docx"])
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "no_match"
    job = _clean(c, db, settings, loc, "mixed.zip", patterns=["*"])
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "nothing_left"
    _zip(box / "locked.zip", {"a.txt": b"a", "b.url": b"b"})
    data = bytearray((box / "locked.zip").read_bytes())
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = 0
        while (at := data.find(signature, start)) >= 0:
            data[at + offset] |= 0x1
            start = at + 4
    (box / "locked.zip").write_bytes(bytes(data))
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _clean(c, db, settings, loc, "locked.zip", extensions=["url"])
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "encrypted_readonly"
    assert _names_zip(box / "mixed.zip") == sorted(FILES)
    _no_staging_left(box)


def test_clean_stops_when_the_new_archive_does_not_check_out(client, db, settings, box, monkeypatch):
    c, loc = client
    monkeypatch.setattr(archives, "_list_new", lambda *a: [])
    before = (box / "mixed.zip").read_bytes()
    job = _clean(c, db, settings, loc, "mixed.zip", extensions=["url"])
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "verify_failed"
    assert (box / "mixed.zip").read_bytes() == before and _trash(c, loc) == set()
    _no_staging_left(box)


# -- an archive that is being changed by something else too -----------------------------------


def test_two_jobs_on_one_archive_both_take_effect(client, db, settings, box):
    c, loc = client
    (box / "notes.txt").write_text("added")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    clean = c.post(f"/api/locations/{loc}/archive/clean", json={"path": "mixed.zip", "extensions": ["url"]})
    edit = c.post(f"/api/locations/{loc}/archive/edit", json={"path": "mixed.zip", "add": ["notes.txt"]})
    assert clean.status_code == 202 and edit.status_code == 202, (clean.text, edit.text)
    worker = Worker(db, settings)
    # Not both at once: the second works on what the first leaves.
    assert worker.start_available() == 1 and worker.join(60)
    assert worker.start_available() == 1 and worker.join(60)
    for r in (clean, edit):
        job = c.get(f"/api/jobs/{r.json()['id']}").json()
        assert job["state"] == "succeeded", job
    names = _names_zip(box / "mixed.zip")
    assert "ads/visit.url" not in names and "notes.txt" in names
    _no_staging_left(box)


@pytest.mark.parametrize("kind", ["clean", "edit"])
def test_an_archive_replaced_meanwhile_is_not_taken_away(client, db, settings, box, monkeypatch, kind):
    c, loc = client
    (box / "notes.txt").write_text("added")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    from dirhive import archive_edit

    real = archives._list_new

    def upload_first(*args):
        # Someone puts a new version there while the job is checking the archive it made.
        _zip(box / "new.zip", {"newer.txt": b"a newer version"})
        os.replace(box / "new.zip", box / "mixed.zip")
        return real(*args)
    monkeypatch.setattr(archives if kind == "clean" else archive_edit, "_list_new", upload_first)
    body = {"extensions": ["url"]} if kind == "clean" else {"add": ["notes.txt"]}
    job = _run(c, db, settings, f"/api/locations/{loc}/archive/{kind}", {"path": "mixed.zip", **body})
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "changed", job
    assert _names_zip(box / "mixed.zip") == ["newer.txt"] and _trash(c, loc) == set()
    assert not (box / ".dirhive" / "trash").exists() or list((box / ".dirhive" / "trash").iterdir()) == []
    _no_staging_left(box)
