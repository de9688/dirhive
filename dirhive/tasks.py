# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Built-in job handlers: indexing, and copying or moving files."""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import events, index_ops
from .indexer import Indexer, IndexStats
from .jobs import QUEUED, JobContext, active_job, enqueue, register
from .models import Entry, Job, Location
from .paths import PathError, join, normalize
from .storage import adapter_for
from .storage.base import NotFound, StorageAdapter, StorageError
from .types import utcnow

INDEX = "index"
TRANSFER = "transfer"
CONFLICT_CHOICES = ("rename", "skip", "fail")


def index_key(location_id: int) -> str:
    return f"index:{location_id}"


# -- scheduled indexing ------------------------------------------------------------------
#
# A location's options may hold "index_every_minutes": the worker then indexes it again that
# long after its last index run ended. Scheduled runs are quick (folders whose own times are
# unchanged are not listed again), but one is full whenever the last full run is older than
# settings.full_index_hours, so changes inside files are picked up at least that often.

SCHEDULE_MIN_MINUTES = 5
SCHEDULE_MAX_MINUTES = 7 * 24 * 60


def schedule_minutes(location: Location) -> int:
    try:
        return max(0, int((location.options or {}).get("index_every_minutes") or 0))
    except (TypeError, ValueError):
        return 0


def queue_scheduled_indexes(sessions, settings, now: datetime | None = None) -> list[int]:
    """Queue an index run for every location whose schedule says it is due; returns the
    new jobs' ids."""
    now = now or utcnow()
    queued = []
    with sessions() as s:
        for location in s.scalars(select(Location).where(Location.enabled.is_(True))):
            minutes = schedule_minutes(location)
            if not minutes or active_job(s, index_key(location.id)) is not None:
                continue
            last = s.scalars(select(Job).where(Job.kind == INDEX, Job.location_id == location.id)
                             .order_by(Job.id.desc()).limit(1)).first()
            if last is not None and now - (last.finished_at or last.created_at) < timedelta(minutes=minutes):
                continue
            full = (location.last_full_indexed_at is None
                    or now - location.last_full_indexed_at >= timedelta(hours=settings.full_index_hours))
            job = enqueue(s, INDEX, {"location_id": location.id, "path": "", "quick": not full,
                                     "scheduled": True},
                          location_id=location.id, concurrency_key=index_key(location.id))
            queued.append(job.id)
        s.commit()
    return queued


def queue_index(s: Session, location_id: int, path: str, user_id: int | None) -> Job:
    """Make sure ``path`` (a folder in the index; "" for everything) gets indexed soon.

    A queued job that already covers it is reused; a running one is not, because it may
    have passed that folder already.
    """
    for job in s.scalars(select(Job).where(Job.kind == INDEX, Job.location_id == location_id,
                                           Job.state == QUEUED)):
        queued = (job.params or {}).get("path") or ""
        if queued == "" or path == queued or path.startswith(queued + "/"):
            return job
    return enqueue(s, INDEX, {"location_id": location_id, "path": path}, location_id=location_id,
                   created_by=user_id, concurrency_key=index_key(location_id))


@register(INDEX)
def index_location(ctx: JobContext, params: dict) -> dict:
    location_id = int(params["location_id"])
    with ctx.sessions() as s:
        location = s.get(Location, location_id)
        if location is None:
            raise LookupError(f"location {location_id} no longer exists")
        if not location.enabled:
            raise RuntimeError(f"location {location.name} is turned off")
        adapter = adapter_for(location)
        one_filesystem = bool((location.options or {}).get("one_filesystem", True))

    def report(stats: IndexStats, current: str) -> None:
        ctx.progress(done=stats.dirs + stats.files + stats.others, message=current or "/")

    path = params.get("path") or ""
    quick = bool(params.get("quick"))
    started = utcnow()
    stats = Indexer(ctx.sessions, location_id, adapter, check=ctx.check, progress=report,
                    one_filesystem=one_filesystem, path=path, quick=quick).run()
    if not path:
        # The times the run started: anything changed after that may not have been seen.
        values = {"last_indexed_at": started} if quick else {
            "last_indexed_at": started, "last_full_indexed_at": started}
        with ctx.sessions() as s:
            s.execute(update(Location).where(Location.id == location_id).values(**values))
            s.commit()
    ctx.progress(done=stats.dirs + stats.files + stats.others, message="done", force=True)
    return stats.as_dict()


