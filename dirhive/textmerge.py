# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Merging text files into one and tidying their lines (a job).

params: {"location_id", "paths": [...], "dest": folder, "name": file name,
         "recursive": bool, "extensions": ["txt", ...] (for folders; "*" for every file),
         "trim": bool, "column": {"separator", "fields"} | None,
         "replace": [{"find", "to", "regex", "ignore_case"}, ...],
         "filter": {"mode": "keep" | "drop", "words": [...], "regex", "ignore_case"} | None,
         "min_length": int | None, "max_length": int | None, "length_rest": file name | None,
         "drop_empty": bool, "trash_sources": bool,
         "by_length": bool, "length_suffix": "-{n}", "other_suffix": "-other",
         "case": "none" | "upper" | "lower",
         "check": {"format", "pattern", "separator", "fields", "keep": "valid" | "invalid"} | None,
         "structure": {"separator", "columns", "mode": "keep" | "drop", "types": [format | None],
                       "out": separator | None}
                    | {"each": True, "separator": separator | None, "mode", "typed": bool, "out"} | None,
         "dedupe": bool, "dedupe_key": {"separator", "fields"} | None, "keep": "first" | "last",
         "each": bool, "each_mode": "new" | "replace", "name_suffix": str,
         "ignore_case": bool, "sort": "none" | "asc" | "desc" | "shuffle",
         "sort_numeric": bool, "prefix": str, "suffix": str, "headers": bool, "newline": "lf" | "crlf"}

