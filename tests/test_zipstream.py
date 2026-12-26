# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""The zip file of a download: what zipfile would write, with nothing kept for an entry."""

import io
import os
import struct
import time
import tracemalloc
import zipfile
from types import SimpleNamespace

import pytest

from dirhive import zipstream
from dirhive.api.routes import locations
from dirhive.storage.local import LocalStorage


class _Sink:
    """A file zipfile cannot seek in, as the download was before."""

    def __init__(self):
        self.data = bytearray()

    def write(self, data) -> int:
        self.data += data
        return len(data)

    def tell(self) -> int:
        return len(self.data)

    def flush(self) -> None:
        pass


def _with_zipfile(entries, force_zip64=False) -> bytes:
    """``entries``: (name, time, attributes, contents or None for a folder)."""
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
        for name, date_time, attributes, data in entries:
            info = zipfile.ZipInfo(name, date_time)
            info.external_attr = attributes
            if data is None:
                zf.writestr(info, b"")
                continue
            info.file_size = len(data)
            with zf.open(info, "w", force_zip64=force_zip64) as out:
                out.write(data)
    return bytes(sink.data)


def _with_zipstream(entries, tmp_path, expected=None) -> bytes:
    with zipstream.ZipStream(tmp_path) as out:
        parts = []
        for name, date_time, attributes, data in entries:
            blocks = [data[i:i + 1000] for i in range(0, len(data or b""), 1000)]
            size = len(data or b"") if expected is None or data is None else expected
            parts += out.entry(name, date_time, attributes, blocks, size)
        parts += out.end()
    return b"".join(parts)


ENTRIES = [
    ("docs/", (2024, 5, 6, 7, 8, 9), ((0o40000 | 0o755) << 16) | 0x10, None),
    ("docs/read me.txt", (2024, 5, 6, 7, 8, 10), (0o100000 | 0o644) << 16, b"hello\n" * 700),
    ("docs/empty", (1980, 1, 1, 0, 0, 0), (0o100000 | 0o600) << 16, b""),
    ("文档/说明 ü.txt", (2107, 12, 31, 23, 59, 58), (0o100000 | 0o444) << 16, "中文内容".encode()),
    ("文档/", (1999, 12, 31, 23, 59, 59), ((0o40000 | 0o700) << 16) | 0x10, None),
    ("bin.dat", (2026, 2, 28, 12, 0, 1), (0o100000 | 0o755) << 16, os.urandom(5000)),
]


def test_the_bytes_are_those_zipfile_writes(tmp_path):
    data = _with_zipstream(ENTRIES, tmp_path)
    assert data == _with_zipfile(ENTRIES)
    z = zipfile.ZipFile(io.BytesIO(data))
    assert z.testzip() is None and z.namelist() == [e[0] for e in ENTRIES]
    assert z.read("bin.dat") == ENTRIES[-1][3]
    assert _with_zipstream([], tmp_path) == _with_zipfile([])


def test_a_file_that_may_pass_4_gib_says_so_before_its_data(tmp_path, monkeypatch):
    # As zipfile does for a file of this size, here made to with a small one.
    assert _with_zipstream(ENTRIES, tmp_path, expected=3 << 30) == _with_zipfile(ENTRIES, force_zip64=True)
    # Sizes and places past the limit go into an extra field of the list of entries.
    monkeypatch.setattr(zipstream, "_ZIP64_LIMIT", 4000)
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 4000)
    data = _with_zipstream(ENTRIES, tmp_path)
    assert data == _with_zipfile(ENTRIES)
    monkeypatch.undo()
    z = zipfile.ZipFile(io.BytesIO(data))
    assert z.testzip() is None and z.read("docs/read me.txt") == b"hello\n" * 700


def test_more_entries_than_the_short_count_holds(tmp_path):
    entries = [(f"folder {i}/", (2024, 1, 2, 3, 4, 6), ((0o40000 | 0o755) << 16) | 0x10, None)
               for i in range(70_000)]
    data = _with_zipstream(entries, tmp_path)
    assert data == _with_zipfile(entries)
    assert len(zipfile.ZipFile(io.BytesIO(data)).namelist()) == 70_000


