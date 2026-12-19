# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Favourites and recently opened files: per user, and following renames and moves."""

from __future__ import annotations

from sqlalchemy import Text, and_, delete, func, literal, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from .models import Favorite, RecentItem
from .types import utcnow

MAX_FAVORITES = 500
RECENT_KEEP = 100


def _subtree(model, location_id: int, path: str):
    below = and_(model.path >= path + "/", model.path < path + "0")
    return and_(model.location_id == location_id, or_(model.path == path, below))


def follow_move(s: Session, location_id: int, src: str, dst: str) -> None:
    """``src`` was renamed or moved to ``dst`` within the location: favourites and recent
    files of it, or of anything inside it, follow."""
    if not src or src == dst:
        return
    for model in (Favorite, RecentItem):
        # A rename never replaces anything, so rows already at the destination are about
        # something that is gone; they would collide with the rows that move there.
        s.execute(delete(model).where(_subtree(model, location_id, dst))
                  .execution_options(synchronize_session=False))
        s.execute(
            update(model)
            .where(_subtree(model, location_id, src))
            .values(path=literal(dst, Text()) + func.substr(model.path, len(src) + 1, type_=Text()))
            .execution_options(synchronize_session=False)
        )


def record_recent(s: Session, user_id: int, location_id: int, path: str, kind: str) -> None:
    """Note that the user opened ``path`` now (and keep only the newest ones).

    One statement that adds the row or updates the one there, so two requests at once (a
    file shown and downloaded) cannot collide, and the caller's other changes are not touched.
    """
    insert = postgresql.insert if s.get_bind().dialect.name == "postgresql" else sqlite.insert
    stmt = insert(RecentItem).values(user_id=user_id, location_id=location_id, path=path, kind=kind,
                                     opened_at=utcnow())
    s.execute(stmt.on_conflict_do_update(index_elements=["user_id", "location_id", "path"],
                                         set_={"opened_at": stmt.excluded.opened_at, "kind": stmt.excluded.kind}))
    keep = (select(RecentItem.id).where(RecentItem.user_id == user_id)
            .order_by(RecentItem.opened_at.desc(), RecentItem.id.desc()).limit(RECENT_KEEP))
    s.execute(delete(RecentItem).where(RecentItem.user_id == user_id, RecentItem.id.not_in(keep.scalar_subquery()))
              .execution_options(synchronize_session=False))
