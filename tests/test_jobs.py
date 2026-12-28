# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
import dataclasses
import os
import threading
import time
from contextlib import contextmanager
from datetime import timedelta

from sqlalchemy import event, select, update

from dirhive.jobs import Queue, Worker, enqueue, request_cancel, retry
from dirhive.models import Job, JobEvent
from dirhive.types import utcnow


def job(db, job_id) -> Job:
    with db.sessions() as s:
        return s.get(Job, job_id)


def events(db, job_id) -> list[str]:
    with db.sessions() as s:
        return list(s.scalars(select(JobEvent.message).where(JobEvent.job_id == job_id).order_by(JobEvent.id)))


def queue(db, **kw) -> int:
    with db.sessions() as s:
        j = enqueue(s, kw.pop("kind", "demo"), kw.pop("params", {}), **kw)
        s.commit()
        return j.id


def expire(db, job_id):
    with db.sessions() as s:
        s.execute(update(Job).where(Job.id == job_id).values(lease_expires_at=utcnow() - timedelta(seconds=1)))
        s.commit()


@contextmanager
def recorded_sql(db):
    """The first word of every statement the engine sends while the block runs."""
    seen: list[str] = []

    def record(conn, cursor, statement, params, context, executemany):
        seen.append(statement.split(None, 1)[0].upper())

    event.listen(db.engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(db.engine, "before_cursor_execute", record)


def test_job_runs_and_records_result(db, settings):
    def demo(ctx, params):
        ctx.progress(1, 1, "half way", force=True)
        return {"double": params["n"] * 2}

    jid = queue(db, params={"n": 21})
    assert Worker(db, settings, handlers={"demo": demo}).run_until_idle() == 1
    j = job(db, jid)
    assert (j.state, j.result, j.attempts, j.lease_owner) == ("succeeded", {"double": 42}, 1, None)
    assert (j.progress_done, j.message) == (1, "half way")
    assert j.started_at <= j.finished_at
    assert events(db, jid)[0] == "queued" and events(db, jid)[-1] == "finished"


def test_errors_fail_the_job(db, settings):
    def broken(ctx, params):
        raise ValueError("boom")

    jid = queue(db, kind="broken")
    Worker(db, settings, handlers={"broken": broken}).run_until_idle()
    j = job(db, jid)
    assert j.state == "failed" and j.error == "ValueError: boom" and j.attempts == 1


def test_same_concurrency_key_never_runs_twice(db):
    q = Queue(db.sessions, 60)
    a = queue(db, concurrency_key="k")
    b = queue(db, concurrency_key="k")
    c = queue(db)
    assert q.claim("w1", ["demo"]).id == a
    assert q.claim("w2", ["demo"]).id == c  # b waits: its key is busy
    assert q.claim("w3", ["demo"]) is None
    assert q.finish(a, "w1", "succeeded")
    assert q.claim("w3", ["demo"]).id == b


def test_priority_then_age(db):
    q = Queue(db.sessions, 60)
    low = queue(db)
    high = queue(db, priority=5)
    assert q.claim("w", ["demo"]).id == high
    assert q.claim("w", ["demo"]).id == low


def test_lost_lease_requeues_then_gives_up(db):
    q = Queue(db.sessions, 60)
    jid = queue(db, max_attempts=2)
    assert q.claim("w1", ["demo"]).id == jid
    expire(db, jid)
    assert q.reap() == 1
    assert (job(db, jid).state, job(db, jid).attempts) == ("queued", 1)
    assert q.claim("w2", ["demo"]).id == jid
    assert not q.finish(jid, "w1", "succeeded")  # the first worker no longer owns it
    assert q.heartbeat(jid, "w1") == (False, False)
    expire(db, jid)
    q.reap()
    j = job(db, jid)
    assert j.state == "failed" and "gave up after 2 attempts" in j.error


def test_cancel_queued_job_at_once(db):
    jid = queue(db)
    with db.sessions() as s:
        j = request_cancel(s, s.get(Job, jid))
        s.commit()
        assert j.state == "cancelled"
    assert Queue(db.sessions).claim("w", ["demo"]) is None


def _slow(started: threading.Event):
    def handler(ctx, params):
        started.set()
        for _ in range(1000):
            ctx.check()
            time.sleep(0.01)
        return {}
    return handler


def test_cancel_running_job(db, settings):
    started = threading.Event()
    worker = Worker(db, settings, handlers={"slow": _slow(started)})
    jid = queue(db, kind="slow")
    assert worker.start_available() == 1
    assert started.wait(5)
    with db.sessions() as s:
        request_cancel(s, s.get(Job, jid))
        s.commit()
    worker.heartbeat_once()  # the heartbeat brings the cancellation to the job
    assert worker.join(timeout=10)
    assert job(db, jid).state == "cancelled"


def test_stopping_worker_requeues_without_using_an_attempt(db, settings):
    started = threading.Event()
    worker = Worker(db, settings, handlers={"slow": _slow(started)})
    jid = queue(db, kind="slow")
    worker.start_available()
    assert started.wait(5)
    worker.stop()
    assert worker.join(timeout=10)
    j = job(db, jid)
    assert (j.state, j.attempts, j.lease_owner) == ("queued", 0, None)


def test_retry_makes_a_new_job(db):
    jid = queue(db, concurrency_key="k", params={"x": 1})
    q = Queue(db.sessions)
    q.claim("w", ["demo"])
    q.finish(jid, "w", "failed", error="nope")
    with db.sessions() as s:
        new = retry(s, s.get(Job, jid), None)
        s.commit()
        assert (new.kind, new.params, new.concurrency_key, new.state) == ("demo", {"x": 1}, "k", "queued")
    assert f"retried as job {new.id}" in events(db, jid)


def test_idle_worker_makes_one_read_per_round(db, settings):
    worker = Worker(db, settings, handlers={kind: lambda ctx, params: {} for kind in "abcde"})
    worker.start_available()  # the first round may open the connection
    with recorded_sql(db) as seen:
        assert worker.start_available() == 0
    # One query for all five kinds, and a read: on SQLite an UPDATE would take the write lock.
    assert seen == ["SELECT"]


def test_claim_does_not_write_while_the_only_job_waits_for_its_key(db):
    q = Queue(db.sessions)
    first = queue(db, concurrency_key="k")
    assert q.claim("w", ["demo"]).id == first
    queue(db, concurrency_key="k")
    with recorded_sql(db) as seen:
        assert q.claim("w", ["demo"]) is None
    assert seen == ["SELECT"]


def test_one_pass_fills_every_kind_up_to_its_limit(db, settings):
    release = threading.Event()

    def wait(ctx, params):
        release.wait(10)
        return {}

    settings = dataclasses.replace(settings, worker_concurrency={"a": 1, "b": 2})
    worker = Worker(db, settings, handlers={"a": wait, "b": wait})
    ids = {kind: [queue(db, kind=kind) for _ in range(3)] for kind in ("a", "b")}
    try:
        assert worker.start_available() == 3
        assert worker.start_available() == 0
        running = {kind: [job(db, i).state for i in jids].count("running") for kind, jids in ids.items()}
        assert running == {"a": 1, "b": 2}
    finally:
        release.set()
        assert worker.join(timeout=10)


def test_worker_loop_looks_for_expired_leases_every_few_seconds(db, settings):
    worker = Worker(db, settings, handlers={"demo": lambda ctx, params: {}}, poll_seconds=0.01)
    worker.reap_seconds = 60
    calls = {"reap": 0, "rounds": 0}
    reap, start = worker.queue.reap, worker.start_available

    def counted_reap():
        calls["reap"] += 1
        return reap()

    def counted_start():
        calls["rounds"] += 1
        return start()

    worker.queue.reap = counted_reap
    worker.start_available = counted_start
    loop = threading.Thread(target=worker.run_forever)
    loop.start()
    time.sleep(0.3)
    worker.stop()
    loop.join(timeout=10)
    assert calls["reap"] == 1
    assert calls["rounds"] > 5


def test_a_worker_does_not_take_a_job_it_is_still_running(db, settings):
    """Its lease ran out while the database could not be reached, and it was queued again.
    The worker took it a second time: two threads did the same work at once, and the first
    never heard that the job was no longer its own."""
    go, started = threading.Event(), threading.Semaphore(0)
    at_once = []
    lock = threading.Lock()
    inside = 0

    def handler(ctx, params):
        nonlocal inside
        with lock:
            inside += 1
            at_once.append(inside)
        try:
            started.release()
            while not go.wait(0.01):
                ctx.check()
            return {"done": True}
        finally:
            with lock:
                inside -= 1

    worker = Worker(db, dataclasses.replace(settings, worker_concurrency={"slow": 2}), handlers={"slow": handler})
    jid = queue(db, kind="slow")
    other = queue(db, kind="slow")
    assert worker.start_available() == 2 and started.acquire(timeout=5) and started.acquire(timeout=5)
    with db.sessions() as s:  # the second one ends: there is room for another of the kind
        request_cancel(s, s.get(Job, other))
        s.commit()
    worker.heartbeat_once()
    deadline = time.monotonic() + 10
    while len(worker._running) > 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert list(worker._running) == [jid] and job(db, other).state == "cancelled"
    expire(db, jid)
    assert worker.queue.reap() == 1 and job(db, jid).state == "queued"
    # Its thread is still at it: not taken, though it is queued and there is room.
    assert worker.start_available() == 0 and job(db, jid).state == "queued"
    worker.heartbeat_once()  # now the thread hears of it, and stops
    assert worker.join(timeout=10)
    assert job(db, jid).state == "queued"
    go.set()
    assert worker.start_available() == 1 and worker.join(timeout=10)
    done = job(db, jid)
    assert (done.state, done.attempts, done.result) == ("succeeded", 2, {"done": True})
    assert max(at_once) == 2 and at_once.count(2) == 1  # only the two different jobs, at the start


def test_a_job_asked_to_stop_is_not_queued_again_when_its_worker_stops(db, settings):
    """Queued again and to be cancelled, it was taken by no worker: it stayed "queued" for
    ever, and nothing else with its key was started, such as the next index run of its
    location."""
    started = threading.Event()
    worker = Worker(db, settings, handlers={"slow": _slow(started)})
    jid = queue(db, kind="slow", concurrency_key="index:1")
    worker.start_available()
    assert started.wait(5)
    with db.sessions() as s:
        request_cancel(s, s.get(Job, jid))
        s.commit()
    worker.stop()  # before a heartbeat has brought the cancellation to the job
    assert worker.join(timeout=10)
    j = job(db, jid)
    assert (j.state, j.lease_owner, j.finished_at is not None) == ("cancelled", None, True)
    assert events(db, jid)[-1] == "cancelled"
    # The next one with its key runs.
    after = queue(db, kind="slow", concurrency_key="index:1")
    assert Queue(db.sessions).claim("w2", ["slow"]).id == after


def test_a_job_an_earlier_version_left_queued_and_to_be_cancelled_is_ended(db, settings):
    jid = queue(db, kind="slow", concurrency_key="index:1")
    with db.sessions() as s:
        s.execute(update(Job).where(Job.id == jid).values(cancel_requested=True))
        s.commit()
    q = Queue(db.sessions)
    assert q.claim("w", ["slow"]) is None
    assert q.reap() == 1
    j = job(db, jid)
    assert (j.state, j.finished_at is not None) == ("cancelled", True)
    assert events(db, jid)[-1] == "cancelled before it started"
    assert q.reap() == 0


def test_index_wait_does_the_job_it_queued_and_leaves_the_rest_to_the_worker(db, settings, tree, monkeypatch,
                                                                             capsys):
    """`dirhive index NAME --wait` ran every job that was queued, in its own process: the
    copy or extraction a user had left waiting was done as whoever typed the command, which
    is often root, and its files were root's."""
    from dirhive import jobs
    from dirhive.cli import main
    from dirhive.jobs import SUCCEEDED

    from conftest import add_location

    loc = add_location(db, tree, "media")
    ran = []
    jobs.register("someone.elses")(lambda ctx, params: ran.append(ctx.job_id))
    monkeypatch.setenv("DIRHIVE_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DIRHIVE_DATABASE_URL", db.url_string())
    try:
        waiting = queue(db, kind="someone.elses", priority=5)  # more urgent than the index run
        assert main(["index", "media", "--wait"]) == 0
        out = capsys.readouterr().out
        assert ": succeeded" in out and "files: 5" in out
        assert ran == [] and job(db, waiting).state == "queued"

        # A worker that has the job, or takes it first, is waited for.
        with db.sessions() as s:
            index = enqueue(s, "index", {"location_id": loc}, location_id=loc, concurrency_key=f"index:{loc}").id
            s.commit()
        q = Queue(db.sessions, 30)
        assert q.claim("the-worker", ["index"]).id == index
        timer = threading.Timer(0.3, lambda: q.finish(index, "the-worker", SUCCEEDED, result={"files": 7}))
        timer.start()
        assert main(["index", "media", "--wait"]) == 0
        timer.join()
        out = capsys.readouterr().out
        assert f"index job {index} queued" in out and f"job {index}: succeeded" in out and "files: 7" in out
        assert ran == [] and job(db, waiting).state == "queued"
    finally:
        jobs.unregister("someone.elses")


def test_maintenance_clears_what_killed_jobs_left_in_the_work_folder(db, settings, monkeypatch):
    """List files for 7-Zip and the work files of the text tools are removed when their job
    ends; a job whose process is killed leaves them in the data folder for good."""
    from dirhive import indexer, maintenance

    tmp = settings.data_dir / "tmp"
    (tmp / "archive-dead").mkdir(parents=True)
    os.symlink("/proc/self/fd/9", tmp / "archive-dead" / "x.7z")
    (tmp / "archive-dead" / ".dirhive-take").write_text("a list")
    (tmp / "each-12.json").write_text("{}")
    assert maintenance.run(db.sessions, settings)["temp_removed"] == 0  # nothing is a day old
    monkeypatch.setattr(indexer, "LEFTOVER_SECONDS", -60)  # now everything is
    with db.sessions() as s:
        job = Job(kind="archive_extract", state="running", started_at=utcnow() - timedelta(hours=2))
        s.add(job)
        s.commit()
        job_id = job.id
    # Made after the oldest job that is not over started: they may be what it works with.
    assert maintenance.run(db.sessions, settings)["temp_removed"] == 0 and len(os.listdir(tmp)) == 2
    with db.sessions() as s:
        s.get(Job, job_id).state = "failed"
        s.commit()
    assert maintenance.run(db.sessions, settings)["temp_removed"] == 2 and os.listdir(tmp) == []


def test_old_jobs_go_when_a_time_to_keep_them_is_set(db, settings, monkeypatch):
    """Jobs and their events were kept for ever, and every scheduled index run is one."""
    import pytest

    from dirhive import jobs, maintenance
    from dirhive.config import Settings

    assert settings.job_days == 0
    assert Settings.from_env({"DIRHIVE_JOB_DAYS": "30"}).job_days == 30
    with pytest.raises(ValueError):
        Settings.from_env({"DIRHIVE_JOB_DAYS": "-1"})
    now, ids = utcnow(), {}
    with db.sessions() as s:
        for name, state, days in (("new", "succeeded", 29), ("old", "succeeded", 31), ("failed", "failed", 40),
                                  ("cancelled", "cancelled", 400), ("no end", "failed", 50),
                                  ("waiting", "queued", 90), ("running", "running", 90)):
            j = enqueue(s, "demo", {})
            j.state = state
            j.created_at = j.updated_at = now - timedelta(days=days, minutes=1)
            if state not in ("queued", "running") and name != "no end":
                j.finished_at = j.updated_at
            ids[name] = j.id
        s.commit()
    kept = {ids[name] for name in ("new", "waiting", "running")}

    def left():
        with db.sessions() as s:
            return set(s.scalars(select(Job.id))), set(s.scalars(select(JobEvent.job_id)))

    assert maintenance.run(db.sessions, settings)["jobs_purged"] == 0 and left() == (set(ids.values()),) * 2
    monkeypatch.setattr(jobs, "_PURGE_ROWS", 3)  # a part at a time
    assert jobs.purge(db.sessions, 30, seconds=0) == 0  # and no longer than it is given
    assert maintenance.run(db.sessions, dataclasses.replace(settings, job_days=30))["jobs_purged"] == 4
    assert left() == (kept, kept)
    assert maintenance.run(db.sessions, dataclasses.replace(settings, job_days=30))["jobs_purged"] == 0
