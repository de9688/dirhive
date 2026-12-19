# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""How database rows look in API responses."""

from __future__ import annotations

from ..models import Entry, Job, User
from ..archives import archive_format
from ..preview import preview_kind, thumb_source
from ..types import ns_to_datetime


def user_out(user: User) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "is_admin": user.is_admin,
        "is_active": user.is_active,
        "created_at": user.created_at,
        "permissions": sorted(p.permission for p in user.permissions),
        "two_factor": user.totp_enabled_at is not None,
    }


def entry_out(entry: Entry) -> dict:
    is_dir = entry.kind == "dir"
    return {
        "id": entry.id,
        "path": entry.path,
        "name": entry.name,
        "kind": entry.kind,
        "ext": entry.ext,
        "preview": preview_kind(entry.name, entry.ext) if entry.kind == "file" else None,
        "thumb": thumb_source(entry.ext) if entry.kind == "file" and entry.size > 0 else None,
        "archive": archive_format(entry.name) if entry.kind == "file" else None,
        "size": entry.size,
        "files": entry.tree_files if is_dir else None,
        "dirs": entry.tree_dirs if is_dir else None,
        "mtime": ns_to_datetime(entry.mtime_ns),
        "mtime_ns": entry.mtime_ns,
        "nlink": entry.nlink,
        "indexed_at": entry.indexed_at,
    }


def _params(params: dict | None) -> dict | None:
    """A job's parameters, without the name of the secret it was handed (see jobsecrets)."""
    if not params or not ("secret" in params or "new_secret" in params):
        return params
    return {**{k: v for k, v in params.items() if k not in ("secret", "new_secret")},
            "password": "secret" in params, **({"new_password": True} if "new_secret" in params else {})}


def job_out(job: Job) -> dict:
    return {
        "id": job.id,
        "kind": job.kind,
        "state": job.state,
        "params": _params(job.params),
        "result": job.result,
        "error": job.error,
        "progress": {
            "done": job.progress_done,
            "total": job.progress_total,
            "message": job.message,
        },
        "location_id": job.location_id,
        "created_by": job.created_by,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "cancel_requested": job.cancel_requested,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "updated_at": job.updated_at,
    }