class _Many:
    """A folder of very many folders, without a disk."""

    def __init__(self, count: int):
        self.count = count

    def stat(self, path: str):
        return SimpleNamespace(path=path, kind="dir", mtime_ns=1_700_000_000 * 10**9, mode=0o755)

    def walk(self, path: str, *, one_filesystem: bool, skipped: list):
        for i in range(self.count):
            yield SimpleNamespace(path=f"{path}/a folder with a name of some length {i:07}", kind="dir",
                                  mtime_ns=1_700_000_000 * 10**9, mode=0o755)
            if i % 3 == 0:
                skipped.append((f"{path}/unreadable {i}", "it cannot be read"))


def test_a_download_keeps_nothing_for_an_entry_it_has_sent(tmp_path):
    """zipfile kept about a kilobyte for every entry until the end: a folder of three
    million files took three gigabytes, for anyone with a link to it."""
    tracemalloc.start()
    try:
        last, counted = b"", False
        for piece in locations._zip_stream(_Many(40_000), [("big", "big")], True, tmp_path):
            counted = counted or b"and 12334 more\n" in last[-20:] + piece
            last = piece
        _now, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # The folders, the one above them and the list of what is left out, which names the
    # first thousand and counts the rest.
    assert struct.unpack("<H", last[-12:-10]) == (40_002,) and counted
    assert peak < 6 * 1024 * 1024, peak


def test_the_download_is_the_zip_file_it_was(tmp_path):
    root = tmp_path / "root"
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "one.bin").write_bytes(b"x" * 100)
    (root / "a" / "b" / "two ü.txt").write_bytes(b"y" * 70_000)
    (root / "top.txt").write_bytes(b"top")
    os.symlink("/etc/passwd", root / "a" / "link")
    os.chmod(root / "a" / "b", 0o750)
    os.chmod(root / "a" / "one.bin", 0o640)
    os.utime(root / "a" / "one.bin", (0, 0))  # before 1980
    os.utime(root / "top.txt", (5_000_000_000, 5_000_000_000))  # after 2107
    adapter = LocalStorage(str(root))
    data = b"".join(locations._zip_stream(adapter, [("a", "a"), ("top.txt", "top.txt")], True, tmp_path))
    z = zipfile.ZipFile(io.BytesIO(data))
    assert z.testzip() is None
    assert z.namelist() == ["a/", "a/b/", "a/one.bin", "a/b/two ü.txt", "top.txt", "DIRHIVE-ERRORS.txt"]
    assert z.read("a/b/two ü.txt") == b"y" * 70_000
    assert z.getinfo("a/one.bin").date_time == (1980, 1, 1, 0, 0, 0)
    assert z.getinfo("top.txt").date_time == (2107, 12, 31, 23, 59, 58)
    assert z.read("DIRHIVE-ERRORS.txt") == (b"These entries are not in this zip file:\n\n"
                                            b"a/link: links and special files are not included\n")
    assert z.getinfo("DIRHIVE-ERRORS.txt").date_time[:3] == time.localtime()[:3]
    assert z.getinfo("a/b/").external_attr == ((0o40000 | 0o750) << 16) | 0x10
    assert z.getinfo("a/one.bin").external_attr >> 16 == 0o100640


@pytest.mark.parametrize("size", [0, 1, 64 * 1024, 64 * 1024 + 1])
def test_small_pieces_go_out_together(tmp_path, size):
    root = tmp_path / "root"
    root.mkdir()
    for i in range(50):
        (root / f"{i}.bin").write_bytes(b"z" * size)
    pieces = list(locations._zip_stream(LocalStorage(str(root)), [("", "")], True, tmp_path))
    assert all(pieces) and len(pieces) <= 2 + 50 * (size // (64 * 1024) + 1)
    z = zipfile.ZipFile(io.BytesIO(b"".join(pieces)))
    assert z.testzip() is None and len(z.namelist()) == 50
