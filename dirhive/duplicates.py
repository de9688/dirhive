# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Duplicate files: files in a location with the same contents.

A scan works from the index. Only files whose size another file shares can be
duplicates; of those, a "quick" hash of the size and the first and last 64 KiB is taken,
and only files whose quick hash matches another's are read completely. Hard links to one
file count as one copy. Hashes are kept and reused while a file's size, modification
time and inode stay the same, so a second scan reads only what changed.

When there are many files (or bytes) to read in a location on this server, they are
hashed by helper processes, as many as the text tools use (textparallel,
``DIRHIVE_TEXT_WORKERS``), each given some files at a time.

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
from .jobs import FINISHED, QUEUED, RUNNING, JobContext, in_location, register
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


class _File:
    __slots__ = ("inode", "mtime_ns", "path", "size")

    def __init__(self, path: str, size: int, mtime_ns: int, inode: int):
        self.path, self.size, self.mtime_ns, self.inode = path, size, mtime_ns, inode


def _adder(box: list[int]) -> Callable[[int], None]:
    def add(n: int) -> None:
        box[0] += n
    return add


def hash_files(adapter: StorageAdapter, files: list, quick: bool,
               check: Callable[[], None] = lambda: None) -> list[tuple[str, object, int]]:
    """For each (path, size, mtime_ns, inode) of ``files``: ("ok", the quick and small hashes
    or the full one, bytes read), or ("changed" | "unreadable", None, bytes read). Run here
    or by a helper process (textparallel.task_hash)."""
    out: list[tuple[str, object, int]] = []
    for path, size, mtime_ns, inode in files:
        read = [0]
        count = _adder(read)
        try:
            with _open(adapter, _File(path, size, mtime_ns, inode)) as handle:
                value = quick_and_small(handle, size, count) if quick else full_hash(handle, check, count)
            out.append(("ok", value, read[0]))
        except Changed:
            out.append(("changed", None, read[0]))
        except (OSError, StorageError):
            out.append(("unreadable", None, read[0]))
    return out


BATCH_FILES = 256  # files a helper process hashes at a time
BATCH_BYTES = 64 * 1024 * 1024  # or bytes
PARALLEL_FILES = 64  # with fewer files (and bytes than BATCH_BYTES) to read, no helpers are used


class _Hasher:
    """Hashes files here or, for a location on this server with enough to read, by helper
    processes (started once for the scan)."""

    def __init__(self, ctx: JobContext, adapter: StorageAdapter, workers: int):
        from .storage.local import LocalStorage

        self.ctx = ctx
        self.adapter = adapter
        self.workers = workers
        self.local = isinstance(adapter, LocalStorage) and workers > 1
        self.helpers = None

    def run(self, todo: list, quick: bool, stats: dict, on_each: Callable[[object], None]) -> dict:
        """The hashes of each (key, row) of ``todo`` that could be read: {key: value}; the
        others are counted in ``stats``. on_each(row) is called after each."""
        out: dict = {}

        def finished(key, row, result) -> None:
            status, value, read = result
            stats["read_bytes"] += read
            if status == "ok":
                out[key] = value
            else:
                stats[status] += 1
            on_each(row)

        def reads(row) -> int:
            return min(row.size, SMALL + 1) if quick else row.size

        files = [(row.path, row.size, row.mtime_ns, row.inode) for _key, row in todo]
        if not self.local or len(todo) < 2 or (len(todo) < PARALLEL_FILES
                                               and sum(reads(r) for _k, r in todo) < BATCH_BYTES):
            for (key, row), one in zip(todo, files, strict=True):
                self.ctx.check()
                finished(key, row, hash_files(self.adapter, [one], quick, self.ctx.check)[0])
            return out
        if self.helpers is None:
            from .textparallel import Helpers

            self.helpers = Helpers(self.workers, self.ctx.check)

        def batches():
            first = 0
            size = 0
            for i, (_key, row) in enumerate(todo):
                if i > first and (i - first >= BATCH_FILES or size + reads(row) > BATCH_BYTES):
                    yield first, i
                    first, size = i, 0
                size += reads(row)
            if first < len(todo):
                yield first, len(todo)

        def done(span, results) -> None:
            for (key, row), result in zip(todo[span[0]:span[1]], results, strict=True):
                finished(key, row, result)

        self.helpers.run((("hash", {"root": self.adapter.root, "files": files[a:b], "quick": quick}, [], (a, b))
                          for a, b in batches()), done)
        return out

    def close(self, kill: bool = False) -> None:
        if self.helpers is not None:
            self.helpers.close(kill=kill)
            self.helpers = None


