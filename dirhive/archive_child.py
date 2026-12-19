# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Read zip and tar archives in a limited child process (see limits.py and archives.py).

    python -I -m dirhive.archive_child list    FORMAT FD MAX_ENTRIES
    python -I -m dirhive.archive_child read    FORMAT FD ENTRY MAX_BYTES [partial]
    python -I -m dirhive.archive_child extract FORMAT FD DEST_FD MAX_FILE_BYTES [ONLY_FD]
    python -I -m dirhive.archive_child rewrite FORMAT FD OUT_FD DROP_FD COMPRESSION MAX_OUT_BYTES

The archive is the open file FD. ``list`` prints one JSON object per entry, then
{"end": true, "truncated": ...}. ``read`` prints one entry's bytes. ``extract`` writes
regular files and folders below the folder DEST_FD (never links or special files, never
outside it), printing {"files": n, "bytes": n} now and then and a final summary; with
ONLY_FD (an open file holding a JSON list of entry paths, as ``list`` prints them) only
those entries. ``rewrite`` writes a copy of the archive to the open file OUT_FD without
the entries listed in DROP_FD (zip: entries keep their compression method, names are
stored as UTF-8; tar: COMPRESSION is "", gz, bz2 or xz), printing progress the same way.
Encrypted entries are reported as such and never opened.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tarfile
import time
import zipfile
from datetime import datetime, UTC

from dirhive import limits

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_CHUNK = 1024 * 1024


def clean_path(name: str) -> str | None:
    """A safe relative path for an archive member, or None if there is none."""
    name = name.replace("\\", "/")
    parts = []
    for part in name.split("/"):
        if part in ("", "."):
            continue
        if part == ".." or "\0" in part or len(part.encode("utf-8", "surrogateescape")) > 255:
            return None
        parts.append(part)
    return "/".join(parts) or None


