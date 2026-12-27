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

Encrypted archives are opened with a password given for them (zip, 7z and RAR, read by
7-Zip, which is handed the password on its input, never on its command line); without one
they are reported as encrypted. Archives found inside an archive can be extracted too, a
few levels deep, each into a folder of its own.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, UTC

from sqlalchemy.orm import Session

from . import events, index_ops, jobsecrets, limits
from .archive_rules import Rules, is_mac_junk, pick
from .jobs import JobContext, in_location, register
from .models import Location, TrashItem
from .paths import join, normalize, split
from .storage import adapter_for
from .storage.base import EntryInfo, NotFound, StorageAdapter, StorageError
from .types import utcnow

log = logging.getLogger("dirhive.archives")

EXTRACT = "extract"
MAX_ENTRIES = 100_000
# Folders one extraction makes, with those inside it. An entry makes a folder for every level
# of its path, which the limit on entries does not see: a few kilobytes of archive named
# millions of folders, and those take room and index time like files.
MAX_FOLDERS = 100_000
_FOLDER_BYTES = 4096  # what a folder takes on disk, at least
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


# Every volume is opened before 7-Zip is started, and stays open while it runs. The programs
# that read archives may have 256 files open (limits.py), which was already too few for
# more volumes than this; and a process has about a thousand in all, for everything it does.
MAX_VOLUMES = 200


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
    if len(result.volumes) > MAX_VOLUMES:
        raise ArchiveError(path, f"this archive has {len(result.volumes)} volumes; DirHive opens archives of up to "
                                 f"{MAX_VOLUMES}", "too_many_volumes", 413)
    return result


# 7-Zip 22 and newer refuse links that point out of the folder they extract into, and make
# links only after the files. p7zip, the old fork that is still "7z" on some distributions,
# does neither, so it is not used. That check has had holes (CVE-2025-55188, closed in 25.01),
# so DirHive does not lean on it: 7-Zip is never asked to extract a link (see sevenzip_extract).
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

    def __init__(self, adapter: StorageAdapter | None, archive: ArchiveSet, settings, handles=None):
        self.archive = archive
        self.handles = list(handles or [])
        self.workdir: str | None = None
        try:
            if handles is None:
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


SEVENZIP_MEMORY_MB = 3072


def _sevenzip(settings, *args: str, memory_mb: int = SEVENZIP_MEMORY_MB, cpu: int = 600,
             files: int | None = None) -> list[str]:
    wrap = [sys.executable, "-I", "-m", "dirhive.limits", "--memory", str(memory_mb), "--cpu", str(cpu)]
    if files is not None:
        wrap += ["--allow-files", "--max-file-bytes", str(files)]
    return [*wrap, "--", sevenzip_path(settings), *args]


_ENCRYPTED = re.compile(rb"encrypted|wrong password|enter password", re.I)
_WRONG = re.compile(rb"wrong password", re.I)
# How 7-Zip says the disk it writes to is full (the system's words for errors 28 and 122).
_FULL = re.compile(rb"no space left on device|disk quota exceeded|not enough space on the disk|errno=(?:28|122)\b",
                   re.I)
MAX_PASSWORD = 256


def valid_password(password: str | None) -> str | None:
    """The password as given, or None for none; ValueError for one 7-Zip cannot be given."""
    if password is None or password == "":
        return None
    if len(password) > MAX_PASSWORD or any(c in password for c in "\r\n\0"):
        raise ValueError("a password has at most 256 characters and no line breaks")
    return password


def _password_input(password: str | None) -> bytes | None:
    """What 7-Zip reads when it asks for the password (twice when it makes an archive)."""
    return None if password is None else (password + "\n").encode("utf-8") * 2


_PW_SALT = os.urandom(16)


def _password_key(password: str | None) -> str:
    """Tells listings read with different passwords apart, without keeping the password."""
    return "" if password is None else hashlib.sha256(_PW_SALT + password.encode("utf-8")).hexdigest()


def _wrong_password(path: str) -> ArchiveError:
    return ArchiveError(path, "the password is wrong", "wrong_password")


def _needs_password(path: str) -> ArchiveError:
    return ArchiveError(path, "this archive is encrypted; give its password", "encrypted_archive")


def _for_password(archive: ArchiveSet, settings) -> ArchiveSet:
    """Encrypted zip entries are read by 7-Zip (Python's reader cannot decrypt AES)."""
    if archive.engine == "7z":
        return archive
    if sevenzip_path(settings) is None:
        raise ArchiveError(archive.path, "opening encrypted archives needs 7-Zip, which this server does not have",
                           "unsupported_archive", 400)
    return ArchiveSet(archive.folder, archive.format, "7z", list(archive.volumes))

# What 7-Zip must find inside, for each format the file name says (the last "Type" before the
# entries; split archives show "Split" first). A tar file named .7z is refused, for example.
_TYPES = {"7z": {"7z"}, "rar": {"rar", "rar5"}, "zip": {"zip"}, "tar": {"tar"}}
_NOT_UTF8 = re.compile("[\ud800-\udfff]")  # bytes read with "surrogateescape"


def _slt_type(text: str) -> str:
    head = text.partition("\n----------\n")[0]
    types = [line[7:].strip().lower() for line in head.splitlines() if line.startswith("Type = ")]
    return types[-1] if types else ""


def shown(name: str) -> str:
    """A name 7-Zip printed, as it is shown: the bytes that are not UTF-8 (kept as they
    are when what 7-Zip prints is read, see _read_list) as replacement characters."""
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _parse_slt(text: str, wall_clock: bool = False, blocks: dict[str, int] | None = None,
               raw: dict[str, str] | None = None) -> list[dict]:
    """Entries from ``7z l -slt``: blocks of "Key = value" lines after the dashes.
    7-Zip prints times in this computer's zone; with ``wall_clock`` (zip, which keeps the
    maker's local time) they are kept as they are, otherwise made UTC. ``blocks`` is
    filled with the compressed block of each file: its "Block" in a 7z archive; in a RAR,
    a run of entries each "Solid = +" (read only after the one before) after one that is
    not, all made one block. ``raw`` is filled with the names that are not UTF-8, as 7-Zip
    printed them, each under the path its entry is given (see shown)."""
    _, sep, body = text.partition("\n----------\n")
    if not sep:
        return []
    entries = []
    run = -1  # RAR: the current solid run
    for block in body.split("\n\n"):
        fields = {}
        # 7-Zip ends a line with a line feed and prints one inside a name as "_"; the other
        # characters splitlines() breaks at (a carriage return, a form feed) are printed as
        # they are, and are part of the name.
        for line in block.split("\n"):
            key, eq, value = line.partition(" = ")
            if eq:
                fields[key.strip()] = value
        if "Path" not in fields:
            continue
        if _NOT_UTF8.search(fields["Path"]):
            printed, fields["Path"] = fields["Path"], shown(fields["Path"])
            if raw is not None:
                raw.setdefault(fields["Path"], printed)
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
        if blocks is not None and "Block" not in fields and "Solid" in fields:
            if fields["Solid"].strip() != "+" or run < 0:
                run += 1
            if kind == "file":
                blocks[fields["Path"]] = run
        elif blocks is not None and kind == "file" and fields.get("Block", "").strip().isdigit():
            blocks[fields["Path"]] = int(fields["Block"])
    return entries


@dataclass
class Listing:
    format: str
    volumes: list[str]
    entries: list[dict]
    truncated: bool
    encrypted: bool  # the whole listing is hidden behind a password
    key: tuple = ()  # the volumes it was read from (inode, size, mtime)
    blocks: dict[str, int] = field(default_factory=dict)  # 7z, RAR: file path -> compressed block
    engine: str = "7z"  # what read it: 7-Zip, or "python" (archive_child)
    # 7-Zip: the names that are not UTF-8 (a zip written by Windows in China), as it printed
    # them, by the entry's path. It finds an entry by the name it printed, byte for byte.
    raw: dict[str, str] = field(default_factory=dict)

    def told(self, path: str) -> str:
        """The name to give 7-Zip for the entry ``path``."""
        return self.raw.get(path, path)

    def weight(self) -> int:
        """About how many bytes of memory it takes. An entry is some 700 without its name,
        and a name is as long as whoever made the archive liked."""
        return 700 * len(self.entries) + sum(sys.getsizeof(e["path"]) for e in self.entries)

    def out(self) -> dict:
        files = [e for e in self.entries if e["kind"] == "file"]
        return {"format": self.format, "volumes": self.volumes, "encrypted": self.encrypted,
                "truncated": self.truncated, "entries": self.entries, "files": len(files),
                "total_size": sum(e["size"] for e in files),
                "encrypted_entries": sum(1 for e in self.entries if e["encrypted"])}


# Reading archives takes memory and time: only a few at once, like thumbnails. Whoever
# waits for a turn waits on its thread, for a request one of those that answer every
# request: so only a few wait, with none of the archive's files open yet, and the others
# are told at once to come back.
_slots = threading.BoundedSemaphore(2)
_waiting = threading.BoundedSemaphore(8)


@contextlib.contextmanager
def _slot(path: str):
    if not _slots.acquire(blocking=False):
        busy = ArchiveError(path, "the server is busy reading other archives; try again in a moment", "busy", 503)
        if not _waiting.acquire(blocking=False):
            raise busy
        try:
            got = _slots.acquire(timeout=20)
        finally:
            _waiting.release()
        if not got:
            raise busy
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


