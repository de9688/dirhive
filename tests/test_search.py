# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Searching the index, the space pages, and scheduled indexing."""

import os
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from dirhive import search
from dirhive.api import create_app
from dirhive.jobs import Queue, Worker
from dirhive.models import Grant, Job, Location
from dirhive.tasks import INDEX, queue_index, queue_scheduled_indexes
from dirhive.types import utcnow

from conftest import PASSWORD, add_user

DAY = 86400
NOW = time.time()


@pytest.fixture
def files(tmp_path):
    """A small library: names in two scripts, every type, known sizes and ages."""
    root = tmp_path / "lib"
    layout = {
        "Projects/合同-2024.pdf": (300, 10),
        "Projects/合同草稿.docx": (120, 400),
        "Projects/Invoice_March.PDF": (50, 30),
        "Projects/invoice-april.xlsx": (60, 2),
        "Projects/old/Invoice 2019.pdf": (40, 2000),
        "Photos/IMG_1001.jpg": (5000, 900),
        "Photos/IMG_1002.JPG": (4000, 800),
        "Photos/trip/IMG_2001.heic": (7000, 5),
        "Videos/talk.mp4": (90000, 1500),
        "Videos/clip.mkv": (30000, 1),
        "Music/song.flac": (8000, 700),
        "backup.tar.gz": (60000, 3000),
        "notes.md": (10, 0),
        "100% done_v1.txt": (5, 3),
        "100x done.txt": (6, 3),
        "data.bin": (2500, 4000),
    }
    for path, (size, age_days) in layout.items():
        p = root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)
        t = NOW - age_days * DAY
        os.utime(p, (t, t))
    return root


@pytest.fixture
def app(db, settings):
    return create_app(settings, db)


@pytest.fixture
def client_for(app):
    clients = []

    def make(username):
        c = TestClient(app)
        clients.append(c)
        r = c.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        assert r.status_code == 200, r.text
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        return c

    yield make
    for c in clients:
        c.close()


@pytest.fixture
def admin(db, client_for):
    add_user(db, "admin", admin=True)
    return client_for("admin")


@pytest.fixture
def loc(admin, db, settings, files):
    r = admin.post("/api/locations", json={"name": "lib", "root": str(files)})
    assert r.status_code == 201, r.text
    location_id = r.json()["id"]
    assert admin.post(f"/api/locations/{location_id}/index").status_code == 202
    Worker(db, settings).run_until_idle()
    return location_id


def names(r) -> list[str]:
    assert r.status_code == 200, r.text
    return [item["name"] for item in r.json()["items"]]


def test_every_word_must_be_in_the_name_ignoring_case(admin, loc):
    assert names(admin.get(f"/api/locations/{loc}/search", params={"q": "invoice"})) == [
        "Invoice 2019.pdf", "Invoice_March.PDF", "invoice-april.xlsx"]
    assert names(admin.get(f"/api/locations/{loc}/search", params={"q": "合同"})) == [
        "合同-2024.pdf", "合同草稿.docx"]
    assert names(admin.get(f"/api/locations/{loc}/search", params={"q": "  img  100 "})) == [
        "IMG_1001.jpg", "IMG_1002.JPG"]
    assert names(admin.get(f"/api/locations/{loc}/search", params={"q": "projects"})) == ["Projects"]
    assert names(admin.get(f"/api/locations/{loc}/search", params={"q": "nothing-like-it"})) == []


def test_percent_and_underscore_are_plain_characters(admin, loc):
    assert names(admin.get(f"/api/locations/{loc}/search", params={"q": "100%"})) == ["100% done_v1.txt"]
    assert names(admin.get(f"/api/locations/{loc}/search", params={"q": "done_"})) == ["100% done_v1.txt"]
    assert names(admin.get(f"/api/locations/{loc}/search", params={"q": "\\"})) == []


