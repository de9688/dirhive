# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Locations: list, add, change, remove, index, browse the index, download files."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import time
from email.utils import formatdate
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.orm import Session

from ...jobs import ACTIVE, QUEUED, active_job, enqueue
from ...models import ContentHash, DavLock, Entry, Grant, Job, Location, TrashItem, UploadSession
from ...paths import PathError, join, normalize
from ...preview import INLINE, PDF, thumb_dir
from ...roots import RootError, allowed, check_root, inside, not_readable_message, readable, writable
from ...storage import adapter_for
from ...storage.base import StorageError
from ...tasks import INDEX, SCHEDULE_MAX_MINUTES, SCHEDULE_MIN_MINUTES, TRANSFER, index_key, schedule_minutes
from ...zipstream import ZipStream
from ..deps import RANK_NAME, Principal, audit, db_session, load_location, principal, require_admin
from ..errors import ApiError
from ..out import entry_out, job_out

router = APIRouter(prefix="/api/locations", tags=["locations"])

_SORT_COLUMNS = {"name": Entry.name, "size": Entry.size, "mtime": Entry.mtime_ns}
_SORT_ATTRS = {"name": "name", "size": "size", "mtime": "mtime_ns"}


def _check_schedule(minutes: int | None) -> int | None:
    if minutes and not SCHEDULE_MIN_MINUTES <= minutes <= SCHEDULE_MAX_MINUTES:
        raise ValueError(f"index at most every {SCHEDULE_MIN_MINUTES} minutes and at least "
                         f"once a week ({SCHEDULE_MAX_MINUTES} minutes), or 0 for never")
    return minutes


class LocationIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    root: str = Field(min_length=1, max_length=4096)
    enabled: bool = True
    one_filesystem: bool = True
    index_every_minutes: int = Field(default=0, ge=0)
    sharing: bool = True  # users may make share links (see dirhive.shares)

    _schedule = field_validator("index_every_minutes")(_check_schedule)


class IndexIn(BaseModel):
    path: str = Field(default="", max_length=4096)
    quick: bool = False  # skip folders whose own times are unchanged (see dirhive.indexer)
    # Index the whole location although its folder is another one than was indexed and has
    # nothing of what was in it: the index is emptied (see dirhive.indexer).
    accept_empty: bool = False


class LocationPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    root: str | None = Field(default=None, min_length=1, max_length=4096)
    enabled: bool | None = None
    one_filesystem: bool | None = None
    index_every_minutes: int | None = Field(default=None, ge=0)
    sharing: bool | None = None

    _schedule = field_validator("index_every_minutes")(_check_schedule)


def _summaries(s: Session, locations: list[Location]) -> tuple[dict, dict]:
    ids = [loc.id for loc in locations]
    if not ids:
        return {}, {}
    roots = {e.location_id: e for e in s.scalars(
        select(Entry).where(Entry.location_id.in_(ids), Entry.path == "")
    )}
    jobs = dict(s.execute(
        select(Job.location_id, Job.id)
        .where(Job.location_id.in_(ids), Job.kind == INDEX, Job.state.in_(ACTIVE))
        .order_by(Job.id)
    ).all())
    return roots, jobs


def _location_out(loc: Location, rank: int, root: Entry | None, job_id: int | None,
                  admin: bool) -> dict:
    out = {
        "id": loc.id,
        "name": loc.name,
        "kind": loc.kind,
        "enabled": loc.enabled,
        "access": RANK_NAME[rank],
        "last_indexed_at": loc.last_indexed_at,
        "last_full_indexed_at": loc.last_full_indexed_at,
        "index_every_minutes": schedule_minutes(loc),
        "sharing": bool((loc.options or {}).get("sharing", True)),
        "size": root.size if root else None,
        "files": root.tree_files if root else None,
        "dirs": root.tree_dirs if root else None,
        "index_job_id": job_id,
    }
    if admin:  # the server path is only shown to administrators
        out["root"] = loc.root
        out["options"] = loc.options
        out["root_writable"] = writable(loc.root)  # read-only folders can only be browsed
    return out


def _one(s: Session, p: Principal, loc: Location, rank: int) -> dict:
    roots, jobs = _summaries(s, [loc])
    return _location_out(loc, rank, roots.get(loc.id), jobs.get(loc.id), p.user.is_admin)


