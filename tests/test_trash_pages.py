# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""A trash with very many items: read a page at a time, searched, emptied at once."""

import os
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from dirhive import maintenance
from dirhive.api import create_app
from dirhive.jobs import Worker
from dirhive.models import TrashItem
from dirhive.storage.local import LocalStorage
from dirhive.types import utcnow

from conftest import PASSWORD, add_user


@pytest.fixture
def client(db, settings, tmp_path):
    root = tmp_path / "box"
    (root / "lists").mkdir(parents=True)
    for i in range(25):
        (root / "lists" / f"part {i:02}.txt").write_bytes(b"x" * (i + 1))
    (root / "100%_real.txt").write_bytes(b"y" * 1000)
    (root / "中文 名单.txt").write_bytes(b"z" * 2000)
    add_user(db, "admin", admin=True)
    with TestClient(create_app(settings, db)) as c:
        r = c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        loc = c.post("/api/locations", json={"name": "box", "root": str(root)}).json()["id"]
        c.post(f"/api/locations/{loc}/index")
        Worker(db, settings).run_until_idle()
        for name in [*(f"lists/part {i:02}.txt" for i in range(25)), "100%_real.txt", "中文 名单.txt"]:
            r = c.post(f"/api/locations/{loc}/trash", json={"paths": [name]})
            assert r.json()["results"][0]["ok"], r.text
        yield c, f"/api/locations/{loc}/trash", root


def _names(page: dict) -> list[str]:
    return [i["name"] for i in page["items"]]


def test_a_page_at_a_time(client):
    c, url, _root = client
    everything = c.get(url).json()
    assert everything["next_before_id"] is None and everything["total"] == 27
    assert everything["size"] == sum(range(1, 26)) + 3000 == sum(i["size"] for i in everything["items"])
    assert _names(everything)[:3] == ["中文 名单.txt", "100%_real.txt", "part 24.txt"]  # the last deleted first
    seen, before = [], None
    for expected in (10, 10, 7):
        page = c.get(url, params={"limit": 10, **({"before_id": before} if before else {})}).json()
        assert len(page["items"]) == expected and page["total"] == 27 and page["size"] == everything["size"]
        seen += page["items"]
        before = page["next_before_id"]
    assert before is None and seen == everything["items"]
    # An item restored meanwhile does not make the next page skip or repeat one.
    page = c.get(url, params={"limit": 10}).json()
    assert c.post(f"{url}/{page['items'][-1]['id']}/restore").status_code == 200
    rest = c.get(url, params={"limit": 100, "before_id": page["next_before_id"]}).json()
    assert rest["items"] == everything["items"][10:] and rest["total"] == 26
    assert c.get(url, params={"limit": 0}).status_code == 422


@pytest.mark.parametrize(("q", "found"), [
    ("PART 1", 10 + 2), ("lists 07", 1), ("%", 1), ("_", 1), ("名单", 1), ("lists/part 2", 5 + 2), ("nothing", 0),
    ("  ", 27)])
def test_searched_by_name_and_folder(client, q, found):
    c, url, _root = client
    page = c.get(url, params={"q": q, "limit": 5}).json()
    assert page["total"] == found, _names(page)
    assert len(page["items"]) == min(5, found)
    assert (page["next_before_id"] is None) is (found <= 5)


def test_emptied_at_once_and_deleted_after(client, monkeypatch):
    c, url, root = client
    deleted = []
    real = LocalStorage.delete_discarded
    monkeypatch.setattr(LocalStorage, "delete_discarded", lambda self, *a, **k: deleted.append(1))
    assert c.delete(url).json() == {"purged": 27}
    assert deleted == [1]
    assert c.get(url).json()["total"] == 0
    left = [p.name for p in (root / ".dirhive").iterdir()]
    assert len(left) == 1 and left[0].startswith("discarded-")
    # The server stopped before it was done: the worker's housekeeping deletes the rest later.
    monkeypatch.setattr(LocalStorage, "delete_discarded", real)
    adapter = LocalStorage(str(root))
    assert adapter.delete_discarded(older=3600) == 0  # it may still be at it
    assert adapter.delete_discarded() == 1
    assert not (root / ".dirhive").exists()
    (root / "new.txt").write_text("x")
    assert c.post(url, json={"paths": ["new.txt"]}).json()["results"][0]["ok"]  # the trash works as before
    assert c.delete(url).json() == {"purged": 1}
    assert not (root / ".dirhive").exists()
    assert c.delete(url).json() == {"purged": 0}


def test_old_items_are_deleted_batch_after_batch(client, db, monkeypatch):
    root = client[2]
    monkeypatch.setattr(maintenance, "_BATCH", 5)
    with db.sessions() as s:
        s.execute(update(TrashItem).where(TrashItem.original_path.like("lists/%"))
                  .values(deleted_at=utcnow() - timedelta(days=31)))
        s.commit()
    assert maintenance.purge_old_trash(db.sessions, 0) == 0
    assert maintenance.purge_old_trash(db.sessions, 30, seconds=0) == 5  # out of time after the first
    assert maintenance.purge_old_trash(db.sessions, 30) == 20
    with db.sessions() as s:
        assert s.scalar(select(func.count(TrashItem.id))) == 2
    assert len(list((root / ".dirhive" / "trash").iterdir())) == 2


def test_the_trash_list_of_a_disk_that_is_away_is_kept(client, db, tmp_path):
    root = client[2]
    with db.sessions() as s:
        s.execute(update(TrashItem).values(deleted_at=utcnow() - timedelta(days=31)))
        count = s.scalar(select(func.count(TrashItem.id)))
        s.commit()
    assert count
    # The disk drops out: what is left at the path is the empty folder it was mounted on.
    os.rename(root, tmp_path / "the-disk")
    os.mkdir(root)
    assert maintenance.purge_old_trash(db.sessions, 30) == 0
    with db.sessions() as s:
        assert s.scalar(select(func.count(TrashItem.id))) == count
    os.rmdir(root)
    os.rename(tmp_path / "the-disk", root)
    assert maintenance.purge_old_trash(db.sessions, 30) == count