Files are read in the order given (a folder's files sorted by path), each decoded on its
own (UTF-16 with a byte order mark, otherwise UTF-8 or GB18030, whichever most lines of its
start, middle and end are in; a line that is not in it is read in the other), and written as UTF-8 into a
new file: nothing is ever replaced, a taken name gets a number. Each line goes through the
steps in the order listed above: trimmed, kept or dropped by its structure (``structure``:
exactly that many columns of that separator, of those types; with "out" the columns of a line kept
are joined by that separator instead; with "each" every file's own structure is found first, from
lines of its start, middle and end, as texttools.detect_one finds it, and a file with none is skipped and kept as
it is), checked (``check``: the chosen columns of the
line as read, or the whole line, must have a format such as an e-mail address; the lines
that fail are dropped, or with "keep": "invalid" only they are kept), cut down to some of its columns, find and
replace, made upper or lower case, kept or dropped by words, by length, empty lines
dropped, repeats removed (the first copy is kept, or the last; with ``dedupe_key`` a line is a repeat when those columns
are, and is kept whole); at the end, if asked, everything is
sorted or shuffled, and each line written gets ``prefix`` before it and ``suffix`` after
it. With ``headers`` each file starts with a "==> path <==" line, which no step touches
(there are none when sorting or shuffling).

With ``length_rest`` the lines dropped for their length are not lost: a second pass over
the files keeps only those (every other step the same: repeats removed among them, sorted,
and so on) and writes them to a second new file of that name, next to the first.

With ``by_length`` the result is not one file but one per line length: "stem" +
``length_suffix`` (its "{n}" the length) + ext. ``min_length`` and ``max_length`` then drop
nothing: the lines outside them go together to "stem" + ``other_suffix`` + ext, and so do
the lengths beyond the MAX_LENGTHS with the most lines. It works with ``each`` too (both
lengths are needed then, at most MAX_SPAN apart, as every file makes its own set).

With ``trash_sources`` the files merged go to the trash once the new file (or both) is
written. A file that could not be read, or that changed meanwhile, stays where it is; and
all of them stay when not one line was written.

With ``each`` every file is tidied on its own instead: into a new file next to it named
"stem" + ``name_suffix`` + ext ("each_mode": "new"), or in its place, the original going to
the trash ("replace"; the new file is written out of sight first). A file that cannot be read, or
that has no line left (none fit), is skipped and listed with its original untouched; the
others go on.

Small inputs are deduplicated and sorted in memory. Larger ones are spread over bucket
files by a hash of each line, each bucket is deduplicated on its own and the buckets are
merged back in the original order; sorting goes through sorted runs merged at the end and
shuffling through bucket files each line goes to at random, so memory stays bounded
whatever the size. When helper processes can be used (textparallel.py), large inputs go
there instead: the same steps on pieces of the files at once, the same file written.
texttools.py builds splitting, comparing and counting on the same pieces.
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
from .jobs import JobCancelled, JobContext, JobInterrupted, register
from .models import Location
from .paths import join, normalize, split
from .storage import adapter_for
from .storage.base import EntryInfo, StorageAdapter, StorageError

log = logging.getLogger("dirhive.textmerge")

# A web address at the very start of a line. Kept whole when a line is split by ":", so the
# scheme's "://" and a ":port" are not taken as separators — credential dumps are usually
# "url:user:password", and about half the URLs carry a scheme or a port.
_URL_PREFIX = re.compile(r"[a-z][a-z0-9+.\-]*://[^\s:/?#]+(?::\d+)?", re.I)


def split_fields(line: str, separator: str) -> list[str]:
    """``line`` split by ``separator`` into columns. With ":" a leading web address keeps its
    own colons: "https://a.com:8443/p:user:pw" becomes ["https://a.com:8443/p", "user", "pw"].
    The address runs to the first ":" after it (its path is kept, a path with a ":" is rare)."""
    if separator != ":" or "://" not in line:
        return line.split(separator)
    m = _URL_PREFIX.match(line)
    if m is None:
        return line.split(":")
    head, found, tail = line[m.end():].partition(":")
    url = line[:m.end()] + head
    return [url, *tail.split(":")] if found else [url]

TEXT_MERGE = "text_merge"
MAX_FILES = 100_000
MAX_LENGTHS = 200  # files of one length each made from one result (by_length)
MAX_SPAN = 100  # with each, the longest length is at most this much above the shortest
MEMORY_LIMIT = 64 * 1024 * 1024  # bytes of input handled in memory; more goes through bucket files
BUCKET_BYTES = 32 * 1024 * 1024  # input bytes per bucket (or sorted run), roughly
MAX_BUCKETS = 256
MAX_RUNS = 1000  # sorted runs merged at once
MAX_REPLACE = 20
MAX_WORDS = 200
MAX_PATTERN = 1000
CASES = ("none", "upper", "lower")
SORTS = ("none", "asc", "desc", "shuffle")
_SAMPLE = 64 * 1024  # bytes of a file's start, middle and end its encoding is told from
_READ = 1024 * 1024
_RECORD = struct.Struct("<QBI")  # sequence number, 1 for a header line, length of the UTF-8 bytes
_LENGTH = struct.Struct("<I")
_NUMBER = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")
_FIELDS = re.compile(r"^\s*(\d+)?\s*(-)?\s*(\d+)?\s*$")


class TextError(StorageError):
    def __init__(self, path: str, message: str, code: str, status: int = 422):
        super().__init__(path, message, code=code, status=status)


_BAD = "\N{REPLACEMENT CHARACTER}"
_WIDE = re.compile("[\u0800-\U0010ffff]")  # three bytes or more in UTF-8
# What a line of a GB18030 file has when it is UTF-8 after all: a few GB18030 characters may
# be UTF-8 by chance, but hardly ever two characters of three bytes.
_TWO_WIDE = re.compile("[\u0800-\U0010ffff].*[\u0800-\U0010ffff]", re.S)
_ESCAPED = re.compile("[\udc80-\udcff]")  # a byte that is not UTF-8, decoded with "surrogateescape"


def _split_raw(data: bytes) -> list[bytes]:
    """The lines of ``data`` (UTF-8 or GB18030, where a line end is never part of another
    character) without their ends, as io.TextIOWrapper(newline=None) cuts them."""
    if b"\r" in data:
        data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    lines = data.split(b"\n")
    if not lines[-1]:
        lines.pop()
    return lines


def _is_utf8(text: str, bad: int) -> bool:
    """Whether a line is UTF-8 with ``bad`` characters damaged, going by what it reads as in
    UTF-8. Two bytes of GB18030 are often a character there by chance, three hardly ever, so
    those count four times as much."""
    beyond = len(text) - len(text.encode("ascii", "ignore"))
    wide = len(_WIDE.findall(text))
    return 4 * (wide - bad) + beyond - wide > 4 * bad


def _votes(lines: list[bytes]) -> tuple[int, int]:
    """How many of ``lines`` read as UTF-8 and how many do not; those of plain ASCII, which
    are the same in both encodings, count for neither."""
    utf8 = other = 0
    for raw in lines:
        if raw.isascii():
            continue
        text, _ = codecs.utf_8_decode(raw, "replace", False)  # without a character cut at the end
        bad = text.count(_BAD)
        if not bad or _is_utf8(text, bad):
            utf8 += not text.isascii()
        else:
            other += 1
    return utf8, other


def detect_encoding(sample: bytes, *more: bytes) -> str | None:
    """The encoding of a file starting with ``sample``, or None when it looks binary. Without
    a byte order mark it is the one most lines are in, of the sample and of the pieces from
    further on (``more``, whose first and last lines may be cut): a file may start with
    ASCII only, or have a wrong byte in a line or two."""
    if sample.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    if b"\0" in sample:
        return None
    utf8, other = _votes(_split_raw(sample))
    for piece in more:
        u, o = _votes(_split_raw(piece)[1:-1])
        utf8, other = utf8 + u, other + o
    return "gb18030" if other > utf8 else "utf-8"


def encoding_of(handle) -> str | None:
    """detect_encoding of an open file, from its start, its middle and its end; the handle is
    left at the start."""
    size = handle.seek(0, io.SEEK_END)
    handle.seek(0)
    pieces = [handle.read(_SAMPLE)]
    if size > _SAMPLE:
        for at in ((size - _SAMPLE) // 2, size - _SAMPLE):
            handle.seek(at)
            pieces.append(handle.read(_SAMPLE))
    handle.seek(0)
    return detect_encoding(*pieces)


def line_text(raw: bytes, encoding: str) -> str:
    """One line of a file most of whose lines are in ``encoding`` ("utf-8" or "gb18030"). A
    line that is not is read in the other one, as files put together from several are; and
    one with bytes wrong in both, in the one that leaves the fewest characters unread."""
    if raw.isascii():
        return raw.decode("ascii")
    try:
        text = raw.decode("utf-8")
        if encoding == "utf-8" or _TWO_WIDE.search(text):
            return text
    except UnicodeDecodeError:
        pass
    if encoding == "gb18030":
        try:
            return raw.decode("gb18030")
        except UnicodeDecodeError:
            pass
    text = raw.decode("utf-8", "replace")
    bad = text.count(_BAD)
    if _is_utf8(text, bad):
        return text
    other = raw.decode("gb18030", "replace")
    worse = other.count(_BAD)
    if worse == bad:
        return text if encoding == "utf-8" else other
    return text if bad < worse else other


def _split_text(text: str) -> list[str]:
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if not lines[-1]:
        lines.pop()
    return lines


def decode_lines(data: bytes, encoding: str) -> list[str]:
    """The lines of a piece of a file made of whole lines, without their ends; ``encoding``
    as detect_encoding gives it for the file (or "utf-16-le"/"-be" past its start). In UTF-8
    and GB18030 each line is what line_text makes of it."""
    if encoding.startswith("utf-16"):
        return _split_text(data.decode(encoding, "replace"))
    if encoding == "utf-8-sig":
        data, encoding = data.removeprefix(codecs.BOM_UTF8), "utf-8"
    # The whole piece at once, and one line at a time only where that does not do.
    try:
        lines = _split_text(data.decode("ascii" if data.isascii() else encoding))
    except UnicodeDecodeError:
        if encoding == "gb18030":
            return [line_text(raw, encoding) for raw in _split_raw(data)]
        return [line_text(line.encode("utf-8", "surrogateescape"), encoding) if _ESCAPED.search(line) else line
                for line in _split_text(data.decode("utf-8", "surrogateescape"))]
    if encoding == "gb18030" and not data.isascii():
        also = _split_text(data.decode("utf-8", "surrogateescape"))
        return [line if line.isascii() or _ESCAPED.search(utf8) or not _TWO_WIDE.search(utf8) else utf8
                for line, utf8 in zip(lines, also, strict=True)]
    return lines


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
    structure: int = 0  # lines dropped by the structure step
    invalid: int = 0  # lines dropped by the format check
    skipped: list[list[str]] = field(default_factory=list)
    skipped_count: int = 0
    skipped_why: dict[str, int] = field(default_factory=dict)  # how many files were skipped, by why
    encodings: dict[str, int] = field(default_factory=dict)
    unread: set[str] = field(default_factory=set)  # every path skipped, not only the first 50
    # Into one file: each file's lines and how many of them the structure step dropped.
    fits: dict[str, list[int]] = field(default_factory=dict)

    def skip(self, path: str, why: str) -> None:
        self.skipped_count += 1
        self.skipped_why[why] = self.skipped_why.get(why, 0) + 1
        self.unread.add(path)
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


def _whole_lines(handle, on_bytes):
    """The rest of a file (UTF-8 or GB18030) in pieces of about a megabyte, each ending with a
    line end; one line longer than that is a piece of its own."""
    parts: list[bytes] = []
    while data := handle.read(_READ):
        on_bytes(len(data))
        # A "\r" at the very end may be half of a "\r\n": left for the next piece.
        cut = max(data.rfind(b"\n"), data.rfind(b"\r", 0, len(data) - 1)) + 1
        if cut:
            yield b"".join((*parts, data[:cut]))
            parts.clear()
        if cut < len(data):
            parts.append(data[cut:])
    if parts:
        yield b"".join(parts)


def _lines(adapter: StorageAdapter, files: list[tuple[str, int]], stats: Stats, *, headers: bool,
           on_bytes, check, on_file=None):
    """(is_header, line) for every line of every file, without its line ending; ``on_file`` is
    told the path of each file read, before its lines."""
    for path, _size in files:
        try:
            handle = adapter.open_read(path)
        except StorageError as exc:
            stats.skip(path, exc.code or "unreadable")
            continue
        try:
            encoding = encoding_of(handle)
            if encoding is None:
                stats.skip(path, "binary")
                continue
            stats.files += 1
            stats.encodings[encoding] = stats.encodings.get(encoding, 0) + 1
            if on_file is not None:
                on_file(path)
            if headers:
                yield True, f"==> {path} <=="
            if encoding == "utf-16":
                reader = io.TextIOWrapper(counted(handle, on_bytes), encoding=encoding, errors="replace", newline=None)
                for count, line in enumerate(reader):
                    if count % 50_000 == 0:
                        check()
                    yield False, line[:-1] if line.endswith("\n") else line
                continue
            for data in _whole_lines(handle, on_bytes):
                check()
                for line in decode_lines(data, encoding):
                    yield False, line
                encoding = "utf-8" if encoding == "utf-8-sig" else encoding  # the mark is only at the start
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

# Formats a column (or the line) can be checked against: the whole value must match.
FORMATS = {
    "email": re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
                        r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,63}"),
    "phone": re.compile(r"\+?[0-9(][0-9 ()-]{5,22}[0-9]"),  # 7 to 15 digits, checked below
    "mobile_cn": re.compile(r"(?:\+?86[ -]?)?1[3-9][0-9]{9}"),
    "integer": re.compile(r"[-+]?[0-9]+"),
    "number": re.compile(r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?"),
    "url": re.compile(r"https?://[^\s/?#]+\.[^\s/?#]+(?:[/?#]\S*)?", re.I),
    "ipv4": re.compile(r"(?:(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])\.){3}"
                       r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"),
    "date": re.compile(r"([0-9]{4})[-/.]([0-9]{1,2})[-/.]([0-9]{1,2})"),
    "hex": re.compile(r"(?:0x)?[0-9A-Fa-f]+"),
    "letters_digits": re.compile(r"[A-Za-z0-9]+"),
    # Any address: with a scheme ("android://...", "https://..."), or a bare domain or IP
    # with an optional port and path ("www.a.com/login", "10.0.0.1:8080").
    "address": re.compile(r"(?:[a-z][a-z0-9+.-]*://\S+|(?:(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}"
                          r"|[0-9]{1,3}(?:\.[0-9]{1,3}){3})(?::[0-9]{1,5})?(?:[/?#]\S*)?)", re.I),
}


def _value_ok(value: str, fmt: str, rx: re.Pattern) -> bool:
    m = rx.fullmatch(value)
    if m is None:
        return False
    if fmt == "phone":
        return 7 <= sum(c.isdigit() for c in value) <= 15
    if fmt == "date":
        import datetime

        try:
            datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return False
    return True


def structure_check(spec):
    """A function telling whether a line is to be kept by ``spec`` ({"separator", "columns",
    "mode": "keep" | "drop", "types"}): a line has the structure when it splits into exactly
    ``columns`` columns, each of the format in ``types`` (None or "text": anything). "keep"
    keeps only those lines, "drop" removes them."""
    if not spec:
        return None
    separator, columns = spec["separator"], int(spec["columns"])
    checks = [(i, fmt, FORMATS[fmt]) for i, fmt in enumerate(spec.get("types") or []) if fmt and fmt != "text"]

    def fits(line: str) -> bool:
        parts = split_fields(line, separator)
        if len(parts) != columns:
            return False
        return all(_value_ok(parts[i].strip(), fmt, rx) for i, fmt, rx in checks)

    keep = (spec.get("mode") or "keep") == "keep"
    return lambda line: fits(line) == keep


def format_check(spec):
    """A function telling whether a line passes ``spec`` ({"format", "pattern", "separator",
    "fields", "keep"}): every chosen column (or the whole line) must have the format. A line
    without the columns fails."""
    if not spec:
        return None
    fmt = spec.get("format")
    rx = re.compile(spec.get("pattern") or "") if fmt == "regex" else FORMATS[fmt]
    separator = spec.get("separator") or None
    ranges = parse_fields(spec.get("fields") or "1") if separator else None

    def ok(line: str) -> bool:
        if ranges is None:
            values = [line.strip()]
        else:
            parts = split_fields(line, separator)
            if any(len(parts) < (last or first) for first, last in ranges):
                return False  # a column asked for is missing
            values = [part.strip() for first, last in ranges for part in parts[first - 1:last]]
        return all(_value_ok(v, fmt, rx) for v in values)

    want_valid = (spec.get("keep") or "valid") == "valid"
    return lambda line: ok(line) == want_valid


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
    if params.get("length_rest") is not None:
        if low is None and high is None:
            raise ValueError("the lines of another length go to a file only with a shortest or longest length")
        if params.get("each"):
            raise ValueError("the lines of another length go to a file only when merging into one file")
    key = params.get("dedupe_key")
    if key:
        if not key.get("separator"):
            raise ValueError("a key column needs a separator")
        parse_fields(key.get("fields") or "")
    check = params.get("check")
    if check:
        if check.get("format") not in (*FORMATS, "regex"):
            raise ValueError("unknown format")
        if (check.get("keep") or "valid") not in ("valid", "invalid"):
            raise ValueError("keep the valid lines or the others")
        if check.get("format") == "regex":
            pattern = check.get("pattern") or ""
            if not pattern or len(pattern) > MAX_PATTERN:
                raise ValueError("give a regular expression")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"not a regular expression: {exc}") from exc
        if check.get("separator"):
            parse_fields(check.get("fields") or "1")
    structure = params.get("structure")
    if structure:
        out = structure.get("out")
        if out is not None and (not out or len(out) > 20 or any(c in out for c in "\r\n")):
            raise ValueError("the separator to write has 1 to 20 characters and no line breaks")
        if structure.get("each"):
            sep = structure.get("separator")
            if sep is not None and (not sep or len(sep) > 20):
                raise ValueError("the separator has 1 to 20 characters")
            if (structure.get("mode") or "keep") not in ("keep", "drop"):
                raise ValueError("lines of the structure are kept or dropped")
            if params.get("column"):
                raise ValueError("when each file has a structure of its own, no columns are picked")
            structure = None  # each file's own is checked once it is found
    if structure:
        if not structure.get("separator") or len(structure["separator"]) > 20:
            raise ValueError("the structure needs a separator")
        if not 2 <= int(structure.get("columns") or 0) <= 1000:
            raise ValueError("a structure has 2 to 1000 columns")
        if (structure.get("mode") or "keep") not in ("keep", "drop"):
            raise ValueError("lines of the structure are kept or dropped")
        types = structure.get("types") or []
        if len(types) > int(structure["columns"]) or any(t not in (None, "text", *FORMATS) for t in types):
            raise ValueError("unknown column type")
    if params.get("by_length"):
        if params.get("length_rest") is not None:
            raise ValueError("by length, the other lengths already have a file")
        if params.get("each") and (low is None or high is None or high - low > MAX_SPAN):
            raise ValueError("to split every file by length give the shortest and the longest length, "
                             f"at most {MAX_SPAN} apart")
        for what in ("length_suffix", "other_suffix"):
            text = params.get(what) or ""
            if not text.strip() or "/" in text or any(ord(c) < 32 for c in text):
                raise ValueError(f"{what} has no slash and is not empty")
        if "{n}" not in params["length_suffix"]:
            raise ValueError("length_suffix needs {n}, the length")
    if params.get("trash_sources") and params.get("each"):
        raise ValueError("the files read go to the trash only when merging into one file")
    if (params.get("keep") or "first") not in ("first", "last"):
        raise ValueError("keep is first or last")
    if params.get("each_mode", "new") not in ("new", "replace"):
        raise ValueError("each file goes to a new file or replaces it")
    suffix_name = params.get("name_suffix")
    if suffix_name is not None and (len(suffix_name) > 50 or "/" in suffix_name or "\n" in suffix_name):
        raise ValueError("the name suffix has at most 50 characters and no slash")
    if (params.get("case") or "none") not in CASES:
        raise ValueError("case is none, upper or lower")
    if (params.get("sort") or "none") not in SORTS:
        raise ValueError("sort is none, asc, desc or shuffle")
    for what in ("prefix", "suffix"):
        text = params.get(what) or ""
        if len(text) > MAX_PATTERN or any(c in text for c in "\r\n"):
            raise ValueError(f"the {what} has at most {MAX_PATTERN} characters and no line breaks")


def per_file(params: dict) -> bool:
    """True when every file is checked against a structure of its own."""
    return bool((params.get("structure") or {}).get("each"))


def file_structure(adapter: StorageAdapter, path: str, size: int, params: dict) -> dict | None:
    """With ``per_file``: the structure found in the file at ``path``, as ``structure`` takes it
    (with the mode, its types if "typed", the separator to write), or None when none was found."""
    from .texttools import detect_one

    spec = params["structure"]
    found = detect_one(adapter, path, size, spec.get("separator"))
    if not found["found"]:
        return None
    return {"separator": found["separator"], "columns": found["columns"], "mode": spec.get("mode") or "keep",
            "types": found["types"] if spec.get("typed") else [], "out": spec.get("out")}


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
    # The second pass of ``length_rest``: keep the lines of another length, drop the others.
    outside = bool(params.get("length_outside"))
    case = {"upper": str.upper, "lower": str.lower}.get(params.get("case") or "none")
    passes = format_check(params.get("check"))
    spec = params.get("structure") or None
    if spec and spec.get("each"):
        spec = None  # the structure of each file takes its place (file_structure)
    shaped = structure_check(spec)
    out_sep = spec.get("out") if spec and (spec.get("mode") or "keep") == "keep" else None
    if spec and out_sep == spec.get("separator"):
        out_sep = None

    def step(line: str) -> str | None:
        if trim:
            line = line.strip()
        if shaped is not None and not shaped(line):
            stats.structure += 1
            return None
        if out_sep is not None:
            line = out_sep.join(split_fields(line, spec["separator"]))
        if passes is not None and not passes(line):
            stats.invalid += 1
            return None
        if column:
            parts = split_fields(line, separator)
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
        if ((low is not None and len(line) < low) or (high is not None and len(line) > high)) != outside:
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


def key_function(params: dict):
    """The key a line's repeats are found by: the whole line, or with ``dedupe_key`` some of
    its columns (the line is kept whole). None for a line without those columns, which is
    then never a repeat."""
    ignore_case = bool(params.get("ignore_case"))
    spec = params.get("dedupe_key") or None
    if not spec:
        return lambda line: _key(line, ignore_case)
    separator = spec["separator"]
    ranges = parse_fields(spec.get("fields") or "1")
    widest = max(last or first for first, last in ranges)

    def key(line: str) -> bytes | None:
        parts = split_fields(line, separator)
        if len(parts) < widest and all(len(parts) < first for first, _ in ranges):
            return None
        picked: list[str] = []
        for first, last in ranges:
            picked.extend(part.strip() for part in parts[first - 1:last])
        if not any(picked):
            return None
        return _key("\x1f".join(picked), ignore_case)

    return key


def dedupe(lines, stats: Stats, key_of, total_bytes: int, workdir: str, keep_last: bool = False):
    """(is_header, line) without repeats, the first copy kept (or with ``keep_last`` the last,
    in its place), headers never removed."""
    if total_bytes > MEMORY_LIMIT:
        yield from _bucketed(lines, stats, key_of, total_bytes, workdir, keep_last)
        return
    if not keep_last:
        seen: set[bytes] = set()
        for header, line in lines:
            if not header:
                key = key_of(line)
                if key is not None:
                    if key in seen:
                        stats.duplicates += 1
                        continue
                    seen.add(key)
            yield header, line
        return
    held = [(header, line, None if header else key_of(line)) for header, line in lines]
    last = {key: i for i, (_h, _l, key) in enumerate(held) if key is not None}
    for i, (header, line, key) in enumerate(held):
        if key is not None and last[key] != i:
            stats.duplicates += 1
            continue
        yield header, line


def bucket_count(total_bytes: int) -> int:
    return min(MAX_BUCKETS, max(2, -(-total_bytes // BUCKET_BYTES)))


def _bucketed(lines, stats: Stats, key_of, total_bytes: int, workdir: str, keep_last: bool = False):
    count = bucket_count(total_bytes)
    os.makedirs(workdir, mode=0o700, exist_ok=True)
    with contextlib.ExitStack() as stack:
        buckets = [stack.enter_context(open(os.path.join(workdir, f"in-{i}"), "wb", buffering=1024 * 1024))
                   for i in range(count)]
        for seq, (header, line) in enumerate(lines):
            data = _encode(line)
            key = None if header else key_of(line)
            target = 0 if header else (seq if key is None else int.from_bytes(key[:4], "little")) % count
            buckets[target].write(_RECORD.pack(seq, 1 if header else 0, len(data)) + data)
    # Each bucket holds its lines in their order and every copy of a key, so the first (or
    # the last) of each key is found within the bucket.
    for i in range(count):
        with open(os.path.join(workdir, f"in-{i}"), "rb", buffering=1024 * 1024) as src, \
                open(os.path.join(workdir, f"out-{i}"), "wb", buffering=1024 * 1024) as dst:
            if keep_last:
                held = [(seq, header, data, None if header else key_of(_decode(data)))
                        for seq, header, data in records(src)]
                last = {key: n for n, (_s, _h, _d, key) in enumerate(held) if key is not None}
                for n, (seq, header, data, key) in enumerate(held):
                    if key is not None and last[key] != n:
                        stats.duplicates += 1
                        continue
                    dst.write(_RECORD.pack(seq, header, len(data)) + data)
            else:
                seen: set[bytes] = set()
                for seq, header, data in records(src):
                    if not header:
                        key = key_of(_decode(data))
                        if key is not None:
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


def tmp_needed(total: int, deduping: bool, sorting: bool) -> int:
    """About how many bytes of work files a large merge writes: its lines once, the key of
    each line when removing repeats, and the lines once more (with their sort keys) when
    sorting; the pieces written out before they are copied to the new file."""
    return total * (2 + 2 * deduping + 2 * sorting)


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


def _tidy(ctx: JobContext, adapter: StorageAdapter, files: list[tuple[str, int]], total: int, params: dict,
          stats: Stats, out, workdir: str, on_bytes, headers: bool) -> int:
    """Read ``files`` through every step into ``out`` (anything with write(bytes)); the
    number of lines written."""
    from . import textparallel

    if textparallel.can_run(ctx, adapter, total):
        return textparallel.tidy(ctx, adapter, files, total, params, stats, out, workdir, on_bytes, headers)
    sorting = params.get("sort") in ("asc", "desc", "shuffle")
    shapes = params.get("structures")  # with per_file: the structure of each path
    step = line_steps(params, stats)
    steps: dict = {}

    current: list = []  # the file being read: [path, lines_in and structure when it started]

    def file_done() -> None:
        if current:
            path, lines, dropped = current
            stats.fits[path] = [stats.lines_in - lines, stats.structure - dropped]

    def on_file(path: str) -> None:
        nonlocal step
        file_done()
        current[:] = [path, stats.lines_in, stats.structure]
        if shapes is not None:
            key = repr(shapes[path])
            if key not in steps:
                steps[key] = line_steps({**params, "structure": shapes[path]}, stats)
            step = steps[key]

    def stepped():
        for header, line in _lines(adapter, files, stats, headers=headers, on_bytes=on_bytes, check=ctx.check,
                                   on_file=on_file):
            if header:
                yield True, line
                continue
            stats.lines_in += 1
            line = step(line)
            if line is not None:
                yield False, line
        file_done()

    kept = stepped()
    if params.get("dedupe", True):
        kept = dedupe(kept, stats, key_function(params), total, workdir, params.get("keep") == "last")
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
    newline = "\r\n" if params.get("newline") == "crlf" else "\n"
    return write_lines(out, lines, newline, ctx.check)


def _no_fit(stats: Stats, params: dict) -> None:
    """Into one file, keeping the lines of a structure: a file none of whose lines fit is
    listed as skipped (and so not moved to the trash with ``trash_sources``)."""
    spec = params.get("structure") or None
    if not spec or (spec.get("mode") or "keep") != "keep":
        return
    for path, (lines, dropped) in stats.fits.items():
        if lines and dropped >= lines:
            stats.skip(path, "no_line_fit")


def _counts(stats: Stats) -> dict:
    return {"duplicates": stats.duplicates, "empty": stats.empty, "no_column": stats.no_column,
            "filtered": stats.filtered, "by_length": stats.by_length, "replaced": stats.replaced,
            "invalid": stats.invalid, "structure": stats.structure}


@register(TEXT_MERGE)
@failing
def merge(ctx: JobContext, params: dict) -> dict:
    from .tasks import free_name

    if ctx.resume.get("merged"):
        return ctx.resume["merged"]  # written before the worker stopped; do not merge what is left again
    location, adapter = open_location(ctx, params)
    old = ctx.resume.get("staging")
    if old:  # an earlier attempt stopped half-way
        with contextlib.suppress(StorageError):
            adapter.remove_staging(old[0], old[1])
    walk_skipped: list[tuple[str, str]] = []
    files = gather(adapter, params.get("paths") or [], extensions_of(params), bool(params.get("recursive", True)),
                   walk_skipped)
    check_steps(params)
    if params.get("each"):
        return _each(ctx, location, adapter, files, walk_skipped, params)
    dest = folder_of(adapter, params.get("dest") or "")
    if not files:
        raise TextError(dest, "no text file was found in what was chosen", "no_text_files")
    if per_file(params):
        files, params = _shaped_files(ctx, adapter, files, params, walk_skipped, dest)
    total = sum(size for _, size in files)
    rest = params.get("length_rest")
    passes = 2 if rest else 1  # the lines of another length are found by reading the files again
    dest_space(adapter, dest, total)
    sorting = params.get("sort") in ("asc", "desc", "shuffle")
    deduping = bool(params.get("dedupe", True))
    if total > MEMORY_LIMIT:
        tmp_space(ctx, dest, tmp_needed(total, deduping, sorting))
    by_length = bool(params.get("by_length"))
    if by_length and total > MEMORY_LIMIT:
        tmp_space(ctx, dest, tmp_needed(total, deduping, sorting) + 2 * total)
    headers = bool(params.get("headers")) and not sorting and not by_length

    stats = Stats()
    for path, why in walk_skipped:
        stats.skip(path, why)
    done = 0
    before: dict[str, EntryInfo] = {}  # as the files were before they were read
    if params.get("trash_sources"):
        for path, _size in files:
            with contextlib.suppress(StorageError):
                before[path] = adapter.stat(path)

    def on_bytes(n: int) -> None:
        nonlocal done
        done += n
        ctx.progress(done=done, total=max(total * passes, done), message=f"{stats.lines_in:,} lines")

    wanted = split(normalize(params["name"]))[1] or "merged.txt"
    if by_length:
        made = _lengths(ctx, adapter, files, total, params, stats, dest, wanted, on_bytes,
                        lambda staging: ctx.checkpoint({"staging": [dest, staging]}))
        _no_fit(stats, params)
        if not made:
            raise TextError(dest, "no line was left to write", "no_lines_left")
        for _n, item, _lines_in_it in made:
            created(ctx, location, item)
        return _merged(ctx, location, adapter, files, total, params, before, stats, done, {
            "path": made[0][1].path, "bytes_out": sum(i.size for _, i, _ in made), "lines_out": stats.lines_out,
            "lengths": [[n, i.path, count] for n, i, count in made],
        })
    name = free_name(adapter, dest, wanted, False)
    pending = adapter.begin_write(join(dest, name))
    workdir = workdir_for(ctx, "merge")
    try:
        stats.lines_out = _tidy(ctx, adapter, files, total, params, stats, pending, workdir, on_bytes, headers)
        info = pending.commit()
    except BaseException:
        pending.abort()
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    _no_fit(stats, params)
    first_bytes = done
    created(ctx, location, info)
    extra: dict = {}
    if rest:
        extra = _length_rest(ctx, location, adapter, files, total, params, dest, rest, on_bytes, headers, stats.unread)
    return _merged(ctx, location, adapter, files, total * passes, params, before, stats, first_bytes, {
        **extra, "path": info.path, "bytes_out": info.size,
        "lines_out": stats.lines_out - (stats.files if headers else 0),
    })


def _shaped_files(ctx: JobContext, adapter: StorageAdapter, files: list[tuple[str, int]], params: dict,
                  walk_skipped: list[tuple[str, str]], dest: str) -> tuple[list[tuple[str, int]], dict]:
    """With ``per_file``, into one file: the structure of every file found first; those with
    none are left out (listed as skipped), the others go on, each checked against its own."""
    shapes: dict[str, dict] = {}
    kept: list[tuple[str, int]] = []
    for n, (path, size) in enumerate(files):
        ctx.check()
        ctx.progress(done=0, total=1, message=f"structure {n + 1}/{len(files)}")
        try:
            found = file_structure(adapter, path, size, params)
        except StorageError as exc:
            walk_skipped.append((path, exc.code or "unreadable"))
            continue
        if found is None:
            walk_skipped.append((path, "no_structure"))
            continue
        shapes[path] = found
        kept.append((path, size))
    if not kept:
        raise TextError(dest, "no structure was found in any of the files", "no_structure")
    return kept, {**params, "structures": shapes}


def _merged(ctx: JobContext, location: Location, adapter: StorageAdapter, files: list[tuple[str, int]], total: int,
            params: dict, before: dict[str, EntryInfo], stats: Stats, bytes_in: int, out: dict) -> dict:
    """The end of a merge whose file (or files) are written: its result, the originals to the
    trash when asked."""
    ctx.progress(done=total, total=total, message="done", force=True)
    result = {
        **out, "files": stats.files, "bytes_in": bytes_in, "lines_in": stats.lines_in,
        **_counts(stats), "encodings": stats.encodings, "skipped": stats.skipped,
        "skipped_count": stats.skipped_count, "skipped_why": stats.skipped_why,
    }
    if params.get("trash_sources"):
        if not result["lines_out"] and not result.get("rest_lines"):
            stats.unread.update(path for path, _ in files)  # nothing came out: keep them all
        _trash_sources(ctx, location, adapter, files, before, stats.unread, result)
    return result


def _lengths(ctx: JobContext, adapter: StorageAdapter, files: list[tuple[str, int]], total: int, params: dict,
             stats: Stats, folder: str, name: str, on_bytes, note_staging) -> list[tuple[int | None, EntryInfo, int]]:
    """``by_length``: ``files`` through every step into a file per line length in ``folder``,
    named after ``name``: (length, or None for the others; the file; its lines), the
    shortest first. ``note_staging`` is told the staging folder, to remove it if the job stops."""
    from . import textparallel
    from .tasks import free_name

    prefix, suffix = params.get("prefix") or "", params.get("suffix") or ""
    rule = {"rule": "length", "low": params.get("min_length"), "high": params.get("max_length"),
            "around": len(prefix) + len(suffix)}
    stem, ext = os.path.splitext(name)
    if not stem:
        stem, ext = name, ""
    workdir = workdir_for(ctx, "merge")
    staging, staging_fd = adapter.create_staging(folder)
    try:
        note_staging(staging)
        os.makedirs(workdir, mode=0o700)
        whole = os.path.join(workdir, "whole")
        fd = os.open(whole, _NEW_FILE, 0o600)
        try:
            stats.lines_out = _tidy(ctx, adapter, files, total, {**params, "min_length": None, "max_length": None},
                                    stats, _FdOut(fd), os.path.join(workdir, "tidy"), on_bytes, False)
        finally:
            os.close(fd)
        shutil.rmtree(os.path.join(workdir, "tidy"), ignore_errors=True)
        counts = textparallel.split_by_length(ctx, whole, rule, staging_fd, os.path.join(workdir, "split"),
                                              textparallel.can_run(ctx, adapter, os.path.getsize(whole)), MAX_LENGTHS)
        made: list[tuple[int | None, EntryInfo, int]] = []
        for item in sorted(counts, key=lambda k: (k == "other", int(k) if k != "other" else 0)):
            tail = params["other_suffix"] if item == "other" else params["length_suffix"].replace("{n}", item)
            final = free_name(adapter, folder, f"{stem}{tail}{ext}", False)
            made.append((None if item == "other" else int(item),
                         adapter.adopt_staging(folder, staging, item, final), counts[item]))
        return made
    finally:
        os.close(staging_fd)
        shutil.rmtree(workdir, ignore_errors=True)
        with contextlib.suppress(StorageError):
            adapter.remove_staging(folder, staging)


def _trash_sources(ctx: JobContext, location: Location, adapter: StorageAdapter, files: list[tuple[str, int]],
                   before: dict[str, EntryInfo], unread: set[str], result: dict) -> None:
    """Moves the files merged to the trash, except ``unread`` ones and those that are not as
    they were ``before``; counted in ``result`` (``trashed``, and ``trash_left`` still there)."""
    from .archives import record_trashed

    result.update(trashed=0, trash_left=len(files))
    for n, (path, _size) in enumerate(files):
        if n % 200 == 0:
            ctx.checkpoint({"merged": result})
        try:
            ctx.check()
        except (JobCancelled, JobInterrupted):
            return  # the merge itself is done; the rest of the files stay
        was = before.get(path)
        if was is None or path in unread:
            continue
        try:
            now = adapter.stat(path)
            if (now.size, now.mtime_ns, now.inode) != (was.size, was.mtime_ns, was.inode):
                continue
            trash_path = adapter.move_to_trash(path)
        except StorageError as exc:
            log.warning("could not move %s to the trash after merging it: %s", path, exc)
            continue
        record_trashed(ctx, location, [(path, trash_path, was)])
        result["trashed"] += 1
        result["trash_left"] -= 1
        ctx.progress(message=f"to the trash {n + 1:,}/{len(files):,}")


def _length_rest(ctx: JobContext, location: Location, adapter: StorageAdapter, files: list[tuple[str, int]],
                 total: int, params: dict, dest: str, rest: str, on_bytes, headers: bool, unread: set[str]) -> dict:
    """The second pass of ``length_rest``: the lines of another length, into their own file."""
    from .tasks import free_name

    dest_space(adapter, dest, total)
    stats = Stats()
    name = free_name(adapter, dest, split(normalize(rest))[1], False)
    pending = adapter.begin_write(join(dest, name))
    workdir = workdir_for(ctx, "merge")
    try:
        lines = _tidy(ctx, adapter, files, total, {**params, "length_outside": True}, stats, pending, workdir,
                      on_bytes, headers)
        info = pending.commit()
    except BaseException:
        pending.abort()
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    created(ctx, location, info)
    unread |= stats.unread
    return {"rest_path": info.path, "rest_lines": lines - (stats.files if headers else 0),
            "rest_duplicates": stats.duplicates}


class _FdOut:
    def __init__(self, fd: int):
        self.fd = fd

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(self.fd, view):]


_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


def _each(ctx: JobContext, location: Location, adapter: StorageAdapter, files: list[tuple[str, int]],
          walk_skipped: list[tuple[str, str]], params: dict) -> dict:
    """Every file tidied on its own, into a new file next to it or in its place. A file that
    cannot be read, or that has no line left once the steps are done (none fit the structure,
    say), is skipped and listed: its original is kept as it is, never replaced by or written
    as an empty file. The others go on."""
    from .archives import record_trashed
    from .tasks import free_name

    if not files:
        raise TextError("", "no text file was found in what was chosen", "no_text_files")
    replace = params.get("each_mode") == "replace"
    name_suffix = params.get("name_suffix")
    if name_suffix is None:
        name_suffix = " (tidy)"
    total = sum(size for _, size in files)
    start = int(ctx.resume.get("next") or 0)
    old = ctx.resume.get("staging")
    if old:
        with contextlib.suppress(StorageError):
            adapter.remove_staging(old[0], old[1])
    totals = Stats()
    for path, why in walk_skipped:
        totals.skip(path, why)
    outputs: list[list] = list(ctx.resume.get("outputs") or [])
    trashed = int(ctx.resume.get("trashed") or 0)
    done_files = int(ctx.resume.get("done_files") or 0)
    by_length = bool(params.get("by_length"))
    length_files = int(ctx.resume.get("length_files") or 0)
    done = sum(size for _, size in files[:start])

    def on_bytes(n: int) -> None:
        nonlocal done
        done += n
        ctx.progress(done=done, total=max(total, done), message=f"{done_files + 1}/{len(files)}")

    for index in range(start, len(files)):
        path, size = files[index]
        ctx.check()
        folder, base = split(path)
        stem, ext = os.path.splitext(base)
        if not stem:
            stem, ext = base, ""
        stats = Stats()
        workdir = workdir_for(ctx, "merge")
        try:
            fparams = params
            if per_file(params):
                shape = file_structure(adapter, path, size, params)
                if shape is None:
                    raise TextError(path, "no_structure", "skipped")  # kept as it is
                fparams = {**params, "structure": shape}
            dest_space(adapter, folder, size)
            if size > MEMORY_LIMIT:
                tmp_space(ctx, folder, tmp_needed(size, bool(params.get("dedupe", True)),
                                                  params.get("sort") in ("asc", "desc", "shuffle")))
            before = adapter.stat(path)
            made: list = []
            if by_length:
                state = {"next": index, "outputs": outputs[:50], "trashed": trashed, "done_files": done_files,
                         "length_files": length_files}
                made = _lengths(ctx, adapter, [(path, size)], size, fparams, stats, folder, base, on_bytes,
                                lambda staging, state=state, folder=folder: ctx.checkpoint(
                                    {**state, "staging": [folder, staging]}))
                if not made:
                    raise TextError(path, stats.skipped[0][1] if stats.skipped else "empty", "skipped")
                info = made[0][1]
                length_files += len(made)
                if replace:  # its lines are all written: now the file itself may go
                    try:
                        now = adapter.stat(path)
                        if (now.size, now.mtime_ns) != (before.size, before.mtime_ns):
                            raise StorageError(path, "the file changed while it was read", code="changed")
                        record_trashed(ctx, location, [(path, adapter.move_to_trash(path), before)])
                        trashed += 1
                    except StorageError as exc:
                        totals.skip(path, exc.code or "not moved to the trash")
            elif replace:
                staging, sfd = adapter.create_staging(folder)
                ctx.checkpoint({"next": index, "staging": [folder, staging], "outputs": outputs[:50],
                                "trashed": trashed, "done_files": done_files})
                try:
                    fd = os.open("out", _NEW_FILE, 0o644, dir_fd=sfd)
                    try:
                        stats.lines_out = _tidy(ctx, adapter, [(path, size)], size, fparams, stats, _FdOut(fd),
                                                workdir, on_bytes, False)
                    finally:
                        os.close(fd)
                    os.close(sfd)
                    sfd = -1
                    if stats.files == 0:
                        raise TextError(path, stats.skipped[0][1] if stats.skipped else "unreadable", "skipped")
                    if stats.lines_out == 0:
                        raise TextError(path, "empty", "skipped")  # no line fit; keep the original
                    now = adapter.stat(path)
                    if (now.size, now.mtime_ns) != (before.size, before.mtime_ns):
                        raise TextError(path, "the file changed while it was read", "changed", 409)
                    trash_path = adapter.move_to_trash(path)
                    try:
                        info = adapter.adopt_staging(folder, staging, "out", base)
                    except StorageError:
                        adapter.restore_from_trash(trash_path, path)
                        raise
                    adapter.remove_staging(folder, staging)
                except BaseException:
                    if sfd >= 0:
                        os.close(sfd)
                    with contextlib.suppress(StorageError):
                        adapter.remove_staging(folder, staging)
                    raise
                record_trashed(ctx, location, [(path, trash_path, before)])
                trashed += 1
            else:
                name = free_name(adapter, folder, f"{stem}{name_suffix}{ext}", False)
                pending = adapter.begin_write(join(folder, name))
                try:
                    stats.lines_out = _tidy(ctx, adapter, [(path, size)], size, fparams, stats, pending, workdir,
                                            on_bytes, False)
                    if stats.files == 0:
                        raise TextError(path, stats.skipped[0][1] if stats.skipped else "unreadable", "skipped")
                    if stats.lines_out == 0:
                        raise TextError(path, "empty", "skipped")  # no line fit; write no empty file
                    info = pending.commit()
                except BaseException:
                    pending.abort()
                    raise
        except TextError as exc:
            if exc.code not in ("skipped", "changed", "not_enough_space"):
                raise
            totals.skip(path, exc.message if exc.code == "skipped" else exc.code)
            continue
        except StorageError as exc:
            if exc.code in ("not_found", "permission_denied"):
                totals.skip(path, exc.code)
                continue
            raise
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        for item in [i for _, i, _ in made] or [info]:
            created(ctx, location, item)
        done_files += 1
        for name in ("lines_in", "lines_out", "duplicates", "empty", "no_column", "filtered", "by_length", "invalid",
                     "structure", "replaced"):
            setattr(totals, name, getattr(totals, name) + getattr(stats, name))
        for enc, n in stats.encodings.items():
            totals.encodings[enc] = totals.encodings.get(enc, 0) + n
        if len(outputs) < 50:
            outputs.append([path, info.path, stats.lines_in, stats.lines_out])
        ctx.checkpoint({"next": index + 1, "outputs": outputs[:50], "trashed": trashed, "done_files": done_files,
                        "length_files": length_files})
    if not done_files and totals.skipped and all(why == "no_structure" for _, why in totals.skipped):
        raise TextError("", "no structure was found in any of the files", "no_structure")
    if not done_files:
        raise TextError("", "none of the files could be read"
                        + (f": {totals.skipped[0][0]} ({totals.skipped[0][1]})" if totals.skipped else ""),
                        "no_text_files")
    ctx.progress(done=total, total=total, message="done", force=True)
    return {
        "each": True, "replace": replace, "files": done_files, "path": outputs[0][1] if outputs else "",
        "outputs": outputs, "lines_in": totals.lines_in, "lines_out": totals.lines_out, **_counts(totals),
        **({"length_files": length_files} if by_length else {}),
        "trashed": trashed, "encodings": totals.encodings, "skipped": totals.skipped,
        "skipped_count": totals.skipped_count, "skipped_why": totals.skipped_why,
    }
