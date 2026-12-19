# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Favourites and recently opened files, each user's own.

Only items in locations the user can still open are listed; the rows of a location they
lost access to stay, and come back if the access does. Whether each item still exists is
checked on the disk when the list is asked for.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, delete, func, select
from sqlalchemy.orm import Session

from ...bookmarks import MAX_FAVORITES, RECENT_KEEP, record_recent
from ...models import Favorite, Grant, Location, RecentItem
from ...paths import PathError, normalize
from ...storage import adapter_for
from ...storage.base import StorageError
from ...types import ns_to_datetime
from ..deps import Principal, db_session, load_location, principal
from ..errors import ApiError
from .files import _info_out

router = APIRouter(prefix="/api", tags=["bookmarks"])


class ItemIn(BaseModel):
    location_id: int
    path: str = Field(min_length=1, max_length=4096)


def _visible(s: Session, p: Principal) -> dict[int, Location]:
    if p.user.is_admin:
        query = select(Location)
    else:
        query = (select(Location).join(Grant, and_(Grant.location_id == Location.id, Grant.user_id == p.user.id))
                 .where(Location.enabled.is_(True)))
    return {loc.id: loc for loc in s.scalars(query)}


def _item(s: Session, p: Principal, body: ItemIn):
    """The location and the file or folder ``body`` names, which must exist."""
    location, _ = load_location(s, p, body.location_id, "read")
    try:
        rel = normalize(body.path)
    except PathError as exc:
        raise ApiError(400, "invalid_path", str(exc)) from None
    if not rel:
        raise ApiError(400, "invalid_path", "a location is always in the sidebar; choose something inside it")
    info = adapter_for(location).stat(rel)
    if info.kind not in ("file", "dir"):
        raise ApiError(400, "not_a_file", "only files and folders can be added")
    return location, rel, info


def _out(row, location: Location, adapters: dict, time_key: str) -> dict:
    adapter = adapters.get(location.id) or adapters.setdefault(location.id, adapter_for(location))
    try:
        info = adapter.stat(row.path)
        found = info.kind == row.kind  # a folder replaced by a file of the same name is not it
    except (StorageError, PathError):
        info, found = None, False
    base = {"id": row.id, "location_id": location.id, "location_name": location.name, "path": row.path,
            "name": row.path.rsplit("/", 1)[-1], "kind": row.kind, "exists": found,
            time_key: getattr(row, time_key)}
    if found and info is not None:
        base.update({k: v for k, v in _info_out(info).items() if k in ("size", "ext", "preview", "thumb", "archive")},
                    mtime=ns_to_datetime(info.mtime_ns), mtime_ns=info.mtime_ns)
    return base


# -- favourites -------------------------------------------------------------------------


@router.get("/favorites")
def list_favorites(p: Principal = Depends(principal), s: Session = Depends(db_session)):
    visible = _visible(s, p)
    rows = s.scalars(select(Favorite).where(Favorite.user_id == p.user.id)
                     .order_by(Favorite.created_at, Favorite.id))
    adapters: dict = {}
    return {"items": [_out(row, visible[row.location_id], adapters, "created_at")
                      for row in rows if row.location_id in visible]}


@router.post("/favorites", status_code=201)
def add_favorite(body: ItemIn, response: Response, p: Principal = Depends(principal),
                 s: Session = Depends(db_session)):
    location, rel, info = _item(s, p, body)
    row = s.scalar(select(Favorite).where(Favorite.user_id == p.user.id, Favorite.location_id == location.id,
                                          Favorite.path == rel))
    if row is not None:
        response.status_code = 200
    else:
        count = s.scalar(select(func.count(Favorite.id)).where(Favorite.user_id == p.user.id)) or 0
        if count >= MAX_FAVORITES:
            raise ApiError(409, "too_many", f"you can have at most {MAX_FAVORITES} favourites")
        row = Favorite(user_id=p.user.id, location_id=location.id, path=rel, kind=info.kind)
        s.add(row)
        s.commit()
    return _out(row, location, {}, "created_at")


@router.delete("/favorites/{favorite_id}", status_code=204)
def remove_favorite(favorite_id: int, p: Principal = Depends(principal), s: Session = Depends(db_session)):
    row = s.get(Favorite, favorite_id)
    if row is None or row.user_id != p.user.id:
        raise ApiError(404, "not_found", "this favourite does not exist")
    s.delete(row)
    s.commit()
    return Response(status_code=204)


# -- recently opened ----------------------------------------------------------------------


@router.get("/recent")
def list_recent(limit: int = Query(50, ge=1, le=RECENT_KEEP), p: Principal = Depends(principal),
                s: Session = Depends(db_session)):
    """The files the user opened last, newest first. Ones that are gone are left out."""
    visible = _visible(s, p)
    rows = s.scalars(select(RecentItem).where(RecentItem.user_id == p.user.id)
                     .order_by(RecentItem.opened_at.desc(), RecentItem.id.desc()))
    adapters: dict = {}
    items = []
    for row in rows:
        if row.location_id not in visible:
            continue
        item = _out(row, visible[row.location_id], adapters, "opened_at")
        if item["exists"]:
            items.append(item)
            if len(items) >= limit:
                break
    return {"items": items}


@router.post("/recent", status_code=204)
def add_recent(body: ItemIn, p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, rel, info = _item(s, p, body)
    record_recent(s, p.user.id, location.id, rel, info.kind)
    s.commit()
    return Response(status_code=204)


@router.delete("/recent/{item_id}", status_code=204)
def remove_recent(item_id: int, p: Principal = Depends(principal), s: Session = Depends(db_session)):
    row = s.get(RecentItem, item_id)
    if row is None or row.user_id != p.user.id:
        raise ApiError(404, "not_found", "this item is not in your recent files")
    s.delete(row)
    s.commit()
    return Response(status_code=204)


@router.delete("/recent", status_code=204)
def clear_recent(p: Principal = Depends(principal), s: Session = Depends(db_session)):
    s.execute(delete(RecentItem).where(RecentItem.user_id == p.user.id))
    s.commit()
    return Response(status_code=204)
