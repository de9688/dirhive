# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Background jobs: a queue kept in the database, and the worker that runs it.

State machine: queued -> running -> succeeded | failed | cancelled.

A worker claims a queued job with one atomic UPDATE and then holds a lease on it, renewed
by a heartbeat. If the worker dies, the lease runs out and the job is queued again (or
failed once ``max_attempts`` is used up). Jobs that share a ``concurrency_key`` never run
at the same time; a partial unique index in the database guarantees it. A job that raises
an error fails at once and is not retried automatically; users can retry it.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
import uuid
from datetime import timedelta
from typing import Any
from collections import Counter
from collections.abc import Callable, Iterable

from sqlalchemy import delete, false, func, literal, or_, select, true, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from .models import Job, JobEvent, Location, User
from .types import UTCDateTime, utcnow

log = logging.getLogger("dirhive.jobs")

QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED = (
    "queued", "running", "succeeded", "failed", "cancelled",
)
ACTIVE = (QUEUED, RUNNING)
FINISHED = (SUCCEEDED, FAILED, CANCELLED)


class JobCancelled(Exception):
    """Raised inside a handler when a user cancelled the job."""


class JobInterrupted(Exception):
    """Raised inside a handler when the worker stops or lost the lease; the job is queued again."""


class JobRefused(Exception):
    """The job's starter may not do any more what the job does; it fails without running."""


Handler = Callable[["JobContext", dict], dict | None]
Access = Callable[[dict], list[tuple[int, str]]]
_HANDLERS: dict[str, Handler] = {}
_RESUMABLE: set[str] = set()
_ACCESS: dict[str, Access] = {}
_NOT_HELD: set[str] = set()
_LEVELS = {"read": 1, "write": 2, "manage": 3}


def in_location(params: dict) -> list[tuple[int, str]]:
    """The access most jobs need: to write in the location they work in."""
    return [(int(params["location_id"]), "write")]


def register(kind: str, *, resumable: bool = False, access: Access | None = None,
             held: bool = True) -> Callable[[Handler], Handler]:
    """Register a handler for a job kind. Plugins will use this too.

    A resumable handler saves checkpoints (``ctx.checkpoint``); a retry of its job starts
    from the last one instead of from scratch.

    ``access`` tells from a job's parameters what starting it needs: a (location id, level)
    for every location it works in. Whoever started the job must still have that when it
    begins to run, and whoever retries it must have it then (see ``refusal``); a kind that
    does not say is retried by administrators only. ``held=False``: the job runs whatever
    has become of its starter.
    """

    def decorate(fn: Handler) -> Handler:
        _HANDLERS[kind] = fn
        if resumable:
            _RESUMABLE.add(kind)
        if access is not None:
            _ACCESS[kind] = access
        if not held:
            _NOT_HELD.add(kind)
        return fn

    return decorate


def unregister(kind: str) -> None:
    _HANDLERS.pop(kind, None)
    _RESUMABLE.discard(kind)
    _ACCESS.pop(kind, None)
    _NOT_HELD.discard(kind)


def access_needed(kind: str, params: dict | None) -> list[tuple[int, str]] | None:
    """What a job of ``kind`` with these parameters needs: (location id, level) pairs, or
    None when its kind does not say (a plugin's) or the parameters are not what it expects."""
    registered_handlers()
    tell = _ACCESS.get(kind)
    if tell is None:
        return None
    try:
        return tell(params or {})
    except (KeyError, TypeError, ValueError):
        return None


def refusal(session: Session, job: Job) -> str | None:
    """Why ``job`` may not run now, or None.

    A job runs with the access its starter has when it runs, not the access they had when
    it was queued: between the two an administrator may have taken a location away from
    them or turned their account off, and the copy or extraction they left waiting would
    be done all the same. Jobs nobody started (a scheduled index run) are the server's own.
    """
    from .shares import owner_rank

    if job.created_by is None or job.kind in _NOT_HELD:
        return None
    user = session.get(User, job.created_by)
    if user is None or not user.is_active:
        return "the account that started this job has been turned off"
    if user.is_admin:
        return None
    needs = access_needed(job.kind, job.params)
    if needs is None:  # a plugin's: at least the location it was started in must still be theirs to see
        needs = [(job.location_id, "read")] if job.location_id is not None else []
    for location_id, level in needs:
        location = session.get(Location, location_id)
        if location is None:
            continue  # the job says so itself
        if not location.enabled or owner_rank(session, user, location_id) < _LEVELS[level]:
            return f"{user.username}, who started this job, no longer has {level} access to {location.name}"
    return None