def _root_error(exc: RootError) -> ApiError:
    return ApiError(400, "invalid_root", str(exc), {"reason": exc.reason})


def _check_root(request: Request, s: Session, raw: str, exclude_id: int | None = None) -> str:
    try:
        return check_root(request.app.state.settings, s, raw, exclude_id=exclude_id)
    except RootError as exc:
        raise _root_error(exc) from exc


def _check_no_jobs(s: Session, location: Location) -> None:
    """409 while a job works in the location (or copies or moves out of it)."""
    for job in s.scalars(select(Job).where(Job.state.in_(ACTIVE))):
        params = job.params or {}
        if job.location_id == location.id or (
                job.kind == TRANSFER and params.get("source_location_id") == location.id):
            raise ApiError(409, "job_running", "wait for the location's jobs to end, or cancel them")


# -- locations ---------------------------------------------------------------------------


@router.get("")
def list_locations(p: Principal = Depends(principal), s: Session = Depends(db_session)):
    if p.user.is_admin:
        rows = [(loc, 3) for loc in s.scalars(select(Location).order_by(Location.name))]
    else:
        rank = {"read": 1, "write": 2, "manage": 3}
        rows = [
            (loc, rank[level]) for loc, level in s.execute(
                select(Location, Grant.level)
                .join(Grant, and_(Grant.location_id == Location.id, Grant.user_id == p.user.id))
                .where(Location.enabled.is_(True))
                .order_by(Location.name)
            )
        ]
    roots, jobs = _summaries(s, [loc for loc, _ in rows])
    return {"items": [
        _location_out(loc, r, roots.get(loc.id), jobs.get(loc.id), p.user.is_admin) for loc, r in rows
    ]}


@router.post("", status_code=201)
def create_location(body: LocationIn, request: Request, p: Principal = Depends(require_admin),
                    s: Session = Depends(db_session)):
    name = body.name.strip()
    if not name:
        raise ApiError(422, "invalid_request", "the name cannot be blank")
    if s.scalar(select(Location.id).where(Location.name == name)) is not None:
        raise ApiError(409, "name_taken", "another location already has this name")
    location = Location(name=name, kind="local", root=_check_root(request, s, body.root),
                        enabled=body.enabled,
                        options={"one_filesystem": body.one_filesystem,
                                 "index_every_minutes": body.index_every_minutes,
                                 "sharing": body.sharing})
    s.add(location)
    s.flush()
    audit(request, s, "location.create", p.user, target_type="location", target_id=location.id,
          details={"name": location.name, "root": location.root})
    s.commit()
    return _one(s, p, location, 3)


SERVER_FOLDERS_LIMIT = 1000  # folders listed at most; the rest are left out (sorted by name)


def _folder_out(name: str, path: str, real: str, locations: list[tuple[int, str, str]]) -> dict:
    location = next(({"id": i, "name": n} for i, n, r in locations if r == real), None)
    return {
        "name": name,
        "path": path,
        "readable": readable(real),
        "writable": writable(real),
        "location": location,
        "inside_location": location is None and any(
            inside(real, r) or inside(r, real) for _, _, r in locations),
    }


