# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Move unrecognised text files out of the way before tidying the others."""

import dataclasses

import pytest

from dirhive import textmerge
from dirhive.jobs import Worker
from dirhive.storage.base import PermissionDenied
from dirhive.storage.local import LocalStorage

import test_texttools
from test_texttools import _job

box = test_texttools.box
client = test_texttools.client

GOOD = "pear|10\napple|20\npear|10\njunk\n"
PLAIN = b"Notes\nNothing\nMore\n"
MOVE = {"each": True, "unmatched_folder": "未识别结构"}


def _inputs(box, count=1):
    folder = box / "input"
    folder.mkdir()
    (folder / "a.txt").write_text(GOOD)
    for i in range(count):
        (folder / f"note{i}.txt").write_bytes(PLAIN + str(i).encode())
    return folder


def _body(**extra):
    return {"paths": ["input"], "dest": "input", "name": "out.txt", "structure": MOVE, **extra}


@pytest.mark.parametrize("mode", ["one", "new", "replace", "lengths", "each_lengths"])
def test_move_first_then_tidy(client, db, settings, box, monkeypatch, mode):
    c, loc = client
    folder = _inputs(box, 22)
    (folder / "b.txt").write_text("orange:30\nplum:40\n")
    (folder / "not-text.txt").write_bytes(b"\0\1\2")
    (folder / "other.md").write_bytes(PLAIN)
    separate = folder / "未识别结构"
    preview = c.post(f"/api/locations/{loc}/text/detect", json={"paths": ["input"], "each": True}).json()
    assert preview["none"] == 22 and len(preview["none_names"]) == 5
    assert not separate.exists()
    checked = []

    def verify():
        assert all((separate / f"note{i}.txt").read_bytes() == PLAIN + str(i).encode() for i in range(22))
        assert not list(folder.glob("note*.txt"))
        checked.append(True)

    real = textmerge._tidy

    def tidy(*args, **kwargs):
        verify()
        return real(*args, **kwargs)

    monkeypatch.setattr(textmerge, "_tidy", tidy)
    each = mode in ("new", "replace", "each_lengths")
    body = _body(each=each, each_mode="replace" if mode == "replace" else "new", trash_sources=not each,
                 by_length=mode in ("lengths", "each_lengths"), min_length=1, max_length=20)
    job = _job(c, db, settings, loc, "merge", **body)
    assert job["state"] == "succeeded", job
    assert checked
    r = job["result"]
    assert r["moved_count"] == 22 and r["unmatched_folder"] == "input/未识别结构"
    assert r["files"] == 2 and r["lines_out"] == 4
    assert r["skipped_why"] == {"binary": 1}
    assert r["trashed"] == (2 if mode in ("one", "replace", "lengths") else 0)
    assert (folder / "not-text.txt").read_bytes() == b"\0\1\2"
    assert (folder / "other.md").read_bytes() == PLAIN
    if mode == "one":
        assert (folder / "out.txt").read_text() == "pear|10\napple|20\norange:30\nplum:40\n"
    if mode == "replace":
        assert (folder / "a.txt").read_text() == "pear|10\napple|20\n"
    if mode == "new":
        assert (folder / "a.txt").read_text() == GOOD
        assert (folder / "a (tidy).txt").read_text() == "pear|10\napple|20\n"
    assert not list((settings.data_dir / "tmp").glob("*"))


def test_move_preserves_paths_and_never_reuses_a_folder(client, db, settings, box):
    c, loc = client
    folder = _inputs(box)
    for sub in ("left", "right"):
        (folder / sub).mkdir()
        (folder / sub / "note0.txt").write_text(sub)
    existing = folder / "未识别结构"
    existing.mkdir()
    (existing / "note0.txt").write_text("safe")
    c.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    paths = ["input/a.txt", "input/left", "input/right", "input/note0.txt", "input/left/note0.txt"]
    job = _job(c, db, settings, loc, "merge", **_body(paths=paths))
    assert job["state"] == "succeeded", job
    r = job["result"]
    assert r["unmatched_folder"] == "input/未识别结构 (2)" and r["moved_count"] == 3
    assert (existing / "note0.txt").read_text() == "safe"
    target = box / r["unmatched_folder"]
    for sub in ("left", "right"):
        assert (target / sub / "note0.txt").read_text() == sub
        for path, count in ((f"input/{sub}", 0), (f"{r['unmatched_folder']}/{sub}", 1)):
            assert len(c.get(f"/api/locations/{loc}/entries", params={"path": path}).json()["items"]) == count