def _list(opened: _Opened, settings, password: str | None = None) -> Listing:
    with _slot(opened.archive.path):
        listing = _read_list(opened, settings, password)
    listing.key = opened.key
    return listing


def _read_list(opened: _Opened, settings, password: str | None = None, *, damaged: bool = False) -> Listing:
    """What the archive holds, read by its engine. With ``damaged`` (7-Zip only), an archive
    7-Zip finds errors in is listed as far as it reads it; one with no entry is an error."""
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
        return Listing(archive.format, archive.volumes, entries, truncated, False, engine="python")
    result = limits.run(_sevenzip(settings, "l", "-slt", "-sccUTF-8", "-bd", "--", archive.first),
                        pass_fds=opened.fds, timeout=180, max_output=128 * 1024 * 1024, cwd=opened.workdir,
                        stdin_data=_password_input(password))
    text = result.output.decode("utf-8", errors="surrogateescape")
    # Every entry of a listing has an "Encrypted" line: one that has entries is not hidden.
    partly = damaged and result.returncode in (1, 2) and bool(_parse_slt(text))
    if result.returncode != 0 and not partly:
        if password is not None and _WRONG.search(result.output + result.errors):
            raise _wrong_password(archive.path)
        if _ENCRYPTED.search(result.output + result.errors):
            return Listing(archive.format, archive.volumes, [], False, True)
        raise ArchiveError(archive.path, "the archive could not be read", "archive_unreadable")
    found = _slt_type(text)
    if found not in _TYPES[archive.format]:
        raise ArchiveError(archive.path, f"this is not a {archive.format} archive"
                           + (f" (it is {found})" if found else ""), "archive_unreadable")
    blocks: dict[str, int] = {}
    raw: dict[str, str] = {}
    entries = _parse_slt(text, wall_clock=archive.format == "zip",
                         blocks=blocks if archive.format in ("7z", "rar") else None, raw=raw)
    truncated = len(entries) > MAX_ENTRIES
    return Listing(archive.format, archive.volumes, entries[:MAX_ENTRIES], truncated, False,
                   blocks=blocks if not truncated else {}, raw=raw)


def folders_made(entries: list[dict], limit: int) -> int:
    """How many folders extracting ``entries`` makes, every level of every path counted
    once. Stops counting when there are more than ``limit``."""
    from .archive_rules import clean_path

    seen: set[int] = set()  # of their hashes: the paths can be long
    for entry in entries:
        folder = clean_path(entry["path"]) or ""
        if entry["kind"] != "dir":
            folder = folder.rpartition("/")[0]
        while folder and hash(folder) not in seen:
            seen.add(hash(folder))
            if len(seen) > limit:
                return len(seen)
            folder = folder.rpartition("/")[0]
    return len(seen)


# Listings are kept for a few archives, so browsing one does not read it again each time.
# How many is counted in memory, not in entries: 300,000 entries with names of ordinary
# length come to this much, and so do far fewer with names made long on purpose.
_cache: OrderedDict[tuple, tuple[Listing, int]] = OrderedDict()  # with its weight
_cache_lock = threading.Lock()
_CACHE_BYTES = 256 * 1024 * 1024  # in all the kept listings


def list_archive(settings, location_id: int, adapter: StorageAdapter, path: str,
                 password: str | None = None) -> Listing:
    """What the archive holds. An archive whose names are encrypted too (7z, RAR) is listed
    only with its password (``encrypted`` otherwise; a wrong one raises wrong_password)."""
    archive = resolve(adapter, path, sevenzip_path(settings))

    def kept(key: tuple) -> Listing | None:
        with _cache_lock:
            if key in _cache:
                _cache.move_to_end(key)
                return _cache[key][0]
        return None

    # A listing that is kept is found by what the volumes are now, without opening one.
    volumes = [adapter.stat(join(archive.folder, name)) for name in archive.volumes]
    seen = tuple((v.inode, v.size, v.mtime_ns) for v in volumes)
    listing = kept((location_id, archive.path, seen, ""))
    if listing is not None and listing.encrypted and password is not None:
        listing = kept((location_id, archive.path, seen, _password_key(password)))
    if listing is not None:
        return listing
    with _slot(archive.path), _Opened(adapter, archive, settings) as opened:
        key = (location_id, archive.path, opened.key, "")
        listing = kept(key) or _read_list(opened, settings)
        if listing.encrypted and password is not None:
            listing.key = opened.key
            with _cache_lock:
                _cache[key] = listing, 0  # it says "encrypted", and nothing else
            key = (location_id, archive.path, opened.key, _password_key(password))
            listing = kept(key) or _read_list(opened, settings, password)
        listing.key = opened.key
    weight = listing.weight()
    with _cache_lock:
        if weight <= _CACHE_BYTES:  # one that is larger is read again the next time
            _cache[key] = listing, weight
        while len(_cache) > 16 or sum(w for _listing, w in _cache.values()) > _CACHE_BYTES:
            _cache.popitem(last=False)
    return listing


def check_password(settings, location_id: int, adapter: StorageAdapter, path: str, password: str) -> Listing:
    """The listing, once ``password`` is known to open the archive (wrong_password otherwise).
    The smallest encrypted file is test-read; an archive whose names are encrypted is
    already proven by being listed."""
    listing = list_archive(settings, location_id, adapter, path, password)
    if listing.encrypted:
        raise _wrong_password(path)
    def smallest(entries: list[dict]) -> dict | None:
        return min((e for e in entries if e["encrypted"] and e["kind"] == "file"),
                   key=lambda e: e["size"], default=None)

    if smallest(listing.entries) is None:
        return listing
    archive = _for_password(resolve(adapter, path, sevenzip_path(settings)), settings)
    with _slot(path), _Opened(adapter, archive, settings) as opened:
        # The file is named as 7-Zip lists it: a zip is listed by Python, which reads names
        # that are not UTF-8 in another way.
        seen = listing if listing.engine == "7z" else _read_list(opened, settings, password)
        sample = smallest(seen.entries)
        switches, names, untold = name_args(opened.workdir, "test", [seen.told(sample["path"])] if sample else [])
        if sample is None or untold:
            return listing
        result = limits.run(_sevenzip(settings, "t", "-bd", "-spd", *switches, "--", archive.first, *names),
                            pass_fds=opened.fds, timeout=120, cwd=opened.workdir,
                            stdin_data=_password_input(password))
    if result.returncode != 0:
        if _WRONG.search(result.output + result.errors):
            raise _wrong_password(path)
        raise ArchiveError(path, "the archive could not be read", "archive_unreadable")
    return listing


def read_entry(settings, location_id: int, adapter: StorageAdapter, path: str, entry: str,
               max_bytes: int, *, partial: bool = False, password: str | None = None) -> tuple[bytes, int]:
    """One file inside an archive, for previews, and its size. With ``partial`` a larger
    file gives its first ``max_bytes`` bytes."""
    listing = list_archive(settings, location_id, adapter, path, password)
    if listing.encrypted:
        raise _needs_password(path)
    found = next((e for e in listing.entries if e["path"] == entry), None)
    if found is None:
        raise ArchiveError(path, "there is no such file in the archive", "not_found", 404)
    if found["kind"] != "file":
        raise ArchiveError(path, "this entry is not a file", "not_a_file", 400)
    if found["encrypted"] and password is None:
        raise _needs_password(path)
    if found["size"] > max_bytes and not partial:
        raise ArchiveError(path, "this file is too large to preview; extract the archive instead",
                           "preview_too_large", 413)
    archive = resolve(adapter, path, sevenzip_path(settings))
    if found["encrypted"] or (password is not None and archive.engine == "7z"):
        archive = _for_password(archive, settings)
    else:
        password = None
    with _slot(path), _Opened(adapter, archive, settings) as opened:
        if archive.engine == "python":
            argv = _python_child("read", archive.format, str(opened.fds[0]), entry,
                                 str(max_bytes), "partial" if partial else "whole")
        else:
            argv = _sevenzip(settings, "e", "-so", "-spd", "-bd", "-sccUTF-8", "--", archive.first,
                             listing.told(entry) if listing.engine == "7z" else entry)
        if opened.key != listing.key:
            raise ArchiveError(path, "the archive changed while it was being read; try again", "changed", 409)
        result = limits.run(argv, pass_fds=opened.fds, timeout=120, max_output=max_bytes,
                            cwd=opened.workdir, keep_partial=partial, stdin_data=_password_input(password))
    if result.returncode != 0:
        if password is not None and _WRONG.search(result.errors):
            raise _wrong_password(path)
        raise ArchiveError(path, "the file could not be read from the archive", "archive_unreadable")
    return result.output, found["size"]


# -- extraction ---------------------------------------------------------------------------


# 7-Zip extracts what it is told by name, and it is told the regular files alone: never a
# link or a special file, which it would make (and it has followed links it made itself:
# CVE-2025-55188, before 25.01), and never a folder, whose name brings everything below it,
# links too. A file whose name a link has as well, or with a link below or above its name,
# is left out. So no version of 7-Zip is asked to make a link; the folders are made by DirHive.
#
# Names go into a list file, one a line. 7-Zip changes some lines as it reads them: it cuts
# the spaces around a line, takes a line in quotes without them, and ends a line at a
# carriage return too. Such a name is given after the archive's name on the command line,
# where it is taken as it is; so is a name that is not UTF-8, which 7-Zip finds only by the
# bytes it printed. The list is UTF-16: 7-Zip before 24 refuses a UTF-8 list that has a
# character outside the Basic Multilingual Plane (an emoji).

