# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Batch rename, editing text files, favourites and recently opened files."""

import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from dirhive.api import create_app
from dirhive.jobs import Worker
from dirhive.models import Entry, Favorite, RecentItem, Share
from dirhive.textedit import NotEditable, decode_for_edit, encode_for_save

from conftest import PASSWORD, add_user
from test_files import snapshot, totals_match_a_full_reindex


@pytest.fixture
def setup(db, settings, tree):
    app = create_app(settings, db)
    add_user(db, "admin", admin=True)
    clients = []

    def login(username):
        c = TestClient(app)
        clients.append(c)
        r = c.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        return c

    admin = login("admin")
    loc = admin.post("/api/locations", json={"name": "media", "root": str(tree)}).json()["id"]
    admin.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    yield admin, loc, login
    for c in clients:
        c.close()


def _names(tree, folder=""):
    return sorted(p.name for p in (tree / folder).iterdir() if not p.name.startswith(".dirhive"))


# -- batch rename -------------------------------------------------------------------------


def test_batch_rename(db, setup, tree):
    admin, loc, _ = setup
    url = f"/api/locations/{loc}/rename-batch"
    for name in ("1.jpg", "2.jpg", "3.jpg"):
        (tree / "d" / name).write_bytes(name.encode())
    admin.post(f"/api/locations/{loc}/index", json={"path": "d"})
    Worker(db, setup[0].app.state.settings).run_until_idle()

    # Passed along (1 -> 2 -> 3 -> 4) and the folder of another item, all at once.
    r = admin.post(url, json={"items": [
        {"path": "d/1.jpg", "name": "2.jpg"}, {"path": "d/2.jpg", "name": "3.jpg"},
        {"path": "d/3.jpg", "name": "4.jpg"}, {"path": "d/four.TXT", "name": "four.TXT"}]})
    assert r.status_code == 200
    out = r.json()["results"]
    assert [x["ok"] for x in out] == [True] * 4 and out[3]["unchanged"]
    assert [x["to"] for x in out[:3]] == ["d/2.jpg", "d/3.jpg", "d/4.jpg"]
    assert {n: (tree / "d" / n).read_bytes() for n in ("2.jpg", "3.jpg", "4.jpg")} == {
        "2.jpg": b"1.jpg", "3.jpg": b"2.jpg", "4.jpg": b"3.jpg"}
    assert _names(tree, "d") == ["2.jpg", "3.jpg", "4.jpg", "four.TXT"]
    totals_match_a_full_reindex(db, loc, tree)

    # A swap.
    r = admin.post(url, json={"items": [{"path": "d/2.jpg", "name": "4.jpg"}, {"path": "d/4.jpg", "name": "2.jpg"}]})
    assert all(x["ok"] for x in r.json()["results"])
    assert (tree / "d" / "2.jpg").read_bytes() == b"3.jpg" and (tree / "d" / "4.jpg").read_bytes() == b"1.jpg"
    totals_match_a_full_reindex(db, loc, tree)

    # Taken names, two items wanting one name, a bad name; the item whose new name is the old
    # name of one that cannot move fails too. The others still go through.
    r = admin.post(url, json={"items": [
        {"path": "d/2.jpg", "name": "four.TXT"},   # taken by a file that is not being renamed
        {"path": "d/3.jpg", "name": "x.jpg"},
        {"path": "d/4.jpg", "name": "x.jpg"},      # the same name as the one before
        {"path": "a/one.bin", "name": "y"},        # another folder: refused as a whole
    ]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "mixed_folders"
    r = admin.post(url, json={"items": [
        {"path": "d/2.jpg", "name": "four.TXT"},
        {"path": "d/3.jpg", "name": "x.jpg"},
        {"path": "d/4.jpg", "name": "x.jpg"},
        {"path": "d/four.TXT", "name": "bad/name"},
        {"path": "d/nope.jpg", "name": "gone.jpg"},
    ]})
    codes = [x["ok"] or x["error"]["code"] for x in r.json()["results"]]
    assert codes == ["already_exists", "duplicate_name", "duplicate_name", "invalid_name", "not_found"]
    assert _names(tree, "d") == ["2.jpg", "3.jpg", "4.jpg", "four.TXT"]

    r = admin.post(url, json={"items": [{"path": "d/2.jpg", "name": ".dirhive-" + "0" * 32 + ".part"}]})
    assert r.json()["results"][0]["error"]["code"] == "invalid_path"
    assert admin.post(url, json={"items": [{"path": "", "name": "x"}]}).status_code == 422
    assert admin.post(url, json={"items": [{"path": ".", "name": "x"}]}).status_code == 400


def test_batch_rename_keeps_shares_and_favourites_and_needs_write(db, setup, tree):
    admin, loc, login = setup
    url = f"/api/locations/{loc}/rename-batch"
    share = admin.post(f"/api/locations/{loc}/shares", json={"path": "a/b/c/three.bin"})
    assert share.status_code == 201
    fav = admin.post("/api/favorites", json={"location_id": loc, "path": "a/b/c"}).json()
    r = admin.post(url, json={"items": [{"path": "a/b", "name": "renamed"}, {"path": "a/one.bin", "name": "b"}]})
    assert all(x["ok"] for x in r.json()["results"])
    with db.sessions() as s:
        assert s.scalar(select(Share.path)) == "a/renamed/c/three.bin"
        assert s.get(Favorite, fav["id"]).path == "a/renamed/c"
        assert s.scalar(select(Entry.path).where(Entry.path.like("%renaming%"))) is None
    totals_match_a_full_reindex(db, loc, tree)

    uid = add_user(db, "viewer")
    admin.put(f"/api/users/{uid}/grants/{loc}", json={"level": "read"})
    viewer = login("viewer")
    assert viewer.post(url, json={"items": [{"path": "top.txt", "name": "x"}]}).status_code == 403


# -- editing text -------------------------------------------------------------------------


@pytest.mark.parametrize("raw, encoding, bom, newline, mixed", [
    (b"hello\nworld\n", "utf-8", False, "lf", False),
    (b"a\r\nb\r\n", "utf-8", False, "crlf", False),
    (b"a\rb\r", "utf-8", False, "cr", False),
    (b"a\r\nb\nc\r\n", "utf-8", False, "crlf", True),
    ("\ufeff中文\n".encode(), "utf-8", True, "lf", False),
    ("中文\r\n".encode("gb18030"), "gb18030", False, "crlf", False),
    (b"\xff\xfe" + "a\r\nb".encode("utf-16-le"), "utf-16-le", True, "crlf", False),
    (b"\xfe\xff" + "x".encode("utf-16-be"), "utf-16-be", True, "lf", False),
    (b"", "utf-8", False, "lf", False),
])
def test_text_goes_back_exactly_as_it_was(raw, encoding, bom, newline, mixed):
    doc = decode_for_edit(raw)
    assert (doc.encoding, doc.bom, doc.newline, doc.mixed_newlines) == (encoding, bom, newline, mixed)
    assert "\r" not in doc.text
    if not mixed:
        assert encode_for_save(doc.text, doc.encoding, doc.bom, doc.newline) == raw


@pytest.mark.parametrize("raw, code", [
    (b"\x00\x01\x02text", "binary_file"),
    (b"\xff\xfe\x00", "unknown_encoding"),  # a UTF-16 mark and half a character
    (bytes(range(128, 256)), "unknown_encoding"),
])
def test_what_cannot_be_edited(raw, code):
    with pytest.raises(NotEditable) as caught:
        decode_for_edit(raw)
    assert caught.value.code == code


def test_edit_a_file(db, setup, tree):
    admin, loc, login = setup
    url = f"/api/locations/{loc}/edit"
    (tree / "d" / "notes.txt").write_bytes("第一行\r\nsecond\r\n".encode("gb18030"))
    os.chmod(tree / "d" / "notes.txt", 0o640)
    opened = admin.get(url, params={"path": "d/notes.txt"}).json()
    assert opened["text"] == "第一行\nsecond\n" and opened["encoding"] == "gb18030" and opened["newline"] == "crlf"
    assert opened["writable"] is True

    edit = {"path": "d/notes.txt", "text": opened["text"] + "third\n", "version": opened["version"],
            "encoding": opened["encoding"], "bom": opened["bom"], "newline": opened["newline"], "keep_previous": True}
    saved = admin.put(url, json=edit)
    assert saved.status_code == 200, saved.text
    assert (tree / "d" / "notes.txt").read_bytes() == "第一行\r\nsecond\r\nthird\r\n".encode("gb18030")
    assert os.stat(tree / "d" / "notes.txt").st_mode & 0o777 == 0o640  # permissions are kept
    trash = admin.get(f"/api/locations/{loc}/trash").json()["items"]
    assert [(t["id"], t["original_path"]) for t in trash] == [(saved.json()["trash_id"], "d/notes.txt")]

    # Saving again from the old version is refused: the file changed since.
    again = admin.put(url, json={**edit, "text": "lost?", "keep_previous": False})
    assert again.status_code == 409 and again.json()["error"]["code"] == "changed"
    current = again.json()["error"]["details"]["version"]
    assert current == saved.json()["version"]
    forced = admin.put(url, json={**edit, "text": "forced", "version": current, "keep_previous": False})
    assert forced.status_code == 200 and forced.json()["trash_id"] is None
    assert (tree / "d" / "notes.txt").read_bytes() == b"forced"
    assert len(admin.get(f"/api/locations/{loc}/trash").json()["items"]) == 1

    # Something else changes the file: refused again.
    (tree / "d" / "notes.txt").write_bytes(b"changed outside")
    late = admin.put(url, json={**edit, "version": forced.json()["version"]})
    assert late.json()["error"]["code"] == "changed"
    admin.post(f"/api/locations/{loc}/index", json={"path": "d"})  # let the index see that change
    Worker(db, admin.app.state.settings).run_until_idle()

    # A new file; a name that is taken; characters the encoding cannot hold.
    new = admin.put(url, json={"path": "d/new.md", "text": "# Title\n", "version": None})
    assert new.status_code == 200 and (tree / "d" / "new.md").read_bytes() == b"# Title\n"
    taken = admin.put(url, json={"path": "d/new.md", "text": "", "version": None})
    assert taken.json()["error"]["code"] == "already_exists"
    bad = admin.put(url, content=rb'{"path": "d/x.txt", "text": "\ud800", "version": null}',
                    headers={"Content-Type": "application/json"})  # a lone surrogate, as JSON allows
    assert bad.status_code in (400, 422) and not (tree / "d" / "x.txt").exists()  # refused, nothing written
    with db.sessions() as s:
        entry = s.scalar(select(Entry).where(Entry.location_id == loc, Entry.path == "d/new.md"))
        assert entry is not None and entry.size == 8
        assert s.scalar(select(RecentItem.path).where(RecentItem.path == "d/new.md")) == "d/new.md"
    totals_match_a_full_reindex(db, loc, tree)

    # Files that cannot be edited.
    (tree / "big.txt").write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    (tree / "bin.dat").write_bytes(b"\x00\x01")
    assert admin.get(url, params={"path": "big.txt"}).json()["error"]["code"] == "too_large"
    assert admin.get(url, params={"path": "bin.dat"}).json()["error"]["code"] == "binary_file"
    assert admin.get(url, params={"path": "a"}).json()["error"]["code"] == "is_a_directory"

    # Read access opens it (marked not writable) but cannot save.
    uid = add_user(db, "viewer")
    admin.put(f"/api/users/{uid}/grants/{loc}", json={"level": "read"})
    viewer = login("viewer")
    assert viewer.get(url, params={"path": "d/new.md"}).json()["writable"] is False
    assert viewer.put(url, json={"path": "d/new.md", "text": "x", "version": new.json()["version"]}).status_code == 403


# -- favourites and recent files ------------------------------------------------------------


def test_favourites(db, setup, tree):
    admin, loc, login = setup
    first = admin.post("/api/favorites", json={"location_id": loc, "path": "a/b"})
    assert first.status_code == 201 and first.json()["kind"] == "dir" and first.json()["exists"]
    assert admin.post("/api/favorites", json={"location_id": loc, "path": "a/b"}).status_code == 200  # already there
    admin.post("/api/favorites", json={"location_id": loc, "path": "top.txt"})
    assert admin.post("/api/favorites", json={"location_id": loc, "path": "nope"}).status_code == 404
    assert admin.post("/api/favorites", json={"location_id": loc, "path": "."}).status_code == 400
    items = admin.get("/api/favorites").json()["items"]
    assert [(i["path"], i["kind"], i["location_name"]) for i in items] == [("a/b", "dir", "media"),
                                                                         ("top.txt", "file", "media")]
    assert items[1]["size"] == 10 and items[1]["preview"] == "text"

    # They follow renames and moves, and stay (shown as missing) when the item goes to the trash.
    admin.post(f"/api/locations/{loc}/rename", json={"path": "a", "name": "A"})
    admin.post(f"/api/locations/{loc}/trash", json={"paths": ["top.txt"]})
    items = admin.get("/api/favorites").json()["items"]
    assert [(i["path"], i["exists"]) for i in items] == [("A/b", True), ("top.txt", False)]

    # Each user sees only their own, and only in locations they can open.
    uid = add_user(db, "viewer")
    viewer = login("viewer")
    assert viewer.post("/api/favorites", json={"location_id": loc, "path": "A/b"}).status_code == 404
    admin.put(f"/api/users/{uid}/grants/{loc}", json={"level": "read"})
    mine = viewer.post("/api/favorites", json={"location_id": loc, "path": "d"}).json()
    assert [i["path"] for i in viewer.get("/api/favorites").json()["items"]] == ["d"]
    assert viewer.delete(f"/api/favorites/{items[0]['id']}").status_code == 404
    admin.put(f"/api/users/{uid}/grants/{loc}", json={"level": None})
    assert viewer.get("/api/favorites").json()["items"] == []
    assert admin.delete(f"/api/favorites/{items[1]['id']}").status_code == 204
    with db.sessions() as s:
        assert s.get(Favorite, mine["id"]) is not None  # kept, in case the access comes back


def test_recent_files(db, setup, tree):
    admin, loc, login = setup
    for path in ("top.txt", "a/one.bin", "top.txt", "d/four.TXT"):
        assert admin.post("/api/recent", json={"location_id": loc, "path": path}).status_code == 204
    assert [i["path"] for i in admin.get("/api/recent").json()["items"]] == ["d/four.TXT", "top.txt", "a/one.bin"]
    assert admin.post("/api/recent", json={"location_id": loc, "path": "nope"}).status_code == 404

    # Gone files are left out; moved ones follow.
    admin.post(f"/api/locations/{loc}/trash", json={"paths": ["a/one.bin"]})
    admin.post(f"/api/locations/{loc}/rename", json={"path": "d", "name": "D"})
    items = admin.get("/api/recent").json()["items"]
    assert [i["path"] for i in items] == ["D/four.TXT", "top.txt"]

    uid = add_user(db, "viewer")
    admin.put(f"/api/users/{uid}/grants/{loc}", json={"level": "read"})
    viewer = login("viewer")
    assert viewer.get("/api/recent").json()["items"] == []
    assert viewer.delete(f"/api/recent/{items[0]['id']}").status_code == 404
    assert admin.delete(f"/api/recent/{items[0]['id']}").status_code == 204
    assert [i["path"] for i in admin.get("/api/recent").json()["items"]] == ["top.txt"]
    assert admin.delete("/api/recent").status_code == 204
    assert admin.get("/api/recent").json()["items"] == []

    # Only the newest are kept.
    from dirhive import bookmarks
    with db.sessions() as s:
        for i in range(bookmarks.RECENT_KEEP + 5):
            bookmarks.record_recent(s, 1, loc, f"f{i}", "file")
        s.commit()
        assert len(s.scalars(select(RecentItem.id)).all()) == bookmarks.RECENT_KEEP
        assert s.scalar(select(RecentItem.path).where(RecentItem.path == "f0")) is None


def test_listing_still_matches_after_all_of_it(db, setup, tree):
    admin, loc, _ = setup
    admin.post(f"/api/locations/{loc}/rename-batch", json={"items": [{"path": "top.txt", "name": "a.txt"}]})
    opened = admin.get(f"/api/locations/{loc}/edit", params={"path": "a.txt"}).json()
    admin.put(f"/api/locations/{loc}/edit", json={"path": "a.txt", "text": "x" * 25, "version": opened["version"]})
    assert snapshot(db, loc)["a.txt"][1] == 25
    totals_match_a_full_reindex(db, loc, tree)
