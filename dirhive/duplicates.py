# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Duplicate files: files in a location with the same contents.

A scan works from the index. Only files whose size another file shares can be
duplicates; of those, a "quick" hash of the size and the first and last 64 KiB is taken,
and only files whose quick hash matches another's are read completely. Hard links to one
file count as one copy. Hashes are kept and reused while a file's size, modification
time and inode stay the same, so a second scan reads only what changed.

Removing duplicates compares the files byte by byte again first, then moves the extra
copies to the trash, or replaces them with hard links to the copy that is kept.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.orm import Session

from . import events, index_ops
from .jobs import FINISHED, QUEUED, RUNNING, JobContext, register
from .models import ContentHash, Entry, Job, Location, TrashItem
from .indexer import _i64
from .paths import normalize
from .storage import adapter_for
from .storage.base import StorageAdapter, StorageError
from .types import utcnow

SCAN = "duplicates"
RESOLVE = "dedupe"
EDGE = 64 * 1024  # bytes from each end in a quick hash
SMALL = 2 * EDGE  # files this small are hashed whole at once
CHUNK = 1024 * 1024
SIZES_PER_BATCH = 400


def scan_key(location_id: int) -> str:
    return f"duplicates:{location_id}"


def _subtree(path: str):
    if not path:
        return True
    return or_(Entry.path == path, and_(Entry.path >= path + "/", Entry.path < path + "0"))


def _fresh():
    return and_(ContentHash.entry_id == Entry.id, ContentHash.size == Entry.size,
                ContentHash.mtime_ns == Entry.mtime_ns, ContentHash.inode == Entry.inode)


# -- hashing ------------------------------------------------------------------------------


class Changed(Exception):
    """The file is no longer the one the index describes."""


def _open(adapter: StorageAdapter, entry) -> object:
    handle = adapter.open_read(entry.path)
    st = os.fstat(handle.fileno())
    if (st.st_size, st.st_mtime_ns, _i64(st.st_ino)) != (entry.size, entry.mtime_ns, entry.inode):
        handle.close()
        raise Changed(entry.path)
    return handle


def _read_all(handle, digest, check: Callable[[], None], count: Callable[[int], None]) -> None:
    while chunk := handle.read(CHUNK):
        digest.update(chunk)
        count(len(chunk))
        check()


def quick_and_small(handle, size: int, count: Callable[[int], None]) -> tuple[str, str | None]:
    """The quick hash, and the full one too when the file is small enough to read whole."""
    if size <= SMALL:
        data = handle.read(SMALL + 1)
        count(len(data))
        full = hashlib.blake2b(data, digest_size=32).hexdigest()
        return full[:32], full
    quick = hashlib.blake2b(size.to_bytes(8, "little"), digest_size=16)
    head = handle.read(EDGE)
    handle.seek(size - EDGE)
    tail = handle.read(EDGE)
    count(len(head) + len(tail))
    quick.update(head)
    quick.update(tail)
    return quick.hexdigest(), None


def full_hash(handle, check: Callable[[], None], count: Callable[[int], None]) -> str:
    handle.seek(0)
    digest = hashlib.blake2b(digest_size=32)
    _read_all(handle, digest, check, count)
    return digest.hexdigest()