_ODD_NAME = re.compile(r'[\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff\ud800-\udfff]|\A[\s"]|[\s"]\Z')
_ARG_BYTES = 96 * 1024  # of names given on the command line: every system takes 128 KB of arguments
_UNTOLD = "its name cannot be given to 7-Zip"


def _write_list(workdir: str, name: str, paths: list[str]) -> str:
    """A list file for 7-Zip (one path a line, UTF-16), in the private folder it runs in."""
    path = os.path.join(workdir, f".dirhive-{name}")
    with open(path, "w", encoding="utf-16-le", newline="") as f:
        f.write("\n".join(paths) + "\n")
    return path


def name_args(workdir: str, label: str, take: list[str], leave: list[str] | tuple = ()
              ) -> tuple[list[str], list[str], list[str]]:
    """How 7-Zip is told the names to ``take`` and the names to ``leave``: the switches for
    it, the names to put after the archive's name, and the names of ``take`` it cannot be
    told. With no name to take left, 7-Zip must not be run: told none, it takes every entry."""
    listed: list[str] = []
    after: list[str] = []
    untold: list[str] = []
    room = _ARG_BYTES
    for name in take:
        if not _ODD_NAME.search(name) and name:
            listed.append(name)
            continue
        size = len(name.encode("utf-8", "surrogateescape")) + 9  # with its end and the pointer to it
        if name and "\0" not in name and size <= room:
            after.append(name)
            room -= size
        else:
            untold.append(name)
    switches = [f"-i@{_write_list(workdir, label, listed)}"] if listed else []
    plain = [name for name in leave if name and not _ODD_NAME.search(name)]
    if plain:
        switches.append(f"-x@{_write_list(workdir, label + '-leave', plain)}")
    for name in leave:  # the few a list cannot hold
        size = len(name.encode("utf-8", "surrogateescape")) + 12
        if name and _ODD_NAME.search(name) and "\0" not in name and size <= room:
            switches.append(f"-x!{name}")
            room -= size
    if listed or plain:
        switches.insert(0, "-scsUTF-16LE")
    return switches, after, untold


def sevenzip_extract(settings, opened: _Opened, out_fd: int, take: list[str], leave: list[str], *, cap: int,
                     timeout: int, on_output, check, password: str | None = None, threads: int | None = None,
                     label: str = "take", on_errors=None) -> tuple[limits.Result, list[str]]:
    """Have 7-Zip extract the entries named ``take`` (regular files, as it lists them) into
    the folder ``out_fd``, and nothing else: its result, and the names it could not be told.
    Every extraction by 7-Zip goes through here. ``leave`` (the archive's links and special
    files) is told as well, for what a version may match that should not be."""
    switches, names, untold = name_args(opened.workdir, label, take, leave)
    if len(untold) == len(take):
        return limits.Result(0, b"", b""), untold
    result = limits.stream(
        _sevenzip(settings, "x", "-bd", "-bso0", "-bsp1", "-bse2", "-spd", "-y", "-sccUTF-8",
                  *([f"-mmt={threads}"] if threads else []), *switches, f"-o/proc/self/fd/{out_fd}", "--",
                  opened.archive.first, *names, cpu=timeout, files=cap),
        on_output=on_output, check=check, pass_fds=(*opened.fds, out_fd), timeout=timeout, cwd=opened.workdir,
        stdin_data=_password_input(password), on_errors=on_errors)
    return result, untold


def told_files(entries: list[dict], files: list[dict], raw: dict[str, str] | None = None
               ) -> tuple[list[dict], list[str], list[list[str]]]:
    """Of ``files`` (entries of a listing 7-Zip made), those 7-Zip is told to extract; the
    names of the archive's links and special files; and [path, why] for each of those and
    for each file of ``files`` that is not extracted. With ``raw`` (see Listing), the entries
    and names for 7-Zip have the names as it printed them."""
    raw = raw or {}
    names: set[str] = set()  # of links and special files
    above: set[str] = set()  # every name above one of them
    kinds: dict[str, str] = {}
    for e in entries:
        if e["kind"] in ("link", "special"):
            kinds.setdefault(e["path"], "symbolic link" if e["kind"] == "link" else "special file")
            parts = [p for p in e["path"].split("/") if p not in ("", ".")]
            names.add("/".join(parts))
            above.update("/".join(parts[:i]) for i in range(1, len(parts)))
    left_out = [[path, kinds[path]] for path in sorted(kinds)]
    told: list[dict] = []
    seen: set[str] = set()
    for e in files:
        path = e["path"]
        if path in seen:
            continue  # the archive has the name twice; 7-Zip takes both for the one name
        seen.add(path)
        parts = [p for p in path.split("/") if p not in ("", ".")]
        if not parts or ".." in parts:
            left_out.append([path, "unsafe path"])
        elif "/".join(parts) in names or "/".join(parts) in above:
            left_out.append([path, "the archive has a link of this name or below it"])
        elif names and any("/".join(parts[:i]) in names for i in range(1, len(parts))):
            left_out.append([path, "the archive has a link above it"])  # 7-Zip leaves it with the link
        else:
            told.append({**e, "path": raw[path]} if path in raw else e)
    return told, sorted(raw.get(path, path) for path in kinds), left_out


def _seen_by_sevenzip(opened: _Opened, settings, listing: Listing, files: list[dict], password: str | None
                      ) -> tuple[Listing, list[dict], list[list[str]], dict[str, str]]:
    """The archive as 7-Zip lists it; the entries of that listing for ``files`` (entries of
    ``listing``); [path, why] for those it has none for; and, for the files 7-Zip names in
    another way, the name they are listed with by the name 7-Zip is told. A zip is listed
    by Python, which reads names that are not UTF-8 as Windows in China writes them;
    7-Zip, which extracts the encrypted ones, reads such names its own way, is told them
    as it reads them, and writes the files under them (see _take_names). The two list the
    entries of a zip in the same order."""
    if listing.engine == "7z":
        return listing, files, [], {}
    seen = _read_list(opened, settings, password)
    ours, theirs = listing.entries, seen.entries
    if len(ours) == len(theirs) and all(a["kind"] == b["kind"] and (a["kind"] != "file" or a["size"] == b["size"])
                                        for a, b in zip(ours, theirs, strict=True)):
        place = {id(e): n for n, e in enumerate(ours)}
        if all(id(e) in place for e in files):
            pairs = [(e, theirs[place[id(e)]]) for e in files]
            listed_as: dict[str, str] = {}
            for mine, their in pairs:
                if seen.told(their["path"]) != mine["path"]:
                    listed_as.setdefault(seen.told(their["path"]), mine["path"])
            return seen, [their for _mine, their in pairs], [], listed_as
    named = {e["path"]: e for e in theirs if e["kind"] == "file"}
    return (seen, [named[e["path"]] for e in files if e["path"] in named],
            [[e["path"], "7-Zip reads its name in another way"] for e in files if e["path"] not in named], {})


def _take_names(out_fd: int, listed_as: dict[str, str]) -> None:
    """Gives each file 7-Zip wrote under its own reading of a name (``listed_as``: that name
    -> the name the archive is listed with) the listed name. Left under 7-Zip's, a name
    that is not UTF-8 would be a file no listing shows. One that cannot be moved is removed."""
    emptied: set[str] = set()
    for theirs, ours in listed_as.items():
        src = [p for p in theirs.split("/") if p not in ("", ".")]
        dst = [p for p in ours.split("/") if p not in ("", ".")]
        try:
            src_fd = _open_below(out_fd, "/".join(src[:-1]))
        except (OSError, ValueError):
            continue  # it was not extracted
        try:
            if not stat.S_ISREG(os.stat(src[-1], dir_fd=src_fd, follow_symlinks=False).st_mode):
                continue
            moved = False
            if dst and ".." not in dst:
                with contextlib.suppress(OSError, ValueError):
                    dst_fd = _open_below(out_fd, "/".join(dst[:-1]), make=True)
                    try:
                        # The folder is private and 7-Zip has ended: what is not there stays so.
                        if not os.path.lexists(f"/proc/self/fd/{dst_fd}/{dst[-1]}"):
                            os.rename(src[-1], dst[-1], src_dir_fd=src_fd, dst_dir_fd=dst_fd)
                            moved = True
                    finally:
                        os.close(dst_fd)
            if not moved:
                os.unlink(src[-1], dir_fd=src_fd)
            emptied.update("/".join(src[:i]) for i in range(1, len(src)))
        except (OSError, ValueError):
            continue
        finally:
            os.close(src_fd)
    for folder in sorted(emptied, key=len, reverse=True):  # the folders 7-Zip made for them, if empty now
        parent, _, name = folder.rpartition("/")
        with contextlib.suppress(OSError, ValueError):
            fd = _open_below(out_fd, parent)
            try:
                os.rmdir(name, dir_fd=fd)
            finally:
                os.close(fd)


