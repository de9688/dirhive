# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
import os

import pytest

from dirhive.paths import PathError, normalize
from dirhive.storage.base import (
    AlreadyExists,
    IsADirectory,
    NotFound,
    StorageError,
    UnsafePath,
)
from dirhive.storage.local import LocalStorage


@pytest.mark.parametrize("raw, expected", [
    ("", ""), (None, ""), ("a", "a"), ("a//b/./c/", "a/b/c"), ("./x", "x"), ("中文/名字", "中文/名字"),
])
def test_normalize_accepts(raw, expected):
    assert normalize(raw) == expected


@pytest.mark.parametrize("raw", [
    "/etc/passwd", "a/../b", "..", "a\x00b", ".dirhive", ".dirhive/trash/x", "bad-\udcff", "x" * 256,
])
def test_normalize_rejects(raw):
    with pytest.raises(PathError):
        normalize(raw)


def test_reserved_folder_allowed_internally():
    assert normalize(".dirhive/trash", allow_reserved=True) == ".dirhive/trash"


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "root"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "a.txt").write_text("hello")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    (root / "link-dir").symlink_to(outside)
    (root / "link-file").symlink_to(outside / "secret.txt")
    (root / "docs" / "inner-link").symlink_to(outside)
    return root


def test_root_must_be_absolute():
    with pytest.raises(ValueError):
        LocalStorage("relative/path")


def test_list_and_stat(root):
    storage = LocalStorage(str(root))
    assert {e.name: e.kind for e in storage.list_dir("")} == {
        "docs": "dir", "link-dir": "symlink", "link-file": "symlink",
    }
    info = storage.stat("docs/a.txt")
    assert (info.path, info.kind, info.size) == ("docs/a.txt", "file", 5)
    assert storage.stat("").kind == "dir"
    with pytest.raises(NotFound):
        storage.stat("docs/missing")


def test_symbolic_links_are_never_followed(root):
    storage = LocalStorage(str(root))
    with pytest.raises(UnsafePath):
        list(storage.list_dir("link-dir"))
    with pytest.raises(UnsafePath):
        list(storage.list_dir("docs/inner-link"))
    with pytest.raises(UnsafePath):
        storage.stat("link-dir/secret.txt")
    with pytest.raises(UnsafePath):
        storage.open_read("link-file")
    with pytest.raises(UnsafePath):
        storage.mkdir("link-dir/new")
    with pytest.raises(UnsafePath):
        storage.write("link-dir/new.txt", [b"x"])
    assert not (root.parent / "outside" / "new").exists()
    assert not (root.parent / "outside" / "new.txt").exists()


def test_read_write_rename_and_trash(root):
    storage = LocalStorage(str(root))
    with storage.open_read("docs/a.txt") as fh:
        assert fh.read() == b"hello"
    with pytest.raises(IsADirectory):
        storage.open_read("docs")

    storage.mkdir("new")
    with pytest.raises(AlreadyExists):
        storage.mkdir("new")
    assert storage.write("new/b.bin", [b"ab", b"cd"]).size == 4
    with pytest.raises(AlreadyExists):
        storage.write("new/b.bin", [b"zz"])
    assert (root / "new" / "b.bin").read_bytes() == b"abcd"
    storage.write("new/b.bin", [b"xyz"], overwrite=True)
    assert (root / "new" / "b.bin").read_bytes() == b"xyz"
    assert not [n for n in os.listdir(root / "new") if n.endswith(".part")]

    assert storage.rename("new/b.bin", "docs/b.bin").path == "docs/b.bin"
    with pytest.raises(AlreadyExists):
        storage.rename("docs/a.txt", "docs/b.bin")
    assert (root / "docs" / "a.txt").read_text() == "hello"
    with pytest.raises(StorageError) as excinfo:
        storage.rename("docs", "docs/inside")
    assert excinfo.value.code == "invalid_move"

    trashed = storage.move_to_trash("docs/a.txt")
    assert trashed.startswith(".dirhive/trash/") and trashed.endswith("/a.txt")
    assert (root / trashed).read_text() == "hello"
    assert ".dirhive" not in {e.name for e in storage.list_dir("")}
    with pytest.raises(NotFound):
        storage.stat("docs/a.txt")
    with pytest.raises(PathError):
        storage.move_to_trash("")
    with pytest.raises(PathError):
        storage.stat(".dirhive/trash")


