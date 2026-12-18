# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
import os
import shutil

import pytest
from sqlalchemy import select

from dirhive.indexer import Indexer
from dirhive.models import Entry
from dirhive.storage.local import LocalStorage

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
