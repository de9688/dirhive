# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Extracting ticked entries, names that are taken, the archive to the trash; packing."""

import os
import shutil
import subprocess
import zipfile

import pytest
from fastapi.testclient import TestClient

from dirhive.api import create_app
from dirhive.archive_rules import pick
from dirhive.jobs import Worker

from conftest import PASSWORD, add_user
from test_archive_edit import FILES, HAVE_7Z, _7z, _names_7z, _no_staging_left, _zip

needs_7z = pytest.mark.skipif(not HAVE_7Z, reason="7-Zip is not installed")


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "box"
    root.mkdir()
    _zip(root / "mixed.zip", FILES)
    if HAVE_7Z:
        _7z(root / "mixed.7z", FILES, tmp_path)
        _7z(root / "split.7z", FILES | {"big.bin": bytes(range(256)) * 2000}, tmp_path, "-v100k", "-mx=0")
    src = root / "src"
    (src / "docs" / "empty").mkdir(parents=True)
    (src / "docs" / "a.txt").write_text("alpha")
    (src / "docs" / "sub").mkdir()
    (src / "docs" / "sub" / "b.bin").write_bytes(os.urandom(3000))
    (src / "docs" / ".hidden").write_text("dot")
    (src / "note.txt").write_text("note")
    os.symlink("/etc/passwd", src / "docs" / "link")
    os.mkfifo(src / "docs" / "pipe")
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


def _files(folder):
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())


def _trash(c, loc):
    return sorted(i["original_path"] for i in c.get(f"/api/locations/{loc}/trash").json()["items"])


# -- ticked entries ----------------------------------------------------------------------


def test_pick():
    entries = [{"path": p, "kind": "file"} for p in FILES] + [{"path": "./x/y.txt", "kind": "file"}]
    assert sorted(pick(entries, ["docs", "readme.txt", "x/"])) == [
        "./x/y.txt", "docs/guide.TXT", "docs/img/cover.jpg", "readme.txt"]
    assert pick(entries, ["doc"]) == set()  # whole names only
    assert pick(entries, ["", "/"]) == set()


@pytest.mark.parametrize("name", ["mixed.zip", pytest.param("mixed.7z", marks=needs_7z)])
def test_extract_ticked_entries(client, db, settings, box, name):
    c, loc = client
    job = _run(c, db, settings, f"/api/locations/{loc}/extract", {"path": name, "entries": ["docs", "readme.txt"]})
    assert job["state"] == "succeeded", job
    assert _files(box / job["result"]["target"]) == ["docs/guide.TXT", "docs/img/cover.jpg", "readme.txt"]
    # With rules too: what both choose.
    job = _run(c, db, settings, f"/api/locations/{loc}/extract",
               {"path": name, "entries": ["docs"], "extensions": ["jpg"]})
    assert _files(box / job["result"]["target"]) == ["docs/img/cover.jpg"]
    job = _run(c, db, settings, f"/api/locations/{loc}/extract", {"path": name, "entries": ["nothing"]})
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "no_match"


# -- names that are taken ----------------------------------------------------------------


@pytest.mark.parametrize("policy", ["rename", "skip", "replace"])
def test_extract_here_with_taken_names(client, db, settings, box, policy):
    c, loc = client
    (box / "readme.txt").write_text("old")
    (box / "docs").mkdir()
    (box / "docs" / "mine.txt").write_text("mine")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _run(c, db, settings, f"/api/locations/{loc}/extract",
               {"path": "mixed.zip", "entries": ["readme.txt", "docs"], "into_folder": False, "on_conflict": policy})
    assert job["state"] == "succeeded", job
    r = job["result"]
    if policy == "rename":
        assert (box / "readme.txt").read_text() == "old" and (box / "readme (2).txt").read_text() == "top readme"
        assert (box / "docs (2)" / "guide.TXT").exists() and r["renamed"] == 2
    elif policy == "skip":
        assert (box / "readme.txt").read_text() == "old" and not (box / "readme (2).txt").exists()
        assert sorted(r["kept_existing"]) == ["docs", "readme.txt"] and r["kept_existing_count"] == 2
        assert sorted(p.name for p in (box / "docs").iterdir()) == ["mine.txt"]
    else:
        # The folder that is there is gone into, not replaced whole: what it has besides stays.
        assert (box / "readme.txt").read_text() == "top readme"
        assert sorted(p.name for p in (box / "docs").iterdir()) == ["guide.TXT", "img", "mine.txt"]
        assert (box / "docs" / "mine.txt").read_text() == "mine"
        assert r["replaced"] == ["readme.txt"] and _trash(c, loc) == ["readme.txt"]
    _no_staging_left(box)