def test_filters_by_type_kind_size_age_and_folder(admin, loc):
    s = f"/api/locations/{loc}/search"
    assert names(admin.get(s, params={"type": "image"})) == ["IMG_1001.jpg", "IMG_1002.JPG", "IMG_2001.heic"]
    assert names(admin.get(s, params={"type": "video", "sort": "size", "order": "desc"})) == ["talk.mp4", "clip.mkv"]
    assert names(admin.get(s, params={"type": "archive"})) == ["backup.tar.gz"]
    assert names(admin.get(s, params={"type": "other"})) == ["data.bin"]
    assert names(admin.get(s, params={"kind": "dir"})) == ["Music", "Photos", "Projects", "Videos", "old", "trip"]
    assert names(admin.get(s, params={"min_size": 8000, "kind": "file"})) == [
        "backup.tar.gz", "clip.mkv", "song.flac", "talk.mp4"]
    assert names(admin.get(s, params={"max_size": 6, "kind": "file"})) == ["100% done_v1.txt", "100x done.txt"]
    before = (utcnow() - timedelta(days=1000)).isoformat()
    after = (utcnow() - timedelta(days=4)).isoformat()
    assert names(admin.get(s, params={"modified_before": before, "kind": "file"})) == [
        "Invoice 2019.pdf", "backup.tar.gz", "data.bin", "talk.mp4"]
    assert names(admin.get(s, params={"modified_after": after, "kind": "file"})) == [
        "100% done_v1.txt", "100x done.txt", "clip.mkv", "invoice-april.xlsx", "notes.md"]
    assert names(admin.get(s, params={"q": "invoice", "path": "Projects/old"})) == ["Invoice 2019.pdf"]
    inside = names(admin.get(s, params={"path": "Photos"}))
    assert sorted(inside) == ["IMG_1001.jpg", "IMG_1002.JPG", "IMG_2001.heic", "trip"]
    item = admin.get(s, params={"q": "talk"}).json()["items"][0]
    assert item["path"] == "Videos/talk.mp4" and item["preview"] == "video" and item["size"] == 90000


def test_sorting_and_pages(admin, loc):
    s = f"/api/locations/{loc}/search"
    for sort, order in (("name", "asc"), ("name", "desc"), ("size", "desc"), ("size", "asc"),
                        ("mtime", "desc"), ("mtime", "asc")):
        whole = names(admin.get(s, params={"kind": "file", "sort": sort, "order": order, "limit": 500}))
        assert len(whole) == 16
        paged, cursor = [], None
        while True:
            params = {"kind": "file", "sort": sort, "order": order, "limit": 3}
            if cursor:
                params["cursor"] = cursor
            r = admin.get(s, params=params)
            paged += names(r)
            cursor = r.json()["next_cursor"]
            if not cursor:
                break
        assert paged == whole, (sort, order)
    by_size = names(admin.get(s, params={"kind": "file", "sort": "size", "order": "desc", "limit": 3}))
    assert by_size == ["talk.mp4", "backup.tar.gz", "clip.mkv"]
    newest = names(admin.get(s, params={"kind": "file", "sort": "mtime", "order": "desc", "limit": 2}))
    assert newest == ["notes.md", "clip.mkv"]


def test_counts_stop_at_the_cap(admin, db, loc):
    r = admin.get(f"/api/locations/{loc}/search/count", params={"q": "invoice"})
    assert r.json() == {"count": 3, "more": False, "size": 150}
    with db.sessions() as s:
        assert search.count(s, loc, search.Filters(kind="file"), cap=5) == {"count": 5, "more": True, "size": None}
        assert search.count(s, loc, search.Filters(kind="file"), cap=16)["size"] == 207091


def test_bad_searches_are_refused(admin, loc):
    s = f"/api/locations/{loc}/search"
    assert admin.get(s, params={"q": " ".join(f"w{i}" for i in range(9))}).json()["error"]["code"] == "invalid_search"
    assert admin.get(s, params={"cursor": "nonsense"}).json()["error"]["code"] == "invalid_cursor"
    cursor = admin.get(s, params={"limit": 1}).json()["next_cursor"]
    assert admin.get(s, params={"cursor": cursor, "sort": "size"}).status_code == 400
    assert admin.get(s, params={"path": "notes.md"}).json()["error"]["code"] == "not_a_directory"
    assert admin.get(s, params={"path": "missing"}).status_code == 404
    assert admin.get(s, params={"type": "spreadsheet"}).status_code == 422
    assert admin.get(s, params={"min_size": -1}).status_code == 422


def test_search_needs_read_access(admin, db, client_for, loc):
    uid = add_user(db, "reader")
    reader = client_for("reader")
    assert reader.get(f"/api/locations/{loc}/search", params={"q": "img"}).status_code == 404
    assert reader.get(f"/api/locations/{loc}/space").status_code == 404
    with db.sessions() as s:
        s.add(Grant(user_id=uid, location_id=loc, level="read"))
        s.commit()
    assert names(reader.get(f"/api/locations/{loc}/search", params={"q": "img_1001"})) == ["IMG_1001.jpg"]
    assert reader.get(f"/api/locations/{loc}/space").status_code == 200


