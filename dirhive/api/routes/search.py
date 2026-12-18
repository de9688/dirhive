# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Search a location's index by name, type, size and age; and where its space goes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ... import search, space
from ...models import Entry, Location
from ...paths import PathError, normalize
from ...storage import adapter_for
from ...storage.base import StorageError
from ...types import utcnow
from ..deps import Principal, db_session, load_location, principal
from ..errors import ApiError
from ..out import entry_out

router = APIRouter(prefix="/api/locations", tags=["search"])

FileType = Literal["video", "image", "audio", "document", "archive", "text", "other"]


def _folder(s: Session, location: Location, path: str) -> Entry:
    try:
        rel = normalize(path)
    except PathError as exc:
        raise ApiError(400, "invalid_path", str(exc)) from exc
    folder = s.scalar(select(Entry).where(Entry.location_id == location.id, Entry.path == rel))
    if folder is None:
        if rel == "":
            raise ApiError(404, "not_indexed", "this location has not been indexed yet")
        raise ApiError(404, "not_found", "this path is not in the index")
    if folder.kind != "dir":
        raise ApiError(400, "not_a_directory", "this path is not a folder")
    return folder


def _ns(value: datetime | None) -> int | None:
    if value is None:
        return None
    if value.tzinfo is None:  # times without a zone are UTC
        value = value.replace(tzinfo=UTC)
    return search.to_ns(value)


class SearchQuery:
    """The filters shared by a search and its count."""

    def __init__(
        self,
        q: str = Query(default="", max_length=2048, description="words the name must all contain"),
        path: str = Query(default="", description="only inside this folder"),
        kind: Literal["file", "dir"] | None = None,
        type: FileType | None = Query(default=None, description="files of this type only"),
        min_size: int | None = Query(default=None, ge=0),
        max_size: int | None = Query(default=None, ge=0),
        modified_after: datetime | None = None,
        modified_before: datetime | None = None,
    ):
        self.q, self.path, self.kind, self.type = q, path, kind, type
        self.min_size, self.max_size = min_size, max_size
        self.modified_after, self.modified_before = modified_after, modified_before

    def filters(self, s: Session, location: Location) -> search.Filters:
        try:
            terms = search.split_terms(self.q)
        except search.SearchError as exc:
            raise ApiError(400, "invalid_search", str(exc)) from exc
        folder = _folder(s, location, self.path)
        return search.Filters(
            terms=terms, path=folder.path, kind=self.kind, type=self.type,
            min_size=self.min_size, max_size=self.max_size,
            modified_after=_ns(self.modified_after), modified_before=_ns(self.modified_before),
        )


@router.get("/{location_id}/search")
def search_entries(
    location_id: int,
    query: SearchQuery = Depends(),
    sort: Literal["name", "size", "mtime"] = "name",
    order: Literal["asc", "desc"] = "asc",
    limit: int = Query(default=100, ge=1, le=500),
    cursor: str | None = None,
    p: Principal = Depends(principal),
    s: Session = Depends(db_session),
):
    """Files and folders in the index whose names contain every word of ``q`` and that pass
    the filters. Without ``q``, everything that passes the filters (for example the largest
    files: ``kind=file&sort=size&order=desc``). Pages use a cursor, as folder listings do."""
    location, _ = load_location(s, p, location_id, "read")
    filters = query.filters(s, location)
    try:
        rows, next_cursor = search.find(s, location.id, filters, sort=sort, order=order,
                                        limit=limit, cursor=cursor)
    except search.SearchError as exc:
        raise ApiError(400, "invalid_cursor", str(exc)) from exc
    return {"items": [entry_out(e) for e in rows], "next_cursor": next_cursor}


@router.get("/{location_id}/search/count")
def count_entries(location_id: int, query: SearchQuery = Depends(),
                  p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """How many entries a search finds, and their total size. Counting stops after 10,000
    (``more`` is then true and the size is not given)."""
    location, _ = load_location(s, p, location_id, "read")
    return search.count(s, location.id, query.filters(s, location))


@router.get("/{location_id}/space")
def space_overview(location_id: int, path: str = "",
                   limit: int = Query(default=100, ge=1, le=1000),
                   p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """A folder's total and what it holds, largest first (folders count everything below
    them), with the disk's size and free space when the storage knows them."""
    location, _ = load_location(s, p, location_id, "read")
    folder = _folder(s, location, path)
    items = list(s.scalars(select(Entry).where(Entry.parent_id == folder.id)
                           .order_by(Entry.size.desc(), Entry.id).limit(limit)))
    children = s.scalar(select(func.count()).select_from(Entry).where(Entry.parent_id == folder.id))
    disk = None
    try:
        known = adapter_for(location).disk_space(folder.path)
        if known:
            disk = {"total": known[0], "free": known[1]}
    except StorageError:
        pass  # the folder is gone from disk, or the storage is offline: show the index alone
    shown = sum(e.size for e in items)
    return {
        "folder": entry_out(folder),
        "disk": disk,
        "items": [entry_out(e) for e in items],
        "more": {"count": max(0, children - len(items)), "size": max(0, folder.size - shown)},
    }


@router.get("/{location_id}/space/types")
def space_types(location_id: int, path: str = "", p: Principal = Depends(principal),
                s: Session = Depends(db_session)):
    """Count and size of the files below a folder, by type and by extension."""
    location, _ = load_location(s, p, location_id, "read")
    folder = _folder(s, location, path)
    return space.by_type(s, location.id, folder.path)


@router.get("/{location_id}/space/old")
def space_old(location_id: int, path: str = "", days: int = Query(default=365, ge=1, le=36500),
              p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Count and size of the files below a folder not modified for ``days`` days. To list
    them, search with ``modified_before`` set to the ``before`` returned here."""
    location, _ = load_location(s, p, location_id, "read")
    folder = _folder(s, location, path)
    before = utcnow() - timedelta(days=days)
    return {"days": days, "before": before,
            **space.older_than(s, location.id, folder.path, search.to_ns(before))}
