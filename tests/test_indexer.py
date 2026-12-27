# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
import itertools
import os
import shutil

import pytest
from sqlalchemy import select, text, update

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


def _write_elsewhere(db, loc):
    """A write through another connection that gives up quickly, as a stuck one would."""
    with db.sessions() as s:
        if db.dialect == "sqlite":
            s.execute(text("PRAGMA busy_timeout = 300"))
        s.execute(update(Location).where(Location.id == loc).values(last_indexed_at=utcnow()))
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
            _write_elsewhere(db, loc)  # a sign-in or upload while a folder is read
            return super().list_dir(path)

        def stat(self, path=""):
            _write_elsewhere(db, loc)
            return super().stat(path)

    Indexer(db.sessions, loc, Writing(str(tree)), commit_seconds=1e12, commit_rows=10**9,
            quick=quick).run()
    assert "a/b/new.bin" in rows(db, loc) or not quick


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
