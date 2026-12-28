# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Splitting a text file, comparing two sets of lines and counting lines (jobs).

text_split   {"location_id", "path", "by": "lines" | "bytes" | "parts", "count", "dest", "name"}
    The file is cut between lines into a new folder (``name``, numbered if taken) holding
    "stem-001.ext", "stem-002.ext", ... Lines are never cut, so with "bytes" a part can be
    a little larger when a line is longer than the rest of the part; with "parts" the file
    is cut into that many parts of about the same size, each ending with the line that
    reaches its share of the file. The bytes are copied as they are
    (any encoding with ASCII line ends); only UTF-16 files are written out as UTF-8.

    With "by": "rule" each line goes to a file named after what the rule finds in it:
    "rule": "first_char" (a-z, "0-9" or "other"), "domain" (an e-mail address's domain
    or a web address's host, lower case) or "column" (column ``field`` of ``separator``).
    Lines in which the rule finds nothing go to "other". At most MAX_GROUPS files.

text_compare {"location_id", "a": [...], "b": [...], "mode": "only_a" | "both" | "only_b",
              "ignore_case", "trim", "dedupe", "dest", "name", "recursive", "extensions"}
    The lines of A that are not in B (or that are, or the lines of B not in A), in their
    order, into a new file. Large inputs go through bucket files like the merge does.

text_compare also takes "key": {"separator", "fields"}: lines are matched by those columns
    (A's lines whose e-mail is in B), the line kept whole.

text_join    {"location_id", "a", "b", "key": {"separator", "fields"}, "key_b", "take": "rest" |
              "line", "unmatched": "keep" | "drop", "ignore_case", "trim", "dest", "name", ...}
    Every line of A, with the first B line of the same key added after it (after the key
    separator): B's other columns ("rest") or the whole B line. A's lines without a match
    stay as they are or are left out. B's lines are held in memory, or in bucket files.

text_append  {"location_id", "paths", "target", "key", "ignore_case", "trim", ...}
    The lines of the chosen files that the master file ``target`` has not got (by the whole
    line or by ``key``), each once, added at its end. A UTF-8 master is copied as it is; one
    in another encoding is written out as UTF-8. The master's line ends are kept.

text_stats   {"location_id", "paths", "recursive", "extensions", "ignore_case", "trim", "top",
              "group": "line" | "column" | "domain", "column", "save"}
    Counts lines, empty lines, distinct lines and repeats, and finds the lines repeated
    most often; with "group" the values of some columns or the e-mail domains are counted
    instead. With "save" (a file name) every value and its count ("value<TAB>n", most
    common first) is written next to the first file; otherwise the numbers are the job's
    result only.
"""

from __future__ import annotations

import codecs
import contextlib
import heapq
import io
import os
import re
import shutil
from collections import Counter

from . import textmerge as tm
from . import textparallel
from .jobs import JobContext, in_location, register
from .paths import join, normalize, split
from .storage.base import StorageError

TEXT_SPLIT = "text_split"
TEXT_COMPARE = "text_compare"
TEXT_STATS = "text_stats"
TEXT_JOIN = "text_join"
TEXT_APPEND = "text_append"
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
        yield tm.fit_name(stem, f"-{n:0{width}d}", ext)


@register(TEXT_SPLIT, access=in_location)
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
                                  or tm.fit_name(stem, " (split)"), True))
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
        encoding = tm.encoding_of(handle)
        if encoding is None:
            raise tm.TextError(path, "this does not look like a text file", "binary_file")
        reader = tm.counted(handle, on_bytes)
        if not encoding.startswith("utf-16"):
            lines = _split_chunks(ctx, path, reader, by, count, total, folder, adapter, names, parts,
                                  lambda: ctx.progress(done=done, total=max(total, done),
                                                       message=f"{len(parts)} files"))
            reader = iter(())
        else:  # its line ends are two bytes: read it as text
            reader = io.BufferedReader(_utf16_as_utf8(reader, encoding))
        pending = None
        in_part = 0  # lines or bytes in the current part
        # By parts: where the next line begins in the file, after its byte order mark. The
        # parts are measured there, not in the UTF-8 bytes written, of which there are half
        # as many for most text.
        at = 2 if encoding == "utf-16" else 0

        def full() -> bool:
            if by == "parts":
                return len(parts) < count and at >= _part_end(len(parts), count, total)
            return in_part >= count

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
                if by == "parts":
                    at += len(line.decode("utf-8").encode("utf-16-le"))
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


_CHUNK = 8 * 1024 * 1024


_BLOCK = 256 * 1024  # line ends are counted by blocks of a chunk, each once


def _block_counts(chunk: bytes) -> list[int]:
    return [chunk.count(b"\n", i, i + _BLOCK) for i in range(0, len(chunk), _BLOCK)]


def _nth_line_end(chunk: bytes, blocks: list[int], start: int, n: int) -> tuple[int, int]:
    """(the offset just after the ``n``th b"\\n" of ``chunk`` from ``start``, n) or, when
    there are fewer, (-1, how many there are)."""
    b = start // _BLOCK
    seen = chunk.count(b"\n", start, (b + 1) * _BLOCK) if b < len(blocks) else 0
    lo = start
    if seen < n:
        b += 1
        while b < len(blocks) and seen + blocks[b] < n:
            seen += blocks[b]
            b += 1
        if b >= len(blocks):
            return -1, seen
        lo, n = b * _BLOCK, n - seen
    hi = min(len(chunk), (lo // _BLOCK + 1) * _BLOCK)
    start = lo
    while lo < hi:  # the smallest end with n line ends in chunk[start:end]
        mid = (lo + hi) // 2
        if chunk.count(b"\n", start, mid) >= n:
            hi = mid
        else:
            lo = mid + 1
    return lo, 0


def _part_end(part: int, count: int, total: int) -> int:
    """Where part ``part`` (from 1) of ``count`` parts of a file of ``total`` bytes is to end:
    with the line that reaches this offset. The offsets are fixed for the whole file. Counted
    from where each part began, every part being a little longer than its share (it ends
    with a whole line), the file ran out before the last parts were made."""
    return -(-part * total // count)


def _split_chunks(ctx, path, reader, by: str, count: int, total: int, folder: str, adapter, names,
                  parts: list[str], progress) -> int:
    """The parts of a split by lines, bytes or parts, copied in large chunks instead of line by
    line (for any encoding whose line ends are one b"\\n" byte); the same files as
    split_file's loop makes. The number of lines."""
    pending = None
    new_part = True  # the next byte starts a part
    in_part = 0  # lines or bytes in the current part
    lines = 0
    last = b""
    offset = 0  # of the chunk in the file
    try:
        while chunk := reader.read(_CHUNK):
            blocks = _block_counts(chunk)
            lines += sum(blocks)
            last = chunk[-1:]
            pos = 0
            while pos < len(chunk):
                if new_part:
                    if pending is not None:
                        pending.commit()
                        pending = None
                    if len(parts) >= MAX_PARTS:
                        raise tm.TextError(path, f"this would make more than {MAX_PARTS} files",
                                           "too_many_files", 413)
                    name = next(names)
                    pending = adapter.begin_write(join(folder, name))
                    parts.append(name)
                    in_part = 0
                    new_part = False
                    ctx.check()
                    progress()
                if by == "lines":
                    end, seen = _nth_line_end(chunk, blocks, pos, count - in_part)
                    if end < 0:
                        in_part += seen
                        end = len(chunk)
                    else:
                        new_part = True
                elif by == "parts" and len(parts) >= count:
                    end = len(chunk)  # the last part takes the rest
                else:
                    goal = pos + count - in_part if by == "bytes" else _part_end(len(parts), count, total) - offset
                    at = chunk.find(b"\n", max(pos, goal - 1))
                    if at < 0:
                        end = len(chunk)
                        in_part += end - pos
                    else:
                        end = at + 1
                        new_part = True
                pending.write(chunk[pos:end])
                pos = end
            offset += len(chunk)
            ctx.check()
            progress()
        if pending is not None:
            pending.commit()
            pending = None
    except BaseException:
        if pending is not None:
            pending.abort()
        raise
    return lines + (1 if last and last != b"\n" else 0)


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
            parts = tm.split_fields(line, separator)
            return parts[field - 1].strip() or None if len(parts) >= field else None
        return key
    if rule == "length":  # the merge's "by_length": characters, without what was put around the line
        low, high, around = params.get("low"), params.get("high"), int(params.get("around") or 0)

        def key(line: str) -> str | None:
            n = len(line) - around
            return None if (low is not None and n < low) or (high is not None and n > high) else str(n)
        return key
    raise tm.TextError(params.get("path", ""), "say how to split the file", "bad_split", 400)


def group_name(key: str | None, ext: str) -> str:
    """A safe file name for a group: "gmail.com.txt", "a.txt", "other.txt". At most 100
    characters of the key, and fewer when they would not fit a file name: a name is
    measured in bytes, and a Chinese character takes three."""
    text = _UNSAFE.sub("_", key or "").strip().lstrip(".")[:100]
    room = max(0, tm.NAME_BYTES - len(ext.encode("utf-8", "replace")))
    text = text.encode("utf-8", "replace")[:room].decode("utf-8", "ignore").strip()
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
            encoding = tm.encoding_of(handle)
            if encoding is None:
                raise tm.TextError(path, "this does not look like a text file", "binary_file")
            reader = tm.counted(handle, on_bytes)
            utf16 = encoding.startswith("utf-16")
            decode = "utf-8" if utf16 or encoding == "utf-8-sig" else encoding
            if not utf16 and textparallel.can_run(ctx, adapter, total):
                tm.tmp_space(ctx, dest, total)
                workdir = tm.workdir_for(ctx, "split")
                try:
                    counts, lines = textparallel.split_by_rule(
                        ctx, adapter, path, total, {"rule": params.get("rule"), "separator": params.get("separator"),
                                                    "field": params.get("field"), "path": path},
                        ext, decode, staging_fd, workdir, on_bytes, MAX_GROUPS)
                finally:
                    shutil.rmtree(workdir, ignore_errors=True)
            else:
                if utf16:
                    reader = io.BufferedReader(_utf16_as_utf8(reader, encoding))
                buffers: dict[str, list[bytes]] = {}
                buffered = 0
                for raw in reader:
                    if lines == 0 and raw.startswith(b"\xef\xbb\xbf"):
                        raw = raw[3:]
                    text = tm.line_text(raw, decode).rstrip("\r\n")
                    name = group_name(key_of(text), ext)
                    if name not in counts:
                        if len(counts) >= MAX_GROUPS:
                            raise tm.TextError(path, f"this would make more than {MAX_GROUPS} files",
                                               "too_many_files", 413)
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
                                or tm.fit_name(stem, " (split)"), True)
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


def _utf16_as_utf8(reader, encoding: str) -> _Utf8:
    """A UTF-16 file as the UTF-8 bytes of its text. What is not UTF-16 in it (half of a
    pair, a byte too many at the end) becomes the replacement character, as when the file
    is merged: such a file is split all the same."""
    return _Utf8(io.TextIOWrapper(reader, encoding=encoding, errors="replace", newline=""))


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


def _key_of(spec, ignore_case: bool):
    """The key of a line: the whole line, or with ``spec`` ({"separator", "fields"}) some
    of its columns; None for a line without them."""
    return tm.key_function({"ignore_case": ignore_case, "dedupe_key": spec or None})


def check_key(spec, *, required: bool = False) -> None:
    """Raises ValueError when a key column spec cannot be used."""
    if not spec:
        if required:
            raise ValueError("say which column the files are matched by")
        return
    if not spec.get("separator"):
        raise ValueError("a key column needs a separator")
    tm.parse_fields(spec.get("fields") or "1")


def _checked_key(spec, *, required: bool = False) -> None:
    try:
        check_key(spec, required=required)
    except ValueError as exc:
        raise tm.TextError("", str(exc), "bad_key", 400) from exc


def _bucket_of(key: bytes | None, seq: int, count: int) -> int:
    return (seq if key is None else int.from_bytes(key[:4], "little")) % count


def _against(keep_lines, look_lines, key_keep, key_look, *, want_in: bool, deduping: bool, big: bool,
             workdir: str, count: int, counter: dict, check):
    """The lines of ``keep_lines`` whose key is (``want_in``) or is not among the keys of
    ``look_lines``, in their order; with ``deduping`` only the first line of each key. A line
    without a key is never "in". ``look_lines`` is read first, all of it."""
    def wanted(key, look, seen) -> bool:
        if (key is not None and key in look) != want_in:
            return False
        if deduping and key is not None:
            if key in seen:
                counter["duplicates"] += 1
                return False
            seen.add(key)
        return True

    def settle(a: str, b: str, out: str, level: int = 1) -> None:
        """The wanted records of the bucket ``a``, by the keys of ``b``, into ``out``. Both
        are deleted. Buckets too big for memory are split again first (textmerge._SPLITS)."""
        keys = os.path.getsize(b)
        if level <= tm._SPLITS and (keys > tm.BUCKET_BYTES or (deduping and tm.too_big(a))):
            def part_of(key: bytes) -> int:
                return int.from_bytes(key[4 * level:4 * level + 4], "little")

            def target(seq: int, nokey: int, data: bytes) -> int:
                return seq if nokey else part_of(key_keep(tm._decode(data)))

            parts = tm.bucket_count(max(os.path.getsize(a), 4 * keys))
            with contextlib.ExitStack() as stack:
                outs = [stack.enter_context(open(f"{b}.{j}", "wb", buffering=64 * 1024)) for j in range(parts)]
                with open(b, "rb", buffering=1024 * 1024) as f:
                    while key := f.read(16):
                        outs[part_of(key) % parts].write(key)
            os.unlink(b)
            for j, part in enumerate(tm.split_again(a, parts, target)):
                settle(part, f"{b}.{j}", f"{part}.out", level + 1)
                check()
            tm.join_again([f"{a}.{j}.out" for j in range(parts)], out)
            return
        with open(b, "rb") as f:
            raw = f.read()
        look = {raw[j:j + 16] for j in range(0, len(raw), 16)}
        del raw
        seen: set[bytes] = set()
        with open(a, "rb", buffering=1024 * 1024) as src, open(out, "wb", buffering=1024 * 1024) as dst:
            for seq, nokey, data in tm.records(src):
                if wanted(None if nokey else key_keep(tm._decode(data)), look, seen):
                    dst.write(tm._RECORD.pack(seq, 0, len(data)) + data)
        os.unlink(a)
        os.unlink(b)

    if not big:
        look = {k for line in look_lines if (k := key_look(line)) is not None}
        seen: set[bytes] = set()
        for line in keep_lines:
            if wanted(key_keep(line), look, seen):
                yield line
        return
    os.makedirs(workdir, mode=0o700)
    with contextlib.ExitStack() as stack:
        outs = [stack.enter_context(open(os.path.join(workdir, f"b-{i}"), "wb", buffering=256 * 1024))
                for i in range(count)]
        for line in look_lines:
            key = key_look(line)
            if key is not None:
                outs[_bucket_of(key, 0, count)].write(key)
    with contextlib.ExitStack() as stack:
        outs = [stack.enter_context(open(os.path.join(workdir, f"a-{i}"), "wb", buffering=1024 * 1024))
                for i in range(count)]
        for seq, line in enumerate(keep_lines):
            data = tm._encode(line)
            key = key_keep(line)
            outs[_bucket_of(key, seq, count)].write(tm._RECORD.pack(seq, key is None, len(data)) + data)
    for i in range(count):
        settle(os.path.join(workdir, f"a-{i}"), os.path.join(workdir, f"b-{i}"), os.path.join(workdir, f"out-{i}"))
        check()
    for _, line in tm.merge_back(workdir, count):
        yield line


class _Reading:
    """Reads text files line by line for a job, counting the bytes for its progress."""

    def __init__(self, ctx: JobContext, adapter, total: int, trim: bool):
        self.ctx, self.adapter, self.total, self.trim = ctx, adapter, total, trim
        self.done = 0
        self.lines = 0

    def on_bytes(self, n: int) -> None:
        self.done += n
        self.ctx.progress(done=self.done, total=max(self.total, self.done), message=f"{self.lines:,} lines")

    def advance(self, n: int, lines: int) -> None:
        self.lines += lines
        self.on_bytes(n)

    def __call__(self, files, stats: tm.Stats):
        for line in _plain(tm._lines(self.adapter, files, stats, headers=False, on_bytes=self.on_bytes,
                                     check=self.ctx.check), self.trim):
            stats.lines_in += 1
            self.lines += 1
            yield line


def _sides(adapter, params: dict, first: str, second: str, walk_skipped: list):
    keep_files = tm.gather(adapter, params.get(first) or [], tm.extensions_of(params),
                           bool(params.get("recursive", True)), walk_skipped)
    look_files = tm.gather(adapter, params.get(second) or [], tm.extensions_of(params),
                           bool(params.get("recursive", True)), walk_skipped)
    if not keep_files or not look_files:
        raise tm.TextError("", "both sides need at least one text file", "no_text_files")
    return keep_files, look_files


@register(TEXT_COMPARE, access=in_location)
@tm.failing
def compare(ctx: JobContext, params: dict) -> dict:
    from .tasks import free_name

    location, adapter = tm.open_location(ctx, params)
    mode = params.get("mode", "only_a")
    if mode not in ("only_a", "both", "only_b"):
        raise tm.TextError("", "say which lines to keep", "bad_mode", 400)
    key_spec = params.get("key") or None
    _checked_key(key_spec)
    first, second = ("b", "a") if mode == "only_b" else ("a", "b")
    walk_skipped: list[tuple[str, str]] = []
    keep_files, look_files = _sides(adapter, params, first, second, walk_skipped)
    keep_total = sum(s for _, s in keep_files)
    look_total = sum(s for _, s in look_files)
    paths = params.get(first) or [""]
    dest = tm.folder_of(adapter, params.get("dest") if params.get("dest") is not None
                        else split(normalize(paths[0]))[0])
    tm.dest_space(adapter, dest, keep_total)
    # The keys of the second side are kept, and with ``dedupe`` those of the lines written.
    big = max(look_total, keep_total if params.get("dedupe", True) else 0) > tm.MEMORY_LIMIT
    parallel = textparallel.can_run(ctx, adapter, keep_total + look_total)
    if big or parallel:
        tm.tmp_space(ctx, dest, 2 * keep_total + look_total // 2)
    ignore_case, trim = bool(params.get("ignore_case")), bool(params.get("trim", True))
    stats_keep, stats_look = tm.Stats(), tm.Stats()
    for path, why in walk_skipped:
        stats_keep.skip(path, why)
    total = keep_total + look_total
    read = _Reading(ctx, adapter, total, trim)
    key_of = _key_of(key_spec, ignore_case)
    name = free_name(adapter, dest, split(normalize(params.get("name") or ""))[1] or "compared.txt", False)
    pending = adapter.begin_write(join(dest, name))
    workdir = tm.workdir_for(ctx, "compare")
    counter = {"duplicates": 0}
    try:
        newline = "\r\n" if params.get("newline") == "crlf" else "\n"
        if parallel:
            lines_out, counter["duplicates"] = textparallel.against(
                ctx, adapter, keep_files, look_files, stats_keep, stats_look, pending,
                key={"ignore_case": ignore_case, "dedupe_key": key_spec}, trim=trim, want_in=mode == "both",
                deduping=bool(params.get("dedupe", True)), newline=newline, workdir=workdir, advance=read.advance)
        else:
            lines = _against(read(keep_files, stats_keep), read(look_files, stats_look), key_of, key_of,
                             want_in=mode == "both", deduping=bool(params.get("dedupe", True)), big=big,
                             workdir=workdir, count=tm.bucket_count(max(keep_total, look_total)),
                             counter=counter, check=ctx.check)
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
        "lines_out": lines_out, "duplicates": counter["duplicates"], "bytes_out": info.size,
        "skipped": (stats_keep.skipped + stats_look.skipped)[:50],
        "skipped_count": stats_keep.skipped_count + stats_look.skipped_count,
    }


# -- joining ---------------------------------------------------------------------------------


def _payload_of(spec: dict, take: str):
    """What of a B line is added to the A line it matches: all of it, or its other columns."""
    if take == "line":
        return lambda line: line
    separator = spec["separator"]
    ranges = tm.parse_fields(spec.get("fields") or "1")

    def rest(line: str) -> str:
        parts = tm.split_fields(line, separator)
        used = {i for first, last in ranges for i in range(first - 1, len(parts) if last is None else last)}
        return separator.join(part for i, part in enumerate(parts) if i not in used)
    return rest


@register(TEXT_JOIN, access=in_location)
@tm.failing
def join_files(ctx: JobContext, params: dict) -> dict:
    from .tasks import free_name

    location, adapter = tm.open_location(ctx, params)
    key_a = params.get("key") or None
    key_b = params.get("key_b") or key_a
    _checked_key(key_a, required=True)
    _checked_key(key_b, required=True)
    take = params.get("take", "rest")
    unmatched = params.get("unmatched", "keep")
    if take not in ("rest", "line") or unmatched not in ("keep", "drop"):
        raise tm.TextError("", "say what is added and what happens to lines without a match", "bad_mode", 400)
    walk_skipped: list[tuple[str, str]] = []
    a_files, b_files = _sides(adapter, params, "a", "b", walk_skipped)
    a_total = sum(s for _, s in a_files)
    b_total = sum(s for _, s in b_files)
    dest = tm.folder_of(adapter, params.get("dest") if params.get("dest") is not None
                        else split(normalize((params.get("a") or [""])[0]))[0])
    tm.dest_space(adapter, dest, a_total + b_total)
    big = b_total > tm.MEMORY_LIMIT
    parallel = textparallel.can_run(ctx, adapter, a_total + b_total)
    if big or parallel:
        tm.tmp_space(ctx, dest, 2 * a_total + 2 * b_total)
    ignore_case, trim = bool(params.get("ignore_case")), bool(params.get("trim", True))
    stats_a, stats_b = tm.Stats(), tm.Stats()
    for path, why in walk_skipped:
        stats_a.skip(path, why)
    total = a_total + b_total
    read = _Reading(ctx, adapter, total, trim)
    ka, kb = _key_of(key_a, ignore_case), _key_of(key_b, ignore_case)
    payload = _payload_of(key_b, take)
    joiner = key_a["separator"]
    counts = {"matched": 0, "unmatched": 0}

    def joined(line: str, extra: str | None) -> str | None:
        if extra is None:
            counts["unmatched"] += 1
            return line if unmatched == "keep" else None
        counts["matched"] += 1
        return f"{line}{joiner}{extra}" if extra else line

    def in_memory():
        table: dict[bytes, str] = {}
        for line in read(b_files, stats_b):
            key = kb(line)
            if key is not None and key not in table:
                table[key] = payload(line)
        for line in read(a_files, stats_a):
            key = ka(line)
            out = joined(line, None if key is None else table.get(key))
            if out is not None:
                yield out

    def bucketed():
        count = tm.bucket_count(max(a_total, b_total))
        os.makedirs(workdir, mode=0o700)
        with contextlib.ExitStack() as stack:
            outs = [stack.enter_context(open(os.path.join(workdir, f"b-{i}"), "wb", buffering=256 * 1024))
                    for i in range(count)]
            for line in read(b_files, stats_b):
                key = kb(line)
                if key is not None:
                    data = tm._encode(payload(line))
                    outs[_bucket_of(key, 0, count)].write(key + tm._LENGTH.pack(len(data)) + data)
        with contextlib.ExitStack() as stack:
            outs = [stack.enter_context(open(os.path.join(workdir, f"a-{i}"), "wb", buffering=1024 * 1024))
                    for i in range(count)]
            for seq, line in enumerate(read(a_files, stats_a)):
                data = tm._encode(line)
                key = ka(line)
                outs[_bucket_of(key, seq, count)].write(tm._RECORD.pack(seq, key is None, len(data)) + data)
        for i in range(count):
            table: dict[bytes, str] = {}
            with open(os.path.join(workdir, f"b-{i}"), "rb", buffering=1024 * 1024) as f:
                while key := f.read(16):
                    (length,) = tm._LENGTH.unpack(f.read(tm._LENGTH.size))
                    data = f.read(length)
                    if key not in table:
                        table[key] = tm._decode(data)
            with open(os.path.join(workdir, f"a-{i}"), "rb", buffering=1024 * 1024) as src, \
                    open(os.path.join(workdir, f"out-{i}"), "wb", buffering=1024 * 1024) as dst:
                for seq, nokey, data in tm.records(src):
                    line = tm._decode(data)
                    out = joined(line, None if nokey else table.get(ka(line)))
                    if out is not None:
                        encoded = tm._encode(out)
                        dst.write(tm._RECORD.pack(seq, 0, len(encoded)) + encoded)
            os.unlink(os.path.join(workdir, f"a-{i}"))
            os.unlink(os.path.join(workdir, f"b-{i}"))
            ctx.check()
        for _, line in tm.merge_back(workdir, count):
            yield line

    name = free_name(adapter, dest, split(normalize(params.get("name") or ""))[1] or "joined.txt", False)
    pending = adapter.begin_write(join(dest, name))
    workdir = tm.workdir_for(ctx, "join")
    try:
        newline = "\r\n" if params.get("newline") == "crlf" else "\n"
        if parallel:
            lines_out, counts["matched"], counts["unmatched"] = textparallel.join(
                ctx, adapter, a_files, b_files, stats_a, stats_b, pending,
                key_a={"ignore_case": ignore_case, "dedupe_key": key_a},
                key_b={"ignore_case": ignore_case, "dedupe_key": key_b}, spec_b=key_b, take=take, joiner=joiner,
                keep_unmatched=unmatched == "keep", trim=trim, newline=newline, workdir=workdir,
                advance=read.advance)
        else:
            lines_out = tm.write_lines(pending, bucketed() if big else in_memory(), newline, ctx.check)
        info = pending.commit()
    except BaseException:
        pending.abort()
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    tm.created(ctx, location, info)
    ctx.progress(done=total, total=total, message="done", force=True)
    return {
        "path": info.path, "files_a": stats_a.files, "files_b": stats_b.files, "lines_a": stats_a.lines_in,
        "lines_b": stats_b.lines_in, "lines_out": lines_out, "matched": counts["matched"],
        "unmatched": counts["unmatched"], "bytes_out": info.size,
        "skipped": (stats_a.skipped + stats_b.skipped)[:50],
        "skipped_count": stats_a.skipped_count + stats_b.skipped_count,
    }


# -- adding to a master file -----------------------------------------------------------------


def _codec_of(encoding: str, sample: bytes) -> str:
    """The codec that writes more lines into a file tm.encoding_of takes for ``encoding``."""
    if encoding == "utf-8-sig":
        return "utf-8"  # the mark is at the start only
    if encoding == "utf-16":
        return "utf-16-be" if sample.startswith(codecs.BOM_UTF16_BE) else "utf-16-le"
    return encoding


class _Recoded:
    """Writes to ``pending``, in ``codec``, what it is given as UTF-8 in pieces of any size."""

    def __init__(self, pending, codec: str):
        self._pending = pending
        self._codec = codec
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def write(self, data: bytes) -> None:
        if text := self._decoder.decode(data):
            self._pending.write(text.encode(self._codec, "replace"))


@register(TEXT_APPEND, access=in_location)
@tm.failing
def append(ctx: JobContext, params: dict) -> dict:
    """The lines of the chosen files that the master file has not got, added at its end."""
    location, adapter = tm.open_location(ctx, params)
    target = normalize(params.get("target") or "")
    if not target:
        raise tm.TextError("", "say which file the lines go into", "bad_target", 400)
    key_spec = params.get("key") or None
    _checked_key(key_spec)
    before = adapter.stat(target)
    if before.kind != "file":
        raise tm.TextError(target, "the master file must be a file", "not_a_file", 400)
    walk_skipped: list[tuple[str, str]] = []
    sources = [f for f in tm.gather(adapter, params.get("paths") or [], tm.extensions_of(params),
                                    bool(params.get("recursive", True)), walk_skipped) if f[0] != target]
    if not sources:
        raise tm.TextError("", "no text file was found to take lines from", "no_text_files")
    handle = adapter.open_read(target)
    try:
        sample = handle.read(tm._SAMPLE)
        encoding = tm.encoding_of(handle)
    finally:
        handle.close()
    if encoding is None:
        raise tm.TextError(target, "the master file is not a text file", "binary", 400)
    # The master's own bytes are copied as they are, whatever it is in: reading it and writing
    # it out again would lose what does not read cleanly (a file put together from several
    # has lines in more than one encoding). The new lines are added in its encoding.
    codec = _codec_of(encoding, sample)
    wide = codec.startswith("utf-16")
    if wide and before.size % 2:
        raise tm.TextError(target, "the master file is not whole UTF-16 text", "binary", 400)
    crlf = "\r\n" in sample[:len(sample) // 2 * 2].decode(codec, "replace") if wide else b"\r\n" in sample
    newline = "\r\n" if crlf else "\n"
    src_total = sum(s for _, s in sources)
    folder = split(target)[0]
    tm.dest_space(adapter, folder, before.size + src_total)
    big = max(before.size, src_total) > tm.MEMORY_LIMIT  # the keys of both are kept
    parallel = textparallel.can_run(ctx, adapter, before.size + src_total)
    if big or parallel:
        tm.tmp_space(ctx, folder, 2 * src_total + before.size // 2)
    ignore_case, trim = bool(params.get("ignore_case")), bool(params.get("trim", True))
    stats_new, stats_master = tm.Stats(), tm.Stats()
    for path, why in walk_skipped:
        stats_new.skip(path, why)
    total = before.size * 2 + src_total
    read = _Reading(ctx, adapter, total, trim)
    key_of = _key_of(key_spec, ignore_case)
    master = [(target, before.size)]
    workdir = tm.workdir_for(ctx, "append")
    counter = {"duplicates": 0}
    pending = adapter.begin_write(target, overwrite=True)
    out = pending if codec == "utf-8" else _Recoded(pending, codec)  # the new lines arrive as UTF-8
    try:
        end, last = "\n".encode(codec), b""
        with adapter.open_read(target) as f:
            while chunk := f.read(1024 * 1024):
                pending.write(chunk)
                read.on_bytes(len(chunk))
                last = (last + chunk)[-len(end):]
                ctx.check()
        if last and last != end:
            pending.write(newline.encode(codec))
        if parallel:
            added, counter["duplicates"] = textparallel.against(
                ctx, adapter, sources, master, stats_new, stats_master, out,
                key={"ignore_case": ignore_case, "dedupe_key": key_spec}, trim=trim, want_in=False, deduping=True,
                newline=newline, workdir=workdir, advance=read.advance)
        else:
            lines = _against(read(sources, stats_new), read(master, stats_master), key_of, key_of, want_in=False,
                             deduping=True, big=big, workdir=workdir,
                             count=tm.bucket_count(max(before.size, src_total)), counter=counter, check=ctx.check)
            added = tm.write_lines(out, lines, newline, ctx.check)
        now = adapter.stat(target)
        if (now.size, now.mtime_ns) != (before.size, before.mtime_ns):
            raise tm.TextError(target, "the master file changed while it was read", "changed", 409)
        if added:
            info = pending.commit()
        else:
            pending.abort()
            info = before
    except BaseException:
        pending.abort()
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    if added:
        tm.created(ctx, location, info)
    ctx.progress(done=total, total=total, message="done", force=True)
    return {
        "path": target, "files": stats_new.files, "lines_in": stats_new.lines_in, "lines_master": stats_master.lines_in,
        "added": added, "already": stats_new.lines_in - added - counter["duplicates"],
        "duplicates": counter["duplicates"], "bytes_before": before.size, "bytes_out": info.size,
        "encoding": encoding, "rewritten": False,  # never any more; kept for those who read it
        "skipped": stats_new.skipped[:50],
        "skipped_count": stats_new.skipped_count,
    }


# -- counting --------------------------------------------------------------------------------


GROUPS = ("line", "column", "domain")


def _value_of(params: dict):
    """What is counted of a line: the line, some of its columns, or its e-mail domain or web
    host; None when the line has none."""
    group = params.get("group") or "line"
    if group == "domain":
        def domain(line: str) -> str | None:
            m = _URL_HOST.match(line) or _EMAIL_DOMAIN.search(line)
            return m.group(1).lower() if m else None
        return domain
    if group == "column":
        spec = params.get("column") or {}
        separator = spec["separator"]
        ranges = tm.parse_fields(spec.get("fields") or "1")

        def column(line: str) -> str | None:
            parts = tm.split_fields(line, separator)
            picked = [part.strip() for first, last in ranges for part in parts[first - 1:last]]
            return separator.join(picked) if any(picked) else None
        return column
    return lambda line: line


def _count(values, ignore_case: bool, counts: dict[bytes, int], texts: dict[bytes, str], every: bool) -> None:
    keep_at = 1 if every else 2  # lines: only repeated ones are kept as text
    for value in values:
        key = tm._key(value, ignore_case)
        n = counts.get(key, 0) + 1
        counts[key] = n
        if n == keep_at:
            texts[key] = value


def _top(counts: dict[bytes, int], texts: dict[bytes, str], top: int, least: int = 2) -> list[tuple[int, str]]:
    return heapq.nlargest(top, ((n, texts[k]) for k, n in counts.items() if n >= least), key=lambda x: x[0])


_EXACT = 64  # counts below this get a file each while saving; the rest are sorted in memory


class _CountTable:
    """Every value and its count, written out most common first, through files by count."""

    def __init__(self, workdir: str):
        self.workdir = workdir
        self.files: dict[int, io.BufferedWriter] = {}

    def add(self, text: str, n: int) -> None:
        slot = n if n < _EXACT else 0
        f = self.files.get(slot)
        if f is None:
            path = os.path.join(self.workdir, f"count-{slot}")
            f = self.files[slot] = open(path, "wb", buffering=256 * 1024)  # noqa: SIM115 (closed by close())
        data = tm._encode(text)
        f.write(tm._LENGTH.pack(n) + tm._LENGTH.pack(len(data)) + data)

    def close(self) -> None:
        for f in self.files.values():
            f.close()

    def rows(self):
        self.close()

        def read(slot):
            path = os.path.join(self.workdir, f"count-{slot}")
            if not os.path.exists(path):
                return
            with open(path, "rb", buffering=1024 * 1024) as f:
                while head := f.read(tm._LENGTH.size):
                    (n,) = tm._LENGTH.unpack(head)
                    (length,) = tm._LENGTH.unpack(f.read(tm._LENGTH.size))
                    yield tm._decode(f.read(length)), n
        yield from sorted(read(0), key=lambda r: -r[1])
        for slot in range(_EXACT - 1, 0, -1):
            yield from read(slot)


@register(TEXT_STATS, access=in_location)
@tm.failing
def count_lines(ctx: JobContext, params: dict) -> dict:
    from .tasks import free_name

    location, adapter = tm.open_location(ctx, params)
    group = params.get("group") or "line"
    if group not in GROUPS:
        raise tm.TextError("", "say what is counted", "bad_mode", 400)
    if group == "column":
        _checked_key(params.get("column"), required=True)
    value_of = _value_of(params)
    grouping = group != "line"
    save = split(normalize(params.get("save") or ""))[1]
    walk_skipped: list[tuple[str, str]] = []
    files = tm.gather(adapter, params.get("paths") or [], tm.extensions_of(params),
                      bool(params.get("recursive", True)), walk_skipped)
    if not files:
        raise tm.TextError("", "no text file was found in what was chosen", "no_text_files")
    total = sum(s for _, s in files)
    dest = ""
    if save:
        dest = tm.folder_of(adapter, split(normalize((params.get("paths") or [""])[0]))[0])
        tm.dest_space(adapter, dest, total)
    if total > tm.MEMORY_LIMIT:
        tm.tmp_space(ctx, "", total * (2 if save else 1))
    ignore_case, trim = bool(params.get("ignore_case")), bool(params.get("trim"))
    top = max(1, min(MAX_TOP, int(params.get("top") or 20)))
    least = 1 if grouping else 2
    stats = tm.Stats()
    for path, why in walk_skipped:
        stats.skip(path, why)
    done = 0
    empty = longest = chars = no_value = 0

    def on_bytes(n: int) -> None:
        nonlocal done
        done += n
        ctx.progress(done=done, total=max(total, done), message=f"{stats.lines_in:,} lines")

    def read():
        nonlocal empty, longest, chars, no_value
        for line in _plain(tm._lines(adapter, files, stats, headers=False, on_bytes=on_bytes, check=ctx.check), trim):
            stats.lines_in += 1
            chars += len(line)
            longest = max(longest, len(line))
            if not line.strip():
                empty += 1
            value = value_of(line)
            if value is None:
                no_value += 1
                continue
            yield value

    distinct = repeated_lines = 0
    best: list[tuple[int, str]] = []
    workdir = tm.workdir_for(ctx, "stats")
    saved = None
    table = None
    groups = None  # set when helper processes did the counting, with this many groups
    try:
        if save:
            os.makedirs(workdir, mode=0o700)
            table = _CountTable(workdir)
        if total <= tm.MEMORY_LIMIT:
            counts: dict[bytes, int] = {}
            texts: dict[bytes, str] = {}
            _count(read(), ignore_case, counts, texts, grouping or bool(save))
            distinct = len(counts)
            repeated_lines = sum(n - 1 for n in counts.values())
            best = _top(counts, texts, top, least)
            if table is not None:
                for key, n in counts.items():
                    table.add(texts[key], n)
        elif textparallel.can_run(ctx, adapter, total):
            got = textparallel.count(
                ctx, adapter, files, stats, what={"group": group, "column": params.get("column")}, trim=trim,
                ignore_case=ignore_case, keep_at=1 if grouping or save else 2, top=top, least=least,
                save=bool(save), workdir=workdir, advance=lambda n, _lines: on_bytes(n))
            empty, longest, chars, no_value = got["empty"], got["longest"], got["chars"], got["no_value"]
            distinct, repeated_lines, best, groups = got["distinct"], got["repeated"], got["best"], got["groups"]
        else:
            count = tm.bucket_count(total)
            os.makedirs(workdir, mode=0o700, exist_ok=True)
            with contextlib.ExitStack() as stack:
                outs = [stack.enter_context(open(os.path.join(workdir, f"in-{i}"), "wb", buffering=1024 * 1024))
                        for i in range(count)]
                for value in read():
                    data = tm._encode(value)
                    key = tm._key(value, ignore_case)
                    outs[int.from_bytes(key[:4], "little") % count].write(tm._LENGTH.pack(len(data)) + data)
            for i in range(count):
                counts, texts = {}, {}
                with open(os.path.join(workdir, f"in-{i}"), "rb", buffering=1024 * 1024) as f:
                    def values(f=f):
                        while head := f.read(tm._LENGTH.size):
                            (length,) = tm._LENGTH.unpack(head)
                            yield tm._decode(f.read(length))
                    _count(values(), ignore_case, counts, texts, grouping or bool(save))
                os.unlink(os.path.join(workdir, f"in-{i}"))
                distinct += len(counts)
                repeated_lines += sum(n - 1 for n in counts.values())
                best = heapq.nlargest(top, [*best, *_top(counts, texts, top, least)], key=lambda x: x[0])
                if table is not None:
                    for key, n in counts.items():
                        table.add(texts[key], n)
                ctx.check()
        if table is not None:
            name = free_name(adapter, dest, save, False)
            pending = adapter.begin_write(join(dest, name))
            try:
                if groups is not None:
                    textparallel.write_counts(workdir, groups, pending, ctx.check)
                else:
                    tm.write_lines(pending, (f"{text}\t{n}" for text, n in table.rows()), "\n", ctx.check)
                info = pending.commit()
            except BaseException:
                pending.abort()
                raise
            tm.created(ctx, location, info)
            saved = info.path
    finally:
        if table is not None:
            table.close()
        shutil.rmtree(workdir, ignore_errors=True)
    ctx.progress(done=total, total=total, message="done", force=True)
    return {
        "files": stats.files, "bytes": done, "lines": stats.lines_in, "empty": empty, "distinct": distinct,
        "repeated": repeated_lines, "longest": longest, "group": group, "no_value": no_value, "saved": saved,
        "average": round(chars / stats.lines_in, 1) if stats.lines_in else 0,
        "top": [[text[:300], n] for n, text in best], "encodings": stats.encodings,
        "skipped": stats.skipped, "skipped_count": stats.skipped_count,
    }



# -- finding the structure of lines ----------------------------------------------------------

DETECT_LINES = 5000  # lines read to find the structure
DETECT_BYTES = 8 * 1024 * 1024
DETECT_SEPARATORS = ("----", "|", "\t", ";", "；", ",", "，", ":", "：", " ")
DETECT_SHARE = 0.6  # lines that must have the structure for it to count as found
# When every column is plain text (words of a sentence look like that too), found on its
# own only with this many; never with spaces, which any sentence has.
DETECT_SHARE_TEXT = 0.9
DETECT_SHARE_CHOSEN = 0.2  # with the separator chosen by hand, whose share is shown
# Text has these hardly ever, so DETECT_SHARE is enough with them even in columns of text.
_CLEAR = {"----", "|", "\t", "｜", "||", "::", "##", "@@", "$$", "&&", "^^"}
# In web addresses, dates and passwords too: tried when none of the others is found.
_DASH = " - "
_LAST_SEPARATORS = ("｜", "#", "=", "/", "~", "^", "*", "&", "\\", "、", _DASH)
# Signs one after the other, such as "---", "||", "=>" or "#|#", are tried when many lines have them.
_SIGNS = re.compile(r"[-|:=~*#/\\&+^@$%<>｜：—]{2,20}")
_ARROWS = {"->", "=>", "-->", "==>", "<>"}
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://")
# A file with more than can be looked at is read in three places, its start, its middle and its
# end (a third of the lines and of the bytes from each), so that a header, notes or lines of
# another kind at its start do not decide its structure alone.
_WHOLE = 1024 * 1024  # a file no bigger than this (and than the bytes left) is read whole
_CHUNK = 32 * 1024  # read of a part at first; four times more each time it holds too few lines
_LINE_END = re.compile(r"\r\n|\r|\n")  # the line ends io.TextIOWrapper(newline=None) knows
_LINE_END_BYTES = re.compile(rb"\r\n|\r|\n")
_TYPE_ROWS = 500  # fitting lines the types are guessed from
# Column types guessed, the first that most values have.
_GUESSES = ("email", "url", "address", "ipv4", "date", "mobile_cn", "integer", "number", "phone")


def guess_type(values: list[str]) -> str:
    values = [v.strip() for v in values if v.strip()]
    if not values:
        return "text"
    for fmt in _GUESSES:
        rx = tm.FORMATS[fmt]
        if sum(tm._value_ok(v, fmt, rx) for v in values) >= 0.8 * len(values):
            return fmt
    return "text"


def _shape(lines: list[str], separator: str) -> dict:
    counts: dict[int, int] = {}
    for line in lines:
        fields = tm.split_fields(line, separator)
        n = len(fields)
        if n < 2 or any(fields):  # not a ruler ("--------")
            counts[n] = counts.get(n, 0) + 1
    columns, matching = max(((n, c) for n, c in counts.items() if n >= 2), key=lambda x: (x[1], x[0]),
                            default=(1, 0))
    return {"separator": separator, "columns": columns, "matching": matching,
            "share": round(matching / len(lines), 4) if lines else 0.0}


def _thirds(count: int) -> tuple[int, int, int]:
    """``count`` shared out between a start, a middle and an end, the start first."""
    third, extra = divmod(count, 3)
    return third + (extra > 0), third + (extra > 1), third


def spread(rows: list, wanted: int) -> list:
    """``rows``, or when there are more than ``wanted``, that many of them: about a third
    each from their start, their middle and their end, in their order."""
    if len(rows) <= wanted:
        return rows
    head, middle, tail = _thirds(wanted)
    at = (len(rows) - middle) // 2
    return rows[:head] + rows[at:at + middle] + rows[len(rows) - tail:]


def _rows(lines: list[str]) -> list[str]:
    """The ``lines`` that are not empty, stripped."""
    return [line for line in (part.strip() for part in lines) if line]


def _part(handle, size: int, width: int, where: str, want: int, codec: str, unit: int) -> tuple[list[str], int]:
    """Up to ``want`` whole lines of a file of ``size`` bytes, from at most ``width`` bytes
    of its start, around its middle or of its end (``where``); and how many bytes they took.
    A little is read first, more only while that holds too few lines. ``unit``: the bytes of
    a code unit (2 in UTF-16), which every offset is a multiple of."""
    got = min(width, _CHUNK)
    while True:
        at = 0 if where == "start" else size - got if where == "end" else (size - got) // 2
        at -= at % unit
        # One code unit before ``at`` too: when it is a line end, the line at ``at`` is whole.
        lead = min(at, unit)
        handle.seek(at - lead)
        data = handle.read(got + lead)
        cut_start, cut_end = at > 0, at - lead + len(data) < size
        if unit == 1:
            # In UTF-8 and GB18030 a line end is a byte no other character has, so cutting
            # there before decoding never splits a character.
            if cut_start:
                m = _LINE_END_BYTES.search(data)
                data = data[m.end():] if m else b""
            if cut_end:
                data = data[:max(data.rfind(b"\n"), data.rfind(b"\r"), 0)]
            rows = _rows(tm.decode_lines(data, codec))
        else:
            text = data.decode(codec, errors="replace")
            if cut_start:
                m = _LINE_END.search(text)
                text = text[m.end():] if m else ""
            if cut_end:
                text = text[:max(text.rfind("\n"), text.rfind("\r"), 0)]
            rows = _rows(_LINE_END.split(text))
        if len(rows) >= want or got >= width:
            break
        got = min(width, got * 4)
    if len(rows) > want:
        start = 0 if where == "start" else len(rows) - want if where == "end" else (len(rows) - want) // 2
        rows = rows[start:start + want]
    return rows, got


def _file_lines(handle, encoding: str, wanted: int, budget: int) -> tuple[list[str], int]:
    """Up to ``wanted`` lines of an open file, from at most ``budget`` of its bytes: all of
    them when it is small, else as many from its start, its middle and its end (spread);
    and how many bytes were looked at."""
    size = handle.seek(0, io.SEEK_END)
    handle.seek(0)
    if size <= min(budget, _WHOLE):
        data = handle.read()
        lines = _LINE_END.split(data.decode(encoding, "replace")) if encoding.startswith("utf-16") else \
            tm.decode_lines(data, encoding)
        return spread(_rows(lines), wanted), size
    # Past its start a file has no byte order mark: what the middle and the end are read as.
    later, unit = encoding, 1
    if encoding == "utf-8-sig":
        later = "utf-8"
    elif encoding == "utf-16":
        later, unit = ("utf-16-le" if handle.read(2) == codecs.BOM_UTF16_LE else "utf-16-be"), 2
    elif encoding.startswith("utf-16"):
        unit = 2
    width = min(budget, size) // 3 // unit * unit
    lines: list[str] = []
    used = 0
    for where, want in zip(("start", "middle", "end"), _thirds(wanted), strict=True):
        if want and width:
            rows, read = _part(handle, size, width, where, want, encoding if where == "start" else later, unit)
            lines.extend(rows)
            used += read
    return lines, used


def _sample(adapter, files: list[tuple[str, int]], stats, max_lines: int, max_bytes: int) -> list[list[str]]:
    """The lines looked at to find the structure of ``files``, those of each file by itself:
    all get the same share of the lines and bytes, and what the small ones do not need goes to
    the bigger ones; of each from its start, middle and end (_file_lines)."""
    found: list[list[str]] = [[] for _ in files]
    lines_left, budget = max_lines, max_bytes
    by_size = sorted(range(len(files)), key=lambda i: files[i][1])
    for done, i in enumerate(by_size):
        path, rest = files[i][0], len(files) - done
        if not lines_left or budget <= 0:
            break
        try:
            handle = adapter.open_read(path)
        except StorageError as exc:
            stats.skip(path, exc.code or "unreadable")
            continue
        try:
            encoding = tm.encoding_of(handle)
            if encoding is None:
                stats.skip(path, "binary")
                continue
            stats.files += 1
            stats.encodings[encoding] = stats.encodings.get(encoding, 0) + 1
            found[i], used = _file_lines(handle, encoding, -(-lines_left // rest), -(-budget // rest))
        finally:
            handle.close()
        lines_left -= len(found[i])
        budget -= used
    return found


def _separators(lines: list[str]) -> list[str]:
    """What to try by itself: the usual separators and signs one after the other that many of
    ``lines`` have, without the ones that are only a part of those ("|" when it is "||")."""
    count: dict[str, int] = {}
    for line in lines:
        for run in set(_SIGNS.findall(_SCHEME.sub("", line))):
            if len(set(run)) == 1 or run in _ARROWS or (len(run) > 2 and run == run[::-1]):
                count[run] = count.get(run, 0) + 1
    runs = [run for run, n in sorted(count.items(), key=lambda x: -x[1])[:5] if n >= 0.2 * len(lines)]
    tried = list(DETECT_SEPARATORS)
    if sum(_DASH in line for line in lines) >= DETECT_SHARE * len(lines):  # "a - b": not the spaces
        tried[tried.index(" ")] = _DASH
    for run in runs:
        having = [line.replace(run, "\0") for line in lines if run in line]
        for part in [t for t in tried if t in run and t != run]:
            if sum(part in line for line in having) < 0.2 * len(having):
                tried.remove(part)
        if run not in tried:
            tried.append(run)
    return tried


def _column_types(lines: list[str], shape: dict) -> list[str]:
    columns, separator = shape["columns"], shape["separator"]
    fitting = [row for row in (tm.split_fields(line, separator) for line in lines)
               if len(row) == columns and any(row)]
    typed = spread(fitting, _TYPE_ROWS)
    return [guess_type([row[i] for row in typed]) for i in range(columns)]


def _marker_values(lines: list[str], shape: dict) -> set[str]:
    """Separator tokens repeatedly found by themselves as a column value."""
    columns, separator = shape["columns"], shape["separator"]
    markers = {marker.strip() for marker in (*DETECT_SEPARATORS, *_CLEAR, *_LAST_SEPARATORS) if marker.strip()}
    fitting = [row for row in (tm.split_fields(line, separator) for line in lines)
               if len(row) == columns and any(row)]
    if not fitting:
        return set()
    found = set()
    for i in range(columns):
        values = [row[i].strip() for row in fitting]
        common, count = Counter(values).most_common(1)[0]
        if common in markers and count >= 0.8 * len(values):
            found.add(common)
    return found


def _best(tried: list[dict], lines: list[str] | None = None) -> dict | None:
    if not tried:
        return None
    top = max(t["share"] for t in tried)
    near = [t for t in tried if t["share"] >= top - 0.05]
    if any(t["separator"] in _CLEAR for t in near):  # "a|two words": not the space
        near = [t for t in near if t["separator"] != " "]
    # Of the separators about as good as the best, the one giving the most columns
    # ("https://a.com|user|pw" has one ":" in every line too, but "|" gives 3 columns).
    best = max(near, key=lambda t: (t["columns"], t["share"]))
    if lines is None:
        return best
    markers = _marker_values(lines, best)
    if not markers:
        return best
    # A space split of "left | right" creates a column containing only "|". If the pipe is
    # also part of some values, its match share can be lower than the space split. In that
    # case prefer the pipe split when it still matches most rows.
    alternatives = [t for t in tried if t is not best and t["share"] >= DETECT_SHARE
                    and not _marker_values(lines, t)]
    exact = [t for t in alternatives if t["separator"] in markers]
    if exact:
        return max(exact, key=lambda t: (t["share"], t["columns"]))
    # Otherwise prefer a plausible typed split that removes the standalone marker column.
    best_types = _column_types(lines, best)
    best_rate = sum(t != "text" for t in best_types) / len(best_types)
    scored = []
    for shape in alternatives:
        types = _column_types(lines, shape)
        rate = sum(t != "text" for t in types) / len(types)
        if rate > best_rate:
            scored.append(((rate, sum(t != "text" for t in types), shape["share"], shape["columns"]), shape))
    return max(scored, key=lambda item: item[0])[1] if scored else best


def _judged(lines: list[str], shape: dict, last: bool = False) -> dict:
    """``shape`` with its columns' types, some lines split up, and whether it counts as found
    by itself: enough lines have it, and more must when it might be ordinary text."""
    separator, columns = shape["separator"], shape["columns"]
    # The types and the examples come from all over the lines too, not only their start.
    fitting = [row for row in (tm.split_fields(line, separator) for line in lines)
               if len(row) == columns and any(row)]
    types = _column_types(lines, shape)
    plain = all(t == "text" for t in types)
    if last:
        needed = 2.0 if plain else DETECT_SHARE_TEXT
    elif not plain or separator in _CLEAR or (len(separator) > 2 and separator != _DASH):
        needed = DETECT_SHARE
    else:
        needed = 2.0 if separator == " " else DETECT_SHARE_TEXT
    found = shape["share"] >= needed
    return {**shape, "types": types, "found": found, "unsure": shape["share"] >= DETECT_SHARE and not found,
            "samples": [[part[:200] for part in row] for row in spread(fitting, 5)]}


def _find(lines: list[str]) -> tuple[dict | None, list[dict]]:
    """The structure of ``lines`` found by itself (_judged; None when no separator is in
    them), and all that were tried."""
    tried = [t for t in (_shape(lines, sep) for sep in _separators(lines)) if t["matching"]]
    best = _best(tried, lines)
    judged = _judged(lines, best) if best else None
    if judged and judged["found"]:
        return judged, tried
    # A list of addresses or dates has no columns.
    if lines and guess_type(spread(lines, _TYPE_ROWS)) == "text":
        more = [t for t in (_shape(lines, sep) for sep in _LAST_SEPARATORS) if t["matching"]]
        other = _best(more)
        tried += more
        if other and (judged is None or other["share"] > judged["share"] or not judged["unsure"]):
            second = _judged(lines, other, last=True)
            if second["found"] or judged is None or (second["unsure"] and not judged["unsure"]):
                judged = second
    return judged, tried


def detect_structure(adapter, files: list[tuple[str, int]], separator: str | None = None, *,
                     max_lines: int = DETECT_LINES, max_bytes: int = DETECT_BYTES,
                     enough: float = DETECT_SHARE_CHOSEN) -> dict:
    """The separator and number of columns most of the lines looked at of ``files`` have (some
    of each file, of a bigger one from its start, its middle and its end: _sample), how many
    lines have them, some of them split up and a guess of each column's type. With
    ``separator`` only that one is tried, and found when ``enough`` lines fit. ``found`` is
    False when too few lines fit, and (``unsure``) when they might be ordinary text.
    ``others``: the files that have another structure of their own."""
    stats = tm.Stats()
    sampled = _sample(adapter, files, stats, max_lines, max_bytes)
    lines = [line for part in sampled for line in part]
    if separator:
        shape = _shape(lines, separator)
        tried = [shape] if shape["matching"] else []
        best = _judged(lines, shape) if tried else None
        if best:
            best.update(found=best["share"] >= enough, unsure=False)
    else:
        best, tried = _find(lines)
    out: dict = {"lines": len(lines), "files": stats.files, "skipped": stats.skipped[:20],
                 "candidates": sorted(tried, key=lambda t: -t["share"])[:5], "found": False,
                 "separator": None, "columns": 0, "matching": 0, "share": 0.0, "samples": [], "types": [],
                 "unsure": False, "others": 0, "other_names": []}
    if best is None:
        return out
    out.update(best)
    if stats.files > 1 and not separator:
        others = []
        for (path, _size), part in zip(files, sampled, strict=True):
            own = _find(part)[0] if part else None
            if own and own["found"] and (own["separator"], own["columns"]) != (best["separator"], best["columns"]):
                others.append(path)
        out.update(others=len(others), other_names=others[:5])
    return out


EACH_LINES = 500  # lines read of each file to find its own structure
EACH_BYTES = 256 * 1024
EACH_FILES = 300  # files whose structures are shown before a job (the job finds them all)


def detect_one(adapter, path: str, size: int, separator: str | None = None) -> dict:
    """detect_structure of one file, from fewer of its lines (of its start, middle and end):
    what a job checks it against when every file has a structure of its own."""
    return detect_structure(adapter, [(path, size)], separator, max_lines=EACH_LINES, max_bytes=EACH_BYTES,
                            enough=DETECT_SHARE)


def detect_each(adapter, files: list[tuple[str, int]], separator: str | None = None, more: bool = False) -> dict:
    """The structure of each of ``files`` (detect_one), put together: the files of each
    separator and number of columns (most files first), some of their lines split up, and the
    files where none was found. ``more``: there are more files than these."""
    groups: dict[tuple[str, int], dict] = {}
    none: list[str] = []
    skipped: list[list[str]] = []
    for path, size in files:
        try:
            found = detect_one(adapter, path, size, separator)
        except tm.StorageError as exc:
            skipped.append([path, exc.code or "unreadable"])
            continue
        if found["skipped"] and not found["files"]:
            skipped.extend([p, why] for p, why in found["skipped"])
            continue
        if not found["found"]:
            none.append(path)
            continue
        group = groups.setdefault((found["separator"], found["columns"]), {
            "separator": found["separator"], "columns": found["columns"], "files": 0, "lines": 0, "matching": 0,
            "types": found["types"], "samples": found["samples"][:3], "names": []})
        group["files"] += 1
        group["lines"] += found["lines"]
        group["matching"] += found["matching"]
        if len(group["names"]) < 3:
            group["names"].append(path)
    shown = sorted(groups.values(), key=lambda g: (-g["files"], -g["matching"]))
    for g in shown:
        g["share"] = round(g["matching"] / g["lines"], 4) if g["lines"] else 0.0
    return {"each": True, "found": bool(shown), "groups": shown, "checked": len(files), "more": more,
            "none": len(none), "none_names": none[:5], "skipped": skipped[:20]}