def test_replace_takes_only_what_the_archive_has_out_of_a_folder(client, db, settings, box):
    c, loc = client
    (box / "docs" / "img" / "old").mkdir(parents=True)
    (box / "docs" / "guide.TXT").write_text("old guide")
    (box / "docs" / "mine.txt").write_text("mine")
    (box / "docs" / "img" / "cover.jpg").write_text("old cover")
    (box / "docs" / "img" / "old" / "scan.jpg").write_text("mine too")
    (box / "deep").write_text("a file where the archive has a folder")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _run(c, db, settings, f"/api/locations/{loc}/extract",
               {"path": "mixed.zip", "entries": ["docs", "deep"], "into_folder": False, "on_conflict": "replace"})
    assert job["state"] == "succeeded", job
    assert _files(box / "docs") == ["guide.TXT", "img/cover.jpg", "img/old/scan.jpg", "mine.txt"]
    assert (box / "docs" / "guide.TXT").read_bytes() == FILES["docs/guide.TXT"]
    assert (box / "docs" / "img" / "cover.jpg").read_bytes() == FILES["docs/img/cover.jpg"]
    assert (box / "deep" / "readme.txt").read_bytes() == FILES["deep/readme.txt"]
    taken = ["deep", "docs/guide.TXT", "docs/img/cover.jpg"]
    assert sorted(job["result"]["replaced"]) == taken and job["result"]["replaced_count"] == 3
    assert _trash(c, loc) == taken
    # The search index has what is on the disk now.
    listed = c.get(f"/api/locations/{loc}/entries", params={"path": "docs"}).json()["items"]
    assert {e["name"]: e["size"] for e in listed} == {"guide.TXT": 5, "mine.txt": 4,
                                                      "img": len(FILES["docs/img/cover.jpg"]) + len("mine too")}
    _no_staging_left(box)


def test_a_replace_that_fails_lists_what_it_moved_to_the_trash(client, db, settings, box, monkeypatch):
    from dirhive.storage.base import StorageError
    from dirhive.storage.local import LocalStorage

    c, loc = client
    (box / "data.bin").write_text("old data")
    (box / "readme.txt").write_text("old readme")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    real = LocalStorage.adopt_staging

    def adopt(self, folder, staging, item, name):
        if item == "readme.txt":
            raise StorageError(name, "the disk went away", code="io_error", status=500)
        return real(self, folder, staging, item, name)
    monkeypatch.setattr(LocalStorage, "adopt_staging", adopt)
    job = _run(c, db, settings, f"/api/locations/{loc}/extract",
               {"path": "mixed.zip", "entries": ["data.bin", "readme.txt"], "into_folder": False,
                "on_conflict": "replace", "trash_source": True})
    assert job["state"] == "failed", job
    # The one that could not be put in place is back; the one that was is new, and what it
    # replaced is in the trash list, where it can be restored from (and is seen before the
    # trash is emptied).
    assert (box / "readme.txt").read_text() == "old readme"
    assert (box / "data.bin").read_bytes() == FILES["data.bin"]
    assert _trash(c, loc) == ["data.bin"] and (box / "mixed.zip").exists()
    item = c.get(f"/api/locations/{loc}/trash").json()["items"][0]
    assert item["size"] == len("old data")
    listed = c.get(f"/api/locations/{loc}/entries").json()["items"]
    assert {e["name"]: e["size"] for e in listed}["data.bin"] == len(FILES["data.bin"])
    _no_staging_left(box)