def test_a_full_disk_is_its_own_error():
    import errno

    from dirhive.storage.local import _translate

    for code in (errno.ENOSPC, errno.EDQUOT):
        exc = _translate(OSError(code, "No space left on device"), "a/b")
        assert (exc.code, exc.status, exc.path) == ("no_space", 507, "a/b")


def test_set_mtime(tmp_path):
    (tmp_path / "f.txt").write_bytes(b"x")
    (tmp_path / "d").mkdir()
    os.symlink("f.txt", tmp_path / "link")
    storage = LocalStorage(str(tmp_path))
    assert storage.set_mtime("f.txt", 1_600_000_000 * 10**9).mtime_ns == 1_600_000_000 * 10**9
    assert storage.set_mtime("d", 1_500_000_000 * 10**9).mtime_ns == 1_500_000_000 * 10**9
    before = os.stat(tmp_path / "f.txt").st_mtime_ns
    with pytest.raises(StorageError):
        storage.set_mtime("link", 1)  # links are not followed, and keep their time
    assert os.stat(tmp_path / "f.txt").st_mtime_ns == before


def test_a_replaced_file_keeps_its_permissions(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    storage = LocalStorage(str(root))
    for name in ("script.sh", "big.bin"):
        (root / name).write_bytes(b"old")
        os.chmod(root / name, 0o4750)  # set-user-ID is not carried over
    storage.write("script.sh", [b"new"], overwrite=True)
    temp = storage.create_temp("big.bin", overwrite=True)
    handle = storage.open_temp("big.bin", temp, 0)
    handle.write(b"new")
    handle.close()
    storage.commit_temp("big.bin", temp, overwrite=True)
    for name in ("script.sh", "big.bin"):
        assert (root / name).read_bytes() == b"new"
        assert os.stat(root / name).st_mode & 0o7777 == 0o750
    storage.write("fresh.txt", [b"x"])
    assert os.stat(root / "fresh.txt").st_mode & 0o777 == 0o644 & ~_umask()


def _umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask


def test_merge_staging_follows_no_link_and_says_what_it_moved(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    (root / "here" / "docs" / "same").mkdir(parents=True)
    outside.mkdir()
    (root / "here" / "docs" / "kept.txt").write_text("kept")
    (root / "here" / "docs" / "same" / "a.txt").write_text("old a")
    os.symlink(outside, root / "here" / "docs" / "linked")
    storage = LocalStorage(str(root))
    staging, fd = storage.create_staging("here")
    os.close(fd)
    new = root / "here" / staging / "docs"
    (new / "same").mkdir(parents=True)
    (new / "linked").mkdir()
    (new / "same" / "a.txt").write_text("new a")
    (new / "same" / "b.txt").write_text("new b")
    (new / "linked" / "c.txt").write_text("not through the link")
    replaced = []
    info = storage.merge_staging("here", staging, "docs", "docs", replaced)
    assert (info.path, info.kind) == ("here/docs", "dir")
    docs = root / "here" / "docs"
    assert sorted(str(p.relative_to(docs)) for p in docs.rglob("*") if p.is_file()) == [
        "kept.txt", "linked/c.txt", "same/a.txt", "same/b.txt"]
    assert (docs / "same" / "a.txt").read_text() == "new a" and not (docs / "linked").is_symlink()
    assert list(outside.iterdir()) == []
    # The link itself and the old file are in the trash, to be put back from there.
    assert [(path, was.kind) for path, _, was in replaced] == [
        ("here/docs/linked", "symlink"), ("here/docs/same/a.txt", "file")]
    storage.restore_from_trash(replaced[1][1], "here/docs/same/old a.txt")
    assert (docs / "same" / "old a.txt").read_text() == "old a"
    storage.remove_staging("here", staging)


def test_move_to_trash_takes_only_what_it_was_shown(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.zip").write_text("the one that was read")
    storage = LocalStorage(str(root))
    seen = storage.stat("a.zip")
    (root / "new").write_text("put there since")
    os.replace(root / "new", root / "a.zip")
    with pytest.raises(StorageError) as caught:
        storage.move_to_trash("a.zip", expect=seen)
    assert caught.value.code == "changed"
    assert (root / "a.zip").read_text() == "put there since"
    assert not (root / ".dirhive" / "trash").exists() or list((root / ".dirhive" / "trash").iterdir()) == []
    trash_path = storage.move_to_trash("a.zip", expect=storage.stat("a.zip"))
    assert not (root / "a.zip").exists() and (root / trash_path).read_text() == "put there since"
