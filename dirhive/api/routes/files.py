# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""File operations: upload (whole or resumable), new folder, rename (one or many), move,
copy, trash, restore, empty trash.

Every operation goes through the storage adapter (no links followed, nothing replaced
unless asked), needs write access (emptying the trash needs manage), updates the index
at once and is written to the audit log. Operations on several paths report a result per
path, so one failure does not hide the others. Copies, and moves between disks or
locations, run as background jobs.
"""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ... import events, index_ops, search, shares
from ...archives import archive_format
from ...preview import preview_kind, thumb_source
from ...jobs import enqueue
from ...models import TrashItem, UploadSession
from ...paths import PathError, join, normalize
from ...storage import adapter_for
from ...storage.base import EntryInfo, NotFound, OffsetMismatch, StorageError
from ...tasks import TRANSFER, queue_index
from ...types import utcnow
from ..deps import Principal, audit, db_session, load_location, principal
from ..errors import ApiError
from ..out import entry_out, job_out

router = APIRouter(prefix="/api/locations", tags=["files"])

_UPLOAD_BUFFER = 1024 * 1024


class FolderIn(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    parents: bool = False  # also create missing parent folders


class RenameIn(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    name: str = Field(min_length=1, max_length=255)


class RenameItem(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    name: str = Field(min_length=1, max_length=255)


class RenameBatchIn(BaseModel):
    items: list[RenameItem] = Field(min_length=1, max_length=1000)


class PathsIn(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=1000)


class MoveIn(PathsIn):
    target: str = Field(default="", max_length=4096)
    target_location_id: int | None = None  # default: the same location


class CopyIn(MoveIn):
    # A background job, unlike moving and trashing, which are done while the request waits.
    paths: list[str] = Field(min_length=1, max_length=10_000)
    on_conflict: Literal["rename", "skip", "fail"] = "rename"


class UploadStart(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    size: int = Field(ge=0)
    overwrite: bool = False
    mkdirs: bool = False


def _info_out(info) -> dict:
    ext = info.name.rpartition(".")[2].lower() if "." in info.name.lstrip(".") else ""
    return {"path": info.path, "name": info.name, "kind": info.kind, "size": info.size, "ext": ext,
            "preview": preview_kind(info.name, ext) if info.kind == "file" else None,
            "thumb": thumb_source(ext) if info.kind == "file" and info.size > 0 else None,
            "archive": archive_format(info.name) if info.kind == "file" else None}


def _result(path: str, exc: Exception | None = None, **extra) -> dict:
    if exc is None:
        return {"path": path, "ok": True, **extra}
    code = getattr(exc, "code", "error")
    message = getattr(exc, "message", None) or str(exc)
    return {"path": path, "ok": False, "error": {"code": code, "message": message}}


def _name(name: str) -> str:
    name = name.strip()
    if not name or "/" in name or name in (".", ".."):
        raise ApiError(400, "invalid_name", "a name cannot be empty, '.', '..' or contain '/'")
    return name


def _make_parents(s: Session, location, adapter, path: str) -> None:
    """Create the missing parent folders of ``path`` and make sure they are in the index."""
    parent = index_ops.parent_of(path)
    if not parent:
        return
    adapter.makedirs(parent)
    # Index every folder on the way down that is not there yet, whoever created it: the
    # files of one folder upload arrive in parallel, and another request may have made a
    # folder on disk a moment ago without having saved its index row yet.
    s.commit()
    for _attempt in range(3):
        try:
            for folder in [*index_ops.ancestors(parent)[1:], parent]:
                if (index_ops.get_entry(s, location.id, folder) is None
                        and index_ops.record_created(s, location.id, adapter.stat(folder)) is None):
                    break  # above it the index is missing too: an index run will add it
            s.commit()
            return
        except IntegrityError:  # the other request saved the same folder first
            s.rollback()


@router.post("/{location_id}/folders", status_code=201)
def create_folder(location_id: int, body: FolderIn, request: Request,
                  p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, _ = load_location(s, p, location_id, "write")
    rel = normalize(body.path)
    adapter = adapter_for(location)
    if body.parents:
        _make_parents(s, location, adapter, rel)
    info = adapter.mkdir(rel)
    entry = index_ops.record_created(s, location.id, info)
    audit(request, s, "file.mkdir", p.user, target_type="path", target_id=f"{location.id}:{rel}")
    s.commit()
    events.emit("file.created", location_id=location.id, path=rel, kind="dir", user_id=p.user.id)
    return entry_out(entry) if entry is not None else _info_out(info)


@router.post("/{location_id}/rename")
def rename(location_id: int, body: RenameIn, request: Request,
           p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, _ = load_location(s, p, location_id, "write")
    src = normalize(body.path)
    if not src:
        raise ApiError(400, "invalid_path", "the location root cannot be renamed")
    dst = join(index_ops.parent_of(src), _name(body.name))
    info = adapter_for(location).rename(src, dst)
    entry = index_ops.record_moved(s, location.id, src, info)
    audit(request, s, "file.rename", p.user, target_type="path", target_id=f"{location.id}:{src}",
          details={"to": dst})
    s.commit()
    events.emit("file.moved", location_id=location.id, path=src, to=info.path, to_location_id=location.id,
                user_id=p.user.id)
    return entry_out(entry) if entry is not None else _info_out(info)


class _Fail(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@router.post("/{location_id}/rename-batch")
def rename_batch(location_id: int, body: RenameBatchIn, request: Request,
                 p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Give several items of one folder new names at once (the client works the names out).

    Names may be swapped or passed along (a -> b while b -> c): items whose name another
    item wants first step aside to a hidden name (an ordinary one, not the reserved names
    of files being written, so that if the server stopped right then the item would still
    be listed and could be renamed by hand). Each item gets a result; one that cannot be
    renamed (its new name is taken or not allowed) keeps its name.
    """
    location, _ = load_location(s, p, location_id, "write")
    adapter = adapter_for(location)
    sources = [normalize(item.path) for item in body.items]
    if "" in sources:
        raise ApiError(400, "invalid_path", "the location root cannot be renamed")
    if len(set(sources)) != len(sources):
        raise ApiError(400, "invalid_request", "an item is listed twice")
    folder = index_ops.parent_of(sources[0])
    if any(index_ops.parent_of(src) != folder for src in sources):
        raise ApiError(400, "mixed_folders", "everything renamed at once must be in the same folder")

    results: dict[str, dict] = {}
    plan: dict[str, str] = {}  # source -> new path, for the items whose name changes
    for src, item in zip(sources, body.items, strict=True):
        try:
            dst = join(folder, _name(item.name))
            normalize(dst)  # the rules of any path: no reserved or temporary names
        except (ApiError, PathError) as exc:
            results[src] = _result(src, _Fail(getattr(exc, "code", "invalid_name"), getattr(exc, "message", str(exc))))
            continue
        if dst == src:
            results[src] = _result(src, to=src, unchanged=True)
        else:
            plan[src] = dst
    wanted: dict[str, list[str]] = {}
    for src, dst in plan.items():
        wanted.setdefault(dst, []).append(src)
    for dst, srcs in wanted.items():
        if len(srcs) > 1:
            for src in srcs:
                results[src] = _result(src, _Fail("duplicate_name", f"{len(srcs)} items would be called "
                                                                    f"{dst.rsplit('/', 1)[-1]}"))
                del plan[src]
    # A new name must be free, or be the old name of an item that is itself being renamed.
    # Dropping one item can make another fail in turn, so go round until nothing changes.
    exists = {dst: _exists(adapter, dst) for dst in plan.values()}
    changed = True
    while changed:
        changed = False
        for src, dst in list(plan.items()):
            if exists[dst] and dst not in plan:
                results[src] = _result(src, _Fail("already_exists", f"{dst.rsplit('/', 1)[-1]} already exists"))
                del plan[src]
                changed = True

    now = {src: src for src in plan}  # where each item is on disk at the moment
    moves: list[tuple[str, object]] = []  # for the index, in order: (from, new entry info)
    targets = set(plan.values())
    for src in plan:
        if src in targets:  # another item wants this name: step aside first
            try:
                info = adapter.rename(src, join(folder, f".dirhive-renaming-{secrets.token_hex(8)}"))
                moves.append((src, info))
                now[src] = info.path
            except (PathError, StorageError) as exc:
                results[src] = _result(src, exc)
    for src, dst in plan.items():
        if src in results:
            continue
        try:
            info = adapter.rename(now[src], dst)
            moves.append((now[src], info))
            now[src] = dst
            results[src] = _result(src, to=dst)
        except (PathError, StorageError) as exc:
            results[src] = _result(src, exc)
    for src in plan:  # one that stepped aside and then failed goes back, if it can
        if now[src] != src and not results[src]["ok"]:
            try:
                info = adapter.rename(now[src], src)
                moves.append((now[src], info))
                now[src] = src
            except (PathError, StorageError):
                results[src]["error"]["message"] += f"; it is now called {now[src].rsplit('/', 1)[-1]}"

    for old, info in moves:
        index_ops.record_moved(s, location.id, old, info)
    out = [results[src] for src in sources]
    renamed = [r for r in out if r["ok"] and not r.get("unchanged")]
    failed = sum(not r["ok"] for r in out)
    audit(request, s, "file.rename_batch", p.user, target_type="location", target_id=location.id,
          outcome="success" if not failed else "partial",
          details={"folder": folder, "renamed": len(renamed), "failed": failed,
                   "names": [[r["path"].rsplit("/", 1)[-1], r["to"].rsplit("/", 1)[-1]] for r in renamed][:50]})
    s.commit()
    for r in renamed:
        events.emit("file.moved", location_id=location.id, path=r["path"], to=r["to"], to_location_id=location.id,
                    user_id=p.user.id)
    return {"results": out}


