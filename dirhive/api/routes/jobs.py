# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Jobs: list, inspect, follow events, cancel, retry."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from ... import jobs as jobqueue
from ... import jobsecrets, plugins
from ...archive_convert import NEW_PARAM
from ...archive_pack import ARCHIVE_CREATE
from ...archives import MAX_PASSWORD
from ...jobs import visible_to
from ...models import Grant, Job, JobEvent
from ...tasks import TRANSFER
from ..deps import RANK, Principal, access_rank, audit, db_session, load_location, principal
from ..errors import ApiError
from ..out import job_out
from .archives import _password, _remembered

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


def _can_see(s: Session, p: Principal, job: Job) -> bool:
    return visible_to(s, p.user, job)


def _load(s: Session, p: Principal, job_id: int, *, manage: bool = False) -> Job:
    job = s.get(Job, job_id)
    if job is None or not _can_see(s, p, job):
        raise ApiError(404, "not_found", "job not found")
    if manage and not p.user.is_admin and job.created_by != p.user.id:
        rank = access_rank(s, p.user, job.location_id) if job.location_id is not None else 0
        if rank < RANK["manage"]:
            raise ApiError(403, "forbidden", "this needs manage access to the job's location")
    return job


class RetryIn(BaseModel):
    # For a job that was handed a password (an archive's): it is not kept, so it is given again.
    password: str | None = Field(default=None, max_length=MAX_PASSWORD)
    new_password: str | None = Field(default=None, max_length=MAX_PASSWORD)  # of the archive a conversion writes


def _check_retry(s: Session, p: Principal, job: Job) -> None:
    """A retry does the work again, so it needs the access starting it needs, now. Every
    kind of job DirHive has says what that is; a plugin's may say who can retry it."""
    if p.user.is_admin:
        return
    needs = jobqueue.access_needed(job.kind, job.params)
    check = plugins.retry_check(job.kind)
    if needs is None and check is None:
        raise ApiError(403, "forbidden", "only an administrator can retry this job")
    for location_id, level in needs or []:
        try:
            load_location(s, p, location_id, level)
        except ApiError as exc:
            raise ApiError(403, "forbidden", "you no longer have the access this job needs") from exc
    if check is not None and not check(s, p.user, job):
        raise ApiError(403, "forbidden", "only an administrator can retry this job")


def _passwords_again(request: Request, p: Principal, job: Job, body: RetryIn | None) -> dict[str, str]:
    """What a retried job is handed in place of the passwords the first one had.

    A password is removed when its job ends (jobsecrets): a retry without one opened an
    encrypted archive with no password, or wrote the new one without, and failed. It is
    taken from the request, or from what the caller unlocked the archive with a while ago;
    with neither the answer says which is wanted.
    """
    params = job.params or {}
    had, had_new = jobsecrets.PARAM in params, NEW_PARAM in params
    if not had and not had_new:
        return {}
    password = _password(body.password if body else None)
    path = params.get("path")
    if had and password is None and isinstance(path, str) and job.location_id is not None:
        password = _remembered(p, job.location_id, path)
    new = _password(body.new_password if body else None)
    kept = had and bool(params.get("same_password"))  # the conversion kept the archive's own
    if had_new and new is None and kept:
        new = password
    missing = {**({"password": True} if had and password is None else {}),
               **({"new_password": True} if had_new and new is None and not kept else {})}
    if missing:
        raise ApiError(409, "password_required",
                       "this job was given a password, which is not kept: give it again", missing)
    written = new if had_new else password if job.kind == ARCHIVE_CREATE else None
    if written and params.get("format") == "zip" and not written.isascii():
        raise ApiError(400, "bad_password", "a zip password can only use ASCII letters, digits and symbols; "
                       "choose 7z for others")
    settings = request.app.state.settings
    return {**({jobsecrets.PARAM: jobsecrets.put(settings, password)} if had else {}),
            **({NEW_PARAM: jobsecrets.put(settings, new)} if had_new else {})}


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
    if job.state == jobqueue.CANCELLED:  # it had not started: no worker will report it
        # ... or remove the password kept for it, which is in a file in clear.
        for name in (jobsecrets.PARAM, NEW_PARAM):
            jobsecrets.drop(request.app.state.settings, (job.params or {}).get(name))
        jobqueue.announce_finished(request.app.state.db.sessions, job.id, job.kind, job.state, job.location_id)
    return job_out(job)


@router.post("/{job_id}/retry", status_code=202)
def retry_job(job_id: int, request: Request, body: RetryIn | None = None, p: Principal = Depends(principal),
              s: Session = Depends(db_session)):
    job = _load(s, p, job_id, manage=True)
    if job.state not in (jobqueue.FAILED, jobqueue.CANCELLED):
        raise ApiError(409, "not_retryable", "only failed or cancelled jobs can be retried")
    _check_retry(s, p, job)
    if job.concurrency_key and jobqueue.active_job(s, job.concurrency_key) is not None:
        raise ApiError(409, "job_running", "a job for the same target is already queued or running")
    new = jobqueue.retry(s, job, p.user.id, _passwords_again(request, p, job, body))
    audit(request, s, "job.retry", p.user, target_type="job", target_id=job.id,
          details={"new_job_id": new.id})
    s.commit()
    return job_out(new)
