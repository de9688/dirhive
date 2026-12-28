# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
import base64
import dataclasses
import os
import re
import xml.etree.ElementTree as ET
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from dirhive.api import create_app
from dirhive.indexer import Indexer
from dirhive.jobs import Worker
from dirhive.models import AuditEvent, DavLock, Entry, Location, TrashItem
from dirhive.storage.base import StorageError
from dirhive.storage.local import LocalStorage
from dirhive.types import utcnow

from conftest import PASSWORD, add_user

LOCKINFO = ('<?xml version="1.0" encoding="utf-8"?><D:lockinfo xmlns:D="DAV:"><D:lockscope><D:{scope}/>'
            '</D:lockscope><D:locktype><D:write/></D:locktype><D:owner><D:href>me</D:href></D:owner></D:lockinfo>')


def basic(username, password):
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


@pytest.fixture
def env(db, settings, tree):
    return make_env(db, settings, tree)


def make_env(db, settings, tree):
    app = create_app(settings, db)
    add_user(db, "admin", admin=True)

    def session(username):
        c = TestClient(app)
        r = c.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        return c

    def password(c, scope="dav"):
        r = c.post("/api/auth/tokens", json={"name": "laptop", "scope": scope})
        assert r.status_code == 201 and r.json()["scope"] == scope
        return r.json()["token"]

    def drive(username, token):
        c = TestClient(app)
        c.headers["Authorization"] = basic(username, token)
        return c

    admin = session("admin")
    loc = admin.post("/api/locations", json={"name": "media", "root": str(tree)}).json()["id"]
    admin.post(f"/api/locations/{loc}/index")
    Worker(db, settings).run_until_idle()
    dav = drive("admin", password(admin))
    return SimpleNamespace(app=app, admin=admin, loc=loc, session=session, password=password, drive=drive, dav=dav)


def hrefs(r):
    return re.findall(r"<D:href>([^<]*)</D:href>", r.text)


def lock_seconds(r) -> int:
    """How long a lock has left, by the answer: a little less than it was given when the
    answer took a while, as on a busy machine, so a test cannot ask for the number itself."""
    return int(re.search(r"<D:timeout>Second-(\d+)</D:timeout>", r.text).group(1))


def propfind(c, path, depth="1", body=None):
    return c.request("PROPFIND", path, headers={"Depth": depth}, content=body)


def snapshot(db, loc):
    with db.sessions() as s:
        return {e.path: (e.kind, e.size, e.tree_files, e.tree_dirs)
                for e in s.scalars(select(Entry).where(Entry.location_id == loc))}


def index_matches_disk(db, loc, root):
    before = snapshot(db, loc)
    Indexer(db.sessions, loc, LocalStorage(str(root))).run()
    assert snapshot(db, loc) == before


def test_options_and_signing_in(db, env):
    anon = TestClient(env.app)
    for path in ("/", "/dav", "/dav/media/top.txt"):
        r = anon.options(path)
        assert r.status_code == 200 and r.headers["DAV"] == "1, 2" and "PROPFIND" in r.headers["Allow"]
    r = propfind(anon, "/dav/")
    assert r.status_code == 401 and r.headers["WWW-Authenticate"].startswith("Basic ")
    assert propfind(env.drive("admin", PASSWORD), "/dav/").status_code == 401  # never the account password
    assert propfind(env.dav, "/dav/").status_code == 207
    assert propfind(env.drive("admin", env.password(env.admin, "api")), "/dav/").status_code == 207
    # A WebDAV password opens nothing else.
    token = env.password(env.admin)
    r = TestClient(env.app).get("/api/locations", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_token"
    add_user(db, "bob")
    assert propfind(env.drive("bob", token), "/dav/").status_code == 401  # someone else's password
    tid = next(t for t in env.admin.get("/api/auth/tokens").json()["items"] if t["prefix"] == token[:10])["id"]
    assert env.admin.delete(f"/api/auth/tokens/{tid}").status_code == 204
    assert propfind(env.drive("admin", token), "/dav/").status_code == 401
    assert propfind(TestClient(env.app, headers={"Authorization": "Basic !!"}), "/dav/").status_code == 401


def test_wrong_passwords_are_limited(db, env):
    wrong = env.drive("admin", "dh_wrong")
    assert [propfind(wrong, "/dav/").status_code for _ in range(3)] == [401, 401, 401]
    # Now even the right password waits; the blocked attempts are not written down.
    for _ in range(3):
        r = propfind(env.dav, "/dav/")
        assert r.status_code == 429 and r.headers["Retry-After"] == str(15 * 60)
    with db.sessions() as s:
        assert s.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.action == "dav.login")) == 3
        s.execute(update(AuditEvent).values(created_at=utcnow() - timedelta(minutes=16)))
        s.commit()
    assert propfind(env.dav, "/dav/").status_code == 207


