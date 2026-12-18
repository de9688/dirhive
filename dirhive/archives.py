# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Archives: find the format and the volumes, list the contents, read one entry, extract.

Two engines, each in a limited child process that gets the archive as open files (never
a path, so it cannot be steered through links):

- zip and tar (also .tar.gz/.bz2/.xz) with Python's own readers (archive_child.py);
- 7z, RAR and archives split into volumes with the 7-Zip program, when it is installed.
  7-Zip finds the other volumes by name, so it runs in an empty private folder holding
  links named after the volumes that point at the open files (/proc/self/fd/N).

Extraction writes into a hidden staging folder inside the destination, which is then
cleaned (no links, special files or reserved names are kept) and renamed into place, so a
half-finished extraction is never visible and nothing is replaced.

Encrypted archives are reported as encrypted and not opened: DirHive has no passwords.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, UTC

from sqlalchemy.orm import Session

from . import events, index_ops, limits
from .jobs import JobContext, register
from .models import Location
from .paths import join, normalize, split
from .storage import adapter_for
from .storage.base import StorageAdapter, StorageError

log = logging.getLogger("dirhive.archives")

EXTRACT = "extract"
MAX_ENTRIES = 100_000
PREVIEW_MAX = {"text": 2 * 1024 * 1024, "image": 50 * 1024 * 1024}

_SPLIT = re.compile(r"^(?P<base>.+\.(?P<fmt>7z|zip|tar|rar))\.(?P<n>\d{3})$", re.I)
_RAR_PART = re.compile(r"^(?P<base>.+)\.part(?P<n>\d+)\.rar$", re.I)
_RAR_OLD = re.compile(r"^(?P<base>.+)\.r(?P<n>\d{2})$", re.I)
_ZIP_SPAN = re.compile(r"^(?P<base>.+)\.z(?P<n>\d{2})$", re.I)
_TAR = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tbz", ".tar.xz", ".txz")


class ArchiveError(StorageError):
    def __init__(self, path: str, message: str, code: str, status: int = 422):
        super().__init__(path, message, code=code, status=status)


def archive_format(name: str) -> str | None:
    """zip, tar, 7z or rar when ``name`` looks like (a volume of) an archive."""
    lower = name.lower()
    if m := _SPLIT.match(name):
        return m["fmt"].lower()
    if _RAR_PART.match(name) or lower.endswith(".rar") or _RAR_OLD.match(name):
        return "rar"
    if lower.endswith(".zip") or _ZIP_SPAN.match(name):
        return "zip"
    if lower.endswith(".7z"):
        return "7z"
    if lower.endswith(_TAR):
        return "tar"
    return None


# -- finding the volumes ------------------------------------------------------------------


@dataclass
class ArchiveSet:
    folder: str
    format: str
    engine: str  # python | 7z
    volumes: list[str]  # names in folder, the one to open first
    first: str = field(init=False)

    def __post_init__(self):
        self.first = self.volumes[0]

    @property
    def path(self) -> str:
        return join(self.folder, self.first)


def _numbered(names: set[str], pattern: re.Pattern, base: str) -> list[tuple[int, str]]:
    out = []
    for name in names:
        m = pattern.match(name)
        if m and m["base"] == base:
            out.append((int(m["n"]), name))
    return sorted(out)


def _contiguous(numbered: list[tuple[int, str]], start: int, path: str) -> list[str]:
    for expected, (n, _name) in enumerate(numbered, start):
        if n != expected:
            raise ArchiveError(path, f"volume {expected} of this archive is missing", "missing_volume")
    return [name for _n, name in numbered]