# -- copy and move ----------------------------------------------------------------------
#
# params: {"op": "copy" | "move", "source_location_id": int, "paths": [str, ...],
#          "target_location_id": int, "target": str, "on_conflict": "rename" | "skip" | "fail"}
#
# Each item is copied to a hidden name in the target folder and renamed into place only
# when complete. A move first tries a plain rename (same filesystem); otherwise it copies,
# then deletes the original, and only when everything was copied. Progress is saved after
# every item, so a job that is retried or taken over by another worker skips finished items.


def _exists(adapter: StorageAdapter, path: str) -> bool:
    try:
        adapter.stat(path)
    except NotFound:
        return False
    return True


def free_name(adapter: StorageAdapter, folder: str, name: str, is_dir: bool) -> str:
    """``name`` if it is free in ``folder``, else "name (2).ext", "name (3).ext", ..."""
    if not _exists(adapter, join(folder, name)):
        return name
    stem, ext = (name, "") if is_dir else os.path.splitext(name)
    if not stem:  # ".bashrc"
        stem, ext = name, ""
    for n in range(2, 10000):
        candidate = f"{stem} ({n}){ext}"
        if len(candidate.encode()) <= 255 and not _exists(adapter, join(folder, candidate)):
            return candidate
    raise StorageError(join(folder, name), "no free name was found", code="already_exists", status=409)


def _total_bytes(s: Session, location_id: int, adapter: StorageAdapter, paths: list[str]) -> int:
    total = 0
    for path in paths:
        entry = s.scalar(select(Entry).where(Entry.location_id == location_id, Entry.path == path))
        if entry is not None:
            total += entry.size
            continue
        try:
            info = adapter.stat(path)
        except StorageError:
            continue
        if info.kind == "file":
            total += info.size
    return total


def _index_write(ctx: JobContext, fn) -> None:
    """Update the index; if it clashes with an index run, leave the fix to a later run."""
    with ctx.sessions() as s:
        try:
            fn(s)
            s.commit()
        except IntegrityError:
            s.rollback()
            ctx.log("the index could not be updated straight away; the next index run will",
                    level="warning")


