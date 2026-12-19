# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Opening text files for editing, and writing them back the way they were stored.

A file is editable only if it decodes cleanly and encodes back to exactly the same bytes,
so saving never changes anything the user did not touch: its encoding (UTF-8, GB18030 or
UTF-16), its byte order mark and its line endings are kept. Text goes to the browser with
plain ``\\n`` line endings (a text box changes them to that anyway) and the original ones
are put back on saving.
"""

from __future__ import annotations

import codecs
from dataclasses import dataclass

from .storage.base import EntryInfo

EDIT_MAX = 2 * 1024 * 1024  # bytes: larger files can be previewed and downloaded, not edited
ENCODINGS = ("utf-8", "gb18030", "utf-16-le", "utf-16-be")
NEWLINES = {"lf": "\n", "crlf": "\r\n", "cr": "\r"}
_BOMS = {"utf-8": codecs.BOM_UTF8, "utf-16-le": codecs.BOM_UTF16_LE, "utf-16-be": codecs.BOM_UTF16_BE}


class NotEditable(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class EditableText:
    text: str  # with \n line endings
    encoding: str
    bom: bool
    newline: str  # lf | crlf | cr: the most common one in the file
    mixed_newlines: bool  # saving will make them all the same


def version_of(info: EntryInfo) -> str:
    """Changes whenever the file is replaced or written to (the same as its WebDAV ETag)."""
    return f"{info.inode:x}-{info.size:x}-{info.mtime_ns:x}"


def _newlines(text: str) -> tuple[str, bool]:
    crlf = text.count("\r\n")
    cr = text.count("\r") - crlf
    lf = text.count("\n") - crlf
    counts = {"lf": lf, "crlf": crlf, "cr": cr}
    used = [k for k, n in counts.items() if n]
    if not used:
        return "lf", False
    return max(used, key=lambda k: (counts[k], k == "lf")), len(used) > 1


def decode_for_edit(raw: bytes) -> EditableText:
    """``raw`` is the whole file."""
    text = encoding = None
    bom = False
    for name, mark in _BOMS.items():
        if raw.startswith(mark):
            encoding, bom = name, True
            try:
                text = raw[len(mark):].decode(name)
            except UnicodeDecodeError:
                raise NotEditable("unknown_encoding", f"this file starts like {name} text but is not") from None
            break
    if encoding is None:
        if b"\x00" in raw:
            raise NotEditable("binary_file", "this is not a text file")
        for name in ("utf-8", "gb18030"):
            try:
                text, encoding = raw.decode(name), name
                break
            except UnicodeDecodeError:
                continue
        else:
            raise NotEditable("unknown_encoding", "this file is not in an encoding DirHive can edit "
                                                  "(UTF-8, GB18030 or UTF-16)")
    if text is None:  # cannot happen: every branch above sets it or raises
        raise NotEditable("unknown_encoding", "this file could not be read as text")
    if (_BOMS[encoding] if bom else b"") + text.encode(encoding) != raw:
        raise NotEditable("unknown_encoding", "saving this file would change bytes you did not edit")
    newline, mixed = _newlines(text)
    return EditableText(text.replace("\r\n", "\n").replace("\r", "\n"), encoding, bom, newline, mixed)


def encode_for_save(text: str, encoding: str, bom: bool, newline: str) -> bytes:
    """Raises UnicodeEncodeError if the text has something the encoding cannot hold."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if newline != "lf":
        text = text.replace("\n", NEWLINES[newline])
    if encoding.startswith("utf-16"):
        bom = True  # without one, nothing (DirHive included) can tell it is UTF-16
    return (_BOMS[encoding] if bom and encoding in _BOMS else b"") + text.encode(encoding)
