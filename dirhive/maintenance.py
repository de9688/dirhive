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
- Passwords kept for jobs (see jobsecrets) that no queued or running job names are removed,
  and what killed jobs left in the data folder's ``tmp`` folder a day ago or longer. (What
  they left inside a location is removed by its next full index run: see indexer.)
- Audit events older than ``DIRHIVE_AUDIT_DAYS`` days are deleted (0, the default, keeps
  them all), and jobs that ended more than ``DIRHIVE_JOB_DAYS`` days ago (the same).
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import stat
import time
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from . import audit, jobs
from .indexer import another_folder, leftovers_before
from .models import Job, Location, TrashItem, UploadSession
from .paths import PathError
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
        "secrets_removed": _sweep_secrets(sessions, settings),
        "temp_removed": _sweep_work_folder(sessions, settings),
        "audit_purged": audit.purge(sessions, settings.audit_days),
        "jobs_purged": jobs.purge(sessions, settings.job_days),
    }


def _sweep_secrets(sessions: sessionmaker[Session], settings) -> int:
    """A job's password is removed when the job ends; one whose job never ran (cancelled
    while it waited) or ended without saying so is removed here."""
    from . import jobsecrets

    in_use: set[str] = set()
    with sessions() as s:
        for params in s.scalars(select(Job.params).where(Job.state.in_(("queued", "running")))):
            in_use.update(v for v in (params or {}).values() if isinstance(v, str))
    return jobsecrets.sweep(settings, in_use=in_use)


def _sweep_work_folder(sessions: sessionmaker[Session], settings) -> int:
    """What jobs keep in the data folder's ``tmp`` while they run (list files for 7-Zip,
    work files of the text tools) stays there when their process is killed. A job that
    waits to go on after a restart keeps its own there: see leftovers_before."""
    with sessions() as s:
        before = leftovers_before(s)
    removed = 0
    try:
        entries = list(os.scandir(Path(settings.data_dir) / "tmp"))
    except FileNotFoundError:
        return 0
    for entry in entries:
        try:
            st = entry.stat(follow_symlinks=False)
            if max(st.st_ctime, st.st_mtime) >= before:
                continue
            if stat.S_ISDIR(st.st_mode):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)
            removed += 1
        except OSError:
            continue
    return removed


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
    away = _locations_away(sessions) if days > 0 else []
    while days > 0:
        gone = _purge_some(sessions, days, away)
        purged += gone
        if gone < _BATCH or time.monotonic() > until:
            break
    return purged


def _locations_away(sessions: sessionmaker[Session]) -> list[int]:
    """Locations with a trash whose folder is not the one that was indexed and has nothing of
    it (see dirhive.indexer): most often a disk that is not mounted. Their trash is not there
    to be deleted, and its list is kept for when the disk is back."""
    away = []
    with sessions() as s:
        ids = select(TrashItem.location_id).distinct()
        for location in s.scalars(select(Location).where(Location.enabled.is_(True), Location.id.in_(ids))):
            try:
                if another_folder(s, location.id, adapter_for(location)):
                    away.append(location.id)
            except (StorageError, PathError):
                continue
    if away:
        log.warning("the trash of locations %s is left alone: their folders are not the ones that were indexed", away)
    return away


def _purge_some(sessions: sessionmaker[Session], days: int, away: list[int]) -> int:
    cutoff = utcnow() - timedelta(days=days)
    purged = 0
    with sessions() as s:
        rows = s.execute(
            select(TrashItem, Location)
            .join(Location, TrashItem.location_id == Location.id)
            .where(TrashItem.deleted_at < cutoff, Location.enabled.is_(True), TrashItem.location_id.not_in(away))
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