@register(TRANSFER, resumable=True)
def transfer(ctx: JobContext, params: dict) -> dict:
    op = params["op"]
    if op not in ("copy", "move"):
        raise ValueError(f"unknown transfer operation {op!r}")
    on_conflict = params.get("on_conflict") or ("rename" if op == "copy" else "fail")
    src_id, dst_id = int(params["source_location_id"]), int(params["target_location_id"])
    target = normalize(params.get("target") or "")
    with ctx.sessions() as s:
        locations = {}
        for location_id in {src_id, dst_id}:
            location = s.get(Location, location_id)
            if location is None:
                raise LookupError(f"location {location_id} no longer exists")
            if not location.enabled:
                raise RuntimeError(f"location {location.name} is turned off")
            locations[location_id] = location
        src, dst = adapter_for(locations[src_id]), adapter_for(locations[dst_id])
        one_filesystem = bool((locations[src_id].options or {}).get("one_filesystem", True))
        items = ctx.resume.get("items") or [{"path": p, "state": "pending"} for p in params["paths"]]
        todo = [i["path"] for i in items if i["state"] not in ("done", "skipped")]
        total = _total_bytes(s, src_id, src, todo)

    if dst.stat(target).kind != "dir":
        raise StorageError(target, "the target is not a folder", code="not_a_directory", status=400)
    copied = 0

    def on_bytes(n: int) -> None:
        nonlocal copied
        copied += n
        ctx.progress(done=copied, total=max(total, copied))

    def save() -> None:
        ctx.checkpoint({"op": op, "items": items})

    ctx.progress(done=0, total=total, message="", force=True)
    for item in items:
        if item["state"] in ("done", "skipped"):
            continue
        ctx.check()
        path = item["path"]
        ctx.progress(message=path, force=True)
        item.pop("error", None)
        try:
            if item["state"] == "copied":  # a move that stopped after the copy was complete
                _delete_original(ctx, src, src_id, path)
                item["state"] = "done"
                save()
                continue
            path = normalize(path)
            if not path:
                raise PathError("the location root cannot be copied or moved")
            info = src.stat(path)
            name = path.rsplit("/", 1)[-1]
            if op == "move" and src_id == dst_id and index_ops.parent_of(path) == target:
                item.update(state="skipped", reason="same_folder")
                save()
                continue
            if _exists(dst, join(target, name)):
                if on_conflict == "skip":
                    item.update(state="skipped", reason="already_exists")
                    save()
                    continue
                if on_conflict == "rename":
                    name = free_name(dst, target, name, info.kind == "dir")
            to = join(target, name)
            item["to"] = to
            if op == "move":
                try:
                    moved = src.move_to(path, dst, to)
                except StorageError as exc:
                    if exc.code != "cross_device":
                        raise
                else:
                    _record_move(ctx, src_id, dst_id, path, moved)
                    on_bytes(info.size if info.kind == "file" else 0)
                    item["state"] = "done"
                    save()
                    continue
            made, stats = src.copy_to(path, dst, to, on_bytes=on_bytes, check=ctx.check,
                                      one_filesystem=one_filesystem)
            _record_new(ctx, dst_id, made)
            item.update(files=stats.files, bytes=stats.bytes)
            if stats.skipped_count:
                item.update(not_copied=stats.skipped_count, not_copied_sample=stats.skipped[:20])
                ctx.log(f"{path}: {stats.skipped_count} entries were not copied", level="warning",
                        data={"sample": stats.skipped[:20]})
            if op == "move":
                if stats.skipped_count:
                    raise StorageError(path, "some entries could not be copied, so the original "
                                       "was kept", code="incomplete_copy", status=409)
                item["state"] = "copied"
                save()
                _delete_original(ctx, src, src_id, path)
            item["state"] = "done"
            save()
        except (PathError, StorageError) as exc:
            item.update(state="failed", error={"code": getattr(exc, "code", "error"),
                                               "message": getattr(exc, "message", None) or str(exc)})
            ctx.log(f"{path}: {item['error']['message']}", level="error")
            save()

    failed = [i for i in items if i["state"] == "failed"]
    result = {"op": op, "items": items, "failed": len(failed),
              "done": sum(i["state"] == "done" for i in items),
              "skipped": sum(i["state"] == "skipped" for i in items), "bytes": copied}
    ctx.progress(done=copied, total=max(total, copied), message="done", force=True)
    if failed and len(failed) == len(items):
        ctx.checkpoint(result)
        raise RuntimeError(failed[0]["error"]["message"])
    return result


def _record_new(ctx: JobContext, location_id: int, info) -> None:
    def write(s: Session) -> None:
        entry = index_ops.record_created(s, location_id, info)
        if entry is not None and info.kind == "dir":
            queue_index(s, location_id, info.path, ctx.created_by)

    _index_write(ctx, write)
    events.emit("file.created", location_id=location_id, path=info.path, kind=info.kind,
                user_id=ctx.created_by)


def _record_move(ctx: JobContext, src_id: int, dst_id: int, path: str, info) -> None:
    if src_id == dst_id:
        _index_write(ctx, lambda s: index_ops.record_moved(s, src_id, path, info))
    else:
        _index_write(ctx, lambda s: index_ops.record_removed(s, src_id, path))
        def write(s: Session) -> None:
            entry = index_ops.record_created(s, dst_id, info)
            if entry is not None and info.kind == "dir":
                queue_index(s, dst_id, info.path, ctx.created_by)
        _index_write(ctx, write)
    events.emit("file.moved", location_id=src_id, path=path, to=info.path, to_location_id=dst_id,
                user_id=ctx.created_by)


def _delete_original(ctx: JobContext, adapter: StorageAdapter, location_id: int, path: str) -> None:
    try:
        adapter.remove(path)
    except NotFound:
        pass  # already gone (a retried job)
    _index_write(ctx, lambda s: index_ops.record_removed(s, location_id, path))
    events.emit("file.removed", location_id=location_id, path=path, user_id=ctx.created_by, trashed=False)
