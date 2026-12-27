# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Adding files to an archive and renaming what is inside it (a job).

params: {"location_id", "path": the archive,
         "rename": [[old, new], ...] (entry paths; a folder takes everything below it),
         "add": [paths of files and folders in one folder of the location],
         "add_to": folder inside the archive ("" for the top),
         "on_conflict": "replace" | "skip" (an added file whose name is in the archive),
         "replace": bool (default true), "convert_to": "7z" | "zip"}

Like removing entries (archives.clean), the original is never written to: a new archive
is written into a staging folder next to it, listed back and checked against what it
should hold, and only then takes the old one's place (every old volume to the trash) or,
without "replace", a free name next to it. zip and tar are copied entry by entry by the
Python child, with the new names and the added files at the end. 7z, RAR and archives
split into volumes are extracted (without links and special files) into the staging
folder, changed there and packed again by 7-Zip: as 7z for a 7z archive, as "convert_to"
for the others, which 7-Zip cannot write. Encrypted archives are not changed.
"""

from __future__ import annotations

import json
import os
import shutil
import stat

from . import limits
from .archive_child import clean_path
from .archive_pack import _members
from .archives import (CONVERT_FORMATS, MAX_ENTRIES, _DIR_FD, _NEW_FILE, _SPLIT, ArchiveError, _Opened,
                       _list_new, _make_folders, _python_child, _sevenzip, _stem, check_opened, content_of,
                       list_archive, put_in_place, record_volumes_trashed, resolve, sevenzip_extract, sevenzip_path,
                       tar_compression, told_files)
from .jobs import JobContext, in_location, register
from .paths import join, normalize, split
from .storage.base import StorageError
from .textmerge import created, failing, open_location

ARCHIVE_EDIT = "archive_edit"
EDIT_CONFLICTS = ("replace", "skip")
MAX_RENAMES = 1000


def _clean(path: str, what: str) -> str:
    cleaned = clean_path(path or "")
    if cleaned is None or "\n" in cleaned:
        raise ArchiveError(path, f"{what} is not a name that can be used in an archive", "invalid_name", 400)
    return cleaned


def _parents(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


class Plan:
    """What the new archive holds, worked out from the listing; raises for anything that
    cannot be done (a name taken twice, a file where a folder would be, and so on)."""

    def __init__(self, entries: list[dict], renames: list[tuple[str, str]]):
        self.entries = entries
        self.renames = renames
        self.cleaned = {e["path"]: clean_path(e["path"]) for e in entries}
        known = {c for c in self.cleaned.values() if c}
        known |= {p for c in list(known) for p in _parents(c)}
        for i, (old, new) in enumerate(renames):
            if old not in known:
                raise ArchiveError(old, "there is no such file or folder in the archive", "not_found", 404)
            if new == old or new.startswith(old + "/"):
                raise ArchiveError(old, "a name cannot be moved into itself", "bad_rename", 400)
            for other, _ in renames[i + 1:]:
                if other == old or other.startswith(old + "/") or old.startswith(other + "/"):
                    raise ArchiveError(old, "one rename is inside another", "bad_rename", 400)

    def new_path(self, cleaned: str) -> str:
        for old, new in self.renames:
            if cleaned == old or cleaned.startswith(old + "/"):
                return new + cleaned[len(old):]
        return cleaned

    def layout(self, drop: set[str]) -> tuple[dict[str, dict], set[str]]:
        """The files of the new archive (new path -> entry) and its folders."""
        files: dict[str, dict] = {}
        dirs: set[str] = set()
        for e in self.entries:
            if e["path"] in drop or not self.cleaned[e["path"]]:
                continue
            path = self.new_path(self.cleaned[e["path"]])
            if e["kind"] == "dir":
                dirs.add(path)
                continue
            if path in files:
                raise ArchiveError(path, f"two entries would be named {path}", "name_taken", 409)
            files[path] = e
            dirs.update(_parents(path))
        if clash := sorted(set(files) & dirs):
            raise ArchiveError(clash[0], f"{clash[0]} would be a file and a folder", "name_taken", 409)
        return files, dirs


@register(ARCHIVE_EDIT, access=in_location)
@failing
def edit(ctx: JobContext, params: dict) -> dict:
    location, adapter = open_location(ctx, params)
    settings = ctx.settings
    path = normalize(params["path"])
    policy = params.get("on_conflict") or "replace"
    if policy not in EDIT_CONFLICTS:
        raise ArchiveError(path, "say what to do with names that are taken", "bad_conflict", 400)
    convert_to = params.get("convert_to") or "7z"
    if convert_to not in CONVERT_FORMATS:
        raise ArchiveError(path, "an archive can only be converted to 7z or zip", "bad_format", 400)
    replace = bool(params.get("replace", True))
    renames = [(_clean(a, "the old name"), _clean(b, "the new name")) for a, b in params.get("rename") or []]
    if len(renames) > MAX_RENAMES:
        raise ArchiveError(path, f"at most {MAX_RENAMES} renames at once", "too_many_entries", 413)
    sources = [normalize(p) for p in params.get("add") or []]
    add_to = clean_path(params.get("add_to") or "") or ""
    if not renames and not sources:
        raise ArchiveError(path, "say what to add or rename", "nothing_to_change", 400)

    listing = list_archive(settings, location.id, adapter, path)
    if listing.encrypted or any(e["encrypted"] for e in listing.entries):
        raise ArchiveError(path, "encrypted archives cannot be changed", "encrypted_readonly")
    if listing.truncated:
        raise ArchiveError(path, f"this archive has more than {MAX_ENTRIES} entries", "too_many_entries", 413)
    archive = resolve(adapter, path, sevenzip_path(settings))
    folder = archive.folder
    volumes = [adapter.stat(join(folder, v)) for v in archive.volumes]
    plan = Plan(listing.entries, renames)

    # What is added: the chosen files and folders with all below them, under add_to.
    skipped: list[tuple[str, str]] = []
    adds: list[tuple[str, str, str, int]] = []  # (path in the location, name inside, kind, size)
    parent = ""
    if sources:
        if any(not p for p in sources) or len({split(p)[0] for p in sources}) != 1:
            raise ArchiveError(path, "choose files and folders in one folder", "invalid_path", 400)
        parent = split(sources[0])[0]
        own = {join(folder, v) for v in archive.volumes}
        for info, name in _members(adapter, sources, skipped, []):
            if info.path in own:
                raise ArchiveError(info.path, "an archive cannot be added to itself", "invalid_path", 400)
            adds.append((info.path, join(add_to, name), info.kind, info.size))

    files, dirs = plan.layout(set())
    drop: set[str] = set()  # entries an added file replaces
    added: list[tuple[str, str, str, int]] = []
    left_alone: list[str] = []
    for source, name, kind, size in adds:
        if any(p in files for p in _parents(name)):
            raise ArchiveError(name, f"{name} would be inside a file", "name_taken", 409)
        if kind == "dir":
            if name in files:
                raise ArchiveError(name, f"{name} is a file in the archive", "name_taken", 409)
            if name not in dirs:
                added.append((source, name, kind, size))
            continue
        if name in dirs:
            raise ArchiveError(name, f"{name} is a folder in the archive", "name_taken", 409)
        if name in files:
            if policy == "skip":
                left_alone.append(name)
                continue
            drop.add(files[name]["path"])
        added.append((source, name, kind, size))
    files, dirs = plan.layout(drop)
    changed = any(plan.new_path(c) != c for c in plan.cleaned.values() if c)
    if not changed and not added:
        raise ArchiveError(path, "nothing would change in the archive", "nothing_to_change")

    convert = archive.engine == "7z" and (archive.format != "7z" or len(archive.volumes) > 1
                                          or _SPLIT.match(archive.first) is not None)
    fmt = convert_to if convert else archive.format
    new_name = f"{_stem(archive.first)}.{fmt}" if convert else archive.first
    old_size = sum(v.size for v in volumes)
    add_bytes = sum(size for _, _, kind, size in added if kind == "file")
    kept_bytes = sum(e["size"] for e in files.values())
    needed = old_size + add_bytes + (kept_bytes if archive.engine == "7z" else 0) + 64 * 1024 * 1024
    free = adapter.free_space(folder)
    if free is not None and needed > free:
        raise ArchiveError(folder, "there is not enough free space to write the new archive", "not_enough_space", 507)
    max_out = 2 * (old_size + kept_bytes + add_bytes) + 64 * 1024 * 1024
    # What the new archive must hold: the files with their sizes, and the links and special
    # files a zip or tar keeps as they are (7-Zip, which packs the others again, drops them).
    keeps_links = archive.engine == "python"
    expect = content_of([{"path": new, "kind": e["kind"], "size": e["size"]} for new, e in files.items()]
                        + [{"path": name, "kind": "file", "size": size} for _, name, kind, size in added
                           if kind == "file"], keeps_links)

    old = ctx.resume.get("staging")
    if old:
        adapter.remove_staging(folder, old)
    staging, staging_fd = adapter.create_staging(folder)
    ctx.checkpoint({"staging": staging})
    trashed: list[tuple[str, str]] = []
    try:
        with _Opened(adapter, archive, settings) as opened:
            check_opened(opened, listing, volumes, path)
            if archive.engine == "python":
                _rewrite(ctx, adapter, opened, plan, drop, added, parent, staging_fd, new_name, max_out)
            else:
                _repack(ctx, adapter, opened, listing, plan, drop, added, staging, staging_fd, new_name, fmt,
                        max_out)
        made = os.stat(new_name, dir_fd=staging_fd, follow_symlinks=False)
        if not stat.S_ISREG(made.st_mode):
            raise ArchiveError(path, "the new archive was not written", "verify_failed")
        got = content_of(_list_new(settings, fmt, staging_fd, new_name), keeps_links)
        if got != expect:
            raise ArchiveError(path, "the new archive did not hold what it should; nothing was changed",
                               "verify_failed")
        os.close(staging_fd)
        staging_fd = -1
        info = put_in_place(adapter, archive, volumes, staging, new_name, convert, replace, trashed)
    except BaseException:
        if staging_fd >= 0:
            os.close(staging_fd)
        try:
            adapter.remove_staging(folder, staging)
        except StorageError:
            pass
        record_volumes_trashed(ctx, location, folder, volumes, trashed)  # what could not go back
        raise

    record_volumes_trashed(ctx, location, folder, volumes, trashed)
    created(ctx, location, info)
    return {
        "path": info.path, "format": fmt, "converted": convert, "replaced": replace,
        "renamed": sum(1 for e in plan.entries if e["kind"] == "file" and plan.cleaned[e["path"]]
                       and plan.new_path(plan.cleaned[e["path"]]) != plan.cleaned[e["path"]]),
        "added": sum(1 for _, _, kind, _ in added if kind == "file"),
        "overwritten": len(drop), "left_alone": left_alone[:50], "left_alone_count": len(left_alone),
        "skipped": [list(x) for x in skipped][:50], "skipped_count": len(skipped),
        "old_size": old_size, "new_size": info.size, "trashed": [rel for rel, _ in trashed],
    }


def _rewrite(ctx: JobContext, adapter, opened: _Opened, plan: Plan, drop: set[str], added, parent: str,
             staging_fd: int, new_name: str, max_out: int) -> None:
    """zip and tar: the Python child copies the archive with the changes."""
    archive = opened.archive
    rename = {}
    for e in plan.entries:
        cleaned = plan.cleaned[e["path"]]
        if cleaned and e["path"] not in drop and plan.new_path(cleaned) != cleaned:
            rename[e["path"]] = plan.new_path(cleaned)
    cut = len(parent) + 1 if parent else 0
    body = {"drop": sorted(drop), "rename": rename,
            "add": [[source[cut:], name, kind] for source, name, kind, _ in added]}
    src_fd = adapter.open_folder(parent) if added else -1
    out_fd = os.open(new_name, _NEW_FILE, 0o644, dir_fd=staging_fd)
    folder = ctx.settings.data_dir / "tmp"
    folder.mkdir(parents=True, exist_ok=True)
    plan_fd = os.open(folder, os.O_TMPFILE | os.O_RDWR, 0o600)
    summary: dict = {}
    buffer = b""

    def on_output(chunk: bytes) -> None:
        nonlocal buffer, summary
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            item = json.loads(line)
            if item.get("end"):
                summary = item
            else:
                ctx.progress(done=item["bytes"], message=f"{item['files']} files")

    try:
        os.write(plan_fd, json.dumps(body, ensure_ascii=False).encode("utf-8"))
        os.lseek(plan_fd, 0, os.SEEK_SET)
        argv = _python_child("edit", archive.format, str(opened.fds[0]), str(out_fd), str(plan_fd),
                             tar_compression(archive.first) if archive.format == "tar" else "", str(max_out),
                             *([str(src_fd)] if src_fd >= 0 else []))
        result = limits.stream(argv, on_output=on_output, check=ctx.check,
                               pass_fds=(*opened.fds, out_fd, plan_fd, *([src_fd] if src_fd >= 0 else [])),
                               timeout=ctx.settings.archive_timeout_minutes * 60)
    finally:
        os.close(plan_fd)
        os.close(out_fd)
        if src_fd >= 0:
            os.close(src_fd)
    if result.returncode != 0 or not summary:
        raise ArchiveError(archive.path, "the archive could not be rewritten: "
                           + result.errors.decode(errors="replace").strip()[-300:], "archive_unreadable")


def _makedirs(root_fd: int, path: str) -> int:
    """The folder root/path, made where missing; never through a link."""
    fd = os.open(".", _DIR_FD, dir_fd=root_fd)
    for part in [p for p in path.split("/") if p]:
        try:
            os.mkdir(part, 0o755, dir_fd=fd)
        except FileExistsError:
            pass
        try:
            child = os.open(part, _DIR_FD, dir_fd=fd)
        finally:
            os.close(fd)
        fd = child
    return fd


def _repack(ctx: JobContext, adapter, opened: _Opened, listing, plan: Plan, drop: set[str], added,
            staging: str, staging_fd: int, new_name: str, fmt: str, max_out: int) -> None:
    """7z, RAR and split archives: extract into staging/c, change it there, pack it again."""
    settings = ctx.settings
    archive = opened.archive
    timeout = settings.archive_timeout_minutes * 60
    os.mkdir("c", 0o700, dir_fd=staging_fd)
    content_fd = os.open("c", _DIR_FD, dir_fd=staging_fd)
    try:
        # 7-Zip is told the files that stay, and nothing else (see sevenzip_extract).
        stay = [e for e in listing.entries if e["kind"] == "file" and e["path"] not in drop]
        told, links, _left = told_files(listing.entries, stay, listing.raw)
        biggest = max((e["size"] for e in listing.entries if e["kind"] == "file"), default=0)
        result, _untold = sevenzip_extract(settings, opened, content_fd, [e["path"] for e in told], links,
                                           cap=biggest + 1024 * 1024, timeout=timeout,
                                           on_output=lambda chunk: None, check=ctx.check)
        if result.returncode not in (0, 1):
            raise ArchiveError(archive.path, "the archive could not be extracted: "
                               + result.errors.decode(errors="replace").strip()[-300:], "archive_unreadable")
        _make_folders(content_fd, [e for e in listing.entries if e["kind"] == "dir"], listing.raw)  # empty ones too
        adapter.clean_staging(archive.folder, staging)
        for old, new in plan.renames:
            old_dir, old_name = split(old)
            new_dir, new_name_inside = split(new)
            src = _makedirs(content_fd, old_dir)
            dst = _makedirs(content_fd, new_dir)
            try:
                os.rename(old_name, new_name_inside, src_dir_fd=src, dst_dir_fd=dst)
            except FileNotFoundError:
                if not any(plan.cleaned.get(d) == old for d in drop):
                    raise  # otherwise it is a file an added one replaces, left out above
            finally:
                os.close(src)
                os.close(dst)
        for source, name, kind, _size in added:
            ctx.check()
            if kind == "dir":
                os.close(_makedirs(content_fd, name))
                continue
            inside, base = split(name)
            dir_fd = _makedirs(content_fd, inside)
            try:
                try:
                    os.unlink(base, dir_fd=dir_fd)  # the file it replaces
                except FileNotFoundError:
                    pass
                with adapter.open_read(source) as src, \
                        os.fdopen(os.open(base, _NEW_FILE, 0o644, dir_fd=dir_fd), "wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                    st = os.fstat(src.fileno())
                    os.utime(dst.fileno(), ns=(st.st_atime_ns, st.st_mtime_ns))
            finally:
                os.close(dir_fd)
        kind = ["-tzip", "-mcu=on"] if fmt == "zip" else ["-t7z"]
        result = limits.stream(
            _sevenzip(settings, "a", "-bd", "-bso0", "-bsp1", "-bse2", *kind, "-mx=5", "--",
                      f"/proc/self/fd/{staging_fd}/{new_name}", "*", cpu=timeout, files=max_out),
            on_output=lambda chunk: None, check=ctx.check, pass_fds=(staging_fd, content_fd),
            timeout=timeout, cwd=f"/proc/self/fd/{content_fd}")
        if result.returncode not in (0, 1):
            raise ArchiveError(archive.path, "the new archive could not be made: "
                               + result.errors.decode(errors="replace").strip()[-300:], "archive_unreadable")
    finally:
        os.close(content_fd)
    shutil.rmtree("c", dir_fd=staging_fd)