@router.get("/server-folders")
def server_folders(request: Request, path: str = Query(default="", max_length=4096),
                   exclude_id: int | None = None,
                   p: Principal = Depends(require_admin), s: Session = Depends(db_session)):
    """The folders of one folder on the server, to choose a location's folder from.
    Administrators only; read only. ``exclude_id``: the location being edited, whose own
    folder does not count as another location's."""
    settings = request.app.state.settings
    roots = [str(r) for r in settings.allowed_roots]
    locations = [(i, n, r) for i, n, r in s.execute(select(Location.id, Location.name, Location.root))
                 if i != exclude_id]
    folders: list[dict] = []
    truncated = False
    raw = path.strip()
    if not raw and roots:
        for root in roots:
            if os.path.isdir(root):
                folders.append(_folder_out(root, root, root, locations))
        return {"path": "", "parent": None, "allowed_roots": roots, "folders": folders,
                "truncated": False,
                "current": {"readable": False, "writable": False, "usable": False, "reason": None}}
    raw = raw or "/"
    if not os.path.isabs(raw):
        raise _root_error(RootError("the path must be an absolute path on the server", "not_absolute"))
    real = os.path.realpath(raw)
    # Outside the allowed folders first, so nothing is said about whether such a path exists.
    if not allowed(settings, real):
        raise _root_error(RootError("this folder is outside the allowed folders: " + ", ".join(roots)
                                    + " (DIRHIVE_ALLOWED_ROOTS)", "not_allowed"))
    if not os.path.isdir(real):
        raise _root_error(RootError("this is not a folder on the server", "not_found"))
    try:
        if not readable(real):
            raise PermissionError
        with os.scandir(real) as it:
            found = []
            for item in it:
                try:
                    if not item.is_dir():  # follows links: links to folders count as folders
                        continue
                except OSError:
                    continue
                target = os.path.realpath(item.path) if item.is_symlink() else item.path
                if item.is_symlink() and not allowed(settings, target):
                    continue
                found.append((item.name, item.path, target))
    except PermissionError:
        raise _root_error(RootError(not_readable_message(real, os.stat(real)), "not_readable")) from None
    except OSError as exc:
        raise ApiError(400, "invalid_root", f"this folder cannot be listed: {exc.strerror}",
                       {"reason": "not_readable"}) from None
    found.sort(key=lambda f: (f[0].casefold(), f[0]))
    if len(found) > SERVER_FOLDERS_LIMIT:
        found, truncated = found[:SERVER_FOLDERS_LIMIT], True
    folders = [_folder_out(name, item_path, target, locations) for name, item_path, target in found]
    parent = os.path.dirname(real) if real != "/" else None
    if parent is not None and not allowed(settings, parent):
        parent = None  # at an allowed root
    try:
        check_root(settings, s, real, exclude_id=exclude_id)
        reason = None
    except RootError as exc:
        reason = exc.reason
    return {"path": real, "parent": parent, "allowed_roots": roots, "folders": folders,
            "truncated": truncated,
            "current": {"readable": True, "writable": writable(real), "usable": reason is None,
                        "reason": reason}}