def test_extract_into_a_folder_that_is_there(client, db, settings, box):
    c, loc = client
    (box / "mixed").mkdir()
    (box / "mixed" / "readme.txt").write_text("old")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    url = f"/api/locations/{loc}/extract"
    job = _run(c, db, settings, url, {"path": "mixed.zip", "entries": ["readme.txt", "data.bin"]})
    assert job["result"]["target"] == "mixed (2)" and job["result"]["merged_into"] is None  # rename: a new folder
    job = _run(c, db, settings, url,
               {"path": "mixed.zip", "entries": ["readme.txt", "data.bin"], "on_conflict": "skip"})
    assert job["result"]["merged_into"] == "mixed"
    assert (box / "mixed" / "readme.txt").read_text() == "old" and (box / "mixed" / "data.bin").exists()
    job = _run(c, db, settings, url, {"path": "mixed.zip", "entries": ["readme.txt"], "on_conflict": "replace"})
    assert (box / "mixed" / "readme.txt").read_text() == "top readme" and _trash(c, loc) == ["mixed/readme.txt"]
    r = c.post(url, json={"path": "mixed.zip", "on_conflict": "overwrite"})
    assert r.status_code == 422


# -- the archive to the trash afterwards -------------------------------------------------


def test_extract_then_trash_the_archive(client, db, settings, box):
    c, loc = client
    job = _run(c, db, settings, f"/api/locations/{loc}/extract", {"path": "mixed.zip", "trash_source": True})
    assert job["state"] == "succeeded", job
    assert job["result"]["trashed"] == ["mixed.zip"] and not (box / "mixed.zip").exists()
    assert _trash(c, loc) == ["mixed.zip"]
    assert (box / "mixed" / "readme.txt").exists()
    # A failed extraction leaves the archive alone.
    _zip(box / "other.zip", {"a.txt": b"a"})
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _run(c, db, settings, f"/api/locations/{loc}/extract",
               {"path": "other.zip", "extensions": ["jpg"], "trash_source": True})
    assert job["state"] == "failed" and (box / "other.zip").exists()


def test_an_archive_with_something_left_out_is_not_moved_to_the_trash(client, db, settings, box):
    c, loc = client
    with zipfile.ZipFile(box / "partly.zip", "w") as z:
        z.writestr("fine.txt", "fine")
        z.writestr("../outside.txt", "left out: an unsafe path")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    job = _run(c, db, settings, f"/api/locations/{loc}/extract", {"path": "partly.zip", "trash_source": True})
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["skipped_count"] == 1 and r["trashed"] == [] and r["source_kept"] is True
    assert (box / "partly.zip").exists() and _trash(c, loc) == []
    assert (box / "partly" / "fine.txt").read_text() == "fine"
    # What is left out on purpose (Mac leftovers, with skip_junk) does not keep it.
    job = _run(c, db, settings, f"/api/locations/{loc}/extract", {"path": "mixed.zip", "trash_source": True})
    assert job["result"]["junk_skipped"] and job["result"]["source_kept"] is False
    assert _trash(c, loc) == ["mixed.zip"]


# The extracting child with a disk that fills up after some bytes: its writes to files fail
# the way they do then, everything else is the real thing.
_FULL_DISK = """
import errno, os, runpy, sys
real, room = os.write, [int(sys.argv[1])]
def write(fd, data):
    room[0] -= len(data)
    if room[0] < 0:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
    return real(fd, data)
os.write = write
sys.argv = ["archive_child", *sys.argv[2:]]
runpy.run_module("dirhive.archive_child", run_name="__main__")
"""


@pytest.mark.parametrize("workers", [1, 3])
def test_a_disk_that_fills_up_fails_the_extraction(client, db, settings, box, monkeypatch, workers):
    import dataclasses
    import sys

    from dirhive import archives

    monkeypatch.setattr(archives, "PARALLEL_BYTES", 0)
    monkeypatch.setattr(archives, "_python_child", lambda *args: [sys.executable, "-c", _FULL_DISK, "150000", *args])
    _zip(box / "big.zip", {f"f{i:02d}.bin": bytes([i]) * 20_000 for i in range(30)})
    c, loc = client
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    r = c.post(f"/api/locations/{loc}/extract", json={"path": "big.zip", "trash_source": True})
    assert r.status_code == 202, r.text
    Worker(db, dataclasses.replace(settings, text_workers=workers)).run_until_idle()
    job = c.get(f"/api/jobs/{r.json()['id']}").json()
    # Not "done, with 23 files left out": nothing is kept, and the archive is where it was.
    assert job["state"] == "failed", job
    assert job["result"]["error"]["code"] == "not_enough_space"
    assert not (box / "big").exists() and (box / "big.zip").exists() and _trash(c, loc) == []
    _no_staging_left(box)