def zip_name(info: zipfile.ZipInfo) -> str:
    """Names without the UTF-8 flag are often GBK (Windows in China), not CP437."""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for encoding in ("utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return info.filename


def _zip_kind(info: zipfile.ZipInfo) -> str:
    file_type = stat.S_IFMT(info.external_attr >> 16) if info.create_system == 3 else 0
    if info.is_dir() or file_type == stat.S_IFDIR:
        return "dir"
    if file_type == stat.S_IFLNK:
        return "link"
    if file_type not in (0, stat.S_IFREG):  # many tools store only the permission bits
        return "special"
    return "file"


def _members(fmt: str, fd: int):
    """(path, kind, size, mtime, encrypted, opener) for every member, in archive order."""
    source = os.fdopen(fd, "rb", closefd=False)
    if fmt == "zip":
        archive = zipfile.ZipFile(source)
        for info in archive.infolist():
            # Zip keeps the local time of whoever made it, without a zone: shown as it is,
            # and set on extracted files as local time, as unzip does.
            mtime = datetime(*info.date_time).isoformat() if info.date_time[0] >= 1980 else None
            yield (zip_name(info), _zip_kind(info), info.file_size, mtime, bool(info.flag_bits & 0x1),
                   lambda info=info: archive.open(info))
    else:
        with tarfile.open(fileobj=source, mode="r:*") as archive:
            for member in archive:
                kind = ("file" if member.isreg() else "dir" if member.isdir()
                        else "link" if member.issym() or member.islnk() else "special")
                mtime = datetime.fromtimestamp(member.mtime, UTC).isoformat() if member.mtime else None
                yield (member.name, kind, member.size if kind == "file" else 0, mtime, False,
                       lambda member=member: archive.extractfile(member))


def cmd_list(fmt: str, fd: int, max_entries: int) -> None:
    out = sys.stdout
    for count, (name, kind, size, mtime, encrypted, _) in enumerate(_members(fmt, fd)):
        if count >= max_entries:
            out.write(json.dumps({"end": True, "truncated": True}) + "\n")
            return
        out.write(json.dumps({"path": name, "kind": kind, "size": size, "mtime": mtime,
                              "encrypted": encrypted}, ensure_ascii=False) + "\n")
    out.write(json.dumps({"end": True, "truncated": False}) + "\n")


def cmd_read(fmt: str, fd: int, entry: str, max_bytes: int, partial: bool) -> int:
    for name, kind, size, _mtime, encrypted, opener in _members(fmt, fd):
        if name != entry and clean_path(name) != entry:
            continue
        if kind != "file":
            print("not a file", file=sys.stderr)
            return 3
        if encrypted:
            print("encrypted", file=sys.stderr)
            return 4
        if size > max_bytes and not partial:
            print("too large", file=sys.stderr)
            return 5
        with opener() as f:
            sys.stdout.buffer.write(f.read(max_bytes))
        return 0
    print("no such entry", file=sys.stderr)
    return 2


def _open_dirs(root: int, parts: list[str], cache: dict[str, int]) -> int:
    """The fd of root/parts..., making folders as needed; never through a link."""
    if len(cache) > 128:  # keep well below the limit on open files
        for cached in cache.values():
            os.close(cached)
        cache.clear()
    fd = root
    for i in range(len(parts)):
        key = "/".join(parts[: i + 1])
        if key in cache:
            fd = cache[key]
            continue
        try:
            os.mkdir(parts[i], 0o755, dir_fd=fd)
        except FileExistsError:
            pass
        fd = os.open(parts[i], _DIR, dir_fd=fd)  # fails on a link or a file
        cache[key] = fd
    return fd


def _read_list(fd: int) -> set[str]:
    with os.fdopen(fd, "rb", closefd=False) as f:
        return set(json.loads(f.read().decode("utf-8")))


def cmd_extract(fmt: str, fd: int, dest: int, max_file: int, only: set[str] | None = None) -> None:
    out = sys.stdout
    cache: dict[str, int] = {}
    files = dirs = total = 0
    skipped: list[list[str]] = []
    skipped_count = 0
    last = 0.0

    def skip(name: str, why: str) -> None:
        nonlocal skipped_count
        skipped_count += 1
        if len(skipped) < 50:
            skipped.append([name, why])

    for name, kind, size, mtime, encrypted, opener in _members(fmt, fd):
        if only is not None and name not in only:
            continue
        path = clean_path(name)
        if path is None:
            skip(name, "unsafe path")
            continue
        parts = path.split("/")
        if kind in ("link", "special"):
            skip(path, "symbolic link" if kind == "link" else "special file")
            continue
        if encrypted:
            skip(path, "encrypted")
            continue
        try:
            if kind == "dir":
                _open_dirs(dest, parts, cache)
                dirs += 1
                continue
            parent = _open_dirs(dest, parts[:-1], cache)
            if size > max_file:
                skip(path, "larger than the listed sizes")
                continue
            try:
                wfd = os.open(parts[-1], _NEW, 0o644, dir_fd=parent)
            except FileExistsError:
                skip(path, "the archive has this name twice")
                continue
            try:
                with opener() as src:
                    while chunk := src.read(_CHUNK):
                        os.write(wfd, chunk)
                        total += len(chunk)
                if mtime:
                    stamp = datetime.fromisoformat(mtime).timestamp()
                    os.utime(wfd, (stamp, stamp))
            finally:
                os.close(wfd)
            files += 1
        except OSError as exc:
            skip(path, exc.strerror or str(exc))
            continue
        now = time.monotonic()
        if now - last > 0.5:
            out.write(json.dumps({"files": files, "bytes": total}) + "\n")
            out.flush()
            last = now
    out.write(json.dumps({"end": True, "files": files, "dirs": dirs, "bytes": total,
                          "skipped": skipped, "skipped_count": skipped_count}, ensure_ascii=False) + "\n")


def _progress(out, files: int, total: int, last: float) -> float:
    now = time.monotonic()
    if now - last > 0.5:
        out.write(json.dumps({"files": files, "bytes": total}) + "\n")
        out.flush()
        return now
    return last


def _rewrite_zip(fd: int, dest, drop: set[str]) -> tuple[int, int, int]:
    source = os.fdopen(fd, "rb", closefd=False)
    out = sys.stdout
    kept = dropped = total = 0
    last = 0.0
    with zipfile.ZipFile(source) as archive, \
            zipfile.ZipFile(dest, "w", allowZip64=True, strict_timestamps=False) as new:
        new.comment = archive.comment
        for info in archive.infolist():
            name = zip_name(info)
            if name in drop:
                dropped += 1
                continue
            if info.flag_bits & 0x1:
                raise ValueError(f"{name} is encrypted")
            copy = zipfile.ZipInfo(name, date_time=info.date_time)
            copy.compress_type = info.compress_type
            copy.create_system = info.create_system
            copy.external_attr = info.external_attr
            copy.comment = info.comment
            if info.is_dir() and not copy.is_dir():
                copy.filename += "/"
            if copy.is_dir():
                new.writestr(copy, b"")
            else:
                with archive.open(info) as src, new.open(copy, "w", force_zip64=info.file_size >= 2**31) as dst:
                    while chunk := src.read(_CHUNK):
                        dst.write(chunk)
                        total += len(chunk)
                        last = _progress(out, kept, total, last)
            kept += 1
    return kept, dropped, total


def _rewrite_tar(fd: int, dest, drop: set[str], compression: str) -> tuple[int, int, int]:
    source = os.fdopen(fd, "rb", closefd=False)
    out = sys.stdout
    kept = dropped = total = 0
    last = 0.0
    options = {"compresslevel": 6} if compression in ("gz", "bz2") else {"preset": 6} if compression == "xz" else {}
    with tarfile.open(fileobj=source, mode="r:*") as archive, \
            tarfile.open(fileobj=dest, mode=f"w:{compression}", format=tarfile.PAX_FORMAT, **options) as new:
        for member in archive:
            if member.name in drop:
                dropped += 1
                continue
            if member.isreg():
                new.addfile(member, archive.extractfile(member))
                total += member.size
                last = _progress(out, kept, total, last)
            else:
                new.addfile(member)
            kept += 1
    return kept, dropped, total


def cmd_rewrite(fmt: str, fd: int, out_fd: int, drop: set[str], compression: str) -> None:
    dest = os.fdopen(out_fd, "wb", closefd=False)
    if fmt == "zip":
        kept, dropped, total = _rewrite_zip(fd, dest, drop)
    else:
        kept, dropped, total = _rewrite_tar(fd, dest, drop, compression)
    dest.flush()
    os.fsync(out_fd)
    sys.stdout.write(json.dumps({"end": True, "kept": kept, "dropped": dropped, "bytes": total}) + "\n")


def main() -> int:
    command, fmt, fd = sys.argv[1], sys.argv[2], int(sys.argv[3])
    if fmt not in ("zip", "tar"):
        print(f"unknown format {fmt}", file=sys.stderr)
        return 2
    if command == "list":
        limits.apply(1024, 120)
        cmd_list(fmt, fd, int(sys.argv[4]))
        return 0
    if command == "read":
        limits.apply(1024, 60)
        return cmd_read(fmt, fd, sys.argv[4], int(sys.argv[5]), sys.argv[6:7] == ["partial"])
    if command == "extract":
        max_file = int(sys.argv[5])
        only = _read_list(int(sys.argv[6])) if len(sys.argv) > 6 else None
        limits.apply(1024, 6 * 3600, allow_files=True, max_file_bytes=max_file + 1024 * 1024)
        cmd_extract(fmt, fd, int(sys.argv[4]), max_file, only)
        return 0
    if command == "rewrite":
        drop = _read_list(int(sys.argv[5]))
        compression = sys.argv[6]
        if compression not in ("", "gz", "bz2", "xz") or (fmt == "zip" and compression):
            print(f"unknown compression {compression}", file=sys.stderr)
            return 2
        limits.apply(1024, 6 * 3600, allow_files=True, max_file_bytes=int(sys.argv[7]))
        cmd_rewrite(fmt, fd, int(sys.argv[4]), drop, compression)
        return 0
    print(f"unknown command {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (zipfile.BadZipFile, tarfile.TarError, EOFError, ValueError, NotImplementedError) as exc:
        print(f"unreadable: {exc}", file=sys.stderr)
        sys.exit(6)
