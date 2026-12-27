# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Built-in job handlers: indexing, and copying or moving files."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from . import events, index_ops
from .indexer import Indexer, IndexStats
from .jobs import ACTIVE, QUEUED, JobCancelled, JobContext, JobInterrupted, enqueue, register
from .models import Entry, Job, Location
from .paths import PathError, join, normalize
from .storage import adapter_for
from .storage.base import AlreadyExists, EntryInfo, NotFound, StorageAdapter, StorageError
from .types import utcnow

INDEX = "index"
TRANSFER = "transfer"
CONFLICT_CHOICES = ("rename", "skip", "fail")
SAVE_SECONDS = 1.0  # how often a copy or move saves which items are finished
PLAN_AHEAD = 250  # items whose target names are chosen and saved before they are started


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
    # The schedule goes by the runs of the whole location. The refresh of one folder is not
    # one: every copy, extraction and "Refresh" queues such a job, and counted as the last
    # run they kept a location that is in use from ever being due.
    folder = Job.params["path"].as_string()
    whole = or_(folder.is_(None), folder == "")
    with sessions() as s:
        for location in s.scalars(select(Location).where(Location.enabled.is_(True))):
            minutes = schedule_minutes(location)
            if not minutes or any(not _folder(job) for job in _index_jobs(s, location.id)):
                continue
            last = s.scalars(select(Job).where(Job.kind == INDEX, Job.location_id == location.id, whole)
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


def _folder(job: Job) -> str:
    """The folder an index job is for; "" for the whole location."""
    return (job.params or {}).get("path") or ""


def _index_jobs(s: Session, location_id: int) -> list[Job]:
    """The location's index jobs that are waiting or running, oldest first."""
    return list(s.scalars(select(Job).where(Job.kind == INDEX, Job.location_id == location_id,
                                            Job.state.in_(ACTIVE)).order_by(Job.id)))


def request_index(s: Session, location_id: int, path: str = "", *, quick: bool = False,
                  accept_empty: bool = False, user_id: int | None = None,
                  started: bool = True) -> tuple[Job, bool]:
    """Make sure ``path`` (a folder in the index; "" for the whole location) gets indexed
    as asked. Returns the job that will do it, and whether that job was there already.

    A job that is there is taken for it only when it does what is asked:

    - it is for that folder or one above it. The refresh of another folder is not a run of
      the whole location, nor the refresh of this one;
    - it is not a quick run when a full one is asked for. A quick run takes a folder whose
      own times are unchanged from the index, and the folder a copy or an extraction has
      just made is such a folder: what is in it would be left out. A quick run that waits
      for the same folder is made a full one;
    - it has not started, unless the whole location is asked for: a running job may be past
      the folder already. Without ``started``, not then either: for what was put there a
      moment ago.
    """
    accept_empty = accept_empty and not path  # a question about the location's own folder
    for job in _index_jobs(s, location_id):
        params = job.params or {}
        folder = _folder(job)
        if folder and path != folder and not path.startswith(folder + "/"):
            continue
        waits = job.state == QUEUED
        if not waits and (path or not started):
            continue
        if params.get("quick") and not quick:
            if not waits or folder != path:
                continue
            params = {**params, "quick": False}
        if waits and accept_empty and not folder:
            params = {**params, "accept_empty": True}
        if params != (job.params or {}):
            job.params = params
        return job, True
    params = {"location_id": location_id, **({"path": path} if path else {}),
              **({"quick": True} if quick else {}), **({"accept_empty": True} if accept_empty else {})}
    return enqueue(s, INDEX, params, location_id=location_id, created_by=user_id,
                   concurrency_key=index_key(location_id)), False


def queue_index(s: Session, location_id: int, path: str, user_id: int | None) -> Job:
    """Make sure ``path`` (a folder in the index; "" for everything) gets indexed soon,
    with all that is in it: for what a job or a request has just put there."""
    return request_index(s, location_id, path, user_id=user_id, started=False)[0]


def _index_access(params: dict) -> list[tuple[int, str]]:
    return [(int(params["location_id"]), "write" if params.get("path") else "manage")]


def _transfer_access(params: dict) -> list[tuple[int, str]]:
    source, target = int(params["source_location_id"]), int(params["target_location_id"])
    return [(source, "write" if params.get("op") == "move" or source == target else "read"), (target, "write")]


# Not held: an index run reads what is in the location into the index, which is the same
# whoever asked for it, and the runs that follow a copy or an upload must not be left out
# because their user has gone since.
@register(INDEX, access=_index_access, held=False)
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
    try:
        stats = Indexer(ctx.sessions, location_id, adapter, check=ctx.check, progress=report,
                        one_filesystem=one_filesystem, path=path, quick=quick,
                        accept_empty=bool(params.get("accept_empty"))).run()
    except StorageError as exc:
        if exc.code == "another_folder":
            # Keep the reason as a code too, so the web interface can explain it.
            ctx.checkpoint({"error": {"code": exc.code, "message": exc.message}})
        raise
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
# then deletes the original, and only when everything was copied.
#
# A job that is retried or taken over by another worker skips finished items. Saving writes
# the whole list of items, so it is not done after each one but about once a second, and items
# finished since the last save would be done again after a crash: copied to "name (2)", or
# reported missing because they were moved. So before items are started, the names they will get
# (free at that moment) are saved with them, PLAN_AHEAD items at a time. After a crash, an item
# whose planned name now holds the same thing was finished already.


def _exists(adapter: StorageAdapter, path: str) -> bool:
    try:
        adapter.stat(path)
    except NotFound:
        return False
    return True


def free_name(adapter: StorageAdapter, folder: str, name: str, is_dir: bool,
              taken: Collection[str] = ()) -> str:
    """``name`` if it is free in ``folder`` and not in ``taken``, else "name (2).ext",
    "name (3).ext", ..."""
    if name not in taken and not _exists(adapter, join(folder, name)):
        return name
    stem, ext = (name, "") if is_dir else os.path.splitext(name)
    if not stem:  # ".bashrc"
        stem, ext = name, ""
    for n in range(2, 10000):
        candidate = f"{stem} ({n}){ext}"
        if (len(candidate.encode()) <= 255 and candidate not in taken
                and not _exists(adapter, join(folder, candidate))):
            return candidate
    raise StorageError(join(folder, name), "no free name was found", code="already_exists", status=409)


def _finished_before(src: StorageAdapter, dst: StorageAdapter, op: str, path: str, to: str) -> EntryInfo | None:
    """What is at ``to``, if an earlier run of the job that planned that name for ``path``
    put it there; else None. Things only appear at their target complete."""
    try:
        made = dst.stat(to)
    except StorageError:
        return None
    try:
        info = src.stat(path)
    except NotFound:
        return made if op == "move" else None
    if op == "move":
        return None  # the original is still there: not renamed, and a copy is saved as "copied"
    # A copy keeps the modification time, except for links.
    same = (info.kind == made.kind and (info.kind == "dir" or info.size == made.size)
            and (info.kind == "symlink" or info.mtime_ns == made.mtime_ns))
    return made if same else None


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


@register(TRANSFER, resumable=True, access=_transfer_access)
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
        planned_before = {n for n, i in enumerate(items) if i["state"] == "pending" and i.get("to")}
        todo = [i["path"] for i in items if i["state"] not in ("done", "skipped")]
        total = _total_bytes(s, src_id, src, todo)

    if dst.stat(target).kind != "dir":
        raise StorageError(target, "the target is not a folder", code="not_a_directory", status=400)
    copied, current = 0, todo[0] if todo else ""
    unsaved = False  # an item was finished since the last save

    def report(*, force: bool = False) -> None:
        ctx.progress(done=copied, total=max(total, copied), message=current, force=force)

    def on_bytes(n: int) -> None:
        nonlocal copied
        copied += n
        report()
        if unsaved:  # do not wait for a long copy to end
            save(every=SAVE_SECONDS)

    def save(every: float = 0.0) -> None:
        nonlocal unsaved
        if ctx.checkpoint({"op": op, "items": items}, every=every):
            unsaved = False

    def plan(start: int) -> int:
        """Choose and save the target names of the next items; returns where to plan again."""
        end = min(start + PLAN_AHEAD, len(items))
        taken = {items[n]["to"].rsplit("/", 1)[-1] for n in range(start, end) if n in planned_before}
        for n in range(start, end):
            item = items[n]
            if item["state"] in ("done", "skipped", "copied") or n in planned_before:
                continue
            item.pop("to", None)
            try:
                path = normalize(item["path"])
                name = path.rsplit("/", 1)[-1]
                if not name:
                    continue
                if on_conflict == "rename":
                    name = free_name(dst, target, name, src.stat(path).kind == "dir", taken)
                elif name in taken or _exists(dst, join(target, name)):
                    continue
            except (PathError, StorageError):
                continue  # reported when its turn comes
            taken.add(name)
            item.update(state="pending", to=join(target, name))
        save()
        return end

    def one(n: int, item: dict) -> None:
        path = normalize(item["path"])
        if item["state"] == "copied":  # a move that stopped after the copy was complete
            if _exists(dst, item["to"]) or not _exists(src, path):
                _delete_original(ctx, src, dst, src_id, path, item)
                item["state"] = "done"
                save()
                return
            item["state"] = "pending"  # the copy was taken away since: make it again
        if not path:
            raise PathError("the location root cannot be copied or moved")
        if n in planned_before:
            made = _finished_before(src, dst, op, path, item["to"])
            if made is not None:
                if op == "move":
                    _record_move(ctx, src_id, dst_id, path, made)
                else:
                    _record_new(ctx, dst_id, made)
                on_bytes(made.size if made.kind == "file" else 0)
                item["state"] = "done"
                return
        info = src.stat(path)
        name = path.rsplit("/", 1)[-1]
        if op == "move" and src_id == dst_id and index_ops.parent_of(path) == target:
            item.pop("to", None)
            item.update(state="skipped", reason="same_folder")
            return
        if _exists(dst, join(target, name)):
            if on_conflict == "skip":
                item.pop("to", None)
                item.update(state="skipped", reason="already_exists")
                return
            if on_conflict != "rename":
                item["to"] = join(target, name)
                raise AlreadyExists(item["to"])
            name = free_name(dst, target, name, info.kind == "dir")
        to = join(target, name)
        if item.get("to") != to:  # not the planned name: save this one before using it
            item["to"] = to
            save()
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
                return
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
            save()  # always before the original is deleted
            _delete_original(ctx, src, dst, src_id, path, item)
            item["state"] = "done"
            save()  # and after: a rerun deletes the original of a "copied" item
        item["state"] = "done"

    report(force=True)
    n = plan_again = 0
    try:
        for n, item in enumerate(items):
            if item["state"] in ("done", "skipped"):
                continue
            ctx.check()
            if n >= plan_again:
                plan_again = plan(n)
            current = item["path"]
            report()
            item.pop("error", None)
            try:
                one(n, item)
            except (PathError, StorageError) as exc:
                item.update(state="failed", error={"code": getattr(exc, "code", "error"),
                                                   "message": getattr(exc, "message", None) or str(exc)})
                ctx.log(f"{current}: {item['error']['message']}", level="error")
            unsaved = True
            save(every=SAVE_SECONDS)
    except Exception as exc:
        # Leave a planned name only with items that may be finished without being marked so: the
        # one an unexpected error stopped (a stopped copy leaves nothing), and any still to be
        # checked from an earlier run.
        in_doubt = planned_before if isinstance(exc, (JobCancelled, JobInterrupted)) else planned_before | {n}
        for i, item in enumerate(items):
            if item["state"] == "pending" and i not in in_doubt:
                item.pop("to", None)
        with contextlib.suppress(SQLAlchemyError):
            save()
        raise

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


def _delete_original(ctx: JobContext, src: StorageAdapter, dst: StorageAdapter, location_id: int, path: str,
                     item: dict) -> None:
    """Delete the original of a move whose copy is complete at ``item["to"]``: only what the
    copy holds. What was added or changed while it was being copied (an upload into the
    folder, say) stays where it is, and the item fails saying so."""
    item.pop("left_behind", None)
    item.pop("left_behind_sample", None)
    try:
        left = src.remove_copied(path, dst, item["to"], check=ctx.check)
    except NotFound:
        left = None  # already gone (a retried job)
    if left is not None and left.kept_count:
        item.update(left_behind=left.kept_count, left_behind_sample=left.kept[:20])
        ctx.log(f"{path}: {left.kept_count} entries stay in the original", level="warning",
                data={"sample": left.kept[:20]})
        if left.removed:  # the folder is still there, with less in it
            _index_write(ctx, lambda s: queue_index(s, location_id, path, ctx.created_by))
        raise StorageError(path, "some contents were added or changed while they were being copied; "
                           "they stay in the original", code="original_changed", status=409)
    _index_write(ctx, lambda s: index_ops.record_removed(s, location_id, path))
    events.emit("file.removed", location_id=location_id, path=path, user_id=ctx.created_by, trashed=False)