def test_space_overview_lists_the_biggest_first(admin, loc):
    r = admin.get(f"/api/locations/{loc}/space")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["folder"]["size"] == 207091 and body["folder"]["files"] == 16
    assert [i["name"] for i in body["items"][:3]] == ["Videos", "backup.tar.gz", "Photos"]
    assert body["more"] == {"count": 0, "size": 0}
    assert body["disk"]["total"] > 0 and 0 <= body["disk"]["free"] <= body["disk"]["total"]
    r = admin.get(f"/api/locations/{loc}/space", params={"limit": 2})
    assert r.json()["more"] == {"count": 7, "size": 207091 - 120000 - 60000}
    photos = admin.get(f"/api/locations/{loc}/space", params={"path": "Photos"}).json()
    assert [i["name"] for i in photos["items"]] == ["trip", "IMG_1001.jpg", "IMG_1002.JPG"]


def test_space_by_type_and_age(admin, loc):
    body = admin.get(f"/api/locations/{loc}/space/types").json()
    types = {t["type"]: (t["count"], t["size"]) for t in body["types"]}
    assert types == {"video": (2, 120000), "archive": (1, 60000), "image": (3, 16000),
                     "audio": (1, 8000), "other": (1, 2500), "document": (5, 570), "text": (3, 21)}
    assert body["files"] == 16 and body["size"] == 207091
    assert body["types"][0]["type"] == "video"
    exts = {e["ext"]: (e["type"], e["count"]) for e in body["extensions"]}
    assert exts["jpg"] == ("image", 2) and exts["gz"] == ("archive", 1) and exts["pdf"] == ("document", 3)
    inside = admin.get(f"/api/locations/{loc}/space/types", params={"path": "Projects"}).json()
    assert inside["files"] == 5 and inside["size"] == 570
    old = admin.get(f"/api/locations/{loc}/space/old", params={"days": 1000}).json()
    assert (old["count"], old["size"]) == (4, 90000 + 60000 + 2500 + 40)
    listed = names(admin.get(f"/api/locations/{loc}/search", params={
        "kind": "file", "modified_before": old["before"], "sort": "size", "order": "desc"}))
    assert listed == ["talk.mp4", "backup.tar.gz", "data.bin", "Invoice 2019.pdf"]
    assert admin.get(f"/api/locations/{loc}/space/old", params={"days": 0}).status_code == 422


def test_search_follows_file_operations(admin, loc):
    r = admin.post(f"/api/locations/{loc}/rename", json={"path": "notes.md", "name": "minutes.md"})
    assert r.status_code == 200, r.text
    assert names(admin.get(f"/api/locations/{loc}/search", params={"q": "minutes"})) == ["minutes.md"]
    assert names(admin.get(f"/api/locations/{loc}/search", params={"q": "notes"})) == []


@pytest.mark.parametrize("sort", [None, "name", "size", "mtime"])
def test_sqlite_is_told_which_index_to_read(db, loc, sort):
    if db.dialect != "sqlite":
        pytest.skip("index hints are for SQLite")
    with db.sessions() as s:
        assert search.index_for(s, loc, search.Filters(terms=("a",)), sort) == search.NAME_INDEX
        files = search.index_for(s, loc, search.Filters(kind="file"), sort)
        assert files == {None: search.SIZE_INDEX, "size": search.SIZE_INDEX, "name": search.NAME_INDEX,
                         "mtime": search.MTIME_INDEX}[sort]
        # A folder with a small part of the location: its own range of paths is read.
        assert search.index_for(s, loc, search.Filters(terms=("a",), path="Music"), sort) is None
        # The SQL names the index, and SQLite accepts it.
        rows, _ = search.find(s, loc, search.Filters(terms=("img",)), sort=sort or "name")
        assert len(rows) == 3


# -- scheduled indexing -----------------------------------------------------------------


def test_schedule_is_set_on_the_location(admin, loc):
    r = admin.patch(f"/api/locations/{loc}", json={"index_every_minutes": 60})
    assert r.status_code == 200 and r.json()["index_every_minutes"] == 60
    assert r.json()["last_full_indexed_at"] is not None
    assert admin.patch(f"/api/locations/{loc}", json={"index_every_minutes": 3}).status_code == 422
    assert admin.patch(f"/api/locations/{loc}", json={"index_every_minutes": 20000}).status_code == 422
    assert admin.patch(f"/api/locations/{loc}", json={"index_every_minutes": 0}).json()["index_every_minutes"] == 0
    assert admin.get("/api/locations").json()["items"][0]["index_every_minutes"] == 0


def _jobs(db, loc):
    with db.sessions() as s:
        return [(j.state, j.params.get("quick"), j.created_by) for j in
                s.scalars(select(Job).where(Job.kind == INDEX, Job.location_id == loc).order_by(Job.id))]


