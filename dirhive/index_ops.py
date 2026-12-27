# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Keep the index in step with file operations done through DirHive.

After an upload, a new folder, a move or a trash, the affected rows and the totals of
every folder above them are fixed straight away, so nobody has to wait for an index run.
If a parent folder is not in the index yet, nothing is recorded; the next index run
catches up.

An index run may be writing the same rows at the same moment (see dirhive.indexer): each
change here begins by taking the location's top row, and a row the run has just added is
updated, not added a second time.
"""

from __future__ import annotations

import os
from datetime import datetime

from sqlalchemy import Text, and_, delete, func, literal, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from . import bookmarks, shares
from .indexer import _NOT_LISTED, _i64, remove_below, take
from .models import Entry
from .storage.base import EntryInfo
from .types import utcnow


def parent_of(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def ancestors(path: str) -> list[str]:
    """"a/b/c" -> ["", "a", "a/b"]."""
    if not path:
        return []
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(len(parts))]


def get_entry(s: Session, location_id: int, path: str) -> Entry | None:
    return s.scalar(select(Entry).where(Entry.location_id == location_id, Entry.path == path))


def totals_of(entry: Entry) -> tuple[int, int, int]:
    """What an entry adds to the folders above it: (size, files, folders)."""
    if entry.kind == "dir":
        return entry.size, entry.tree_files, entry.tree_dirs + 1
    if entry.kind == "file":
        return entry.size, 1, 0
    return 0, 0, 0


def adjust_ancestors(s: Session, location_id: int, path: str, size: int, files: int, dirs: int) -> None:
    if not (size or files or dirs):
        return
    s.execute(
        update(Entry)
        .where(Entry.location_id == location_id, Entry.path.in_(ancestors(path)))
        .values(size=Entry.size + size, tree_files=Entry.tree_files + files,
                tree_dirs=Entry.tree_dirs + dirs)
        .execution_options(synchronize_session=False)
    )


def _stat_values(info: EntryInfo) -> dict:
    return {
        "kind": info.kind, "mtime_ns": info.mtime_ns, "ctime_ns": info.ctime_ns,
        "dev": _i64(info.dev), "inode": _i64(info.inode), "nlink": info.nlink, "mode": info.mode,
        "indexed_at": utcnow(),
    }


def _ext(name: str, kind: str) -> str:
    return os.path.splitext(name)[1][1:].lower()[:32] if kind == "file" else ""


def _subtree(location_id: int, path: str, *, include_self: bool = True):
    below = and_(Entry.path >= path + "/", Entry.path < path + "0")
    return and_(Entry.location_id == location_id, or_(Entry.path == path, below) if include_self else below)


def _own_values(entry: Entry, info: EntryInfo) -> dict:
    """What the row of ``entry`` gets from the file or folder as it is now. A folder that an
    index run found and has not listed stays marked so: nobody has listed it here either."""
    values = _stat_values(info)
    if entry.kind == "dir" and info.kind == "dir" and entry.ctime_ns == _NOT_LISTED:
        values["ctime_ns"] = _NOT_LISTED
    return values


def record_created(s: Session, location_id: int, info: EntryInfo) -> Entry | None:
    """A new file or folder appeared at ``info.path`` (or a file was replaced)."""
    take(s, location_id)
    entry = _created(s, location_id, info)
    if entry is not None and info.kind == "file":
        shares.file_took_place(s, location_id, info.path, utcnow())
    return entry


def _created(s: Session, location_id: int, info: EntryInfo) -> Entry | None:
    for _again in range(2):
        existing = get_entry(s, location_id, info.path)
        if existing is not None and (existing.kind == "dir") != (info.kind == "dir"):
            record_removed(s, location_id, info.path)
            existing = None
        if existing is not None:
            before = totals_of(existing)
            for key, value in _own_values(existing, info).items():
                setattr(existing, key, value)
            if info.kind != "dir":
                existing.size = info.size
            after = totals_of(existing)
            adjust_ancestors(s, location_id, info.path, *(a - b for a, b in zip(after, before, strict=True)))
            s.flush()
            return existing
        parent = get_entry(s, location_id, parent_of(info.path))
        if parent is None or parent.kind != "dir":
            return None
        # An index run that goes through the folder at this moment finds the file too. If it
        # saved the row between the look above and here, there is nothing to add: the row
        # is updated the second time round. Adding it all the same failed the request,
        # after the file had been saved.
        s.flush()
        insert = postgresql.insert if s.get_bind().dialect.name == "postgresql" else sqlite.insert
        entry_id = s.execute(
            insert(Entry.__table__)
            .values(location_id=location_id, parent_id=parent.id, path=info.path, name=info.name,
                    ext=_ext(info.name, info.kind), sort_group=0 if info.kind == "dir" else 1,
                    size=0 if info.kind == "dir" else info.size, tree_files=0, tree_dirs=0,
                    **_stat_values(info))
            .on_conflict_do_nothing(index_elements=["location_id", "path"])
            .returning(Entry.__table__.c.id)
        ).scalar()
        if entry_id is not None:
            entry = s.get(Entry, entry_id)
            adjust_ancestors(s, location_id, info.path, *totals_of(entry))
            return entry
    return None


def record_removed(s: Session, location_id: int, path: str, *, when: datetime | None = None,
                   replaced: bool = False) -> tuple[int, int, int]:
    """``path`` (and everything under it) is gone. Returns what it had counted for. Under a
    folder of many entries the rows go a part at a time, each committed with whatever the
    session had changed before.

    Share links of it, and of what was in it, have nothing to share from now on
    (dirhive.shares.lose). ``when`` is the time that is written down for this: for what
    goes to the trash, give the trash item's ``deleted_at``, and restoring it brings the
    links back. With ``replaced``, the file at ``path`` made way for its new version, which
    is there already but comes into the index later (with an index run): its links stay."""
    take(s, location_id)
    if not replaced:
        shares.lose(s, location_id, path, when or utcnow())
    return _removed(s, location_id, path)


def _removed(s: Session, location_id: int, path: str) -> tuple[int, int, int]:
    entry = get_entry(s, location_id, path)
    if entry is None:
        return 0, 0, 0
    totals = totals_of(entry)
    if entry.kind == "dir":
        def go_on() -> None:  # a big folder goes a part at a time; the top row is given up with each commit
            s.commit()
            take(s, location_id)

        remove_below(s, location_id, path, go_on)
    s.execute(delete(Entry).where(_subtree(location_id, path)).execution_options(synchronize_session=False))
    adjust_ancestors(s, location_id, path, *(-t for t in totals))
    s.expire_all()
    return totals


def record_moved(s: Session, location_id: int, src: str, info: EntryInfo) -> Entry | None:
    """``src`` was renamed or moved to ``info.path``; its subtree keeps its rows and ids."""
    dst = info.path
    now = utcnow()
    take(s, location_id)
    if src != dst:
        # What the index still had at the destination is not what arrives there: its links
        # are not handed on to it (before the links of what moves get this path).
        shares.lose(s, location_id, dst, now)
    shares.follow_move(s, location_id, src, dst)  # it moved on disk, whatever the index knew
    bookmarks.follow_move(s, location_id, src, dst)
    entry = get_entry(s, location_id, src)
    new_parent = get_entry(s, location_id, parent_of(dst))
    if entry is None or new_parent is None or new_parent.kind != "dir":
        _removed(s, location_id, src)
        return record_created(s, location_id, info) if new_parent is not None else None
    _removed(s, location_id, dst)  # a stale row at the destination, if the index was behind
    totals = totals_of(entry)
    adjust_ancestors(s, location_id, src, *(-t for t in totals))
    if entry.kind == "dir":
        s.execute(
            update(Entry)
            .where(_subtree(location_id, src, include_self=False))
            .values(path=literal(dst, Text()) + func.substr(Entry.path, len(src) + 1, type_=Text()))
            .execution_options(synchronize_session=False)
        )
    s.execute(
        update(Entry)
        .where(Entry.id == entry.id)
        .values(path=dst, name=info.name, ext=_ext(info.name, info.kind), parent_id=new_parent.id,
                **_own_values(entry, info))
        .execution_options(synchronize_session=False)
    )
    adjust_ancestors(s, location_id, dst, *totals)
    if info.kind == "file":  # a file moved over a shared file (a program saving it) is its new version
        shares.file_took_place(s, location_id, dst, now)
    s.expire_all()
    return s.get(Entry, entry.id)
