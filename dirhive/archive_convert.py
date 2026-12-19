# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Packing an archive again: another format, a new or no password, volumes, or what can
still be read of a damaged one (a job).

params: {"location_id", "path": the archive, "format": "7z" | "zip", "level": 0-9,
         "secret": its password (jobsecrets), "new_secret": the new archive's password,
         "volume_mb": volumes of this many MB (7z only; 0 for one file),
         "rescue": bool, "replace": bool (default true)}

The archive is extracted by 7-Zip (zip and tar by DirHive's own reader, unless rescuing or
encrypted) into a staging folder next to it, without links and special files, packed again
by 7-Zip, listed back and checked against what was extracted, and only then takes the old
one's place (every old volume to the trash) or, without "replace", a free name next to it.
"stem.7z", or "stem.7z.001", "stem.7z.002", ... for volumes.

Without "rescue", any file 7-Zip reports as damaged fails the job (code archive_damaged).
With it, the files 7-Zip could not read whole (a wrong checksum, data cut off) are left
out and listed, and the rest is packed; an archive whose own headers are gone (a 7z cut
short) has nothing that can be read.
"""

from __future__ import annotations

import os
import re
import shutil
import stat

from . import jobsecrets, limits
from .archives import (CONVERT_FORMATS, MAX_ENTRIES, _DIR_FD, _WRONG, ArchiveError, ArchiveSet, _for_password,
                       _free_archive_name, _list_new, _needs_password, _Opened, _password_input, _run_extraction,
                       _sevenzip, _stem, _write_list, _wrong_password, list_archive, record_trashed, resolve,
                       sevenzip_path)
from .jobs import JobContext, register
from .paths import join, normalize
from .storage.base import StorageError
from .textmerge import created, failing, open_location

ARCHIVE_CONVERT = "archive_convert"
NEW_PARAM = "new_secret"
MAX_VOLUMES = 1000
MAX_VOLUME_MB = 1024 * 1024
_DAMAGED = re.compile(r"^ERROR: (?P<what>[^:]+?) : (?P<name>.+)$")
_PERCENT = re.compile(rb"(\d{1,3})%")
_RESERVE = 64 * 1024 * 1024


def _new_password(ctx: JobContext, params: dict) -> str | None:
    if not params.get(NEW_PARAM):
        return None
    password = jobsecrets.get(ctx.settings, params[NEW_PARAM])
    if password is None:
        raise ArchiveError(params.get("path", ""), "the password is no longer kept; give it again",
                           "password_needed", 400)
    return password


def _source_password(ctx: JobContext, params: dict) -> str | None:
    if not params.get(jobsecrets.PARAM):
        return None
    password = jobsecrets.get(ctx.settings, params[jobsecrets.PARAM])
    if password is None:
        raise ArchiveError(params.get("path", ""), "the password is no longer kept; give it again",
                           "password_needed", 400)
    return password


def damaged_files(errors: bytes) -> list[tuple[str, str]]:
    """(name, what) for each file 7-Zip said it could not read whole."""
    out = []
    for line in errors.decode("utf-8", errors="replace").splitlines():
        m = _DAMAGED.match(line.strip())
        if m:
            out.append((m.group("name").strip(), m.group("what").strip()))
    return out


def _files_below(root_fd: int) -> list[str]:
    out: list[str] = []
    for top, _dirs, files, _fd in os.fwalk(".", dir_fd=root_fd, follow_symlinks=False):
        base = "" if top == "." else top[2:]
        out.extend(join(base, f) for f in files)
    return sorted(out)


def _unlink_below(root_fd: int, rel: str) -> bool:
    """Removes the file root/rel (never through a link); whether it was there."""
    parts = [p for p in rel.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return False
    fd = os.open(".", _DIR_FD, dir_fd=root_fd)
    try:
        for part in parts[:-1]:
            try:
                child = os.open(part, _DIR_FD, dir_fd=fd)
            except OSError:
                return False
            os.close(fd)
            fd = child
        try:
            st = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if stat.S_ISREG(st.st_mode):
            os.unlink(parts[-1], dir_fd=fd)
            return True
        return False
    finally:
        os.close(fd)


def _volume_names(stem: str, fmt: str, count: int) -> list[str]:
    base = f"{stem}.{fmt}"
    return [base] if count == 0 else [f"{base}.{n:03d}" for n in range(1, count + 1)]


def _free_names(adapter, folder: str, stem: str, fmt: str, count: int) -> list[str]:
    """Names for the new archive (or its volumes) none of which is taken."""
    if count == 0:
        return [_free_archive_name(adapter, folder, f"{stem}.{fmt}")]
    for n in range(1, 10000):
        candidate = stem if n == 1 else f"{stem} ({n})"
        names = _volume_names(candidate, fmt, count)
        taken = False
        for name in [f"{candidate}.{fmt}", *names]:
            try:
                adapter.stat(join(folder, name))
                taken = True
                break
            except StorageError as exc:
                if exc.code != "not_found":
                    raise
        if not taken:
            return names
    raise StorageError(join(folder, stem), "no free name was found", code="already_exists", status=409)


@register(ARCHIVE_CONVERT)
@failing
def convert(ctx: JobContext, params: dict) -> dict:
    location, adapter = open_location(ctx, params)
    settings = ctx.settings
    path = normalize(params["path"])
    fmt = params.get("format") or "7z"
    if fmt not in CONVERT_FORMATS:
        raise ArchiveError(path, "an archive can only be packed again as 7z or zip", "bad_format", 400)
    if not sevenzip_path(settings):
        raise ArchiveError(path, "this server has no 7-Zip to pack archives again", "no_sevenzip", 400)
    level = max(0, min(9, int(params.get("level", 5))))
    volume_mb = int(params.get("volume_mb") or 0)
    if volume_mb and (fmt != "7z" or not 1 <= volume_mb <= MAX_VOLUME_MB):
        raise ArchiveError(path, "only 7z archives can be split into volumes (of 1 MB or more)", "bad_volumes", 400)
    rescue = bool(params.get("rescue"))
    replace = bool(params.get("replace", True))
    password = _source_password(ctx, params)
    new_password = _new_password(ctx, params)

    archive = resolve(adapter, path, sevenzip_path(settings))
    folder = archive.folder
    volumes = [adapter.stat(join(folder, v)) for v in archive.volumes]
    old_size = sum(v.size for v in volumes)
    listing = None
    try:
        listing = list_archive(settings, location.id, adapter, path, password)
    except ArchiveError as exc:
        if not rescue or exc.code in ("wrong_password", "unsupported_archive", "too_many_entries"):
            raise
    if listing is not None:
        if listing.truncated:
            raise ArchiveError(path, f"this archive has more than {MAX_ENTRIES} entries", "too_many_entries", 413)
        encrypted = listing.encrypted or any(e["encrypted"] for e in listing.entries)
        if encrypted and password is None:
            raise _needs_password(path)
        if encrypted or rescue:
            archive = _for_password(archive, settings)
        unpacked = sum(e["size"] for e in listing.entries if e["kind"] == "file")
        biggest = max((e["size"] for e in listing.entries if e["kind"] == "file"), default=0)
    else:  # rescuing an archive that cannot even be listed: 7-Zip reads what it can
        archive = ArchiveSet(archive.folder, archive.format, "7z", list(archive.volumes))
        unpacked = biggest = 0
    free = adapter.free_space(folder)
    if free is not None and unpacked + old_size + _RESERVE > free:
        raise ArchiveError(folder, "there is not enough free space to pack the archive again", "not_enough_space", 507)
    if volume_mb and max(unpacked, old_size) > volume_mb * 1024 * 1024 * MAX_VOLUMES:
        raise ArchiveError(path, f"this would make more than {MAX_VOLUMES} volumes", "bad_volumes", 400)

    old = ctx.resume.get("staging")
    if old:
        adapter.remove_staging(folder, old)
    staging, staging_fd = adapter.create_staging(folder)
    ctx.checkpoint({"staging": staging})
    timeout = settings.archive_timeout_minutes * 60
    trashed: list[tuple[str, str]] = []
    placed: list[str] = []
    damaged: list[list[str]] = []
    left_out: list[list[str]] = []
    total = unpacked or old_size

    def check() -> None:
        ctx.check()
        st = os.fstatvfs(staging_fd)
        if st.f_bavail * st.f_frsize < _RESERVE:
            raise ArchiveError(folder, "the disk is full; nothing was changed", "not_enough_space", 507)

    def report(done: int, message: str) -> None:
        ctx.progress(done=done, total=max(total, done), message=message)

    try:
        os.mkdir("c", 0o700, dir_fd=staging_fd)
        content_fd = os.open("c", _DIR_FD, dir_fd=staging_fd)
        try:
            with _Opened(adapter, archive, settings) as opened:
                if listing is not None and opened.key != listing.key:
                    raise ArchiveError(path, "the archive changed while it was being checked; try again",
                                       "changed", 409)
                if listing is not None and not rescue:
                    files = [e for e in listing.entries if e["kind"] == "file"]
                    result, _child, left_out = _run_extraction(
                        ctx, opened, listing, content_fd, only=False, files=files, junk=set(), wanted=None,
                        biggest=biggest, password=password, report=report)
                else:
                    cap = (free - _RESERVE) if free is not None else 1 << 40
                    links = sorted(e["path"] for e in (listing.entries if listing is not None else [])
                                   if e["kind"] in ("link", "special") and "\n" not in e["path"])
                    left_out = [[p, "link or special file"] for p in links]
                    exclude = ["-scsUTF-8", f"-x@{_write_list(opened.workdir, 'exclude', links)}"] if links else []
                    result = limits.stream(
                        _sevenzip(settings, "x", "-bd", "-bso0", "-bsp1", "-bse2", "-spd", "-y", "-sccUTF-8",
                                  *exclude, f"-o/proc/self/fd/{content_fd}", "--", archive.first, cpu=timeout,
                                  files=max(biggest + 1024 * 1024, min(cap, 1 << 40))),
                        on_output=lambda chunk: _progress(chunk, total, report), check=check,
                        pass_fds=(*opened.fds, content_fd), timeout=timeout, cwd=opened.workdir,
                        stdin_data=_password_input(password))
            if password is not None and result.returncode != 0 and _WRONG.search(result.errors):
                raise _wrong_password(path)
            if archive.engine == "python" and result.returncode != 0:
                raise ArchiveError(path, "the archive could not be read whole (" + result.errors.decode(
                    errors="replace").strip()[-200:] + "); rescue what can be read instead", "archive_damaged")
            bad = damaged_files(result.errors)
            if result.returncode not in (0, 1, 2) or (result.returncode == 2 and not bad and not rescue):
                raise ArchiveError(path, "the archive could not be read: "
                                   + result.errors.decode(errors="replace").strip()[-300:], "archive_unreadable")
            if bad and not rescue:
                raise ArchiveError(path, f"{len(bad)} file(s) in the archive are damaged, such as {bad[0][0]}; "
                                   "rescue what can be read instead", "archive_damaged")
            for name, what in bad:
                if _unlink_below(content_fd, name):
                    damaged.append([name, what])
            adapter.clean_staging(folder, staging)
            expect = _files_below(content_fd)
            if not expect:
                raise ArchiveError(path, "no file could be read from the archive"
                                   + (f": {bad[0][1]}" if bad else ""), "archive_unreadable")
            packed_bytes = sum(os.stat(name, dir_fd=content_fd, follow_symlinks=False).st_size for name in expect)
            kind = ["-t7z", *(["-p", "-mhe=on"] if new_password else [])] if fmt == "7z" else \
                ["-tzip", "-mcu=on", *(["-p", "-mem=AES256"] if new_password else [])]
            split_args = [f"-v{volume_mb}m"] if volume_mb else []
            out_name = f"new.{fmt}"
            result = limits.stream(
                _sevenzip(settings, "a", "-bd", "-bso0", "-bsp1", "-bse2", *kind, f"-mx={level}", *split_args,
                          "--", f"/proc/self/fd/{staging_fd}/{out_name}", "*", cpu=timeout,
                          files=packed_bytes * 2 + _RESERVE),
                on_output=lambda chunk: _progress(chunk, total, report), check=check,
                pass_fds=(staging_fd, content_fd), timeout=timeout, cwd=f"/proc/self/fd/{content_fd}",
                stdin_data=_password_input(new_password))
            if result.returncode not in (0, 1):
                raise ArchiveError(path, "the new archive could not be made: "
                                   + result.errors.decode(errors="replace").strip()[-300:], "pack_failed")
        finally:
            os.close(content_fd)
        shutil.rmtree("c", dir_fd=staging_fd)
        made = sorted(n for n in os.listdir(staging_fd) if n == out_name or n.startswith(out_name + "."))
        want = [f"{out_name}.{n:03d}" for n in range(1, len(made) + 1)] if volume_mb else [out_name]
        if not made or made != want:
            raise ArchiveError(path, "the new archive was not written", "verify_failed")
        if len(made) > MAX_VOLUMES:
            raise ArchiveError(path, f"this made more than {MAX_VOLUMES} volumes", "bad_volumes", 400)
        got = sorted(e["path"] for e in _list_new(settings, fmt, staging_fd, made[0], new_password)
                     if e["kind"] == "file")
        if got != expect:
            raise ArchiveError(path, "the new archive did not hold what it should; nothing was changed",
                               "verify_failed")
        os.close(staging_fd)
        staging_fd = -1
        if replace:
            for volume in archive.volumes:
                rel = join(folder, volume)
                trashed.append((rel, adapter.move_to_trash(rel)))
        try:
            names = _free_names(adapter, folder, _stem(archive.first), fmt, len(made) if volume_mb else 0)
            infos = []
            for item, final in zip(made, names, strict=True):
                infos.append(adapter.adopt_staging(folder, staging, item, final))
                placed.append(join(folder, final))
        except StorageError:
            for rel in placed:
                try:
                    adapter.remove(rel)
                except StorageError:
                    pass
            for rel, trash_path in reversed(trashed):
                try:
                    adapter.restore_from_trash(trash_path, rel)
                except StorageError:
                    pass
            trashed.clear()
            raise
        adapter.remove_staging(folder, staging)
    except BaseException:
        if staging_fd >= 0:
            os.close(staging_fd)
        try:
            adapter.remove_staging(folder, staging)
        except StorageError:
            pass
        raise

    by_path = {join(folder, v.name): v for v in volumes}
    record_trashed(ctx, location, [(rel, trash_path, by_path[rel]) for rel, trash_path in trashed])
    for info in infos:
        created(ctx, location, info)
    ctx.progress(done=total, total=total, message="done", force=True)
    return {
        "path": infos[0].path, "format": fmt, "volumes": len(infos) if volume_mb else 0,
        "files": len(expect), "encrypted": bool(new_password), "rescued": rescue,
        "damaged": damaged[:50], "damaged_count": len(damaged),
        "skipped": left_out[:50], "skipped_count": len(left_out), "replaced": replace,
        "old_size": old_size, "new_size": sum(i.size for i in infos), "trashed": [rel for rel, _ in trashed],
    }


def _progress(chunk: bytes, total: int, report) -> None:
    found = _PERCENT.findall(chunk)
    if found:
        share = min(int(found[-1]), 100)
        report(total * share // 100, f"{share}%")
