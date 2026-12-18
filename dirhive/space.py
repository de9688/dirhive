# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Where the space goes: totals by file type and by age for a location or a folder.

Folder totals (size, files, folders, counting everything below) are kept in the index by
the indexer, so a folder's own numbers and its children's cost nothing; these queries add
up the files themselves and take longer the more files the folder holds (about a second
per million on an ordinary server).
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .filetypes import TYPES, type_of
from .models import Entry
from .search import MTIME_INDEX, SIZE_INDEX, Filters, conditions, use_index


def _files(s: Session, location_id: int, path: str, **kw) -> list:
    return conditions(s.get_bind().dialect.name, location_id, Filters(path=path, kind="file", **kw))


def _over_files(query, path: str, index: str):
    # For a whole location, an index that holds every column needed is read alone; in a
    # folder, the folder's range of paths.
    return use_index(query, None if path else index)


def by_type(s: Session, location_id: int, path: str = "", *, top_extensions: int = 20) -> dict:
    """Count and size of the files below ``path``, by type and by extension."""
    rows = s.execute(_over_files(
        select(Entry.ext, func.count(), func.coalesce(func.sum(Entry.size), 0))
        .where(*_files(s, location_id, path))
        .group_by(Entry.ext), path, SIZE_INDEX)
    ).all()
    types = {name: {"type": name, "count": 0, "size": 0} for name in (*TYPES, "other")}
    for ext, n, size in rows:
        bucket = types[type_of(ext)]
        bucket["count"] += n
        bucket["size"] += int(size)
    exts = sorted(rows, key=lambda r: (-int(r[2]), r[0]))[:top_extensions]
    return {
        "types": sorted(types.values(), key=lambda t: (-t["size"], t["type"])),
        "extensions": [{"ext": ext, "type": type_of(ext), "count": n, "size": int(size)}
                       for ext, n, size in exts],
        "files": sum(t["count"] for t in types.values()),
        "size": sum(t["size"] for t in types.values()),
    }


def older_than(s: Session, location_id: int, path: str, before_ns: int) -> dict:
    """Count and size of the files below ``path`` last modified before ``before_ns``."""
    n, size = s.execute(_over_files(
        select(func.count(), func.coalesce(func.sum(Entry.size), 0))
        .where(*_files(s, location_id, path, modified_before=before_ns)), path, MTIME_INDEX)
    ).one()
    return {"count": n, "size": int(size)}