def _make_folders(out_fd: int, folders: list[dict], raw: dict[str, str] | None = None) -> None:
    """Makes the archive's folders that are not there (7-Zip, told only files, makes just
    the folders they are in), then gives each the date the archive has for it. Never
    through a link, and not for a name that leads out of the folder. With ``raw`` (see
    Listing), under the names 7-Zip writes: the folders its files are in."""
    safe: list[tuple[str, str | None]] = []
    for e in folders:
        parts = [p for p in (raw or {}).get(e["path"], e["path"]).split("/") if p not in ("", ".")]
        if not parts or ".." in parts:
            continue
        try:
            os.close(_open_below(out_fd, "/".join(parts), make=True))
        except OSError:
            continue  # a file has the name, or it is too long
        safe.append(("/".join(parts), e.get("mtime")))
    for path, mtime in safe:  # after all are made: making a folder changes the date of the one it is in
        if not mtime:
            continue
        try:
            fd = _open_below(out_fd, path)
        except OSError:
            continue
        try:
            when = datetime.fromisoformat(mtime).timestamp()
            os.utime(fd, (when, when))
        except (OSError, ValueError, OverflowError):
            pass
        finally:
            os.close(fd)


def _not_out(out_fd: int, names: list[str]) -> list[str]:
    """The names of ``names`` that are no file below the folder ``out_fd``."""
    missing = []
    for name in names:
        try:
            st = os.stat("/".join(p for p in name.split("/") if p not in ("", ".")), dir_fd=out_fd,
                         follow_symlinks=False)
        except (OSError, ValueError):
            missing.append(name)
            continue
        if not stat.S_ISREG(st.st_mode):
            missing.append(name)
    return missing


@contextlib.contextmanager
def _path_list(settings, paths):
    """An open, unnamed file holding ``paths`` as JSON, for a child process; None for None."""
    if paths is None:
        yield None
        return
    folder = settings.data_dir / "tmp"
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder, os.O_TMPFILE | os.O_RDWR, 0o600)
    try:
        os.write(fd, json.dumps(sorted(paths), ensure_ascii=False).encode("utf-8"))
        os.lseek(fd, 0, os.SEEK_SET)
        yield fd
    finally:
        os.close(fd)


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


@register(EXTRACT, resumable=True, access=in_location)
def extract(ctx: JobContext, params: dict) -> dict:
    try:
        return _extract(ctx, params)
    except StorageError as exc:
        # Keep the reason as a code too, so the web interface can explain it.
        ctx.checkpoint({"error": {"code": exc.code, "message": exc.message}})
        raise


def _extract(ctx: JobContext, params: dict) -> dict:
    from .tasks import free_name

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
        adapter.remove_staging(ctx.resume.get("staging_in", dest), old)
    password = job_password(ctx, params)
    depth = int(params.get("nested") or 0)
    if not 0 <= depth <= NESTED_MAX_DEPTH:
        raise ArchiveError(params["path"], f"archives inside can be extracted at most {NESTED_MAX_DEPTH} levels deep",
                           "bad_nested", 400)

    listing = list_archive(settings, location.id, adapter, normalize(params["path"]), password)
    rules = Rules.parse(params.get("extensions"), params.get("patterns"))
    only = rules.select(listing.entries) if rules else None
    if params.get("entries"):  # ticked in the archive browser
        ticked = pick(listing.entries, params["entries"])
        only = ticked if only is None else only & ticked
    chosen = listing.entries if only is None else [e for e in listing.entries if e["path"] in only]
    # What macOS adds to the archives it makes is left out unless asked for.
    junk = ({e["path"] for e in chosen if is_mac_junk(e["path"])}
            if params.get("skip_junk", True) else set())
    junk_files = sum(1 for e in chosen if e["path"] in junk and e["kind"] == "file")
    if junk:
        chosen = [e for e in chosen if e["path"] not in junk]
    if not any(e["kind"] == "file" for e in chosen) and (only is not None or junk_files):
        raise ArchiveError(params["path"], "no file in the archive matches the rules", "no_match")
    # The paths the Python child extracts (folders too, so empty ones stay); None for all.
    wanted = None if only is None and not junk else {e["path"] for e in chosen}
    encrypted = listing.encrypted or any(e["encrypted"] for e in chosen)
    if encrypted and password is None:
        raise _needs_password(params["path"])
    if listing.truncated:
        raise ArchiveError(params["path"], f"this archive has more than {MAX_ENTRIES} entries",
                           "too_many_entries", 413)
    folders = folders_made(chosen, MAX_FOLDERS)
    if folders > MAX_FOLDERS:
        raise ArchiveError(params["path"], f"extracting this archive would make more than {MAX_FOLDERS} folders",
                           "too_many_folders", 413)
    files = [e for e in chosen if e["kind"] == "file"]
    total = sum(e["size"] for e in files)
    biggest = max((e["size"] for e in files), default=0)
    free = adapter.free_space(dest)
    if free is not None and total + folders * _FOLDER_BYTES > free - 64 * 1024 * 1024:
        raise ArchiveError(dest, "there is not enough free space for the extracted files", "not_enough_space", 507)

    archive = resolve(adapter, normalize(params["path"]), sevenzip_path(settings))
    if encrypted:
        archive = _for_password(archive, settings)
    policy = params.get("on_conflict") or "rename"
    if policy not in CONFLICT_POLICIES:
        raise ArchiveError(params["path"], "say what to do with names that are taken", "bad_conflict", 400)
    merged_into = None
    if into_folder and policy != "rename":
        # A folder of that name is there already: the files go into it, by the same policy.
        existing = _stat_or_none(adapter, join(dest, _stem(archive.first)))
        if existing is not None and existing.kind == "dir":
            dest = merged_into = existing.path
            into_folder = False
    staging, staging_fd = adapter.create_staging(dest)
    ctx.checkpoint({"staging": staging, "staging_in": dest})
    nested: dict | None = None
    try:
        with _Opened(adapter, archive, settings) as opened:
            if opened.key != listing.key:  # the checks above were made on what we extract
                raise ArchiveError(params["path"], "the archive changed while it was being checked; try again",
                                   "changed", 409)

            def report(done: int, message: str) -> None:
                ctx.progress(done=done, total=max(total, done), message=message)

            result, child_result, left_out = _run_extraction(
                ctx, opened, listing, staging_fd, only=only is not None, files=files, junk=junk, wanted=wanted,
                biggest=biggest, password=password, report=report)
        problems = _extraction_problems(result, params["path"], password)

        stats = adapter.clean_staging(dest, staging)
        cleaned_away = stats.removed_count
        if not stats.top:
            raise ArchiveError(params["path"], "nothing could be extracted from the archive"
                               + (": " + problems[0] if problems else ""), "archive_unreadable")
        if depth:
            room = None if free is None else free - 64 * 1024 * 1024 - total - folders * _FOLDER_BYTES
            nested = _extract_nested(ctx, staging_fd, depth, password, params.get("skip_junk", True), room,
                                     MAX_FOLDERS - folders)
            stats = adapter.clean_staging(dest, staging)
        os.close(staging_fd)
        staging_fd = -1
        if params.get("flatten"):
            adapter.flatten_staging(dest, staging)
            stats = adapter.clean_staging(dest, staging)
        made = []
        renamed = 0
        kept_existing: list[str] = []  # names that were taken, left alone ("skip")
        replaced: list[tuple[str, str, EntryInfo]] = []  # (path, trash path, what it was)
        if into_folder:
            name = free_name(adapter, dest, _stem(archive.first), True)
            renamed += name != _stem(archive.first)
            made.append(adapter.adopt_staging(dest, staging, None, name))
        else:
            try:
                for item, is_dir in stats.top:
                    want = join(dest, item)
                    there = _stat_or_none(adapter, want)
                    name = item
                    if there is not None:
                        if policy == "skip":
                            kept_existing.append(want)
                            continue
                        if policy == "replace" and is_dir and there.kind == "dir":
                            # A folder is not replaced whole: what it has besides stays, and only
                            # what the archive has under the same name inside goes to the trash.
                            made.append(adapter.merge_staging(dest, staging, item, item, replaced))
                            continue
                        if policy == "replace":
                            replaced.append((want, adapter.move_to_trash(want), there))
                        else:
                            name = free_name(adapter, dest, item, is_dir)
                            renamed += 1
                    try:
                        made.append(adapter.adopt_staging(dest, staging, item, name))
                    except StorageError:
                        if replaced and replaced[-1][0] == want:
                            _, trash_path, _ = replaced.pop()
                            try:
                                adapter.restore_from_trash(trash_path, want)
                            except StorageError:
                                log.exception("could not put %s back from the trash", want)
                        raise
            except BaseException:
                # What is in place stays, so what it replaced must be found in the trash: left
                # out of the trash list, it would be deleted unseen when the trash is emptied.
                try:
                    _record_placed(ctx, location, made, replaced)
                except Exception:
                    log.exception("could not record what %s replaced before it failed", params["path"])
                raise
            adapter.remove_staging(dest, staging)
    except BaseException:
        if staging_fd >= 0:
            os.close(staging_fd)
        try:
            adapter.remove_staging(dest, staging)
        except StorageError:
            log.exception("could not remove the staging folder %s in %s", staging, dest)
        raise

    # The archive itself, when asked: every volume to the trash, now that its files are out.
    # All of them, that is: an archive with something that did not come out stays where it is.
    not_out = (len(left_out) + cleaned_away + int(child_result.get("skipped_count") or 0) + len(problems)
               + int(result.returncode != 0) + int((nested or {}).get("left_out") or 0))
    source_kept = bool(params.get("trash_source") and made and not_out)
    source_trashed: list[tuple[str, str, EntryInfo]] = []
    if params.get("trash_source") and made and not source_kept:
        folder = split(normalize(params["path"]))[0]
        for volume in archive.volumes:
            rel = join(folder, volume)
            there = _stat_or_none(adapter, rel)
            if there is None or there.kind != "file":
                continue  # already replaced by an extracted file of the same name
            try:
                source_trashed.append((rel, adapter.move_to_trash(rel), there))
            except StorageError:
                log.exception("could not move %s to the trash after extracting it", rel)
    _record_placed(ctx, location, made, source_trashed, replaced=replaced)
    skipped = left_out + [list(x) for x in stats.removed] + (child_result.get("skipped") or [])
    return {
        "target": made[0].path if into_folder else dest,
        "merged_into": merged_into,
        "renamed": renamed,
        "kept_existing": kept_existing[:50],
        "kept_existing_count": len(kept_existing),
        "replaced": [rel for rel, _, _ in replaced][:50],
        "replaced_count": len(replaced),
        "trashed": [rel for rel, _, _ in source_trashed],
        "source_kept": source_kept,
        "created": [i.path for i in made][:50],
        "files": stats.files, "dirs": stats.dirs, "bytes": stats.bytes,
        "skipped": skipped[:50],
        "skipped_count": len(left_out) + stats.removed_count + int(child_result.get("skipped_count") or 0),
        "errors": problems,
        "chosen": len(files) if only is not None else None,
        "junk_skipped": junk_files,
        "nested": nested,
    }