@pytest.mark.parametrize("parent", ["", "待分类/本周", "input/other"])
def test_unmatched_parent_only_changes_where_the_new_folder_is_created(client, db, settings, box, parent):
    c, loc = client
    source = _inputs(box)
    (source / "notes").mkdir()
    (source / "notes/note0.txt").write_bytes(PLAIN)
    existing = box / parent / "结构不一致"
    existing.mkdir(parents=True)
    (existing / "keep.bin").write_bytes(b"safe")
    spec = {**MOVE, "unmatched_folder": "结构不一致", "unmatched_parent": parent}
    job = _job(c, db, settings, loc, "merge", **_body(structure=spec))
    assert job["state"] == "succeeded", job
    target = box / parent / "结构不一致 (2)"
    assert job["result"]["unmatched_folder"] == target.relative_to(box).as_posix()
    assert job["result"]["moved_count"] == 2
    assert (target / "note0.txt").read_bytes() == PLAIN + b"0"
    assert (target / "notes/note0.txt").read_bytes() == PLAIN
    assert (existing / "keep.bin").read_bytes() == b"safe"
    assert not (source / "结构不一致").exists()
    assert (source / "out.txt").read_text() == "pear|10\napple|20\n"
    assert not (box / parent / "out.txt").exists()


def test_invalid_unmatched_parent_is_rejected_before_queueing(client, box):
    c, loc = client
    _inputs(box)
    (box / "link").symlink_to(box.parent, target_is_directory=True)
    for parent in ("../outside", "/absolute", ".dirhive/trash", "input/a.txt", "link", "missing"):
        body = _body(structure={**MOVE, "unmatched_parent": parent})
        assert c.post(f"/api/locations/{loc}/text/merge", json=body).status_code in (400, 404), parent
    body = _body(structure={"each": True, "unmatched_parent": ""})
    assert c.post(f"/api/locations/{loc}/text/merge", json=body).status_code in (400, 422)


def test_unmatched_parent_gone_after_queueing_never_falls_back(client, db, settings, box):
    c, loc = client
    source = _inputs(box)
    target = box / "elsewhere"
    target.mkdir()
    body = _body(structure={**MOVE, "unmatched_parent": "elsewhere"}, each=True, each_mode="replace")
    job_id = c.post(f"/api/locations/{loc}/text/merge", json=body).json()["id"]
    target.rmdir()
    Worker(db, settings).run_until_idle()
    job = c.get(f"/api/jobs/{job_id}").json()
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "not_found", job
    assert (source / "a.txt").read_text() == GOOD
    assert (source / "note0.txt").read_bytes() == PLAIN + b"0"
    assert not target.exists() and not (source / "未识别结构").exists()


@pytest.mark.parametrize("parent", [None, "elsewhere"])
def test_fixed_structure_moves_other_shapes_not_individual_bad_lines(client, db, settings, box, parent):
    c, loc = client
    folder = _inputs(box)
    (folder / "b.txt").write_text("one:1\ntwo:2\n")
    (folder / "c.txt").write_text("one|1|two\ntwo|2|three\n")
    spec = {"separator": "|", "columns": 2, "unmatched_folder": "other"}
    if parent is not None:
        (box / parent).mkdir()
        spec["unmatched_parent"] = parent
    job = _job(c, db, settings, loc, "merge", **_body(structure=spec))
    assert job["state"] == "succeeded", job
    assert job["result"]["moved_count"] == 3
    target = box / (parent or "input") / "other"
    assert sorted(p.name for p in target.iterdir()) == ["b.txt", "c.txt", "note0.txt"]
    assert (folder / "out.txt").read_text() == "pear|10\napple|20\n"
    assert (folder / "a.txt").read_text() == GOOD


@pytest.mark.parametrize("all_good", [False, True])
def test_no_empty_folder_and_no_move_when_nothing_matches(client, db, settings, box, all_good):
    c, loc = client
    folder = _inputs(box)
    paths = ["input/a.txt" if all_good else "input/note0.txt"]
    job = _job(c, db, settings, loc, "merge", **_body(paths=paths))
    if all_good:
        assert job["state"] == "succeeded", job
        assert not job["result"].get("moved_count")
    else:
        assert job["state"] == "failed" and job["result"]["error"]["code"] == "no_structure"
        assert not (folder / "out.txt").exists()
    assert not (folder / "未识别结构").exists() and (folder / "note0.txt").is_file()


