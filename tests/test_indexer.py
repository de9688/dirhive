# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
import dataclasses
import itertools
import os
import shutil
import threading
import time

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError

from dirhive import index_ops
from dirhive.indexer import Indexer
from dirhive.models import Entry, Location
from dirhive.storage.base import StorageError
from dirhive.storage.local import LocalStorage
from dirhive.types import utcnow

from conftest import add_location


def run(db, location_id, root, **kw):
    return Indexer(db.sessions, location_id, LocalStorage(str(root)), **kw).run()


def rows(db, location_id) -> dict[str, Entry]:
    with db.sessions() as s:
        return {e.path: e for e in s.scalars(select(Entry).where(Entry.location_id == location_id))}


def test_first_index_records_everything_with_folder_totals(db, tree):
    loc = add_location(db, tree)
    stats = run(db, loc, tree)
    assert (stats.dirs, stats.files, stats.inserted, stats.total_size) == (4, 5, 10, 650)
    r = rows(db, loc)
    assert (r[""].size, r[""].tree_files, r[""].tree_dirs) == (650, 5, 4)
    assert (r["a"].size, r["a"].tree_files, r["a"].tree_dirs) == (600, 3, 2)
    assert (r["a/b/c"].size, r["a/b/c"].tree_files) == (300, 1)
    assert r["a/b"].parent_id == r["a"].id and r[""].parent_id is None
    assert r["d/four.TXT"].ext == "txt" and r["d/four.TXT"].sort_group == 1
    assert r["d"].sort_group == 0


def test_rescan_of_unchanged_tree_writes_nothing(db, tree):
    loc = add_location(db, tree)
    run(db, loc, tree)
    before = {p: (e.id, e.indexed_at) for p, e in rows(db, loc).items()}
    stats = run(db, loc, tree)
    assert stats.writes == 0
    assert {p: (e.id, e.indexed_at) for p, e in rows(db, loc).items()} == before


def test_changes_are_applied_and_ids_kept(db, tree):
    loc = add_location(db, tree)
    run(db, loc, tree)
    before = rows(db, loc)
    (tree / "a" / "one.bin").write_bytes(b"y" * 150)
    shutil.rmtree(tree / "a" / "b")
    (tree / "d" / "new").mkdir()
    (tree / "d" / "new" / "five.bin").write_bytes(b"z" * 5)
    (tree / "top.txt").unlink()
    (tree / "top.txt").mkdir()  # a file became a folder

    stats = run(db, loc, tree)
    r = rows(db, loc)
    assert set(r) == {"", "a", "a/one.bin", "d", "d/four.TXT", "d/new", "d/new/five.bin", "top.txt"}
    assert r["a/one.bin"].size == 150 and r["a/one.bin"].id == before["a/one.bin"].id
    assert r["top.txt"].kind == "dir" and r["top.txt"].sort_group == 0
    assert r["d/new/five.bin"].parent_id == r["d/new"].id
    assert (r[""].size, r[""].tree_files, r[""].tree_dirs) == (195, 3, 4)
    assert (r["a"].size, r["a"].tree_dirs) == (150, 0)
    assert stats.deleted == 5  # a/b, a/b/two.bin, a/b/c, a/b/c/three.bin, the old top.txt