def _record_placed(ctx: JobContext, location: Location, made: list[EntryInfo],
                   trashed: list[tuple[str, str, EntryInfo]], *,
                   replaced: list[tuple[str, str, EntryInfo]] | None = None) -> None:
    """Index, trash list and events for what an extraction put in place and what it moved to
    the trash for that. ``replaced``: files whose place a file of the archive has taken."""
    from .tasks import _index_write, queue_index

    record_trashed(ctx, location, replaced or [], replaced=True)
    record_trashed(ctx, location, trashed)
    for info in made:
        def write(s: Session, info=info) -> None:
            entry = index_ops.record_created(s, location.id, info)
            if entry is not None and info.kind == "dir":
                queue_index(s, location.id, info.path, ctx.created_by)
        _index_write(ctx, write)
        events.emit("file.created", location_id=location.id, path=info.path, kind=info.kind,
                    user_id=ctx.created_by)


def job_password(ctx: JobContext, params: dict) -> str | None:
    """The password the job was given (kept apart, see jobsecrets), if any."""
    if not params.get(jobsecrets.PARAM):
        return None
    password = jobsecrets.get(ctx.settings, params[jobsecrets.PARAM])
    if password is None:
        raise ArchiveError(params.get("path", ""), "the password is no longer kept; give it again",
                           "password_needed", 400)
    return password


def _extraction_problems(result: limits.Result, path: str, password: str | None) -> list[str]:
    """The errors 7-Zip reported, once it is clear the extraction did not fail as a whole."""
    if password is not None and result.returncode != 0 and _WRONG.search(result.errors):
        raise _wrong_password(path)
    if result.returncode == limits.NO_ROOM or (result.returncode != 0 and _FULL.search(result.errors)):
        # What was written is cut short or empty; none of it is kept, and the archive stays.
        raise ArchiveError(path, "the disk filled up while the archive was being extracted", "not_enough_space", 507)
    if result.returncode not in (0, 1, 2):
        raise ArchiveError(path, "the archive could not be extracted: "
                           + result.errors.decode(errors="replace").strip()[-300:], "archive_unreadable")
    return [line.strip() for line in result.errors.decode(errors="replace").splitlines()
            if line.strip().startswith("ERROR")][:20]


# zips, plain tars and 7z and RAR archives of several blocks with more than this to extract are
# extracted by several processes
PARALLEL_BYTES = 64 * 1024 * 1024


