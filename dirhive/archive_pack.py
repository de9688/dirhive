# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Packing files and folders into a new archive on the server (a job).

params: {"location_id", "paths": [...] (all in one folder), "dest": folder, "name": file name,
         "format": "zip" | "7z", "level": 0-9, "secret": a password kept apart (jobsecrets)}

zip is written by DirHive itself (ZIP64 where needed, names in UTF-8, symbolic links and
special files left out and listed). 7z is written by 7-Zip, which reads the chosen names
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

from . import limits
from .archives import (ArchiveError, MAX_ENTRIES, _files_of, _list_new, _password_input, _sevenzip,
                       _write_list, job_password, sevenzip_path)
from .jobs import JobContext, register
from .paths import RESERVED_DIR, normalize, split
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
            entry = zipfile.ZipInfo(name + ("/" if info.kind == "dir" else ""), date_time=_date_time(info.mtime_ns))
            kind_bits = stat.S_IFDIR if info.kind == "dir" else stat.S_IFREG
            entry.external_attr = (stat.S_IMODE(info.mode) | kind_bits) << 16
            if info.kind == "dir":
                entry.external_attr |= 0x10  # MS-DOS directory flag
                z.writestr(entry, b"")
                continue
            entry.compress_type = method
            with adapter.open_read(info.path) as src, z.open(entry, "w", force_zip64=info.size > 0xFFFF0000) as dst:
                while chunk := src.read(1024 * 1024):
                    dst.write(chunk)
                    done += len(chunk)
                    ctx.progress(done=done, total=max(total, done), message=name)
                    ctx.check()


def _write_7z(ctx: JobContext, adapter: StorageAdapter, parent: str, names: list[str], left_out: list[str],
              staging_fd: int, out_name: str, level: int, total: int, workdir: str, fmt: str = "7z",
              password: str | None = None) -> None:
    settings = ctx.settings
    folder_fd = adapter.open_folder(parent)
    try:
        listfile = _write_list(workdir, "pack", names)
        # Links and special files are left out as the zip leaves them out (a pipe could
        # also keep 7-Zip waiting); so are DirHive's own unfinished files.
        exclude = ["-xr!.dirhive-*.part", *(["-x!" + RESERVED_DIR] if not parent else [])]
        names_out = [n for n in left_out if "\n" not in n]
        if names_out:
            exclude.append(f"-x@{_write_list(workdir, 'leave', names_out)}")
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
                      "-scsUTF-8", f"-i@{listfile}", *exclude, "--", f"/proc/self/fd/{staging_fd}/{out_name}",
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


@register(ARCHIVE_CREATE)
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