@needs_7z
def test_extract_split_then_trash_every_volume(client, db, settings, box):
    c, loc = client
    volumes = sorted(p.name for p in box.glob("split.7z.*"))
    assert len(volumes) > 1
    job = _run(c, db, settings, f"/api/locations/{loc}/extract", {"path": "split.7z.001", "trash_source": True})
    assert job["state"] == "succeeded", job
    assert job["result"]["trashed"] == volumes and not list(box.glob("split.7z.*"))
    assert _trash(c, loc) == volumes


# -- packing -----------------------------------------------------------------------------


def _pack(c, db, settings, loc, **body):
    return _run(c, db, settings, f"/api/locations/{loc}/archive/create", body)


@pytest.mark.parametrize("fmt", ["zip", pytest.param("7z", marks=needs_7z)])
def test_pack(client, db, settings, box, fmt):
    c, loc = client
    job = _pack(c, db, settings, loc, paths=["src/docs", "src/note.txt"], name="pack", format=fmt)
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["path"] == f"src/pack.{fmt}" and r["files"] == 4 and r["dirs"] == 3
    assert sorted(p for p, _ in r["skipped"]) == ["src/docs/link", "src/docs/pipe"]
    path = box / "src" / f"pack.{fmt}"
    expected = ["docs/.hidden", "docs/a.txt", "docs/sub/b.bin", "note.txt"]
    if fmt == "zip":
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            assert sorted(n for n in names if not n.endswith("/")) == expected
            assert "docs/empty/" in names
            assert z.read("docs/sub/b.bin") == (box / "src" / "docs" / "sub" / "b.bin").read_bytes()
    else:
        assert _names_7z(path) == expected
        out = box / "out7"
        subprocess.run(["7z", "x", "-bd", f"-o{out}", str(path)], check=True, capture_output=True)
        assert (out / "docs" / "sub" / "b.bin").read_bytes() == (box / "src" / "docs" / "sub" / "b.bin").read_bytes()
        assert (out / "docs" / "empty").is_dir()
    entry = c.get(f"/api/locations/{loc}/entry", params={"path": r["path"]})
    assert entry.status_code == 200 and entry.json()["size"] == r["size"]
    # Again: the name is taken, so it gets a number; level 0 stores.
    job = _pack(c, db, settings, loc, paths=["src/note.txt"], name=f"pack.{fmt}", format=fmt, level=0)
    assert job["result"]["path"] == f"src/pack (2).{fmt}"
    _no_staging_left(box)


