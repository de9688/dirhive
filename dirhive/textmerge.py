# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Merging text files into one, removing repeated lines (a job).

params: {"location_id", "paths": [...], "dest": folder, "name": file name,
         "recursive": bool, "extensions": ["txt", ...] (for folders; "*" for every file),
         "dedupe": bool, "ignore_case": bool, "trim": bool, "drop_empty": bool,
         "headers": bool, "newline": "lf" | "crlf"}

Files are read in the order given (a folder's files sorted by path), each decoded on its
own (UTF-8, UTF-16 with a byte order mark, otherwise GB18030), and written as UTF-8 into a
new file: nothing is ever replaced, a taken name gets a number. Lines keep their order and
the first copy of a repeated line is the one kept. With ``headers`` each file starts with
a "==> path <==" line, which is never removed as a repeat.

Small inputs are deduplicated in memory. Larger ones are spread over bucket files by a hash
of each line, each bucket is deduplicated on its own, and the buckets are merged back in
the original order, so memory stays bounded whatever the size.
"""

from __future__ import annotations

import codecs
import contextlib
import hashlib
import heapq
import io
import logging
import os
import shutil
import struct
import uuid
from dataclasses import dataclass, field

from . import events, index_ops
from .jobs import JobContext, register
from .models import Location
from .paths import join, normalize, split
from .storage import adapter_for
from .storage.base import StorageAdapter, StorageError

log = logging.getLogger("dirhive.textmerge")

TEXT_MERGE = "text_merge"
MAX_FILES = 100_000
MEMORY_LIMIT = 64 * 1024 * 1024  # bytes of input deduplicated in memory; more goes through buckets
BUCKET_BYTES = 32 * 1024 * 1024  # input bytes per bucket, roughly
MAX_BUCKETS = 256
_SAMPLE = 64 * 1024
_RECORD = struct.Struct("<QBI")  # sequence number, 1 for a header line, length of the UTF-8 bytes


class TextError(StorageError):
    def __init__(self, path: str, message: str, code: str, status: int = 422):
        super().__init__(path, message, code=code, status=status)


def detect_encoding(sample: bytes) -> str | None:
    """The encoding of a file starting with ``sample``, or None when it looks binary."""
    if sample.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    if b"\0" in sample:
        return None
    try:
        codecs.getincrementaldecoder("utf-8")("strict").decode(sample, final=False)
        return "utf-8"
    except UnicodeDecodeError:
        return "gb18030"


@dataclass
class Stats:
    files: int = 0
    bytes_in: int = 0
    lines_in: int = 0
    lines_out: int = 0
    duplicates: int = 0
    empty: int = 0
    skipped: list[list[str]] = field(default_factory=list)
    skipped_count: int = 0
    encodings: dict[str, int] = field(default_factory=dict)

    def skip(self, path: str, why: str) -> None:
        self.skipped_count += 1
        if len(self.skipped) < 50:
            self.skipped.append([path, why])


def _wanted(name: str, extensions: list[str]) -> bool:
    if "*" in extensions:
        return True
    lower = name.casefold()
    return any(lower.endswith("." + e) for e in extensions)


def gather(adapter: StorageAdapter, paths: list[str], extensions: list[str], recursive: bool,
           skipped: list[tuple[str, str]]) -> list[tuple[str, int]]:
    """(path, size) of every file to read, in order, each once."""
    out: list[tuple[str, int]] = []
    seen: set[str] = set()

    def add(path: str, size: int) -> None:
        if path not in seen:
            seen.add(path)
            out.append((path, size))
            if len(out) > MAX_FILES:
                raise TextError(path, f"more than {MAX_FILES} files were chosen", "too_many_files", 413)

    for raw in paths:
        path = normalize(raw)
        info = adapter.stat(path)
        if info.kind == "file":
            add(info.path, info.size)
        elif info.kind == "dir":
            below = adapter.walk(path, skipped=skipped) if recursive else adapter.list_dir(path)
            found = sorted((i for i in below if i.kind == "file" and _wanted(i.name, extensions)),
                           key=lambda i: i.path)
            for item in found:
                add(item.path, item.size)
        else:
            skipped.append((path, "not a file or folder"))
    return out


class _Counting(io.RawIOBase):
    """Counts the bytes read from a file, for progress."""

    def __init__(self, handle, on_bytes):
        self.handle = handle
        self.on_bytes = on_bytes

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        n = self.handle.readinto(b)
        if n:
            self.on_bytes(n)
        return n

    def close(self) -> None:
        self.handle.close()
        super().close()


def _lines(adapter: StorageAdapter, files: list[tuple[str, int]], stats: Stats, *, headers: bool,
           on_bytes, check):
    """(is_header, line) for every line of every file, without its line ending."""
    for path, _size in files:
        try:
            handle = adapter.open_read(path)
        except StorageError as exc:
            stats.skip(path, exc.code or "unreadable")
            continue
        try:
            sample = handle.read(_SAMPLE)
            encoding = detect_encoding(sample)
            if encoding is None:
                stats.skip(path, "binary")
                continue
            handle.seek(0)
            stats.files += 1
            stats.encodings[encoding] = stats.encodings.get(encoding, 0) + 1
            if headers:
                yield True, f"==> {path} <=="
            reader = io.TextIOWrapper(io.BufferedReader(_Counting(handle, on_bytes), 1024 * 1024),
                                      encoding=encoding, errors="replace", newline=None)
            for count, line in enumerate(reader):
                if count % 50_000 == 0:
                    check()
                yield False, line[:-1] if line.endswith("\n") else line
        finally:
            handle.close()


def _key(line: str, ignore_case: bool) -> bytes:
    text = line.casefold() if ignore_case else line
    return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).digest()


def _kept_lines(source, stats: Stats, params: dict, total_bytes: int, workdir):
    """The lines to write, after trimming, dropping empty lines and removing repeats."""
    trim, drop_empty = bool(params.get("trim")), bool(params.get("drop_empty"))
    dedupe, ignore_case = bool(params.get("dedupe", True)), bool(params.get("ignore_case"))

    def cleaned():
        for header, line in source:
            if header:
                yield True, line
                continue
            stats.lines_in += 1
            if trim:
                line = line.strip()
            if drop_empty and not line.strip():
                stats.empty += 1
                continue
            yield False, line

    if not dedupe:
        yield from (line for _, line in cleaned())
        return
    if total_bytes <= MEMORY_LIMIT:
        seen: set[bytes] = set()
        for header, line in cleaned():
            if not header:
                key = _key(line, ignore_case)
                if key in seen:
                    stats.duplicates += 1
                    continue
                seen.add(key)
            yield line
        return
    yield from _bucketed(cleaned(), stats, ignore_case, total_bytes, workdir)


def _bucketed(lines, stats: Stats, ignore_case: bool, total_bytes: int, workdir):
    count = min(MAX_BUCKETS, max(2, -(-total_bytes // BUCKET_BYTES)))
    os.makedirs(workdir, mode=0o700)
    with contextlib.ExitStack() as stack:
        buckets = [stack.enter_context(open(os.path.join(workdir, f"in-{i}"), "wb", buffering=1024 * 1024))
                   for i in range(count)]
        for seq, (header, line) in enumerate(lines):
            data = line.encode("utf-8", "surrogatepass")
            key = _key(line, ignore_case)
            target = 0 if header else int.from_bytes(key[:4], "little") % count
            buckets[target].write(_RECORD.pack(seq, 1 if header else 0, len(data)) + data)
    # Each bucket holds its lines in their order, so the first of each key is the one to keep.
    for i in range(count):
        seen: set[bytes] = set()
        with open(os.path.join(workdir, f"in-{i}"), "rb", buffering=1024 * 1024) as src, \
                open(os.path.join(workdir, f"out-{i}"), "wb", buffering=1024 * 1024) as dst:
            for seq, header, data in _records(src):
                if not header:
                    key = _key(data.decode("utf-8", "surrogatepass"), ignore_case)
                    if key in seen:
                        stats.duplicates += 1
                        continue
                    seen.add(key)
                dst.write(_RECORD.pack(seq, header, len(data)) + data)
        os.unlink(os.path.join(workdir, f"in-{i}"))
    with contextlib.ExitStack() as stack:
        outs = [stack.enter_context(open(os.path.join(workdir, f"out-{i}"), "rb", buffering=256 * 1024))
                for i in range(count)]
        for _seq, _header, data in heapq.merge(*(_records(f) for f in outs), key=lambda r: r[0]):
            yield data.decode("utf-8", "surrogatepass")


def _records(f):
    size = _RECORD.size
    while head := f.read(size):
        seq, header, length = _RECORD.unpack(head)
        yield seq, header, f.read(length)


@register(TEXT_MERGE)
def merge(ctx: JobContext, params: dict) -> dict:
    try:
        return _merge(ctx, params)
    except StorageError as exc:
        ctx.checkpoint({"error": {"code": exc.code, "message": exc.message}})
        raise


def _merge(ctx: JobContext, params: dict) -> dict:
    from .tasks import _index_write, free_name

    with ctx.sessions() as s:
        location = s.get(Location, int(params["location_id"]))
        if location is None:
            raise LookupError("the location no longer exists")
        if not location.enabled:
            raise RuntimeError(f"location {location.name} is turned off")
        adapter = adapter_for(location)
    dest = normalize(params.get("dest") or "")
    if adapter.stat(dest).kind != "dir":
        raise StorageError(dest, "the destination is not a folder", code="not_a_directory", status=400)
    extensions = [e.strip().lstrip("*").lstrip(".").casefold() or "*" for e in params.get("extensions") or ["txt"]]
    walk_skipped: list[tuple[str, str]] = []
    files = gather(adapter, params.get("paths") or [], extensions, bool(params.get("recursive", True)),
                   walk_skipped)
    if not files:
        raise TextError(dest, "no text file was found in what was chosen", "no_text_files")
    total = sum(size for _, size in files)
    free = adapter.free_space(dest)
    if free is not None and total > free - 64 * 1024 * 1024:
        raise TextError(dest, "there is not enough free space for the merged file", "not_enough_space", 507)
    workdir = str(ctx.settings.data_dir / "tmp" / f"merge-{uuid.uuid4().hex}")
    if total > MEMORY_LIMIT and params.get("dedupe", True):
        tmp_free = shutil.disk_usage(ctx.settings.data_dir).free
        if 2 * total > tmp_free - 64 * 1024 * 1024:
            raise TextError(dest, "the server's data folder has not enough free space to remove repeats "
                            "from this much text", "not_enough_space", 507)

    stats = Stats()
    for path, why in walk_skipped:
        stats.skip(path, why)
    done = 0

    def on_bytes(n: int) -> None:
        nonlocal done
        done += n
        ctx.progress(done=done, total=max(total, done), message=f"{stats.lines_in:,} lines")

    newline = "\r\n" if params.get("newline") == "crlf" else "\n"
    name = free_name(adapter, dest, split(normalize(params["name"]))[1] or "merged.txt", False)
    target = join(dest, name)
    pending = adapter.begin_write(target)
    try:
        source = _lines(adapter, files, stats, headers=bool(params.get("headers")), on_bytes=on_bytes,
                        check=ctx.check)
        buffer: list[str] = []
        size = 0
        for line in _kept_lines(source, stats, params, total, workdir):
            buffer.append(line)
            size += len(line)
            stats.lines_out += 1
            if size > 1024 * 1024:
                data = (newline.join(buffer) + newline).encode("utf-8", "replace")
                pending.write(data)
                buffer, size = [], 0
                ctx.check()
        if buffer:
            data = (newline.join(buffer) + newline).encode("utf-8", "replace")
            pending.write(data)
        info = pending.commit()
    except BaseException:
        pending.abort()
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    stats.bytes_in = done
    _index_write(ctx, lambda s: index_ops.record_created(s, location.id, info))
    events.emit("file.created", location_id=location.id, path=info.path, kind="file", user_id=ctx.created_by)
    ctx.progress(done=total, total=total, message="done", force=True)
    return {
        "path": info.path, "files": stats.files, "bytes_in": stats.bytes_in, "bytes_out": info.size,
        "lines_in": stats.lines_in, "lines_out": stats.lines_out - (stats.files if params.get("headers") else 0),
        "duplicates": stats.duplicates, "empty": stats.empty, "encodings": stats.encodings,
        "skipped": stats.skipped, "skipped_count": stats.skipped_count,
    }