def test_links_are_recorded_but_not_followed(db, tree, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big.bin").write_bytes(b"x" * 1000)
    (tree / "link").symlink_to(outside)
    loc = add_location(db, tree)
    stats = run(db, loc, tree)
    r = rows(db, loc)
    assert r["link"].kind == "symlink" and "link/big.bin" not in r
    assert r[""].size == 650 and stats.others == 1


def test_reserved_folder_and_bad_names_are_skipped(db, tree):
    (tree / ".dirhive" / "trash").mkdir(parents=True)
    (tree / ".dirhive" / "trash" / "old.bin").write_bytes(b"1")
    with open(os.fsencode(str(tree)) + b"/bad-\xff.txt", "wb"):
        pass
    loc = add_location(db, tree)
    stats = run(db, loc, tree)
    assert not any(p.startswith(".dirhive") for p in rows(db, loc))
    assert stats.skipped_names == 1 and stats.problems


def test_stopping_midway_keeps_finished_work_and_old_totals(db, tree):
    loc = add_location(db, tree)
    run(db, loc, tree)
    (tree / "d" / "extra.bin").write_bytes(b"e" * 7)
    calls = {"n": 0}

    def check():
        calls["n"] += 1
        if calls["n"] == 3:  # root, a, then stop before a/b
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(db, loc, tree, check=check)
    assert rows(db, loc)[""].size == 650  # the root was not finished, so its total is unchanged
    run(db, loc, tree)
    r = rows(db, loc)
    assert r[""].size == 657 and "d/extra.bin" in r


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_unreadable_folder_keeps_what_we_knew(db, tree):
    loc = add_location(db, tree)
    run(db, loc, tree)
    os.chmod(tree / "a" / "b", 0)
    try:
        stats = run(db, loc, tree)
    finally:
        os.chmod(tree / "a" / "b", 0o755)
    r = rows(db, loc)
    assert stats.unreadable_dirs == 1
    assert "a/b/two.bin" in r and r[""].size == 650


# -- quick runs ------------------------------------------------------------------------


def test_quick_rescan_reuses_unchanged_folders(db, tree):
    loc = add_location(db, tree)
    run(db, loc, tree)
    before = {p: (e.id, e.size, e.tree_files, e.tree_dirs, e.indexed_at) for p, e in rows(db, loc).items()}
    stats = run(db, loc, tree, quick=True)
    assert stats.writes == 0 and stats.reused_dirs == 5  # the root, a, a/b, a/b/c and d
    assert (stats.dirs, stats.files, stats.total_size) == (4, 5, 650)
    after = {p: (e.id, e.size, e.tree_files, e.tree_dirs, e.indexed_at) for p, e in rows(db, loc).items()}
    assert after == before


def test_quick_rescan_sees_added_removed_and_renamed_entries(db, tree):
    loc = add_location(db, tree)
    run(db, loc, tree)
    (tree / "a" / "b" / "c" / "new.bin").write_bytes(b"n" * 5)  # deep: only a/b/c changes
    (tree / "d" / "four.TXT").rename(tree / "d" / "renamed.txt")
    (tree / "top.txt").unlink()
    stats = run(db, loc, tree, quick=True)
    r = rows(db, loc)
    assert {"a/b/c/new.bin", "d/renamed.txt"} <= set(r) and "top.txt" not in r and "d/four.TXT" not in r
    assert (r[""].size, r[""].tree_files) == (645, 5)
    assert (r["a"].size, r["a/b"].size, r["a/b/c"].size) == (605, 505, 305)
    assert stats.reused_dirs == 2  # a and a/b: their own entries did not change


def test_quick_rescan_misses_changes_inside_files_until_a_full_run(db, tree):
    loc = add_location(db, tree)
    run(db, loc, tree)
    with open(tree / "a" / "one.bin", "ab") as f:  # grows in place: the folder is untouched
        f.write(b"+" * 50)
    run(db, loc, tree, quick=True)
    assert rows(db, loc)["a/one.bin"].size == 100
    run(db, loc, tree)
    r = rows(db, loc)
    assert r["a/one.bin"].size == 150 and r[""].size == 700


def test_quick_run_after_an_interrupted_one_still_lists_the_changed_folder(db, tree):
    loc = add_location(db, tree)
    run(db, loc, tree)
    (tree / "a" / "b" / "late.bin").write_bytes(b"l" * 3)
    calls = {"n": 0}

    def check():
        calls["n"] += 1
        if calls["n"] == 3:  # the root and a are listed; a/b's new times were seen, not stored
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(db, loc, tree, check=check)
    run(db, loc, tree, quick=True)
    r = rows(db, loc)
    assert "a/b/late.bin" in r and r[""].size == 653


def test_quick_rescan_lists_a_folder_that_became_a_file(db, tree):
    loc = add_location(db, tree)
    run(db, loc, tree)
    shutil.rmtree(tree / "a" / "b")
    (tree / "a" / "b").write_bytes(b"f")
    run(db, loc, tree, quick=True)
    r = rows(db, loc)
    assert r["a/b"].kind == "file" and "a/b/two.bin" not in r and r[""].size == 151


# -- other writers while indexing -------------------------------------------------------


def _write_elsewhere(db, loc, root=None):
    """A write through another connection that gives up quickly, as a stuck one would. With
    ``root``, also what a request does to the index after a file operation (PostgreSQL makes
    only such writes wait for an index run)."""
    with db.sessions() as s:
        s.execute(text("PRAGMA busy_timeout = 300" if db.dialect == "sqlite" else "SET lock_timeout = 300"))
        s.execute(update(Location).where(Location.id == loc).values(last_indexed_at=utcnow()))
        if root is not None:
            index_ops.record_created(s, loc, LocalStorage(str(root)).stat("top.txt"))
        s.commit()


def test_progress_is_saved_while_indexing(db, tree, monkeypatch):
    loc = add_location(db, tree)
    clock = itertools.count(0, 10)  # every progress check finds a second has passed
    monkeypatch.setattr("dirhive.indexer.time.monotonic", lambda: next(clock))
    reports = []

    def progress(stats, path):
        _write_elsewhere(db, loc)  # the job's progress is saved like this
        reports.append(path)

    stats = run(db, loc, tree, progress=progress, commit_seconds=1e12, commit_rows=10**9)
    assert stats.inserted == 10 and len(reports) >= 5


@pytest.mark.parametrize("quick", [False, True])
@pytest.mark.parametrize("why", ["held a while", "big folder"])
def test_other_writers_are_not_blocked_while_the_disk_is_read(db, tree, monkeypatch, quick, why):
    # Before reading a folder, the write lock is let go once it has been held a while, or
    # when the folder looks big (its own size on disk); here every folder meets the test.
    if why == "held a while":
        monkeypatch.setattr("dirhive.indexer._HOLD_SECONDS", 0)
    else:
        monkeypatch.setattr("dirhive.indexer._HOLD_SECONDS", 1e9)
        monkeypatch.setattr("dirhive.indexer._BIG_FOLDER_BYTES", 1)
    loc = add_location(db, tree)
    if quick:
        run(db, loc, tree)
        (tree / "a" / "b" / "new.bin").write_bytes(b"n")

    class Writing(LocalStorage):
        def list_dir(self, path):
            _write_elsewhere(db, loc, tree)  # a sign-in or upload while a folder is read
            return super().list_dir(path)

        def stat(self, path=""):
            _write_elsewhere(db, loc, tree)
            return super().stat(path)

    Indexer(db.sessions, loc, Writing(str(tree)), commit_seconds=1e12, commit_rows=10**9,
            quick=quick).run()
    assert "a/b/new.bin" in rows(db, loc) or not quick
    # A run that changes rows early on and has folders to read after that: on PostgreSQL,
    # what it has not committed keeps the others from changing the location's rows.
    (tree / "a" / "more.bin").write_bytes(b"m")
    Indexer(db.sessions, loc, Writing(str(tree)), commit_seconds=1e12, commit_rows=10**9).run()
    assert "a/more.bin" in rows(db, loc)


def test_a_run_that_has_only_taken_the_top_row_lets_go_of_it_before_it_reads_on(db, tree, monkeypatch):
    """PostgreSQL: a folder that is the place of another disk is passed over, and what the
    index had below it is deleted. For that the run takes the location's top row, also
    when there is nothing to delete. That alone keeps requests waiting, like something
    written: it is given up before the next folder is read."""
    if db.dialect != "postgresql":
        pytest.skip("SQLite: a run that has written nothing keeps nobody waiting")
    monkeypatch.setattr("dirhive.indexer._HOLD_SECONDS", 0)
    loc = add_location(db, tree)
    real = LocalStorage.list_dir

    class Mounted(LocalStorage):
        def list_dir(self, path=""):
            if path == "d":
                _write_elsewhere(db, loc, tree)
            for info in real(self, path):
                yield dataclasses.replace(info, dev=info.dev + 1) if info.path == "a" else info

    def index():
        return Indexer(db.sessions, loc, Mounted(str(tree)), commit_seconds=1e12, commit_rows=10**9).run()

    first = index()
    # Of the new folders, "d" and the top one got their totals: what else is written of a
    # folder that was just found is not counted as a change.
    assert (first.skipped_mounts, first.inserted, first.updated) == (1, 5, 2)
    again = index()  # nothing to change: "a" is known as the place of another disk
    assert (again.skipped_mounts, again.writes) == (1, 0)


# -- a folder that is not the one that was indexed ------------------------------------------


def test_the_empty_folder_a_disk_was_mounted_on_does_not_empty_the_index(db, tree, tmp_path):
    loc = add_location(db, tree)
    run(db, loc, tree)
    before = {p: e.id for p, e in rows(db, loc).items()}
    # The disk drops out: what is left at the path is the empty folder it was mounted on.
    os.rename(tree, tmp_path / "the-disk")
    os.mkdir(tree)
    for kw in ({}, {"quick": True}):
        with pytest.raises(StorageError) as caught:
            run(db, loc, tree, **kw)
        assert caught.value.code == "another_folder"
    (tree / "lost+found").mkdir()  # not empty, but nothing that was indexed either
    with pytest.raises(StorageError):
        run(db, loc, tree)
    assert {p: e.id for p, e in rows(db, loc).items()} == before
    # The disk is back: everything is as the index has it.
    os.rmdir(tree / "lost+found")
    os.rmdir(tree)
    os.rename(tmp_path / "the-disk", tree)
    stats = run(db, loc, tree)
    assert (stats.inserted, stats.deleted) == (0, 0) and {p: e.id for p, e in rows(db, loc).items()} == before


def test_what_was_written_into_the_empty_folder_does_not_make_it_the_one_indexed(db, tmp_path):
    shm = "/dev/shm"
    if not os.path.isdir(shm) or os.stat(shm).st_dev == os.stat(tmp_path).st_dev or not os.access(shm, os.W_OK):
        pytest.skip("needs a second filesystem to write to")
    disk = tmp_path / "plain"
    (disk / "root").mkdir(parents=True)
    other = shm + f"/dirhive-test-{os.getpid()}"
    try:
        os.makedirs(other + "/root/media")
        with open(other + "/root/media/film.bin", "wb") as f:
            f.write(b"x" * 100)
        os.symlink(other, tmp_path / "where")  # "mounted": the location's folder is on the other disk
        root = tmp_path / "where" / "root"
        loc = add_location(db, root)
        run(db, loc, root)
        os.unlink(tmp_path / "where")
        os.symlink(disk, tmp_path / "where")  # gone: the same path is an empty folder on this disk
        (root / "upload.txt").write_text("written while the disk was away")
        with db.sessions() as s:  # as an upload records it
            index_ops.record_created(s, loc, LocalStorage(str(root)).stat("upload.txt"))
            s.commit()
        with pytest.raises(StorageError) as caught:
            run(db, loc, root)
        assert caught.value.code == "another_folder" and "media/film.bin" in rows(db, loc)
    finally:
        shutil.rmtree(other, ignore_errors=True)


def test_the_files_in_another_folder_are_indexed(db, tree, tmp_path):
    loc = add_location(db, tree)
    run(db, loc, tree)
    before = set(rows(db, loc))
    # Moved to a new disk, or back from a backup: another folder with what was in the old one.
    shutil.copytree(tree, tmp_path / "copy", symlinks=True)
    shutil.rmtree(tree)
    os.rename(tmp_path / "copy", tree)
    os.unlink(tree / "top.txt")
    stats = run(db, loc, tree)
    assert stats.deleted == 1 and set(rows(db, loc)) == before - {"top.txt"}


def test_an_emptied_folder_and_a_new_one_when_asked(db, tree, tmp_path):
    loc = add_location(db, tree)
    run(db, loc, tree)
    for name in os.listdir(tree):  # everything deleted from the folder itself: that is what the index says
        (shutil.rmtree if (tree / name).is_dir() else os.unlink)(tree / name)
    assert run(db, loc, tree).deleted == 9 and set(rows(db, loc)) == {""}
    (tree / "again.txt").write_text("x")
    run(db, loc, tree)
    # A new folder in its place, with nothing in it, is indexed when that is asked for.
    os.mkdir(tmp_path / "new")
    shutil.rmtree(tree)
    os.rename(tmp_path / "new", tree)
    with pytest.raises(StorageError):
        run(db, loc, tree)
    assert run(db, loc, tree, accept_empty=True).deleted == 1 and set(rows(db, loc)) == {""}


def _steps(db, loc, monkeypatch, change) -> list[int]:
    """How many rows the index had, for everyone else, before each commit of ``change``."""
    from sqlalchemy import event, func

    from dirhive import indexer

    monkeypatch.setattr(indexer, "REMOVE_ROWS", 10)
    left = []

    def count(_connection) -> None:
        with db.sessions() as other:
            left.append(other.scalar(select(func.count()).select_from(Entry).where(Entry.location_id == loc)))

    event.listen(db.engine, "commit", count)
    try:
        change()
    finally:
        event.remove(db.engine, "commit", count)
    return left


def _big_folder(root) -> None:
    for i in range(6):
        folder = root / "big" / f"f{i}" / "deep"
        folder.mkdir(parents=True)
        for j in range(8):
            (folder / f"{j}.bin").write_bytes(b"x" * 10)
    (root / "big.txt").write_bytes(b"not in it")
    (root / "big0").mkdir()  # sorts right after everything in it


def test_a_big_folder_leaves_the_index_a_part_at_a_time(db, tree, monkeypatch):
    """One DELETE for a folder of a million entries kept the database to itself for most of
    a minute: nothing else was written meanwhile, and jobs lost their leases."""
    _big_folder(tree)
    loc = add_location(db, tree)
    run(db, loc, tree)
    before = rows(db, loc)
    assert len(before) == 73 and before["big"].tree_files == 48

    def remove() -> None:
        with db.sessions() as s:
            assert index_ops.record_removed(s, loc, "big") == (480, 48, 13)
            s.commit()

    left = _steps(db, loc, monkeypatch, remove)
    assert left == [73, 63, 53, 43, 33, 23, 13]  # ten at a time, then the folder itself
    r = rows(db, loc)
    assert set(r) == {p for p in before if p != "big" and not p.startswith("big/")}
    assert (r[""].size, r[""].tree_files, r[""].tree_dirs) == (659, 6, 5)

    # A folder of few entries goes with whatever else the caller changes, or not at all.
    with db.sessions() as s:
        assert index_ops.record_removed(s, loc, "a") == (600, 3, 3)
        s.rollback()
    assert rows(db, loc).keys() == r.keys()


def test_an_index_run_drops_a_big_folder_that_is_gone_a_part_at_a_time(db, tree, monkeypatch):
    _big_folder(tree)
    loc = add_location(db, tree)
    run(db, loc, tree)
    before = rows(db, loc)
    shutil.rmtree(tree / "big")
    stats = []
    left = _steps(db, loc, monkeypatch, lambda: stats.append(run(db, loc, tree)))
    assert left[:7] == [73, 63, 53, 43, 33, 23, 13]
    assert stats[0].deleted == 61
    r = rows(db, loc)
    assert set(r) == {p for p in before if p != "big" and not p.startswith("big/")}
    assert (r[""].size, r[""].tree_files, r[""].tree_dirs) == (659, 6, 5)


def test_a_full_run_removes_the_temporary_files_that_were_left(db, tree, monkeypatch):
    """What a killed job or upload leaves in a location has a name no listing shows, so
    nobody could remove it: a full run, which goes through every folder, does."""
    from datetime import timedelta

    from dirhive import indexer
    from dirhive.models import Job, UploadSession
    from dirhive.paths import new_temp_name

    from conftest import add_user

    loc = add_location(db, tree)
    left_file, left_folder, upload = new_temp_name(), new_temp_name(), new_temp_name()
    (tree / "a" / left_file).write_bytes(b"x" * 1000)
    (tree / "a" / "b" / left_folder / "deep").mkdir(parents=True)
    (tree / "a" / "b" / left_folder / "deep" / "part.bin").write_bytes(b"y" * 500)
    (tree / "d" / upload).write_bytes(b"half an upload")
    inside = add_location(db, tree / "d", name="inside")  # another location, whose folder is in this one
    with db.sessions() as s:
        s.add(UploadSession(id="u" * 32, location_id=inside, user_id=add_user(db, "ann"), path="big.bin",
                            temp_name=upload, size=10_000))
        s.commit()
    stats = run(db, loc, tree)
    assert stats.temp_removed == 0 and (tree / "a" / left_file).exists()  # nothing is a day old
    monkeypatch.setattr(indexer, "LEFTOVER_SECONDS", -60)  # now everything is
    (tree / "a" / "new.txt").write_bytes(b"new")  # a quick run lists this folder again, and only lists it
    assert run(db, loc, tree, quick=True).temp_removed == 0 and (tree / "a" / left_file).exists()
    # What was made after the oldest job that is not over started may be that job's: one
    # that a restart interrupted waits in the queue, and goes on with what it made.
    with db.sessions() as s:
        job = Job(kind="transfer", state="queued", started_at=utcnow() - timedelta(hours=1))
        s.add(job)
        s.commit()
        job_id = job.id
    assert run(db, loc, tree).temp_removed == 0 and (tree / "a" / "b" / left_folder).exists()
    with db.sessions() as s:
        s.execute(update(Job).where(Job.id == job_id).values(state="failed"))
        s.commit()
    stats = run(db, loc, tree)
    assert stats.temp_removed == 2
    assert not (tree / "a" / left_file).exists() and not (tree / "a" / "b" / left_folder).exists()
    assert (tree / "d" / upload).read_bytes() == b"half an upload"  # an upload that can still be resumed
    assert set(rows(db, loc)) == {"", "a", "a/b", "a/b/c", "a/b/c/three.bin", "a/b/two.bin", "a/new.txt", "a/one.bin",
                                  "d", "d/four.TXT", "top.txt"}
    # Once the upload is given up, its file goes too.
    with db.sessions() as s:
        s.delete(s.get(UploadSession, "u" * 32))
        s.commit()
    assert run(db, loc, tree).temp_removed == 1 and not (tree / "d" / upload).exists()


def test_an_index_job_removes_what_was_left_before_it(db, settings, tree, monkeypatch):
    """As the worker runs it: the index job is itself a job that has started, and what is
    older than it by a day is still found left."""
    from dirhive import indexer
    from dirhive.jobs import Worker, enqueue
    from dirhive.models import Job
    from dirhive.paths import new_temp_name

    loc = add_location(db, tree)
    left = tree / "a" / new_temp_name()
    left.write_bytes(b"x" * 1000)

    def index_job():
        with db.sessions() as s:
            job_id = enqueue(s, "index", {"location_id": loc}, location_id=loc).id
            s.commit()
        Worker(db, settings).run_until_idle()
        with db.sessions() as s:
            job = s.get(Job, job_id)
            assert job.state == "succeeded", job.error
            return job.result["temp_removed"]

    assert index_job() == 0 and left.exists()
    monkeypatch.setattr(indexer, "LEFTOVER_SECONDS", -60)  # as if a day had passed ...
    assert index_job() == 0 and left.exists()  # ... but not since the job began: it may be the job's own
    monkeypatch.setattr(indexer, "_CLOCK_SLACK", -120)
    assert index_job() == 1 and not left.exists()


# -- file operations while an index run goes on ---------------------------------------------


def _while_reading(monkeypatch, tree, folder, action, *, before=False, then=None):
    """Does ``action`` once, when an index run has read ``folder`` from disk (with ``before``:
    is about to, and ``then`` once it has) and has not yet written what it found."""
    real = LocalStorage.list_dir
    done = []

    def list_dir(self, path=""):
        mine = path == folder and self.root == str(tree) and not done
        if mine and before:
            done.append(action())
        found = list(real(self, path))
        if mine and not before:
            done.append(action())
        elif mine and then:
            done.append(then())
        return iter(found)

    monkeypatch.setattr(LocalStorage, "list_dir", list_dir)
    return done


def _record(db, loc, tree, path) -> int:
    """What a request does once the file is in place."""
    with db.sessions() as s:
        entry = index_ops.record_created(s, loc, LocalStorage(str(tree)).stat(path))
        s.commit()
        return entry.id


def _consistent(db, loc) -> bool:
    """Every row's path is its folder's path and its own name."""
    r = rows(db, loc)
    by_id = {e.id: e for e in r.values()}
    return all(e.path == (f"{by_id[e.parent_id].path}/{e.name}" if by_id[e.parent_id].path else e.name)
               for e in r.values() if e.parent_id is not None)


def test_what_arrives_while_a_folder_is_read_stays_in_the_index(db, tree, monkeypatch):
    """The folder was read first and the index's rows of it after: a file that was uploaded
    in between was not among the files and was among the rows, so its row was deleted as
    that of a file that is gone. Nothing showed the file until the next run."""
    loc = add_location(db, tree)
    run(db, loc, tree)

    def upload():
        (tree / "a" / "late.bin").write_bytes(b"n" * 7)
        return _record(db, loc, tree, "a/late.bin")

    made = _while_reading(monkeypatch, tree, "a", upload)
    assert run(db, loc, tree).deleted == 0
    assert [rows(db, loc)["a/late.bin"].id] == made


def test_a_row_saved_while_a_folder_is_read_is_not_added_again(db, tree, monkeypatch):
    """An upload ends, or a folder is made, while an index run reads the folder: the run
    finds it on disk and the request has saved its row. The run failed on adding the row a
    second time, and with it everything it had not got to."""
    loc = add_location(db, tree)
    run(db, loc, tree)

    def upload():
        (tree / "a" / "new.bin").write_bytes(b"n" * 7)
        (tree / "a" / "made").mkdir()
        (tree / "a" / "made" / "in.txt").write_bytes(b"12345")
        return _record(db, loc, tree, "a/new.bin"), _record(db, loc, tree, "a/made")

    made = _while_reading(monkeypatch, tree, "a", upload, before=True)
    stats = run(db, loc, tree)
    r = rows(db, loc)
    assert [(r["a/new.bin"].id, r["a/made"].id)] == made and stats.inserted == 1
    assert r["a/made/in.txt"].parent_id == r["a/made"].id  # the folder the request made is gone into
    assert (r["a"].size, r["a"].tree_files, r["a"].tree_dirs) == (612, 5, 3)
    assert (r[""].size, r[""].tree_files, r[""].tree_dirs) == (662, 7, 5)
    again = run(db, loc, tree)  # the folder's own time is from before the upload
    assert (again.inserted, again.updated, again.deleted) == (0, 1, 0) and run(db, loc, tree).writes == 0


def test_a_row_an_index_run_saved_first_is_updated_by_the_request(db, tree, monkeypatch):
    """The other way round: the run saves the row between the request's look for it and the
    request's own insert. The upload was answered with an error of the server, after the
    file had been saved."""
    if db.dialect != "sqlite":
        pytest.skip("on PostgreSQL the request has the location's top row by then, and the run waits")
    loc = add_location(db, tree)
    run(db, loc, tree)
    (tree / "d" / "up.bin").write_bytes(b"u" * 11)
    real = index_ops.get_entry
    done = []

    def get_entry(s, location_id, path):
        found = real(s, location_id, path)
        if path == "d/up.bin" and found is None and not done:
            done.append(run(db, loc, tree))  # an index run goes through the folder now
        return found

    monkeypatch.setattr(index_ops, "get_entry", get_entry)
    by_request = _record(db, loc, tree, "d/up.bin")
    r = rows(db, loc)
    assert done and r["d/up.bin"].id == by_request
    assert (r["d"].size, r[""].size, r[""].tree_files) == (51, 661, 6)


def test_a_folder_renamed_while_it_is_indexed_is_left_to_the_next_run(db, tree, monkeypatch):
    """The rows a run added for what it had found in the folder were given the path the
    folder had when it was read, and hung on the folder's row, which had the new name by
    then. Nothing opens such a row, and no later run put it right."""
    loc = add_location(db, tree)
    run(db, loc, tree)
    (tree / "a" / "new.bin").write_bytes(b"1")

    def rename():
        os.rename(tree / "a", tree / "z")
        with db.sessions() as s:
            index_ops.record_moved(s, loc, "a", LocalStorage(str(tree)).stat("z"))
            s.commit()

    _while_reading(monkeypatch, tree, "a", rename)
    stats = run(db, loc, tree)
    r = rows(db, loc)
    assert not [p for p in r if p.split("/")[0] == "a"] and _consistent(db, loc)
    assert "z/one.bin" in r and "z/new.bin" not in r
    assert any("z" not in p and "moved or removed" in p for p in stats.problems) and stats.writes == 0
    run(db, loc, tree, quick=True)  # a quick run too: the folder's row says that it is to be listed
    r = rows(db, loc)
    assert "z/new.bin" in r and _consistent(db, loc) and (r[""].size, r[""].tree_files) == (651, 6)
    assert run(db, loc, tree).writes == 0


def test_a_folder_removed_while_it_is_indexed_does_not_fail_the_run(db, tree, monkeypatch):
    """The rows a run added hung on the folder's row, which a request had removed with the
    folder: the database refused them, and the run failed with everything it had not got to."""
    loc = add_location(db, tree)
    run(db, loc, tree)
    (tree / "a" / "new.bin").write_bytes(b"1")
    (tree / "d" / "new.bin").write_bytes(b"2")

    def remove():
        shutil.rmtree(tree / "a")
        with db.sessions() as s:
            index_ops.record_removed(s, loc, "a")
            s.commit()

    _while_reading(monkeypatch, tree, "a", remove)
    stats = run(db, loc, tree)
    r = rows(db, loc)
    assert not [p for p in r if p.split("/")[0] == "a"] and "d/new.bin" in r  # and it went on
    assert any("moved or removed" in p for p in stats.problems)
    run(db, loc, tree, quick=True)  # the totals above it counted the folder as it had been
    assert (rows(db, loc)[""].size, rows(db, loc)[""].tree_dirs) == (51, 1) and run(db, loc, tree).writes == 0


@pytest.mark.parametrize("case", ["empty", "another file", "before its rows are read"])
def test_the_rows_of_a_folder_that_made_way_for_another_stay_as_they_are(db, tree, monkeypatch, case):
    """A folder is renamed and a new one takes its name, between the reading of the index
    and of the disk (or just before both). What the index has of the folder is not in the
    folder that is read: it is where the folder is now, and its rows with it. They were
    deleted, or given what the files of the new folder have."""
    loc = add_location(db, tree)
    (tree / "p").mkdir()
    (tree / "p" / "f.bin").write_bytes(b"123")
    run(db, loc, tree)
    f = rows(db, loc)["p/f.bin"].id
    done = []

    def replace():
        os.rename(tree / "p", tree / "z")
        (tree / "p").mkdir()
        if case == "another file":
            (tree / "p" / "f.bin").write_bytes(b"another")
        with db.sessions() as s:
            index_ops.record_moved(s, loc, "p", LocalStorage(str(tree)).stat("z"))
            s.commit()
        done.append(True)

    if case == "before its rows are read":
        real = Indexer._before_reading

        def before_reading(self, frame, **kw):
            real(self, frame, **kw)
            if frame.path == "p" and not done:
                replace()

        monkeypatch.setattr(Indexer, "_before_reading", before_reading)
    else:
        _while_reading(monkeypatch, tree, "p", replace, before=True)
    run(db, loc, tree)
    r = rows(db, loc)
    assert done and (r["z/f.bin"].id, r["z/f.bin"].size) == (f, 3) and _consistent(db, loc)
    run(db, loc, tree)
    r = rows(db, loc)
    assert r["p"].kind == "dir" and (r["z/f.bin"].id, r["z/f.bin"].size) == (f, 3) and _consistent(db, loc)
    assert ("p/f.bin" in r) == (case == "another file") and run(db, loc, tree).writes == 0


def test_a_folder_that_took_the_place_of_another_keeps_what_was_just_made_in_it(db, tree, monkeypatch):
    """The same, with nothing but a folder in the one that was moved away: the index's rows
    under that folder's old path were deleted, and by then they were those of a folder that
    was made a moment ago where the old one had been."""
    loc = add_location(db, tree)
    (tree / "p" / "q").mkdir(parents=True)
    (tree / "p" / "q" / "f.bin").write_bytes(b"f")
    run(db, loc, tree)

    def replace():
        os.rename(tree / "p", tree / "z")
        (tree / "p").mkdir()
        with db.sessions() as s:
            index_ops.record_moved(s, loc, "p", LocalStorage(str(tree)).stat("z"))
            s.commit()
        _record(db, loc, tree, "p")

    def make_again():
        (tree / "p" / "q").mkdir()
        return _record(db, loc, tree, "p/q")

    done = _while_reading(monkeypatch, tree, "p", replace, before=True, then=make_again)
    stats = run(db, loc, tree)
    r = rows(db, loc)
    assert r["p/q"].id == done[1] and "z/q/f.bin" in r and _consistent(db, loc)
    assert any("moved or removed" in p for p in stats.problems)


def test_a_folder_moved_while_a_tree_under_it_is_deleted_gets_no_rows_under_its_old_path(db, tree, monkeypatch):
    """A big tree is deleted from the index a part at a time, each part committed. The folder
    it was in can be renamed between two parts: it is made sure of again after them."""
    loc = add_location(db, tree)
    run(db, loc, tree)
    shutil.rmtree(tree / "a" / "b")  # by another program
    (tree / "a" / "new.bin").write_bytes(b"1")
    real = Indexer._delete_tree

    def delete_tree(self, path, *, include_self):
        real(self, path, include_self=include_self)
        if path == "a/b":
            self._commit()  # as after each part of a big tree
            os.rename(tree / "a", tree / "z")
            with db.sessions() as s:
                index_ops.record_moved(s, loc, "a", LocalStorage(str(tree)).stat("z"))
                s.commit()

    monkeypatch.setattr(Indexer, "_delete_tree", delete_tree)
    stats = run(db, loc, tree)
    r = rows(db, loc)
    assert not [p for p in r if p.split("/")[0] == "a"] and _consistent(db, loc) and "z/b" not in r
    assert any("moved or removed" in p for p in stats.problems)
    run(db, loc, tree, quick=True)
    assert "z/new.bin" in rows(db, loc) and (rows(db, loc)[""].size, rows(db, loc)[""].tree_files) == (151, 4)


def test_a_run_that_ends_while_a_tree_is_deleted_leaves_the_folder_to_be_listed(db, tree, monkeypatch):
    """A folder's row gets the folder's new times when what is in the folder has been
    written, not before: a run that ends between the parts of a big tree it deletes there
    has not written the rest, and the next quick run must not pass the folder over."""
    loc = add_location(db, tree)
    run(db, loc, tree)
    shutil.rmtree(tree / "a" / "b")  # by another program
    (tree / "a" / "new.bin").write_bytes(b"1")
    real = Indexer._delete_tree

    def delete_tree(self, path, *, include_self):
        real(self, path, include_self=include_self)
        self._commit()  # as after each part of a big tree
        raise KeyboardInterrupt  # the worker is stopped

    monkeypatch.setattr(Indexer, "_delete_tree", delete_tree)
    with pytest.raises(KeyboardInterrupt):
        run(db, loc, tree)
    monkeypatch.setattr(Indexer, "_delete_tree", real)
    assert "a/b" not in rows(db, loc) and "a/new.bin" not in rows(db, loc)
    stats = run(db, loc, tree, quick=True)
    r = rows(db, loc)
    assert "a/new.bin" in r and (r["a"].size, r["a"].tree_files, r["a"].tree_dirs) == (101, 2, 0)
    assert (stats.inserted, stats.updated) == (1, 3)  # the folder's times and totals, and the top folder's totals


def test_rows_under_a_path_that_is_not_their_folders_are_replaced(db, tree):
    """What a run left when a folder was renamed while it was read (before runs made sure
    of the folder first): rows that hang on the folder and have a path somewhere else. They
    are replaced when the folder is listed, and the path they have is not taken by them."""
    loc = add_location(db, tree)
    run(db, loc, tree)
    (tree / "a" / "x").mkdir()
    (tree / "a" / "x" / "in.txt").write_bytes(b"12345")
    with db.sessions() as s:
        s.execute(update(Entry).where(Entry.location_id == loc, Entry.path == "a/one.bin").values(path="gone/one.bin"))
        s.execute(update(Entry).where(Entry.location_id == loc, Entry.path == "a/b").values(path="gone/b"))
        # ... and one that has the path of something that is there, under another folder.
        s.execute(update(Entry).where(Entry.location_id == loc, Entry.path == "d/four.TXT").values(path="a/x"))
        s.commit()
    assert not _consistent(db, loc)
    run(db, loc, tree)  # "a/x" is taken when "a" is listed, and free once "d" has been
    run(db, loc, tree)
    r = rows(db, loc)
    assert _consistent(db, loc) and len(r) == 12 and not [p for p in r if p.startswith("gone")]
    assert r["a/x/in.txt"].size == 5 and r["d/four.TXT"].kind == "file" and r["a/b/c/three.bin"].size == 300
    assert (r[""].size, r[""].tree_files, r[""].tree_dirs) == (655, 6, 5)
    assert run(db, loc, tree).writes == 0


def test_a_folder_a_run_found_and_did_not_get_to_is_listed_by_the_next(db, tree):
    """A new folder's row was saved with the folder's times when the run found it, before
    the folder was listed. A run that stopped there left a row that matched the folder: the
    quick runs after it took what is in the folder from the index, which had nothing."""
    loc = add_location(db, tree)
    (tree / "e").mkdir()
    first = run(db, loc, tree)
    assert (first.inserted, first.updated) == (11, 5)  # the rows, and the totals of the folders with something in them
    assert run(db, loc, tree, quick=True).writes == 0  # the empty one is known as listed, too
    for folder in ("fresh", "fresh/sub", "later", "merged"):
        (tree / "d" / folder).mkdir()
        (tree / "d" / folder / "x.bin").write_bytes(b"x" * 9)
    calls = []

    def check():
        calls.append(True)
        if len(calls) == 6:  # the root, a, a/b, a/b/c and d are listed; d/fresh is next
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(db, loc, tree, check=check)
    assert {"d/fresh", "d/later", "d/merged"} < set(rows(db, loc)) and "d/fresh/x.bin" not in rows(db, loc)
    # Renaming such a folder does not make it listed, nor does saving it again (as after a
    # copy into it).
    os.rename(tree / "d" / "later", tree / "d" / "moved")
    with db.sessions() as s:
        index_ops.record_moved(s, loc, "d/later", LocalStorage(str(tree)).stat("d/moved"))
        s.commit()
    _record(db, loc, tree, "d/merged")
    stats = run(db, loc, tree, quick=True)
    r = rows(db, loc)
    assert {"d/fresh/x.bin", "d/fresh/sub/x.bin", "d/moved/x.bin", "d/merged/x.bin"} < set(r) and stats.reused_dirs
    assert (r["d"].size, r["d"].tree_files, r["d"].tree_dirs) == (76, 5, 4)
    again = run(db, loc, tree, quick=True)
    assert again.writes == 0 and again.reused_dirs == 10


@pytest.mark.parametrize("where", ["a/b", "d"])
@pytest.mark.parametrize("request_kind", ["upload", "delete", "rename"])
def test_a_request_and_an_index_run_wait_for_each_other_in_turn(db, tree, monkeypatch, request_kind, where):
    """PostgreSQL: a run and an upload (or a file deleted or renamed) in the same location
    each took rows and then waited for a row the other had: the run had changed the totals
    of the folder the request was for ("a/b"), or came to the folder at the moment the
    request wrote its row ("d"). The database ends that by failing one of the two: the
    request, after the file was saved, or the whole run."""
    loc = add_location(db, tree)
    (tree / "a" / "b" / "four.TXT").write_bytes(b"4" * 40)
    run(db, loc, tree)
    (tree / "a" / "b" / "c" / "new.bin").write_bytes(b"n" * 5)  # the totals of c, b, a and the top change
    result = {}
    disk = LocalStorage(str(tree))

    def request():
        try:
            with db.sessions() as s:
                if request_kind == "upload":
                    index_ops.record_created(s, loc, disk.stat(f"{where}/up.bin"))
                elif request_kind == "delete":
                    index_ops.record_removed(s, loc, f"{where}/four.TXT")
                else:
                    index_ops.record_moved(s, loc, f"{where}/four.TXT", disk.stat(f"{where}/4.txt"))
                s.commit()
            result["done"] = True
        except Exception as exc:
            result["error"] = exc

    def start():
        if request_kind == "upload":
            (tree / where / "up.bin").write_bytes(b"u" * 11)
        elif request_kind == "delete":
            os.unlink(tree / where / "four.TXT")
        else:
            os.rename(tree / where / "four.TXT", tree / where / "4.txt")
        thread = threading.Thread(target=request)
        thread.start()
        time.sleep(0.4)  # the request has begun: it is done, or waits for the run
        return thread

    # Just before "d" is read: what the run has changed under "a" is not committed.
    started = _while_reading(monkeypatch, tree, "d", start, before=True)
    monkeypatch.setattr("dirhive.indexer._HOLD_SECONDS", 1e9)
    Indexer(db.sessions, loc, disk, commit_seconds=1e12, commit_rows=10**9).run()
    started[0].join(30)
    assert result == {"done": True}, result
    run(db, loc, tree)
    r = rows(db, loc)
    assert "a/b/c/new.bin" in r and _consistent(db, loc)
    assert (r[""].size, r[""].tree_files) == {"upload": (706, 8), "delete": (655, 6), "rename": (695, 7)}[request_kind]


def test_a_folder_is_not_moved_between_the_look_at_its_row_and_the_rows_added_under_it(db, tree, monkeypatch):
    """A run makes sure of a folder's row and then adds rows under it. A request that renames
    the folder at that moment waits until the run has committed them: then they are renamed
    with the rest."""
    loc = add_location(db, tree)
    run(db, loc, tree)
    (tree / "a" / "new.bin").write_bytes(b"1")
    real = Indexer._hold
    moved = {}

    def rename():
        try:
            with db.sessions() as s:
                index_ops.record_moved(s, loc, "a", LocalStorage(str(tree)).stat("z"))
                s.commit()
            moved["done"] = True
        except Exception as exc:
            moved["error"] = exc

    def hold(self, frame, *totals):
        held = real(self, frame, *totals)
        if frame.path == "a" and "thread" not in moved:
            os.rename(tree / "a", tree / "z")
            moved["thread"] = threading.Thread(target=rename)
            moved["thread"].start()
            time.sleep(0.4)  # the request is done by now, if nothing keeps it waiting
        return held

    monkeypatch.setattr(Indexer, "_hold", hold)
    run(db, loc, tree)
    moved.pop("thread").join(30)
    assert moved == {"done": True}, moved
    r = rows(db, loc)
    assert {"z/new.bin", "z/one.bin"} < set(r) and not [p for p in r if p.split("/")[0] == "a"] and _consistent(db, loc)


def _top_row_taken(db, loc) -> bool:
    with db.engine.connect() as other:
        try:
            other.execute(select(Entry.id).where(Entry.location_id == loc, Entry.path == "")
                          .with_for_update(key_share=True, nowait=True))
        except OperationalError:
            return True
        return False


def test_whoever_changes_the_rows_of_a_location_has_taken_its_top_row(db, tree, monkeypatch):
    """PostgreSQL: the rule that keeps a run and a request from waiting for each other
    (dirhive.indexer.take) holds as well where the rows are changed in several transactions
    (a big tree is deleted a part at a time), for what a run deletes under a folder that is
    on another disk now, and for the last change of a run of one folder."""
    if db.dialect != "postgresql":
        pytest.skip("SQLite lets one connection write at a time")
    loc = add_location(db, tree)
    (tree / "big").mkdir()
    for n in range(4):
        (tree / "big" / f"{n}.bin").write_bytes(b"b")
    run(db, loc, tree)
    monkeypatch.setattr("dirhive.indexer.REMOVE_ROWS", 2)
    seen = {}
    real_delete, real_adjust = Indexer._delete_tree, index_ops.adjust_ancestors
    real_update, real_list = Indexer._update, LocalStorage.list_dir

    def delete_tree(self, path, *, include_self):
        real_delete(self, path, include_self=include_self)
        seen[f"tree {path}"] = _top_row_taken(db, loc)

    def adjust(s, location_id, path, *delta):
        seen[f"totals above {path}"] = _top_row_taken(db, loc)
        real_adjust(s, location_id, path, *delta)

    def update_row(self, entry_id, values, **kw):
        real_update(self, entry_id, values, **kw)
        seen["a row"] = seen.get("a row", True) and _top_row_taken(db, loc)

    def list_dir(self, path=""):
        for info in real_list(self, path):
            yield dataclasses.replace(info, dev=info.dev + 1) if info.path == "d" else info

    monkeypatch.setattr(Indexer, "_delete_tree", delete_tree)
    monkeypatch.setattr(Indexer, "_update", update_row)
    monkeypatch.setattr(index_ops, "adjust_ancestors", adjust)

    os.utime(tree / "d", (1, 1))  # nothing but the folder's own row changes
    assert run(db, loc, tree).updated == 1 and seen == {"a row": True}

    seen.clear()
    shutil.rmtree(tree / "a" / "b")  # by another program: its rows go in two parts
    stats = Indexer(db.sessions, loc, LocalStorage(str(tree)), path="a", commit_seconds=0).run()
    assert seen == {"tree a/b": True, "totals above a": True}
    assert (stats.deleted, stats.updated) == (4, 2)  # the folder's own times and its totals, each once

    seen.clear()
    monkeypatch.setattr(LocalStorage, "list_dir", list_dir)  # "d" has become the place of another disk
    stats = run(db, loc, tree)
    assert seen == {"tree d": True, "a row": True} and stats.skipped_mounts == 1 and "d/four.TXT" not in rows(db, loc)
    monkeypatch.setattr(LocalStorage, "list_dir", real_list)

    seen.clear()
    with db.sessions() as s:  # a request removes a folder of more rows than go at once
        index_ops.record_removed(s, loc, "big")
        s.commit()
    assert seen == {"totals above big": True} and not [p for p in rows(db, loc) if p.startswith("big")]