@router.get("/{location_id}")
def get_location(location_id: int, p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, rank = load_location(s, p, location_id, "read")
    return _one(s, p, location, rank)


@router.patch("/{location_id}")
def update_location(location_id: int, body: LocationPatch, request: Request,
                    p: Principal = Depends(require_admin), s: Session = Depends(db_session)):
    location, rank = load_location(s, p, location_id, "manage")
    changed = []
    details: dict = {}
    new_root = None
    if body.root is not None:
        real = _check_root(request, s, body.root, exclude_id=location.id)
        if real != os.path.realpath(location.root):
            _check_no_jobs(s, location)
            if s.scalar(select(func.count(TrashItem.id)).where(TrashItem.location_id == location.id)):
                raise ApiError(409, "trash_not_empty", "empty the location's trash first: it is kept "
                               "inside the old folder, and could not be restored from the new one")
            new_root = real
    if body.name is not None and body.name.strip() != location.name:
        name = body.name.strip()
        if s.scalar(select(Location.id).where(Location.name == name, Location.id != location.id)):
            raise ApiError(409, "name_taken", "another location already has this name")
        location.name = name
        changed.append("name")
    if body.enabled is not None:
        location.enabled = body.enabled
        changed.append("enabled")
    if body.one_filesystem is not None:
        location.options = {**(location.options or {}), "one_filesystem": body.one_filesystem}
        changed.append("one_filesystem")
    if body.index_every_minutes is not None:
        location.options = {**(location.options or {}), "index_every_minutes": body.index_every_minutes}
        changed.append("index_every_minutes")
    if body.sharing is not None:
        location.options = {**(location.options or {}), "sharing": body.sharing}
        changed.append("sharing")
    if new_root is not None:
        details["root"] = {"from": location.root, "to": new_root}
        _forget_folder(s, location)
        location.root = new_root
        changed.append("root")
        if location.enabled:
            job = enqueue(s, INDEX, {"location_id": location.id}, location_id=location.id,
                          created_by=p.user.id, concurrency_key=index_key(location.id))
            details["index_job_id"] = job.id
    audit(request, s, "location.update", p.user, target_type="location", target_id=location.id,
          details={"changed": changed, **details})
    s.commit()
    if new_root is not None:
        shutil.rmtree(thumb_dir(request.app.state.settings, location.id), ignore_errors=True)
    return _one(s, p, location, rank)


def _forget_folder(s: Session, location: Location) -> None:
    """Before a location gets another folder: drop the index and everything that points at
    files of the old one. Favourites, recent files and share links keep their paths, which
    now refer to the new folder."""
    adapter = adapter_for(location)
    for upload in s.scalars(select(UploadSession).where(UploadSession.location_id == location.id)):
        try:
            adapter.discard_temp(upload.path, upload.temp_name)
        except (StorageError, PathError):
            pass  # the old folder may be gone or unmounted: nothing more to do there
    try:
        adapter.clear_trash()  # empty (checked); removes DirHive's own folder from the old one
    except (StorageError, PathError):
        pass
    s.execute(delete(UploadSession).where(UploadSession.location_id == location.id))
    s.execute(delete(DavLock).where(DavLock.location_id == location.id))
    s.execute(delete(ContentHash).where(ContentHash.location_id == location.id))
    s.execute(delete(Entry).where(Entry.location_id == location.id)
              .execution_options(synchronize_session=False))
    location.last_indexed_at = location.last_full_indexed_at = None


@router.delete("/{location_id}", status_code=204)
def delete_location(location_id: int, request: Request, p: Principal = Depends(require_admin),
                    s: Session = Depends(db_session)):
    """Forget a location and its index. Its files stay on disk, but its trash is emptied
    (nothing could restore it any more) and unfinished uploads are removed."""
    location, _ = load_location(s, p, location_id, "manage")
    _check_no_jobs(s, location)
    adapter = adapter_for(location)
    cleanup_error = ""
    try:
        for upload in s.scalars(select(UploadSession).where(UploadSession.location_id == location.id)):
            adapter.discard_temp(upload.path, upload.temp_name)
        adapter.clear_trash()
    except StorageError as exc:  # unmounted or unreadable: forget it anyway
        cleanup_error = exc.message
    audit(request, s, "location.delete", p.user, target_type="location", target_id=location.id,
          details={"name": location.name, "root": location.root,
                   **({"cleanup_error": cleanup_error} if cleanup_error else {})})
    s.delete(location)
    s.commit()
    shutil.rmtree(thumb_dir(request.app.state.settings, location_id), ignore_errors=True)


@router.post("/{location_id}/index", status_code=202)
def start_index(location_id: int, request: Request, response: Response,
                body: IndexIn | None = None,
                p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Index the whole location (manage access) or refresh one folder (write access)."""
    path = normalize(body.path if body else "")
    location, _ = load_location(s, p, location_id, "write" if path else "manage")
    if not location.enabled:
        raise ApiError(409, "location_disabled", "turn the location on first")
    if path:
        folder = s.scalar(select(Entry).where(Entry.location_id == location.id, Entry.path == path))
        if folder is None or folder.kind != "dir":
            raise ApiError(404, "not_found", "this folder is not in the index")
    accept_empty = bool(body and body.accept_empty and not path)
    existing = active_job(s, index_key(location.id))
    if existing is not None:
        params = existing.params or {}
        if existing.state == QUEUED and params.get("quick") and not (body and body.quick):
            params = {**params, "quick": False}  # asked for a full run: make it one
        if existing.state == QUEUED and accept_empty and not params.get("path"):
            params = {**params, "accept_empty": True}
        if params != (existing.params or {}):
            existing.params = params
            s.commit()
        response.status_code = 200
        return {"job": job_out(existing), "existing": True}
    params = {"location_id": location.id, **({"path": path} if path else {}),
              **({"quick": True} if body and body.quick else {}),
              **({"accept_empty": True} if accept_empty else {})}
    job = enqueue(s, INDEX, params, location_id=location.id,
                  created_by=p.user.id, concurrency_key=index_key(location.id))
    audit(request, s, "location.index", p.user, target_type="location", target_id=location.id,
          details={"job_id": job.id, "path": path})
    s.commit()
    return {"job": job_out(job), "existing": False}


# -- browsing the index ----------------------------------------------------------------


def _encode_cursor(sort: str, order: str, values: list) -> str:
    raw = json.dumps([sort, order, *values], separators=(",", ":"), ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str, sort: str, order: str) -> list:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        c_sort, c_order, group, value, entry_id = json.loads(raw)
    except (ValueError, TypeError):
        raise ApiError(400, "invalid_cursor", "the cursor is not valid") from None
    value_type = str if sort == "name" else int
    if (c_sort != sort or c_order != order or type(group) is not int
            or type(entry_id) is not int or type(value) is not value_type):
        raise ApiError(400, "invalid_cursor", "the cursor does not match this listing")
    return [group, value, entry_id]


def _after(keys: list[tuple], values: list):
    """Rows that come after ``values`` in the order given by ``keys`` (column, descending)."""
    clauses = []
    for i, (column, descending) in enumerate(keys):
        equal = [keys[j][0] == values[j] for j in range(i)]
        clauses.append(and_(*equal, column < values[i] if descending else column > values[i]))
    return or_(*clauses)


@router.get("/{location_id}/entries")
def list_entries(
    location_id: int,
    path: str = "",
    sort: Literal["name", "size", "mtime"] = "name",
    order: Literal["asc", "desc"] = "asc",
    limit: int = Query(default=100, ge=1, le=1000),
    cursor: str | None = None,
    dirs_only: bool = False,
    p: Principal = Depends(principal),
    s: Session = Depends(db_session),
):
    """One folder's contents from the index: folders first, then everything else.

    Pages use a cursor (keyset pagination), so the last page is as fast as the first.
    """
    location, _ = load_location(s, p, location_id, "read")
    parent, rows, next_cursor = folder_page(s, location.id, normalize(path), sort, order, limit, cursor, dirs_only)
    return {"parent": entry_out(parent), "items": [entry_out(e) for e in rows], "next_cursor": next_cursor}


def folder_page(s: Session, location_id: int, rel: str, sort: str, order: str, limit: int,
                cursor: str | None, dirs_only: bool = False) -> tuple[Entry, list[Entry], str | None]:
    """One page of a folder from the index: (the folder, its entries, the next cursor)."""
    parent = s.scalar(select(Entry).where(Entry.location_id == location_id, Entry.path == rel))
    if parent is None:
        if rel == "":
            raise ApiError(404, "not_indexed", "this location has not been indexed yet")
        raise ApiError(404, "not_found", "this path is not in the index")
    if parent.kind != "dir":
        raise ApiError(400, "not_a_directory", "this path is not a folder")
    descending = order == "desc"
    keys = [(Entry.sort_group, False), (_SORT_COLUMNS[sort], descending), (Entry.id, descending)]
    query = select(Entry).where(Entry.parent_id == parent.id)
    if dirs_only:
        query = query.where(Entry.kind == "dir")
    if cursor:
        query = query.where(_after(keys, _decode_cursor(cursor, sort, order)))
    query = query.order_by(*[c.desc() if d else c.asc() for c, d in keys]).limit(limit + 1)
    rows = list(s.scalars(query))
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        next_cursor = _encode_cursor(sort, order, [last.sort_group, getattr(last, _SORT_ATTRS[sort]), last.id])
    return parent, rows, next_cursor


@router.get("/{location_id}/entry")
def get_entry(location_id: int, path: str = "", p: Principal = Depends(principal),
              s: Session = Depends(db_session)):
    location, _ = load_location(s, p, location_id, "read")
    entry = s.scalar(select(Entry).where(Entry.location_id == location.id, Entry.path == normalize(path)))
    if entry is None:
        raise ApiError(404, "not_found", "this path is not in the index")
    return entry_out(entry)


def _content_disposition(name: str, disposition: str = "attachment") -> str:
    fallback = re.sub(r"[^A-Za-z0-9._-]", "_", name) or "download"
    return f"{disposition}; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    """One byte range -> (first, last), both included. None: serve the whole file.
    Raises when the range cannot be satisfied. Several ranges are answered with the whole file."""
    m = _RANGE.match(header.strip())
    if not m or not (m.group(1) or m.group(2)):
        return None
    first, last = m.group(1), m.group(2)
    if not first:  # the last N bytes
        n = int(last)
        if n == 0 or size == 0:
            raise ValueError
        return max(0, size - n), size - 1
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if start >= size or (last and int(last) < start):
        raise ValueError
    return start, end


def first_byte(request: Request, size: int) -> int | None:
    """The first byte of a file of ``size`` bytes that file_response() sends for this
    request: 0 for all of it (also for a Range header it does not follow), None when the
    range is one the file does not have."""
    wanted = request.headers.get("range")
    if not wanted:
        return 0
    try:
        span = _parse_range(wanted, size)
    except ValueError:
        return None
    return span[0] if span is not None else 0


def _stream(handle, start: int, length: int):
    try:
        handle.seek(start)
        left = length
        while left > 0:
            block = handle.read(min(1024 * 1024, left))
            if not block:
                break
            left -= len(block)
            yield block
    finally:
        handle.close()


@router.get("/{location_id}/download")
def download(location_id: int, path: str, request: Request, inline: bool = False,
             p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Stream a file from disk (not from the index). Links are never followed.
    Supports one byte range (Range / If-Range), so downloads can be resumed.

    With ``inline=true``, images, video, audio and PDF files are sent to be shown in the
    browser, with a policy that keeps any script in them from running on this site."""
    location, _ = load_location(s, p, location_id, "read")
    rel = normalize(path)
    if not rel:
        raise ApiError(400, "is_a_directory", "the location root is a folder")
    return file_response(request, adapter_for(location), rel, inline)


def file_response(request: Request, adapter, rel: str, inline: bool = False) -> Response:
    """The file at ``rel``, streamed from disk; see download()."""
    name = rel.rsplit("/", 1)[-1]
    ext = name.rpartition(".")[2].lower() if "." in name else ""
    media_type = "application/octet-stream"
    handle = adapter.open_read(rel)
    try:
        st = os.fstat(handle.fileno())
        size = st.st_size
        etag = f'"{st.st_ino:x}-{st.st_size:x}-{st.st_mtime_ns:x}"'
        headers = {
            "Accept-Ranges": "bytes",
            "ETag": etag,
            "Last-Modified": formatdate(st.st_mtime, usegmt=True),
            "Content-Disposition": _content_disposition(name),
        }
        if inline and ext in INLINE:
            media_type = INLINE[ext]
            headers["Content-Disposition"] = _content_disposition(name, "inline")
            headers["Cache-Control"] = "private, no-cache"
            if ext in PDF:
                # The browser's PDF viewer needs plugins; the app's own pages may frame it.
                headers["Content-Security-Policy"] = "frame-ancestors 'self'"
                headers["X-Frame-Options"] = "SAMEORIGIN"
            else:
                headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        wanted = request.headers.get("range")
        if_range = request.headers.get("if-range")
        if wanted and if_range and if_range != etag and if_range != headers["Last-Modified"]:
            wanted = None  # the file changed since the client's first part: send all of it
        span = None
        if wanted:
            try:
                span = _parse_range(wanted, size)
            except ValueError:
                handle.close()
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}",
                                                          "Accept-Ranges": "bytes"})
    except BaseException:
        handle.close()
        raise
    if span is None:
        headers["Content-Length"] = str(size)
        return StreamingResponse(_stream(handle, 0, size), media_type=media_type, headers=headers)
    start, end = span
    headers["Content-Length"] = str(end - start + 1)
    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(_stream(handle, start, end - start + 1), status_code=206,
                             media_type=media_type, headers=headers)