@register(SCAN, resumable=True)
def scan(ctx: JobContext, params: dict) -> dict:
    """Hash what is needed to find the duplicates in a location (or one folder of it).
    Retrying is cheap: hashes already taken are kept."""
    location_id = int(params["location_id"])
    path = normalize(params.get("path") or "")
    min_size = max(1, int(params.get("min_size") or 1))
    with ctx.sessions() as s:
        location = s.get(Location, location_id)
        if location is None:
            raise LookupError("the location no longer exists")
        if not location.enabled:
            raise RuntimeError(f"location {location.name} is turned off")
        adapter = adapter_for(location)
        candidates = (select(Entry.size, func.count().label("n"))
                      .where(Entry.location_id == location_id, Entry.kind == "file",
                             Entry.size >= min_size, _subtree(path))
                      .group_by(Entry.size).having(func.count(func.distinct(Entry.inode)) > 1))
        sizes = [(size, n) for size, n in s.execute(candidates)]
    total = sum(n for _, n in sizes)
    stats = {"candidates": total, "hashed": 0, "reused": 0, "changed": 0, "unreadable": 0, "read_bytes": 0}
    seen = 0

    def count(n: int) -> None:
        stats["read_bytes"] += n

    for start in range(0, len(sizes), SIZES_PER_BATCH):
        batch = [size for size, _ in sizes[start:start + SIZES_PER_BATCH]]
        with ctx.sessions() as s:
            rows = s.execute(
                select(Entry.id, Entry.path, Entry.size, Entry.mtime_ns, Entry.inode, Entry.dev,
                       ContentHash.quick, ContentHash.full)
                .outerjoin(ContentHash, _fresh())
                .where(Entry.location_id == location_id, Entry.kind == "file",
                       Entry.size.in_(batch), _subtree(path))
            ).all()
        by_size: dict[int, list] = {}
        for row in rows:
            by_size.setdefault(row.size, []).append(row)
        new: dict[int, dict] = {}  # entry id -> hash row values
        for size, files in by_size.items():
            ctx.check()
            # One representative per inode: hard links are one copy, hashed once.
            copies: dict[tuple[int, int], list] = {}
            for row in files:
                copies.setdefault((row.dev, row.inode), []).append(row)
            if len(copies) < 2:
                seen += len(files)
                continue
            quick: dict[tuple[int, int], str] = {}
            full: dict[tuple[int, int], str | None] = {}
            for key, links in copies.items():
                known = next((r for r in links if r.quick), None)
                if known is not None:
                    quick[key], full[key] = known.quick, known.full
                    stats["reused"] += 1
                    continue
                try:
                    with _open(adapter, links[0]) as handle:
                        quick[key], full[key] = quick_and_small(handle, size, count)
                    stats["hashed"] += 1
                except Changed:
                    stats["changed"] += 1
                except (OSError, StorageError):
                    stats["unreadable"] += 1
            # Read whole only the files whose quick hash another copy shares.
            groups: dict[str, list] = {}
            for key, value in quick.items():
                groups.setdefault(value, []).append(key)
            for keys in groups.values():
                if len(keys) < 2:
                    continue
                for key in keys:
                    if full.get(key):
                        continue
                    try:
                        with _open(adapter, copies[key][0]) as handle:
                            full[key] = full_hash(handle, ctx.check, count)
                    except Changed:
                        stats["changed"] += 1
                        quick.pop(key, None)
                    except (OSError, StorageError):
                        stats["unreadable"] += 1
                        quick.pop(key, None)
                    ctx.progress(done=seen, total=total, message=copies[key][0].path)
            for key, links in copies.items():
                if key not in quick:
                    continue
                for row in links:
                    if row.quick == quick[key] and row.full == full.get(key):
                        continue
                    new[row.id] = {"entry_id": row.id, "location_id": location_id, "size": row.size,
                                   "mtime_ns": row.mtime_ns, "inode": row.inode, "quick": quick[key],
                                   "full": full.get(key), "hashed_at": utcnow()}
            seen += len(files)
            ctx.progress(done=seen, total=total, message=files[0].path)
        if new:
            with ctx.sessions() as s:
                ids = list(new)
                for i in range(0, len(ids), 500):
                    part = ids[i:i + 500]
                    s.execute(delete(ContentHash).where(ContentHash.entry_id.in_(part)))
                    # Entries removed by the indexer meanwhile would break the foreign key.
                    alive = set(s.scalars(select(Entry.id).where(Entry.id.in_(part))))
                    s.execute(ContentHash.__table__.insert(), [new[x] for x in part if x in alive])
                s.commit()
    ctx.progress(done=total, total=total, message="done", force=True)
    with ctx.sessions() as s:
        summary = totals(s, location_id, path)
    return {**stats, **summary, "path": path, "min_size": min_size}


# -- reading the results ------------------------------------------------------------------


def _groups_query(location_id: int, path: str):
    copies = func.count(func.distinct(Entry.inode))
    return (select(ContentHash.full.label("hash"), Entry.size.label("size"), copies.label("copies"),
                   func.count().label("files"), ((copies - 1) * Entry.size).label("wasted"))
            .join(Entry, _fresh())
            .where(ContentHash.location_id == location_id, ContentHash.full.is_not(None),
                   Entry.kind == "file", _subtree(path))
            .group_by(ContentHash.full, Entry.size)
            .having(copies > 1))


def totals(s: Session, location_id: int, path: str = "") -> dict:
    q = _groups_query(location_id, path).subquery()
    groups, files, wasted = s.execute(
        select(func.count(), func.coalesce(func.sum(q.c.files), 0), func.coalesce(func.sum(q.c.wasted), 0))
    ).one()
    return {"groups": int(groups), "files": int(files), "wasted_bytes": int(wasted)}


