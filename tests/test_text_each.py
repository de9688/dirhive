# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Each file tidied on its own, many at a time in helper processes: the same files, results
and trash as one after the other, and going on after a restart where it stopped."""

import dataclasses
import json
import os
import random
import stat
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from dirhive import textmerge, textparallel
from dirhive.api import create_app
from dirhive.jobs import Worker
from dirhive.models import Job, TrashItem
from dirhive.types import utcnow

from conftest import PASSWORD, add_user

WORDS = ["apple", "Apple", " apple ", "banana", "香蕉", "", "a@b.com|x|1", "x@y.org|y|2", "q|b|z", "12", "zz"]


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setattr(textmerge, "_PER_HELPER", 1)  # helpers even for a few bytes
    rng = random.Random(11)
    root = tmp_path / "box"
    for folder in ("d/one", "d/two", "d/two/three"):
        (root / folder).mkdir(parents=True)
    for i in range(60):
        folder = root / ("d", "d/one", "d/two", "d/two/three")[i % 4]
        text = "".join(rng.choice(WORDS) + str(rng.randrange(4)) * (i % 3) + "\n" for _ in range(rng.randrange(1, 300)))
        (folder / f"f{i:02}.txt").write_bytes(text.encode("gb18030" if i % 5 == 0 else "utf-8"))
    for i in range(24):  # of a structure of their own
        rows = [f"u{rng.randrange(90)}@x.com|{rng.choice(WORDS[:4])}|{i}" for _ in range(100)]
        (root / "d" / "two" / f"s{i:02}.txt").write_text("\n".join([*rows, "a note"]) + "\n")
    (root / "d" / "one" / "binary.txt").write_bytes(b"\x00\x01\x02")
    (root / "d" / "two" / "empty.txt").write_bytes(b"")
    (root / "d" / "blank.txt").write_bytes(b"\n\n  \n")
    os.chmod(root / "d" / "f00.txt", 0o600)
    return root


@pytest.fixture
def client(db, settings, box):
    app = create_app(settings, db)
    add_user(db, "admin", admin=True)
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        loc = c.post("/api/locations", json={"name": "box", "root": str(box)}).json()["id"]
        c.post(f"/api/locations/{loc}/index")
        Worker(db, settings).run_until_idle()
        yield c, loc


def _files(root) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and ".dirhive" not in p.parts}


def _start(c, loc, **body) -> int:
    r = c.post(f"/api/locations/{loc}/text/merge", json={
        "paths": ["d"], "name": "x.txt", "each": True, "each_mode": "replace", "trim": True, "drop_empty": True,
        **body})
    assert r.status_code == 202, r.text
    return r.json()["id"]


def _job(c, job: int) -> dict:
    return c.get(f"/api/jobs/{job}").json()


def _put_back(root, before: dict[str, bytes]) -> None:
    for name in _files(root).keys() - before.keys():
        (root / name).unlink()
    for name, data in before.items():
        (root / name).write_bytes(data)


def _clean(box, settings) -> None:
    """Nothing is left of the work: no staging folder, no work file, no list of files."""
    assert not [p for p in box.rglob(".*") if p.name != ".dirhive" and ".dirhive" not in p.parts]
    assert not list((settings.data_dir / "tmp").glob("*"))


@pytest.mark.parametrize("extra", [
    {}, {"each_mode": "new"}, {"each_mode": "new", "name_suffix": "-x", "dedupe": False}, {"keep": "last"},
    {"ignore_case": True, "newline": "crlf", "prefix": "<", "suffix": ">"}, {"sort": "asc"},
    {"dedupe_key": {"separator": "|", "fields": "1"}}, {"column": {"separator": "|", "fields": "1,3"}},
    {"structure": {"separator": "|", "columns": 3, "mode": "keep"}},
    {"structure": {"each": True, "separator": "|", "mode": "keep"}},
    {"filter": {"mode": "drop", "words": ["zz"]}, "min_length": 2, "case": "upper"},
], ids=str)
def test_many_at_a_time_as_one_after_the_other(client, db, settings, box, extra):
    c, loc = client
    before, results = _files(box), []
    for workers in (1, 4):
        job = _start(c, loc, **extra)
        Worker(db, dataclasses.replace(settings, text_workers=workers)).run_until_idle()
        got = _job(c, job)
        assert got["state"] == "succeeded", got
        results.append((got["result"], _files(box)))
        _clean(box, settings)
        _put_back(box, before)
    assert results[0] == results[1]
    result, files = results[0]
    assert result["files"] >= 20 and result["skipped_count"] >= 3
    assert result["outputs"] == sorted(result["outputs"]) and result["skipped"] == sorted(result["skipped"])
    if extra.get("each_mode") != "new":
        assert files.keys() == before.keys() and result["trashed"] == result["files"]


@pytest.mark.parametrize("mode", ["replace", "new"])
@pytest.mark.parametrize("workers", [1, 4])
def test_a_tidied_file_has_the_permissions_of_its_original(client, db, settings, box, mode, workers):
    """d/f00.txt can be read by its owner only. The file written in its place, or beside it,
    was one everybody on the server could read."""
    c, loc = client
    os.chmod(box / "d" / "f04.txt", 0o4640)  # set-user-ID is not passed on, as when a file is copied

    def modes() -> dict[str, int]:
        return {str(p.relative_to(box)): stat.S_IMODE(p.stat().st_mode) for p in box.rglob("*.txt")
                if ".dirhive" not in p.parts}

    before, text = modes(), (box / "d" / "f00.txt").read_bytes()
    assert before["d/f00.txt"] == 0o600
    job = _start(c, loc, each_mode=mode)
    Worker(db, dataclasses.replace(settings, text_workers=workers)).run_until_idle()
    assert _job(c, job)["state"] == "succeeded"
    after = modes()
    if mode == "replace":
        assert (box / "d" / "f00.txt").read_bytes() != text  # written anew
        assert after == {name: bits & 0o777 for name, bits in before.items()}
    else:
        tidy = {name: name.replace(".txt", " (tidy).txt") for name in before}
        assert after["d/f00 (tidy).txt"] == 0o600 and after["d/f04 (tidy).txt"] == 0o640
        assert after == before | {tidy[name]: bits & 0o777 for name, bits in before.items() if tidy[name] in after}


def test_the_index_and_the_trash_know_every_file(client, db, settings, box):
    c, loc = client
    before = _files(box)
    job = _start(c, loc)
    Worker(db, dataclasses.replace(settings, text_workers=4)).run_until_idle()
    result = _job(c, job)["result"]
    after = _files(box)
    listed = {}
    for folder in ("d", "d/one", "d/two", "d/two/three"):
        items = c.get(f"/api/locations/{loc}/entries", params={"path": folder}).json()["items"]
        listed.update({i["path"]: i["size"] for i in items if i["kind"] == "file"})
    assert listed == {name: len(data) for name, data in after.items()}
    with db.sessions() as s:
        items = s.scalars(select(TrashItem)).all()
    assert len(items) == result["trashed"] == result["files"]
    for item in items:
        original = before[item.original_path]
        assert (box / item.trash_path).read_bytes() == original and item.size == len(original)


@pytest.mark.parametrize("mode", ["replace", "new"])
@pytest.mark.parametrize("workers", [1, 4])
def test_goes_on_where_it_stopped(client, db, settings, box, monkeypatch, mode, workers):
    c, loc = client
    before = _files(box)
    whole = _start(c, loc, each_mode=mode)
    Worker(db, dataclasses.replace(settings, text_workers=1)).run_until_idle()
    wanted, files = _job(c, whole)["result"], _files(box)
    _put_back(box, before)

    job = _start(c, loc, each_mode=mode)
    worker = Worker(db, dataclasses.replace(settings, text_workers=workers))
    real, placed = textmerge._EachFile.place, []

    def place(self, work, stats):
        real(self, work, stats)
        placed.append(work.path)
        if len(placed) == 25:
            worker.stopping.set()

    monkeypatch.setattr(textmerge._EachFile, "place", place)
    requeue, stops = worker.queue.requeue, []

    def requeued(*args):  # the worker has stopped: what is left behind, before one starts again
        stops.append((len(placed), [p for p in box.rglob(".*") if p.name != ".dirhive" and ".dirhive" not in p.parts]))
        worker.stopping.clear()
        return requeue(*args)

    monkeypatch.setattr(worker.queue, "requeue", requeued)
    worker.run_until_idle()
    assert len(stops) == 1 and 25 <= stops[0][0] < 40 and not stops[0][1], stops
    done = _job(c, job)
    assert done["state"] == "succeeded", done
    assert len(placed) == len(set(placed)) == wanted["files"]  # each file once, also those written meanwhile
    assert _files(box) == files
    assert done["result"] == wanted  # what was counted before the stop is counted too
    _clean(box, settings)


class Killed(BaseException):
    pass


@pytest.mark.parametrize("workers", [1, 4])
def test_a_killed_job_tidies_no_file_twice(client, db, settings, box, monkeypatch, workers):
    """The progress saved may be a second old when the worker is killed. Going on from it used
    to tidy again the files replaced since: a prefix twice, the second column of the second."""
    c, loc = client
    before = _files(box)
    steps = {"prefix": "> ", "dedupe": False, "column": {"separator": "|", "fields": "2-"}}
    whole = _start(c, loc, **steps)
    Worker(db, dataclasses.replace(settings, text_workers=1)).run_until_idle()
    wanted, files = _job(c, whole)["result"], _files(box)
    _put_back(box, before)

    job = _start(c, loc, **steps)
    real, placed, kept = textmerge._EachFile.place, [], []
    listed = settings.data_dir / "tmp" / f"each-{job}.json"

    def place(self, work, stats):
        real(self, work, stats)
        placed.append(work.path)
        if len(placed) == 25:
            kept.append(listed.read_bytes())
            raise Killed  # nothing more is saved

    monkeypatch.setattr(textmerge._EachFile, "place", place)
    with pytest.raises(Killed):
        Worker(db, dataclasses.replace(settings, text_workers=workers)).run_until_idle()
    listed.write_bytes(kept[0])  # a killed process clears nothing away
    with db.sessions() as s:
        saved = s.get(Job, job).result or {}
        assert sum(after - first for first, after in saved.get("done") or []) < 25  # less than was done
        s.execute(update(Job).where(Job.id == job).values(lease_expires_at=utcnow() - timedelta(seconds=1)))
        s.commit()
    Worker(db, dataclasses.replace(settings, text_workers=workers)).run_until_idle()
    done = _job(c, job)
    assert done["state"] == "succeeded", done
    assert len(placed) == len(set(placed)) == wanted["files"]  # each file once
    assert _files(box) == files
    result = done["result"]
    assert (result["files"], result["trashed"], result["skipped_count"], result["skipped_why"]) == (
        wanted["files"], wanted["trashed"], wanted["skipped_count"], wanted["skipped_why"])
    _clean(box, settings)


def test_goes_on_from_the_progress_an_older_version_saved(client, db, settings, box):
    c, loc = client
    before = _files(box)
    job = _start(c, loc)
    order = sorted(before)
    with db.sessions() as s:
        s.get(Job, job).result = {"next": 20, "outputs": [[order[0], order[0], 9, 7]], "trashed": 1, "done_files": 1}
        s.commit()
    Worker(db, dataclasses.replace(settings, text_workers=4)).run_until_idle()
    done = _job(c, job)
    assert done["state"] == "succeeded", done
    after = _files(box)
    assert all(after[name] == before[name] for name in order[:20])
    assert done["result"]["outputs"][0] == [order[0], order[0], 9, 7]
    assert done["result"]["files"] == 1 + len([n for n in order[20:] if n.split("/")[-1][0] in "fs"])


def test_cancelled_leaves_every_file_whole(client, db, settings, box, monkeypatch):
    c, loc = client
    before = _files(box)
    job = _start(c, loc)
    worker = Worker(db, dataclasses.replace(settings, text_workers=4))
    real, placed = textmerge._EachFile.place, []

    def place(self, work, stats):
        real(self, work, stats)
        placed.append(work.path)
        if len(placed) == 10:
            self.ctx.cancelled.set()

    monkeypatch.setattr(textmerge._EachFile, "place", place)
    worker.run_until_idle()
    assert _job(c, job)["state"] == "cancelled"
    after = _files(box)
    assert after.keys() == before.keys()
    assert all(after[name] == before[name] for name in before if name not in placed)
    _clean(box, settings)


def test_a_file_changed_meanwhile_is_left_alone(client, db, settings, box, monkeypatch):
    c, loc = client
    job = _start(c, loc)
    real = textmerge._EachFile.place

    def place(self, work, stats):
        if work.path == "d/f04.txt":
            (box / work.path).write_text("written meanwhile\n")
        real(self, work, stats)

    monkeypatch.setattr(textmerge._EachFile, "place", place)
    Worker(db, dataclasses.replace(settings, text_workers=4)).run_until_idle()
    result = _job(c, job)["result"]
    assert ["d/f04.txt", "changed"] in result["skipped"]
    assert (box / "d/f04.txt").read_text() == "written meanwhile\n"


def _big(tmp_path, lines: int):
    from dirhive.storage.local import LocalStorage

    rows = [f"row{i * 7 % (lines // 2)}" for i in range(lines)]
    (tmp_path / "big.txt").write_text("\n".join(rows) + "\n")
    (tmp_path / "w").mkdir()
    return LocalStorage(str(tmp_path)), (tmp_path / "big.txt").stat().st_size, list(dict.fromkeys(rows))


@pytest.mark.parametrize(("memory", "bulk"), [(10**9, True), (100_000, False), (3_000_000, None)])
def test_a_big_file_in_one_helper(tmp_path, monkeypatch, memory, bulk):
    """In memory when its lines fit; through bucket files when they do not, also when that
    only shows half-way."""
    adapter, size, rows = _big(tmp_path, 60_000)
    monkeypatch.setattr(textmerge, "MEMORY_LIMIT", 1000)
    if bulk is None:  # the samples promise less than there is
        monkeypatch.setattr(textmerge, "_line_ends", lambda *a: (0.0, 1.0))
        monkeypatch.setattr(textmerge, "_LINE_MEMORY", 1000)
    calls = []
    real = textmerge._bucketed
    monkeypatch.setattr(textmerge, "_bucketed", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    fd = os.open(tmp_path / "out", os.O_RDWR | os.O_CREAT)
    try:
        stats = textmerge._tidy_one(textparallel._Alone(memory), adapter, "big.txt", size, {"dedupe": True},
                                    textmerge.Stats(), textmerge._FdOut(fd), str(tmp_path / "w" / "x"), lambda n: None)
    finally:
        os.close(fd)
    assert (tmp_path / "out").read_text().splitlines() == rows
    assert (stats.lines_in, stats.lines_out, stats.duplicates) == (60_000, 30_000, 30_000)
    assert bool(calls) is not bool(bulk)


def test_room_asked_for_work_files(tmp_path):
    from dirhive.storage.local import LocalStorage

    adapter = LocalStorage(str(tmp_path))
    asked = {}
    for name, line, encoding in (("short", "123456789012\n", "utf-8"), ("long", "x" * 45 + "\n", "utf-8"),
                                 ("gb", "汉" * 22 + "\n", "gb18030")):
        (tmp_path / name).write_bytes((line * 20_000).encode(encoding))
        files = [(name, (tmp_path / name).stat().st_size)] * 3
        total = sum(s for _, s in files)
        asked[name] = [textmerge.tmp_needed(adapter, files, {"dedupe": d, "sort": s}) / total
                       for d, s in ((True, "none"), (True, "asc"), (False, "none"))]
    # What was measured at most, for lines of 12 and 45 characters: 2.69 and 1.68 times the
    # input without sorting, 3.38 and 2.39 with it.
    assert 2.69 < asked["short"][0] < 4.1 and 3.38 < asked["short"][1] < 5.2
    assert 1.68 < asked["long"][0] < 2.1 and 2.39 < asked["long"][1] < 3.2
    assert asked["gb"][0] > asked["long"][0] + 0.5  # three bytes a character once in UTF-8
    assert asked["long"][2] == 1.0


def test_lines_set_aside_come_back(tmp_path):
    for lines in ([], [""], ["", ""], ["a", "用户", ""], ["a\nb", "c"], ["\udc80", "x"]):
        textparallel._save_lines(str(tmp_path / "l"), lines)
        assert textparallel._saved_lines(str(tmp_path / "l")) == lines
        assert not (tmp_path / "l").exists()


def test_the_list_of_files_is_kept_until_the_end(client, db, settings, box, monkeypatch):
    c, loc = client
    job = _start(c, loc, each_mode="new")
    seen = []
    real = textmerge._EachFile.place

    def place(self, work, stats):
        seen.append(json.loads((settings.data_dir / "tmp" / f"each-{job}.json").read_text())["files"])
        real(self, work, stats)

    monkeypatch.setattr(textmerge._EachFile, "place", place)
    Worker(db, dataclasses.replace(settings, text_workers=4)).run_until_idle()
    assert seen and all(len(files) == 87 for files in seen)
    _clean(box, settings)
