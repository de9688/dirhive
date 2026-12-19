# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Splitting a text file, comparing two sets of lines and counting lines (jobs).

text_split   {"location_id", "path", "by": "lines" | "bytes" | "parts", "count", "dest", "name"}
    The file is cut between lines into a new folder (``name``, numbered if taken) holding
    "stem-001.ext", "stem-002.ext", ... Lines are never cut, so with "bytes" a part can be
    a little larger when a line is longer than the rest of the part; with "parts" the file
    is cut into that many parts of about the same size. The bytes are copied as they are
    (any encoding with ASCII line ends); only UTF-16 files are written out as UTF-8.

    With "by": "rule" each line goes to a file named after what the rule finds in it:
    "rule": "first_char" (a-z, "0-9" or "other"), "domain" (an e-mail address's domain
    or a web address's host, lower case) or "column" (column ``field`` of ``separator``).
    Lines in which the rule finds nothing go to "other". At most MAX_GROUPS files.

text_compare {"location_id", "a": [...], "b": [...], "mode": "only_a" | "both" | "only_b",
              "ignore_case", "trim", "dedupe", "dest", "name", "recursive", "extensions"}
    The lines of A that are not in B (or that are, or the lines of B not in A), in their
    order, into a new file. Large inputs go through bucket files like the merge does.

text_stats   {"location_id", "paths", "recursive", "extensions", "ignore_case", "trim", "top"}
    Counts lines, empty lines, distinct lines and repeats, and finds the lines repeated
    most often. Writes nothing; the numbers are the job's result.
"""

from __future__ import annotations

import contextlib
import heapq
import io
import os
import re
import shutil

from . import textmerge as tm
from .jobs import JobContext, register
from .paths import join, normalize, split
from .storage.base import StorageError

TEXT_SPLIT = "text_split"
TEXT_COMPARE = "text_compare"
TEXT_STATS = "text_stats"
MAX_PARTS = 10_000
MAX_TOP = 100
MAX_GROUPS = 1000
RULES = ("first_char", "domain", "column")
_OPEN_GROUPS = 128  # files kept open at once while splitting by a rule
_URL_HOST = re.compile(r"^\s*[a-z][a-z0-9+.-]*://(?:[^@/\s]*@)?([^/:?#\s]+)", re.I)
# The last label of a domain is letters only, so "a@b.com----pw" gives "b.com".
_EMAIL_DOMAIN = re.compile(r"@((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63})(?![a-z0-9])", re.I)
_UNSAFE = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


# -- splitting -------------------------------------------------------------------------------


def part_names(name: str, expected: int):
    """"name-001.txt", "name-002.txt", ... (wider when more parts are expected)."""
    stem, ext = os.path.splitext(name)
    if not stem:
        stem, ext = name, ""
    width = max(3, len(str(expected)))
    n = 0
    while True:
        n += 1
        yield f"{stem}-{n:0{width}d}{ext}"


@register(TEXT_SPLIT)
@tm.failing
def split_file(ctx: JobContext, params: dict) -> dict:
    from .tasks import free_name

    location, adapter = tm.open_location(ctx, params)
    path = normalize(params["path"])
    info = adapter.stat(path)
    if info.kind != "file":
        raise tm.TextError(path, "only a file can be split", "not_a_file", 400)
    if params.get("by") == "rule":
        return _split_by_rule(ctx, location, adapter, info, params)
    by, count = params.get("by", "lines"), int(params.get("count") or 0)
    if by not in ("lines", "bytes", "parts") or count < 1 or (by == "parts" and count > MAX_PARTS):
        raise tm.TextError(path, "say how to split the file", "bad_split", 400)
    total = info.size
    expected = {"lines": 0, "bytes": -(-total // count) if count else 0, "parts": count}[by]
    if expected > MAX_PARTS:
        raise tm.TextError(path, f"this would make more than {MAX_PARTS} files", "too_many_files", 413)
    dest = tm.folder_of(adapter, params.get("dest") if params.get("dest") is not None else split(path)[0])
    tm.dest_space(adapter, dest, total)

    old = ctx.resume.get("folder")
    if old:  # an earlier attempt stopped half-way
        with contextlib.suppress(StorageError):
            adapter.remove(old)
    stem = os.path.splitext(info.name)[0] or info.name
    folder = join(dest, free_name(adapter, dest, split(normalize(params.get("name") or ""))[1]
                                  or f"{stem} (split)", True))
    made = adapter.mkdir(folder)
    ctx.checkpoint({"folder": folder})
    names = part_names(info.name, expected)
    parts: list[str] = []
    lines = 0
    done = 0

    def on_bytes(n: int) -> None:
        nonlocal done
        done += n

    handle = adapter.open_read(path)
    try:
        sample = handle.read(tm._SAMPLE)
        encoding = tm.detect_encoding(sample)
        if encoding is None:
            raise tm.TextError(path, "this does not look like a text file", "binary_file")
        handle.seek(0)
        reader = tm.counted(handle, on_bytes)
        if encoding == "utf-16":  # its line ends are two bytes: read it as text
            reader = io.BufferedReader(_Utf8(io.TextIOWrapper(reader, encoding="utf-16", newline="")))
        part_bytes = -(-total // count) if by == "parts" else count
        pending = None
        in_part = 0  # lines or bytes in the current part

        def full() -> bool:
            if by == "lines":
                return in_part >= count
            return in_part >= part_bytes and (by == "bytes" or len(parts) < count)

        try:
            for line in reader:
                if pending is None or full():
                    if pending is not None:
                        pending.commit()
                    if len(parts) >= MAX_PARTS:
                        raise tm.TextError(path, f"this would make more than {MAX_PARTS} files",
                                           "too_many_files", 413)
                    name = next(names)
                    pending = adapter.begin_write(join(folder, name))
                    parts.append(name)
                    in_part = 0
                    ctx.check()
                    ctx.progress(done=done, total=max(total, done), message=f"{len(parts)} files")
                pending.write(line)
                lines += 1
                in_part += 1 if by == "lines" else len(line)
            if pending is not None:
                pending.commit()
                pending = None
        except BaseException:
            if pending is not None:
                pending.abort()
            raise
    except BaseException:
        with contextlib.suppress(StorageError):
            adapter.remove(folder)
        raise
    finally:
        handle.close()
    if not parts:
        with contextlib.suppress(StorageError):
            adapter.remove(folder)
        raise tm.TextError(path, "the file is empty", "empty_file")
    tm.created(ctx, location, adapter.stat(made.path))
    ctx.progress(done=total, total=total, message="done", force=True)
    return {"path": folder, "files": len(parts), "names": parts[:20], "lines": lines, "bytes": total,
            "encoding": encoding}


def rule_key(params: dict):
    """The function giving the group a line goes to, or None for "other"."""
    rule = params.get("rule")
    if rule == "first_char":
        def key(line: str) -> str | None:
            text = line.lstrip()
            if not text:
                return None
            c = text[0].lower()
            if "a" <= c <= "z":
                return c
            return "0-9" if "0" <= c <= "9" else None
        return key
    if rule == "domain":
        def key(line: str) -> str | None:
            m = _URL_HOST.match(line) or _EMAIL_DOMAIN.search(line)
            return m.group(1).lower().rstrip(".") if m else None
        return key
    if rule == "column":
        separator = params.get("separator") or ""
        field = int(params.get("field") or 0)
        if not separator or field < 1:
            raise tm.TextError(params.get("path", ""), "a column needs a separator and its number", "bad_split", 400)

        def key(line: str) -> str | None:
            parts = line.split(separator)
            return parts[field - 1].strip() or None if len(parts) >= field else None
        return key
    raise tm.TextError(params.get("path", ""), "say how to split the file", "bad_split", 400)


def group_name(key: str | None, ext: str) -> str:
    """A safe file name for a group: "gmail.com.txt", "a.txt", "other.txt"."""
    text = _UNSAFE.sub("_", key or "").strip().lstrip(".")[:100].strip()
    if not text or text.lower() in ("other", "con", "nul", "prn", "aux"):
        text = "other" if not key else f"_{text}"
    return text + ext


def _split_by_rule(ctx: JobContext, location, adapter, info, params: dict) -> dict:
    from collections import OrderedDict

    from .tasks import free_name

    path = info.path
    key_of = rule_key(params)
    dest = tm.folder_of(adapter, params.get("dest") if params.get("dest") is not None else split(path)[0])
    tm.dest_space(adapter, dest, info.size)
    old = ctx.resume.get("staging")
    if old:
        adapter.remove_staging(dest, old)
    stem, ext = os.path.splitext(info.name)
    if not stem:
        stem, ext = info.name, ""
    staging, staging_fd = adapter.create_staging(dest)
    ctx.checkpoint({"staging": staging})
    total = info.size
    done = 0
    counts: dict[str, int] = {}
    keys: dict[str, str] = {}  # file name -> what the rule found (the first spelling)
    open_files: OrderedDict[str, int] = OrderedDict()
    lines = 0

    def on_bytes(n: int) -> None:
        nonlocal done
        done += n

    def write(name: str, data: bytes) -> None:
        fd = open_files.get(name)
        if fd is None:
            if len(open_files) >= _OPEN_GROUPS:
                os.close(open_files.popitem(last=False)[1])
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644,
                         dir_fd=staging_fd)
            open_files[name] = fd
        else:
            open_files.move_to_end(name)
        os.write(fd, data)

    handle = adapter.open_read(path)
    try:
        try:
            sample = handle.read(tm._SAMPLE)
            encoding = tm.detect_encoding(sample)
            if encoding is None:
                raise tm.TextError(path, "this does not look like a text file", "binary_file")
            handle.seek(0)
            reader = tm.counted(handle, on_bytes)
            decode = "utf-8" if encoding in ("utf-16", "utf-8-sig") else encoding
            if encoding == "utf-16":
                reader = io.BufferedReader(_Utf8(io.TextIOWrapper(reader, encoding="utf-16", newline="")))
            buffers: dict[str, list[bytes]] = {}
            buffered = 0
            for raw in reader:
                if lines == 0 and raw.startswith(b"\xef\xbb\xbf"):
                    raw = raw[3:]
                text = raw.decode(decode, errors="replace").rstrip("\r\n")
                name = group_name(key_of(text), ext)
                if name not in counts:
                    if len(counts) >= MAX_GROUPS:
                        raise tm.TextError(path, f"this would make more than {MAX_GROUPS} files", "too_many_files", 413)
                    counts[name] = 0
                    keys[name] = key_of(text) or ""
                counts[name] += 1
                buffers.setdefault(name, []).append(raw)
                buffered += len(raw)
                lines += 1
                if buffered > 4 * 1024 * 1024:
                    for n, chunk in buffers.items():
                        write(n, b"".join(chunk))
                    buffers.clear()
                    buffered = 0
                    ctx.check()
                    ctx.progress(done=done, total=max(total, done), message=f"{len(counts)} files")
            for n, chunk in buffers.items():
                write(n, b"".join(chunk))
        finally:
            for fd in open_files.values():
                os.close(fd)
            open_files.clear()
        if not lines:
            raise tm.TextError(path, "the file is empty", "empty_file")
        os.close(staging_fd)
        staging_fd = -1
        folder_name = free_name(adapter, dest, split(normalize(params.get("name") or ""))[1]
                                or f"{stem} (split)", True)
        made = adapter.adopt_staging(dest, staging, None, folder_name)
    except BaseException:
        if staging_fd >= 0:
            os.close(staging_fd)
        with contextlib.suppress(StorageError):
            adapter.remove_staging(dest, staging)
        raise
    finally:
        handle.close()
    tm.created(ctx, location, made)
    ctx.progress(done=total, total=total, message="done", force=True)
    biggest = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return {"path": made.path, "files": len(counts), "names": [n for n, _ in biggest[:20]],
            "groups": [[n, c] for n, c in biggest[:20]], "lines": lines, "bytes": total, "encoding": encoding,
            "rule": params.get("rule")}


class _Utf8(io.RawIOBase):
    """A text stream read back as UTF-8 bytes, line by line."""

    def __init__(self, text):
        self.text = text
        self.left = b""

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        while not self.left:
            chunk = self.text.read(256 * 1024)
            if not chunk:
                return 0
            self.left = chunk.encode("utf-8", "replace")
        n = min(len(b), len(self.left))
        b[:n] = self.left[:n]
        self.left = self.left[n:]
        return n


# -- comparing -------------------------------------------------------------------------------


def _plain(lines, trim: bool):
    for _header, line in lines:
        yield line.strip() if trim else line


@register(TEXT_COMPARE)
@tm.failing
def compare(ctx: JobContext, params: dict) -> dict:
    from .tasks import free_name

    location, adapter = tm.open_location(ctx, params)
    mode = params.get("mode", "only_a")
    if mode not in ("only_a", "both", "only_b"):
        raise tm.TextError("", "say which lines to keep", "bad_mode", 400)
    first, second = ("b", "a") if mode == "only_b" else ("a", "b")
    walk_skipped: list[tuple[str, str]] = []
    keep_files = tm.gather(adapter, params.get(first) or [], tm.extensions_of(params),
                           bool(params.get("recursive", True)), walk_skipped)
    look_files = tm.gather(adapter, params.get(second) or [], tm.extensions_of(params),
                           bool(params.get("recursive", True)), walk_skipped)
    if not keep_files or not look_files:
        raise tm.TextError("", "both sides need at least one text file", "no_text_files")
    keep_total = sum(s for _, s in keep_files)
    look_total = sum(s for _, s in look_files)
    paths = params.get(first) or [""]
    dest = tm.folder_of(adapter, params.get("dest") if params.get("dest") is not None
                        else split(normalize(paths[0]))[0])
    tm.dest_space(adapter, dest, keep_total)
    big = look_total > tm.MEMORY_LIMIT
    if big:
        tm.tmp_space(ctx, dest, 2 * keep_total + look_total // 2)
    ignore_case, trim = bool(params.get("ignore_case")), bool(params.get("trim", True))
    deduping = bool(params.get("dedupe", True))
    want_in = mode == "both"
    stats_keep, stats_look = tm.Stats(), tm.Stats()
    for path, why in walk_skipped:
        stats_keep.skip(path, why)
    total = keep_total + look_total
    done = 0

    def on_bytes(n: int) -> None:
        nonlocal done
        done += n
        ctx.progress(done=done, total=max(total, done), message=f"{stats_keep.lines_in + stats_look.lines_in:,} lines")

    def read(files, stats):
        for line in _plain(tm._lines(adapter, files, stats, headers=False, on_bytes=on_bytes, check=ctx.check), trim):
            stats.lines_in += 1
            yield line

    name = free_name(adapter, dest, split(normalize(params.get("name") or ""))[1] or "compared.txt", False)
    pending = adapter.begin_write(join(dest, name))
    workdir = tm.workdir_for(ctx, "compare")
    duplicates = 0
    try:
        if not big:
            look = {tm._key(line, ignore_case) for line in read(look_files, stats_look)}

            def kept():
                nonlocal duplicates
                seen: set[bytes] = set()
                for line in read(keep_files, stats_keep):
                    key = tm._key(line, ignore_case)
                    if (key in look) != want_in:
                        continue
                    if deduping:
                        if key in seen:
                            duplicates += 1
                            continue
                        seen.add(key)
                    yield line
            lines = kept()
        else:
            count = tm.bucket_count(max(keep_total, look_total))
            os.makedirs(workdir, mode=0o700)
            with contextlib.ExitStack() as stack:
                outs = [stack.enter_context(open(os.path.join(workdir, f"b-{i}"), "wb", buffering=256 * 1024))
                        for i in range(count)]
                for line in read(look_files, stats_look):
                    key = tm._key(line, ignore_case)
                    outs[int.from_bytes(key[:4], "little") % count].write(key)
            with contextlib.ExitStack() as stack:
                outs = [stack.enter_context(open(os.path.join(workdir, f"a-{i}"), "wb", buffering=1024 * 1024))
                        for i in range(count)]
                for seq, line in enumerate(read(keep_files, stats_keep)):
                    data = tm._encode(line)
                    key = tm._key(line, ignore_case)
                    outs[int.from_bytes(key[:4], "little") % count].write(tm._RECORD.pack(seq, 0, len(data)) + data)
            for i in range(count):
                with open(os.path.join(workdir, f"b-{i}"), "rb") as f:
                    raw = f.read()
                look = {raw[j:j + 16] for j in range(0, len(raw), 16)}
                del raw
                seen: set[bytes] = set()
                with open(os.path.join(workdir, f"a-{i}"), "rb", buffering=1024 * 1024) as src, \
                        open(os.path.join(workdir, f"out-{i}"), "wb", buffering=1024 * 1024) as dst:
                    for seq, header, data in tm.records(src):
                        key = tm._key(tm._decode(data), ignore_case)
                        if (key in look) != want_in:
                            continue
                        if deduping:
                            if key in seen:
                                duplicates += 1
                                continue
                            seen.add(key)
                        dst.write(tm._RECORD.pack(seq, header, len(data)) + data)
                os.unlink(os.path.join(workdir, f"a-{i}"))
                os.unlink(os.path.join(workdir, f"b-{i}"))
                ctx.check()
            lines = (line for _, line in tm.merge_back(workdir, count))
        newline = "\r\n" if params.get("newline") == "crlf" else "\n"
        lines_out = tm.write_lines(pending, lines, newline, ctx.check)
        info = pending.commit()
    except BaseException:
        pending.abort()
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    tm.created(ctx, location, info)
    ctx.progress(done=total, total=total, message="done", force=True)
    return {
        "path": info.path, "mode": mode, "files_a": len(params.get("a") or []), "files_b": len(params.get("b") or []),
        "lines_a": (stats_keep if first == "a" else stats_look).lines_in,
        "lines_b": (stats_look if first == "a" else stats_keep).lines_in,
        "lines_out": lines_out, "duplicates": duplicates, "bytes_out": info.size,
        "skipped": (stats_keep.skipped + stats_look.skipped)[:50],
        "skipped_count": stats_keep.skipped_count + stats_look.skipped_count,
    }


# -- counting --------------------------------------------------------------------------------


def _count(lines, ignore_case: bool, counts: dict[bytes, int], texts: dict[bytes, str]) -> None:
    for line in lines:
        key = tm._key(line, ignore_case)
        n = counts.get(key, 0) + 1
        counts[key] = n
        if n == 2:  # only repeated lines are kept as text
            texts[key] = line


def _top(counts: dict[bytes, int], texts: dict[bytes, str], top: int) -> list[tuple[int, str]]:
    best = heapq.nlargest(top, ((n, texts[k]) for k, n in counts.items() if n > 1), key=lambda x: x[0])
    return best


@register(TEXT_STATS)
@tm.failing
def count_lines(ctx: JobContext, params: dict) -> dict:
    _location, adapter = tm.open_location(ctx, params)
    walk_skipped: list[tuple[str, str]] = []
    files = tm.gather(adapter, params.get("paths") or [], tm.extensions_of(params),
                      bool(params.get("recursive", True)), walk_skipped)
    if not files:
        raise tm.TextError("", "no text file was found in what was chosen", "no_text_files")
    total = sum(s for _, s in files)
    if total > tm.MEMORY_LIMIT:
        tm.tmp_space(ctx, "", total)
    ignore_case, trim = bool(params.get("ignore_case")), bool(params.get("trim"))
    top = max(1, min(MAX_TOP, int(params.get("top") or 20)))
    stats = tm.Stats()
    for path, why in walk_skipped:
        stats.skip(path, why)
    done = 0
    empty = longest = chars = 0

    def on_bytes(n: int) -> None:
        nonlocal done
        done += n
        ctx.progress(done=done, total=max(total, done), message=f"{stats.lines_in:,} lines")

    def read():
        nonlocal empty, longest, chars
        for line in _plain(tm._lines(adapter, files, stats, headers=False, on_bytes=on_bytes, check=ctx.check), trim):
            stats.lines_in += 1
            chars += len(line)
            longest = max(longest, len(line))
            if not line.strip():
                empty += 1
            yield line

    distinct = repeated_lines = 0
    best: list[tuple[int, str]] = []
    if total <= tm.MEMORY_LIMIT:
        counts: dict[bytes, int] = {}
        texts: dict[bytes, str] = {}
        _count(read(), ignore_case, counts, texts)
        distinct = len(counts)
        repeated_lines = sum(n - 1 for n in counts.values())
        best = _top(counts, texts, top)
    else:
        workdir = tm.workdir_for(ctx, "stats")
        count = tm.bucket_count(total)
        try:
            os.makedirs(workdir, mode=0o700)
            with contextlib.ExitStack() as stack:
                outs = [stack.enter_context(open(os.path.join(workdir, f"in-{i}"), "wb", buffering=1024 * 1024))
                        for i in range(count)]
                for line in read():
                    data = tm._encode(line)
                    key = tm._key(line, ignore_case)
                    outs[int.from_bytes(key[:4], "little") % count].write(tm._LENGTH.pack(len(data)) + data)
            for i in range(count):
                counts, texts = {}, {}
                with open(os.path.join(workdir, f"in-{i}"), "rb", buffering=1024 * 1024) as f:
                    def lines(f=f):
                        while head := f.read(tm._LENGTH.size):
                            (length,) = tm._LENGTH.unpack(head)
                            yield tm._decode(f.read(length))
                    _count(lines(), ignore_case, counts, texts)
                os.unlink(os.path.join(workdir, f"in-{i}"))
                distinct += len(counts)
                repeated_lines += sum(n - 1 for n in counts.values())
                best = heapq.nlargest(top, [*best, *_top(counts, texts, top)], key=lambda x: x[0])
                ctx.check()
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
    ctx.progress(done=total, total=total, message="done", force=True)
    return {
        "files": stats.files, "bytes": done, "lines": stats.lines_in, "empty": empty, "distinct": distinct,
        "repeated": repeated_lines, "longest": longest,
        "average": round(chars / stats.lines_in, 1) if stats.lines_in else 0,
        "top": [[text[:300], n] for n, text in best], "encodings": stats.encodings,
        "skipped": stats.skipped, "skipped_count": stats.skipped_count,
    }