def list_groups(s: Session, location_id: int, path: str, limit: int, offset: int) -> list[dict]:
    wasted = (func.count(func.distinct(Entry.inode)) - 1) * Entry.size
    q = _groups_query(location_id, path).order_by(wasted.desc(), ContentHash.full).limit(limit).offset(offset)
    groups = [dict(r._mapping) for r in s.execute(q)]
    if not groups:
        return []
    members = s.execute(
        select(ContentHash.full, Entry.path, Entry.name, Entry.mtime_ns, Entry.inode, Entry.dev, Entry.nlink)
        .join(Entry, _fresh())
        .where(ContentHash.location_id == location_id, ContentHash.full.in_([g["hash"] for g in groups]),
               Entry.kind == "file", _subtree(path))
        .order_by(Entry.path)
    ).all()
    by_hash: dict[str, list] = {}
    for m in members:
        by_hash.setdefault(m.full, []).append(m)
    for g in groups:
        rows = by_hash.get(g["hash"], [])
        inodes: dict[tuple[int, int], int] = {}
        for m in rows:
            inodes[(m.dev, m.inode)] = inodes.get((m.dev, m.inode), 0) + 1
        g["items"] = [{"path": m.path, "name": m.name, "mtime_ns": m.mtime_ns,
                       "linked": inodes[(m.dev, m.inode)] > 1, "copy": list(inodes).index((m.dev, m.inode))}
                      for m in rows]
    return groups


def last_scan(s: Session, location_id: int) -> tuple[Job | None, Job | None]:
    """The scan running or waiting now, and the last one that finished."""
    active = s.scalars(select(Job).where(Job.kind == SCAN, Job.location_id == location_id,
                                         Job.state.in_((QUEUED, RUNNING))).order_by(Job.id.desc())).first()
    done = s.scalars(select(Job).where(Job.kind == SCAN, Job.location_id == location_id,
                                       Job.state.in_(FINISHED)).order_by(Job.id.desc())).first()
    return active, done


# -- removing duplicates ------------------------------------------------------------------


def _same(a, b, check: Callable[[], None], count: Callable[[int], None]) -> bool:
    while True:
        x = a.read(CHUNK)
        y = b.read(CHUNK)
        if x != y:
            return False
        if not x:
            return True
        count(len(x))
        check()


@register(RESOLVE)
def resolve(ctx: JobContext, params: dict) -> dict:
    """params: location_id, keep (path), others (paths), action: trash | link."""
    location_id = int(params["location_id"])
    keep = normalize(params["keep"])
    action = params["action"]
    others = [normalize(p) for p in params["others"]]
    with ctx.sessions() as s:
        location = s.get(Location, location_id)
        if location is None:
            raise LookupError("the location no longer exists")
        adapter = adapter_for(location)
    done: list[str] = []
    skipped: list[list[str]] = []
    freed = 0
    compared = 0

    def count(n: int) -> None:
        nonlocal compared
        compared += n

    for i, other in enumerate(others):
        ctx.check()
        ctx.progress(done=i, total=len(others), message=other)
        try:
            with adapter.open_read(keep) as a, adapter.open_read(other) as b:
                sa, sb = os.fstat(a.fileno()), os.fstat(b.fileno())
                if (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino):
                    skipped.append([other, "already_linked"])
                    continue
                if sa.st_size != sb.st_size or not _same(a, b, ctx.check, count):
                    skipped.append([other, "contents_differ"])
                    continue
                expect = (sb.st_ino, sb.st_size, sb.st_mtime_ns)
                expect_keep = (sa.st_ino, sa.st_size, sa.st_mtime_ns)
            if action == "trash":
                kind = adapter.stat(other).kind
                trash_path = adapter.move_to_trash(other)
                with ctx.sessions() as s:
                    size, files, _ = index_ops.record_removed(s, location_id, other)
                    s.add(TrashItem(location_id=location_id, original_path=other, trash_path=trash_path,
                                    kind=kind, size=size, files=files, deleted_by=ctx.created_by,
                                    deleted_at=utcnow()))
                    s.commit()
                events.emit("file.removed", location_id=location_id, path=other, user_id=ctx.created_by,
                            trashed=True)
            else:
                info = adapter.replace_with_link(keep, other, expect=expect, expect_source=expect_keep)
                with ctx.sessions() as s:
                    index_ops.record_created(s, location_id, info)
                    index_ops.record_created(s, location_id, adapter.stat(keep))
                    s.commit()
                events.emit("file.created", location_id=location_id, path=other, kind="file",
                            user_id=ctx.created_by, replaced=True)
            done.append(other)
            freed += sb.st_size
        except StorageError as exc:
            skipped.append([other, exc.code])
    ctx.progress(done=len(others), total=len(others), message="done", force=True)
    return {"action": action, "keep": keep, "done": done, "skipped": skipped, "freed_bytes": freed,
            "compared_bytes": compared}