def _exists(adapter, path: str) -> bool:
    try:
        adapter.stat(path)
    except StorageError as exc:
        if exc.code == "not_found":
            return False
        raise
    return True


def _transfer_target(s: Session, p: Principal, location, body: MoveIn):
    """The target location (write access needed) and folder, which must exist."""
    if body.target_location_id is None or body.target_location_id == location.id:
        target_location = location
    else:
        target_location, _ = load_location(s, p, body.target_location_id, "write")
        if not target_location.enabled:
            raise ApiError(409, "location_disabled", f"{target_location.name} is turned off")
    target = normalize(body.target)
    if adapter_for(target_location).stat(target).kind != "dir":
        raise ApiError(400, "not_a_directory", "the target is not a folder")
    return target_location, target


def _start_transfer(s: Session, p: Principal, op: str, location, paths: list[str], target_location,
                    target: str, on_conflict: str):
    return enqueue(s, TRANSFER, {
        "op": op, "source_location_id": location.id, "paths": paths,
        "target_location_id": target_location.id, "target": target, "on_conflict": on_conflict,
    }, location_id=target_location.id, created_by=p.user.id)


@router.post("/{location_id}/move")
def move(location_id: int, body: MoveIn, request: Request,
         p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Move within the location at once. Items on another disk, and moves to another
    location, become a background job (copy, then delete the originals)."""
    location, _ = load_location(s, p, location_id, "write")
    target_location, target = _transfer_target(s, p, location, body)
    if target_location.id != location.id:
        paths = [normalize(raw) for raw in body.paths]
        if "" in paths:
            raise ApiError(400, "invalid_path", "the location root cannot be moved")
        job = _start_transfer(s, p, "move", location, paths, target_location, target, "fail")
        audit(request, s, "file.move", p.user, target_type="location", target_id=location.id,
              details={"target_location_id": target_location.id, "target": target, "job_id": job.id,
                       "paths": paths[:50], "count": len(paths)})
        s.commit()
        return {"results": [], "job": job_out(job)}
    adapter = adapter_for(location)
    results, later = [], []
    for raw in body.paths:
        try:
            src = normalize(raw)
            if not src:
                raise PathError("the location root cannot be moved")
            info = adapter.rename(src, join(target, src.rsplit("/", 1)[-1]))
            index_ops.record_moved(s, location.id, src, info)
            s.commit()
            events.emit("file.moved", location_id=location.id, path=src, to=info.path,
                        to_location_id=location.id, user_id=p.user.id)
            results.append(_result(src, to=info.path))
        except (PathError, StorageError) as exc:
            s.rollback()
            if getattr(exc, "code", "") == "cross_device":
                later.append(src)
                results.append(_result(src, queued=True))
            else:
                results.append(_result(raw, exc))
    job = _start_transfer(s, p, "move", location, later, location, target, "fail") if later else None
    moved = sum(r["ok"] and not r.get("queued") for r in results)
    failed = sum(not r["ok"] for r in results)
    audit(request, s, "file.move", p.user, target_type="location", target_id=location.id,
          outcome="success" if not failed else "partial",
          details={"target": target, "moved": moved, "failed": failed, "queued": len(later),
                   "job_id": job.id if job else None, "paths": [r["path"] for r in results][:50]})
    s.commit()
    return {"results": results, "job": job_out(job) if job else None}


@router.post("/{location_id}/copy", status_code=202)
def copy(location_id: int, body: CopyIn, request: Request,
         p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Copy files and folders (here or to another location) in a background job."""
    location, _ = load_location(s, p, location_id, "read")
    target_location, target = _transfer_target(s, p, location, body)
    if target_location.id == location.id:
        load_location(s, p, location_id, "write")
    paths = [normalize(raw) for raw in body.paths]
    if "" in paths:
        raise ApiError(400, "invalid_path", "the location root cannot be copied; choose its contents")
    job = _start_transfer(s, p, "copy", location, paths, target_location, target, body.on_conflict)
    audit(request, s, "file.copy", p.user, target_type="location", target_id=location.id,
          details={"target_location_id": target_location.id, "target": target, "job_id": job.id,
                   "paths": paths[:50], "count": len(paths)})
    s.commit()
    return {"job": job_out(job)}


@router.post("/{location_id}/trash")
def trash(location_id: int, body: PathsIn, request: Request,
          p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, _ = load_location(s, p, location_id, "write")
    adapter = adapter_for(location)
    results = []
    for raw in body.paths:
        try:
            rel = normalize(raw)
            if not rel:
                raise PathError("the location root cannot be moved to the trash")
            kind = adapter.stat(rel).kind
            trash_path = adapter.move_to_trash(rel)
            now = utcnow()  # also of the share links that lose it: restoring finds them by it
            size, files, _ = index_ops.record_removed(s, location.id, rel, when=now)
            item = TrashItem(location_id=location.id, original_path=rel, trash_path=trash_path,
                             kind=kind, size=size, files=files, deleted_by=p.user.id, deleted_at=now)
            s.add(item)
            s.commit()
            events.emit("file.removed", location_id=location.id, path=rel, user_id=p.user.id, trashed=True)
            results.append(_result(rel, trash_id=item.id))
        except (PathError, StorageError) as exc:
            s.rollback()
            results.append(_result(raw, exc))
    done = sum(r["ok"] for r in results)
    audit(request, s, "file.trash", p.user, target_type="location", target_id=location.id,
          outcome="success" if done == len(results) else "partial",
          details={"trashed": done, "failed": len(results) - done,
                   "paths": [r["path"] for r in results][:50]})
    s.commit()
    return {"results": results}


def _trash_out(item: TrashItem) -> dict:
    return {
        "id": item.id, "original_path": item.original_path, "name": item.original_path.rsplit("/", 1)[-1],
        "kind": item.kind, "size": item.size, "files": item.files, "deleted_by": item.deleted_by,
        "deleted_at": item.deleted_at,
    }


def _trash_item(s: Session, location_id: int, item_id: int) -> TrashItem:
    item = s.get(TrashItem, item_id)
    if item is None or item.location_id != location_id:
        raise ApiError(404, "not_found", "this item is not in the trash")
    return item


@router.get("/{location_id}/trash")
def list_trash(location_id: int, request: Request, q: str = Query(default="", max_length=200),
               limit: int = Query(default=200, ge=1, le=1000), before_id: int | None = None,
               p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """What is in the location's trash, the last deleted first, a page at a time; with ``q``
    only what had all of its words in its path. ``total`` and ``size`` are of all of it."""
    location, _ = load_location(s, p, location_id, "read")
    try:
        words = search.split_terms(q)
    except search.SearchError as exc:
        raise ApiError(400, "invalid_search", str(exc)) from exc
    where = [TrashItem.location_id == location.id]
    where += [TrashItem.original_path.ilike(search.like_pattern(word), escape="\\") for word in words]
    total, size = s.execute(select(func.count(TrashItem.id), func.coalesce(func.sum(TrashItem.size), 0))
                            .where(*where)).one()
    if before_id is not None:
        where.append(TrashItem.id < before_id)
    items = list(s.scalars(select(TrashItem).where(*where).order_by(TrashItem.id.desc()).limit(limit + 1)))
    more, items = len(items) > limit, items[:limit]
    return {"items": [_trash_out(i) for i in items], "next_before_id": items[-1].id if more else None,
            "total": total, "size": int(size), "retention_days": request.app.state.settings.trash_days}


@router.post("/{location_id}/trash/{item_id}/restore")
def restore(location_id: int, item_id: int, request: Request,
            p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, _ = load_location(s, p, location_id, "write")
    item = _trash_item(s, location.id, item_id)
    info = adapter_for(location).restore_from_trash(item.trash_path, item.original_path)
    entry = index_ops.record_created(s, location.id, info)
    shares.restored(s, location.id, item.original_path, item.deleted_at)
    job = None
    if info.kind == "dir" and entry is not None:
        job = queue_index(s, location.id, info.path, p.user.id)  # bring its contents back
    audit(request, s, "file.restore", p.user, target_type="path",
          target_id=f"{location.id}:{item.original_path}")
    s.delete(item)
    s.commit()
    events.emit("file.created", location_id=location.id, path=info.path, kind=info.kind, user_id=p.user.id)
    return {"entry": entry_out(entry) if entry is not None else _info_out(info),
            "job": job_out(job) if job is not None else None}


@router.delete("/{location_id}/trash/{item_id}", status_code=204)
def purge(location_id: int, item_id: int, request: Request,
          p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, _ = load_location(s, p, location_id, "manage")
    item = _trash_item(s, location.id, item_id)
    adapter_for(location).purge_trash(item.trash_path)
    audit(request, s, "file.purge", p.user, target_type="path",
          target_id=f"{location.id}:{item.original_path}", details={"size": item.size})
    s.delete(item)
    s.commit()


@router.delete("/{location_id}/trash")
def empty_trash(location_id: int, request: Request, background: BackgroundTasks,
                p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Delete everything in the location's trash for good. It is out of the trash at once;
    the files themselves, which may be very many, are deleted after the answer is sent."""
    location, _ = load_location(s, p, location_id, "manage")
    count, size = s.execute(select(func.count(TrashItem.id), func.coalesce(func.sum(TrashItem.size), 0))
                            .where(TrashItem.location_id == location.id)).one()
    adapter = adapter_for(location)
    adapter.discard_trash()
    s.execute(delete(TrashItem).where(TrashItem.location_id == location.id))
    audit(request, s, "file.empty_trash", p.user, target_type="location", target_id=location.id,
          details={"items": int(count), "size": int(size)})  # PostgreSQL sums are Decimal
    s.commit()
    background.add_task(adapter.delete_discarded)
    return {"purged": count}


def _check_limit(request: Request, size: int) -> None:
    limit = request.app.state.settings.max_upload_bytes
    if limit and size > limit:
        raise ApiError(413, "too_large", f"uploads are limited to {limit} bytes")


@router.put("/{location_id}/upload", status_code=201)
async def upload(location_id: int, path: str, request: Request, overwrite: bool = False,
                 mkdirs: bool = False,
                 p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Upload one file as the raw request body (streamed to disk, never held in memory).
    For large files use the resumable uploads below."""
    location, _ = await run_in_threadpool(load_location, s, p, location_id, "write")
    rel = normalize(path)
    if not rel:
        raise ApiError(400, "invalid_path", "give the path of the new file")
    limit = request.app.state.settings.max_upload_bytes
    declared = request.headers.get("content-length")
    if declared and declared.isdigit():
        _check_limit(request, int(declared))
    adapter = adapter_for(location)
    if mkdirs:
        await run_in_threadpool(_make_parents_and_commit, s, location, adapter, rel)
    pending = await run_in_threadpool(adapter.begin_write, rel, overwrite=overwrite)
    try:
        buffer = bytearray()
        async for chunk in request.stream():
            buffer += chunk
            if limit and pending.size + len(buffer) > limit:
                raise ApiError(413, "too_large", f"uploads are limited to {limit} bytes")
            if len(buffer) >= _UPLOAD_BUFFER:
                await run_in_threadpool(pending.write, bytes(buffer))
                buffer.clear()
        if buffer:
            await run_in_threadpool(pending.write, bytes(buffer))

        def finish():
            old = _keep_replaced(s, location, adapter, rel, p.user.id) if overwrite else None
            return pending.commit(), old

        info, old = await run_in_threadpool(finish)
    except BaseException:
        pending.abort()
        raise

    def record():
        entry = index_ops.record_created(s, location.id, info)
        audit(request, s, "file.upload", p.user, target_type="path", target_id=f"{location.id}:{rel}",
              details={"size": info.size, "overwrite": overwrite, "trash_id": old[1] if old else None})
        s.commit()
        events.emit("file.created", location_id=location.id, path=rel, kind="file", user_id=p.user.id)
        return entry_out(entry) if entry is not None else _info_out(info)

    return await run_in_threadpool(record)


def _keep_replaced(s: Session, location, adapter, rel: str, user_id: int) -> tuple[EntryInfo, int] | None:
    """An upload is about to replace the file at ``rel``: the old version goes to the trash
    first, as it does over WebDAV and in the editor, so that replacing is no way around the
    trash. Returns what was there and its trash item; None if there is nothing to keep (no
    file, or an empty one)."""
    try:
        current = adapter.stat(rel)
    except NotFound:
        return None
    if current.kind != "file" or current.size == 0:
        return None  # anything but a file is refused when the upload is put in place
    trash_path = adapter.move_to_trash(rel)
    # The file's share links are lost with it, until the upload is in its place (or, if
    # that fails, the old version is restored: found by this time).
    now = utcnow()
    size, files, _ = index_ops.record_removed(s, location.id, rel, when=now)
    item = TrashItem(location_id=location.id, original_path=rel, trash_path=trash_path, kind="file",
                     size=size or current.size, files=files or 1, deleted_by=user_id, deleted_at=now)
    s.add(item)
    s.commit()
    events.emit("file.removed", location_id=location.id, path=rel, user_id=user_id, trashed=True)
    return current, item.id


def _make_parents_and_commit(s: Session, location, adapter, path: str) -> None:
    _make_parents(s, location, adapter, path)
    s.commit()


# -- resumable uploads ----------------------------------------------------------------
#
# POST   /{id}/uploads            {path, size, overwrite, mkdirs} -> {id, offset: 0, ...}
# PATCH  /{id}/uploads/{upload}   body = the next bytes, header Upload-Offset = where they go
# GET    /{id}/uploads/{upload}   -> how many bytes the server has (to resume after a break)
# DELETE /{id}/uploads/{upload}   give up and remove the partial file
#
# The data goes to a hidden temporary file next to the target; the file appears under its
# real name only when the last byte has arrived. Chunks can be any size, so uploads also
# get through proxies that limit the size of one request.


def _upload_out(upload: UploadSession, offset: int, settings) -> dict:
    return {"id": upload.id, "path": upload.path, "size": upload.size, "offset": offset,
            "overwrite": upload.overwrite, "created_at": upload.created_at,
            "expires_at": upload.updated_at + timedelta(hours=settings.upload_expire_hours)}


def _load_upload(s: Session, p: Principal, location_id: int, upload_id: str):
    location, _ = load_location(s, p, location_id, "write")
    upload = s.get(UploadSession, upload_id)
    if (upload is None or upload.location_id != location.id or upload.user_id != p.user.id
            or upload.share_id is not None):
        raise ApiError(404, "not_found", "this upload does not exist or has expired")
    return location, upload


def _finish_upload(request: Request, s: Session, p: Principal, location, upload: UploadSession) -> dict:
    adapter = adapter_for(location)
    old = _keep_replaced(s, location, adapter, upload.path, p.user.id) if upload.overwrite else None
    info = adapter.commit_temp(upload.path, upload.temp_name, overwrite=upload.overwrite,
                               mode=old[0].mode if old else None)
    entry = index_ops.record_created(s, location.id, info)
    audit(request, s, "file.upload", p.user, target_type="path", target_id=f"{location.id}:{upload.path}",
          details={"size": info.size, "overwrite": upload.overwrite, "resumable": True,
                   "trash_id": old[1] if old else None})
    s.delete(upload)
    s.commit()
    events.emit("file.created", location_id=location.id, path=info.path, kind="file", user_id=p.user.id)
    return entry_out(entry) if entry is not None else _info_out(info)


@router.post("/{location_id}/uploads", status_code=201)
def start_upload(location_id: int, body: UploadStart, request: Request,
                 p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, _ = load_location(s, p, location_id, "write")
    rel = normalize(body.path)
    if not rel:
        raise ApiError(400, "invalid_path", "give the path of the new file")
    _check_limit(request, body.size)
    adapter = adapter_for(location)
    if body.mkdirs:
        _make_parents_and_commit(s, location, adapter, rel)
    temp = adapter.create_temp(rel, overwrite=body.overwrite)
    now = utcnow()
    upload = UploadSession(id=secrets.token_hex(16), location_id=location.id, user_id=p.user.id,
                           path=rel, temp_name=temp, size=body.size, received=0,
                           overwrite=body.overwrite, created_at=now, updated_at=now)
    s.add(upload)
    s.commit()
    out = _upload_out(upload, 0, request.app.state.settings)
    if body.size == 0:
        out.update(offset=0, complete=True, entry=_finish_upload(request, s, p, location, upload))
    else:
        out["complete"] = False
    return out


@router.get("/{location_id}/uploads/{upload_id}")
def upload_status(location_id: int, upload_id: str, request: Request,
                  p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, upload = _load_upload(s, p, location_id, upload_id)
    offset = adapter_for(location).temp_size(upload.path, upload.temp_name)
    return {**_upload_out(upload, offset, request.app.state.settings), "complete": False}


@router.patch("/{location_id}/uploads/{upload_id}")
async def upload_chunk(location_id: int, upload_id: str, request: Request,
                       upload_offset: int = Header(alias="Upload-Offset", ge=0),
                       p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, upload = await run_in_threadpool(_load_upload, s, p, location_id, upload_id)
    adapter = adapter_for(location)
    try:
        handle = await run_in_threadpool(adapter.open_temp, upload.path, upload.temp_name, upload_offset)
    except OffsetMismatch as exc:
        raise ApiError(409, "offset_mismatch", exc.message, {"offset": exc.offset}) from None
    try:
        buffer = bytearray()
        async for chunk in request.stream():
            buffer += chunk
            if handle.offset + len(buffer) > upload.size:
                raise ApiError(400, "too_much_data", f"the file was announced as {upload.size} bytes")
            if len(buffer) >= _UPLOAD_BUFFER:
                await run_in_threadpool(handle.write, bytes(buffer))
                buffer.clear()
        if buffer:
            await run_in_threadpool(handle.write, bytes(buffer))
    finally:
        # What arrived before a break stays; the client asks for the offset and goes on.
        offset = handle.offset
        handle.close()

    def save() -> dict:
        upload.received = offset
        upload.updated_at = utcnow()
        s.commit()
        if offset == upload.size:
            return {"offset": offset, "complete": True,
                    "entry": _finish_upload(request, s, p, location, upload)}
        return {"offset": offset, "complete": False}

    return await run_in_threadpool(save)


@router.delete("/{location_id}/uploads/{upload_id}", status_code=204)
def cancel_upload(location_id: int, upload_id: str,
                  p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, upload = _load_upload(s, p, location_id, upload_id)
    adapter_for(location).discard_temp(upload.path, upload.temp_name)
    s.delete(upload)
    s.commit()
    return Response(status_code=204)