def test_two_step_sign_in_required(db, settings, env):
    # Like API tokens, a WebDAV password keeps working when the server starts to require
    # two-step sign-in; no new one can be made until it is on, and the account password
    # never works.
    token = env.password(env.admin)
    strict = create_app(dataclasses.replace(settings, two_factor="all"), db)
    assert propfind(TestClient(strict, headers={"Authorization": basic("admin", token)}), "/dav/").status_code == 207
    browser = TestClient(strict)
    r = browser.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
    browser.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    r = browser.post("/api/auth/tokens", json={"name": "new", "scope": "dav"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "two_factor_setup_required"


def test_listing(db, env, tree):
    (tree / "名字 有空格.txt").write_bytes(b"hello")
    os.symlink("/etc/passwd", tree / "link")
    env.admin.post(f"/api/locations/{env.loc}/trash", json={"paths": ["d"]})  # makes .dirhive/
    r = propfind(env.dav, "/dav/")
    assert r.status_code == 207 and hrefs(r) == ["/dav/", "/dav/media/"]
    assert "<D:displayname>media</D:displayname>" in r.text
    r = propfind(env.dav, "/dav/media/")
    assert r.status_code == 207
    assert sorted(hrefs(r)) == sorted(["/dav/media/", "/dav/media/a/", "/dav/media/top.txt",
                                       "/dav/media/" + quote("名字 有空格.txt")])  # no link, trash or own folder
    assert propfind(env.dav, "/dav/media/a", depth="0").text.count("<D:response>") == 1
    one = propfind(env.dav, "/dav/media/top.txt", depth="0")
    assert "<D:getcontentlength>10</D:getcontentlength>" in one.text and "<D:collection/>" not in one.text
    etag = re.search(r"<D:getetag>([^<]*)</D:getetag>", one.text).group(1).replace("&quot;", '"')
    assert env.dav.get("/dav/media/top.txt").headers["ETag"] == etag
    assert "<D:resourcetype><D:collection/></D:resourcetype>" in propfind(env.dav, "/dav/media/a", "0").text
    r = env.dav.get("/dav/media/" + quote("名字 有空格.txt"))
    assert r.status_code == 200 and r.content == b"hello"
    # Asking for named properties: unknown ones are reported missing, quotas are given.
    body = ('<?xml version="1.0"?><D:propfind xmlns:D="DAV:" xmlns:Z="urn:x"><D:prop><D:quota-available-bytes/>'
            '<D:getcontentlength/><Z:color/></D:prop></D:propfind>')
    r = propfind(env.dav, "/dav/media/", "0", body)
    assert re.search(r"<D:quota-available-bytes>\d+</D:quota-available-bytes>", r.text)
    assert "HTTP/1.1 404 Not Found" in r.text and 'X:color xmlns:X="urn:x"' in r.text
    names = propfind(env.dav, "/dav/media/top.txt", "0",
                     '<D:propfind xmlns:D="DAV:"><D:propname/></D:propfind>').text
    assert "<D:getetag/>" in names and "<D:getcontentlength/>" in names
    r = propfind(env.dav, "/dav/media/", "infinity")
    assert r.status_code == 403 and "propfind-finite-depth" in r.text
    assert propfind(env.dav, "/dav/media/x", "0", "<!DOCTYPE x [<!ENTITY a 'b'>]><x>&a;</x>").status_code == 400
    assert propfind(env.dav, "/dav/media/", "0", "<not xml").status_code == 400
    for missing in ("/dav/media/nope", "/dav/media/link", "/dav/media/.dirhive", "/dav/media/top.txt/x",
                    "/dav/other/"):
        assert propfind(env.dav, missing, "0").status_code == 404, missing


def test_names_that_cannot_be_written_do_not_break_a_listing(db, env, tree):
    """One file with a name that is not UTF-8 kept its whole folder from being listed (an
    error of the server), and a control character in a name made the answer XML that no
    client can read."""
    os.close(os.open(os.fsencode(tree) + b"/caf\xe9.txt", os.O_CREAT | os.O_WRONLY, 0o644))
    (tree / "bell\x07 and\x1b esc.txt").write_bytes(b"ring")
    r = propfind(env.dav, "/dav/media/")
    assert r.status_code == 207
    ET.fromstring(r.content)  # it can be read
    found = hrefs(r)
    assert "/dav/media/bell%07%20and%1B%20esc.txt" in found and "/dav/media/top.txt" in found
    assert not any("caf" in href for href in found)  # as in the index: not offered
    assert "<D:displayname>bell\ufffd and\ufffd esc.txt</D:displayname>" in r.text
    assert env.dav.get("/dav/media/bell%07%20and%1B%20esc.txt").content == b"ring"  # under its own name
    page = env.dav.get("/dav/media/")  # what a browser is shown
    assert page.status_code == 200 and "top.txt" in page.text and "caf" not in page.text


def test_a_document_type_is_refused_in_any_encoding(env):
    """A document type brings entities, which can be made to grow without end, so it is
    refused. It was looked for as the letters "<!DOCTYPE" in the bytes read as UTF-8: a
    document in UTF-16 without a mark at its start passes for UTF-8, has no such letters,
    and the parser read it as UTF-16 all the same."""
    declared = '<!DOCTYPE x [<!ENTITY a "b">]><D:propfind xmlns:D="DAV:"><D:allprop/></D:propfind>'
    plain = '<D:propfind xmlns:D="DAV:"><D:allprop/></D:propfind>'
    for encoding in ("utf-8", "utf-16-le", "utf-16-be"):
        r = propfind(env.dav, "/dav/media/", "0", declared.encode(encoding))
        assert r.status_code == 400 and "document type" in r.text, encoding
    assert propfind(env.dav, "/dav/media/", "0", plain.encode()).status_code == 207
    # The words alone, where they declare nothing, are no reason to refuse a document.
    said = '<D:propfind xmlns:D="DAV:"><!-- no <!DOCTYPE here --><D:allprop/></D:propfind>'
    assert propfind(env.dav, "/dav/media/", "0", said.encode()).status_code == 207
    assert propfind(env.dav, "/dav/media/", "0", b"<not xml").status_code == 400


def test_get_and_head(env):
    r = env.dav.get("/dav/media/a/one.bin", headers={"Range": "bytes=2-4"})
    assert r.status_code == 206 and r.content == b"xxx"
    r = env.dav.head("/dav/media/a/b/two.bin")
    assert r.status_code == 200 and r.headers["Content-Length"] == "200" and not r.content
    page = env.dav.get("/dav/media/a/")
    assert page.status_code == 200 and 'href="/dav/media/a/one.bin"' in page.text and "default-src 'none'" in (
        page.headers["Content-Security-Policy"])
    assert 'href="/dav/media/"' in env.dav.get("/dav/").text
    assert env.dav.get("/dav/media/missing").status_code == 404


def test_writing(db, env, tree):
    dav, loc = env.dav, env.loc
    r = dav.put("/dav/media/a/new.txt", content=b"first")
    assert r.status_code == 201 and (tree / "a/new.txt").read_bytes() == b"first" and r.headers["ETag"]
    assert snapshot(db, loc)["a/new.txt"][:2] == ("file", 5)
    r = dav.put("/dav/media/a/new.txt", content=b"second version")
    assert r.status_code == 204 and (tree / "a/new.txt").read_bytes() == b"second version"
    with db.sessions() as s:
        items = s.scalars(select(TrashItem)).all()
        assert [(i.original_path, i.kind) for i in items] == [("a/new.txt", "file")]  # the first version
        assert (tree / items[0].trash_path).read_bytes() == b"first"
        assert s.scalar(select(AuditEvent).where(AuditEvent.action == "file.upload")).details["via"] == "webdav"
    # Empty files and .DS_Store are replaced and deleted without a trip to the trash.
    assert dav.put("/dav/media/empty.txt", content=b"").status_code == 201
    assert dav.put("/dav/media/empty.txt", content=b"now with text").status_code == 204
    ds_store, apple_double = b"\x00\x00\x00\x01Bud1" + b"\x00" * 40, b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X"
    assert dav.put("/dav/media/.DS_Store", content=ds_store).status_code == 201
    assert dav.put("/dav/media/.DS_Store", content=ds_store + b"more").status_code == 204
    assert dav.delete("/dav/media/.DS_Store").status_code == 204 and not (tree / ".DS_Store").exists()
    assert dav.put("/dav/media/a/._one.bin", content=apple_double).status_code == 201
    assert dav.delete("/dav/media/a/._one.bin").status_code == 204
    assert dav.put("/dav/media/desktop.ini", content=b"[.ShellClassInfo]\r\nIconIndex=0\r\n").status_code == 201
    assert dav.delete("/dav/media/desktop.ini").status_code == 204
    with db.sessions() as s:
        assert s.scalar(select(func.count()).select_from(TrashItem)) == 1
    # A file that was only given such a name is not one of those notes: it is kept.
    for name in ("d/._four.TXT", "d/.DS_Store", "d/Thumbs.db", "d/desktop.ini"):
        to = {"Destination": f"http://testserver/dav/media/{name}"}
        assert dav.request("MOVE", "/dav/media/d/four.TXT", headers=to).status_code == 201
        assert dav.delete(f"/dav/media/{name}").status_code == 204 and not (tree / name).exists()
        with db.sessions() as s:
            item = s.scalar(select(TrashItem).where(TrashItem.original_path == name))
            assert (tree / item.trash_path).read_bytes() == b"x" * 40
            s.delete(item)
            s.commit()
        assert dav.put("/dav/media/d/four.TXT", content=b"x" * 40).status_code == 201
    # Nor is one that is far too big for one, whatever it begins with.
    assert dav.put("/dav/media/._big", content=apple_double + b"r" * 70_000).status_code == 201
    assert dav.put("/dav/media/._big", content=apple_double).status_code == 204
    with db.sessions() as s:
        item = s.scalar(select(TrashItem).where(TrashItem.original_path == "._big"))
        assert (tree / item.trash_path).stat().st_size == len(apple_double) + 70_000
        s.delete(item)
        s.commit()
    assert dav.delete("/dav/media/._big").status_code == 204
    with db.sessions() as s:
        assert s.scalar(select(func.count()).select_from(TrashItem)) == 1
    assert dav.put("/dav/media/nope/x.txt", content=b"x").status_code == 409
    assert dav.put("/dav/media/top.txt/x.txt", content=b"x").status_code == 409
    assert dav.put("/dav/media/a", content=b"x").status_code == 405
    assert dav.put("/dav/media/.dirhive/x", content=b"x").status_code == 403
    assert dav.put("/dav/x.txt", content=b"x").status_code == 404  # no such location
    # New folders.
    assert dav.request("MKCOL", "/dav/media/new folder").status_code == 201 and (tree / "new folder").is_dir()
    assert dav.request("MKCOL", "/dav/media/new folder").status_code == 405
    assert dav.request("MKCOL", "/dav/media/x/y").status_code == 409
    assert dav.request("MKCOL", "/dav/media/z", content=b"<x/>").status_code == 415
    # Deleting goes to the trash.
    assert dav.delete("/dav/media/a/b").status_code == 204 and not (tree / "a/b").exists()
    assert dav.delete("/dav/media/top.txt").status_code == 204
    with db.sessions() as s:
        assert sorted(i.original_path for i in s.scalars(select(TrashItem))) == ["a/b", "a/new.txt", "top.txt"]
    assert dav.delete("/dav/media/missing").status_code == 404
    assert dav.delete("/dav/media/").status_code == 403 and dav.delete("/dav/").status_code == 403
    assert not list(tree.rglob("*.part"))
    index_matches_disk(db, loc, tree)


def test_an_empty_file_that_became_a_folder_is_not_deleted_for_good(db, env, tree, monkeypatch):
    dav = env.dav
    (tree / "holder").write_bytes(b"")
    real = LocalStorage.remove_file

    def remove_file(self, path, expect):
        # Between the look at the empty file and its deletion, a folder takes its name.
        os.unlink(tree / "holder")
        (tree / "holder").mkdir()
        (tree / "holder" / "thesis.txt").write_text("months of work")
        return real(self, path, expect)

    monkeypatch.setattr(LocalStorage, "remove_file", remove_file)
    assert dav.delete("/dav/media/holder").status_code == 204
    with db.sessions() as s:
        (item,) = s.scalars(select(TrashItem)).all()
        assert (item.original_path, item.kind) == ("holder", "dir")
        assert (tree / item.trash_path / "thesis.txt").read_text() == "months of work"


def test_remove_file_takes_only_the_file_it_was_shown(tree):
    storage = LocalStorage(str(tree))
    seen = storage.stat("top.txt")
    (tree / "top.txt").write_bytes(b"other text")  # the same size, written later
    os.utime(tree / "top.txt", ns=(seen.mtime_ns + 1, seen.mtime_ns + 1))
    assert not storage.remove_file("top.txt", seen) and (tree / "top.txt").exists()
    assert not storage.remove_file("a", storage.stat("a")) and (tree / "a" / "one.bin").exists()
    assert storage.remove_file("top.txt", storage.stat("top.txt")) and not (tree / "top.txt").exists()
    with pytest.raises(StorageError):
        storage.remove_file("top.txt", seen)


def test_upload_limit(db, settings, tree):
    env = make_env(db, dataclasses.replace(settings, max_upload_bytes=100), tree)
    assert env.dav.put("/dav/media/big.bin", content=b"x" * 101).status_code == 413
    assert env.dav.put("/dav/media/ok.bin", content=b"x" * 100).status_code == 201
    chunks = (b"x" * 60 for _ in range(2))  # sent in chunks, without a length
    assert env.dav.put("/dav/media/big2.bin", content=chunks).status_code == 413
    assert not (tree / "big.bin").exists() and not (tree / "big2.bin").exists()
    assert not list(tree.rglob("*.part"))


def test_copy_and_move(db, env, tree, tmp_path):
    dav, loc = env.dav, env.loc
    other_root = tmp_path / "other"
    other_root.mkdir()
    other = env.admin.post("/api/locations", json={"name": "other", "root": str(other_root)}).json()["id"]
    env.admin.post(f"/api/locations/{other}/index")
    Worker(db, env.app.state.settings).run_until_idle()

    def to(path, **headers):
        return {"Destination": f"http://testserver/dav/{path}", **headers}

    r = dav.request("COPY", "/dav/media/top.txt", headers=to("media/" + quote("copy of top.txt")))
    assert r.status_code == 201 and (tree / "copy of top.txt").read_bytes() == b"x" * 10
    assert dav.request("COPY", "/dav/media/a", headers=to("media/a2")).status_code == 201
    assert (tree / "a2/b/c/three.bin").exists()
    assert dav.request("COPY", "/dav/media/a", headers=to("media/a3", Depth="0")).status_code == 201
    assert (tree / "a3").is_dir() and not list((tree / "a3").iterdir())
    r = dav.request("COPY", "/dav/media/a/one.bin", headers=to("media/top.txt", Overwrite="F"))
    assert r.status_code == 412
    r = dav.request("COPY", "/dav/media/a/one.bin", headers=to("media/top.txt"))
    assert r.status_code == 204 and (tree / "top.txt").stat().st_size == 100
    with db.sessions() as s:
        assert [i.original_path for i in s.scalars(select(TrashItem))] == ["top.txt"]  # what was replaced
    Worker(db, env.app.state.settings).run_until_idle()  # indexes what was copied in
    # Moves: a rename, into a folder, and to another location.
    assert dav.request("MOVE", "/dav/media/d", headers=to("media/dd")).status_code == 201
    assert (tree / "dd/four.TXT").exists() and not (tree / "d").exists()
    assert dav.request("MOVE", "/dav/media/dd/four.TXT", headers=to("media/a/four.txt")).status_code == 201
    assert dav.request("MOVE", "/dav/media/a2", headers=to("other/a2")).status_code == 201
    assert (other_root / "a2/b/two.bin").exists() and not (tree / "a2").exists()
    assert dav.request("MOVE", "/dav/media/a", headers=to("media/a/b/x")).status_code == 403
    assert dav.request("MOVE", "/dav/media/a", headers=to("media/a")).status_code == 403
    for method in ("MOVE", "COPY"):  # onto the folder it is in: that is not replaced
        assert dav.request(method, "/dav/media/a/b", headers=to("media/a")).status_code == 403
    assert (tree / "a/b/two.bin").exists()
    assert dav.request("MOVE", "/dav/media/", headers=to("media/x")).status_code == 403
    assert dav.request("MOVE", "/dav/media/a", headers=to("media/no/x")).status_code == 409
    assert dav.request("MOVE", "/dav/media/a", headers=to("media/")).status_code == 403
    assert dav.request("MOVE", "/dav/media/a").status_code == 400
    r = dav.request("MOVE", "/dav/media/a", headers={"Destination": "http://elsewhere/files/a"})
    assert r.status_code == 502
    assert dav.request("MOVE", "/dav/media/a", headers=to("media/a5", Depth="0")).status_code == 400
    Worker(db, env.app.state.settings).run_until_idle()
    index_matches_disk(db, loc, tree)
    index_matches_disk(db, other, other_root)
    with db.sessions() as s:
        moved = s.scalar(select(AuditEvent).where(AuditEvent.action == "file.move",
                                                  AuditEvent.target_id == f"{loc}:a2"))
        assert moved.details == {"to": "a2", "to_location_id": other, "via": "webdav"}


def test_share_links_over_webdav_stay_with_a_saved_file_and_leave_a_replaced_folder(db, env, tree, tmp_path):
    """Programs save a file in several ways: over it, by deleting it and writing it again,
    or by writing another file and renaming that to its name. The file's share link is the
    link of the new version each time. A folder that takes the name of a shared folder is
    another folder, however it comes there."""
    dav, admin, loc = env.dav, env.admin, env.loc
    other_root = tmp_path / "other"
    other_root.mkdir()
    other = admin.post("/api/locations", json={"name": "other", "root": str(other_root)}).json()["id"]
    admin.post(f"/api/locations/{other}/index")
    Worker(db, env.app.state.settings).run_until_idle()

    def to(path, **headers):
        return {"Destination": f"http://testserver/dav/{path}", **headers}

    def made(path):
        r = admin.post(f"/api/locations/{loc}/shares", json={"path": path})
        assert r.status_code == 201, r.text
        return r.json()

    def problem(link):
        return next(i["problem"] for i in admin.get("/api/shares").json()["items"] if i["id"] == link["id"])

    visitor = TestClient(env.app)
    file, folder, moved = made("top.txt"), made("d"), made("a/b")
    get = f"/api/s/{file['token']}/download"

    assert dav.put("/dav/media/top.txt", content=b"saved over it").status_code == 204
    assert visitor.get(get).content == b"saved over it"
    assert dav.delete("/dav/media/top.txt").status_code == 204
    assert problem(file) == "removed" and visitor.get(get).status_code == 404
    assert dav.put("/dav/media/top.txt", content=b"deleted and written again").status_code == 201
    assert problem(file) is None and visitor.get(get).content == b"deleted and written again"
    assert dav.put("/dav/media/top.txt.tmp", content=b"written beside it and renamed").status_code == 201
    assert dav.request("MOVE", "/dav/media/top.txt.tmp", headers=to("media/top.txt")).status_code == 204
    assert problem(file) is None and visitor.get(get).content == b"written beside it and renamed"

    # A folder renamed to where the shared folder is: what was shared is in the trash.
    assert dav.request("MKCOL", "/dav/media/private").status_code == 201
    assert dav.put("/dav/media/private/payroll.txt", content=b"secret").status_code == 201
    assert dav.request("MOVE", "/dav/media/private", headers=to("media/d")).status_code == 204
    assert problem(folder) == "removed" and visitor.get(f"/api/s/{folder['token']}").status_code == 404
    assert visitor.get(f"/api/s/{folder['token']}/download", params={"path": "payroll.txt"}).status_code == 404
    # Moved to another location: lost here, and not found again by a folder of its name.
    assert dav.request("MOVE", "/dav/media/a/b", headers=to("other/b")).status_code == 201
    assert problem(moved) == "removed"
    assert dav.request("MKCOL", "/dav/media/a/b").status_code == 201
    assert problem(moved) == "removed" and visitor.get(f"/api/s/{moved['token']}").status_code == 404


def test_move_between_disks_deletes_only_what_was_copied(db, env, tree, tmp_path, monkeypatch):
    dav, loc = env.dav, env.loc
    other_root = tmp_path / "other"
    other_root.mkdir()
    other = env.admin.post("/api/locations", json={"name": "other", "root": str(other_root)}).json()["id"]
    env.admin.post(f"/api/locations/{other}/index")
    Worker(db, env.app.state.settings).run_until_idle()

    def move_to(self, src, dest, dst):
        raise StorageError(src, "on another disk", code="cross_device", status=409)

    monkeypatch.setattr(LocalStorage, "move_to", move_to)

    def to(path):
        return {"Destination": f"http://testserver/dav/{path}"}

    # Nothing in the way: all of it moves.
    assert dav.request("MOVE", "/dav/media/d", headers=to("other/d")).status_code == 201
    assert (other_root / "d" / "four.TXT").exists() and not (tree / "d").exists()
    # Something that cannot be copied: the original stays whole, and the answer says so.
    os.mkfifo(tree / "a" / "b" / "pipe")
    r = dav.request("MOVE", "/dav/media/a", headers=to("other/a"))
    assert r.status_code == 403 and "could not be copied" in r.text
    assert (tree / "a" / "b" / "c" / "three.bin").exists() and (tree / "a" / "b" / "pipe").exists()
    assert (other_root / "a" / "one.bin").exists()  # the copy that was made is kept, and indexed
    r = dav.request("COPY", "/dav/media/a", headers=to("other/a2"))
    assert r.status_code == 403 and "could not be copied" in r.text and (other_root / "a2" / "one.bin").exists()
    os.unlink(tree / "a" / "b" / "pipe")
    # Something added while it was being copied: it stays in the original.
    real = LocalStorage.copy_to

    def copy_to(self, src, dest, dst, **kw):
        result = real(self, src, dest, dst, **kw)
        (tree / "a" / "b" / "late.txt").write_text("saved during the move")
        return result

    monkeypatch.setattr(LocalStorage, "copy_to", copy_to)
    r = dav.request("MOVE", "/dav/media/a", headers=to("other/a3"))
    assert r.status_code == 403 and "stay in the original" in r.text
    assert (tree / "a" / "b" / "late.txt").read_text() == "saved during the move"
    assert not (tree / "a" / "one.bin").exists() and (other_root / "a3" / "b" / "c" / "three.bin").exists()
    Worker(db, env.app.state.settings).run_until_idle()
    index_matches_disk(db, loc, tree)
    index_matches_disk(db, other, other_root)
    assert snapshot(db, loc)["a"] == ("dir", 21, 1, 1)
    with db.sessions() as s:
        events = [e.details for e in s.scalars(select(AuditEvent).where(
            AuditEvent.action == "file.copy", AuditEvent.target_id == f"{loc}:a").order_by(AuditEvent.id))]
    assert [(e["to"], e["not_copied"], e["left_behind"]) for e in events] == [("a", 1, 0), ("a2", 1, 0), ("a3", 0, 1)]


def test_locks(db, env, tree):
    dav, admin = env.dav, env.admin
    bob_id = add_user(db, "bob")
    admin.put(f"/api/users/{bob_id}/grants/{env.loc}", json={"level": "write"})
    bob = env.drive("bob", env.password(env.session("bob")))

    r = dav.request("LOCK", "/dav/media/top.txt", headers={"Timeout": "Second-99999"},
                    content=LOCKINFO.format(scope="exclusive"))
    assert r.status_code == 200 and 3600 - 60 < lock_seconds(r) <= 3600  # not the 99999 asked for
    token = r.headers["Lock-Token"].strip("<>")
    assert token.startswith("opaquelocktoken:") and "<D:owner><ns0:href" in r.text
    assert token in propfind(dav, "/dav/media/top.txt", "0").text  # lockdiscovery
    r = dav.put("/dav/media/top.txt", content=b"y")
    assert r.status_code == 423 and "lock-token-submitted" in r.text
    assert dav.put("/dav/media/top.txt", content=b"y", headers={"If": f"(<{token}>)"}).status_code == 204
    # The token is no use to anyone else.
    assert bob.put("/dav/media/top.txt", content=b"z", headers={"If": f"(<{token}>)"}).status_code == 423
    assert bob.delete("/dav/media/top.txt").status_code == 423
    assert bob.request("LOCK", "/dav/media/top.txt", content=LOCKINFO.format(scope="shared")).status_code == 423
    assert bob.request("UNLOCK", "/dav/media/top.txt", headers={"Lock-Token": f"<{token}>"}).status_code == 403
    # Refresh, then unlock.
    r = dav.request("LOCK", "/dav/media/top.txt", headers={"If": f"(<{token}>)", "Timeout": "Second-120"})
    assert r.status_code == 200 and 120 - 60 < lock_seconds(r) <= 120 and "Lock-Token" not in r.headers
    assert dav.request("LOCK", "/dav/media/top.txt", headers={"If": "(<opaquelocktoken:x>)"}).status_code == 412
    assert dav.request("UNLOCK", "/dav/media/a", headers={"Lock-Token": f"<{token}>"}).status_code == 409
    assert dav.request("UNLOCK", "/dav/media/top.txt", headers={"Lock-Token": f"<{token}>"}).status_code == 204
    assert bob.put("/dav/media/top.txt", content=b"z").status_code == 204

    # A folder locked with everything inside it.
    r = dav.request("LOCK", "/dav/media/a", content=LOCKINFO.format(scope="exclusive"))
    folder = r.headers["Lock-Token"].strip("<>")
    assert "<D:depth>infinity</D:depth>" in r.text and "<D:href>/dav/media/a/</D:href></D:lockroot>" in r.text
    assert "<D:lockroot><D:href>/dav/media/a/</D:href>" in propfind(dav, "/dav/media/a/b/two.bin", "0").text
    assert bob.put("/dav/media/a/b/new.bin", content=b"n").status_code == 423
    assert bob.request("MKCOL", "/dav/media/a/new").status_code == 423
    assert bob.request("MOVE", "/dav/media/a/one.bin",
                       headers={"Destination": "/dav/media/one.bin"}).status_code == 423
    assert bob.delete("/dav/media/a").status_code == 423
    assert dav.delete("/dav/media/a", headers={"If": f"(<{folder}>)"}).status_code == 204
    with db.sessions() as s:
        assert s.get(DavLock, folder) is None  # it went with the folder

    # Locking a free name holds it with an empty file.
    r = bob.request("LOCK", "/dav/media/d/new.docx", content=LOCKINFO.format(scope="exclusive"))
    assert r.status_code == 201 and (tree / "d/new.docx").read_bytes() == b""
    assert bob.request("LOCK", "/dav/media/nope/x", content=LOCKINFO.format(scope="exclusive")).status_code == 409
    # Shared locks go together; an exclusive one waits for them.
    assert dav.request("LOCK", "/dav/media/d/four.TXT", content=LOCKINFO.format(scope="shared")).status_code == 200
    assert bob.request("LOCK", "/dav/media/d/four.TXT", content=LOCKINFO.format(scope="shared")).status_code == 200
    assert bob.request("LOCK", "/dav/media/d", content=LOCKINFO.format(scope="exclusive")).status_code == 423
    # Locks that ran out no longer count.
    with db.sessions() as s:
        s.execute(update(DavLock).values(expires_at=utcnow() - timedelta(seconds=1)))
        s.commit()
    assert dav.put("/dav/media/d/new.docx", content=b"doc").status_code == 204
    assert dav.request("LOCK", "/dav/media/d", content=LOCKINFO.format(scope="exclusive")).status_code == 200
    with db.sessions() as s:
        assert s.scalar(select(func.count()).select_from(DavLock)) == 1  # the old ones were cleared


def test_access_rules(db, env, tree):
    admin = env.admin
    bob_id = add_user(db, "bob")
    bob_session = env.session("bob")
    bob = env.drive("bob", env.password(bob_session))
    assert hrefs(propfind(bob, "/dav/")) == ["/dav/"]  # no grant: nothing to see
    assert propfind(bob, "/dav/media/").status_code == 404
    admin.put(f"/api/users/{bob_id}/grants/{env.loc}", json={"level": "read"})
    assert propfind(bob, "/dav/media/").status_code == 207 and bob.get("/dav/media/top.txt").status_code == 200
    for method, path in (("PUT", "/dav/media/x"), ("DELETE", "/dav/media/top.txt"), ("MKCOL", "/dav/media/x"),
                         ("LOCK", "/dav/media/top.txt"), ("PROPPATCH", "/dav/media/top.txt")):
        assert bob.request(method, path, content=b"").status_code == 403, method
    r = bob.request("COPY", "/dav/media/top.txt", headers={"Destination": "/dav/media/t2"})
    assert r.status_code == 403  # reading is enough to copy, but not to write the copy
    # A read-only WebDAV password reads, even for an administrator.
    ro = env.drive("admin", env.password(admin, "dav_read"))
    assert ro.get("/dav/media/top.txt").status_code == 200 and ro.put("/dav/media/x", content=b"x").status_code == 403
    # Turned-off locations are not offered.
    with db.sessions() as s:
        s.execute(update(Location).values(enabled=False))
        s.commit()
    assert hrefs(propfind(env.dav, "/dav/")) == ["/dav/"] and propfind(env.dav, "/dav/media/").status_code == 404


def test_webdav_turned_off(db, settings, tree):
    env = make_env(db, dataclasses.replace(settings, webdav=False), tree)
    assert env.admin.get("/api/features").json()["webdav"] is False
    r = env.dav.get("/dav/media/top.txt")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
    assert env.dav.request("PROPFIND", "/dav/").status_code in (404, 405)


def test_proppatch_keeps_file_times(db, env, tree):
    body = ('<?xml version="1.0"?><D:propertyupdate xmlns:D="DAV:" xmlns:Z="urn:schemas-microsoft-com:"><D:set>'
            '<D:prop><Z:Win32LastModifiedTime>Mon, 01 Jun 2020 12:00:00 GMT</Z:Win32LastModifiedTime>'
            '<Z:Win32FileAttributes>00000020</Z:Win32FileAttributes></D:prop></D:set></D:propertyupdate>')
    r = env.dav.request("PROPPATCH", "/dav/media/top.txt", content=body)
    assert r.status_code == 207 and r.text.count("HTTP/1.1 200 OK") == 1
    assert int((tree / "top.txt").stat().st_mtime) == 1591012800
    with db.sessions() as s:
        entry = s.scalar(select(Entry).where(Entry.path == "top.txt"))
        assert entry.mtime_ns == 1591012800 * 10**9
    # The live properties are the server's: nothing is changed, and the rest is reported as not done.
    body = ('<D:propertyupdate xmlns:D="DAV:" xmlns:Z="urn:schemas-microsoft-com:"><D:set><D:prop>'
            '<Z:Win32LastModifiedTime>Tue, 02 Jun 2020 12:00:00 GMT</Z:Win32LastModifiedTime>'
            '<D:getcontentlength>5</D:getcontentlength></D:prop></D:set></D:propertyupdate>')
    r = env.dav.request("PROPPATCH", "/dav/media/top.txt", content=body)
    assert "HTTP/1.1 403 Forbidden" in r.text and "HTTP/1.1 424 Failed Dependency" in r.text
    assert int((tree / "top.txt").stat().st_mtime) == 1591012800
    assert env.dav.request("PROPPATCH", "/dav/media/top.txt", content=b"<x/>").status_code == 400


def test_token_scopes(env):
    assert env.admin.post("/api/auth/tokens", json={"name": "x", "scope": "everything"}).status_code == 422
    scopes = sorted(t["scope"] for t in env.admin.get("/api/auth/tokens").json()["items"])
    assert scopes == ["dav"]