@pytest.mark.parametrize("name", ["", "  ", ".", "..", "/abs", "../other", "a/b", ".dirhive", "x\x00y", "甲" * 90])
def test_invalid_unmatched_folder(client, name):
    c, loc = client
    body = _body(structure={**MOVE, "unmatched_folder": name})
    assert c.post(f"/api/locations/{loc}/text/merge", json=body).status_code in (400, 422)


def test_move_error_stops_before_any_output(client, db, settings, box, monkeypatch):
    c, loc = client
    folder = _inputs(box, 2)
    real = LocalStorage.rename

    def denied(self, src, dst):
        if src == "input/note1.txt":
            raise PermissionDenied(src)
        return real(self, src, dst)

    monkeypatch.setattr(LocalStorage, "rename", denied)
    job = _job(c, db, settings, loc, "merge", **_body(each=True, each_mode="replace"))
    assert job["state"] == "failed" and job["result"]["error"]["code"] == "permission_denied", job
    assert (folder / "a.txt").read_text() == GOOD
    assert (folder / "note1.txt").is_file() and not (box / ".dirhive/trash").exists()
    assert job["result"]["moved_count"] == 1 and (box / job["result"]["unmatched_folder"] / "note0.txt").is_file()


@pytest.mark.parametrize("each", [False, True])
def test_interrupted_move_uses_same_list_and_folder(client, db, settings, box, monkeypatch, each):
    c, loc = client
    folder = _inputs(box, 3)
    body = _body(each=each, paths=["input/a.txt", "input/note0.txt", "input"])
    job_id = c.post(f"/api/locations/{loc}/text/merge", json=body).json()["id"]
    worker = Worker(db, dataclasses.replace(settings, text_workers=1))
    real, requeue, moved = LocalStorage.rename, worker.queue.requeue, []

    def interrupted(self, src, dst):
        info = real(self, src, dst)
        moved.append(src)
        if len(moved) == 1:
            worker.stopping.set()
        return info

    def restart(*args):
        worker.stopping.clear()
        (folder / "later.txt").write_bytes(PLAIN)
        return requeue(*args)

    monkeypatch.setattr(LocalStorage, "rename", interrupted)
    monkeypatch.setattr(worker.queue, "requeue", restart)
    worker.run_until_idle()
    job = c.get(f"/api/jobs/{job_id}").json()
    assert job["state"] == "succeeded" and job["result"]["moved_count"] == 3, job
    assert moved == [f"input/note{i}.txt" for i in range(3)]
    assert (folder / "later.txt").exists() and len(list(folder.glob("未识别结构*"))) == 1
    assert not list((settings.data_dir / "tmp").glob("*"))


def test_move_includes_files_beyond_the_preview(client, db, settings, box):
    c, loc = client
    folder = _inputs(box, 0)
    paths = []
    for n in range(300):
        name = f"good{n}.txt"
        (folder / name).write_text(GOOD)
        paths.append("input/" + name)
    (folder / "last.txt").write_bytes(PLAIN)
    paths.extend(["input/good0.txt", "input/last.txt"])
    d = c.post(f"/api/locations/{loc}/text/detect", json={"paths": paths, "each": True}).json()
    assert d["more"] and d["checked"] == 300 and d["none"] == 0
    job = _job(c, db, settings, loc, "merge", **_body(paths=paths))
    assert job["state"] == "succeeded", job
    assert job["result"]["moved_count"] == 1 and job["result"]["files"] == 300
    assert (folder / "未识别结构/last.txt").read_bytes() == PLAIN
    assert not (folder / "last.txt").exists()