def _run_extraction(ctx: JobContext, opened: _Opened, listing: Listing, out_fd: int, *, only: bool,
                    files: list[dict], junk: set[str], wanted: set[str] | None, biggest: int,
                    password: str | None, report, whole: bool = False
                    ) -> tuple[limits.Result, dict, list[list[str]]]:
    """Extract into the folder ``out_fd`` with the archive's engine: the program's result,
    the Python child's summary and the links and special files 7-Zip was told to skip.
    ``only``: just ``files`` (rules or ticked entries); ``wanted``: the paths the Python
    child takes (None for all); ``junk`` is left out. With ``whole``, a zip entry the Python
    child cannot read ends the extraction instead of being left out: for a caller that puts
    what was extracted in the archive's place."""
    settings = ctx.settings
    archive = opened.archive
    fds = (*opened.fds, out_fd)
    timeout = settings.archive_timeout_minutes * 60
    total = sum(e["size"] for e in files)
    child_result: dict = {}
    left_out: list[list[str]] = []
    if archive.engine == "python":
        buffer = b""

        def on_output(chunk: bytes) -> None:
            nonlocal buffer, child_result
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                item = json.loads(line)
                if item.get("end"):
                    child_result = item
                else:
                    report(item["bytes"], f"{item['files']} files")

        argv = _python_child("extract", archive.format, str(opened.fds[0]), str(out_fd), str(biggest))
        with _path_list(settings, wanted) as list_fd:
            if list_fd is not None:
                argv.append(str(list_fd))
            if whole:
                argv.append("whole")
            if total > PARALLEL_BYTES and len(files) > 1 and (
                    archive.format == "zip" or (archive.format == "tar" and not tar_compression(archive.first))):
                from .textparallel import workers_for

                count = min(workers_for(settings), len(files))
                if count > 1:
                    argv.append(f"workers={count}")
            result = limits.stream(argv, on_output=on_output, check=ctx.check,
                                   pass_fds=(*fds, *([list_fd] if list_fd is not None else [])), timeout=timeout)
        if result.returncode == 0 and not child_result:
            # It always says how it ended; 1 and 2, which from 7-Zip mean "done, with warnings",
            # are no answer from it either (it stopped on something unforeseen).
            result = limits.Result(3, result.output, result.errors or b"the extraction stopped without a result")
        elif result.returncode in (1, 2):
            result = limits.Result(3, result.output, result.errors)
        return result, child_result, left_out
    percent = re.compile(rb"(\d{1,3})%")

    def on_progress(chunk: bytes) -> None:
        found = percent.findall(chunk)
        if found:
            share = min(int(found[-1]), 100)
            report(total * share // 100, f"{share}%")

    # 7-Zip is told the files to extract, each by its name as 7-Zip lists it, and nothing
    # else (see sevenzip_extract): links and special files are never extracted.
    seen, theirs, unknown, listed_as = _seen_by_sevenzip(opened, settings, listing, files, password)
    told, links, left_out = told_files(seen.entries, theirs, seen.raw)
    left_out += unknown
    names = [e["path"] for e in told]
    shares = _sevenzip_shares(ctx, seen, told, total)
    if shares:
        result = _sevenzip_parallel(ctx, opened, shares, links, out_fd, timeout, biggest, password, report)
    else:
        result, untold = sevenzip_extract(settings, opened, out_fd, names, links, cap=biggest + 1024 * 1024,
                                          timeout=timeout, on_output=on_progress, check=ctx.check, password=password)
        left_out += [[shown(name), _UNTOLD] for name in untold]
        names = [name for name in names if name not in set(untold)] if untold else names
    if result.returncode in (0, 1, 2):
        if listed_as:
            _take_names(out_fd, {name: listed_as[name] for name in names if name in listed_as})
            names = [listed_as.get(name, name) for name in names]
        if not only:  # with rules or ticked entries, a folder comes only with a file below it
            _make_folders(out_fd, [e for e in listing.entries
                                   if e["kind"] == "dir" and not (junk and is_mac_junk(e["path"]))], listing.raw)
        # A file 7-Zip was told and did not write has another name than the one it lists
        # (a line feed in it is listed as "_"), or could not be made.
        left_out += [[shown(name), "7-Zip did not extract it"] for name in _not_out(out_fd, names)]
    return result, child_result, left_out


def _sevenzip_shares(ctx: JobContext, listing: Listing, files: list[dict],
                     total: int) -> list[tuple[list[str], int]] | None:
    """For a 7z or RAR archive whose files are in several compressed blocks, with enough to
    extract: whole blocks shared out among processes, as (paths, bytes) each, the biggest
    first; None to extract it with one 7-Zip. 7-Zip decodes one block at a time (a big 7z
    block with several threads), so blocks packed one file each (a RAR that is not solid)
    use one core."""
    if listing.format not in ("7z", "rar") or total <= PARALLEL_BYTES or len(files) < 2:
        return None
    if any(_ODD_NAME.search(e["path"]) for e in files):
        return None  # names a list file cannot hold: one 7-Zip, given them on its command line
    groups: dict[int, list[dict]] = {}
    for e in files:
        groups.setdefault(listing.blocks.get(e["path"], -1), []).append(e)
    if len([b for b in groups if b >= 0]) < 2:
        return None
    from .textparallel import _available_memory, workers_for

    count = min(workers_for(ctx.settings), len(groups))
    free = _available_memory()
    if free is not None:  # each 7-Zip may take up to its limit (the dictionary, mostly)
        count = min(count, free // (SEVENZIP_MEMORY_MB * 1024 * 1024))
    if count < 2:
        return None
    import heapq

    heap = [(0, n) for n in range(count)]
    paths: list[list[str]] = [[] for _ in range(count)]
    sizes = [0] * count
    for group in sorted(groups.values(), key=lambda g: -sum(e["size"] for e in g)):
        size, n = heapq.heappop(heap)
        paths[n] += [e["path"] for e in group]
        sizes[n] = size + sum(e["size"] for e in group)
        heapq.heappush(heap, (sizes[n], n))
    return sorted(((sorted(p), size) for p, size in zip(paths, sizes, strict=True) if p), key=lambda s: -s[1])


def _sevenzip_parallel(ctx: JobContext, opened: _Opened, shares: list[tuple[list[str], int]], leave: list[str],
                       out_fd: int, timeout: int, biggest: int, password: str | None, report) -> limits.Result:
    """Run one 7-Zip for each share at once, each told its files; one result for all:
    the worst exit code and the errors of each. A cancelled job or a program over its
    limits stops them all."""
    from concurrent.futures import ThreadPoolExecutor

    from .textparallel import workers_for

    threads = max(1, workers_for(ctx.settings) // len(shares))
    percent = re.compile(rb"(\d{1,3})%")
    done = [0] * len(shares)
    lock = threading.Lock()
    stop = threading.Event()

    def check() -> None:
        if stop.is_set():
            raise limits.LimitExceeded("stopped")
        ctx.check()

    def one(n: int) -> limits.Result:
        names, size = shares[n]

        def on_progress(chunk: bytes) -> None:
            found = percent.findall(chunk)
            if found:
                with lock:
                    done[n] = size * min(int(found[-1]), 100) // 100
                    sofar, whole = sum(done), sum(s for _, s in shares)
                report(sofar, f"{sofar * 100 // max(whole, 1)}%")

        try:
            return sevenzip_extract(settings_, opened, out_fd, names, leave, cap=biggest + 1024 * 1024,
                                    timeout=timeout, on_output=on_progress, check=check, password=password,
                                    threads=threads, label=f"take-{n}")[0]
        except BaseException:
            stop.set()
            raise

    settings_ = ctx.settings
    with ThreadPoolExecutor(len(shares)) as pool:
        futures = [pool.submit(one, n) for n in range(len(shares))]
        results, failure = [], None
        for future in futures:
            try:
                results.append(future.result())
            except limits.LimitExceeded as exc:
                if str(exc) != "stopped" and failure is None:
                    failure = exc
            except BaseException as exc:  # a cancelled job, for one
                if failure is None or isinstance(failure, limits.LimitExceeded):
                    failure = exc
    if failure is not None:
        raise failure
    if stop.is_set():
        raise limits.LimitExceeded("time")
    worst = max(results, key=lambda r: (r.returncode not in (0, 1, 2), r.returncode))
    errors = b"".join(r.errors for r in results)[-64 * 1024:]
    return limits.Result(worst.returncode, b"", errors)


# -- archives inside the archive ----------------------------------------------------------
#
# After an extraction, archives among the extracted files can be extracted too: each into a
# new folder next to it named after it ("inner.zip" -> "inner/"), after which the inner
# archive is removed (it is a copy just made). Level by level, at most NESTED_MAX_DEPTH
# levels and MAX_NESTED archives, each within the free space left; split archives inside
# are left as they are. The archive's password is tried on encrypted ones. All of it
# happens in the staging folder, so it is cleaned and checked like the rest.

NESTED_MAX_DEPTH = 3
MAX_NESTED = 500
_FILE_FD = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC


def _single_archive(name: str) -> str | None:
    if any(p.match(name) for p in (_SPLIT, _RAR_PART, _RAR_OLD, _ZIP_SPAN)):
        return None
    return archive_format(name)


def _open_below(root_fd: int, folder: str, make: bool = False) -> int:
    """The folder root/folder, opened; with ``make``, made where it is missing. Never
    through a link."""
    fd = os.open(".", _DIR_FD, dir_fd=root_fd)
    for part in [p for p in folder.split("/") if p]:
        try:
            if make:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o755, dir_fd=fd)
            child = os.open(part, _DIR_FD, dir_fd=fd)
        finally:
            os.close(fd)
        fd = child
    return fd


def _new_folder(dir_fd: int, stem: str) -> str:
    for n in range(1, 1000):
        name = stem if n == 1 else f"{stem} ({n})"
        try:
            os.mkdir(name, 0o755, dir_fd=dir_fd)
            return name
        except FileExistsError:
            continue
    raise ArchiveError(stem, "no free folder name was found", "already_exists", 409)


def _archives_below(root_fd: int, folder: str) -> list[str]:
    found = []
    base = _open_below(root_fd, folder)
    try:
        for dirpath, _dirs, names, _fd in os.fwalk(".", dir_fd=base, follow_symlinks=False):
            sub = "" if dirpath == "." else dirpath[2:]
            found += [join(join(folder, sub), n) for n in names if _single_archive(n)]
    finally:
        os.close(base)
    return sorted(found)


def _extract_nested(ctx: JobContext, root_fd: int, depth: int, password: str | None, skip_junk: bool,
                    room: int | None, folders: int) -> dict:
    """``room``: the bytes the archives inside may take; ``folders``: how many they may make."""
    sevenzip = sevenzip_path(ctx.settings) is not None
    extracted: list[str] = []
    skipped: list[list[str]] = []
    left_out = 0  # entries of the archives inside that did not come out (those archives are gone)
    scan = [""]
    for _level in range(depth):
        made: list[str] = []
        for rel in [r for folder in scan for r in _archives_below(root_fd, folder)]:
            ctx.check()
            if len(extracted) >= MAX_NESTED:
                skipped.append([rel, f"more than {MAX_NESTED} archives inside"])
                continue
            ctx.progress(message=f"inside: {rel}", force=True)
            try:
                folder, size, without, made_folders = _extract_inner(ctx, root_fd, rel, password, skip_junk,
                                                                     room, sevenzip, folders)
            except ArchiveError as exc:
                skipped.append([rel, exc.message])
                continue
            except OSError as exc:
                skipped.append([rel, exc.strerror or str(exc)])
                continue
            extracted.append(rel)
            made.append(folder)
            left_out += without
            folders -= made_folders
            if room is not None:
                room -= size
        scan = made
        if not scan:
            break
    return {"extracted": len(extracted), "archives": extracted[:50], "skipped": skipped[:50],
            "skipped_count": len(skipped), "left_out": left_out}


def _extract_inner(ctx: JobContext, root_fd: int, rel: str, password: str | None, skip_junk: bool,
                   room: int | None, sevenzip: bool, folders: int) -> tuple[str, int, int, int]:
    """Extract the archive at ``rel`` (below the staging folder) into a folder next to it
    and remove it: the new folder's path, the bytes it holds, how many entries of the
    archive did not come out and how many folders it made (at most ``folders``)."""
    settings = ctx.settings
    folder, name = split(rel)
    fmt = _single_archive(name)
    dir_fd = _open_below(root_fd, folder)
    try:
        def opened_as(engine: str) -> _Opened:
            if engine == "7z" and not sevenzip:
                raise ArchiveError(rel, "opening it needs 7-Zip", "unsupported_archive")
            handle = os.fdopen(os.open(name, _FILE_FD, dir_fd=dir_fd), "rb")
            return _Opened(None, ArchiveSet(folder, fmt, engine, [name]), settings, handles=[handle])

        engine = "python" if fmt in ("zip", "tar") else "7z"
        with opened_as(engine) as opened:
            listing = _list(opened, settings)
            if listing.encrypted and password is not None:
                listing = _list(opened, settings, password)
        if listing.encrypted or (password is None and any(e["encrypted"] for e in listing.entries)):
            raise ArchiveError(rel, "it is encrypted", "encrypted_archive")
        if listing.truncated:
            raise ArchiveError(rel, f"it has more than {MAX_ENTRIES} entries", "too_many_entries")
        if any(e["encrypted"] for e in listing.entries):
            engine = "7z"
        junk = {e["path"] for e in listing.entries if is_mac_junk(e["path"])} if skip_junk else set()
        files = [e for e in listing.entries if e["kind"] == "file" and e["path"] not in junk]
        makes = 1 + folders_made([e for e in listing.entries if e["path"] not in junk], folders)
        if makes > folders:
            raise ArchiveError(rel, f"with it, more than {MAX_FOLDERS} folders would be made", "too_many_folders")
        size = sum(e["size"] for e in files) + makes * _FOLDER_BYTES
        if room is not None and size > room:
            raise ArchiveError(rel, "there is not enough free space for it", "not_enough_space")
        target = _new_folder(dir_fd, _stem(name))
        out_fd = os.open(target, _DIR_FD, dir_fd=dir_fd)
        try:
            with opened_as(engine) as opened:
                if opened.key != listing.key:
                    raise ArchiveError(rel, "it changed while it was read", "changed")
                wanted = {e["path"] for e in listing.entries if e["path"] not in junk} if junk else None
                result, child, left = _run_extraction(
                    ctx, opened, listing, out_fd, only=False, files=files, junk=junk, wanted=wanted,
                    biggest=max((e["size"] for e in files), default=0), password=password,
                    report=lambda done, message: ctx.progress(message=f"inside: {rel}"))
            problems = _extraction_problems(result, rel, password)
            without = (len(left) + int(child.get("skipped_count") or 0) + len(problems)
                       + int(result.returncode != 0))
        except BaseException:
            os.close(out_fd)
            out_fd = -1
            shutil.rmtree(target, dir_fd=dir_fd, ignore_errors=True)
            raise
        finally:
            if out_fd >= 0:
                os.close(out_fd)
        os.unlink(name, dir_fd=dir_fd)
        return join(folder, target), size, without, makes
    finally:
        os.close(dir_fd)


# -- removing entries ---------------------------------------------------------------------
#
# params: {"location_id", "path", "extensions": [...], "patterns": [...], "replace": bool,
#          "convert_to": "7z" | "zip"}
#
# The chosen entries are left out of a new archive written into a staging folder next to
# the old one; the original is never written to. zip and tar are copied entry by entry by
# the Python child (zip entries are recompressed with their own method); a 7z archive is
# rewritten by 7-Zip into the new file (its -u-!new form leaves the original alone). RAR
# and archives split into volumes cannot be changed by 7-Zip: the entries that stay are
# extracted and packed again, as 7z (or zip). The new archive is listed and must hold
# exactly the entries that should stay before anything is replaced; then, with "replace",
# the original (every volume) goes to the trash and the new one takes its name.

CLEAN = "archive_clean"
CONVERT_FORMATS = ("7z", "zip")
_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_DIR_FD = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


CONFLICT_POLICIES = ("rename", "skip", "replace")


def _stat_or_none(adapter, path: str) -> EntryInfo | None:
    try:
        return adapter.stat(path)
    except NotFound:
        return None


def record_trashed(ctx: JobContext, location: Location, items: list[tuple[str, str, EntryInfo]], *,
                   replaced: bool = False) -> None:
    """Index, trash list and events for entries a job moved to the trash. ``replaced``: files
    that made way for their new versions (see index_ops.record_removed)."""
    from .tasks import _index_write

    for rel, trash_path, info in items:
        def gone(s: Session, rel=rel, trash_path=trash_path, info=info) -> None:
            now = utcnow()  # also of the share links that lose it: restoring finds them by it
            size, files, _ = index_ops.record_removed(s, location.id, rel, when=now, replaced=replaced)
            kind = "dir" if info.kind == "dir" else "file"
            s.add(TrashItem(location_id=location.id, original_path=rel, trash_path=trash_path, kind=kind,
                            size=size or (info.size if kind == "file" else 0), files=files or 1,
                            deleted_by=ctx.created_by, deleted_at=now))
        _index_write(ctx, gone)
        events.emit("file.removed", location_id=location.id, path=rel, user_id=ctx.created_by, trashed=True)


def record_volumes_trashed(ctx: JobContext, location: Location, folder: str, volumes: list[EntryInfo],
                           trashed: list[tuple[str, str]]) -> None:
    """record_trashed for the volumes of an archive a job replaced."""
    by_path = {join(folder, v.name): v for v in volumes}
    record_trashed(ctx, location, [(rel, trash_path, by_path[rel]) for rel, trash_path in trashed])


def tar_compression(name: str) -> str:
    lower = name.lower()
    if lower.endswith((".tar.gz", ".tgz")):
        return "gz"
    if lower.endswith((".tar.bz2", ".tbz2", ".tbz")):
        return "bz2"
    if lower.endswith((".tar.xz", ".txz")):
        return "xz"
    return ""


def _files_of(entries: list[dict]) -> list[str]:
    from .archive_rules import clean_path
    return sorted(clean_path(e["path"]) for e in entries if e["kind"] == "file")


def content_of(entries: list[dict], links: bool = False) -> list[tuple[str, str, int]]:
    """What an archive holds, to tell whether a rewritten one holds what it should: the
    path and size of every file; with ``links``, the links and special files too. Names
    alone do not tell: a file can come out empty under its right name."""
    from .archive_rules import clean_path
    return sorted((clean_path(e["path"]), e["kind"], e["size"] if e["kind"] == "file" else 0)
                  for e in entries if e["kind"] == "file" or (links and e["kind"] != "dir"))


def _list_new(settings, fmt: str, staging_fd: int, name: str, password: str | None = None) -> list[dict]:
    """The entries of the archive ``name`` just written into the staging folder."""
    path = f"/proc/self/fd/{staging_fd}/{name}"
    if fmt in ("zip", "tar") and password is None:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=staging_fd)
        try:
            result = limits.run(_python_child("list", fmt, str(fd), str(MAX_ENTRIES + 1)), pass_fds=(fd,),
                                timeout=600, max_output=128 * 1024 * 1024)
        finally:
            os.close(fd)
        if result.returncode != 0:
            raise ArchiveError(name, "the new archive could not be read back", "verify_failed")
        return [item for item in map(json.loads, result.output.decode("utf-8", errors="replace").splitlines())
                if not item.get("end")]
    result = limits.run(_sevenzip(settings, "l", "-slt", "-sccUTF-8", "-bd", "--", path), pass_fds=(staging_fd,),
                        timeout=600, max_output=128 * 1024 * 1024, stdin_data=_password_input(password))
    if result.returncode != 0:
        raise ArchiveError(name, "the new archive could not be read back", "verify_failed")
    return _parse_slt(result.output.decode("utf-8", errors="replace"), wall_clock=fmt == "zip")


def archive_key(location_id: int, path: str) -> str:
    """The concurrency key of the jobs that make an archive anew: one at a time for each
    archive, each working on what the one before it left."""
    digest = hashlib.sha256(path.encode("utf-8", "surrogatepass")).hexdigest()[:40]
    return f"archive:{location_id}:{digest}"


def check_opened(opened: _Opened, listing: Listing | None, volumes: list[EntryInfo], path: str) -> None:
    """The opened archive is the one that was listed and looked at: it is what the job reads
    and, when the job replaces it, what goes to the trash."""
    seen = tuple((v.inode, v.size, v.mtime_ns) for v in volumes)
    if opened.key != seen or (listing is not None and opened.key != listing.key):
        raise ArchiveError(path, "the archive changed while it was being checked; try again", "changed", 409)


def trash_volumes(adapter: StorageAdapter, archive: ArchiveSet, volumes: list[EntryInfo],
                  trashed: list[tuple[str, str]]) -> None:
    """Move every volume of an archive that was made anew to the trash (listed in
    ``trashed``): the files the new one was made from, and no others. When one of them is
    another file by now (a second job or an upload was faster), all go back and the job
    fails, rather than undo what the other one did."""
    try:
        for name, was in zip(archive.volumes, volumes, strict=True):
            rel = join(archive.folder, name)
            trashed.append((rel, adapter.move_to_trash(rel, expect=was)))
    except StorageError as exc:
        put_back(adapter, trashed)
        if exc.code != "changed":
            raise
        raise ArchiveError(join(archive.folder, archive.first),
                           "the archive was changed while the new one was being made; nothing was changed, try again",
                           "changed", 409) from exc


def put_back(adapter: StorageAdapter, trashed: list[tuple[str, str]]) -> None:
    """Take what a job moved to the trash out of it again. What cannot go back stays in
    ``trashed``, for the trash list."""
    left = []
    for rel, trash_path in reversed(trashed):
        try:
            adapter.restore_from_trash(trash_path, rel)
        except StorageError:
            log.exception("could not put %s back from the trash", rel)
            left.append((rel, trash_path))
    trashed[:] = left[::-1]


def put_in_place(adapter: StorageAdapter, archive: ArchiveSet, volumes: list[EntryInfo], staging: str,
                 new_name: str, convert: bool, replace: bool, trashed: list[tuple[str, str]]) -> EntryInfo:
    """Give the checked new archive in the staging folder its name: with ``replace`` every
    volume of the old one (``volumes``: what they were when the job read them) goes to the
    trash first (listed in ``trashed``) and comes back if that fails; otherwise, or when
    converted, a free name next to it."""
    folder = archive.folder
    if replace:
        trash_volumes(adapter, archive, volumes, trashed)
        final = archive.first if not convert else _free_archive_name(adapter, folder, new_name)
    else:
        final = _free_archive_name(adapter, folder, new_name)
    try:
        info = adapter.adopt_staging(folder, staging, new_name, final)
    except StorageError:
        put_back(adapter, trashed)
        raise
    adapter.remove_staging(folder, staging)
    return info


def _free_archive_name(adapter: StorageAdapter, folder: str, name: str) -> str:
    """``name`` if it is free, else "name (2).tar.gz" and so on (not "name.tar (2).gz")."""
    from .tasks import free_name

    stem = _stem(name)
    if stem == name or len(stem) == len(name):
        return free_name(adapter, folder, name, False)
    ext = name[len(stem):]
    for n in range(1, 10000):
        candidate = name if n == 1 else f"{stem} ({n}){ext}"
        try:
            adapter.stat(join(folder, candidate))
        except StorageError as exc:
            if exc.code == "not_found":
                return candidate
            raise
    raise StorageError(join(folder, name), "no free name was found", code="already_exists", status=409)


@register(CLEAN, access=in_location)
def clean(ctx: JobContext, params: dict) -> dict:
    try:
        return _clean(ctx, params)
    except StorageError as exc:
        ctx.checkpoint({"error": {"code": exc.code, "message": exc.message}})
        raise


def _clean(ctx: JobContext, params: dict) -> dict:
    from .tasks import _index_write

    settings = ctx.settings
    with ctx.sessions() as s:
        location = s.get(Location, int(params["location_id"]))
        if location is None:
            raise LookupError("the location no longer exists")
        if not location.enabled:
            raise RuntimeError(f"location {location.name} is turned off")
        adapter = adapter_for(location)
    path = normalize(params["path"])
    rules = Rules.parse(params.get("extensions"), params.get("patterns"))
    ticked = params.get("entries") or []
    if not rules and not ticked:
        raise ArchiveError(path, "say which files to remove from the archive", "no_rules", 400)
    replace = bool(params.get("replace", True))
    convert_to = params.get("convert_to") or "7z"
    if convert_to not in CONVERT_FORMATS:
        raise ArchiveError(path, "an archive can only be converted to 7z or zip", "bad_format", 400)

    listing = list_archive(settings, location.id, adapter, path)
    if listing.encrypted or any(e["encrypted"] for e in listing.entries):
        raise ArchiveError(path, "encrypted archives cannot be changed", "encrypted_readonly")
    if listing.truncated:
        raise ArchiveError(path, f"this archive has more than {MAX_ENTRIES} entries", "too_many_entries", 413)
    drop = (rules.select(listing.entries) if rules else set()) | (pick(listing.entries, ticked) if ticked else set())
    removed = [e for e in listing.entries if e["path"] in drop]
    if not removed:
        raise ArchiveError(path, "no entry in the archive matches the rules", "no_match")
    kept = [e for e in listing.entries if e["path"] not in drop]
    if not any(e["kind"] == "file" for e in kept):
        raise ArchiveError(path, "nothing would be left in the archive; move it to the trash instead",
                           "nothing_left")
    if any("\n" in p for p in drop):
        raise ArchiveError(path, "an entry to remove has a line break in its name", "unsafe_name")

    archive = resolve(adapter, path, sevenzip_path(settings))
    folder = archive.folder
    # 7-Zip cannot change RAR or split archives (even one with a single ".001" volume).
    convert = archive.engine == "7z" and (archive.format == "rar" or len(archive.volumes) > 1
                                          or _SPLIT.match(archive.first) is not None)
    fmt = convert_to if convert else archive.format
    volumes = [adapter.stat(join(folder, v)) for v in archive.volumes]
    old_size = sum(v.size for v in volumes)
    kept_bytes = sum(e["size"] for e in kept if e["kind"] == "file")
    needed = old_size + (kept_bytes if convert else 0) + 64 * 1024 * 1024
    free = adapter.free_space(folder)
    if free is not None and needed > free:
        raise ArchiveError(folder, "there is not enough free space to write the new archive", "not_enough_space", 507)

    new_name = f"{_stem(archive.first)}.{fmt}" if convert else archive.first
    timeout = settings.archive_timeout_minutes * 60
    max_out = 2 * (old_size + kept_bytes) + 64 * 1024 * 1024
    staging, staging_fd = adapter.create_staging(folder)
    ctx.checkpoint({"staging": staging})
    percent = re.compile(rb"(\d{1,3})%")

    def check() -> None:
        ctx.check()

    def seven_progress(start: int, share: int):
        def on_output(chunk: bytes) -> None:
            found = percent.findall(chunk)
            if found:
                done = start + share * min(int(found[-1]), 100) // 100
                ctx.progress(done=done, total=100, message=f"{done}%")
        return on_output

    trashed: list[tuple[str, str]] = []
    try:
        with _Opened(adapter, archive, settings) as opened:
            check_opened(opened, listing, volumes, path)
            fds = (*opened.fds, staging_fd)
            if archive.engine == "python":
                out_fd = os.open(new_name, _NEW_FILE, 0o644, dir_fd=staging_fd)
                buffer = b""
                summary: dict = {}

                def on_output(chunk: bytes) -> None:
                    nonlocal buffer, summary
                    buffer += chunk
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        item = json.loads(line)
                        if item.get("end"):
                            summary = item
                        else:
                            ctx.progress(done=item["bytes"], total=max(kept_bytes, item["bytes"]),
                                         message=f"{item['files']} files")

                try:
                    with _path_list(settings, drop) as list_fd:
                        result = limits.stream(
                            _python_child("rewrite", archive.format, str(opened.fds[0]), str(out_fd), str(list_fd),
                                          tar_compression(archive.first) if archive.format == "tar" else "",
                                          str(max_out)),
                            on_output=on_output, check=check, pass_fds=(*opened.fds, out_fd, list_fd),
                            timeout=timeout)
                finally:
                    os.close(out_fd)
                if result.returncode != 0 or not summary:
                    raise ArchiveError(path, "the archive could not be rewritten: "
                                       + result.errors.decode(errors="replace").strip()[-300:], "archive_unreadable")
            elif not convert:
                switches, names, untold = name_args(opened.workdir, "remove", sorted(listing.told(p) for p in drop))
                if untold:  # told no name at all, 7-Zip would remove every entry
                    raise ArchiveError(path, "an entry to remove has a name 7-Zip cannot be given: "
                                       + repr(shown(untold[0])), "unsafe_name")
                result = limits.stream(
                    _sevenzip(settings, "d", "-bd", "-bso0", "-bsp1", "-bse2", "-spd", *switches,
                              "-u-", f"-uq0!/proc/self/fd/{staging_fd}/{new_name}", "--", archive.first, *names,
                              cpu=timeout, files=max_out),
                    on_output=seven_progress(0, 100), check=check, pass_fds=fds, timeout=timeout,
                    cwd=opened.workdir)
                if result.returncode not in (0, 1):
                    raise ArchiveError(path, "7-Zip could not rewrite the archive: "
                                       + result.errors.decode(errors="replace").strip()[-300:], "archive_unreadable")
            else:
                # Extract what stays into staging/c, then pack that folder into the new archive.
                os.mkdir("c", 0o700, dir_fd=staging_fd)
                content_fd = os.open("c", _DIR_FD, dir_fd=staging_fd)
                try:
                    told, links, _left = told_files(listing.entries, [e for e in kept if e["kind"] == "file"],
                                                    listing.raw)
                    biggest = max((e["size"] for e in kept if e["kind"] == "file"), default=0)
                    result, _untold = sevenzip_extract(
                        settings, opened, content_fd, [e["path"] for e in told], links, cap=biggest + 1024 * 1024,
                        timeout=timeout, on_output=seven_progress(0, 50), check=check)
                    if result.returncode not in (0, 1):
                        raise ArchiveError(path, "the archive could not be extracted: "
                                           + result.errors.decode(errors="replace").strip()[-300:],
                                           "archive_unreadable")
                    _make_folders(content_fd, [e for e in kept if e["kind"] == "dir"], listing.raw)  # empty ones too
                    adapter.clean_staging(folder, staging)
                    kind = ["-tzip", "-mcu=on"] if fmt == "zip" else ["-t7z"]
                    result = limits.stream(
                        _sevenzip(settings, "a", "-bd", "-bso0", "-bsp1", "-bse2", *kind, "-mx=5", "--",
                                  f"/proc/self/fd/{staging_fd}/{new_name}", "*", cpu=timeout, files=max_out),
                        on_output=seven_progress(50, 50), check=check, pass_fds=(staging_fd, content_fd),
                        timeout=timeout, cwd=f"/proc/self/fd/{content_fd}")
                    if result.returncode not in (0, 1):
                        raise ArchiveError(path, "the new archive could not be made: "
                                           + result.errors.decode(errors="replace").strip()[-300:],
                                           "archive_unreadable")
                finally:
                    os.close(content_fd)
                shutil.rmtree("c", dir_fd=staging_fd)

        # The new archive must hold exactly the files that stay.
        made = os.stat(new_name, dir_fd=staging_fd, follow_symlinks=False)
        if not stat.S_ISREG(made.st_mode):
            raise ArchiveError(path, "the new archive was not written", "verify_failed")
        # The same files with the same sizes; and the links, which only a conversion drops.
        if content_of(_list_new(settings, fmt, staging_fd, new_name), not convert) != content_of(kept, not convert):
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
            log.exception("could not remove the staging folder %s in %s", staging, folder)
        record_volumes_trashed(ctx, location, folder, volumes, trashed)  # what could not go back
        raise

    record_volumes_trashed(ctx, location, folder, volumes, trashed)
    _index_write(ctx, lambda s: index_ops.record_created(s, location.id, info))
    events.emit("file.created", location_id=location.id, path=info.path, kind="file", user_id=ctx.created_by)
    removed_files = [e for e in removed if e["kind"] == "file"]
    return {
        "path": info.path, "format": fmt, "converted": convert, "replaced": replace,
        "removed": len(removed_files), "removed_bytes": sum(e["size"] for e in removed_files),
        "removed_paths": sorted(e["path"] for e in removed)[:50],
        "kept": sum(1 for e in kept if e["kind"] == "file"),
        "old_size": old_size, "new_size": info.size,
        "trashed": [rel for rel, _ in trashed],
    }
