# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Writes a zip file a piece at a time, without keeping its entries in memory.

The bytes are those zipfile writes to a file it cannot seek in: entries stored as they are,
each followed by its checksum and size. zipfile keeps about a kilobyte for every entry until
the archive is closed, which for a folder of millions of files is gigabytes; here the list
of entries that ends a zip file is collected in a temporary file instead.
"""

from __future__ import annotations

import struct
import tempfile
import zlib
from collections.abc import Iterable, Iterator

_ZIP64_LIMIT = (1 << 31) - 1  # sizes and places above it are written as 64-bit numbers
_COUNT_LIMIT = 0xFFFF
_KEEP = 1024 * 1024  # bytes of the list of entries held in memory before it goes to disk
_STORED = 0
_SIZES_FOLLOW = 0x08  # the checksum and sizes come after the data
_UTF8_NAME = 0x800
_UNIX = 3


class ZipStream:
    """``entry()`` for every file and folder, then ``end()``: each gives the next bytes of
    the zip file. Use it in a ``with`` block: it has a temporary file open."""

    def __init__(self, tmp_dir=None):
        self.offset = 0  # bytes given out so far
        self.count = 0
        self._entries = tempfile.SpooledTemporaryFile(max_size=_KEEP, dir=tmp_dir)  # noqa: SIM115 (closed on exit)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self._entries.close()

    def _out(self, data: bytes) -> bytes:
        self.offset += len(data)
        return data

    def entry(self, name: str, date_time: tuple, attributes: int, blocks: Iterable[bytes] = (),
              expected: int = 0) -> Iterator[bytes]:
        """One entry: ``name`` with "/" at its end for a folder, ``attributes`` as zip keeps
        them for Unix, ``blocks`` its contents and ``expected`` about how many bytes they
        are (an entry that may pass 4 GiB has to say so before its data)."""
        try:
            raw, flags = name.encode("ascii"), _SIZES_FOLLOW
        except UnicodeEncodeError:
            raw, flags = name.encode("utf-8"), _SIZES_FOLLOW | _UTF8_NAME
        year, month, day, hour, minute, second = date_time
        date = (year - 1980) << 9 | month << 5 | day
        time = hour << 11 | minute << 5 | second // 2
        wide = expected * 1.05 > _ZIP64_LIMIT
        version = 45 if wide else 20
        extra = struct.pack("<HHQQ", 1, 16, 0, 0) if wide else b""
        unknown = 0xFFFFFFFF if wide else 0
        start = self.offset
        yield self._out(struct.pack("<4s2B4HL2L2H", b"PK\x03\x04", version, 0, flags, _STORED, time, date,
                                    0, unknown, unknown, len(raw), len(extra)) + raw + extra)
        checksum = size = 0
        for block in blocks:
            checksum = zlib.crc32(block, checksum)
            size += len(block)
            if size > 0xFFFFFFFF and not wide:
                raise ValueError(f"{name} grew past 4 GiB while it was being read")
            yield self._out(block)
        yield self._out(struct.pack("<LLQQ" if wide else "<LLLL", 0x08074B50, checksum, size, size))

        large = []  # what does not fit in 32 bits goes in an extra field, in this order
        short_size, short_start = size, start
        if size > _ZIP64_LIMIT:
            large += [size, size]
            short_size = 0xFFFFFFFF
        if start > _ZIP64_LIMIT:
            large.append(start)
            short_start = 0xFFFFFFFF
        extra = struct.pack("<HH" + "Q" * len(large), 1, 8 * len(large), *large) if large else b""
        version = 45 if wide or large else 20
        self._entries.write(struct.pack("<4s4B4HL2L5H2L", b"PK\x01\x02", version, _UNIX, version, 0, flags,
                                        _STORED, time, date, checksum, short_size, short_size, len(raw),
                                        len(extra), 0, 0, 0, attributes, short_start) + raw + extra)
        self.count += 1

    def end(self) -> Iterator[bytes]:
        """The list of entries and what closes the file."""
        start, count, size = self.offset, self.count, self._entries.tell()
        self._entries.seek(0)
        while block := self._entries.read(1024 * 1024):
            yield self._out(block)
        if count > _COUNT_LIMIT or start > _ZIP64_LIMIT or size > _ZIP64_LIMIT:
            yield self._out(struct.pack("<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, count, count, size, start)
                            + struct.pack("<4sLQL", b"PK\x06\x07", 0, start + size, 1))
            count, size, start = min(count, 0xFFFF), min(size, 0xFFFFFFFF), min(start, 0xFFFFFFFF)
        yield self._out(struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, count, count, size, start, 0))
