# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Read zip and tar archives in a limited child process (see limits.py and archives.py).

    python -I -m dirhive.archive_child list    FORMAT FD MAX_ENTRIES
    python -I -m dirhive.archive_child read    FORMAT FD ENTRY MAX_BYTES [partial]
    python -I -m dirhive.archive_child extract FORMAT FD DEST_FD MAX_FILE_BYTES [ONLY_FD] [whole] [workers=N]
    python -I -m dirhive.archive_child rewrite FORMAT FD OUT_FD DROP_FD COMPRESSION MAX_OUT_BYTES
    python -I -m dirhive.archive_child edit    FORMAT FD OUT_FD PLAN_FD COMPRESSION MAX_OUT_BYTES [SRC_FD]

The archive is the open file FD. ``list`` prints one JSON object per entry, then
{"end": true, "truncated": ...}. ``read`` prints one entry's bytes. ``extract`` writes
regular files and folders below the folder DEST_FD (never links or special files, never
outside it), printing {"files": n, "bytes": n} now and then and a final summary; with
ONLY_FD (an open file holding a JSON list of entry paths, as ``list`` prints them) only
those entries. An entry of a zip that cannot be read (damaged, or packed in a way Python
does not know) is left out and named in the summary; with ``whole`` it ends the extraction,
for a caller that must have every file or none. With ``workers=N`` (zip, and tar that is not
compressed) the folders and files are first made in the archive's order, empty, then N
processes forked from this one fill the files at once, each with the archive opened again
(a tar member is read from where its data starts). ``rewrite`` writes a copy of the
archive to the open file OUT_FD without the entries listed in DROP_FD (zip: entries keep
their compression method, names are stored as UTF-8; tar: COMPRESSION is "", gz, bz2 or
xz), printing progress the same way.
``edit`` does the same with a plan (an open file holding JSON): {"drop": [entry paths],
"rename": {entry path: new name}, "add": [[path below SRC_FD, name in the archive, "file" |
"dir"], ...]}. Added files are opened below the folder SRC_FD without following links and
must be regular files. Encrypted entries are reported as such and never opened.
"""

from __future__ import annotations

import contextlib
import errno
import heapq
import json
import lzma
import os
import selectors
import stat
import sys
import tarfile
import time
import zipfile
import zlib
from datetime import datetime, UTC

from dirhive import limits

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_CHUNK = 1024 * 1024
_FILL = os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC  # a file made empty before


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


def _zip_time(date_time: tuple) -> str | None:
    """When a zip entry was changed, as the zip says it, or None when it keeps no date.
    The field is not always a date: many tools write zeros for "none", and the seconds,
    kept halved in five bits, can come to 60 or 62."""
    if date_time[0] < 1980:
        return None
    try:
        return datetime(*date_time[:5], min(date_time[5], 59)).isoformat()
    except ValueError:
        return None


def _members(fmt: str, fd: int):
    """(path, kind, size, mtime, encrypted, opener, where) for every member, in archive
    order; ``where`` is how a worker finds the member's data: its index (zip), or the offset
    of its data in the file (tar; None for a sparse member)."""
    source = os.fdopen(fd, "rb", closefd=False)
    if fmt == "zip":
        archive = zipfile.ZipFile(source)
        for index, info in enumerate(archive.infolist()):
            # Zip keeps the local time of whoever made it, without a zone: shown as it is,
            # and set on extracted files as local time, as unzip does.
            yield (zip_name(info), _zip_kind(info), info.file_size, _zip_time(info.date_time),
                   bool(info.flag_bits & 0x1),
                   lambda info=info: archive.open(info), index)
    else:
        with tarfile.open(fileobj=source, mode="r:*") as archive:
            for member in archive:
                kind = ("file" if member.isreg() else "dir" if member.isdir()
                        else "link" if member.issym() or member.islnk() else "special")
                mtime = datetime.fromtimestamp(member.mtime, UTC).isoformat() if member.mtime else None
                yield (member.name, kind, member.size if kind == "file" else 0, mtime, False,
                       lambda member=member: archive.extractfile(member),
                       None if member.issparse() else member.offset_data)


def cmd_list(fmt: str, fd: int, max_entries: int) -> None:
    out = sys.stdout
    for count, (name, kind, size, mtime, encrypted, _, _where) in enumerate(_members(fmt, fd)):
        if count >= max_entries:
            out.write(json.dumps({"end": True, "truncated": True}) + "\n")
            return
        out.write(json.dumps({"path": name, "kind": kind, "size": size, "mtime": mtime,
                              "encrypted": encrypted}, ensure_ascii=False) + "\n")
    out.write(json.dumps({"end": True, "truncated": False}) + "\n")


def cmd_read(fmt: str, fd: int, entry: str, max_bytes: int, partial: bool) -> int:
    for name, kind, size, _mtime, encrypted, opener, _where in _members(fmt, fd):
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


# Errors that are about the place written to, not about one file of the archive. Going on
# after one would leave files empty or cut short and call the extraction done.
_STOPS = (errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS)

# What reading one entry of a zip raises when that entry is damaged or packed in a way
# Python cannot read (Deflate64, which Windows uses for files over 2 GB): the entries of a
# zip are packed each on its own, so the others are still good. Not so in a tar, which is
# read from its start: there the same errors end the extraction.
_ENTRY_ERRORS = (zipfile.BadZipFile, NotImplementedError, EOFError, zlib.error, lzma.LZMAError, RuntimeError)
_whole = False  # "whole" was asked for: such an entry ends the extraction of a zip as well


def _entry_problem(exc: Exception) -> str:
    if isinstance(exc, NotImplementedError):
        return "packed in a way this server cannot read"
    return f"damaged: {str(exc)[:100] or type(exc).__name__}"


def _drop(name: str, parent: int) -> None:
    """Removes what was written of a file that could not be written whole."""
    with contextlib.suppress(OSError):
        os.unlink(name, dir_fd=parent)


def _write_member(opener, wfd: int, mtime: str | None, count) -> None:
    with opener() as src:
        while chunk := src.read(_CHUNK):
            view = memoryview(chunk)
            while view:
                view = view[os.write(wfd, view):]
            count(len(chunk))
    if mtime:
        stamp = datetime.fromisoformat(mtime).timestamp()
        os.utime(wfd, (stamp, stamp))


def cmd_extract(fmt: str, fd: int, dest: int, max_file: int, only: set[str] | None = None,
                workers: int = 1) -> None:
    out = sys.stdout
    cache: dict[str, int] = {}
    files = dirs = total = 0
    skipped: list[tuple[int, str, str]] = []  # (order in the archive, path, why)
    skipped_count = 0
    last = 0.0
    # Files the workers fill: (order, path, size, mtime, where).
    later: list[tuple[int, str, int, str | None, int]] = []
    parallel = workers > 1 and (fmt == "zip" or (fmt == "tar" and not _compressed(fd)))

    def skip(order: int, name: str, why: str) -> None:
        nonlocal skipped_count
        skipped_count += 1
        if len(skipped) < 50:
            skipped.append((order, name, why))

    def count(n: int) -> None:
        nonlocal total
        total += n

    for order, (name, kind, size, mtime, encrypted, opener, where) in enumerate(_members(fmt, fd)):
        if only is not None and name not in only:
            continue
        path = clean_path(name)
        if path is None:
            skip(order, name, "unsafe path")
            continue
        parts = path.split("/")
        if kind in ("link", "special"):
            skip(order, path, "symbolic link" if kind == "link" else "special file")
            continue
        if encrypted:
            skip(order, path, "encrypted")
            continue
        try:
            if kind == "dir":
                _open_dirs(dest, parts, cache)
                dirs += 1
                continue
            parent = _open_dirs(dest, parts[:-1], cache)
            if size > max_file:
                skip(order, path, "larger than the listed sizes")
                continue
            try:
                wfd = os.open(parts[-1], _NEW, 0o644, dir_fd=parent)
            except FileExistsError:
                skip(order, path, "the archive has this name twice")
                continue
            try:
                if parallel and where is not None:
                    later.append((order, path, size, mtime, where))
                else:
                    _write_member(opener, wfd, mtime, count)
            except OSError:
                _drop(parts[-1], parent)  # never a file that is only part of what it should be
                raise
            except _ENTRY_ERRORS as exc:
                _drop(parts[-1], parent)
                if fmt != "zip" or _whole:
                    raise
                skip(order, path, _entry_problem(exc))
                continue
            finally:
                os.close(wfd)
            files += 1
        except OSError as exc:
            if exc.errno in _STOPS:
                raise
            skip(order, path, exc.strerror or str(exc))
            continue
        now = time.monotonic()
        if now - last > 0.5:
            out.write(json.dumps({"files": files, "bytes": total}) + "\n")
            out.flush()
            last = now
    for cached in cache.values():
        os.close(cached)
    cache.clear()
    if later:
        failed, failed_count, written = _fill(fmt, fd, dest, later, min(workers, len(later)),
                                              files - len(later), out)
        total += written
        files -= failed_count
        skipped_count += failed_count
        skipped = sorted(skipped + failed)[:50]
    out.write(json.dumps({"end": True, "files": files, "dirs": dirs, "bytes": total,
                          "skipped": [[p, why] for _o, p, why in skipped], "skipped_count": skipped_count},
                         ensure_ascii=False) + "\n")


def _compressed(fd: int) -> bool:
    """True when the tar file is gzip, bzip2 or xz (one stream, read only from the start)."""
    head = os.pread(fd, 6, 0)
    return head.startswith((b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00"))


def _fill(fmt: str, fd: int, dest: int, later: list, workers: int, files_before: int, out):
    """Fills the files of ``later`` (made empty) with ``workers`` forked processes, each
    given about the same number of bytes: (the first 50 that failed, as (order, path, why);
    how many failed; bytes written)."""
    shares: list[list] = [[] for _ in range(workers)]
    loads = [(0, i) for i in range(workers)]
    for item in sorted(later, key=lambda t: -t[2]):
        load, i = heapq.heappop(loads)
        shares[i].append(item)
        heapq.heappush(loads, (load + item[2] + 4096, i))
    pids: list[int] = []
    sel = selectors.DefaultSelector()
    out.flush()
    for share in shares:
        read_end, write_end = os.pipe()
        pid = os.fork()
        if pid == 0:  # the worker
            os.close(read_end)
            code = 0
            try:
                _fill_some(fmt, fd, dest, sorted(share), write_end)
            except BaseException as exc:  # reported to the parent, which stops
                with open(write_end, "w", closefd=False) as w:
                    w.write(json.dumps({"fatal": f"{type(exc).__name__}: {exc}",
                                        "errno": exc.errno if isinstance(exc, OSError) else None}) + "\n")
                code = 1
            os._exit(code)
        os.close(write_end)
        pids.append(pid)
        sel.register(read_end, selectors.EVENT_READ, bytearray())
    done_files = files_before
    total = 0
    failed: list = []
    failed_count = 0
    fatal = stopped = None
    last = 0.0
    open_ends = len(pids)
    while open_ends:
        for key, _ in sel.select(timeout=1.0):
            chunk = os.read(key.fd, 65536)
            if not chunk:
                sel.unregister(key.fd)
                os.close(key.fd)
                open_ends -= 1
                continue
            buffer = key.data
            buffer.extend(chunk)
            while b"\n" in buffer:
                line, _, rest = bytes(buffer).partition(b"\n")
                buffer[:] = rest
                item = json.loads(line)
                if "fatal" in item:
                    fatal = fatal or item["fatal"]
                    if item.get("errno") in _STOPS:
                        stopped = stopped or item["errno"]
                elif "failed" in item:
                    failed.extend(tuple(f) for f in item["failed"])
                    failed_count += item["failed_count"]
                else:
                    total += item["bytes"]
                    done_files += item["files"]
        now = time.monotonic()
        if now - last > 0.5:
            out.write(json.dumps({"files": done_files, "bytes": total}) + "\n")
            out.flush()
            last = now
    sel.close()
    for pid in pids:
        os.waitpid(pid, 0)
    if stopped:
        raise OSError(stopped, os.strerror(stopped))
    if fatal:
        raise zipfile.BadZipFile(fatal)
    return sorted(failed)[:50], failed_count, total


def _fill_some(fmt: str, fd: int, dest: int, share: list, write_end: int) -> None:
    src = os.open(f"/proc/self/fd/{fd}", os.O_RDONLY | os.O_CLOEXEC)  # an offset of its own
    with open(write_end, "w", closefd=False) as w:
        _fill_into(fmt, src, dest, share, w)


class _Range:
    """``size`` bytes of the file ``fd`` from ``offset``, read as a file (a tar member)."""

    def __init__(self, fd: int, offset: int, size: int):
        self.fd, self.offset, self.left = fd, offset, size

    def read(self, n: int) -> bytes:
        data = os.pread(self.fd, min(n, self.left), self.offset) if self.left > 0 else b""
        if not data and self.left > 0:
            raise tarfile.ReadError("unexpected end of data")
        self.offset += len(data)
        self.left -= len(data)
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


def _fill_into(fmt: str, src: int, dest: int, share: list, w) -> None:
    cache: dict[str, int] = {}
    failed: list = []
    failed_count = 0
    sent_files = sent_bytes = 0
    last = time.monotonic()
    with os.fdopen(src, "rb") as source, \
            (zipfile.ZipFile(source) if fmt == "zip" else contextlib.nullcontext()) as archive:
        infos = archive.infolist() if fmt == "zip" else []
        for order, path, size, mtime, where in share:
            parts = path.split("/")
            try:
                parent = _open_dirs(dest, parts[:-1], cache)
                wfd = os.open(parts[-1], _FILL, dir_fd=parent)
                try:
                    def count(n: int) -> None:
                        nonlocal sent_bytes
                        sent_bytes += n
                    opener = (lambda i=infos[where]: archive.open(i)) if fmt == "zip" else \
                        (lambda o=where, n=size: _Range(src, o, n))
                    try:
                        _write_member(opener, wfd, mtime, count)
                    except (OSError, *_ENTRY_ERRORS):
                        _drop(parts[-1], parent)
                        raise
                finally:
                    os.close(wfd)
                sent_files += 1
            except (OSError, *_ENTRY_ERRORS) as exc:
                if isinstance(exc, OSError):
                    if exc.errno in _STOPS:
                        raise
                    why = exc.strerror or str(exc)
                elif fmt != "zip" or _whole:
                    raise
                else:
                    why = _entry_problem(exc)
                failed_count += 1
                if len(failed) < 50:
                    failed.append((order, path, why))
            now = time.monotonic()
            if now - last > 0.3:
                w.write(json.dumps({"files": sent_files, "bytes": sent_bytes}) + "\n")
                w.flush()
                sent_files = sent_bytes = 0
                last = now
    w.write(json.dumps({"files": sent_files, "bytes": sent_bytes}) + "\n")
    w.write(json.dumps({"failed": failed, "failed_count": failed_count}) + "\n")
    w.flush()


def _progress(out, files: int, total: int, last: float) -> float:
    now = time.monotonic()
    if now - last > 0.5:
        out.write(json.dumps({"files": files, "bytes": total}) + "\n")
        out.flush()
        return now
    return last


def _rewrite_zip(fd: int, dest, drop: set[str], rename: dict[str, str] | None = None,
                 adds: list | None = None, src_fd: int = -1) -> tuple[int, int, int]:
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
            copy = zipfile.ZipInfo((rename or {}).get(name, name), date_time=info.date_time)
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
        for _rel, name, kind, src, st in _added(adds, src_fd):
            mtime = time.gmtime(st.st_mtime)
            when = (1980, 1, 1, 0, 0, 0) if mtime.tm_year < 1980 else tuple(mtime[:6])
            entry = zipfile.ZipInfo(name + ("/" if kind == "dir" else ""), date_time=when)
            entry.create_system = 3
            entry.external_attr = (stat.S_IMODE(st.st_mode) | (stat.S_IFDIR if kind == "dir" else stat.S_IFREG)) << 16
            if kind == "dir":
                entry.external_attr |= 0x10
                new.writestr(entry, b"")
                continue
            entry.compress_type = zipfile.ZIP_DEFLATED
            with src, new.open(entry, "w", force_zip64=st.st_size >= 2**31) as dst:
                while chunk := src.read(_CHUNK):
                    dst.write(chunk)
                    total += len(chunk)
                    last = _progress(out, kept, total, last)
            kept += 1
    return kept, dropped, total


def _open_source(src_fd: int, rel: str, kind: str):
    """An added file (opened) or folder below ``src_fd``, never through a link; and its stat."""
    parts = [p for p in rel.split("/") if p]
    fd = os.open(".", _DIR, dir_fd=src_fd)
    try:
        for part in parts[:-1] if kind == "file" else parts:
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        if kind == "dir":
            return None, os.fstat(fd)
        file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=fd)
    finally:
        os.close(fd)
    st = os.fstat(file_fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(file_fd)
        raise ValueError(f"{rel} is not a regular file")
    os.set_blocking(file_fd, True)
    return os.fdopen(file_fd, "rb"), st


def _added(adds: list | None, src_fd: int):
    for rel, name, kind in adds or []:
        src, st = _open_source(src_fd, rel, kind)
        yield rel, name, kind, src, st


def _rewrite_tar(fd: int, dest, drop: set[str], compression: str, rename: dict[str, str] | None = None,
                 adds: list | None = None, src_fd: int = -1) -> tuple[int, int, int]:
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
            data = archive.extractfile(member) if member.isreg() else None
            if rename and member.name in rename:
                # A name that is long or not ASCII is also kept in a header of its own, which
                # would be written again as it is and win over the new name.
                member.name = rename[member.name]
                member.pax_headers.pop("path", None)
            if rename and member.islnk() and member.linkname in rename:
                member.linkname = rename[member.linkname]  # a hard link to a file that is renamed
                member.pax_headers.pop("linkpath", None)
            if member.issparse():
                # What is copied is the file whole, holes and all, not its map of holes:
                # written as sparse it would be read back empty, or not at all.
                member.type = tarfile.REGTYPE
                member.sparse = None
                member.pax_headers = {k: v for k, v in member.pax_headers.items() if not k.startswith("GNU.sparse.")}
            if data is not None:
                new.addfile(member, data)
                total += member.size
                last = _progress(out, kept, total, last)
            else:
                new.addfile(member)
            kept += 1
        for _rel, name, kind, src, st in _added(adds, src_fd):
            info = tarfile.TarInfo(name)
            info.mtime = int(st.st_mtime)
            info.mode = stat.S_IMODE(st.st_mode)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                new.addfile(info)
            else:
                info.size = st.st_size
                with src:
                    new.addfile(info, src)
                total += st.st_size
                last = _progress(out, kept, total, last)
            kept += 1
    return kept, dropped, total


def cmd_rewrite(fmt: str, fd: int, out_fd: int, drop: set[str], compression: str,
                rename: dict[str, str] | None = None, adds: list | None = None, src_fd: int = -1) -> None:
    dest = os.fdopen(out_fd, "wb", closefd=False)
    if fmt == "zip":
        kept, dropped, total = _rewrite_zip(fd, dest, drop, rename, adds, src_fd)
    else:
        kept, dropped, total = _rewrite_tar(fd, dest, drop, compression, rename, adds, src_fd)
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
        rest = sys.argv[6:]
        workers = 1
        if rest and rest[-1].startswith("workers="):
            workers = max(1, min(64, int(rest.pop()[len("workers="):])))
        if rest and rest[-1] == "whole":
            global _whole
            _whole = bool(rest.pop())
        only = _read_list(int(rest[0])) if rest else None
        limits.apply(1024, 6 * 3600, allow_files=True, max_file_bytes=max_file + 1024 * 1024)
        cmd_extract(fmt, fd, int(sys.argv[4]), max_file, only, workers)
        return 0
    if command in ("rewrite", "edit"):
        if command == "edit":
            with os.fdopen(int(sys.argv[5]), "rb", closefd=False) as f:
                plan = json.loads(f.read().decode("utf-8"))
            drop, rename, adds = set(plan.get("drop") or []), plan.get("rename") or {}, plan.get("add") or []
            src_fd = int(sys.argv[8]) if len(sys.argv) > 8 else -1
        else:
            drop, rename, adds, src_fd = _read_list(int(sys.argv[5])), None, None, -1
        compression = sys.argv[6]
        if compression not in ("", "gz", "bz2", "xz") or (fmt == "zip" and compression):
            print(f"unknown compression {compression}", file=sys.stderr)
            return 2
        limits.apply(1024, 6 * 3600, allow_files=True, max_file_bytes=int(sys.argv[7]))
        cmd_rewrite(fmt, fd, int(sys.argv[4]), drop, compression, rename, adds, src_fd)
        return 0
    print(f"unknown command {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (zipfile.BadZipFile, tarfile.TarError, EOFError, ValueError, NotImplementedError) as exc:
        print(f"unreadable: {exc}", file=sys.stderr)
        sys.exit(6)
    except OSError as exc:
        if exc.errno not in _STOPS:
            raise
        print(f"stopped: {exc.strerror}", file=sys.stderr)
        sys.exit(limits.NO_ROOM if exc.errno in (errno.ENOSPC, errno.EDQUOT) else 6)
