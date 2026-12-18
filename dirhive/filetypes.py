# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""File types by extension, for search filters and space analysis.

Each extension belongs to one type at most; the first type in ``TYPES`` that lists it wins
(".ts" is a video here, not TypeScript: for disk space that is the one that matters).
"""

from __future__ import annotations

from .preview import AUDIO, IMAGE, TEXT, THUMB_IMAGE, THUMB_VIDEO, VIDEO

_LISTS: dict[str, set[str]] = {
    "video": {*VIDEO, *THUMB_VIDEO, "rmvb", "rm", "vob", "f4v", "mts", "divx", "asf"},
    "image": {*IMAGE, *THUMB_IMAGE, "heic", "heif", "psd", "raw", "cr2", "cr3", "nef", "arw",
              "dng", "orf", "rw2", "raf", "jxl"},
    "audio": {*AUDIO, "wma", "ape", "aiff", "aif", "mid", "midi", "amr", "m4b", "dsf", "dff"},
    "document": {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "odp", "rtf",
                 "epub", "mobi", "azw3", "djvu", "pages", "numbers", "key", "wps", "et", "dps",
                 "vsd", "vsdx", "pub", "xps"},
    "archive": {"zip", "7z", "rar", "tar", "gz", "tgz", "bz2", "tbz", "tbz2", "xz", "txz", "zst",
                "tzst", "lz", "lzma", "lz4", "cab", "iso", "img", "dmg", "wim", "001", "z01"},
    "text": set(TEXT),
}

TYPES: tuple[str, ...] = tuple(_LISTS)
EXTENSIONS: dict[str, frozenset[str]] = {}
_taken: set[str] = set()
for _name, _exts in _LISTS.items():
    EXTENSIONS[_name] = frozenset(_exts - _taken)
    _taken |= _exts
_TYPE_OF = {ext: name for name, exts in EXTENSIONS.items() for ext in exts}


def type_of(ext: str) -> str:
    """video, image, audio, document, archive, text or other."""
    return _TYPE_OF.get(ext.lower(), "other")
