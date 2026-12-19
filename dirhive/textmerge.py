# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Merging text files into one and tidying their lines (a job).

params: {"location_id", "paths": [...], "dest": folder, "name": file name,
         "recursive": bool, "extensions": ["txt", ...] (for folders; "*" for every file),
         "trim": bool, "column": {"separator", "fields"} | None,
         "replace": [{"find", "to", "regex", "ignore_case"}, ...],
         "filter": {"mode": "keep" | "drop", "words": [...], "regex", "ignore_case"} | None,
         "min_length": int | None, "max_length": int | None, "drop_empty": bool,
         "case": "none" | "upper" | "lower",
         "dedupe": bool, "ignore_case": bool, "sort": "none" | "asc" | "desc" | "shuffle",
         "sort_numeric": bool, "prefix": str, "suffix": str, "headers": bool, "newline": "lf" | "crlf"}

Files are read in the order given (a folder's files sorted by path), each decoded on its
own (UTF-8, UTF-16 with a byte order mark, otherwise GB18030), and written as UTF-8 into a
new file: nothing is ever replaced, a taken name gets a number. Each line goes through the
steps in the order listed above: trimmed, cut down to some of its columns, find and
replace, made upper or lower case, kept or dropped by words, by length, empty lines
dropped, repeats removed (the first copy is kept); at the end, if asked, everything is
sorted or shuffled, and each line written gets ``prefix`` before it and ``suffix`` after
it. With ``headers`` each file starts with a "==> path <==" line, which no step touches
(there are none when sorting or shuffling).

Small inputs are deduplicated and sorted in memory. Larger ones are spread over bucket
files by a hash of each line, each bucket is deduplicated on its own and the buckets are
merged back in the original order; sorting goes through sorted runs merged at the end and
shuffling through bucket files each line goes to at random, so memory stays bounded
whatever the size. texttools.py builds splitting, comparing and
counting on the same pieces.
"""

from __future__ import annotations

import codecs
import contextlib
import hashlib
import heapq
import io
import logging
import os
import random
import re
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
MEMORY_LIMIT = 64 * 1024 * 1024  # bytes of input handled in memory; more goes through bucket files
BUCKET_BYTES = 32 * 1024 * 1024  # input bytes per bucket (or sorted run), roughly
MAX_BUCKETS = 256
MAX_RUNS = 1000  # sorted runs merged at once
MAX_REPLACE = 20
MAX_WORDS = 200
MAX_PATTERN = 1000
CASES = ("none", "upper", "lower")
SORTS = ("none", "asc", "desc", "shuffle")
_SAMPLE = 64 * 1024
_RECORD = struct.Struct("<QBI")  # sequence number, 1 for a header line, length of the UTF-8 bytes
_LENGTH = struct.Struct("<I")
_NUMBER = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")
_FIELDS = re.compile(r"^\s*(\d+)?\s*(-)?\s*(\d+)?\s*$")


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
    no_column: int = 0  # lines without the columns asked for
    filtered: int = 0  # lines dropped by the words
    by_length: int = 0  # lines too short or too long
    replaced: int = 0  # lines a replacement changed
    skipped: list[list[str]] = field(default_factory=list)
    skipped_count: int = 0
    encodings: dict[str, int] = field(default_factory=dict)

    def skip(self, path: str, why: str) -> None:
        self.skipped_count += 1
        if len(self.skipped) < 50:
            self.skipped.append([path, why])


# -- choosing and reading files --------------------------------------------------------------


def open_location(ctx: JobContext, params: dict) -> tuple[Location, StorageAdapter]:
    with ctx.sessions() as s:
        location = s.get(Location, int(params["location_id"]))
        if location is None:
            raise LookupError("the location no longer exists")
        if not location.enabled:
            raise RuntimeError(f"location {location.name} is turned off")
        return location, adapter_for(location)


def folder_of(adapter: StorageAdapter, path: str) -> str:
    dest = normalize(path or "")
    if adapter.stat(dest).kind != "dir":
        raise StorageError(dest, "the destination is not a folder", code="not_a_directory", status=400)
    return dest


def extensions_of(params: dict) -> list[str]:
    return [e.strip().lstrip("*").lstrip(".").casefold() or "*" for e in params.get("extensions") or ["txt"]]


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


def counted(handle, on_bytes) -> io.BufferedReader:
    return io.BufferedReader(_Counting(handle, on_bytes), 1024 * 1024)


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
            reader = io.TextIOWrapper(counted(handle, on_bytes), encoding=encoding, errors="replace", newline=None)
            for count, line in enumerate(reader):
                if count % 50_000 == 0:
                    check()
                yield False, line[:-1] if line.endswith("\n") else line
        finally:
            handle.close()


def _key(line: str, ignore_case: bool) -> bytes:
    text = line.casefold() if ignore_case else line
    return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).digest()


def _encode(line: str) -> bytes:
    return line.encode("utf-8", "surrogatepass")


def _decode(data: bytes) -> str:
    return data.decode("utf-8", "surrogatepass")


# -- the steps a line goes through -----------------------------------------------------------


def parse_fields(text: str) -> list[tuple[int, int | None]]:
    """``"2"``, ``"1,3"``, ``"2-4"``, ``"3-"`` as 1-based (first, last) ranges; last None = to the end."""
    out: list[tuple[int, int | None]] = []
    for part in str(text).split(","):
        m = _FIELDS.match(part)
        if not m or not (m.group(1) or m.group(3)):
            raise ValueError(f"not a column number or range: {part.strip()!r}")
        first = int(m.group(1) or 1)
        last = (int(m.group(3)) if m.group(3) else None) if m.group(2) else first
        if first < 1 or (last is not None and last < first):
            raise ValueError(f"not a column number or range: {part.strip()!r}")
        out.append((first, last))
    if not out or len(out) > 50:
        raise ValueError("give between 1 and 50 columns")
    return out


def compile_replacements(items) -> list[tuple[re.Pattern, str]]:
    out = []
    for item in (items or [])[:MAX_REPLACE]:
        find = item.get("find") or ""
        if not find:
            continue
        flags = re.IGNORECASE if item.get("ignore_case") else 0
        if item.get("regex"):
            out.append((re.compile(find, flags), item.get("to") or ""))
        else:  # the replacement is literal text too
            out.append((re.compile(re.escape(find), flags), (item.get("to") or "").replace("\\", "\\\\")))
    return out


def compile_filter(spec) -> tuple[bool, re.Pattern] | None:
    """(keep, pattern) for lines to keep or drop, or None."""
    if not spec:
        return None
    words = [w for w in (spec.get("words") or [])[:MAX_WORDS] if w]
    if not words:
        return None
    flags = re.IGNORECASE if spec.get("ignore_case") else 0
    body = "|".join(f"(?:{w})" if spec.get("regex") else re.escape(w) for w in words)
    return spec.get("mode", "keep") != "drop", re.compile(body, flags)


def check_steps(params: dict) -> None:
    """Raises ValueError when the steps cannot be used (the API answers 400 bad_steps)."""
    column = params.get("column")
    if column:
        if not column.get("separator"):
            raise ValueError("a column needs a separator")
        parse_fields(column.get("fields") or "")
    for item in params.get("replace") or []:
        if len(item.get("find") or "") > MAX_PATTERN or len(item.get("to") or "") > MAX_PATTERN:
            raise ValueError("a replacement is too long")
        if item.get("regex"):
            try:
                compiled = re.compile(item.get("find") or "")
                compiled.sub(item.get("to") or "", "")  # a bad group reference fails here
            except (re.error, IndexError) as exc:
                raise ValueError(f"not a regular expression: {exc}") from exc
    spec = params.get("filter") or {}
    words = spec.get("words") or []
    if len(words) > MAX_WORDS or any(len(w) > MAX_PATTERN for w in words):
        raise ValueError(f"at most {MAX_WORDS} words of {MAX_PATTERN} characters")
    if spec.get("regex"):
        for w in words:
            try:
                re.compile(w)
            except re.error as exc:
                raise ValueError(f"not a regular expression: {w!r}: {exc}") from exc
    low, high = params.get("min_length"), params.get("max_length")
    if low is not None and high is not None and low > high:
        raise ValueError("the shortest length is above the longest")
    if (params.get("case") or "none") not in CASES:
        raise ValueError("case is none, upper or lower")
    if (params.get("sort") or "none") not in SORTS:
        raise ValueError("sort is none, asc, desc or shuffle")
    for what in ("prefix", "suffix"):
        text = params.get(what) or ""
        if len(text) > MAX_PATTERN or any(c in text for c in "\r\n"):
            raise ValueError(f"the {what} has at most {MAX_PATTERN} characters and no line breaks")


def line_steps(params: dict, stats: Stats):
    """A function taking a line and giving it back changed, or None to drop it."""
    trim, drop_empty = bool(params.get("trim")), bool(params.get("drop_empty"))
    column = params.get("column") or None
    if column:
        separator = column["separator"]
        ranges = parse_fields(column.get("fields") or "1")
        widest = max(last or first for first, last in ranges)
    replacements = compile_replacements(params.get("replace"))
    keep_drop = compile_filter(params.get("filter"))
    low, high = params.get("min_length"), params.get("max_length")
    case = {"upper": str.upper, "lower": str.lower}.get(params.get("case") or "none")

    def step(line: str) -> str | None:
        if trim:
            line = line.strip()
        if column:
            parts = line.split(separator)
            if len(parts) < widest and all(len(parts) < first for first, _ in ranges):
                stats.no_column += 1
                return None
            picked: list[str] = []
            for first, last in ranges:
                picked.extend(parts[first - 1:last])
            line = separator.join(picked)
            if trim:
                line = line.strip()
        if replacements:
            before = line
            for rx, to in replacements:
                line = rx.sub(to, line)
            if line != before:
                stats.replaced += 1
        if case is not None:
            line = case(line)
        if keep_drop is not None:
            keep, rx = keep_drop
            if (rx.search(line) is not None) != keep:
                stats.filtered += 1
                return None
        if (low is not None and len(line) < low) or (high is not None and len(line) > high):
            stats.by_length += 1
            return None
        if drop_empty and not line.strip():
            stats.empty += 1
            return None
        return line

    return step


def sort_key(numeric: bool, ignore_case: bool):
    def key(line: str):
        text = line.casefold() if ignore_case else line
        if numeric:
            m = _NUMBER.match(line.lstrip())
            if m:
                try:
                    return (0, float(m.group()), text)
                except (ValueError, OverflowError):
                    pass
            return (1, 0.0, text)
        return text

    return key


def dedupe(lines, stats: Stats, ignore_case: bool, total_bytes: int, workdir: str):
    """(is_header, line) without repeats, the first copy kept, headers never removed."""
    if total_bytes <= MEMORY_LIMIT:
        seen: set[bytes] = set()
        for header, line in lines:
            if not header:
                key = _key(line, ignore_case)
                if key in seen:
                    stats.duplicates += 1
                    continue
                seen.add(key)
            yield header, line
        return
    yield from _bucketed(lines, stats, ignore_case, total_bytes, workdir)


def bucket_count(total_bytes: int) -> int:
    return min(MAX_BUCKETS, max(2, -(-total_bytes // BUCKET_BYTES)))


def _bucketed(lines, stats: Stats, ignore_case: bool, total_bytes: int, workdir: str):
    count = bucket_count(total_bytes)
    os.makedirs(workdir, mode=0o700, exist_ok=True)
    with contextlib.ExitStack() as stack:
        buckets = [stack.enter_context(open(os.path.join(workdir, f"in-{i}"), "wb", buffering=1024 * 1024))
                   for i in range(count)]
        for seq, (header, line) in enumerate(lines):
            data = _encode(line)
            target = 0 if header else int.from_bytes(_key(line, ignore_case)[:4], "little") % count
            buckets[target].write(_RECORD.pack(seq, 1 if header else 0, len(data)) + data)
    # Each bucket holds its lines in their order, so the first of each key is the one to keep.
    for i in range(count):
        seen: set[bytes] = set()
        with open(os.path.join(workdir, f"in-{i}"), "rb", buffering=1024 * 1024) as src, \
                open(os.path.join(workdir, f"out-{i}"), "wb", buffering=1024 * 1024) as dst:
            for seq, header, data in records(src):
                if not header:
                    key = _key(_decode(data), ignore_case)
                    if key in seen:
                        stats.duplicates += 1
                        continue
                    seen.add(key)
                dst.write(_RECORD.pack(seq, header, len(data)) + data)
        os.unlink(os.path.join(workdir, f"in-{i}"))
    yield from merge_back(workdir, count)


def merge_back(workdir: str, count: int, prefix: str = "out"):
    """The records of bucket files ``prefix-0`` ... back in their original order."""
    with contextlib.ExitStack() as stack:
        outs = [stack.enter_context(open(os.path.join(workdir, f"{prefix}-{i}"), "rb", buffering=256 * 1024))
                for i in range(count)]
        for _seq, header, data in heapq.merge(*(records(f) for f in outs), key=lambda r: r[0]):
            yield bool(header), _decode(data)


def records(f):
    size = _RECORD.size
    while head := f.read(size):
        seq, header, length = _RECORD.unpack(head)
        yield seq, header, f.read(length)


def sort_lines(lines, total_bytes: int, workdir: str, *, numeric: bool, ignore_case: bool,
               descending: bool, check):
    """``lines`` sorted (stably), in memory or through sorted runs on disk."""
    key = sort_key(numeric, ignore_case)
    if total_bytes <= MEMORY_LIMIT:
        yield from sorted(lines, key=key, reverse=descending)
        return
    os.makedirs(workdir, mode=0o700, exist_ok=True)
    runs: list[str] = []
    chunk: list[str] = []
    size = 0

    def flush() -> None:
        nonlocal chunk, size
        if len(runs) >= MAX_RUNS:
            raise TextError("", "there is too much text to sort", "too_much_text", 413)
        path = os.path.join(workdir, f"run-{len(runs)}")
        chunk.sort(key=key, reverse=descending)
        with open(path, "wb", buffering=1024 * 1024) as f:
            for line in chunk:
                data = _encode(line)
                f.write(_LENGTH.pack(len(data)) + data)
        runs.append(path)
        chunk, size = [], 0
        check()

    for line in lines:
        chunk.append(line)
        size += len(line) + 50
        if size >= BUCKET_BYTES:
            flush()
    if chunk or not runs:
        flush()

    def read(path):
        with open(path, "rb", buffering=256 * 1024) as f:
            while head := f.read(_LENGTH.size):
                (length,) = _LENGTH.unpack(head)
                yield _decode(f.read(length))

    # heapq.merge keeps equal lines in the order of the runs, so the sort stays stable.
    yield from heapq.merge(*(read(p) for p in runs), key=key, reverse=descending)


def shuffle_lines(lines, total_bytes: int, workdir: str, check):
    """``lines`` in a random order: in memory, or spread at random over bucket files that are
    each shuffled and read one after the other (which is as random as shuffling them all)."""
    rng = random.SystemRandom()
    if total_bytes <= MEMORY_LIMIT:
        out = list(lines)
        rng.shuffle(out)
        yield from out
        return
    count = bucket_count(total_bytes)
    os.makedirs(workdir, mode=0o700, exist_ok=True)
    with contextlib.ExitStack() as stack:
        buckets = [stack.enter_context(open(os.path.join(workdir, f"mix-{i}"), "wb", buffering=1024 * 1024))
                   for i in range(count)]
        for n, line in enumerate(lines):
            data = _encode(line)
            buckets[rng.randrange(count)].write(_LENGTH.pack(len(data)) + data)
            if n % 50_000 == 0:
                check()
    for i in range(count):
        path = os.path.join(workdir, f"mix-{i}")
        chunk: list[str] = []
        with open(path, "rb", buffering=1024 * 1024) as f:
            while head := f.read(_LENGTH.size):
                (length,) = _LENGTH.unpack(head)
                chunk.append(_decode(f.read(length)))
        os.unlink(path)
        rng.shuffle(chunk)
        check()
        yield from chunk


def write_lines(pending, lines, newline: str, check) -> int:
    """Writes ``lines`` to an open pending write; the number of lines."""
    buffer: list[str] = []
    size = count = 0
    for line in lines:
        buffer.append(line)
        size += len(line)
        count += 1
        if size > 1024 * 1024:
            pending.write((newline.join(buffer) + newline).encode("utf-8", "replace"))
            buffer, size = [], 0
            check()
    if buffer:
        pending.write((newline.join(buffer) + newline).encode("utf-8", "replace"))
    return count


def tmp_space(ctx: JobContext, dest: str, needed: int) -> None:
    """Refuses when the data folder cannot hold ``needed`` bytes of bucket files."""
    if needed <= 0:
        return
    free = shutil.disk_usage(ctx.settings.data_dir).free
    if needed > free - 64 * 1024 * 1024:
        raise TextError(dest, "the server's data folder has not enough free space to work through "
                        "this much text", "not_enough_space", 507)


def dest_space(adapter: StorageAdapter, dest: str, needed: int) -> None:
    free = adapter.free_space(dest)
    if free is not None and needed > free - 64 * 1024 * 1024:
        raise TextError(dest, "there is not enough free space for the new file", "not_enough_space", 507)


def workdir_for(ctx: JobContext, what: str) -> str:
    return str(ctx.settings.data_dir / "tmp" / f"{what}-{uuid.uuid4().hex}")


def created(ctx: JobContext, location: Location, info) -> None:
    from .tasks import _index_write, queue_index

    def write(s) -> None:
        entry = index_ops.record_created(s, location.id, info)
        if entry is not None and info.kind == "dir":
            queue_index(s, location.id, info.path, ctx.created_by)

    _index_write(ctx, write)
    events.emit("file.created", location_id=location.id, path=info.path, kind=info.kind,
                user_id=ctx.created_by)


def failing(handler):
    """Keeps a StorageError's code in the job's result, for the web page."""
    def run(ctx: JobContext, params: dict) -> dict:
        try:
            return handler(ctx, params)
        except StorageError as exc:
            ctx.checkpoint({"error": {"code": exc.code, "message": exc.message}})
            raise

    run.__name__ = handler.__name__
    return run


# -- the merge job ---------------------------------------------------------------------------


@register(TEXT_MERGE)
@failing
def merge(ctx: JobContext, params: dict) -> dict:
    from .tasks import free_name

    location, adapter = open_location(ctx, params)
    dest = folder_of(adapter, params.get("dest") or "")
    walk_skipped: list[tuple[str, str]] = []
    files = gather(adapter, params.get("paths") or [], extensions_of(params), bool(params.get("recursive", True)),
                   walk_skipped)
    if not files:
        raise TextError(dest, "no text file was found in what was chosen", "no_text_files")
    total = sum(size for _, size in files)
    dest_space(adapter, dest, total)
    sorting = params.get("sort") in ("asc", "desc", "shuffle")
    deduping = bool(params.get("dedupe", True))
    if total > MEMORY_LIMIT:
        tmp_space(ctx, dest, total * (2 * deduping + sorting))
    headers = bool(params.get("headers")) and not sorting
    check_steps(params)

    stats = Stats()
    for path, why in walk_skipped:
        stats.skip(path, why)
    done = 0

    def on_bytes(n: int) -> None:
        nonlocal done
        done += n
        ctx.progress(done=done, total=max(total, done), message=f"{stats.lines_in:,} lines")

    step = line_steps(params, stats)

    def stepped():
        for header, line in _lines(adapter, files, stats, headers=headers, on_bytes=on_bytes, check=ctx.check):
            if header:
                yield True, line
                continue
            stats.lines_in += 1
            line = step(line)
            if line is not None:
                yield False, line

    newline = "\r\n" if params.get("newline") == "crlf" else "\n"
    name = free_name(adapter, dest, split(normalize(params["name"]))[1] or "merged.txt", False)
    pending = adapter.begin_write(join(dest, name))
    workdir = workdir_for(ctx, "merge")
    try:
        kept = dedupe(stepped(), stats, bool(params.get("ignore_case")), total, workdir) if deduping else stepped()
        lines = (line for _, line in kept)
        if params.get("sort") == "shuffle":
            lines = shuffle_lines(lines, total, workdir, ctx.check)
        elif sorting:
            lines = sort_lines(lines, total, workdir, numeric=bool(params.get("sort_numeric")),
                               ignore_case=bool(params.get("ignore_case")),
                               descending=params.get("sort") == "desc", check=ctx.check)
        prefix, suffix = params.get("prefix") or "", params.get("suffix") or ""
        if prefix or suffix:
            lines = (prefix + line + suffix for line in lines)
        stats.lines_out = write_lines(pending, lines, newline, ctx.check)
        info = pending.commit()
    except BaseException:
        pending.abort()
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    stats.bytes_in = done
    created(ctx, location, info)
    ctx.progress(done=total, total=total, message="done", force=True)
    return {
        "path": info.path, "files": stats.files, "bytes_in": stats.bytes_in, "bytes_out": info.size,
        "lines_in": stats.lines_in, "lines_out": stats.lines_out - (stats.files if headers else 0),
        "duplicates": stats.duplicates, "empty": stats.empty, "no_column": stats.no_column,
        "filtered": stats.filtered, "by_length": stats.by_length, "replaced": stats.replaced,
        "encodings": stats.encodings, "skipped": stats.skipped, "skipped_count": stats.skipped_count,
    }