def registered_handlers() -> dict[str, Handler]:
    # The modules below register the built-in handlers.
    from . import (archive_convert, archive_edit, archive_pack, archives, duplicates, tasks,  # noqa: F401
                   textmerge, texttools)

    return dict(_HANDLERS)


# -- helpers used by the API -----------------------------------------------------------


def add_event(session: Session, job_id: int, message: str, level: str = "info",
              data: dict | None = None) -> None:
    session.add(JobEvent(job_id=job_id, message=message[:2000], level=level, data=data,
                         created_at=utcnow()))


def enqueue(session: Session, kind: str, params: dict[str, Any], *,
            location_id: int | None = None, created_by: int | None = None,
            concurrency_key: str | None = None, priority: int = 0,
            max_attempts: int = 3) -> Job:
    now = utcnow()
    job = Job(kind=kind, params=params, location_id=location_id, created_by=created_by,
              concurrency_key=concurrency_key, priority=priority, max_attempts=max_attempts,
              state=QUEUED, created_at=now, updated_at=now)
    session.add(job)
    session.flush()
    add_event(session, job.id, "queued")
    return job


def active_job(session: Session, concurrency_key: str) -> Job | None:
    return session.scalars(
        select(Job)
        .where(Job.concurrency_key == concurrency_key, Job.state.in_(ACTIVE))
        .order_by(Job.id)
        .limit(1)
    ).first()