def test_other_formats_and_unreadable_files(client, db, settings, box, monkeypatch):
    c, loc = client
    folder = _inputs(box, 2)
    (folder / "different.txt").write_text("one:1\ntwo:2\n")
    real = LocalStorage.open_read

    def unreadable(self, path):
        if path == "input/note1.txt":
            raise PermissionDenied(path)
        return real(self, path)

    monkeypatch.setattr(LocalStorage, "open_read", unreadable)
    spec = {**MOVE, "separator": "|"}
    preview = c.post(f"/api/locations/{loc}/text/detect",
                     json={"paths": ["input", "input/note0.txt"], "each": True, "separator": "|"}).json()
    assert preview["checked"] == 4 and preview["none"] == 2
    job = _job(c, db, settings, loc, "merge", **_body(structure=spec))
    assert job["state"] == "succeeded", job
    assert job["result"]["skipped_why"] == {"permission_denied": 1}
    assert job["result"]["moved_count"] == 2
    assert (folder / "note1.txt").is_file()
    assert sorted(p.name for p in (folder / "未识别结构").iterdir()) == ["different.txt", "note0.txt"]


@pytest.mark.parametrize("collision", [True, False])
def test_changed_source_or_target_stops_the_move(client, db, settings, box, monkeypatch, collision):
    c, loc = client
    folder = _inputs(box)
    real = LocalStorage.mkdir

    def altered(self, path):
        info = real(self, path)
        if path == "input/未识别结构":
            if collision:
                (box / path / "note0.txt").write_bytes(b"new")
            else:
                (folder / "note0.txt").write_bytes(b"changed")
        return info

    monkeypatch.setattr(LocalStorage, "mkdir", altered)
    job = _job(c, db, settings, loc, "merge", **_body())
    assert job["state"] == "failed"
    assert job["result"]["error"]["code"] == ("already_exists" if collision else "changed")
    assert not (folder / "out.txt").exists()
    assert (folder / "note0.txt").read_bytes() == (PLAIN + b"0" if collision else b"changed")
    if collision:
        assert (folder / "未识别结构/note0.txt").read_bytes() == b"new"


@pytest.mark.parametrize("each", [False, True])
def test_separating_with_helpers(client, db, settings, box, monkeypatch, each):
    from dirhive import textparallel

    c, loc = client
    folder = _inputs(box)
    for n in range(4):
        (folder / f"x{n}.txt").write_text(f"item{n}:20\nitem{n}:30\n")
    monkeypatch.setattr(textmerge, "_PER_HELPER", 1)
    monkeypatch.setattr(textparallel, "can_run", lambda *args: True)
    job = _job(c, db, dataclasses.replace(settings, text_workers=2), loc, "merge",
               **_body(each=each, structure={**MOVE, "out": "#"}))
    assert job["state"] == "succeeded", job
    assert (job["result"]["files"], job["result"]["moved_count"]) == (5, 1)
    assert (folder / "未识别结构/note0.txt").is_file()
    if each:
        assert (folder / "a (tidy).txt").read_text().splitlines() == ["pear#10", "apple#20"]
        assert (folder / "x2 (tidy).txt").read_text().splitlines() == ["item2#20", "item2#30"]
    else:
        assert (folder / "out.txt").read_text().splitlines()[:4] == ["pear#10", "apple#20", "item0#20", "item0#30"]


@pytest.mark.parametrize("each", [False, True])
def test_format_picks_with_moves_and_helpers(client, db, settings, box, monkeypatch, each):
    from dirhive import textparallel

    c, loc = client
    folder = _inputs(box, 22)
    (box / "review").mkdir()
    for n in range(3):
        (folder / f"group{n}.txt").write_text(f"blue,summer,{n}\nred,winter,{n}\n")
    monkeypatch.setattr(textmerge, "_PER_HELPER", 1)
    monkeypatch.setattr(textparallel, "can_run", lambda *args: True)
    spec = {**MOVE, "unmatched_parent": "review", "out": "#", "picks": [
        {"separator": "|", "columns": 2, "fields": [2]},
        {"separator": ",", "columns": 3, "fields": [1, 3]},
    ]}
    job = _job(c, db, dataclasses.replace(settings, text_workers=2), loc, "merge", **_body(each=each, structure=spec))
    assert job["state"] == "succeeded", job
    assert (job["result"]["files"], job["result"]["moved_count"]) == (4, 22)
    assert job["result"]["unmatched_folder"] == "review/未识别结构"
    for i in range(22):
        assert (box / "review/未识别结构" / f"note{i}.txt").read_bytes() == PLAIN + str(i).encode()
    if each:
        assert (folder / "a (tidy).txt").read_text() == "10\n20\n"
        assert (folder / "group2 (tidy).txt").read_text() == "blue#2\nred#2\n"
    else:
        assert (folder / "out.txt").read_text() == "10\n20\nblue#0\nred#0\nblue#1\nred#1\nblue#2\nred#2\n"