def resolve(adapter: StorageAdapter, path: str, sevenzip: str | None) -> ArchiveSet:
    """The archive ``path`` belongs to, with all its volumes in order."""
    folder, name = split(path)
    fmt = archive_format(name)
    if fmt is None:
        raise ArchiveError(path, "this is not an archive DirHive can open", "not_an_archive", 400)
    if adapter.stat(path).kind != "file":
        raise ArchiveError(path, "this is not a file", "not_an_archive", 400)

    def siblings() -> set[str]:
        return {e.name for e in adapter.list_dir(folder) if e.kind == "file"}

    if m := _SPLIT.match(name):
        found = _numbered(siblings(), _SPLIT, m["base"])
        found = [(n, v) for n, v in found if _SPLIT.match(v)["fmt"].lower() == fmt]
        result = ArchiveSet(folder, fmt, "7z", _contiguous(found, 1, path))
    elif m := _RAR_PART.match(name):
        result = ArchiveSet(folder, "rar", "7z", _contiguous(_numbered(siblings(), _RAR_PART, m["base"]), 1, path))
    elif (m := _RAR_OLD.match(name)) or name.lower().endswith(".rar"):
        base = m["base"] if m else name[:-4]
        names = siblings()
        head = next((n for n in names if n.lower() == f"{base}.rar".lower()), None)
        if head is None:
            raise ArchiveError(path, f"the first volume {base}.rar is missing", "missing_volume")
        rest = _contiguous(_numbered(names, _RAR_OLD, base), 0, path)
        result = ArchiveSet(folder, "rar", "7z", [head, *rest])
    elif (m := _ZIP_SPAN.match(name)) or name.lower().endswith(".zip"):
        base = m["base"] if m else name[:-4]
        names = siblings()
        parts = _numbered(names, _ZIP_SPAN, base)
        last = next((n for n in names if n.lower() == f"{base}.zip".lower()), None)
        if not parts:
            result = ArchiveSet(folder, "zip", "python", [name])
        elif last is None:
            raise ArchiveError(path, f"the last volume {base}.zip is missing", "missing_volume")
        else:
            # A spanned zip is opened at its last part (.zip), which holds the directory.
            result = ArchiveSet(folder, "zip", "7z", [last, *_contiguous(parts, 1, path)])
    elif fmt == "7z":
        result = ArchiveSet(folder, "7z", "7z", [name])
    else:
        result = ArchiveSet(folder, "tar", "python", [name])
    if result.engine == "7z" and sevenzip is None:
        raise ArchiveError(path, "opening this archive needs 7-Zip 22 or newer, which this server does not have",
                           "unsupported_archive", 400)
    return result


# 7-Zip 22 and newer refuse links that point out of the folder they extract into, and make
# links only after the files. p7zip, the old fork that is still "7z" on some distributions,
# does neither, so it is not used.
SEVENZIP_MIN = (22, 0)
_SZ_VERSION = re.compile(rb"7-Zip(?: \[\d+\]| \([a-z]\))? (\d+)\.(\d+)")
_sz_warned: set[str] = set()


@functools.lru_cache(maxsize=8)
def _sevenzip_problem(path: str, mtime_ns: int) -> str | None:
    """None when the program at ``path`` is a 7-Zip DirHive can use, otherwise why not."""
    try:
        banner = subprocess.run([path], stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
                                env=limits.child_env()).stdout[:4096]
    except (OSError, subprocess.SubprocessError) as exc:
        return f"it could not be run ({exc})"
    if b"p7zip" in banner:
        return "it is p7zip, which is no longer maintained"
    m = _SZ_VERSION.search(banner)
    if m is None:
        return "it does not look like 7-Zip"
    if (int(m[1]), int(m[2])) < SEVENZIP_MIN:
        return f"it is version {int(m[1])}.{int(m[2]):02d}"
    return None


def sevenzip_path(settings) -> str | None:
    """The 7-Zip program to use, if the server has one that is new enough."""
    if settings.sevenzip in ("off", "none", ""):
        return None
    # Debian 12's 7zip package names the program 7zz (its "7z" is p7zip).
    for name in (settings.sevenzip, *(("7zz",) if settings.sevenzip == "7z" else ())):
        found = shutil.which(name)
        if not found:
            continue
        try:
            problem = _sevenzip_problem(found, os.stat(found).st_mtime_ns)
        except OSError:
            continue
        if problem is None:
            return found
        if found not in _sz_warned:
            _sz_warned.add(found)
            log.warning("%s is not used for archives: %s. DirHive needs 7-Zip %d or newer "
                        "(on Debian and Ubuntu, the 7zip package).", found, problem, SEVENZIP_MIN[0])
    return None


def formats(settings) -> list[str]:
    return ["zip", "tar", *(["7z", "rar"] if sevenzip_path(settings) else [])]


# -- running the engines ------------------------------------------------------------------


