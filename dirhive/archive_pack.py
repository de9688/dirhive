# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Packing files and folders into a new archive on the server (a job).

params: {"location_id", "paths": [...] (all in one folder), "dest": folder, "name": file name,
         "format": "zip" | "7z", "level": 0-9, "secret": a password kept apart (jobsecrets)}

zip is written by DirHive itself (ZIP64 where needed, names in UTF-8, symbolic links and
special files left out and listed); when there is a lot to compress, the files are cut into
parts deflated by several helper processes at once (textparallel), each part starting from
the 32 KiB before it, and put together into one deflate stream per file.
7z is written by 7-Zip, which reads the chosen names
from the folder they are in, handed to it as an open folder; symbolic links are stored as
links, never followed. Either way the archive is written into a staging folder next to its
destination, listed back and checked against what was packed, and only then given its name
(a taken name gets a number). Nothing that was packed is changed.

With a password, 7-Zip writes both: a 7z archive with its names encrypted too, a zip
archive with AES-256 (which Windows' own zip folders cannot open; 7-Zip, WinRAR and
macOS's Archive Utility can).
"""

from __future__ import annotations

import logging
import os
import re
import stat
import tempfile
import zipfile
from datetime import datetime, UTC
from functools import lru_cache

from . import limits
from .archives import (ArchiveError, MAX_ENTRIES, _files_of, _list_new, _password_input, _sevenzip,
                       job_password, name_args, sevenzip_path)
from .jobs import JobContext, in_location, register
from .paths import RESERVED_DIR, is_temp_name, normalize, split
from .storage.base import EntryInfo, StorageAdapter, StorageError
from .textmerge import created, failing, open_location

log = logging.getLogger("dirhive.archive_pack")

ARCHIVE_CREATE = "archive_create"
FORMATS = ("zip", "7z")
_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_PERCENT = re.compile(rb"(\d{1,3})%")


def _members(adapter: StorageAdapter, paths: list[str], skipped: list[tuple[str, str]],
             left_out: list[str]):
    """(entry, name in the archive) for each chosen path and, for folders, all below it.
    Links and special files go to ``skipped`` and, by their name in the archive, ``left_out``."""
    out: list[tuple[EntryInfo, str]] = []
    for path in paths:
        info = adapter.stat(path)
        base = split(info.path)[0]
        cut = len(base) + 1 if base else 0
        items = [info] if info.kind != "dir" else [info, *adapter.walk(info.path, skipped=skipped)]
        for item in items:
            if item.kind not in ("file", "dir"):
                skipped.append((item.path, "symbolic link" if item.kind == "symlink" else "special file"))
                left_out.append(item.path[cut:])
                continue
            out.append((item, item.path[cut:]))
            if len(out) > MAX_ENTRIES:
                raise ArchiveError(path, f"more than {MAX_ENTRIES} files and folders were chosen",
                                   "too_many_entries", 413)
    return out


def _date_time(mtime_ns: int) -> tuple[int, int, int, int, int, int]:
    when = datetime.fromtimestamp(mtime_ns / 1e9, UTC)
    if when.year < 1980:
        return (1980, 1, 1, 0, 0, 0)
    if when.year > 2107:
        return (2107, 12, 31, 23, 59, 58)
    return (when.year, when.month, when.day, when.hour, when.minute, when.second)


def _write_zip(ctx: JobContext, adapter: StorageAdapter, members, out_fd: int, level: int, total: int) -> None:
    method = zipfile.ZIP_STORED if level == 0 else zipfile.ZIP_DEFLATED
    done = 0
    with os.fdopen(os.dup(out_fd), "wb") as raw, \
            zipfile.ZipFile(raw, "w", compression=method, compresslevel=level or None, allowZip64=True) as z:
        for info, name in members:
            entry = _entry(info, name)
            if info.kind == "dir":
                z.writestr(entry, b"")
                continue
            entry.compress_type = method
            with adapter.open_read(info.path) as src, z.open(entry, "w", force_zip64=info.size > 0xFFFF0000) as dst:
                while chunk := src.read(1024 * 1024):
                    dst.write(chunk)
                    done += len(chunk)
                    ctx.progress(done=done, total=max(total, done), message=name)
                    ctx.check()


# -- a zip written with helper processes --------------------------------------------------

PART = 8 * 1024 * 1024  # bytes of a file deflated by one helper at a time
_CRC_POLY = 0xEDB88320


def _gf2_times(mat: list[int], vec: int) -> int:
    out = 0
    i = 0
    while vec:
        if vec & 1:
            out ^= mat[i]
        vec >>= 1
        i += 1
    return out


def _gf2_square(mat: list[int]) -> list[int]:
    return [_gf2_times(mat, mat[n]) for n in range(32)]


@lru_cache(maxsize=64)
def _zeros(length: int) -> tuple[int, ...]:
    """The CRC-32 register after ``length`` zero bytes, as a matrix (as in zlib)."""
    odd = [_CRC_POLY] + [1 << n for n in range(31)]  # one zero bit
    even = _gf2_square(odd)  # two
    odd = _gf2_square(even)  # four
    result = [1 << n for n in range(32)]
    while True:
        even = _gf2_square(odd)
        if length & 1:
            result = [_gf2_times(even, v) for v in result]
        length >>= 1
        if not length:
            break
        odd = _gf2_square(even)
        if length & 1:
            result = [_gf2_times(odd, v) for v in result]
        length >>= 1
        if not length:
            break
    return tuple(result)


def crc32_combine(crc1: int, crc2: int, length2: int) -> int:
    """The CRC-32 of two pieces of data put together, from theirs and the second's length."""
    if length2 <= 0:
        return crc1
    return _gf2_times(list(_zeros(length2)), crc1) ^ crc2


def _entry(info: EntryInfo, name: str) -> zipfile.ZipInfo:
    entry = zipfile.ZipInfo(name + ("/" if info.kind == "dir" else ""), date_time=_date_time(info.mtime_ns))
    kind_bits = stat.S_IFDIR if info.kind == "dir" else stat.S_IFREG
    entry.external_attr = (stat.S_IMODE(info.mode) | kind_bits) << 16
    if info.kind == "dir":
        entry.external_attr |= 0x10  # MS-DOS directory flag
    return entry


def _zip64(size: int) -> bool:
    return size > 0xFFFF0000 or size * 1.05 > zipfile.ZIP64_LIMIT


class _Batch:
    """The parts one helper deflates at a time: (index in fds, offset, length, last) and,
    for each, (member, part, parts of that member)."""

    def __init__(self):
        self.parts: list[tuple[int, int, int, bool]] = []
        self.fds: list[int] = []
        self.tag: list[tuple[int, int, int]] = []
        self.size = 0
        self.ended: list = []  # handles of the files whose last part is in this batch

    def add(self, handle, member: int, part: int, parts: int, offset: int, length: int) -> None:
        fd = handle.fileno()
        if not self.fds or self.fds[-1] != fd:
            self.fds.append(fd)
        self.parts.append((len(self.fds) - 1, offset, length, part == parts - 1))
        self.tag.append((member, part, parts))
        self.size += length
        if part == parts - 1:
            self.ended.append(handle)

    def full(self) -> bool:
        from .textparallel import MAX_FDS

        return self.size >= PART or len(self.fds) >= MAX_FDS or len(self.parts) >= 4096


def _write_zip_parallel(ctx: JobContext, adapter: StorageAdapter, members, out_fd: int, level: int,
                        total: int, count: int) -> None:
    """_write_zip with ``count`` helper processes deflating the files' parts; the job
    writes them in order. The entries are made as ZipFile.open makes them."""
    from .textparallel import Helpers

    done = 0
    pending: dict[int, tuple] = {}
    ahead = 3 * count  # finished batches kept until it is their turn
    opened: list = []
    state = {"next": 0, "dirs": 0, "entry": None}

    def tasks():
        batch = _Batch()
        seq = 0
        for m, (info, _name) in enumerate(members):
            if info.kind != "file":
                continue
            handle = adapter.open_read(info.path)
            opened.append(handle)
            parts = max(1, -(-info.size // PART))
            for k in range(parts):
                batch.add(handle, m, k, parts, k * PART, min(PART, info.size - k * PART))
                if batch.full():
                    yield ("deflate", {"parts": batch.parts, "level": level}, batch.fds, (seq, batch.tag))
                    seq += 1
                    for h in batch.ended:
                        h.close()
                        opened.remove(h)
                    batch = _Batch()
                    while len(pending) >= ahead:
                        yield None
        if batch.parts:
            yield ("deflate", {"parts": batch.parts, "level": level}, batch.fds, (seq, batch.tag))

    def dirs_until(z: zipfile.ZipFile, m: int) -> None:
        for j in range(state["dirs"], m):
            info, name = members[j]
            if info.kind == "dir":
                z.writestr(_entry(info, name), b"")
        state["dirs"] = max(state["dirs"], m)

    def write(z: zipfile.ZipFile, m: int, k: int, parts: int, result) -> None:
        nonlocal done
        crc, length, packed, before, tail = result
        info, name = members[m]
        if k == 0:
            dirs_until(z, m)
            entry = _entry(info, name)
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.file_size = info.size
            entry.compress_size = 0
            entry.CRC = 0
            entry.flag_bits = 0
            z.fp.seek(z.start_dir)
            entry.header_offset = z.fp.tell()
            z._writecheck(entry)
            z._didModify = True
            zip64 = _zip64(info.size)
            z.fp.write(entry.FileHeader(zip64))
            state["entry"] = [entry, zip64, 0, 0, 0, tail]  # entry, zip64, crc, compressed, read, tail
        else:
            if before != state["entry"][5]:
                raise ArchiveError(info.path, "the file changed while it was packed", "changed")
            state["entry"][5] = tail
        if length != min(PART, info.size - k * PART):
            raise ArchiveError(info.path, "the file changed while it was packed", "changed")
        cur = state["entry"]
        cur[2] = crc32_combine(cur[2], crc, length) if k else crc
        cur[3] += len(packed)
        cur[4] += length
        z.fp.write(packed)
        done += length
        ctx.progress(done=done, total=max(total, done), message=name)
        if k == parts - 1:
            entry, zip64 = cur[0], cur[1]
            entry.CRC, entry.compress_size, entry.file_size = cur[2], cur[3], cur[4]
            if not zip64 and max(cur[3], cur[4]) > zipfile.ZIP64_LIMIT:
                raise ArchiveError(info.path, "the file came out too large for its entry", "pack_failed")
            z.start_dir = z.fp.tell()
            z.fp.seek(entry.header_offset)
            z.fp.write(entry.FileHeader(zip64))
            z.fp.seek(z.start_dir)
            z.filelist.append(entry)
            z.NameToInfo[entry.filename] = entry
            state["dirs"] = m + 1
            state["entry"] = None

    helpers = Helpers(count, ctx.check)
    try:
        with os.fdopen(os.dup(out_fd), "wb") as raw, \
                zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=level,
                                allowZip64=True) as z:

            def on_done(tag, result) -> None:
                pending[tag[0]] = (tag[1], result)
                while state["next"] in pending:
                    parts_of, results = pending.pop(state["next"])
                    for (m, k, parts), one in zip(parts_of, results, strict=True):
                        write(z, m, k, parts, one)
                    state["next"] += 1

            helpers.run(tasks(), on_done)
            dirs_until(z, len(members))
    except BaseException:
        helpers.close(kill=True)
        raise
    finally:
        helpers.close()
        for h in opened:
            h.close()


def _unfinished(folder_fd: int, names: list[str]) -> list[str]:
    """DirHive's own unfinished files and folders (an upload or a copy going on, or what a
    killed one left) below ``names``, by their paths. 7-Zip goes through the folders itself,
    so it would pack them, and the archive would not hold what it should. They cannot be
    left out by a pattern: wildcards are off (-spd), since the names to pack are names."""
    found: list[str] = []
    for name in names:
        for top, dirs, files, _fd in os.fwalk(name, dir_fd=folder_fd, follow_symlinks=False):
            found += [f"{top}/{entry}" for entry in (*dirs, *files) if is_temp_name(entry)]
            dirs[:] = [d for d in dirs if not is_temp_name(d)]
    return found


def _write_7z(ctx: JobContext, adapter: StorageAdapter, parent: str, names: list[str], left_out: list[str],
              staging_fd: int, out_name: str, level: int, total: int, workdir: str, fmt: str = "7z",
              password: str | None = None) -> None:
    settings = ctx.settings
    folder_fd = adapter.open_folder(parent)
    try:
        # Links and special files are left out as the zip leaves them out (a pipe could
        # also keep 7-Zip waiting); so are DirHive's own unfinished files.
        switches, after, untold = name_args(workdir, "pack", names, [*left_out, *_unfinished(folder_fd, names)])
        if untold:
            raise ArchiveError(parent, f"7-Zip cannot be given the name {untold[0]!r}", "pack_failed")
        exclude = ["-x!" + RESERVED_DIR] if not parent else []
        timeout = settings.archive_timeout_minutes * 60

        def on_output(chunk: bytes) -> None:
            found = _PERCENT.findall(chunk)
            if found:
                share = min(int(found[-1]), 100)
                ctx.progress(done=total * share // 100, total=total, message=f"{share}%")

        kind = ["-t7z", *(["-p", "-mhe=on"] if password else [])] if fmt == "7z" else \
            ["-tzip", "-mcu=on", *(["-p", "-mem=AES256"] if password else [])]
        result = limits.stream(
            _sevenzip(settings, "a", *kind, f"-mx={level}", "-bd", "-bso0", "-bsp1", "-bse2", "-snl", "-spd",
                      *switches, *exclude, "--", f"/proc/self/fd/{staging_fd}/{out_name}", *after,
                      cpu=timeout, files=total * 2 + 64 * 1024 * 1024),
            on_output=on_output, check=ctx.check, pass_fds=(folder_fd, staging_fd), timeout=timeout,
            cwd=f"/proc/self/fd/{folder_fd}", stdin_data=_password_input(password))
    finally:
        os.close(folder_fd)
    if result.returncode not in (0, 1):
        raise ArchiveError(parent, "7-Zip could not pack the files: "
                           + result.errors.decode(errors="replace").strip()[-300:], "pack_failed")


def skipped_paths(skipped: list[tuple[str, str]]) -> set[str]:
    return {path for path, _ in skipped}


@register(ARCHIVE_CREATE, access=in_location)
@failing
def pack(ctx: JobContext, params: dict) -> dict:
    from .tasks import free_name

    location, adapter = open_location(ctx, params)
    fmt = params.get("format", "zip")
    if fmt not in FORMATS:
        raise ArchiveError("", "this server cannot write that kind of archive", "bad_format", 400)
    password = job_password(ctx, params)
    if (fmt == "7z" or password) and not sevenzip_path(ctx.settings):
        raise ArchiveError("", "this server has no 7-Zip to write 7z or encrypted archives", "no_sevenzip", 400)
    level = max(0, min(9, int(params.get("level", 5))))
    paths = [normalize(p) for p in params.get("paths") or []]
    if not paths or any(not p for p in paths) or len({split(p)[0] for p in paths}) != 1:
        raise ArchiveError("", "choose files and folders in one folder", "invalid_path", 400)
    parent = split(paths[0])[0]
    dest = normalize(params.get("dest") if params.get("dest") is not None else parent)
    if adapter.stat(dest).kind != "dir":
        raise StorageError(dest, "the destination is not a folder", code="not_a_directory", status=400)
    old = ctx.resume.get("staging")
    if old:
        adapter.remove_staging(dest, old)

    skipped: list[tuple[str, str]] = []
    left_out: list[str] = []
    members = _members(adapter, paths, skipped, left_out)
    if not members:
        raise ArchiveError(parent, "there is nothing to pack", "nothing_to_pack")
    total = sum(info.size for info, _ in members if info.kind == "file")
    free = adapter.free_space(dest)
    if free is not None and total > free - 64 * 1024 * 1024:
        raise ArchiveError(dest, "there is not enough free space for the archive", "not_enough_space", 507)

    wanted = split(normalize(params.get("name") or ""))[1] or f"archive.{fmt}"
    if not wanted.lower().endswith("." + fmt):
        wanted += "." + fmt
    staging, staging_fd = adapter.create_staging(dest)
    ctx.checkpoint({"staging": staging})
    out_name = "new." + fmt
    try:
        if fmt == "zip" and not password:
            out_fd = os.open(out_name, _NEW_FILE, 0o644, dir_fd=staging_fd)
            try:
                from . import textparallel

                if level and textparallel.can_run(ctx, adapter, total):
                    _write_zip_parallel(ctx, adapter, members, out_fd, level, total,
                                        textparallel.workers_for(ctx.settings))
                else:
                    _write_zip(ctx, adapter, members, out_fd, level, total)
            finally:
                os.close(out_fd)
        else:
            (ctx.settings.data_dir / "tmp").mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=ctx.settings.data_dir / "tmp") as workdir:
                _write_7z(ctx, adapter, parent, [split(p)[1] for p in paths if p not in skipped_paths(skipped)],
                          left_out, staging_fd, out_name, level, total, workdir, fmt, password)
        # What was packed must be what is in the archive (by path, files only).
        expect = _files_of([{"path": name, "kind": info.kind} for info, name in members])
        if _files_of(_list_new(ctx.settings, fmt, staging_fd, out_name, password)) != expect:
            raise ArchiveError(dest, "the new archive did not hold what it should", "verify_failed")
        os.close(staging_fd)
        staging_fd = -1
        name = free_name(adapter, dest, wanted, False)
        info = adapter.adopt_staging(dest, staging, out_name, name)
        adapter.remove_staging(dest, staging)
    except BaseException:
        if staging_fd >= 0:
            os.close(staging_fd)
        try:
            adapter.remove_staging(dest, staging)
        except StorageError:
            log.exception("could not remove the staging folder %s in %s", staging, dest)
        raise
    created(ctx, location, info)
    ctx.progress(done=total, total=total, message="done", force=True)
    return {
        "path": info.path, "format": fmt, "files": sum(1 for i, _ in members if i.kind == "file"),
        "dirs": sum(1 for i, _ in members if i.kind == "dir"), "bytes_in": total, "size": info.size,
        "skipped": [list(x) for x in skipped][:50], "skipped_count": len(skipped),
        "encrypted": bool(password),
    }
