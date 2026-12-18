# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
import itertools
import os
import shutil

import pytest
from sqlalchemy import select, text, update

from dirhive.indexer import Indexer
from dirhive.models import Entry, Location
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