class _Opened:
    """The volumes of an archive, opened through the adapter, as fds for a child process."""

    def __init__(self, adapter: StorageAdapter, archive: ArchiveSet, settings):
        self.archive = archive
        self.handles = []
        self.workdir: str | None = None
        try:
            for name in archive.volumes:
                self.handles.append(adapter.open_read(join(archive.folder, name)))
            stats = [os.fstat(h.fileno()) for h in self.handles]
            self.key = tuple((st.st_ino, st.st_size, st.st_mtime_ns) for st in stats)
            if archive.engine == "7z":
                self.workdir = str(settings.data_dir / "tmp" / f"archive-{uuid.uuid4().hex}")
                os.makedirs(self.workdir, mode=0o700)
                for name, handle in zip(archive.volumes, self.handles, strict=True):
                    os.symlink(f"/proc/self/fd/{handle.fileno()}", os.path.join(self.workdir, name))
        except BaseException:
            self.close()
            raise

    @property
    def fds(self) -> tuple[int, ...]:
        return tuple(h.fileno() for h in self.handles)

    def rewind(self) -> None:
        for h in self.handles:
            os.lseek(h.fileno(), 0, os.SEEK_SET)

    def close(self) -> None:
        for h in self.handles:
            h.close()
        if self.workdir:
            shutil.rmtree(self.workdir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _python_child(*args: str) -> list[str]:
    return [sys.executable, "-I", "-m", "dirhive.archive_child", *args]


def _sevenzip(settings, *args: str, memory_mb: int = 3072, cpu: int = 600, files: int | None = None) -> list[str]:
    wrap = [sys.executable, "-I", "-m", "dirhive.limits", "--memory", str(memory_mb), "--cpu", str(cpu)]
    if files is not None:
        wrap += ["--allow-files", "--max-file-bytes", str(files)]
    return [*wrap, "--", sevenzip_path(settings), *args]


_ENCRYPTED = re.compile(rb"encrypted|wrong password|enter password", re.I)

# What 7-Zip must find inside, for each format the file name says (the last "Type" before the
# entries; split archives show "Split" first). A tar file named .7z is refused, for example.
_TYPES = {"7z": {"7z"}, "rar": {"rar", "rar5"}, "zip": {"zip"}, "tar": {"tar"}}


def _slt_type(text: str) -> str:
    head = text.partition("\n----------\n")[0]
    types = [line[7:].strip().lower() for line in head.splitlines() if line.startswith("Type = ")]
    return types[-1] if types else ""


def _parse_slt(text: str, wall_clock: bool = False) -> list[dict]:
    """Entries from ``7z l -slt``: blocks of "Key = value" lines after the dashes.
    7-Zip prints times in this computer's zone; with ``wall_clock`` (zip, which keeps the
    maker's local time) they are kept as they are, otherwise made UTC."""
    _, sep, body = text.partition("\n----------\n")
    if not sep:
        return []
    entries = []
    for block in body.split("\n\n"):
        fields = {}
        for line in block.splitlines():
            key, eq, value = line.partition(" = ")
            if eq:
                fields[key.strip()] = value
        if "Path" not in fields:
            continue
        attrs = fields.get("Attributes", "")
        posix = attrs.split(" ")[-1] if " " in attrs else ""
        if fields.get("Folder") == "+" or posix.startswith("d"):
            kind = "dir"
        elif posix.startswith("l") or fields.get("Symbolic Link") or fields.get("Hard Link"):
            kind = "link"  # tar entries say so in their own fields, without attributes
        elif posix[:1] in ("c", "b", "p", "s"):
            kind = "special"
        else:
            kind = "file"
        mtime = None
        if fields.get("Modified"):
            try:
                when = datetime.strptime(fields["Modified"][:19], "%Y-%m-%d %H:%M:%S")
                mtime = (when if wall_clock else when.astimezone(UTC)).isoformat()
            except ValueError:
                pass
        entries.append({"path": fields["Path"], "kind": kind,
                        "size": int(fields.get("Size") or 0) if kind == "file" else 0,
                        "mtime": mtime, "encrypted": fields.get("Encrypted") == "+"})
    return entries


@dataclass
class Listing:
    format: str
    volumes: list[str]
    entries: list[dict]
    truncated: bool
    encrypted: bool  # the whole listing is hidden behind a password
    key: tuple = ()  # the volumes it was read from (inode, size, mtime)

    def out(self) -> dict:
        files = [e for e in self.entries if e["kind"] == "file"]
        return {"format": self.format, "volumes": self.volumes, "encrypted": self.encrypted,
                "truncated": self.truncated, "entries": self.entries, "files": len(files),
                "total_size": sum(e["size"] for e in files),
                "encrypted_entries": sum(1 for e in self.entries if e["encrypted"])}


# Reading archives takes memory and time: only a few at once, like thumbnails.
_slots = threading.BoundedSemaphore(2)


@contextlib.contextmanager
def _slot(path: str):
    if not _slots.acquire(timeout=20):
        raise ArchiveError(path, "the server is busy reading other archives; try again in a moment", "busy", 503)
    try:
        yield
    except limits.LimitExceeded as exc:
        if str(exc) == "output":
            raise ArchiveError(path, "the list of files in this archive is too large to show",
                               "archive_too_large", 413) from exc
        raise ArchiveError(path, "reading the archive took too long or needed too much memory",
                           "archive_unreadable") from exc
    finally:
        _slots.release()


def _list(opened: _Opened, settings) -> Listing:
    with _slot(opened.archive.path):
        listing = _read_list(opened, settings)
    listing.key = opened.key
    return listing


def _read_list(opened: _Opened, settings) -> Listing:
    archive = opened.archive
    if archive.engine == "python":
        result = limits.run(_python_child("list", archive.format, str(opened.fds[0]), str(MAX_ENTRIES)),
                            pass_fds=opened.fds, timeout=180, max_output=64 * 1024 * 1024)
        if result.returncode != 0:
            raise ArchiveError(archive.path, "the archive could not be read: "
                               + result.errors.decode(errors="replace").strip()[-200:], "archive_unreadable")
        entries, truncated = [], False
        for line in result.output.decode("utf-8", errors="replace").splitlines():
            item = json.loads(line)
            if item.get("end"):
                truncated = item["truncated"]
            else:
                entries.append(item)
        return Listing(archive.format, archive.volumes, entries, truncated, False)
    result = limits.run(_sevenzip(settings, "l", "-slt", "-sccUTF-8", "-bd", "--", archive.first),
                        pass_fds=opened.fds, timeout=180, max_output=128 * 1024 * 1024, cwd=opened.workdir)
    text = result.output.decode("utf-8", errors="replace")
    if result.returncode != 0:
        if _ENCRYPTED.search(result.output + result.errors):
            return Listing(archive.format, archive.volumes, [], False, True)
        raise ArchiveError(archive.path, "the archive could not be read", "archive_unreadable")
    found = _slt_type(text)
    if found not in _TYPES[archive.format]:
        raise ArchiveError(archive.path, f"this is not a {archive.format} archive"
                           + (f" (it is {found})" if found else ""), "archive_unreadable")
    entries = _parse_slt(text, wall_clock=archive.format == "zip")
    truncated = len(entries) > MAX_ENTRIES
    return Listing(archive.format, archive.volumes, entries[:MAX_ENTRIES], truncated, False)


# Listings are kept for a few archives, so browsing one does not read it again each time.
_cache: OrderedDict[tuple, Listing] = OrderedDict()
_cache_lock = threading.Lock()
_CACHE_ENTRIES = 300_000  # in all the kept listings


def list_archive(settings, location_id: int, adapter: StorageAdapter, path: str) -> Listing:
    archive = resolve(adapter, path, sevenzip_path(settings))
    with _Opened(adapter, archive, settings) as opened:
        key = (location_id, archive.path, opened.key)
        with _cache_lock:
            if key in _cache:
                _cache.move_to_end(key)
                return _cache[key]
        listing = _list(opened, settings)
    with _cache_lock:
        _cache[key] = listing
        while len(_cache) > 16 or (len(_cache) > 1
                                   and sum(len(x.entries) for x in _cache.values()) > _CACHE_ENTRIES):
            _cache.popitem(last=False)
    return listing


def read_entry(settings, location_id: int, adapter: StorageAdapter, path: str, entry: str,
               max_bytes: int, *, partial: bool = False) -> tuple[bytes, int]:
    """One file inside an archive, for previews, and its size. With ``partial`` a larger
    file gives its first ``max_bytes`` bytes."""
    listing = list_archive(settings, location_id, adapter, path)
    if listing.encrypted:
        raise ArchiveError(path, "this archive is encrypted", "encrypted_archive")
    found = next((e for e in listing.entries if e["path"] == entry), None)
    if found is None:
        raise ArchiveError(path, "there is no such file in the archive", "not_found", 404)
    if found["kind"] != "file":
        raise ArchiveError(path, "this entry is not a file", "not_a_file", 400)
    if found["encrypted"]:
        raise ArchiveError(path, "this file in the archive is encrypted", "encrypted_archive")
    if found["size"] > max_bytes and not partial:
        raise ArchiveError(path, "this file is too large to preview; extract the archive instead",
                           "preview_too_large", 413)
    archive = resolve(adapter, path, sevenzip_path(settings))
    with _Opened(adapter, archive, settings) as opened:
        if archive.engine == "python":
            argv = _python_child("read", archive.format, str(opened.fds[0]), entry,
                                 str(max_bytes), "partial" if partial else "whole")
        else:
            argv = _sevenzip(settings, "e", "-so", "-spd", "-bd", "-sccUTF-8", "--", archive.first, entry)
        if opened.key != listing.key:
            raise ArchiveError(path, "the archive changed while it was being read; try again", "changed", 409)
        with _slot(path):
            result = limits.run(argv, pass_fds=opened.fds, timeout=120, max_output=max_bytes,
                                cwd=opened.workdir, keep_partial=partial)
    if result.returncode != 0:
        raise ArchiveError(path, "the file could not be read from the archive", "archive_unreadable")
    return result.output, found["size"]


# -- extraction ---------------------------------------------------------------------------


def _stem(name: str) -> str:
    lower = name.lower()
    for pattern in (_SPLIT, _RAR_PART, _RAR_OLD, _ZIP_SPAN):
        if m := pattern.match(name):
            name = m["base"]
            lower = name.lower()
            break
    for ext in (*_TAR, ".zip", ".7z", ".rar"):
        if lower.endswith(ext) and len(name) > len(ext):
            return name[: -len(ext)]
    return name


@register(EXTRACT, resumable=True)
def extract(ctx: JobContext, params: dict) -> dict:
    try:
        return _extract(ctx, params)
    except StorageError as exc:
        # Keep the reason as a code too, so the web interface can explain it.
        ctx.checkpoint({"error": {"code": exc.code, "message": exc.message}})
        raise


def _extract(ctx: JobContext, params: dict) -> dict:
    from .tasks import _index_write, free_name, queue_index

    settings = ctx.settings
    with ctx.sessions() as s:
        location = s.get(Location, int(params["location_id"]))
        if location is None:
            raise LookupError("the location no longer exists")
        if not location.enabled:
            raise RuntimeError(f"location {location.name} is turned off")
        adapter = adapter_for(location)
    dest = normalize(params.get("dest") or "")
    into_folder = bool(params.get("into_folder", True))
    if adapter.stat(dest).kind != "dir":
        raise StorageError(dest, "the destination is not a folder", code="not_a_directory", status=400)
    old = ctx.resume.get("staging")
    if old:  # an earlier attempt stopped half-way
        adapter.remove_staging(dest, old)

    listing = list_archive(settings, location.id, adapter, normalize(params["path"]))
    if listing.encrypted or any(e["encrypted"] for e in listing.entries):
        raise ArchiveError(params["path"], "this archive is encrypted; DirHive does not open encrypted archives",
                           "encrypted_archive")
    if listing.truncated:
        raise ArchiveError(params["path"], f"this archive has more than {MAX_ENTRIES} entries",
                           "too_many_entries", 413)
    files = [e for e in listing.entries if e["kind"] == "file"]
    total = sum(e["size"] for e in files)
    biggest = max((e["size"] for e in files), default=0)
    free = adapter.free_space(dest)
    if free is not None and total > free - 64 * 1024 * 1024:
        raise ArchiveError(dest, "there is not enough free space for the extracted files", "not_enough_space", 507)

    archive = resolve(adapter, normalize(params["path"]), sevenzip_path(settings))
    staging, staging_fd = adapter.create_staging(dest)
    ctx.checkpoint({"staging": staging})
    done_bytes = 0
    child_result: dict = {}
    left_out: list[list[str]] = []  # links and special files 7-Zip was told to skip
    try:
        with _Opened(adapter, archive, settings) as opened:
            if opened.key != listing.key:  # the checks above were made on what we extract
                raise ArchiveError(params["path"], "the archive changed while it was being checked; try again",
                                   "changed", 409)
            fds = (*opened.fds, staging_fd)
            timeout = settings.archive_timeout_minutes * 60
            buffer = b""

            def check() -> None:
                ctx.check()

            if archive.engine == "python":
                def on_output(chunk: bytes) -> None:
                    nonlocal buffer, done_bytes, child_result
                    buffer += chunk
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        item = json.loads(line)
                        if item.get("end"):
                            child_result = item
                        else:
                            done_bytes = item["bytes"]
                            ctx.progress(done=done_bytes, total=max(total, done_bytes),
                                         message=f"{item['files']} files")

                result = limits.stream(
                    _python_child("extract", archive.format, str(opened.fds[0]), str(staging_fd), str(biggest)),
                    on_output=on_output, check=check, pass_fds=fds, timeout=timeout)
            else:
                percent = re.compile(rb"(\d{1,3})%")

                def on_output(chunk: bytes) -> None:
                    found = percent.findall(chunk)
                    if found:
                        share = min(int(found[-1]), 100)
                        ctx.progress(done=total * share // 100, total=total, message=f"{share}%")

                # Links and special files are not extracted at all (what is under a link's
                # name goes with it); clean_staging would remove them afterwards anyway.
                skip = sorted({e["path"] for e in listing.entries
                               if e["kind"] in ("link", "special") and "\n" not in e["path"]})
                kinds = {e["path"]: e["kind"] for e in listing.entries}
                left_out = [[p, "symbolic link" if kinds[p] == "link" else "special file"] for p in skip]
                exclude = []
                if skip:
                    listfile = os.path.join(opened.workdir, ".dirhive-exclude")
                    with open(listfile, "w", encoding="utf-8") as f:
                        f.write("\n".join(skip) + "\n")
                    exclude = ["-scsUTF-8", f"-x@{listfile}"]
                result = limits.stream(
                    _sevenzip(settings, "x", "-bd", "-bso0", "-bsp1", "-bse2", "-spd", "-y", *exclude,
                              f"-o/proc/self/fd/{staging_fd}", "--", archive.first,
                              cpu=timeout, files=biggest + 1024 * 1024),
                    on_output=on_output, check=check, pass_fds=fds, timeout=timeout, cwd=opened.workdir)
        os.close(staging_fd)
        staging_fd = -1
        if result.returncode not in (0, 1, 2):
            raise ArchiveError(params["path"], "the archive could not be extracted: "
                               + result.errors.decode(errors="replace").strip()[-300:], "archive_unreadable")
        problems = [line.strip() for line in result.errors.decode(errors="replace").splitlines()
                    if line.strip().startswith("ERROR")][:20]

        stats = adapter.clean_staging(dest, staging)
        if not stats.top:
            raise ArchiveError(params["path"], "nothing could be extracted from the archive"
                               + (": " + problems[0] if problems else ""), "archive_unreadable")
        made = []
        if into_folder:
            name = free_name(adapter, dest, _stem(archive.first), True)
            made.append(adapter.adopt_staging(dest, staging, None, name))
        else:
            for item, is_dir in stats.top:
                name = free_name(adapter, dest, item, is_dir)
                made.append(adapter.adopt_staging(dest, staging, item, name))
            adapter.remove_staging(dest, staging)
    except BaseException:
        if staging_fd >= 0:
            os.close(staging_fd)
        try:
            adapter.remove_staging(dest, staging)
        except StorageError:
            log.exception("could not remove the staging folder %s in %s", staging, dest)
        raise

    for info in made:
        def write(s: Session, info=info) -> None:
            entry = index_ops.record_created(s, location.id, info)
            if entry is not None and info.kind == "dir":
                queue_index(s, location.id, info.path, ctx.created_by)
        _index_write(ctx, write)
        events.emit("file.created", location_id=location.id, path=info.path, kind=info.kind,
                    user_id=ctx.created_by)
    skipped = left_out + [list(x) for x in stats.removed] + (child_result.get("skipped") or [])
    return {
        "target": made[0].path if into_folder else dest,
        "created": [i.path for i in made][:50],
        "files": stats.files, "dirs": stats.dirs, "bytes": stats.bytes,
        "skipped": skipped[:50],
        "skipped_count": len(left_out) + stats.removed_count + int(child_result.get("skipped_count") or 0),
        "errors": problems,
    }