def _zip_time(mtime_ns: int) -> tuple:
    # A zip file keeps times from 1980 to 2107.
    t = time.gmtime(min(max(mtime_ns // 1_000_000_000, 315532800), 4354819198))
    return t[:6]


_ZIP_PROBLEMS = 1000  # entries left out that the zip names; of any more it gives the number


class _ZipProblems:
    def __init__(self):
        self.lines: list[str] = []
        self.more = 0

    def add(self, line: str) -> None:
        if len(self.lines) < _ZIP_PROBLEMS:
            self.lines.append(line)
        else:
            self.more += 1

    def text(self) -> bytes:
        more = f"\nand {self.more} more\n" if self.more else ""
        text = "These entries are not in this zip file:\n\n" + "\n".join(self.lines) + "\n" + more
        return text.encode("utf-8", "backslashreplace")


def _zip_stream(adapter, items: list[tuple[str, str]], one_filesystem: bool, tmp_dir=None):
    """Yield a zip of ``items`` ((path, name in the zip) pairs). Files are stored, not
    compressed: most large files are compressed already, and the CPU stays free. Nothing is
    kept in memory for an entry once it is written, however many there are."""
    problems = _ZipProblems()
    waiting = bytearray()  # small pieces go out together: each one sent is a turn of a thread
    with ZipStream(tmp_dir) as out:
        def pieces():
            for path, arcname in items:
                try:
                    top = adapter.stat(path)
                except StorageError as exc:
                    problems.add(f"{path}: {exc.message}")
                    continue
                yield from _zip_entry(out, adapter, top, arcname, problems)
                if top.kind != "dir":
                    continue
                skipped: list[tuple[str, str]] = []
                prefix = f"{path}/" if path else ""
                for info in adapter.walk(path, one_filesystem=one_filesystem, skipped=skipped):
                    rest = info.path[len(prefix):]
                    yield from _zip_entry(out, adapter, info, f"{arcname}/{rest}" if arcname else rest, problems)
                    for p, why in skipped:
                        problems.add(f"{p}: {why}")
                    skipped.clear()
                for p, why in skipped:
                    problems.add(f"{p}: {why}")
            if problems.lines:
                yield from out.entry("DIRHIVE-ERRORS.txt", time.localtime()[:6], 0o600 << 16, [problems.text()])
            yield from out.end()

        for piece in pieces():
            waiting += piece
            if len(waiting) >= 64 * 1024:
                yield bytes(waiting)
                waiting.clear()
        if waiting:
            yield bytes(waiting)


def _zip_entry(out: ZipStream, adapter, info, name: str, problems: _ZipProblems):
    if not name:
        return  # the top of the archive
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        problems.add(f"{name.encode('utf-8', 'backslashreplace').decode()}: the name is not valid UTF-8")
        return
    if info.kind == "dir":
        yield from out.entry(name + "/", _zip_time(info.mtime_ns), ((0o40000 | (info.mode & 0o7777)) << 16) | 0x10)
    elif info.kind == "file":
        try:
            handle = adapter.open_read(info.path)
        except StorageError as exc:
            problems.add(f"{info.path}: {exc.message}")
            return
        try:
            yield from out.entry(name, _zip_time(info.mtime_ns), (0o100000 | (info.mode & 0o7777)) << 16,
                                 iter(lambda: handle.read(1024 * 1024), b""), os.fstat(handle.fileno()).st_size)
        finally:
            handle.close()
    else:
        problems.add(f"{info.path}: links and special files are not included")


@router.get("/{location_id}/zip")
def download_zip(location_id: int, request: Request, dir: str = "",
                 names: list[str] = Query(default=[], max_length=1000),
                 p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Download several files or folders of one folder (``dir``), or the folder itself
    (no ``names``), as one zip file built on the fly."""
    location, _ = load_location(s, p, location_id, "read")
    folder = normalize(dir)
    response = zip_response(request.app.state.settings, adapter_for(location), folder, names, location.name,
                            bool((location.options or {}).get("one_filesystem", True)))
    audit(request, s, "file.zip", p.user, target_type="path", target_id=f"{location.id}:{folder}",
          details={"names": names[:50], "count": len(names)})
    s.commit()
    return response


def zip_response(settings, adapter, folder: str, names: list[str], top_name: str, one_filesystem: bool,
                 top: str = "") -> StreamingResponse:
    """A zip of ``names`` in ``folder``, or of the whole folder. ``top`` is the folder that
    counts as the top (the location root, or a shared folder) and ``top_name`` its name."""
    if adapter.stat(folder).kind != "dir":
        raise ApiError(400, "not_a_directory", "dir must be a folder")
    if names:
        items, seen = [], set()
        for name in names:
            rel = normalize(join(folder, name))
            if index_parent(rel) != folder or rel in seen:
                raise ApiError(400, "invalid_name", "names must be distinct entries of the folder")
            seen.add(rel)
            items.append((rel, rel.rsplit("/", 1)[-1]))
        base = items[0][1] if len(items) == 1 else (folder.rsplit("/", 1)[-1] if folder != top else top_name)
    else:
        base = folder.rsplit("/", 1)[-1] if folder != top else top_name
        items = [(folder, base if folder else "")]
    headers = {"Content-Disposition": _content_disposition(f"{base}.zip"),
               "Cache-Control": "no-store"}
    tmp_dir = settings.data_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return StreamingResponse(_zip_stream(adapter, items, one_filesystem, tmp_dir),
                             media_type="application/zip", headers=headers)


def index_parent(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""
