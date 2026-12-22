# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Housekeeping, run by the worker every few minutes (and by ``dirhive maintenance``).

- Trash older than ``DIRHIVE_TRASH_DAYS`` days is deleted for good (0 keeps it), and what
  is left of a trash that was emptied.
- Resumable uploads that nobody added to for ``DIRHIVE_UPLOAD_EXPIRE_HOURS`` are dropped,
  with their temporary files.
- Thumbnails not shown for ``DIRHIVE_THUMBNAIL_DAYS`` days, and those of deleted
  locations, are deleted.
- Notifications sent or given up on more than two weeks ago are deleted.
"""

from __future__ import annotations

import contextlib
import logging
import time
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from . import audit
from .models import Location, TrashItem, UploadSession
from .storage import adapter_for
from .storage.base import StorageError
from .types import utcnow

log = logging.getLogger("dirhive.maintenance")

_BATCH = 200


def run(sessions: sessionmaker[Session], settings) -> dict:
    return {
        "trash_purged": purge_old_trash(sessions, settings.trash_days),
        "trash_discarded": _delete_discarded(sessions),
        "uploads_expired": expire_uploads(sessions, settings.upload_expire_hours),
        "thumbnails_purged": purge_thumbnails(sessions, settings),
        "notifications_purged": _purge_notifications(sessions),
        "secrets_removed": _sweep_secrets(settings),
    }


def _sweep_secrets(settings) -> int:
    from . import jobsecrets
    return jobsecrets.sweep(settings)


def _purge_notifications(sessions: sessionmaker[Session]) -> int:
    from .notify import purge

    return purge(sessions)


def purge_thumbnails(sessions: sessionmaker[Session], settings) -> int:
    from .preview import purge_thumbnails as purge

    with sessions() as s:
        location_ids = set(s.scalars(select(Location.id)))
    return purge(settings, location_ids)


def _delete_discarded(sessions: sessionmaker[Session]) -> int:
    """What is left of a trash that was emptied, when the server stopped before it was done."""
    with sessions() as s:
        locations = s.scalars(select(Location).where(Location.enabled.is_(True))).all()
    count = 0
    for location in locations:
        with contextlib.suppress(StorageError):
            count += adapter_for(location).delete_discarded(older=3600)  # not one being deleted now
    return count


def purge_old_trash(sessions: sessionmaker[Session], days: int, seconds: float = 20.0) -> int:
    """Deletes what has been in the trash for longer than ``days``, for about ``seconds`` at
    most: a job may put many thousands of files there in a day, and the next run goes on."""
    until = time.monotonic() + seconds
    purged = 0
    while days > 0:
        gone = _purge_some(sessions, days)
        purged += gone
        if gone < _BATCH or time.monotonic() > until:
            break
    return purged


def _purge_some(sessions: sessionmaker[Session], days: int) -> int:
    cutoff = utcnow() - timedelta(days=days)
    purged = 0
    with sessions() as s:
        rows = s.execute(
            select(TrashItem, Location)
            .join(Location, TrashItem.location_id == Location.id)
            .where(TrashItem.deleted_at < cutoff, Location.enabled.is_(True))
            .order_by(TrashItem.id)
            .limit(_BATCH)
        ).all()
        for item, location in rows:
            try:
                adapter_for(location).purge_trash(item.trash_path)
            except StorageError as exc:
                if exc.code != "not_found":
                    log.warning("could not empty trash item %s: %s", item.id, exc.message)
                    continue
            audit.record(s, "file.purge", username="(maintenance)", target_type="path",
                         target_id=f"{location.id}:{item.original_path}",
                         details={"size": item.size, "reason": f"older than {days} days"})
            s.delete(item)
            s.commit()
            purged += 1
    return purged


def expire_uploads(sessions: sessionmaker[Session], hours: int) -> int:
    cutoff = utcnow() - timedelta(hours=hours)
    expired = 0
    with sessions() as s:
        rows = s.execute(
            select(UploadSession, Location)
            .join(Location, UploadSession.location_id == Location.id)
            .where(UploadSession.updated_at < cutoff)
            .order_by(UploadSession.updated_at)
            .limit(_BATCH)
        ).all()
        for upload, location in rows:
            try:
                adapter_for(location).discard_temp(upload.path, upload.temp_name)
            except StorageError as exc:
                log.warning("could not remove an expired upload of %s: %s", upload.path, exc.message)
            s.delete(upload)
            s.commit()
            expired += 1
    return expired