def test_scheduled_runs_are_quick_with_a_full_one_each_day(admin, db, settings, loc):
    queue = lambda minutes_later: queue_scheduled_indexes(  # noqa: E731
        db.sessions, settings, utcnow() + timedelta(minutes=minutes_later))
    assert queue(10_000) == []  # no schedule
    admin.patch(f"/api/locations/{loc}", json={"index_every_minutes": 60})
    assert queue(30) == []  # indexed a moment ago
    assert len(queue(61)) == 1
    assert queue(62) == []  # one is already waiting
    Worker(db, settings).run_until_idle()
    assert _jobs(db, loc)[-1] == ("succeeded", True, None)
    assert len(queue(25 * 60)) == 1  # the last full run is over a day old
    assert _jobs(db, loc)[-1] == ("queued", False, None)


def test_a_failing_location_is_not_retried_every_minute(admin, db, settings, loc, files):
    admin.patch(f"/api/locations/{loc}", json={"index_every_minutes": 30})
    with db.sessions() as s:
        s.get(Location, loc).root = str(files / "gone")
        s.commit()
    assert len(queue_scheduled_indexes(db.sessions, settings, utcnow() + timedelta(minutes=31))) == 1
    Worker(db, settings).run_until_idle()
    assert _jobs(db, loc)[-1][0] == "failed"
    assert queue_scheduled_indexes(db.sessions, settings, utcnow() + timedelta(minutes=5)) == []
    assert len(queue_scheduled_indexes(db.sessions, settings, utcnow() + timedelta(minutes=31))) == 1


def test_disabled_locations_are_not_scheduled(admin, db, settings, loc):
    admin.patch(f"/api/locations/{loc}", json={"index_every_minutes": 30, "enabled": False})
    assert queue_scheduled_indexes(db.sessions, settings, utcnow() + timedelta(days=2)) == []


def test_asking_for_a_full_run_upgrades_a_waiting_quick_one(admin, db, settings, loc):
    admin.patch(f"/api/locations/{loc}", json={"index_every_minutes": 30})
    [job_id] = queue_scheduled_indexes(db.sessions, settings, utcnow() + timedelta(minutes=31))
    r = admin.post(f"/api/locations/{loc}/index")
    assert r.status_code == 200 and r.json()["job"]["id"] == job_id
    assert r.json()["job"]["params"]["quick"] is False
    Worker(db, settings).run_until_idle()
    with db.sessions() as s:
        location = s.get(Location, loc)
        assert location.last_full_indexed_at == location.last_indexed_at


def _ask(admin, loc, **body):
    r = admin.post(f"/api/locations/{loc}/index", json=body or None)
    assert r.status_code == (200 if r.json()["existing"] else 202), r.text
    return r.json()["job"]["id"], r.json()["existing"]


def test_an_index_run_is_answered_only_with_a_job_that_does_it(admin, db, settings, loc, files, monkeypatch, capsys):
    """Whatever index job the location had was handed back for the run that was asked for.
    A run of the whole location, also the `dirhive index` of a nightly timer, was answered
    with the refresh of one folder that happened to be waiting, and never done; the refresh
    of one folder with the refresh of another."""
    from dirhive.cli import main

    photos, existing = _ask(admin, loc, path="Photos")
    assert not existing
    assert _ask(admin, loc, path="Photos") == (photos, True)
    assert _ask(admin, loc, path="Photos/trip") == (photos, True)  # it is in the folder that will be listed
    videos, existing = _ask(admin, loc, path="Videos")
    assert not existing and videos != photos
    (files / "Music" / "new.flac").write_bytes(b"made by another program")
    monkeypatch.setenv("DIRHIVE_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DIRHIVE_DATABASE_URL", db.url_string())
    assert main(["index", "lib"]) == 0
    whole = int(capsys.readouterr().out.split()[2])
    assert whole not in (photos, videos)
    assert _ask(admin, loc) == (whole, True)
    # "Index it all the same" is said of the whole location, by who indexes the whole location.
    assert _ask(admin, loc, path="Music", accept_empty=True) == (whole, True)
    with db.sessions() as s:
        waiting = s.scalars(select(Job).where(Job.state == "queued").order_by(Job.id))
        assert [(j.id, j.params.get("path"), j.params.get("accept_empty")) for j in waiting] == [
            (photos, "Photos", None), (videos, "Videos", None), (whole, None, None)]
    assert main(["index", "lib", "--accept-empty"]) == 0 and int(capsys.readouterr().out.split()[2]) == whole
    with db.sessions() as s:
        assert s.get(Job, whole).params == {"location_id": loc, "accept_empty": True}
    Worker(db, settings).run_until_idle()
    assert names(admin.get(f"/api/locations/{loc}/search", params={"q": "new.flac"})) == ["new.flac"]


