# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Paths inside a location: relative, '/'-separated, never escaping the root."""

from __future__ import annotations

import re
import uuid

# DirHive's own folder at the top of every local location (trash lives here). Names are
# compared in any letter case, for disks that ignore it (exFAT, SMB shares).
RESERVED_DIR = ".dirhive"

# Files and folders being written (uploads, copies) have hidden temporary names like this.
# They are left out of listings and the index, and users cannot create such names.
_TEMP_NAME = re.compile(r"^\.dirhive-[0-9a-f]{32}\.part$", re.IGNORECASE)


def is_temp_name(name: str) -> bool:
    return bool(_TEMP_NAME.match(name))


def new_temp_name() -> str:
    return f".dirhive-{uuid.uuid4().hex}.part"


class PathError(ValueError):
    code = "invalid_path"


def normalize(path: str | None, *, allow_reserved: bool = False) -> str:
    """Return the canonical relative form of ``path`` ("" is the location root).

    Rejects absolute paths, ``..``, NUL, names that are not valid UTF-8, names over
    255 bytes and, unless ``allow_reserved``, anything under DirHive's own folder.
    """
    if not path:
        return ""
    if "\x00" in path:
        raise PathError("paths cannot contain NUL characters")
    if path.startswith("/"):
        raise PathError("paths must be relative to the location root")
    parts: list[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise PathError("paths cannot contain '..'")
        try:
            size = len(part.encode("utf-8"))
        except UnicodeEncodeError:
            raise PathError("paths must be valid UTF-8") from None
        if size > 255:
            raise PathError("a file or folder name is longer than 255 bytes")
        if is_temp_name(part):
            raise PathError("this name is reserved for files DirHive is still writing")
        parts.append(part)
    if parts and parts[0].casefold() == RESERVED_DIR and not allow_reserved:
        raise PathError(f"{RESERVED_DIR} is reserved for DirHive")
    return "/".join(parts)


def split(path: str) -> tuple[str, str]:
    """("a/b", "c.txt") for "a/b/c.txt"; ("", "c.txt") for "c.txt"."""
    parent, _, name = path.rpartition("/")
    return parent, name


def join(parent: str, name: str) -> str:
    return f"{parent}/{name}" if parent else name