def test_restart_after_first_output_keeps_progress(client, db, settings, box, monkeypatch):
    c, loc = client
    folder = _inputs(box)
    (folder / "b.txt").write_text(GOOD)
    job_id = c.post(f"/api/locations/{loc}/text/merge", json=_body(each=True)).json()["id"]
    worker = Worker(db, dataclasses.replace(settings, text_workers=1))
    place, requeue, placed = textmerge._EachFile.place, worker.queue.requeue, []

    def interrupted(self, work, stats):
        place(self, work, stats)
        placed.append(work.path)
        if len(placed) == 1:
            worker.stopping.set()

    def restart(*args):
        worker.stopping.clear()
        return requeue(*args)

    monkeypatch.setattr(textmerge._EachFile, "place", interrupted)
    monkeypatch.setattr(worker.queue, "requeue", restart)
    worker.run_until_idle()
    job = c.get(f"/api/jobs/{job_id}").json()
    assert job["state"] == "succeeded" and job["result"]["moved_count"] == 1, job
    assert placed == ["input/a.txt", "input/b.txt"]
    assert len(list(folder.glob("*tidy*"))) == 2


@pytest.mark.parametrize("each", [True, False])
def test_an_input_changed_during_the_move_stays_out_of_the_trash(client, db, settings, box, monkeypatch, each):
    c, loc = client
    folder = _inputs(box)
    (folder / "another.txt").write_text(GOOD)
    real = LocalStorage.rename
    changed = "new|30\nnew|40\nuntouched\n"

    def update(self, src, dst):
        info = real(self, src, dst)
        (folder / "a.txt").write_text(changed)
        return info

    monkeypatch.setattr(LocalStorage, "rename", update)
    body = _body(each=each, each_mode="replace", trash_sources=not each)
    job = _job(c, db, settings, loc, "merge", **body)
    assert job["state"] == "succeeded", job
    assert job["result"]["trashed"] == 1 and job["result"]["moved_count"] == 1
    assert (folder / "a.txt").read_text() == changed
    if each:
        assert job["result"]["skipped_why"] == {"changed": 1}
    else:
        assert job["result"]["trash_left"] == 1


def test_cancelling_during_moves_stops_before_tidying(client, db, settings, box, monkeypatch):
    from dirhive.jobs import JobCancelled

    c, loc = client
    folder = _inputs(box, 2)
    real = LocalStorage.rename

    def cancel(self, src, dst):
        if src == "input/note1.txt":
            raise JobCancelled()
        return real(self, src, dst)

    monkeypatch.setattr(LocalStorage, "rename", cancel)
    job = _job(c, db, settings, loc, "merge", **_body(trash_sources=True))
    assert job["state"] == "cancelled" and job["result"]["moved_count"] == 1, job
    assert (folder / "未识别结构/note0.txt").is_file() and (folder / "note1.txt").is_file()
    assert (folder / "a.txt").read_text() == GOOD and not (folder / "out.txt").exists()
    assert not list((settings.data_dir / "tmp").glob("*"))


def test_invalid_output_name_is_rejected_before_moving(client, box):
    c, loc = client
    folder = _inputs(box)
    for name in (".dirhive", "字" * 100):
        r = c.post(f"/api/locations/{loc}/text/merge", json=_body(name=name))
        assert r.status_code == 400, r.text
    assert (folder / "note0.txt").exists() and not (folder / "未识别结构").exists()


def test_resume_after_rename_before_checkpoint(client, db, settings, box, monkeypatch):
    from dirhive import textstructure
    from dirhive.jobs import JobInterrupted

    c, loc = client
    folder = _inputs(box)
    real, calls = textstructure._record_move, []

    def interrupted(*args):
        calls.append(args[3])
        if len(calls) == 1:
            raise JobInterrupted("worker stopped before updating the index")
        real(*args)

    monkeypatch.setattr(textstructure, "_record_move", interrupted)
    job = _job(c, db, settings, loc, "merge", **_body())
    assert job["state"] == "succeeded" and job["result"]["moved_count"] == 1, job
    assert calls == ["input/note0.txt", "input/note0.txt"]
    assert (folder / "未识别结构/note0.txt").read_bytes() == PLAIN + b"0"
    assert not list((settings.data_dir / "tmp").glob("*"))