def test_pack_refusals(client, db, settings, box):
    c, loc = client
    url = f"/api/locations/{loc}/archive/create"
    r = c.post(url, json={"paths": ["src/note.txt", "mixed.zip"], "name": "x.zip"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_path"
    r = c.post(url, json={"paths": [""], "name": "x.zip"})
    assert r.status_code == 400
    r = c.post(url, json={"paths": ["src/note.txt"], "name": "a/b.zip"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_name"
    job = _pack(c, db, settings, loc, paths=["src/nothing"], name="x.zip")
    assert job["state"] == "failed"


# -- several processes -------------------------------------------------------------------


def _tree(folder):
    out = {}
    for p in sorted(folder.rglob("*")):
        rel = str(p.relative_to(folder))
        out[rel] = ("dir", None, None) if p.is_dir() else ("file", p.read_bytes(), int(p.stat().st_mtime))
    return out


def _tricky(path, fmt: str) -> None:
    """An archive of 60 files in 7 folders, an empty folder and file, a name twice, ``../``,
    a file and a folder of one name, and a symbolic link."""
    import random
    import stat as st
    import tarfile
    import time
    import io

    rng = random.Random(3)
    entries = [(f"d{i % 7}/f{i}.txt", rng.randbytes(rng.randint(0, 50000)) if i % 3
                else b"line\n" * rng.randint(1, 9000), 1672628646 + i * 86400 * 30) for i in range(60)]
    entries += [("empty/", None, 0), ("zero.txt", b"", 0), ("d1/f1.txt", b"the same name again", 0),
                ("../escape.txt", b"no", 0), ("clash", b"a file", 0), ("clash/below.txt", b"under a file", 0)]
    if fmt == "zip":
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data, mtime in entries:
                info = zipfile.ZipInfo(name, date_time=time.localtime(mtime or 1672628646)[:6])
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, data or b"")
            link = zipfile.ZipInfo("link")
            link.create_system = 3
            link.external_attr = (st.S_IFLNK | 0o777) << 16
            z.writestr(link, "/etc/passwd")
        return
    with tarfile.open(path, "w:gz" if fmt == "tar.gz" else "w") as t:
        for name, data, mtime in entries:
            info = tarfile.TarInfo(name.rstrip("/"))
            info.mtime = mtime or 1672628646
            if data is None:
                info.type = tarfile.DIRTYPE
                t.addfile(info)
            else:
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        t.addfile(link)


@pytest.mark.filterwarnings("ignore:Duplicate name")
@pytest.mark.parametrize("fmt", ["zip", "tar", "tar.gz"])
def test_extract_same_with_several_processes(client, db, settings, box, monkeypatch, fmt):
    import dataclasses

    from dirhive import archives

    monkeypatch.setattr(archives, "PARALLEL_BYTES", 0)
    argvs = []
    real = archives.limits.stream

    def stream(argv, **kw):
        argvs.extend(argv)
        return real(argv, **kw)
    monkeypatch.setattr(archives.limits, "stream", stream)
    name = f"many.{fmt}"
    _tricky(box / name, fmt)
    c, loc = client
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    got = {}
    for workers in (1, 3):
        r = c.post(f"/api/locations/{loc}/extract", json={"path": name, "into_folder": True})
        assert r.status_code == 202, r.text
        Worker(db, dataclasses.replace(settings, text_workers=workers)).run_until_idle()
        job = c.get(f"/api/jobs/{r.json()['id']}").json()
        assert job["state"] == "succeeded", job
        got[workers] = job["result"], _tree(box / job["result"]["target"])
    (one, tree1), (many, tree3) = got[1], got[3]
    assert tree1 == tree3 and len(tree1) > 60
    for name in ("target", "created", "renamed"):  # the second goes next to the first
        one.pop(name), many.pop(name)
    assert one == many
    # A compressed tar is one stream, read from the start: extracted as before.
    assert [a for a in argvs if a.startswith("workers=")] == ([] if fmt == "tar.gz" else ["workers=3"])
    assert sorted(p for p, _ in one["skipped"]) == ["../escape.txt", "clash/below.txt", "d1/f1.txt", "link"]


def _can_rar() -> bool:
    """``rar`` to make RAR archives, and a 7-Zip that decodes them (Debian's needs 7zip-rar)."""
    if not HAVE_7Z or shutil.which("rar") is None:
        return False
    codecs = subprocess.run(["7z", "i"], capture_output=True, text=True).stdout
    return any(line.split()[-1:] == ["Rar5"] for line in codecs.split("Codecs:")[-1].splitlines())


@pytest.mark.parametrize("solid", ["-ms=off", "-ms=4f", "-ms=on",
                                   *(pytest.param(f"rar{k}", marks=pytest.mark.skipif(
                                       not _can_rar(), reason="rar or 7-Zip's RAR decoder is missing"))
                                     for k in ("", " -s", " -v30k"))])
def test_extract_7z_blocks_with_several_processes(client, db, settings, box, tmp_path, monkeypatch, solid):
    """Blocks of a 7z or RAR archive are shared among several 7-Zips; one block (a solid RAR)
    stays with one."""
    if not HAVE_7Z:
        pytest.skip("7-Zip is not installed")
    import dataclasses
    import random

    from dirhive import archives, textparallel

    monkeypatch.setattr(archives, "PARALLEL_BYTES", 0)
    # As many 7-Zips as asked for, however much memory this machine has free: these archives
    # are small. (What free memory does to the number is tested by itself, below.)
    monkeypatch.setattr(textparallel, "_available_memory", lambda: None)
    runs = []
    real = archives.limits.stream

    def stream(argv, **kw):
        if "x" in argv:
            runs.append(argv)
        return real(argv, **kw)
    monkeypatch.setattr(archives.limits, "stream", stream)
    src = tmp_path / "src"
    rng = random.Random(5)
    for i in range(40):
        f = src / f"d{i % 5}" / ("sub" if i % 2 else "") / f"f{i}.txt"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(rng.randbytes(rng.randint(1, 40000)) if i % 3 else b"line\n" * rng.randint(1, 5000))
    (src / "empty" / "deeper").mkdir(parents=True)
    (src / "zero.txt").write_bytes(b"")
    (src / "d0" / ".DS_Store").write_bytes(b"junk")
    (src / "link").symlink_to("/etc/passwd")
    if solid.startswith("rar"):
        subprocess.run(["rar", "a", "-idq", "-r", "-ol", *solid.split()[1:], str(box / "blocks.rar"), "*"],
                       cwd=src, check=True, capture_output=True)
        name = min(p.name for p in box.glob("blocks*.rar"))  # blocks.part01.rar for volumes
    else:
        name = "blocks.7z"
        subprocess.run(["7z", "a", "-bd", "-snl", solid, str(box / name), "."], cwd=src, check=True,
                       capture_output=True)
    c, loc = client
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    got = {}
    for workers in (1, 3):
        runs.clear()
        r = c.post(f"/api/locations/{loc}/extract", json={"path": name, "into_folder": True})
        assert r.status_code == 202, r.text
        Worker(db, dataclasses.replace(settings, text_workers=workers)).run_until_idle()
        job = c.get(f"/api/jobs/{r.json()['id']}").json()
        assert job["state"] == "succeeded", job
        got[workers] = job["result"], _tree(box / job["result"]["target"]), len(runs)
    (one, tree1, runs1), (many, tree3, runs3) = got[1], got[3]
    assert tree1 == tree3 and len(tree1) > 40
    assert "empty/deeper" in tree1 and "zero.txt" in tree1 and "d0/.DS_Store" not in tree1 and "link" not in tree1
    for name in ("target", "created", "renamed"):
        one.pop(name), many.pop(name)
    assert one == many
    assert runs1 == 1 and runs3 == (1 if solid in ("-ms=on", "rar -s") else 3)


@pytest.mark.parametrize("free, count", [(None, 3), (64 << 30, 3), (9 << 30, 3), (9 * (1 << 30) - 1, 2),
                                         (6 << 30, 2), (6 * (1 << 30) - 1, None), (0, None)])
def test_no_more_7zips_at_once_than_the_free_memory_holds(monkeypatch, free, count):
    """Each 7-Zip may take up to its limit, 3 GiB; where the free memory cannot be read,
    as many as asked for."""
    from types import SimpleNamespace

    from dirhive import archives, textparallel

    monkeypatch.setattr(archives, "PARALLEL_BYTES", 0)
    monkeypatch.setattr(textparallel, "_available_memory", lambda: free)
    files = [{"path": f"d/f{i}.txt", "size": 1000 + i} for i in range(8)]
    listing = SimpleNamespace(format="7z", blocks={e["path"]: i for i, e in enumerate(files)})
    ctx = SimpleNamespace(settings=SimpleNamespace(text_workers=3))
    shares = archives._sevenzip_shares(ctx, listing, files, sum(e["size"] for e in files))
    assert (shares and len(shares)) == count
    if shares:  # every file once, and the biggest share first
        assert sorted(p for paths, _ in shares for p in paths) == [e["path"] for e in files]
        assert [size for _, size in shares] == sorted((size for _, size in shares), reverse=True)