@register(SCAN, resumable=True, access=in_location)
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
    from .textparallel import workers_for

    hasher = _Hasher(ctx, adapter, workers_for(ctx.settings))
    try:
        return _scan(ctx, location_id, path, min_size, sizes, hasher)
    except BaseException:
        hasher.close(kill=True)
        raise
    finally:
        hasher.close()


def _scan(ctx: JobContext, location_id: int, path: str, min_size: int, sizes: list, hasher: _Hasher) -> dict:
    total = sum(n for _, n in sizes)
    stats = {"candidates": total, "hashed": 0, "reused": 0, "changed": 0, "unreadable": 0, "read_bytes": 0}
    seen = 0
    progress = {"seen": 0}

    def quick_done(row) -> None:
        progress["seen"] += 1
        ctx.progress(done=min(progress["seen"], total), total=total, message=row.path)

    def full_done(row) -> None:
        ctx.progress(done=min(progress["seen"], total), total=total, message=row.path)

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
        quick: dict[tuple[int, int, int], str] = {}  # by (size, dev, inode)
        full: dict[tuple[int, int, int], str | None] = {}
        copies: dict[tuple[int, int, int], list] = {}
        todo = []
        for size, files in by_size.items():
            # One representative per inode: hard links are one copy, hashed once.
            mine: dict[tuple[int, int, int], list] = {}
            for row in files:
                mine.setdefault((size, row.dev, row.inode), []).append(row)
            if len(mine) < 2:
                continue
            copies.update(mine)
            for key, links in mine.items():
                known = next((r for r in links if r.quick), None)
                if known is not None:
                    quick[key], full[key] = known.quick, known.full
                    stats["reused"] += 1
                else:
                    todo.append((key, links[0]))
        progress["seen"] = seen

        got = hasher.run(todo, True, stats, quick_done)
        for key, (q, f) in got.items():
            quick[key], full[key] = q, f
        stats["hashed"] += len(got)
        # Read whole only the files whose quick hash another copy of their size shares.
        groups: dict[tuple[int, str], list] = {}
        for key, value in quick.items():
            groups.setdefault((key[0], value), []).append(key)
        todo = [(key, copies[key][0]) for keys in groups.values() if len(keys) >= 2
                for key in keys if not full.get(key)]

        got = hasher.run(todo, False, stats, full_done)
        for key, _row in todo:
            if key in got:
                full[key] = got[key]
            else:
                quick.pop(key, None)
        for key, links in copies.items():
            if key not in quick:
                continue
            for row in links:
                if row.quick == quick[key] and row.full == full.get(key):
                    continue
                new[row.id] = {"entry_id": row.id, "location_id": location_id, "size": row.size,
                               "mtime_ns": row.mtime_ns, "inode": row.inode, "quick": quick[key],
                               "full": full.get(key), "hashed_at": utcnow()}
        seen += sum(len(files) for files in by_size.values())
        ctx.check()
        ctx.progress(done=min(seen, total), total=total, message=rows[-1].path if rows else "")
        if new:
            with ctx.sessions() as s:
                ids = list(new)
                for i in range(0, len(ids), 500):
                    part = ids[i:i + 500]
                    s.execute(delete(ContentHash).where(ContentHash.entry_id.in_(part)))
                    # A hash hangs on its file's row, and files are removed while a scan
                    # reads others for hours. The rows that are still there are held until
                    # the commit (PostgreSQL; on SQLite nobody else writes now): only looked
                    # at, one could go between the look and the insert, which then fails the
                    # scan. A row someone is changing at this moment is passed over, not
                    # waited for: they may be waiting for a row this transaction has.
                    alive = set(s.scalars(select(Entry.id).where(Entry.id.in_(part))
                                          .with_for_update(read=True, key_share=True, skip_locked=True)))
                    rows = [new[x] for x in part if x in alive]
                    if rows:  # with no rows this is an insert of one row of defaults, and fails
                        s.execute(ContentHash.__table__.insert(), rows)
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


@register(RESOLVE, access=in_location)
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
                    now = utcnow()  # also of the share links that lose it: restoring finds them by it
                    size, files, _ = index_ops.record_removed(s, location_id, other, when=now)
                    s.add(TrashItem(location_id=location_id, original_path=other, trash_path=trash_path,
                                    kind=kind, size=size, files=files, deleted_by=ctx.created_by,
                                    deleted_at=now))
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
