# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Finding duplicate files and removing the extra copies."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ...duplicates import RESOLVE, SCAN, last_scan, list_groups, scan_key, totals
from ...jobs import enqueue
from ...paths import normalize
from ..deps import Principal, audit, db_session, load_location, principal
from ..errors import ApiError
from ..out import job_out

router = APIRouter(prefix="/api/locations", tags=["duplicates"])


class ScanIn(BaseModel):
    path: str = ""
    min_size: int = Field(1, ge=1)


class ResolveIn(BaseModel):
    keep: str
    others: list[str] = Field(min_length=1, max_length=1000)
    action: Literal["trash", "link"]


@router.get("/{location_id}/duplicates")
def duplicates(location_id: int, path: str = "", limit: int = Query(50, ge=1, le=200),
               offset: int = Query(0, ge=0), p: Principal = Depends(principal),
               s: Session = Depends(db_session)):
    """Groups of files with the same contents, the most space wasted first, as found by
    the last scan (files changed since are left out until the next one)."""
    load_location(s, p, location_id, "read")
    rel = normalize(path)
    active, done = last_scan(s, location_id)
    return {
        **totals(s, location_id, rel),
        "items": list_groups(s, location_id, rel, limit, offset),
        "scan": job_out(active) if active else None,
        "last_scan": job_out(done) if done else None,
    }


@router.post("/{location_id}/duplicates/scan", status_code=202)
def start_scan(location_id: int, body: ScanIn, request: Request,
               p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Look for duplicates (reads files, so it needs write access). A scan already
    waiting or running for this location is returned instead of starting another."""
    location, _ = load_location(s, p, location_id, "write")
    active, _ = last_scan(s, location.id)
    if active is not None:
        return job_out(active)
    job = enqueue(s, SCAN, {"location_id": location.id, "path": normalize(body.path), "min_size": body.min_size},
                  location_id=location.id, created_by=p.user.id, concurrency_key=scan_key(location.id))
    s.commit()
    return job_out(job)


@router.post("/{location_id}/duplicates/resolve", status_code=202)
def resolve(location_id: int, body: ResolveIn, request: Request,
            p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Compare each of ``others`` with ``keep`` byte by byte, then move it to the trash
    or replace it with a hard link to ``keep``. Files that differ are left alone."""
    location, _ = load_location(s, p, location_id, "write")
    keep = normalize(body.keep)
    others = [normalize(x) for x in body.others]
    if not keep or keep in others or "" in others or len(set(others)) != len(others):
        raise ApiError(400, "invalid_paths", "keep one file and list each other file once")
    job = enqueue(s, RESOLVE, {"location_id": location.id, "keep": keep, "others": others, "action": body.action},
                  location_id=location.id, created_by=p.user.id, concurrency_key=scan_key(location.id))
    audit(request, s, "file.dedupe", p.user, target_type="path", target_id=f"{location.id}:{keep}",
          details={"action": body.action, "others": others[:50], "count": len(others), "job_id": job.id})
    s.commit()
    return job_out(job)