def request_cancel(session: Session, job: Job) -> Job:
    """Cancel a queued job at once; ask a running one to stop at its next check."""
    now = utcnow()
    result = session.execute(
        update(Job)
        .where(Job.id == job.id, Job.state == QUEUED)
        .values(state=CANCELLED, cancel_requested=True, finished_at=now, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount:
        add_event(session, job.id, "cancelled before it started")
    else:
        result = session.execute(
            update(Job)
            .where(Job.id == job.id, Job.state == RUNNING)
            .values(cancel_requested=True, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount:
            add_event(session, job.id, "cancellation requested")
    session.flush()
    session.refresh(job)
    return job


def retry(session: Session, job: Job, created_by: int | None, secrets: dict[str, str] | None = None) -> Job:
    """Queue a fresh copy of a failed or cancelled job. ``secrets``: what it was handed under
    "secret" and "new_secret" (see jobsecrets), kept anew, when it had them."""
    if job.state not in (FAILED, CANCELLED):
        raise ValueError("only failed or cancelled jobs can be retried")
    params = dict(job.params or {})
    params.pop("secret", None)  # removed when the job ended; it is asked for again
    params.pop("new_secret", None)
    params.update(secrets or {})
    new = enqueue(session, job.kind, params, location_id=job.location_id,
                  created_by=created_by, concurrency_key=job.concurrency_key,
                  priority=job.priority, max_attempts=job.max_attempts)
    if job.kind in _RESUMABLE and job.result:
        new.result = dict(job.result)  # carry on where the failed job stopped
    add_event(session, new.id, f"retry of job {job.id}")
    add_event(session, job.id, f"retried as job {new.id}")
    return new


_PURGE_ROWS = 1000


def purge(sessions: sessionmaker[Session], days: int, seconds: float = 20.0) -> int:
    """Deletes the jobs that ended more than ``days`` ago (0 keeps them all), a part at a
    time and for about ``seconds``: the rest waits for the next round. Their events go
    with them (the database deletes those). Returns how many went."""
    if days <= 0:
        return 0
    cutoff, until, gone = utcnow() - timedelta(days=days), time.monotonic() + seconds, 0
    ended = (Job.state.in_(FINISHED), func.coalesce(Job.finished_at, Job.updated_at) < cutoff)
    while time.monotonic() < until:
        with sessions() as s:
            ids = s.scalars(select(Job.id).where(*ended).order_by(Job.id).limit(_PURGE_ROWS)).all()
            if not ids:
                break
            gone += s.execute(delete(Job).where(Job.id.in_(ids), *ended)
                              .execution_options(synchronize_session=False)).rowcount
            s.commit()
    return gone


def visible_to(session: Session, user, job: Job) -> bool:
    """Whether the user may see the job: administrators, whoever started it, and anyone with
    access to its location; a copy or move also needs access to the location it reads from,
    whose paths it shows."""
    from .shares import owner_rank

    if not user.is_active:
        return False
    if user.is_admin or job.created_by == user.id:
        return True
    if job.location_id is None or owner_rank(session, user, job.location_id) == 0:
        return False
    if job.kind == "transfer":
        source = (job.params or {}).get("source_location_id")
        return source is not None and owner_rank(session, user, int(source)) > 0
    return True


def announce_finished(sessions, job_id: int, kind: str, state: str, location_id: int | None) -> None:
    """A job ended: tell plugins, and queue the notifications that want it. Call it after the
    commit that ended the job."""
    from . import events, notify

    events.emit("job.finished", job_id=job_id, kind=kind, state=state, location_id=location_id)
    try:
        notify.job_finished(sessions, job_id)
    except Exception:
        log.exception("could not queue notifications for job %s", job_id)


# -- the queue as workers see it -----------------------------------------------------


class Queue:
    def __init__(self, sessions: sessionmaker[Session], lease_seconds: int = 60):
        self.sessions = sessions
        self.lease = timedelta(seconds=lease_seconds)

    def claim(self, worker_id: str, kinds: Iterable[str], skip: Iterable[int] = (),
              only: int | None = None) -> Job | None:
        """Start the most urgent queued job of one of ``kinds``, or return None. With
        ``only``, that job and no other.

        Workers call this every second, so finding nothing costs one read: the UPDATE runs only
        when there is a job to take (on SQLite even an UPDATE that matches nothing takes the
        database's write lock, and the web server would wait for it).

        ``skip``: the jobs this worker still has a thread for. One of them is queued again
        when its lease ran out (the database could not be reached for a while), before its
        thread has heard of it: taken now, it would be run twice at once.
        """
        kinds, skip = list(kinds), list(skip)
        if not kinds:
            return None
        jobs = Job.__table__
        cand = jobs.alias("cand")
        running = jobs.alias("running")
        key_busy = (
            select(running.c.id)
            .where(running.c.state == RUNNING, running.c.concurrency_key == cand.c.concurrency_key)
            .exists()
        )
        candidates = (
            select(cand.c.id)
            .where(
                cand.c.state == QUEUED,
                cand.c.kind.in_(kinds),
                cand.c.cancel_requested == false(),
                or_(cand.c.concurrency_key.is_(None), ~key_busy),
                *([cand.c.id.notin_(skip)] if skip else []),
                *([cand.c.id == only] if only is not None else []),
            )
            .order_by(cand.c.priority.desc(), cand.c.id)
            .limit(1)
        )
        pick = (
            candidates
            .with_for_update(skip_locked=True, of=cand)  # PostgreSQL; SQLite ignores it
            .scalar_subquery()
        )
        now = utcnow()
        stmt = (
            update(jobs)
            .where(jobs.c.id == pick, jobs.c.state == QUEUED)
            .values(
                state=RUNNING,
                lease_owner=worker_id,
                lease_expires_at=now + self.lease,
                attempts=jobs.c.attempts + 1,
                started_at=func.coalesce(jobs.c.started_at, literal(now, UTCDateTime())),
                updated_at=now,
            )
            .returning(jobs.c.id)
        )
        with self.sessions() as s:
            if s.execute(candidates).first() is None:
                return None
            try:
                job_id = s.execute(stmt).scalar()
                if job_id is None:
                    s.rollback()
                    return None
                add_event(s, job_id, f"started by {worker_id}")
                s.commit()
            except IntegrityError:
                # Another worker started a job with the same concurrency key a moment ago.
                s.rollback()
                return None
            return s.get(Job, job_id)

    def reap(self) -> int:
        handled, ended = self._reap()
        for job_id, kind, state, location_id in ended:  # gave up on: tell plugins and channels
            announce_finished(self.sessions, job_id, kind, state, location_id)
        return handled

    def _reap(self) -> tuple[int, list[tuple[int, str, str, int | None]]]:
        """Handle running jobs whose worker stopped renewing the lease."""
        now = utcnow()
        handled = 0
        with self.sessions() as s:
            rows = s.execute(
                select(Job.id, Job.attempts, Job.max_attempts, Job.cancel_requested, Job.lease_owner,
                       Job.kind, Job.location_id)
                .where(Job.state == RUNNING, Job.lease_expires_at < now)
            ).all()
            ended = []
            for r in rows:
                if r.cancel_requested:
                    state, message = CANCELLED, "cancelled (its worker stopped responding)"
                elif r.attempts < r.max_attempts:
                    state, message = QUEUED, f"worker {r.lease_owner} stopped responding; queued again"
                else:
                    state, message = FAILED, (
                        f"worker {r.lease_owner} stopped responding; gave up after {r.attempts} attempts"
                    )
                values: dict[str, Any] = dict(state=state, lease_owner=None, lease_expires_at=None,
                                              updated_at=now)
                if state != QUEUED:
                    values["finished_at"] = now
                if state == FAILED:
                    values["error"] = message
                result = s.execute(
                    update(Job)
                    .where(Job.id == r.id, Job.state == RUNNING, Job.lease_owner == r.lease_owner,
                           Job.lease_expires_at < now)
                    .values(**values)
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount:
                    add_event(s, r.id, message, level="warning")
                    handled += 1
                    if state != QUEUED:
                        ended.append((r.id, r.kind, state, r.location_id))
            # A queued job that is to be cancelled is taken by nobody. None is left that way
            # any more, but one that an earlier version left is ended here.
            for r in s.execute(select(Job.id, Job.kind, Job.location_id)
                               .where(Job.state == QUEUED, Job.cancel_requested == true())).all():
                result = s.execute(
                    update(Job)
                    .where(Job.id == r.id, Job.state == QUEUED, Job.cancel_requested == true())
                    .values(state=CANCELLED, finished_at=now, updated_at=now)
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount:
                    add_event(s, r.id, "cancelled before it started")
                    handled += 1
                    ended.append((r.id, r.kind, CANCELLED, r.location_id))
            s.commit()
        return handled, ended

    def heartbeat(self, job_id: int, worker_id: str) -> tuple[bool, bool]:
        """Renew the lease. Returns (still ours, cancellation requested)."""
        now = utcnow()
        with self.sessions() as s:
            row = s.execute(
                update(Job)
                .where(Job.id == job_id, Job.lease_owner == worker_id, Job.state == RUNNING)
                .values(lease_expires_at=now + self.lease, updated_at=now)
                .returning(Job.cancel_requested)
                .execution_options(synchronize_session=False)
            ).first()
            s.commit()
        return row is not None, bool(row is not None and row[0])

    def progress(self, job_id: int, worker_id: str, done: int | None, total: int | None,
                 message: str | None) -> None:
        values: dict[str, Any] = {"updated_at": utcnow()}
        if done is not None:
            values["progress_done"] = done
        if total is not None:
            values["progress_total"] = total
        if message is not None:
            values["message"] = message[:500]
        with self.sessions() as s:
            s.execute(
                update(Job)
                .where(Job.id == job_id, Job.lease_owner == worker_id, Job.state == RUNNING)
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            s.commit()

    def log(self, job_id: int, message: str, level: str = "info", data: dict | None = None) -> None:
        with self.sessions() as s:
            add_event(s, job_id, message, level, data)
            s.commit()

    def checkpoint(self, job_id: int, worker_id: str, data: dict) -> None:
        """Save how far a job got (in its result), so a rerun can skip finished work."""
        with self.sessions() as s:
            s.execute(
                update(Job)
                .where(Job.id == job_id, Job.lease_owner == worker_id, Job.state == RUNNING)
                .values(result=data, updated_at=utcnow())
                .execution_options(synchronize_session=False)
            )
            s.commit()

    def finish(self, job_id: int, worker_id: str, state: str, *, result: dict | None = None,
               error: str = "") -> bool:
        now = utcnow()
        with self.sessions() as s:
            values: dict[str, Any] = dict(state=state, error=error[:4000], lease_owner=None,
                                          lease_expires_at=None, finished_at=now, updated_at=now)
            if result is not None:
                values["result"] = result  # otherwise keep the last checkpoint, if any
            res = s.execute(
                update(Job)
                .where(Job.id == job_id, Job.lease_owner == worker_id, Job.state == RUNNING)
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            if res.rowcount:
                message = {SUCCEEDED: "finished", CANCELLED: "cancelled"}.get(state, f"failed: {error[:300]}")
                add_event(s, job_id, message, level="error" if state == FAILED else "info")
            s.commit()
            return bool(res.rowcount)

    def requeue(self, job_id: int, worker_id: str, reason: str) -> bool:
        """Give a job back without counting the attempt (the worker is shutting down). One
        that was asked to stop in the meantime is cancelled instead: nobody takes a queued job
        that is to be cancelled, and it would wait for ever, in the way of the next one."""
        now = utcnow()
        mine = (Job.id == job_id, Job.lease_owner == worker_id, Job.state == RUNNING)
        with self.sessions() as s:
            res = s.execute(
                update(Job)
                .where(*mine, Job.cancel_requested == false())
                .values(state=QUEUED, lease_owner=None, lease_expires_at=None,
                        attempts=Job.attempts - 1, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if res.rowcount:
                add_event(s, job_id, f"queued again: {reason}", level="warning")
            else:
                res = s.execute(
                    update(Job)
                    .where(*mine)
                    .values(state=CANCELLED, lease_owner=None, lease_expires_at=None, finished_at=now,
                            updated_at=now)
                    .execution_options(synchronize_session=False)
                )
                if res.rowcount:
                    add_event(s, job_id, "cancelled")
            s.commit()
            return bool(res.rowcount)


# -- running jobs ----------------------------------------------------------------------


class JobContext:
    """What a handler gets: its parameters, database sessions, progress and stop checks."""

    alone = False  # True in a helper process that does one part of a job by itself

    def __init__(self, worker: Worker, job: Job):
        self.worker = worker
        self.job_id = job.id
        self.kind = job.kind
        self.params = dict(job.params or {})
        self.location_id = job.location_id
        self.sessions = worker.sessions
        self.settings = worker.settings
        self.created_by = job.created_by
        # A job that was interrupted and queued again finds its last checkpoint here.
        self.resume = dict(job.result or {})
        self.cancelled = threading.Event()
        self.lost = threading.Event()
        self._last_progress = 0.0
        self._last_checkpoint = float("-inf")

    def check(self) -> None:
        """Call this often. Raises when the job should stop."""
        if self.lost.is_set():
            raise JobInterrupted("this worker lost the job's lease")
        if self.worker.stopping.is_set():
            raise JobInterrupted("the worker is shutting down")
        if self.cancelled.is_set():
            raise JobCancelled()

    def progress(self, done: int | None = None, total: int | None = None,
                 message: str | None = None, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_progress < 1.0:
            return
        self._last_progress = now
        self.worker.queue.progress(self.job_id, self.worker.worker_id, done, total, message)

    def log(self, message: str, level: str = "info", data: dict | None = None) -> None:
        self.worker.queue.log(self.job_id, message, level, data)

    def checkpoint(self, data: dict, *, every: float = 0.0) -> bool:
        """Save how far the job got; with ``every``, only when the last save was that many
        seconds ago (each one writes all of ``data``). Returns whether it was saved."""
        if time.monotonic() - self._last_checkpoint < every:
            return False
        self.worker.queue.checkpoint(self.job_id, self.worker.worker_id, data)
        self._last_checkpoint = time.monotonic()
        return True


class Worker:
    """Runs jobs in threads, at most ``settings.worker_concurrency[kind]`` of each kind (default 1).

    Run more worker processes for more throughput; concurrency keys still hold across them.
    """

    def __init__(self, db, settings, *, handlers: dict[str, Handler] | None = None,
                 worker_id: str | None = None, poll_seconds: float = 1.0):
        self.sessions = db.sessions
        self.settings = settings
        self.queue = Queue(db.sessions, settings.job_lease_seconds)
        self.handlers = registered_handlers() if handlers is None else dict(handlers)
        limits = settings.worker_concurrency
        self.limits = {kind: limits.get(kind, 1) for kind in self.handlers}
        self.limits = {kind: n for kind, n in self.limits.items() if n > 0}
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self.poll_seconds = poll_seconds
        self.maintenance_seconds = 600.0
        self.schedule_seconds = 60.0  # how often to look for locations due to be indexed
        self.heartbeat_seconds = min(5.0, settings.job_lease_seconds / 3)
        # Leases last job_lease_seconds, so looking for expired ones every few seconds is enough.
        self.reap_seconds = self.heartbeat_seconds
        self.notify_seconds = 3.0  # how often to send the notifications that are due
        self.stopping = threading.Event()
        self._lock = threading.Lock()
        self._running: dict[int, tuple[threading.Thread, JobContext]] = {}

    # -- loop -----------------------------------------------------------------

    def run_forever(self) -> None:
        heartbeat_stop = threading.Event()
        beat = threading.Thread(target=self._heartbeat_loop, args=(heartbeat_stop,),
                                name="dirhive-heartbeat", daemon=True)
        beat.start()
        notifier = threading.Thread(target=self._notify_loop, args=(heartbeat_stop,),
                                    name="dirhive-notify", daemon=True)
        notifier.start()
        log.info("worker %s started; job kinds: %s", self.worker_id, self.limits)
        try:
            next_maintenance = time.monotonic() + 30
            next_schedule = time.monotonic() + 15
            next_reap = 0.0
            while not self.stopping.is_set():
                try:
                    if time.monotonic() >= next_reap:
                        next_reap = time.monotonic() + self.reap_seconds
                        self.queue.reap()
                    self.start_available()
                except Exception:
                    log.exception("worker loop error")
                if time.monotonic() >= next_maintenance:
                    next_maintenance = time.monotonic() + self.maintenance_seconds
                    self._maintenance()
                if time.monotonic() >= next_schedule:
                    next_schedule = time.monotonic() + self.schedule_seconds
                    self._schedule()
                self.stopping.wait(self.poll_seconds)
        finally:
            self.join(timeout=60)
            heartbeat_stop.set()
            beat.join(timeout=10)
            notifier.join(timeout=20)
            log.info("worker %s stopped", self.worker_id)

    def stop(self) -> None:
        self.stopping.set()

    def start_available(self) -> int:
        """Start queued jobs while there is room. One claim covers every kind with room left,
        so an idle worker makes a single query per round however many kinds it runs."""
        started = 0
        while not self.stopping.is_set():
            with self._lock:
                running = list(self._running)
            job = self.queue.claim(self.worker_id, self._kinds_with_room(), running)
            if job is None:
                break
            ctx = JobContext(self, job)
            thread = threading.Thread(target=self._run_thread, args=(ctx,),
                                      name=f"dirhive-job-{job.id}", daemon=True)
            with self._lock:
                self._running[job.id] = (thread, ctx)
            thread.start()
            started += 1
        return started

    def run_until_idle(self, timeout: float = 120.0) -> int:
        """Run queued jobs one by one in this thread until none are left. For tests and the CLI."""
        deadline = time.monotonic() + timeout
        ran = 0
        heartbeat_stop = threading.Event()
        beat = threading.Thread(target=self._heartbeat_loop, args=(heartbeat_stop,),
                                name="dirhive-heartbeat", daemon=True)
        beat.start()
        try:
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError("jobs were still queued when the time ran out")
                self.queue.reap()
                job = self.queue.claim(self.worker_id, list(self.limits))
                if job is None:
                    return ran
                ctx = JobContext(self, job)
                with self._lock:
                    self._running[job.id] = (threading.current_thread(), ctx)
                try:
                    self._execute(ctx)
                finally:
                    with self._lock:
                        self._running.pop(job.id, None)
                ran += 1
        finally:
            heartbeat_stop.set()
            beat.join(timeout=10)

    def run_one(self, job_id: int, timeout: float = float("inf")) -> str:
        """Run this job here, unless a worker has it or takes it first: then wait for that
        worker. Returns the state it ended in. For the command line, which is to do the one
        job it queued: what else is waiting was queued by users for the worker, and done
        here it would be done as whoever runs the command, often root."""
        deadline = time.monotonic() + timeout
        heartbeat_stop = threading.Event()
        beat = threading.Thread(target=self._heartbeat_loop, args=(heartbeat_stop,),
                                name="dirhive-heartbeat", daemon=True)
        beat.start()
        try:
            while True:
                self.queue.reap()
                job = self.queue.claim(self.worker_id, list(self.limits), only=job_id)
                if job is not None:
                    ctx = JobContext(self, job)
                    with self._lock:
                        self._running[job.id] = (threading.current_thread(), ctx)
                    try:
                        self._execute(ctx)
                    finally:
                        with self._lock:
                            self._running.pop(job.id, None)
                with self.sessions() as s:
                    state = s.scalar(select(Job.state).where(Job.id == job_id))
                if state is None or state in FINISHED:
                    return state or "unknown"
                if time.monotonic() > deadline:
                    raise TimeoutError(f"job {job_id} had not ended when the time ran out")
                if job is None:
                    time.sleep(self.poll_seconds)  # a worker has it, or what it waits for
        finally:
            heartbeat_stop.set()
            beat.join(timeout=10)

    def join(self, timeout: float = 30.0) -> bool:
        """Wait for running jobs to end. Returns True when none are left."""
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                threads = [t for t, _ in self._running.values() if t is not threading.current_thread()]
            if not threads:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            threads[0].join(timeout=min(remaining, 0.5))

    def heartbeat_once(self) -> None:
        with self._lock:
            contexts = [ctx for _, ctx in self._running.values()]
        for ctx in contexts:
            try:
                ours, cancel = self.queue.heartbeat(ctx.job_id, self.worker_id)
            except Exception:
                log.exception("heartbeat for job %s failed", ctx.job_id)
                continue
            if not ours:
                ctx.lost.set()
            if cancel:
                ctx.cancelled.set()

    # -- internals ----------------------------------------------------------------

    def _maintenance(self) -> None:
        from .maintenance import run as run_maintenance

        try:
            done = run_maintenance(self.sessions, self.settings)
            if any(done.values()):
                log.info("maintenance: %s", done)
        except Exception:
            log.exception("maintenance failed")

    def _schedule(self) -> None:
        from .tasks import INDEX, queue_scheduled_indexes

        if INDEX not in self.limits:  # this worker does not run index jobs
            return
        try:
            queued = queue_scheduled_indexes(self.sessions, self.settings)
            if queued:
                log.info("scheduled index jobs queued: %s", queued)
        except Exception:
            log.exception("scheduling index runs failed")

    def _kinds_with_room(self) -> list[str]:
        with self._lock:
            running = Counter(ctx.kind for _, ctx in self._running.values())
        return [kind for kind, limit in self.limits.items() if running[kind] < limit]

    def _notify_loop(self, stop: threading.Event) -> None:
        from . import notify

        while not stop.wait(self.notify_seconds):
            try:
                notify.send_due(self.sessions, self.settings)
            except Exception:
                log.exception("sending notifications failed")

    def _heartbeat_loop(self, stop: threading.Event) -> None:
        while not stop.wait(self.heartbeat_seconds):
            self.heartbeat_once()

    def _run_thread(self, ctx: JobContext) -> None:
        try:
            self._execute(ctx)
        finally:
            with self._lock:
                self._running.pop(ctx.job_id, None)

    def _execute(self, ctx: JobContext) -> None:
        q, me = self.queue, self.worker_id
        try:
            try:
                ctx.check()
                with self.sessions() as s:
                    job = s.get(Job, ctx.job_id)
                    refused = refusal(s, job) if job is not None else None
                if refused:
                    raise JobRefused(refused)
                result = self.handlers[ctx.kind](ctx, ctx.params)
            except JobRefused as exc:
                q.finish(ctx.job_id, me, FAILED, error=f"not run: {exc}")
            except JobCancelled:
                q.finish(ctx.job_id, me, CANCELLED)
            except JobInterrupted as exc:
                if not ctx.lost.is_set():
                    q.requeue(ctx.job_id, me, str(exc))
            except Exception as exc:
                log.exception("job %s (%s) failed", ctx.job_id, ctx.kind)
                q.finish(ctx.job_id, me, FAILED, error=f"{type(exc).__name__}: {exc}")
            else:
                q.finish(ctx.job_id, me, SUCCEEDED, result=result)
            with self.sessions() as s:
                job = s.get(Job, ctx.job_id)
                state = job.state if job is not None else "unknown"
            if state in (SUCCEEDED, FAILED, CANCELLED) and (ctx.params.get("secret") or ctx.params.get("new_secret")):
                from . import jobsecrets
                jobsecrets.drop(self.settings, ctx.params.get("secret"))
                jobsecrets.drop(self.settings, ctx.params.get("new_secret"))
            if state in (SUCCEEDED, FAILED, CANCELLED):
                announce_finished(self.sessions, ctx.job_id, ctx.kind, state, ctx.location_id)
        except Exception:
            # Could not even record the outcome; the lease will expire and the reaper takes over.
            log.exception("could not record the outcome of job %s", ctx.job_id)
