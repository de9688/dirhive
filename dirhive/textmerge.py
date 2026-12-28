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
                    | {"each": True, "separator": separator | None, "mode", "typed": bool, "out",
                       "picks": [{"separator", "columns", "fields": [int]}]} | None,
         "dedupe": bool, "dedupe_key": {"separator", "fields"} | None, "keep": "first" | "last",
         "each": bool, "each_mode": "new" | "replace", "name_suffix": str,
         "ignore_case": bool, "sort": "none" | "asc" | "desc" | "shuffle",
         "sort_numeric": bool, "prefix": str, "suffix": str, "headers": bool, "newline": "lf" | "crlf"}

Files are read in the order given (a folder's files sorted by path), each decoded on its
own (UTF-16, otherwise UTF-8 or GB18030, whichever most lines of its
start, middle and end are in; a line that is not in it is read in the other), and written as UTF-8 into a
new file: nothing is ever replaced, a taken name gets a number. Each line goes through the
steps in the order listed above: trimmed, kept or dropped by its structure (``structure``:
exactly that many columns of that separator, of those types; with "out" the columns of a line kept
are joined by that separator instead; with "each" every file's own structure is found first, from
lines of its start, middle and end, as texttools.detect_one finds it. An optional
``structure.unmatched_folder`` moves unmatched files into a new folder under
``structure.unmatched_parent`` (defaulting to ``dest``) before tidying,
otherwise a file with no structure of its own stays in place), checked (``check``: the chosen columns of the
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
others go on. Many files are worked on at once, a helper process each, and the job puts every new file in
its place (_EachFile); what is done is saved, with the list of the files, so that after a
restart it goes on where it was.

Small inputs are deduplicated and sorted in memory. Larger ones are spread over bucket
files by a hash of each line, each bucket is deduplicated on its own and the buckets are
merged back in the original order; sorting goes through sorted runs merged at the end and
shuffling through bucket files each line goes to at random, so memory stays bounded
whatever the size. When helper processes can be used (textparallel.py), large inputs go
there instead: the same steps on pieces of the files at once, the same file written.
texttools.py builds splitting, comparing and counting on the same pieces.
"""

from __future__ import annotations

import bisect
import codecs
import contextlib
import hashlib
import heapq
import io
import itertools
import json
import logging
import os
import pathlib
import random
import re
import shutil
import signal
import stat
import struct
import uuid
from dataclasses import dataclass, field

from sqlalchemy.exc import IntegrityError

from . import events, index_ops
from .jobs import JobCancelled, JobContext, JobInterrupted, in_location, register
from .models import Location
from .paths import join, normalize, split
from .storage import adapter_for
from .storage.base import EntryInfo, StorageAdapter, StorageError

log = logging.getLogger("dirhive.textmerge")

# A web address at the very start of a line. Kept whole when a line is split by ":", so the
# scheme's "://" and a ":port" are not taken as separators — credential dumps are usually
# "url:user:password", and about half the URLs carry a scheme or a port.
_URL_PREFIX = re.compile(r"[a-z][a-z0-9+.\-]*://[^\s:/?#]+(?::\d+)?", re.I)
# The schemes whose ":" a list may have lost to its separator ("https<TAB>//a.com"), where
# every ":" of "url:user:password" was made into another one. Only these: any word before a
# column that begins with "//" is not a scheme ("logo,//cdn.example.com/logo.png").
_SPLIT_SCHEMES = frozenset(("http", "https", "ftp", "ftps", "sftp", "ws", "wss", "android"))


def split_fields(line: str, separator: str) -> list[str]:
    """``line`` split by ``separator`` into columns. With ":" a leading web address keeps its
    own colons: "https://a.com:8443/p:user:pw" becomes ["https://a.com:8443/p", "user", "pw"].
    With a space, a URL followed by ``user:password`` is kept as three columns too when the
    colon is in the first credential word and appears only once.
    A separator just before ``//`` after the scheme of a web address is its missing colon
    ("https<TAB>//a.com"); after any other first column it is a separator like the rest.
    The address runs to the first ":" after it (its path is kept, a path with a ":" is rare)."""
    if separator == " " and "://" in line and _URL_PREFIX.match(line):
        url_part, found, credentials = line.partition(" ")
        if found:
            credentials = credentials.lstrip()
            user, has_password, password = credentials.partition(":")
            if has_password and credentials.count(":") == 1 and not any(c.isspace() for c in user):
                url_fields = split_fields(url_part, ":")
                if len(url_fields) == 1:
                    url, url_user = url_part, ""
                elif len(url_fields) == 2:
                    url, url_user = url_fields
                else:
                    return line.split(separator)
                username = "".join((url_user + user).split())
                return [url, username, password]
    if separator != ":":
        head, found, tail = line.partition(separator)
        if found and tail.startswith("//") and head.lower() in _SPLIT_SCHEMES:
            line = f"{head}:{tail}"
        return line.split(separator)
    if "://" not in line:
        return line.split(separator)
    m = _URL_PREFIX.match(line)
    if m is None:
        return line.split(":")
    head, found, tail = line[m.end():].partition(":")
    url = line[:m.end()] + head
    if not found:
        return [url]
    fields = tail.split(":")
    if len(fields) > 1:
        # Credential usernames cannot contain spaces in this format. Some dumps split one
        # username across whitespace, as in "url/:first last:password".
        fields[0] = "".join(fields[0].split())
    return [url, *fields]

TEXT_MERGE = "text_merge"
MAX_FILES = 100_000
MAX_LENGTHS = 200  # files of one length each made from one result (by_length)
MAX_SPAN = 100  # with each, the longest length is at most this much above the shortest
MEMORY_LIMIT = 64 * 1024 * 1024  # bytes of input handled in memory; more goes through bucket files
# With each, a bigger file is still worked on in memory when its lines take at most this many
# bytes there, or up to three times as many while the server has memory to spare.
LINES_MEMORY = 1024 * 1024 * 1024
BUCKET_BYTES = 32 * 1024 * 1024  # input bytes per bucket (or sorted run), roughly
MAX_BUCKETS = 256
# One line of a file: bytes, or characters in UTF-16. A file with a longer one (no line end
# for all that, as in a file that only looks like text) is not read: a line is held whole.
MAX_LINE = 64 * 1024 * 1024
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


def long_line(path: str = "") -> TextError:
    return TextError(path, f"{path or 'a file'} has a line of more than {MAX_LINE // (1024 * 1024)} MiB:"
                           " it is not read as lines of text", "long_line")


class SlowPattern(TextError):
    """A regular expression of the user's does not come to an end on some line."""

    def __init__(self, path: str = ""):
        super().__init__(path, "a regular expression took too long on one line; write it another way", "slow_pattern")


# The standard ``re`` cannot be given a time limit, and while it works on a line every other
# thread of its process stands still: the other jobs, the lease that says this one is alive,
# the check that would cancel it. An expression like (a+)+$ takes longer than anyone waits on
# a line of forty letters. So the job's own process never runs an expression the user wrote
# (user_patterns): a helper process does (textparallel), which can be stopped whatever it is
# doing, and which stops such a line by itself (watch_patterns).
PATTERN_SECONDS = 10.0  # processor time one line may keep the user's expressions busy; twice this at most
_PATTERN_ROOM = 8 * 1024 * 1024  # characters of a line that get as much time once more


def user_patterns(params: dict) -> bool:
    """Whether a step uses a regular expression the user wrote."""
    words = params.get("filter") or {}
    return (any(item.get("regex") and item.get("find") for item in (params.get("replace") or [])[:MAX_REPLACE])
            or bool(words.get("regex") and any(words.get("words") or []))
            or (params.get("check") or {}).get("format") == "regex")


class _Watch:
    line: str | None = None  # the line the steps are at work on
    lines = 0  # counted, to tell a line from the one before it
    seen = -1  # ``lines`` when the timer last looked
    ticks = 0  # times it found the same line since


_WATCH = _Watch()


def watch_patterns(seconds: float) -> None:
    """Called once by a helper process, in its main thread (where signals arrive, and where
    ``re`` looks for them now and then): from now on SlowPattern is raised out of the steps
    of a line that has kept them busy for ``seconds`` of the processor's time or more. That
    time is not the clock's: a process that waits for the disk or was stopped loses none."""

    def tick(_signum, _frame) -> None:
        watch = _WATCH
        if watch.line is None or watch.lines != watch.seen:
            watch.seen, watch.ticks = watch.lines, 0
            return
        watch.ticks += 1
        if watch.ticks > len(watch.line) // _PATTERN_ROOM:
            watch.line = None
            raise SlowPattern

    signal.signal(signal.SIGVTALRM, tick)
    signal.setitimer(signal.ITIMER_VIRTUAL, seconds, seconds)


_BAD = "\N{REPLACEMENT CHARACTER}"
_WIDE = re.compile("[\u0800-\U0010ffff]")  # three bytes or more in UTF-8
# What a line of a GB18030 file has when it is UTF-8 after all: a few GB18030 characters may
# be UTF-8 by chance, but hardly ever two characters of three bytes.
_TWO_WIDE = re.compile("[\u0800-\U0010ffff].*[\u0800-\U0010ffff]", re.S)
_ESCAPED = re.compile("[\udc80-\udcff]")  # a byte that is not UTF-8, decoded with "surrogateescape"
# Alphabets whose letters take two bytes in UTF-8, by the letters in use today: Latin letters
# with marks, Greek, Cyrillic, Hebrew, Arabic. A line of a GB18030 file may be in one of them.
_ALPHABETS = tuple(
    (re.compile(f"[\x00-\x7f\u00a0-\u00bf{letters}\u0800-\U0010ffff]*"), re.compile(f"[{letters}]"))
    for letters in ("\u00c0-\u017f", "\u0384-\u03ce", "\u0400-\u045f", "\u05d0-\u05ea", "\u0600-\u06ff"))
_LATIN, _CYRILLIC = _ALPHABETS[0][1], _ALPHABETS[2][1]
_IN_A_WORD = re.compile("[A-Za-z][\u00c0-\u017f]|[\u00c0-\u017f][A-Za-z]")
_CYRILLIC_VOWELS = frozenset("аеёиоуыэюяіїєАЕЁИОУЫЭЮЯІЇЄ")
_SMALL_THEN_CAPITAL = re.compile("[\u0430-\u045f][\u0400-\u042f]")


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


# Bytes text has none of; a stray one is no reason to take a file for something else.
_CONTROLS = bytes(sorted({*range(32), 127} - set(b"\t\n\f\r\x1b")))


def _stray_zeros(sample: bytes) -> bool:
    """Whether ``sample``, which has zero bytes, is text all the same: just a few of them, and
    not at its start, where archives and the like (which may hold plain text) have many."""
    for part in (sample[:512], sample):
        controls = len(part) - len(part.translate(None, _CONTROLS))
        if controls > (max(1, len(part) // 100) if len(part) >= 20 else 0):
            return False  # compressed data has about 11 in 100
    return bytes(16) not in sample


_PLAIN = bytes(sorted({*range(32, 127), *b"\t\n\f\r"}))  # the bytes of ASCII text


def _zeros_in_text(sample: bytes, others: int) -> bool:
    """Whether ``sample``, whose zero bytes are all on one side as in UTF-16, is text of one
    byte a character with zero bytes in it all the same (records that each end in one, say).
    ``others``: how many of its would-be characters have no zero byte, the ones that are not
    ASCII. Of text in UTF-16 these have bytes that text of one byte a character has not:
    control characters for most alphabets (0x04 before every Cyrillic letter), and in Chinese
    or Japanese half the second bytes are above 0x7F and make no UTF-8. When there are
    enough of them to tell, half of all and thirty-two at least (a few bullets or kana may
    be made of two ASCII bytes each), and the bytes without the zeros are ASCII or UTF-8
    all the same, they are that."""
    if others < 32 or others * 2 < len(sample) // 2:
        return False
    rest = sample.replace(b"\0", b"")
    if rest.translate(None, _PLAIN):
        try:
            codecs.utf_8_decode(rest, "strict", False)  # the sample may end inside a character
        except UnicodeDecodeError:
            return False
    return rest.translate(None, _CONTROLS) == rest


def _utf16_unmarked(sample: bytes) -> str | None:
    """"utf-16-le" or "utf-16-be" when ``sample`` is that without a byte order mark: ASCII
    characters, line ends at least, have a zero byte on one side only, and it reads as text."""
    size = len(sample) // 2
    even, odd = sample[:2 * size:2], sample[1:2 * size:2]
    for high, low, encoding in ((odd, even, "utf-16-le"), (even, odd, "utf-16-be")):
        if high.count(0) * 50 >= size > 0 and low.count(0) * 100 <= size:
            if _zeros_in_text(sample[:2 * size], size - high.count(0)):
                continue
            text = sample[:2 * size].decode(encoding, "replace")
            strange = sum(not c.isprintable() and c not in "\t\r\n\u3000\xa0\ufeff" for c in text) + text.count(_BAD)
            if strange * 100 <= len(text):
                return encoding
    return None


def detect_encoding(sample: bytes, *more: bytes) -> str | None:
    """The encoding of a file starting with ``sample``, or None when it looks binary. Without
    a byte order mark it is UTF-16 when every other byte says so ("utf-16-le", "utf-16-be"),
    else the one most lines are in, of the sample and of the pieces from
    further on (``more``, whose first and last lines may be cut): a file may start with
    ASCII only, or have a wrong byte in a line or two."""
    if sample.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    if b"\0" in sample:
        if unmarked := _utf16_unmarked(sample):
            return unmarked
        if not _stray_zeros(sample):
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


def _utf8_after_all(text: str) -> bool:
    """Whether a line of a GB18030 file is UTF-8 all the same; ``text`` is what it reads as in
    UTF-8, which it is valid as. Characters of GB18030 are often valid UTF-8 by chance (the
    usual two bytes of one as a letter of two bytes: "谢谢" as "лл"), so it takes more:

    - two characters of three bytes or more, which hardly ever come up by chance; or
    - letters of two bytes that are all of one alphabet, one of which ends in a byte (0x80 to
      0xA0) that no common Chinese character ends in: in GB18030 the line would hold a rare
      character among characters that are all valid UTF-8. Two such letters at least, or
      one inside a word in plain Latin letters ("voilà", "straße"); or
    - Cyrillic without such a letter ("иван", "мама") that looks like words: four letters
      or more, not all the same, a vowel among them, no capital after a small letter.

    A line this does not make out is read as GB18030, as most of the file is. That goes for
    a word with one letter like "é", which is as good a Chinese character ("café", "caf茅").
    """
    if _TWO_WIDE.search(text):
        return True
    letter = next((letter for whole, letter in _ALPHABETS if whole.fullmatch(text)), None)
    if letter is None:
        return False
    letters = [c for c in letter.findall(text) if c.isalpha()]
    if not letters:
        return False
    if any(ord(c) & 0x3F < 0x21 for c in letters):
        return len(letters) > 1 or (letter is _LATIN and _IN_A_WORD.search(text) is not None)
    return (letter is _CYRILLIC and len(letters) >= 4 and len(set(letters)) >= 2
            and not _CYRILLIC_VOWELS.isdisjoint(letters) and not _SMALL_THEN_CAPITAL.search(text))


def line_text(raw: bytes, encoding: str) -> str:
    """One line of a file most of whose lines are in ``encoding`` ("utf-8" or "gb18030"). A
    line that is not is read in the other one, as files put together from several are; and
    one with bytes wrong in both, in the one that leaves the fewest characters unread."""
    if raw.isascii():
        return raw.decode("ascii")
    try:
        text = raw.decode("utf-8")
        if encoding == "utf-8" or _utf8_after_all(text):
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
    if worse:
        # Not GB18030 either. Read so, a wrong byte may have become one character with the
        # ASCII character after it ("\xfed"), which is then not read either, though no
        # replacement character says so. (In a line that is GB18030 these are characters.)
        worse += len(raw.decode("ascii", "ignore")) - len(other.encode("ascii", "ignore"))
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


def decode_lines(data: bytes, encoding: str, path: str = "") -> list[str]:
    """The lines of a piece of a file made of whole lines, without their ends; ``encoding``
    as detect_encoding gives it for the file (or "utf-16-le"/"-be" past its start). In UTF-8
    and GB18030 each line is what line_text makes of it."""
    if len(data) > MAX_LINE:  # a piece that long may hold a line _pieces would not read
        lines = _split_text(data.decode(encoding, "replace")) if encoding.startswith("utf-16") else _split_raw(data)
        if len(max(lines, key=len, default="")) > MAX_LINE:
            raise long_line(path)
        del lines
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
        return [line if line.isascii() or _ESCAPED.search(utf8) or not _utf8_after_all(utf8) else utf8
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
           skipped: list[tuple[str, str]], identities: dict[str, list] | None = None) -> list[tuple[str, int]]:
    """(path, size) of every file to read, in order, each once; and in ``identities``, if
    given, what each is now (file_identity), to tell later whether it is still that file."""
    out: list[tuple[str, int]] = []
    seen: set[str] = set()

    def add(info: EntryInfo) -> None:
        if info.path not in seen:
            seen.add(info.path)
            out.append((info.path, info.size))
            if identities is not None:
                identities[info.path] = file_identity(info)
            if len(out) > MAX_FILES:
                raise TextError(info.path, f"more than {MAX_FILES} files were chosen", "too_many_files", 413)

    for raw in paths:
        path = normalize(raw)
        info = adapter.stat(path)
        if info.kind == "file":
            add(info)
        elif info.kind == "dir":
            below = adapter.walk(path, skipped=skipped) if recursive else adapter.list_dir(path)
            found = sorted((i for i in below if i.kind == "file" and _wanted(i.name, extensions)),
                           key=lambda i: i.path)
            for item in found:
                add(item)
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


def _whole_lines(handle, on_bytes, path: str = ""):
    """The rest of a file (UTF-8 or GB18030) in pieces of about a megabyte, each ending with a
    line end; one line longer than that is a piece of its own, up to MAX_LINE."""
    parts: list[bytes] = []
    held = 0
    while data := handle.read(_READ):
        on_bytes(len(data))
        # A "\r" at the very end may be half of a "\r\n": left for the next piece.
        cut = max(data.rfind(b"\n"), data.rfind(b"\r", 0, len(data) - 1)) + 1
        if cut:
            yield b"".join((*parts, data[:cut]))
            parts.clear()
            held = 0
        if cut < len(data):
            parts.append(data[cut:])
            held += len(data) - cut
            if held - data.endswith(b"\r") > MAX_LINE:
                raise long_line(path)
    if parts:
        yield b"".join(parts)


def _text_lines(reader, path: str = ""):
    """The lines of a text reader, none longer than MAX_LINE."""
    while line := reader.readline(MAX_LINE + 2):
        if len(line) - line.endswith("\n") > MAX_LINE:
            raise long_line(path)
        yield line


def _pieces(adapter: StorageAdapter, files: list[tuple[str, int]], stats: Stats, on_bytes, check):
    """(path, lines without their ends) for piece after piece of every file that can be read;
    (path, None) first, when a file begins."""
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
            yield path, None
            if encoding.startswith("utf-16"):
                reader = _text_lines(io.TextIOWrapper(counted(handle, on_bytes), encoding=encoding, errors="replace",
                                                      newline=None), path)
                while lines := list(itertools.islice(reader, 20_000)):
                    check()
                    yield path, [line[:-1] if line.endswith("\n") else line for line in lines]
                continue
            for data in _whole_lines(handle, on_bytes, path):
                check()
                yield path, decode_lines(data, encoding, path)
                encoding = "utf-8" if encoding == "utf-8-sig" else encoding  # the mark is only at the start
        finally:
            handle.close()


def _lines(adapter: StorageAdapter, files: list[tuple[str, int]], stats: Stats, *, headers: bool,
           on_bytes, check, on_file=None):
    """(is_header, line) for every line of every file, without its line ending; ``on_file`` is
    told the path of each file read, before its lines."""
    for path, lines in _pieces(adapter, files, stats, on_bytes, check):
        if lines is None:
            if on_file is not None:
                on_file(path)
            if headers:
                yield True, f"==> {path} <=="
            continue
        for line in lines:
            yield False, line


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


class _AnyOf:
    """Expressions looked for one after the other, for those that cannot be put into one:
    ``search`` says whether a line has any of them, as that of one expression does."""

    def __init__(self, patterns: list[re.Pattern]):
        self.patterns = patterns

    def search(self, line: str):
        for pattern in self.patterns:
            if (found := pattern.search(line)) is not None:
                return found
        return None


def compile_filter(spec) -> tuple[bool, re.Pattern | _AnyOf] | None:
    """(keep, pattern) for lines to keep or drop, or None."""
    if not spec:
        return None
    words = [w for w in (spec.get("words") or [])[:MAX_WORDS] if w]
    if not words:
        return None
    keep = spec.get("mode", "keep") != "drop"
    flags = re.IGNORECASE if spec.get("ignore_case") else 0
    if not spec.get("regex"):
        return keep, re.compile("|".join(re.escape(w) for w in words), flags)
    own = [re.compile(w, flags) for w in words]
    # The words put into one expression are looked for in one go. Not the words with groups:
    # there a group is numbered after those of the words before it, so that "(.)\1", a
    # character twice, would mean another word's group, and two words may name a group alike.
    alone = [pattern for pattern in own if pattern.groups]
    joined = [pattern for pattern in own if not pattern.groups]
    if len(joined) > 1:
        try:
            joined = [re.compile("|".join(f"(?:{pattern.pattern})" for pattern in joined), flags)]
        except re.error:  # a word with flags of its own ("(?i)admin"): allowed only at its start
            pass
    patterns = joined + alone
    return keep, patterns[0] if len(patterns) == 1 else _AnyOf(patterns)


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
        folder = structure.get("unmatched_folder")
        if folder is not None and (not folder.strip() or "/" in folder or normalize(folder) != folder):
            raise ValueError("give one name for the folder for unmatched files")
        out = structure.get("out")
        if out is not None and (not out or len(out) > 20 or any(c in out for c in "\r\n")):
            raise ValueError("the separator to write has 1 to 20 characters and no line breaks")
        seen = set()
        for pick in structure.get("picks") or []:
            if not structure.get("each") or structure.get("mode", "keep") != "keep":
                raise ValueError("columns by format require keeping each file's structure")
            key = (pick["separator"], pick["columns"])
            if key in seen or structure.get("separator") not in (None, pick["separator"]):
                raise ValueError("choose columns once for each detected format")
            seen.add(key)
            fields = pick["fields"]
            if not fields or len(set(fields)) != len(fields) or any(n < 1 or n > pick["columns"] for n in fields):
                raise ValueError("choose different columns within this format")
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
    if suffix_name is not None and (len(suffix_name) > 50 or any(c in suffix_name for c in "/\n\0")):
        raise ValueError("the name suffix has at most 50 characters, no slash, line break or NUL")
    if (params.get("case") or "none") not in CASES:
        raise ValueError("case is none, upper or lower")
    if (params.get("sort") or "none") not in SORTS:
        raise ValueError("sort is none, asc, desc or shuffle")
    for what in ("prefix", "suffix"):
        text = params.get(what) or ""
        if len(text) > MAX_PATTERN or any(c in text for c in "\r\n"):
            raise ValueError(f"the {what} has at most {MAX_PATTERN} characters and no line breaks")


def file_identity(info: EntryInfo) -> list:
    # The change time is different after a rename.
    return [info.kind, info.dev, info.inode, info.size, info.mtime_ns]


def _original(adapter: StorageAdapter, path: str, originals: dict | None) -> EntryInfo:
    """Never replace or trash a file that changed while the other files were being checked."""
    info = adapter.stat(path)
    if originals is not None and file_identity(info) != originals[path]:
        raise TextError(path, "the file changed after detection", "changed", 409)
    return info


def per_file(params: dict) -> bool:
    """True when every file is checked against a structure of its own."""
    return bool((params.get("structure") or {}).get("each"))


def file_structure(adapter: StorageAdapter, path: str, size: int, params: dict) -> dict | None:
    """The structure to use for this file, or None if it has no matching structure."""
    from .texttools import detect_one

    spec = params["structure"]
    found = detect_one(adapter, path, size, spec.get("separator"))
    if spec.get("unmatched_folder") and found["skipped"] and not found["files"]:
        why = found["skipped"][0][1]
        raise TextError(path, why, why)  # an unreadable or binary file must never be moved
    if not found["found"]:
        return None
    if not spec.get("each"):
        return spec if found["columns"] == spec["columns"] else None
    # Use the same key as detect_each. The files can be read in a different order from the preview.
    fields = next((p["fields"] for p in spec.get("picks", [])
                   if p["separator"] == found["separator"] and p["columns"] == found["columns"]), None)
    return {"separator": found["separator"], "columns": found["columns"], "mode": spec.get("mode") or "keep",
            "types": found["types"] if spec.get("typed") else [], "out": spec.get("out"), "fields": fields}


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
    picked_fields = [n - 1 for n in spec["fields"]] if spec and spec.get("fields") else None
    out_sep = spec.get("out") if spec and (spec.get("mode") or "keep") == "keep" else None
    if spec and out_sep == spec.get("separator"):
        out_sep = None

    def step(line: str) -> str | None:
        if trim:
            line = line.strip()
        if shaped is not None and not shaped(line):
            stats.structure += 1
            return None
        if picked_fields:
            # Check all the original columns first, then join only those chosen for output.
            parts = split_fields(line, spec["separator"])
            line = (out_sep or spec["separator"]).join(parts[i] for i in picked_fields)
            if trim:
                line = line.strip()
        elif out_sep is not None:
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

    if not user_patterns(params):
        return step
    watch = _WATCH

    def watched(line: str) -> str | None:
        watch.line = line
        watch.lines += 1
        try:
            return step(line)
        finally:
            watch.line = None

    return watched


def bulk_steps(params: dict, stats: Stats):
    """line_steps for many lines at a time: a function taking a list of lines and giving the
    list of those left."""
    trim, drop_empty = bool(params.get("trim")), bool(params.get("drop_empty"))
    if any(params.get(k) for k in ("column", "replace", "filter", "check", "structure")) \
            or (params.get("case") or "none") != "none" \
            or params.get("min_length") is not None or params.get("max_length") is not None:
        step = line_steps(params, stats)
        return lambda lines: [done for line in lines if (done := step(line)) is not None]

    def steps(lines: list[str]) -> list[str]:
        if trim:
            lines = [line.strip() for line in lines]
        if drop_empty:
            filled = [line for line in lines if line.strip()]
            stats.empty += len(lines) - len(filled)
            lines = filled
        return lines

    return steps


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
        _without_repeats(os.path.join(workdir, f"in-{i}"), os.path.join(workdir, f"out-{i}"), stats, key_of, keep_last)
    yield from merge_back(workdir, count)


# The buckets are made for about BUCKET_BYTES of input each, but there are MAX_BUCKETS of them
# at most (they are all open at once): past 8 GB of input they grow with it, and what is
# kept of a bucket in memory grows too. A bucket that came out too big is therefore split
# again, by bytes of its keys that the split before did not use.
_SPLITS = 3  # so many times, four bytes of a key each


def too_big(path: str) -> bool:
    return os.path.getsize(path) > 4 * BUCKET_BYTES


def split_again(path: str, count: int, target) -> list[str]:
    """Splits the bucket ``path`` into ``count`` smaller ones, which take its place: a record
    goes to number target(seq, header, data), modulo their count, and stays in its order."""
    names = [f"{path}.{i}" for i in range(count)]
    with contextlib.ExitStack() as stack:
        outs = [stack.enter_context(open(name, "wb", buffering=256 * 1024)) for name in names]
        with open(path, "rb", buffering=1024 * 1024) as src:
            for seq, header, data in records(src):
                outs[target(seq, header, data) % count].write(_RECORD.pack(seq, header, len(data)) + data)
    os.unlink(path)
    return names


def join_again(names: list[str], path: str) -> None:
    """The records of the files ``names``, each in its order, into ``path`` in the order of
    them all; the files are deleted."""
    with contextlib.ExitStack() as stack, open(path, "wb", buffering=1024 * 1024) as dst:
        parts = [stack.enter_context(open(name, "rb", buffering=256 * 1024)) for name in names]
        for seq, header, data in heapq.merge(*(records(f) for f in parts), key=lambda r: r[0]):
            dst.write(_RECORD.pack(seq, header, len(data)) + data)
    for name in names:
        os.unlink(name)


def _without_repeats(path: str, out: str, stats: Stats, key_of, keep_last: bool, level: int = 1) -> None:
    """The records of the bucket ``path`` without the repeated ones into ``out``; the bucket
    is deleted."""
    if level <= _SPLITS and too_big(path):
        def target(seq: int, header: int, data: bytes) -> int:
            key = None if header else key_of(_decode(data))
            return (0 if header else seq) if key is None else int.from_bytes(key[4 * level:4 * level + 4], "little")

        parts = split_again(path, bucket_count(os.path.getsize(path)), target)
        for part in parts:
            _without_repeats(part, f"{part}.out", stats, key_of, keep_last, level + 1)
        join_again([f"{part}.out" for part in parts], out)
        return
    with open(path, "rb", buffering=1024 * 1024) as src, open(out, "wb", buffering=1024 * 1024) as dst:
        if keep_last and too_big(path):
            # Still big after every split: one key, over and over. Read twice, so that only
            # where the last copy of each key is has to be kept.
            last: dict[bytes, int] = {}
            for seq, header, data in records(src):
                if not header and (key := key_of(_decode(data))) is not None:
                    last[key] = seq
            src.seek(0)
            for seq, header, data in records(src):
                if not header and (key := key_of(_decode(data))) is not None and last[key] != seq:
                    stats.duplicates += 1
                    continue
                dst.write(_RECORD.pack(seq, header, len(data)) + data)
        elif keep_last:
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
    os.unlink(path)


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


_LOOKED = 100  # files whose lines are counted, about, to know how much room a merge needs


def tmp_needed(adapter: StorageAdapter, files: list[tuple[str, int]], params: dict) -> int:
    """About how many bytes of work files a large merge writes at most: the lines, for each a
    key or its place when removing repeats or sorting, and the lines once more when sorting.
    Short lines need more than long ones: how many there are is told from some of ``files``.
    (Measured: one and a half times the input for lines of 45 characters, 2.7 times for 12.)"""
    total = sum(size for _, size in files)
    deduping, sorting = bool(params.get("dedupe", True)), params.get("sort") in ("asc", "desc", "shuffle")
    if not deduping and not sorting:
        return total
    some = sorted(files, key=lambda f: -f[1])[:_LOOKED // 2]  # the biggest, and some of all the others
    some += files[::max(1, len(files) // (_LOOKED // 2))]
    looked = lines = text = 0.0
    for path, size in some:
        with contextlib.suppress(StorageError):
            ends, grows = _line_ends(adapter, path, size)
            lines += size * ends
            text += size * grows
            looked += size
    if not looked:
        lines, text, looked = 1, 10, 10
    return int(1.15 * total / looked * (text * (1 + sorting) + 32 * lines))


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


class _FdOut:
    def __init__(self, fd: int):
        self.fd = fd

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(self.fd, view):]

    def restart(self) -> None:
        os.ftruncate(self.fd, 0)
        os.lseek(self.fd, 0, os.SEEK_SET)


class _TooManyLines(Exception):
    """The lines of a file take more memory than its size and its samples suggested."""


def _bulk(params: dict, headers: bool = False) -> bool:
    """Whether the steps can be done on many lines at a time (_tidy_bulk)."""
    return not headers and (params.get("sort") or "none") == "none" and params.get("structures") is None


def _tidy_bulk(ctx: JobContext, adapter: StorageAdapter, files: list[tuple[str, int]], params: dict, stats: Stats,
               out, on_bytes, most: int | None = None) -> int:
    """_tidy when nothing is sorted and the lines fit in memory (``most`` bytes of them, else
    _TooManyLines): the same lines written, worked on a piece of a file at a time."""
    steps = bulk_steps(params, stats)
    deduping, last = bool(params.get("dedupe", True)), params.get("keep") == "last"
    key_of = key_function(params) if params.get("dedupe_key") else str.casefold if params.get("ignore_case") else None
    prefix, suffix = params.get("prefix") or "", params.get("suffix") or ""
    newline = "\r\n" if params.get("newline") == "crlf" else "\n"
    seen: set = set()
    held: list[str] = []
    used = written = 0

    def write(lines: list[str]) -> None:
        nonlocal written
        if lines:
            if prefix or suffix:
                lines = [prefix + line + suffix for line in lines]
            out.write((newline.join(lines) + newline).encode("utf-8", "replace"))
            written += len(lines)

    def fresh(lines: list[str]) -> list[str]:
        """The lines not seen before, each once."""
        if key_of is None:
            new = [line for line in dict.fromkeys(lines) if line not in seen]
            seen.update(new)
            return new
        new = []
        for line in lines:
            key = key_of(line)
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            new.append(line)
        return new

    for path, lines in _pieces(adapter, files, stats, on_bytes, ctx.check):
        if lines is None:
            continue
        count, dropped = len(lines), stats.structure
        stats.lines_in += count
        lines = steps(lines)
        fits = stats.fits.setdefault(path, [0, 0])
        fits[0] += count
        fits[1] += stats.structure - dropped
        if not deduping:
            write(lines)
            continue
        if last:
            held.extend(lines)
        else:
            new = fresh(lines)
            stats.duplicates += len(lines) - len(new)
            write(new)
            lines = new
        if most is not None:
            used += sum(map(len, lines)) + _LINE_MEMORY * len(lines)
            if used > most:
                raise _TooManyLines
    if held:  # the last copy of each: the first one met going backwards
        held.reverse()
        new = fresh(held)
        stats.duplicates += len(held) - len(new)
        new.reverse()
        for i in range(0, len(new), 50_000):
            ctx.check()
            write(new[i:i + 50_000])
    return written


_LINE_MEMORY = 110  # bytes a line kept to find its repeats takes, besides its characters


def _line_ends(adapter: StorageAdapter, path: str, size: int) -> tuple[float, float]:
    """About how many lines a file has for each of its bytes, and how many bytes in UTF-8 each
    is, going by its start, middle and end."""
    with contextlib.closing(adapter.open_read(path)) as handle:
        ends = read = 0
        for at in (0, (size - _SAMPLE) // 2, size - _SAMPLE):
            handle.seek(max(0, at))
            data = handle.read(_SAMPLE)
            read += len(data)
            ends += max(data.count(b"\n"), data.count(b"\r"))
        grows = 1.5 if (encoding_of(handle) or "").startswith(("gb", "utf-16")) else 1.0  # Chinese: 2 bytes, not 3
    return ends / max(1, read), grows


def _lines_fit(adapter: StorageAdapter, path: str, size: int, params: dict, memory: int) -> bool:
    """Whether the lines of a file bigger than MEMORY_LIMIT may be kept in ``memory`` bytes to
    find the repeated ones."""
    if not params.get("dedupe", True):
        return True
    if params.get("keep") == "last" or size > memory:
        return False
    return size * (1 + _LINE_MEMORY * _line_ends(adapter, path, size)[0]) <= memory


def _tidy_one(ctx: JobContext, adapter: StorageAdapter, path: str, size: int, params: dict, stats: Stats, out: _FdOut,
              workdir: str, on_bytes) -> Stats:
    """One file through every step into ``out``: its Stats, with ``lines_out``. Raises a
    TextError "skipped" when there is nothing to write in its place. Run by the job, or by
    a helper process that has the file to itself."""
    if per_file(params):
        shape = file_structure(adapter, path, size, params)
        if shape is None:
            raise TextError(path, "no_structure", "skipped")  # kept as it is
        params = {**params, "structure": shape}
    bulk = size > MEMORY_LIMIT and ctx.alone and _bulk(params) and _lines_fit(adapter, path, size, params, ctx.memory)
    if bulk:
        try:
            stats.lines_out = _tidy_bulk(ctx, adapter, [(path, size)], params, stats, out, on_bytes, 2 * ctx.memory)
        except _TooManyLines:
            bulk, stats = False, Stats()
            out.restart()
    if not bulk:
        stats.lines_out = _tidy(ctx, adapter, [(path, size)], size, params, stats, out, workdir, on_bytes, False)
    if stats.files == 0:
        raise TextError(path, stats.skipped[0][1] if stats.skipped else "unreadable", "skipped")
    if stats.lines_out == 0:
        raise TextError(path, "empty", "skipped")  # no line fit: no empty file is written
    os.fsync(out.fd)
    return stats


def _tidy(ctx: JobContext, adapter: StorageAdapter, files: list[tuple[str, int]], total: int, params: dict,
          stats: Stats, out, workdir: str, on_bytes, headers: bool) -> int:
    """Read ``files`` through every step into ``out`` (anything with write(bytes)); the
    number of lines written."""
    from . import textparallel

    if textparallel.can_run(ctx, adapter, total):
        return textparallel.tidy(ctx, adapter, files, total, params, stats, out, workdir, on_bytes, headers)
    if user_patterns(params) and not ctx.alone:  # not in the job's own process: see PATTERN_SECONDS
        return textparallel.tidy_apart(ctx, adapter, files, total, params, stats, out, workdir, on_bytes, headers)
    if total <= MEMORY_LIMIT and _bulk(params, headers):
        return _tidy_bulk(ctx, adapter, files, params, stats, out, on_bytes)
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


def _no_fit(stats: Stats, params: dict, files: list[tuple[str, int]]) -> None:
    """Into one file, keeping the lines of a structure: a file none of whose lines fit is
    listed as skipped (and so not moved to the trash with ``trash_sources``). In the order
    of ``files``: ``stats.fits`` is in the order the helper processes got done with them,
    another one each time, and only the first fifty are listed."""
    spec = params.get("structure") or None
    if not spec or (spec.get("mode") or "keep") != "keep":
        return
    for path in dict.fromkeys(path for path, _size in files):
        lines, dropped = stats.fits.get(path, (0, 0))
        if lines and dropped >= lines:
            stats.skip(path, "no_line_fit")


def _counts(stats: Stats) -> dict:
    return {"duplicates": stats.duplicates, "empty": stats.empty, "no_column": stats.no_column,
            "filtered": stats.filtered, "by_length": stats.by_length, "replaced": stats.replaced,
            "invalid": stats.invalid, "structure": stats.structure}


@register(TEXT_MERGE, access=in_location)
def merge(ctx: JobContext, params: dict) -> dict:
    if ctx.resume.get("merged"):
        return ctx.resume["merged"]  # written before the worker stopped; do not merge what is left again
    separate = bool((params.get("structure") or {}).get("unmatched_folder"))
    keep_list = False
    moved: dict = {}
    try:
        location, adapter = open_location(ctx, params)
        old = ctx.resume.get("staging")
        if old:  # an earlier attempt stopped half-way
            with contextlib.suppress(StorageError):
                adapter.remove_staging(old[0], old[1])
        check_steps(params)
        dest = params.get("dest") or ""
        if not params.get("each") or separate:
            dest = folder_of(adapter, dest)
        skipped: list[tuple[str, str]] = []
        originals = None
        if separate:
            from .textstructure import prepare

            plan = prepare(ctx, location, adapter, params, dest, _list_path(ctx), moved)
            files, skipped, originals = plan["files"], plan["skipped"], plan["originals"]
            if per_file(params):
                params = {**params, "structures": plan["shapes"]}
            del plan
        elif params.get("each"):
            files, skipped, originals = _each_list(ctx, adapter, params)
        else:
            files = gather(adapter, params.get("paths") or [], extensions_of(params),
                           bool(params.get("recursive", True)), skipped)
        if not files:
            raise TextError(dest, "no text file was found in what was chosen", "no_text_files")
        if params.get("each"):
            return _EachFile(ctx, location, adapter, files, skipped, params, moved, originals).run()
        if per_file(params) and not separate:
            from .textstructure import classify

            files, shapes = classify(ctx, adapter, files, params, skipped, dest)
            params = {**params, "structures": shapes}
        return _merge_into_one(ctx, location, adapter, files, params, skipped, dest, moved, originals)
    except JobInterrupted:
        keep_list = True
        raise
    except StorageError as exc:
        ctx.checkpoint({**moved, "error": {"code": exc.code, "message": exc.message}})
        raise
    except JobCancelled:
        if moved:
            ctx.checkpoint(moved)
        raise
    finally:
        if not keep_list and (params.get("each") or separate):
            _list_path(ctx).unlink(missing_ok=True)
            _list_path(ctx).with_suffix(".new").unlink(missing_ok=True)


def _merge_into_one(ctx: JobContext, location: Location, adapter: StorageAdapter, files: list[tuple[str, int]],
                    params: dict, walk_skipped: list[tuple[str, str]], dest: str, moved: dict,
                    originals: dict | None) -> dict:
    from .tasks import free_name

    total = sum(size for _, size in files)
    rest = params.get("length_rest")
    passes = 2 if rest else 1  # the lines of another length are found by reading the files again
    dest_space(adapter, dest, total)
    sorting = params.get("sort") in ("asc", "desc", "shuffle")
    by_length = bool(params.get("by_length"))
    if total > MEMORY_LIMIT:
        tmp_space(ctx, dest, tmp_needed(adapter, files, params) + (2 * total if by_length else 0))
    headers = bool(params.get("headers")) and not sorting and not by_length

    stats = Stats()
    for path, why in walk_skipped:
        stats.skip(path, why)
    done = 0
    before: dict[str, EntryInfo] = {}  # as the files were before they were read
    if params.get("trash_sources"):
        for path, _size in files:
            with contextlib.suppress(StorageError):
                before[path] = _original(adapter, path, originals)

    def on_bytes(n: int) -> None:
        nonlocal done
        done += n
        ctx.progress(done=done, total=max(total * passes, done), message=f"{stats.lines_in:,} lines")

    wanted = split(normalize(params["name"]))[1] or "merged.txt"
    if by_length:
        made = _lengths(ctx, adapter, files, total, params, stats, dest, wanted, on_bytes,
                        lambda staging: ctx.checkpoint({**moved, "staging": [dest, staging]}))
        _no_fit(stats, params, files)
        if not made:
            raise TextError(dest, "no line was left to write", "no_lines_left")
        for _n, item, _lines_in_it in made:
            created(ctx, location, item)
        return _merged(ctx, location, adapter, files, total, params, before, stats, done, {
            **moved, "path": made[0][1].path, "bytes_out": sum(i.size for _, i, _ in made),
            "lines_out": stats.lines_out,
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
    _no_fit(stats, params, files)
    first_bytes = done
    created(ctx, location, info)
    extra: dict = {}
    if rest:
        extra = _length_rest(ctx, location, adapter, files, total, params, dest, rest, on_bytes, headers, stats.unread)
    return _merged(ctx, location, adapter, files, total * passes, params, before, stats, first_bytes, {
        **moved, **extra, "path": info.path, "bytes_out": info.size,
        "lines_out": stats.lines_out - (stats.files if headers else 0),
    })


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
            final = free_name(adapter, folder, fit_name(stem, tail, ext), False)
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
            if file_identity(now) != file_identity(was):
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


_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


_WHOLE_MOST = 1024 * 1024 * 1024  # the biggest file one helper process tidies by itself
_PER_HELPER = 4 * 1024 * 1024  # bytes of files worth starting one more helper for
_SUMS = ("lines_in", "lines_out", "duplicates", "empty", "no_column", "filtered", "by_length", "invalid",
         "structure", "replaced")
_SHOWN = 50  # files listed in the result


def _each_list(ctx: JobContext, adapter: StorageAdapter, params: dict
               ) -> tuple[list[tuple[str, int]], list, dict[str, list] | None]:
    """The files of an ``each`` job, what was skipped while looking for them, and what each
    file was when the job began. Kept in a file until the job ends: a job that goes on after
    a restart must not take the files it has written for others to tidy, nor lose count of
    those it has done, nor tidy again a file it had replaced when it was killed: the progress
    it saved may be a second old, and columns taken or a prefix added twice is a wrong file."""
    kept = _list_path(ctx)
    with contextlib.suppress(OSError, ValueError):
        saved = json.loads(kept.read_text("utf-8"))
        return ([(path, size) for path, size in saved["files"]], [tuple(x) for x in saved["skipped"]],
                saved.get("originals"))  # none in a list an older version wrote
    skipped: list[tuple[str, str]] = []
    originals: dict[str, list] = {}
    files = gather(adapter, params.get("paths") or [], extensions_of(params), bool(params.get("recursive", True)),
                   skipped, originals)
    if ctx.resume:  # one that began before there was such a list goes by the folder, as it did
        return files, skipped, None
    kept.parent.mkdir(parents=True, exist_ok=True)
    new = kept.with_suffix(".new")
    new.write_text(json.dumps({"files": files, "skipped": skipped, "originals": originals}), "utf-8")
    os.replace(new, kept)
    return files, skipped, originals


def _list_path(ctx: JobContext) -> pathlib.Path:
    return pathlib.Path(ctx.settings.data_dir) / "tmp" / f"each-{ctx.job_id}.json"


@dataclass
class _Work:
    """One file being tidied."""
    index: int
    path: str
    size: int
    folder: str
    name: str
    before: EntryInfo
    workdir: str
    needs: int  # bytes of work files, about
    fd: int = -1  # the new file, in the folder's staging folder
    read: int = 0


class _EachFile:
    """The files of an ``each`` job. Those small enough are given whole to helper processes,
    many at a time; the job itself puts each new file in its place as soon as it is written.
    The others come after, one at a time, each with as many helpers as it can use."""

    def __init__(self, ctx: JobContext, location: Location, adapter: StorageAdapter, files: list[tuple[str, int]],
                 walk_skipped: list[tuple[str, str]], params: dict, moved: dict, originals: dict | None):
        self.moved, self.originals = moved, originals
        self.ctx, self.location, self.adapter, self.files = ctx, location, adapter, files
        self.shapes = params.get("structures")
        self.params = {k: v for k, v in params.items() if k != "structures"}
        self.replace = params.get("each_mode") == "replace"
        self.by_length = bool(params.get("by_length"))
        suffix = params.get("name_suffix")
        self.suffix = " (tidy)" if suffix is None else suffix
        self.total = sum(size for _, size in files)
        self.stagings: dict[str, list] = {}  # folder: [name, descriptor, new files in it]
        self.at_work: dict[int, _Work] = {}
        self.memory = 0  # what the lines of a file may take in a helper that has it to itself
        resume = ctx.resume
        self.done: list[list[int]] = [list(x) for x in resume.get("done") or []]  # [first, after the last], in order
        if not self.done and resume.get("next"):
            self.done = [[0, min(int(resume["next"]), len(files))]]
        self.outputs: list[list] = [x if isinstance(x[0], int) else [i, *x]
                                    for i, x in enumerate(resume.get("outputs") or [])]
        self.trashed = int(resume.get("trashed") or 0)
        self.done_files = int(resume.get("done_files") or 0)
        self.length_files = int(resume.get("length_files") or 0)
        self.sums = dict.fromkeys(_SUMS, 0) | dict(resume.get("sums") or {})
        self.encodings: dict[str, int] = dict(resume.get("encodings") or {})
        self.skipped: list[list] = list(resume.get("skipped") or [])
        self.skipped_why: dict[str, int] = dict(resume.get("skipped_why") or {})
        for folder, staging in resume.get("stagings") or []:  # an earlier attempt stopped half-way
            with contextlib.suppress(StorageError):
                adapter.remove_staging(folder, staging)
        if not self.skipped_why:
            for path, why in walk_skipped:
                self.skip(-1, path, why)
        self.done_bytes = sum(files[i][1] for first, after in self.done for i in range(first, after))

    # -- how far it is

    def is_done(self, index: int) -> bool:
        at = bisect.bisect_right(self.done, [index, len(self.files) + 1]) - 1
        return at >= 0 and index < self.done[at][1]

    def finished(self, index: int) -> None:
        """Notes that a file needs nothing more, whatever became of it."""
        at = bisect.bisect_right(self.done, [index, 0])
        self.done.insert(at, [index, index + 1])
        if at + 1 < len(self.done) and self.done[at + 1][0] == index + 1:
            self.done[at][1] = self.done.pop(at + 1)[1]
        if at and self.done[at - 1][1] == index:
            self.done[at - 1][1] = self.done.pop(at)[1]
        self.done_bytes += self.files[index][1]
        # A file replaced twice after a crash is no harm; one written next to it twice is.
        self.save(every=1.0 if self.replace and not self.by_length else 0.0)

    def save(self, *more: list[str], every: float = 0.0) -> None:
        stagings = [[folder, staging[0]] for folder, staging in self.stagings.items()]
        self.ctx.checkpoint({
            **self.moved, "done": self.done, "stagings": [*stagings, *more], "outputs": self.outputs,
            "trashed": self.trashed,
            "done_files": self.done_files, "length_files": self.length_files, "sums": self.sums,
            "encodings": self.encodings, "skipped": self.skipped, "skipped_why": self.skipped_why}, every=every)

    def progress(self) -> None:
        done = self.done_bytes + sum(min(w.read, w.size) for w in self.at_work.values())
        count = sum(after - first for first, after in self.done)
        self.ctx.progress(done=done, total=max(self.total, done),
                          message=f"{min(count + 1, len(self.files))}/{len(self.files)}")

    def skip(self, index: int, path: str, why: str) -> None:
        self.skipped_why[why] = self.skipped_why.get(why, 0) + 1
        bisect.insort(self.skipped, [index, path, why])
        del self.skipped[_SHOWN:]

    def add(self, index: int, path: str, made: str, stats: Stats) -> None:
        self.done_files += 1
        for name in _SUMS:
            self.sums[name] += getattr(stats, name)
        for encoding, n in stats.encodings.items():
            self.encodings[encoding] = self.encodings.get(encoding, 0) + n
        bisect.insort(self.outputs, [index, path, made, stats.lines_in, stats.lines_out])
        del self.outputs[_SHOWN:]

    def left_out(self, index: int, exc: StorageError) -> None:
        """Skips a file for what went wrong with it, or stops the job."""
        if exc.code == "changed" and self.replaced_before(index):
            self.done_files += 1  # counted now: the attempt that did it was killed before it saved that
            self.trashed += 1
            return
        if isinstance(exc, TextError) and exc.code == "skipped":
            why = exc.message
        elif exc.code in (("changed", "not_enough_space", "long_line") if isinstance(exc, TextError)
                          else ("not_found", "permission_denied")):
            why = exc.code
        else:
            raise exc
        self.skip(index, self.files[index][0], why)

    def replaced_before(self, index: int) -> bool:
        """Whether a file that is no longer what it was when the job began was tidied by an
        earlier attempt of this job, killed before it could save that: then its original is
        in the trash, put there since the job was made. It is done, not to be tidied again."""
        from sqlalchemy import select

        from .models import Job, TrashItem

        path = self.files[index][0]
        original = (self.originals or {}).get(path)
        if not (self.replace and not self.by_length and original):
            return False
        with self.ctx.sessions() as s:
            job = s.get(Job, self.ctx.job_id)
            return job is not None and s.scalar(select(TrashItem.id).where(
                TrashItem.location_id == self.location.id, TrashItem.original_path == path,
                TrashItem.kind == "file", TrashItem.size == original[3],
                TrashItem.deleted_at >= job.created_at).limit(1)) is not None

    # -- one file

    def steps(self, path: str) -> dict:
        # Send a helper just this file's structure, never the whole batch.
        if self.shapes is None:
            return self.params
        return {**self.params, "structure": self.shapes[path]}

    def begin(self, index: int) -> _Work:
        path, size = self.files[index]
        folder, name = split(path)
        needs = 0
        busy = sum(w.size for w in self.at_work.values())
        dest_space(self.adapter, folder, size + busy)
        if size > MEMORY_LIMIT and not (self.memory and _bulk(self.params)
                                        and _lines_fit(self.adapter, path, size, self.params, self.memory)):
            needs = tmp_needed(self.adapter, [(path, size)], self.params)
            tmp_space(self.ctx, folder, needs + busy + sum(w.needs for w in self.at_work.values()))
        before = _original(self.adapter, path, self.originals)
        work = _Work(index, path, size, folder, name, before, workdir_for(self.ctx, "merge"), needs)
        if folder not in self.stagings:
            self.close_stagings(idle=True)
            self.stagings[folder] = [*self.adapter.create_staging(folder), 0]
            self.save()
        staging = self.stagings[folder]
        work.fd = os.open(f"{index}", _NEW_FILE, 0o644, dir_fd=staging[1])
        staging[2] += 1
        self.at_work[index] = work
        return work

    def close_stagings(self, idle: bool = False) -> None:
        for folder, (name, fd, count) in list(self.stagings.items()):
            if not idle or not count:
                del self.stagings[folder]
                os.close(fd)
                with contextlib.suppress(StorageError):
                    self.adapter.remove_staging(folder, name)

    def end(self, work: _Work) -> None:
        """Clears away what a file needed while it was tidied."""
        if self.at_work.pop(work.index, None) is None:
            return
        os.close(work.fd)
        shutil.rmtree(work.workdir, ignore_errors=True)
        staging = self.stagings[work.folder]
        staging[2] -= 1
        with contextlib.suppress(OSError):  # gone when it was put in its place
            os.unlink(f"{work.index}", dir_fd=staging[1])

    def place(self, work: _Work, stats: Stats) -> None:
        """Puts the new file where it belongs, the original in the trash with ``replace``."""
        from .tasks import free_name

        staging = self.stagings[work.folder][0]
        item = f"{work.index}"
        if self.replace:
            now = self.adapter.stat(work.path)
            if file_identity(now) != file_identity(work.before):
                raise TextError(work.path, "the file changed while it was read", "changed", 409)
            _same_permissions(work.fd, now)
            trash_path = self.adapter.move_to_trash(work.path)
            try:
                info = self.adapter.adopt_staging(work.folder, staging, item, work.name)
            except StorageError:
                self.adapter.restore_from_trash(trash_path, work.path)
                raise
            self.replaced(work, trash_path, info)
            self.trashed += 1
        else:
            _same_permissions(work.fd, work.before)
            stem, ext = _stem(work.name)
            name = free_name(self.adapter, work.folder, fit_name(stem, self.suffix, ext), False)
            info = self.adapter.adopt_staging(work.folder, staging, item, name)
            created(self.ctx, self.location, info)
        self.add(work.index, work.path, info.path, stats)

    def replaced(self, work: _Work, trash_path: str, info: EntryInfo) -> None:
        """The index, trash list and events of a file whose new version took its place, all
        in one go: with thousands of small files this is most of the work."""
        from .models import TrashItem
        from .types import utcnow

        def trashed() -> TrashItem:
            return TrashItem(location_id=self.location.id, original_path=work.path, trash_path=trash_path, kind="file",
                             size=work.before.size, files=1, deleted_by=self.ctx.created_by, deleted_at=utcnow())

        with self.ctx.sessions() as s:
            try:
                index_ops.record_created(s, self.location.id, info)
                s.add(trashed())
                s.commit()
            except IntegrityError:  # an index run found the file at the same moment
                s.rollback()
                s.add(trashed())  # the original must be found in the trash whatever happens
                s.commit()
        about = {"location_id": self.location.id, "path": work.path, "user_id": self.ctx.created_by}
        events.emit("file.removed", **about, trashed=True)
        events.emit("file.created", **about, kind=info.kind)

    def run(self) -> dict:
        todo = [i for i in range(len(self.files)) if not self.is_done(i)]
        whole, count = self.for_helpers(todo)
        try:
            if whole:
                self.together(whole, count)
            for index in todo:
                if not self.is_done(index):
                    (self.one_by_length if self.by_length else self.one)(index)
                    self.finished(index)
        except JobInterrupted:
            self.save()
            raise
        finally:
            for work in list(self.at_work.values()):
                self.end(work)
            self.close_stagings()
        return self.result()

    def one(self, index: int) -> None:
        self.ctx.check()
        try:
            work = self.begin(index)

            def on_bytes(n: int) -> None:
                work.read += n
                self.progress()

            try:
                self.place(work, _tidy_one(self.ctx, self.adapter, work.path, work.size, self.steps(work.path),
                                           Stats(), _FdOut(work.fd), work.workdir, on_bytes))
            finally:
                self.end(work)
        except SlowPattern:
            raise  # the next file would take as long: the job fails
        except StorageError as exc:
            self.left_out(index, exc)

    # -- many files at a time

    def for_helpers(self, todo: list[int]) -> tuple[list[int], int]:
        """The files given whole to helper processes, and how many helpers. A file is small
        enough when the others keep the helpers busy for as long as it takes one of them."""
        from . import textparallel
        from .storage.local import LocalStorage

        workers = textparallel.workers_for(self.ctx.settings)
        # With an expression of the user's no file is tidied in the job's own process
        # (PATTERN_SECONDS), so one helper is worth having too.
        fewest = 1 if user_patterns(self.params) else 2
        if self.by_length or workers < fewest or not isinstance(self.adapter, LocalStorage):
            return [], 0
        amount = sum(self.files[i][1] for i in todo)
        most = max(MEMORY_LIMIT, amount // workers, 4 * MEMORY_LIMIT if _bulk(self.params) else 0)
        whole = [i for i in todo if self.files[i][1] <= min(most, _WHOLE_MOST)]
        amount = sum(self.files[i][1] for i in whole)
        count = max(2 - fewest, min(workers, len(whole), amount // _PER_HELPER))
        return (whole, count) if whole and count >= fewest else ([], 0)

    def together(self, indexes: list[int], count: int) -> None:
        from . import textparallel

        spare = (textparallel._available_memory() or 0) // 2 // count
        self.memory = min(max(LINES_MEMORY, spare), 3 * LINES_MEMORY)

        def tasks():
            for index in indexes:
                try:
                    work = self.begin(index)
                except StorageError as exc:
                    self.left_out(index, exc)
                    self.finished(index)
                    continue
                yield ("whole", {"root": self.location.root, "path": work.path, "size": work.size,
                                 "params": self.steps(work.path), "workdir": work.workdir, "memory": self.memory},
                       [work.fd], work)

        def told(work: _Work, read: int) -> None:
            work.read = read
            self.progress()

        def done(work: _Work, reply: dict) -> None:
            try:
                if "error" in reply:
                    raise (TextError if reply["error"][2] in ("skipped", "changed", "long_line") else StorageError)(
                        *reply["error"][:2], code=reply["error"][2], status=reply["error"][3])
                self.place(work, reply["stats"])
            except StorageError as exc:
                self.left_out(work.index, exc)
            finally:
                self.end(work)
            self.finished(work.index)
            self.progress()

        textparallel._with_helpers(count, self.ctx.check, lambda helpers: helpers.run(tasks(), done, told))
        self.memory = 0

    # -- a file per length

    def one_by_length(self, index: int) -> None:
        from .archives import record_trashed

        ctx, adapter = self.ctx, self.adapter
        path, size = self.files[index]
        folder, base = split(path)
        ctx.check()
        stats = Stats()
        read = 0

        def on_bytes(n: int) -> None:
            nonlocal read
            read += n
            ctx.progress(done=self.done_bytes + min(read, size), total=self.total,
                         message=f"{min(index + 1, len(self.files))}/{len(self.files)}")

        try:
            params = self.steps(path)
            if per_file(params):
                shape = file_structure(adapter, path, size, params)
                if shape is None:
                    raise TextError(path, "no_structure", "skipped")  # kept as it is
                params = {**params, "structure": shape}
            dest_space(adapter, folder, size)
            if size > MEMORY_LIMIT:
                tmp_space(ctx, folder, tmp_needed(adapter, [(path, size)], params) + 2 * size)
            before = _original(adapter, path, self.originals)
            made = _lengths(ctx, adapter, [(path, size)], size, params, stats, folder, base, on_bytes,
                            lambda staging: self.save([folder, staging]))
            if not made:
                raise TextError(path, stats.skipped[0][1] if stats.skipped else "empty", "skipped")
            self.length_files += len(made)
            if self.replace:  # its lines are all written: now the file itself may go
                try:
                    now = adapter.stat(path)
                    if file_identity(now) != file_identity(before):
                        raise StorageError(path, "the file changed while it was read", code="changed")
                    record_trashed(ctx, self.location, [(path, adapter.move_to_trash(path), before)])
                    self.trashed += 1
                except StorageError as exc:
                    self.skip(index, path, exc.code or "not moved to the trash")
        except SlowPattern:
            raise
        except StorageError as exc:
            self.left_out(index, exc)
            return
        for _length, item, _count in made:
            created(ctx, self.location, item)
        self.add(index, path, made[0][1].path, stats)

    def result(self) -> dict:
        skipped = [[path, why] for _, path, why in self.skipped]
        if not self.done_files and set(self.skipped_why) == {"no_structure"}:
            raise TextError("", "no structure was found in any of the files", "no_structure")
        if not self.done_files:
            raise TextError("", "none of the files could be read"
                            + (f": {skipped[0][0]} ({skipped[0][1]})" if skipped else ""), "no_text_files")
        self.ctx.progress(done=self.total, total=self.total, message="done", force=True)
        return {
            **self.moved, "each": True, "replace": self.replace, "files": self.done_files, "path": self.outputs[0][2],
            "outputs": [x[1:] for x in self.outputs], **self.sums,
            **({"length_files": self.length_files} if self.by_length else {}),
            "trashed": self.trashed, "encodings": self.encodings, "skipped": skipped,
            "skipped_count": sum(self.skipped_why.values()), "skipped_why": self.skipped_why,
        }


def _stem(name: str) -> tuple[str, str]:
    stem, ext = os.path.splitext(name)
    return (stem, ext) if stem else (name, "")


def _same_permissions(fd: int, original: EntryInfo) -> None:
    """Gives the file made of ``original`` alone, in its place or beside it, the permissions
    of that one, as a saved file and a copy have them: a file only its owner could read is
    not one everybody can read once it is tidied. Never set-user-ID and the like."""
    with contextlib.suppress(OSError):
        os.fchmod(fd, stat.S_IMODE(original.mode) & 0o777)


NAME_BYTES = 255  # a file name is no longer, on the file systems in use


def fit_name(stem: str, tail: str, ext: str = "") -> str:
    """``stem + tail + ext``, a name made from the name of a file that is there, with less
    of ``stem`` when it would be longer than a name may be: "a (tidy).txt" of a name that
    is 250 bytes itself could not be made, and the job failed on it. Room is left for the
    number a name gets when it is taken (" (2)")."""
    room = NAME_BYTES - len(" (9999)") - len(f"{tail}{ext}".encode("utf-8", "replace"))
    whole = stem.encode("utf-8", "replace")
    if len(whole) > room > 0:
        stem = whole[:room].decode("utf-8", "ignore") or stem[:1]
    return f"{stem}{tail}{ext}"
