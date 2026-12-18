# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Listing, previewing and extracting archives."""

import datetime
import io
import os
import shutil
import stat
import subprocess
import tarfile
import zipfile

import pytest
from fastapi.testclient import TestClient

from dirhive.api import create_app
from dirhive.archives import _parse_slt, _stem, archive_format
from dirhive.jobs import Worker
from dirhive.storage.local import LocalStorage

from conftest import PASSWORD, add_user

HAVE_7Z = shutil.which("7z") is not None
needs_7z = pytest.mark.skipif(not HAVE_7Z, reason="7-Zip is not installed")


class _GbkInfo(zipfile.ZipInfo):
    """What Windows zip tools in China write: GBK bytes and no UTF-8 flag."""

    def _encodeFilenameFlags(self):
        return self.filename.encode("gb18030"), self.flag_bits & ~0x800


def _zip(path, files: dict, *, gbk_names=False):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            info = (_GbkInfo if gbk_names else zipfile.ZipInfo)(name, date_time=(2024, 5, 6, 7, 8, 10))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)


def _mark_encrypted(path):
    """Set the "encrypted" flag on every entry (the data itself stays plain)."""
    data = bytearray(path.read_bytes())
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = 0
        while (at := data.find(signature, start)) >= 0:
            data[at + offset] |= 0x1
            start = at + 4
    path.write_bytes(bytes(data))


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "box"
    (root / "in").mkdir(parents=True)
    (root / "out").mkdir()
    _zip(root / "in" / "photos.zip", {"a.txt": "alpha", "sub/b.txt": "beta", "sub/deep/c.bin": b"\x00" * 3000})
    _zip(root / "in" / "中文.zip", {"文档/说明.txt": "中文内容".encode("gb18030")}, gbk_names=True)
    with tarfile.open(root / "in" / "code.tar.gz", "w:gz") as t:
        for name, data in {"src/main.py": b"print('hi')\n", "README": b"read me\n"}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 1_700_000_000
            t.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("src/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        t.addfile(link)
        hard = tarfile.TarInfo("hard")
        hard.type = tarfile.LNKTYPE
        hard.linkname = "/etc/hostname"
        t.addfile(hard)
    (root / "in" / "notes.txt").write_text("not an archive")
    (root / "in" / "broken.zip").write_bytes(b"PK\x03\x04 nonsense")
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


def _extract(c, db, settings, loc, path, **kw):
    r = c.post(f"/api/locations/{loc}/extract", json={"path": path, **kw})
    assert r.status_code == 202, r.text
    Worker(db, settings).run_until_idle()
    return c.get(f"/api/jobs/{r.json()['id']}").json()


def _no_staging_left(root):
    left = [p for p in root.rglob("*") if p.name.startswith(".dirhive-")]
    assert left == []


def test_formats_and_names():
    assert archive_format("a.zip") == "zip"
    assert archive_format("a.tar.gz") == "tar" and archive_format("a.TGZ") == "tar"
    assert archive_format("a.7z") == "7z" and archive_format("a.7z.002") == "7z"
    assert archive_format("a.part2.rar") == "rar" and archive_format("a.r00") == "rar"
    assert archive_format("a.z01") == "zip"
    assert archive_format("a.txt") is None and archive_format("a.gz") is None
    assert _stem("photos.zip") == "photos" and _stem("code.tar.gz") == "code"
    assert _stem("big.7z.001") == "big" and _stem("movie.part1.rar") == "movie"


def test_parse_7z_listing():
    text = ("7-Zip\n\n--\nPath = x.7z\nType = 7z\n\n----------\n"
            "Path = dir\nFolder = +\nSize = 0\nModified = 2026-12-18 10:00:00.1234567\nAttributes = D drwxr-xr-x\n"
            "Encrypted = -\n\n"
            "Path = dir/a.txt\nFolder = -\nSize = 5\nModified = 2026-12-18 10:00:01\nAttributes = A -rw-r--r--\n"
            "Encrypted = +\n\n"
            "Path = dir/l\nFolder = -\nSize = 11\nAttributes = A lrwxrwxrwx\nEncrypted = -\n")
    entries = _parse_slt(text, wall_clock=True)
    assert [(e["path"], e["kind"], e["size"], e["encrypted"]) for e in entries] == [
        ("dir", "dir", 0, False), ("dir/a.txt", "file", 5, True), ("dir/l", "link", 0, False)]
    assert entries[0]["mtime"] == "2026-12-18T10:00:00"
    utc = datetime.datetime(2026, 12, 18, 10, 0, 0).astimezone(datetime.UTC).isoformat()
    assert _parse_slt(text)[0]["mtime"] == utc


def test_entries_say_they_are_archives(client):
    c, loc = client
    items = {e["name"]: e for e in c.get(f"/api/locations/{loc}/entries", params={"path": "in"}).json()["items"]}
    assert items["photos.zip"]["archive"] == "zip"
    assert items["code.tar.gz"]["archive"] == "tar"
    assert items["notes.txt"]["archive"] is None
    features = c.get("/api/features").json()["archives"]
    assert features[:2] == ["zip", "tar"] and (("7z" in features) == HAVE_7Z)


def test_list_zip_and_tar(client):
    c, loc = client
    z = c.get(f"/api/locations/{loc}/archive", params={"path": "in/photos.zip"}).json()
    assert z["format"] == "zip" and not z["encrypted"] and z["files"] == 3 and z["total_size"] == 3009
    assert {e["path"] for e in z["entries"]} == {"a.txt", "sub/b.txt", "sub/deep/c.bin"}
    assert z["entries"][0]["mtime"] == "2024-05-06T07:08:10"
    gbk = c.get(f"/api/locations/{loc}/archive", params={"path": "in/中文.zip"}).json()
    assert [e["path"] for e in gbk["entries"]] == ["文档/说明.txt"]
    t = c.get(f"/api/locations/{loc}/archive", params={"path": "in/code.tar.gz"}).json()
    kinds = {e["path"]: e["kind"] for e in t["entries"]}
    assert kinds == {"src/main.py": "file", "README": "file", "src/link": "link", "hard": "link"}
    bad = c.get(f"/api/locations/{loc}/archive", params={"path": "in/broken.zip"})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "archive_unreadable"
    none = c.get(f"/api/locations/{loc}/archive", params={"path": "in/notes.txt"})
    assert none.status_code == 400 and none.json()["error"]["code"] == "not_an_archive"


def test_preview_inside_archives(client, box):
    c, loc = client
    text = c.get(f"/api/locations/{loc}/archive/text", params={"path": "in/中文.zip", "entry": "文档/说明.txt"}).json()
    assert text["text"] == "中文内容" and text["encoding"] == "gb18030"
    src = c.get(f"/api/locations/{loc}/archive/text", params={"path": "in/code.tar.gz", "entry": "src/main.py"}).json()
    assert src["text"] == "print('hi')\n"
    big = "x" * 400_000
    _zip(box / "in" / "big.zip", {"big.txt": big})
    part = c.get(f"/api/locations/{loc}/archive/text", params={"path": "in/big.zip", "entry": "big.txt"}).json()
    assert part["truncated"] and len(part["text"]) == 256 * 1024 and part["size"] == 400_000
    png = io.BytesIO()
    from PIL import Image
    Image.new("RGB", (4, 4), (255, 0, 0)).save(png, "PNG")
    _zip(box / "in" / "pics.zip", {"red.png": png.getvalue()})
    img = c.get(f"/api/locations/{loc}/archive/image", params={"path": "in/pics.zip", "entry": "red.png"})
    assert img.status_code == 200 and img.headers["content-type"] == "image/png" and img.content == png.getvalue()
    assert "sandbox" in img.headers["content-security-policy"]
    missing = c.get(f"/api/locations/{loc}/archive/text", params={"path": "in/photos.zip", "entry": "nope"})
    assert missing.status_code == 404
    folder = c.get(f"/api/locations/{loc}/archive/text", params={"path": "in/code.tar.gz", "entry": "src/link"})
    assert folder.status_code == 400


def test_extract_into_a_new_folder(client, db, settings, box):
    c, loc = client
    job = _extract(c, db, settings, loc, "in/photos.zip")
    assert job["state"] == "succeeded", job
    assert job["result"]["target"] == "in/photos" and job["result"]["files"] == 3
    assert (box / "in" / "photos" / "sub" / "deep" / "c.bin").read_bytes() == b"\x00" * 3000
    assert (box / "in" / "photos" / "a.txt").stat().st_mtime == pytest.approx(
        datetime.datetime(2024, 5, 6, 7, 8, 10).timestamp())  # local time, as unzip does
    assert stat.S_IMODE((box / "in" / "photos").stat().st_mode) == 0o755
    # In the index at once, and its contents after the queued index run.
    names = [e["name"] for e in c.get(f"/api/locations/{loc}/entries", params={"path": "in/photos"}).json()["items"]]
    assert names == ["sub", "a.txt"]
    # Again: a numbered folder, nothing replaced.
    again = _extract(c, db, settings, loc, "in/photos.zip")
    assert again["result"]["target"] == "in/photos (2)"
    _no_staging_left(box)


def test_extract_here_renames_what_is_taken(client, db, settings, box):
    c, loc = client
    (box / "out" / "a.txt").write_text("already here")
    job = _extract(c, db, settings, loc, "in/photos.zip", dest="out", into_folder=False)
    assert job["state"] == "succeeded", job
    assert sorted(job["result"]["created"]) == ["out/a (2).txt", "out/sub"]
    assert (box / "out" / "a.txt").read_text() == "already here"
    assert (box / "out" / "a (2).txt").read_text() == "alpha"
    _no_staging_left(box)


def test_links_and_unsafe_paths_are_not_extracted(client, db, settings, box, tmp_path):
    c, loc = client
    outside = tmp_path / "outside"
    outside.mkdir()
    with zipfile.ZipFile(box / "in" / "evil.zip", "w") as z:
        z.writestr("../../escape.txt", "no")
        z.writestr("/abs.txt", "abs")
        z.writestr(".dirhive/trash/x", "reserved")
        info = zipfile.ZipInfo("ln")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(info, str(outside))
        z.writestr("ln/through.txt", "through the link")
        z.writestr("ok.txt", "fine")
    job = _extract(c, db, settings, loc, "in/evil.zip")
    assert job["state"] == "succeeded", job
    made = box / "in" / "evil"
    assert sorted(p.name for p in made.iterdir()) == ["abs.txt", "ln", "ok.txt"]
    assert (made / "ln").is_dir() and not (made / "ln").is_symlink()  # a real folder, made for ln/through.txt
    assert list(outside.iterdir()) == []
    assert not (tmp_path / "escape.txt").exists() and not (box / "escape.txt").exists()
    why = {tuple(s) for s in job["result"]["skipped"]}
    assert ("../../escape.txt", "unsafe path") in why and ("ln", "symbolic link") in why
    assert (".dirhive", "reserved name") in why

    tar = _extract(c, db, settings, loc, "in/code.tar.gz")
    assert tar["state"] == "succeeded"
    code = box / "in" / "code"
    assert (code / "src" / "main.py").read_text() == "print('hi')\n" and not (code / "src" / "link").exists()
    assert not (code / "hard").exists() and tar["result"]["skipped_count"] == 2
    _no_staging_left(box)


def test_encrypted_and_broken_archives_are_refused(client, db, settings, box):
    c, loc = client
    _zip(box / "in" / "locked.zip", {"secret.txt": "x"})
    _mark_encrypted(box / "in" / "locked.zip")
    listing = c.get(f"/api/locations/{loc}/archive", params={"path": "in/locked.zip"}).json()
    assert listing["encrypted_entries"] == 1 and listing["entries"][0]["encrypted"]
    preview = c.get(f"/api/locations/{loc}/archive/text", params={"path": "in/locked.zip", "entry": "secret.txt"})
    assert preview.status_code == 422 and preview.json()["error"]["code"] == "encrypted_archive"
    job = _extract(c, db, settings, loc, "in/locked.zip")
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "encrypted_archive"
    broken = _extract(c, db, settings, loc, "in/broken.zip")
    assert broken["state"] == "failed"
    assert not (box / "in" / "locked").exists() and not (box / "in" / "broken").exists()
    _no_staging_left(box)


def test_not_enough_space(client, db, settings, box, monkeypatch):
    c, loc = client
    monkeypatch.setattr(LocalStorage, "free_space", lambda self, path: 1000)
    job = _extract(c, db, settings, loc, "in/photos.zip")
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "not_enough_space"
    _no_staging_left(box)


def test_extracting_needs_write_access(client, db, settings):
    c, loc = client
    uid = add_user(db, "reader")
    c.put(f"/api/users/{uid}/grants/{loc}", json={"level": "read"})
    with TestClient(c.app) as r:
        signed_in = r.post("/api/auth/login", json={"username": "reader", "password": PASSWORD})
        r.headers["X-CSRF-Token"] = signed_in.json()["csrf_token"]
        assert r.get(f"/api/locations/{loc}/archive", params={"path": "in/photos.zip"}).status_code == 200
        assert r.post(f"/api/locations/{loc}/extract", json={"path": "in/photos.zip"}).status_code == 403


@needs_7z
def test_7z_and_split_volumes(client, db, settings, box, tmp_path):
    c, loc = client
    src = tmp_path / "src"
    (src / "docs").mkdir(parents=True)
    (src / "docs" / "readme.txt").write_text("from 7z")
    (src / "noise.bin").write_bytes(os.urandom(200_000))
    run = lambda *a: subprocess.run(["7z", *a], cwd=src, check=True, capture_output=True)  # noqa: E731
    run("a", str(box / "in" / "pack.7z"), "docs", "noise.bin")
    run("a", "-v60k", str(box / "in" / "split.7z"), "docs", "noise.bin")
    assert (box / "in" / "split.7z.004").exists()

    listing = c.get(f"/api/locations/{loc}/archive", params={"path": "in/pack.7z"}).json()
    assert listing["format"] == "7z" and {e["path"] for e in listing["entries"]} >= {"docs/readme.txt", "noise.bin"}
    text = c.get(f"/api/locations/{loc}/archive/text", params={"path": "in/pack.7z", "entry": "docs/readme.txt"}).json()
    assert text["text"] == "from 7z"
    # Any volume opens the whole set.
    split = c.get(f"/api/locations/{loc}/archive", params={"path": "in/split.7z.003"}).json()
    assert split["volumes"] == [f"split.7z.00{n}" for n in range(1, 5)] and split["files"] == 2

    job = _extract(c, db, settings, loc, "in/split.7z.002")
    assert job["state"] == "succeeded", job
    assert job["result"]["target"] == "in/split"
    assert (box / "in" / "split" / "noise.bin").read_bytes() == (src / "noise.bin").read_bytes()
    assert (box / "in" / "split" / "docs" / "readme.txt").read_text() == "from 7z"

    (box / "in" / "split.7z.003").unlink()
    gap = c.get(f"/api/locations/{loc}/archive", params={"path": "in/split.7z.001"})
    assert gap.status_code == 422 and gap.json()["error"]["code"] == "missing_volume"
    _no_staging_left(box)


@needs_7z
def test_7z_links_are_not_kept(client, db, settings, box, tmp_path):
    c, loc = client
    src = tmp_path / "src"
    src.mkdir()
    (src / "file.txt").write_text("data")
    os.symlink("/etc/passwd", src / "abs-link")
    os.symlink("file.txt", src / "rel-link")
    subprocess.run(["7z", "a", "-snl", str(box / "in" / "links.7z"), "."], cwd=src, check=True, capture_output=True)
    job = _extract(c, db, settings, loc, "in/links.7z")
    assert job["state"] == "succeeded", job
    out = box / "in" / "links"
    assert sorted(p.name for p in out.iterdir()) == ["file.txt"]
    assert {tuple(s)[1] for s in job["result"]["skipped"]} == {"symbolic link"}
    _no_staging_left(box)
