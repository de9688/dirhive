# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Jobs: list, inspect, follow events, cancel, retry."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from ... import jobs as jobqueue
from ... import plugins
from ...archives import EXTRACT
from ...duplicates import RESOLVE, SCAN
from ...models import Grant, Job, JobEvent
from ...tasks import INDEX, TRANSFER
from ..deps import RANK, Principal, access_rank, audit, db_session, load_location, principal
from ..errors import ApiError
from ..out import job_out

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


def _can_see(s: Session, p: Principal, job: Job) -> bool:
    """Admins, whoever started the job, and anyone with access to its location; a copy or
    move also needs access to the location it reads from, whose paths it shows."""
    if p.user.is_admin or job.created_by == p.user.id:
        return True
    if job.location_id is None or access_rank(s, p.user, job.location_id) == 0:
        return False
    if job.kind == TRANSFER:
        source = (job.params or {}).get("source_location_id")
        return source is not None and access_rank(s, p.user, int(source)) > 0
    return True


def _load(s: Session, p: Principal, job_id: int, *, manage: bool = False) -> Job:
    job = s.get(Job, job_id)
    if job is None or not _can_see(s, p, job):
        raise ApiError(404, "not_found", "job not found")
    if manage and not p.user.is_admin and job.created_by != p.user.id:
        rank = access_rank(s, p.user, job.location_id) if job.location_id is not None else 0
        if rank < RANK["manage"]:
            raise ApiError(403, "forbidden", "this needs manage access to the job's location")
    return job


def _check_retry(s: Session, p: Principal, job: Job) -> None:
    """A retry does the work again, so it needs the access starting it needs, now."""
    if p.user.is_admin:
        return
    params = job.params or {}

    def need(location_id, level: str) -> None:
        try:
            load_location(s, p, int(location_id), level)
        except ApiError as exc:
            raise ApiError(403, "forbidden", "you no longer have the access this job needs") from exc

    if job.kind == INDEX:
        need(params["location_id"], "write" if params.get("path") else "manage")
    elif job.kind == TRANSFER:
        source, target = int(params["source_location_id"]), int(params["target_location_id"])
        need(source, "write" if params.get("op") == "move" or source == target else "read")
        need(target, "write")
    elif job.kind in (EXTRACT, SCAN, RESOLVE):
        need(params["location_id"], "write")
    else:
        check = plugins.retry_check(job.kind)
        if check is None or not check(s, p.user, job):
            raise ApiError(403, "forbidden", "only an administrator can retry this job")


@router.get("")
def list_jobs(
    state: Literal["queued", "running", "succeeded", "failed", "cancelled"] | None = None,
    kind: str | None = None,
    location_id: int | None = None,
    before_id: int | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    p: Principal = Depends(principal),
    s: Session = Depends(db_session),
):
    query = select(Job)
    if not p.user.is_admin:  # the same rule as _can_see
        readable = select(Grant.location_id).where(Grant.user_id == p.user.id)
        source = Job.params["source_location_id"].as_integer()
        query = query.where(or_(
            Job.created_by == p.user.id,
            and_(Job.location_id.in_(readable), or_(Job.kind != TRANSFER, source.in_(readable))),
        ))
    if state:
        query = query.where(Job.state == state)
    if kind:
        query = query.where(Job.kind == kind)
    if location_id is not None:
        query = query.where(Job.location_id == location_id)
    if before_id is not None:
        query = query.where(Job.id < before_id)
    rows = list(s.scalars(query.order_by(Job.id.desc()).limit(limit + 1)))
    more = len(rows) > limit
    rows = rows[:limit]
    return {"items": [job_out(j) for j in rows], "next_before_id": rows[-1].id if more else None}


@router.get("/{job_id}")
def get_job(job_id: int, p: Principal = Depends(principal), s: Session = Depends(db_session)):
    return job_out(_load(s, p, job_id))


@router.get("/{job_id}/events")
def job_events(job_id: int, after_id: int = 0, limit: int = Query(default=200, ge=1, le=1000),
               p: Principal = Depends(principal), s: Session = Depends(db_session)):
    job = _load(s, p, job_id)
    events = s.scalars(
        select(JobEvent).where(JobEvent.job_id == job.id, JobEvent.id > after_id)
        .order_by(JobEvent.id).limit(limit)
    )
    return {"items": [
        {"id": e.id, "created_at": e.created_at, "level": e.level, "message": e.message, "data": e.data}
        for e in events
    ]}


@router.post("/{job_id}/cancel")
def cancel_job(job_id: int, request: Request, p: Principal = Depends(principal),
               s: Session = Depends(db_session)):
    job = _load(s, p, job_id, manage=True)
    if job.state in jobqueue.FINISHED:
        raise ApiError(409, "already_finished", "this job has already ended")
    jobqueue.request_cancel(s, job)
    audit(request, s, "job.cancel", p.user, target_type="job", target_id=job.id)
    s.commit()
    return job_out(job)


@router.post("/{job_id}/retry", status_code=202)
def retry_job(job_id: int, request: Request, p: Principal = Depends(principal),
              s: Session = Depends(db_session)):
    job = _load(s, p, job_id, manage=True)
    if job.state not in (jobqueue.FAILED, jobqueue.CANCELLED):
        raise ApiError(409, "not_retryable", "only failed or cancelled jobs can be retried")
    _check_retry(s, p, job)
    if job.concurrency_key and jobqueue.active_job(s, job.concurrency_key) is not None:
        raise ApiError(409, "job_running", "a job for the same target is already queued or running")
    new = jobqueue.retry(s, job, p.user.id)
    audit(request, s, "job.retry", p.user, target_type="job", target_id=job.id,
          details={"new_job_id": new.id})
    s.commit()
    return job_out(new)
