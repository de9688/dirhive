# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
import dataclasses

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from dirhive.api import create_app
from dirhive.jobs import Worker
from dirhive.models import Entry

from conftest import PASSWORD, add_user


@pytest.fixture
def app(db, settings):
    return create_app(settings, db)


@pytest.fixture
def client_for(app):
    clients = []

    def make(username=None, password=PASSWORD):
        client = TestClient(app)
        clients.append(client)
        if username:
            r = client.post("/api/auth/login", json={"username": username, "password": password})
            assert r.status_code == 200, r.text
            client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        return client

    yield make
    for c in clients:
        c.close()


@pytest.fixture
def admin(db, client_for):
    add_user(db, "admin", admin=True)
    return client_for("admin")


def make_location(admin, root, name="media"):
    r = admin.post("/api/locations", json={"name": name, "root": str(root)})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def index_now(admin, db, settings, location_id):
    r = admin.post(f"/api/locations/{location_id}/index")
    assert r.status_code == 202, r.text
    Worker(db, settings).run_until_idle()
    return r.json()["job"]["id"]


def test_health_headers_and_request_id(client_for):
    c = client_for()
    r = c.get("/api/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert len(r.headers["x-request-id"]) == 16
    assert c.get("/api/health", headers={"X-Request-ID": "abc-123"}).headers["x-request-id"] == "abc-123"
    missing = c.get("/api/nope")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"


def test_the_command_says_which_version_it_is_and_starts_nothing(client_for, tmp_path, monkeypatch, capsys):
    """There was no way to ask the installed program for its version: `dirhive --version`
    was answered "the following arguments are required: command"."""
    from dirhive.cli import main

    monkeypatch.setenv("DIRHIVE_DATA_DIR", str(tmp_path / "not-set-up"))
    with pytest.raises(SystemExit) as stopped:
        main(["--version"])
    assert stopped.value.code == 0
    said = capsys.readouterr().out
    assert said == f"dirhive {client_for().get('/api/health').json()['version']}\n"  # the same as the server's
    assert not (tmp_path / "not-set-up").exists()


def test_login_me_logout(db, client_for):
    add_user(db, "alice")
    c = client_for()
    bad = c.post("/api/auth/login", json={"username": "alice", "password": "wrong password"})
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "invalid_credentials" and bad.json()["error"]["request_id"]
    assert c.get("/api/auth/me").status_code == 401

    r = c.post("/api/auth/login", json={"username": "Alice", "password": PASSWORD})
    assert r.status_code == 200
    c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    me = c.get("/api/auth/me").json()
    assert me["user"]["username"] == "alice" and me["via"] == "session" and me["csrf_token"]
    assert c.post("/api/auth/logout").status_code == 204
    assert c.get("/api/auth/me").status_code == 401


def test_inactive_users_cannot_sign_in(db, client_for):
    add_user(db, "bob", active=False)
    r = client_for().post("/api/auth/login", json={"username": "bob", "password": PASSWORD})
    assert r.status_code == 401


def test_repeated_failures_are_rate_limited(db, client_for):
    add_user(db, "carol")
    c = client_for()
    for _ in range(3):
        assert c.post("/api/auth/login", json={"username": "carol", "password": "nope nope"}).status_code == 401
    r = c.post("/api/auth/login", json={"username": "carol", "password": PASSWORD})
    assert r.status_code == 429 and r.json()["error"]["code"] == "too_many_attempts"


def test_validation_errors_do_not_echo_input(client_for):
    r = client_for().post("/api/auth/login", json={"username": "", "password": "secret-value"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_request"
    assert "secret-value" not in r.text


def test_csrf_and_api_tokens(db, admin, client_for, tree):
    plain = TestClient(admin.app)
    plain.cookies = admin.cookies
    r = plain.post("/api/auth/tokens", json={"name": "script"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "csrf_failed"

    r = admin.post("/api/auth/tokens", json={"name": "script"})
    assert r.status_code == 201
    token, token_id = r.json()["token"], r.json()["id"]
    assert token.startswith("dh_") and r.json()["prefix"] == token[:10]
    assert "token" not in admin.get("/api/auth/tokens").json()["items"][0]

    bearer = TestClient(admin.app, headers={"Authorization": f"Bearer {token}"})
    assert bearer.get("/api/auth/me").json()["via"] == "token"
    loc = make_location(admin, tree)
    assert bearer.post(f"/api/locations/{loc}/index").status_code == 202  # no CSRF needed for tokens
    assert bearer.post("/api/auth/tokens", json={"name": "x"}).status_code == 403
    assert admin.delete(f"/api/auth/tokens/{token_id}").status_code == 204
    assert bearer.get("/api/auth/me").status_code == 401
    assert TestClient(admin.app, headers={"Authorization": "Bearer dh_nope"}).get("/api/auth/me").status_code == 401


def test_location_access_and_browsing(db, settings, admin, client_for, tree):
    assert admin.post("/api/locations", json={"name": "x", "root": "relative"}).status_code == 400
    assert admin.post("/api/locations", json={"name": "x", "root": str(tree / "top.txt")}).status_code == 400
    loc = make_location(admin, tree)
    assert admin.post("/api/locations", json={"name": "media", "root": str(tree)}).status_code == 409

    uid = add_user(db, "dave")
    dave = client_for("dave")
    assert dave.get("/api/locations").json()["items"] == []
    assert dave.get(f"/api/locations/{loc}").status_code == 404  # existence is not revealed
    assert dave.put(f"/api/users/{uid}/grants/{loc}", json={"level": "manage"}).status_code == 403

    assert admin.put(f"/api/users/{uid}/grants/{loc}", json={"level": "read"}).status_code == 200
    items = dave.get("/api/locations").json()["items"]
    assert [i["name"] for i in items] == ["media"] and items[0]["access"] == "read"
    assert "root" not in items[0]  # server paths are for administrators only
    assert dave.get(f"/api/locations/{loc}/entries").json()["error"]["code"] == "not_indexed"
    assert dave.post(f"/api/locations/{loc}/index").status_code == 403

    job_id = index_now(admin, db, settings, loc)
    again = admin.post(f"/api/locations/{loc}/index")
    assert again.status_code == 202 and again.json()["job"]["id"] != job_id
    assert admin.post(f"/api/locations/{loc}/index").json()["existing"] is True
    Worker(db, settings).run_until_idle()

    info = dave.get(f"/api/locations/{loc}").json()
    assert (info["size"], info["files"], info["dirs"]) == (650, 5, 4) and info["last_indexed_at"]
    listing = dave.get(f"/api/locations/{loc}/entries").json()
    assert [i["name"] for i in listing["items"]] == ["a", "d", "top.txt"]  # folders first
    assert listing["items"][0]["size"] == 600 and listing["items"][0]["files"] == 3
    by_size = dave.get(f"/api/locations/{loc}/entries", params={"path": "a", "sort": "size", "order": "desc"})
    assert [i["name"] for i in by_size.json()["items"]] == ["b", "one.bin"]
    assert dave.get(f"/api/locations/{loc}/entries", params={"path": "top.txt"}).status_code == 400
    r = dave.get(f"/api/locations/{loc}/entries", params={"path": "../etc"})
    assert r.json()["error"]["code"] == "invalid_path"
    assert dave.get(f"/api/locations/{loc}/entry", params={"path": "a/b/c/three.bin"}).json()["size"] == 300

    r = dave.get(f"/api/locations/{loc}/download", params={"path": "d/four.TXT"})
    assert r.status_code == 200 and r.content == b"x" * 40
    assert r.headers["content-type"] == "application/octet-stream"
    assert "attachment" in r.headers["content-disposition"]
    assert dave.get(f"/api/locations/{loc}/download", params={"path": "a"}).json()["error"]["code"] == "is_a_directory"
    assert dave.get(f"/api/locations/{loc}/download", params={"path": "nope"}).status_code == 404

    assert admin.patch(f"/api/locations/{loc}", json={"enabled": False}).status_code == 200
    assert dave.get(f"/api/locations/{loc}").status_code == 404
    assert admin.get(f"/api/locations/{loc}").json()["enabled"] is False


def test_download_never_follows_links(db, settings, admin, tree, tmp_path):
    (tmp_path / "secret.txt").write_text("secret")
    (tree / "leak").symlink_to(tmp_path / "secret.txt")
    loc = make_location(admin, tree)
    r = admin.get(f"/api/locations/{loc}/download", params={"path": "leak"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "unsafe_path"


@pytest.mark.parametrize("sort", ["name", "size", "mtime"])
@pytest.mark.parametrize("order", ["asc", "desc"])
def test_cursor_pages_match_one_big_listing(db, settings, admin, tmp_path, sort, order):
    root = tmp_path / "many"
    root.mkdir()
    for i in range(57):
        (root / f"f{i:02d}.bin").write_bytes(b"x" * (i % 7))  # repeated sizes test the id tie-break
    for i in range(4):
        (root / f"dir{i}").mkdir()
    loc = make_location(admin, root)
    index_now(admin, db, settings, loc)
    url = f"/api/locations/{loc}/entries"
    everything = admin.get(url, params={"sort": sort, "order": order, "limit": 1000}).json()["items"]
    assert len(everything) == 61 and all(i["kind"] == "dir" for i in everything[:4])
    seen, cursor, cursors = [], None, []
    while True:
        params = {"sort": sort, "order": order, "limit": 10}
        if cursor:
            params["cursor"] = cursor
        page = admin.get(url, params=params).json()
        seen += page["items"]
        cursor = page["next_cursor"]
        if not cursor:
            break
        cursors.append(cursor)
    assert len(cursors) == 6
    assert [i["id"] for i in seen] == [i["id"] for i in everything]
    other = "name" if sort != "name" else "size"
    wrong = admin.get(url, params={"sort": other, "order": order, "cursor": cursors[0]})
    assert wrong.status_code == 400 and wrong.json()["error"]["code"] == "invalid_cursor"
    assert admin.get(url, params={"cursor": "not-a-cursor"}).status_code == 400


def test_jobs_visibility_cancel_and_retry(db, settings, admin, client_for, tree):
    loc = make_location(admin, tree)
    uid = add_user(db, "erin")
    erin = client_for("erin")
    job_id = admin.post(f"/api/locations/{loc}/index").json()["job"]["id"]
    assert erin.get(f"/api/jobs/{job_id}").status_code == 404
    admin.put(f"/api/users/{uid}/grants/{loc}", json={"level": "read"})
    assert erin.get(f"/api/jobs/{job_id}").json()["state"] == "queued"
    assert [j["id"] for j in erin.get("/api/jobs").json()["items"]] == [job_id]
    assert erin.post(f"/api/jobs/{job_id}/cancel").status_code == 403

    r = admin.post(f"/api/jobs/{job_id}/cancel")
    assert r.status_code == 200 and r.json()["state"] == "cancelled"
    assert admin.post(f"/api/jobs/{job_id}/cancel").status_code == 409
    events = [e["message"] for e in admin.get(f"/api/jobs/{job_id}/events").json()["items"]]
    assert events == ["queued", "cancelled before it started"]

    retried = admin.post(f"/api/jobs/{job_id}/retry")
    assert retried.status_code == 202
    assert admin.post(f"/api/jobs/{job_id}/retry").json()["error"]["code"] == "job_running"
    Worker(db, settings).run_until_idle()
    assert admin.get(f"/api/jobs/{retried.json()['id']}").json()["state"] == "succeeded"


def test_user_admin_and_lockout_protection(db, admin, client_for):
    me = admin.get("/api/auth/me").json()["user"]["id"]
    assert admin.patch(f"/api/users/{me}", json={"is_admin": False}).status_code == 409
    r = admin.post("/api/users", json={"username": "frank", "password": "long enough pw"})
    assert r.status_code == 201
    assert admin.post("/api/users", json={"username": "frank", "password": "long enough pw"}).status_code == 409
    assert admin.post("/api/users", json={"username": "Bad Name", "password": "long enough pw"}).status_code == 422
    assert admin.post("/api/users", json={"username": "gina", "password": "short"}).status_code == 422

    frank = client_for("frank", "long enough pw")
    assert frank.get("/api/users").status_code == 403
    assert frank.get("/api/audit").status_code == 403
    assert admin.patch(f"/api/users/{r.json()['id']}", json={"is_active": False}).status_code == 200
    assert frank.get("/api/auth/me").status_code == 401


def test_an_api_token_is_not_the_account(db, client_for):
    """A token is for a script. One that leaked could change the password (and try the
    current one as often as it liked), see and sign out the user's browsers and revoke the
    other tokens and WebDAV passwords: it was the whole account, and for good. What decides
    who can sign in is done from a signed-in browser."""
    add_user(db, "hana")
    browser = client_for("hana")
    made = browser.post("/api/auth/tokens", json={"name": "ci"}).json()
    other = browser.post("/api/auth/tokens", json={"name": "backup"}).json()
    dav = browser.post("/api/auth/tokens", json={"name": "laptop", "scope": "dav"}).json()
    script = TestClient(browser.app, headers={"Authorization": f"Bearer {made['token']}"})
    r = script.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": "a brand new pw"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
    session_id = browser.get("/api/auth/sessions").json()["items"][0]["id"]
    assert script.get("/api/auth/sessions").status_code == 403
    assert script.delete(f"/api/auth/sessions/{session_id}").status_code == 403
    assert script.post("/api/auth/sessions/end-others").status_code == 403
    assert browser.get("/api/auth/me").status_code == 200
    # It knows of itself and of no other token...
    assert [t["id"] for t in script.get("/api/auth/tokens").json()["items"]] == [made["id"]]
    for theirs in (other, dav):
        assert script.delete(f"/api/auth/tokens/{theirs['id']}").status_code == 404
    assert len(browser.get("/api/auth/tokens").json()["items"]) == 3
    # ... and can revoke itself, when the script is done with it.
    assert script.delete(f"/api/auth/tokens/{made['id']}").status_code == 204
    assert script.get("/api/auth/me").status_code == 401
    client_for("hana")  # the password is what it was


def test_odd_addresses_and_numbers_are_answered_not_errors_of_the_server(db, settings, admin, tmp_path):
    """Each of these was answered 500, the pages to anyone: a page address with a NUL in
    it or longer than a file name can be, and an id of thirty digits, which is an integer
    but nothing either database has room for."""
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<html>the app</html>")
    (web / "favicon.ico").write_bytes(b"icon")
    with TestClient(create_app(dataclasses.replace(settings, web_dir=web), db)) as anon:
        for page in ("/%00", "/a%00b", "/s/%00", "/" + "a" * 300, "/files/1/" + "/".join(["d" * 200] * 25)):
            r = anon.get(page)
            assert r.status_code == 200 and r.text == "<html>the app</html>", page
        assert anon.get("/favicon.ico").content == b"icon"  # files beside the page are still served
    big = 10 ** 30
    for method, path in (("GET", f"/api/jobs/{big}"), ("POST", f"/api/jobs/{big}/retry"),
                         ("DELETE", f"/api/auth/tokens/{big}"), ("DELETE", f"/api/auth/sessions/{big}"),
                         ("GET", f"/api/jobs?before_id={big}"), ("GET", f"/api/jobs?location_id={big}"),
                         ("GET", f"/api/locations/{big}"), ("GET", f"/api/users/{big}"),
                         ("PUT", f"/api/users/1/grants/{big}")):
        r = admin.request(method, path, json={"level": "read"} if method == "PUT" else None)
        assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_request", (method, path, r.text)
    # Text with a NUL character in it is nothing PostgreSQL keeps: refused there, and no
    # more than odd text for SQLite. Signing in with such a name is open to anyone.
    nul = "a\x00b"
    refused = 422 if db.dialect == "postgresql" else None
    with TestClient(admin.app) as anon:
        r = anon.post("/api/auth/login", json={"username": nul, "password": PASSWORD})
        assert r.status_code == (refused or 401)
    assert admin.post("/api/auth/tokens", json={"name": nul}).status_code == (refused or 201)
    assert admin.get("/api/audit", params={"username": nul}).status_code == (refused or 200)
    assert admin.get("/api/auth/me").status_code == 200


def test_password_change_signs_out_other_sessions(db, client_for):
    add_user(db, "hana")
    first, second = client_for("hana"), client_for("hana")
    bad = first.post("/api/auth/password", json={"current_password": "wrong one!", "new_password": "a brand new pw"})
    assert bad.status_code == 400
    ok = first.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": "a brand new pw"})
    assert ok.status_code == 204
    assert first.get("/api/auth/me").status_code == 200
    assert second.get("/api/auth/me").status_code == 401
    client_for("hana", "a brand new pw")


def test_audit_log_records_actions(db, settings, admin, client_for, tree):
    loc = make_location(admin, tree)
    admin.post(f"/api/locations/{loc}/index")
    client_for().post("/api/auth/login", json={"username": "admin", "password": "wrong password"})
    items = admin.get("/api/audit").json()["items"]
    actions = [(i["action"], i["outcome"]) for i in items]
    assert ("location.create", "success") in actions
    assert ("location.index", "success") in actions
    assert ("auth.login", "failure") in actions and ("auth.login", "success") in actions
    assert all(i["request_id"] for i in items)
    only = admin.get("/api/audit", params={"action": "location.create"}).json()["items"]
    assert len(only) == 1 and only[0]["details"]["root"] == str(tree)


def test_deleting_a_location_keeps_files(db, settings, admin, tree):
    loc = make_location(admin, tree)
    index_now(admin, db, settings, loc)
    assert admin.delete(f"/api/locations/{loc}").status_code == 204
    assert admin.get(f"/api/locations/{loc}").status_code == 404
    with db.sessions() as s:
        assert s.scalar(select(Entry.id).where(Entry.location_id == loc)) is None
    assert (tree / "a" / "b" / "c" / "three.bin").exists()