def test_a_running_index_job_is_not_taken_for_one_that_is_still_to_come(admin, db, settings, loc):
    """A job that has started may be past the folder that is to be refreshed, and a quick
    run is not the full one that is asked for."""
    admin.patch(f"/api/locations/{loc}", json={"index_every_minutes": 30})
    [quick] = queue_scheduled_indexes(db.sessions, settings, utcnow() + timedelta(minutes=31))
    queue = Queue(db.sessions, 30)
    assert queue.claim("a-worker", [INDEX]).id == quick
    photos, existing = _ask(admin, loc, path="Photos")
    assert not existing and photos != quick
    assert _ask(admin, loc, quick=True) == (quick, True)  # what runs is what is asked for
    full, existing = _ask(admin, loc)
    assert not existing and full not in (quick, photos)
    assert _ask(admin, loc) == (full, True)
    queue.finish(quick, "a-worker", "succeeded")
    assert queue.claim("a-worker", [INDEX]).id == photos
    assert _ask(admin, loc) == (full, True) and _ask(admin, loc, path="Photos/trip") == (full, True)
    queue.finish(photos, "a-worker", "succeeded")
    assert queue.claim("a-worker", [INDEX]).id == full
    assert _ask(admin, loc) == (full, True)  # the run that was asked for is on its way
    with db.sessions() as s:  # not for what a job has put there since it began
        after = queue_index(s, loc, "", None).id
        s.commit()
    assert after != full


def test_folder_refreshes_do_not_put_off_the_scheduled_run(admin, db, settings, loc):
    """The schedule took any index job of the location for its last run, and waited while
    one was queued. Every copy, extraction and "Refresh" queues the refresh of a folder: a
    location that is in use was never due."""
    admin.patch(f"/api/locations/{loc}", json={"index_every_minutes": 15})
    start = utcnow()

    def ended(job_id, minutes):
        with db.sessions() as s:
            s.execute(update(Job).where(Job.id == job_id).values(finished_at=start + timedelta(minutes=minutes)))
            s.commit()

    def due(minutes):
        return queue_scheduled_indexes(db.sessions, settings, start + timedelta(minutes=minutes))

    for minutes in (10, 20):  # somebody refreshes a folder every ten minutes
        job_id, _ = _ask(admin, loc, path="Photos")
        Worker(db, settings).run_until_idle()
        ended(job_id, minutes)
    assert due(14) == []
    [first] = due(29)  # the whole location was last indexed 29 minutes ago
    Worker(db, settings).run_until_idle()
    ended(first, 29)
    _ask(admin, loc, path="Photos")  # one that is waiting does not stand in for the run either
    assert due(43) == []
    [second] = due(45)
    assert due(46) == [] and _jobs(db, loc)[-1] == ("queued", True, None) and second != first


def test_a_waiting_quick_run_does_not_stand_in_for_the_listing_of_a_folder(admin, db, settings, loc):
    """What a restore, a copy or an extraction has put into a folder comes into the index
    with a job for that folder. A quick run that was waiting was taken for that job: it
    takes a folder whose own times are unchanged from the index, which had nothing of it."""
    admin.patch(f"/api/locations/{loc}", json={"index_every_minutes": 30})
    r = admin.post(f"/api/locations/{loc}/trash", json={"paths": ["Photos"]})
    assert r.status_code == 200 and r.json()["results"][0]["ok"], r.text
    [item] = admin.get(f"/api/locations/{loc}/trash").json()["items"]
    [quick] = queue_scheduled_indexes(db.sessions, settings, utcnow() + timedelta(minutes=31))
    restored = admin.post(f"/api/locations/{loc}/trash/{item['id']}/restore").json()
    assert restored["job"]["id"] != quick and restored["job"]["params"]["path"] == "Photos"
    Worker(db, settings).run_until_idle()
    assert names(admin.get(f"/api/locations/{loc}/search", params={"q": "IMG_"})) == [
        "IMG_1001.jpg", "IMG_1002.JPG", "IMG_2001.heic"]


def test_worker_loop_queues_due_locations(admin, db, settings, loc, monkeypatch):
    admin.patch(f"/api/locations/{loc}", json={"index_every_minutes": 5})
    worker = Worker(db, settings)
    seen = []
    monkeypatch.setattr("dirhive.tasks.queue_scheduled_indexes",
                        lambda sessions, settings: seen.append(True) or [])
    worker._schedule()
    assert seen == [True]
    worker.limits.pop(INDEX)
    worker._schedule()
    assert seen == [True]  # a worker that does not run index jobs does not schedule them
