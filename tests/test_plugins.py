# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""The plugin interface, exercised with the example plugin in examples/dirhive-example."""

import dataclasses
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from alembic import command
from sqlalchemy import inspect, text

from dirhive import events, jobs, plugins
from dirhive.api import create_app
from dirhive.jobs import Worker
from dirhive.migrate import plugin_config, plugin_revision, upgrade_plugins

from conftest import PASSWORD, add_user

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "examples" / "dirhive-example"))
import dirhive_example


def _drop_plugin_tables(db):
    with db.engine.begin() as conn:
        for table in ("example_changes", "example_reports", "alembic_version_example"):
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))


@pytest.fixture
def plugged(db, settings, tree):
    plugins.reset()
    _drop_plugin_tables(db)
    plugins.load(settings, db, found=[dirhive_example.plugin])
    upgrade_plugins(db, plugins.loaded())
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
    plugins.reset()
    _drop_plugin_tables(db)


def test_the_example_plugin_registers_every_part(db, plugged):
    admin, _loc, _ = plugged
    items = admin.get("/api/plugins").json()["items"]
    assert [p["name"] for p in items] == ["example"]
    example = items[0]
    assert example["pages"] == [{"id": "types", "title": {"en": "File types", "zh": "文件类型"},
                                 "icon": "list", "module_url": "/plugins/example/page.js"}]
    assert example["permissions"][0]["name"] == "example.reports"
    page = admin.get("/plugins/example/page.js")
    assert page.status_code == 200 and "javascript" in page.headers["content-type"]
    assert "export function mount" in page.text
    assert admin.get("/plugins/example/nope.js").status_code == 404
    assert "example.report" in jobs.registered_handlers()
    assert set(inspect(db.engine).get_table_names()) >= {"example_reports", "example_changes",
                                                          "alembic_version_example"}
    assert plugin_revision(db, plugins.get("example")) == "example_0001"
    assert upgrade_plugins(db, plugins.loaded()) == [("example", "example_0001", "example_0001")]


def test_jobs_events_and_tables(db, settings, plugged, tree):
    admin, loc, _ = plugged
    finished = []
    handler = lambda event, data: finished.append(data)  # noqa: E731
    events.on("job.finished", handler)
    try:
        admin.put(f"/api/locations/{loc}/upload", params={"path": "a/new.bin"}, content=b"n" * 50)
        admin.post(f"/api/locations/{loc}/folders", json={"path": "made"})
        admin.post(f"/api/locations/{loc}/rename", json={"path": "made", "name": "renamed"})
        admin.post(f"/api/locations/{loc}/trash", json={"paths": ["renamed"]})
        changes = admin.get("/api/plugins/example/changes", params={"location_id": loc}).json()["items"]
        assert [(c["event"], c["path"]) for c in changes] == [
            ("file.removed", "renamed"), ("file.moved", "renamed"), ("file.created", "made"),
            ("file.created", "a/new.bin")]

        assert admin.get("/api/plugins/example/reports/latest",
                         params={"location_id": loc}).json() == {"report": None}
        job = admin.post("/api/plugins/example/reports", json={"location_id": loc}).json()
        assert job["kind"] == "example.report"
        Worker(db, settings).run_until_idle()
        assert admin.get(f"/api/jobs/{job['id']}").json()["state"] == "succeeded"
        rows = admin.get("/api/plugins/example/reports/latest",
                         params={"location_id": loc}).json()["report"]["rows"]
        assert rows[0] == {"ext": "bin", "files": 4, "bytes": 650}
        assert {"ext": "txt", "files": 2, "bytes": 50} in rows  # top.txt and d/four.TXT
        assert finished[-1] == {"job_id": job["id"], "kind": "example.report", "state": "succeeded",
                                "location_id": loc}
    finally:
        events.off(handler)


def test_plugin_permissions(db, plugged, tree):
    admin, loc, login = plugged
    uid = add_user(db, "bob")
    admin.put(f"/api/users/{uid}/grants/{loc}", json={"level": "read"})
    bob = login("bob")
    assert bob.get("/api/plugins").json()["items"][0]["pages"] == []  # the page needs the permission
    r = bob.get("/api/plugins/example/changes", params={"location_id": loc})
    assert r.status_code == 403 and "example.reports" in r.json()["error"]["message"]

    bad = admin.patch(f"/api/users/{uid}", json={"permissions": ["example.nope"]})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "unknown_permission"
    r = admin.patch(f"/api/users/{uid}", json={"permissions": ["example.reports"]})
    assert r.status_code == 200 and r.json()["permissions"] == ["example.reports"]
    again = admin.patch(f"/api/users/{uid}", json={"permissions": ["example.reports"]})  # no change
    assert again.status_code == 200 and again.json()["permissions"] == ["example.reports"]
    # Permissions of plugins that are not enabled now are kept.
    with db.sessions() as s:
        s.execute(text("INSERT INTO user_permissions (user_id, permission) VALUES (:u, 'gone.thing')"),
                  {"u": uid})
        s.commit()
    assert admin.patch(f"/api/users/{uid}", json={"permissions": []}).json()["permissions"] == ["gone.thing"]
    admin.patch(f"/api/users/{uid}", json={"permissions": ["example.reports"]})
    log = admin.get("/api/audit", params={"action": "user.update"}).json()["items"][0]
    assert log["details"]["permissions"] == {"added": ["example.reports"], "removed": []}
    assert bob.get("/api/auth/me").json()["user"]["permissions"] == ["example.reports", "gone.thing"]
    assert len(bob.get("/api/plugins").json()["items"][0]["pages"]) == 1
    assert bob.get("/api/plugins/example/changes", params={"location_id": loc}).status_code == 200
    # The permission does not open locations the user cannot read.
    other_root = tree.parent / "other"
    other_root.mkdir()
    other = admin.post("/api/locations", json={"name": "other", "root": str(other_root)}).json()["id"]
    assert bob.get("/api/plugins/example/changes", params={"location_id": other}).status_code == 404
    assert admin.patch(f"/api/users/{uid}", json={"permissions": []}).json()["permissions"] == ["gone.thing"]
    assert bob.get("/api/plugins/example/changes", params={"location_id": loc}).status_code == 403


def test_a_failing_event_handler_does_not_break_the_operation(plugged):
    admin, loc, _ = plugged

    def broken(event, data):
        raise RuntimeError("boom")

    events.on("file.created", broken)
    try:
        r = admin.post(f"/api/locations/{loc}/folders", json={"path": "still-works"})
        assert r.status_code == 201
    finally:
        events.off(broken)


class _Fake:
    def __init__(self, name="fake", requires="", fail=False):
        self.name, self.requires, self.fail = name, requires, fail
        self.version = "1"

    def setup(self, ctx):
        ctx.add_job("thing", lambda ctx, params: {})
        if self.fail:
            raise RuntimeError("setup failed")


def test_incompatible_invalid_and_failing_plugins_are_refused(settings, db):
    plugins.reset()
    try:
        with pytest.raises(plugins.PluginError, match="needs DirHive"):
            plugins.load(settings, db, found=[_Fake(requires=">=99")])
        with pytest.raises(plugins.PluginError, match="invalid plugin name"):
            plugins.load(settings, db, found=[_Fake(name="Bad-Name")])
        with pytest.raises(RuntimeError):
            plugins.load(settings, db, found=[_Fake(fail=True)])
        assert "fake.thing" not in jobs.registered_handlers()  # undone
        assert plugins.loaded() == []
    finally:
        plugins.reset()


def test_installed_plugins_load_only_when_enabled(settings, db, monkeypatch):
    class EntryPoint:
        name = "example"

        def load(self):
            return dirhive_example.plugin

    monkeypatch.setattr(plugins, "discover", lambda: {"example": EntryPoint()})
    plugins.reset()
    try:
        assert plugins.load(settings, db) == []  # DIRHIVE_PLUGINS is empty
        assert [p.name for p in plugins.load(dataclasses.replace(settings, plugins=("other",)), db)] == []
        assert [p.name for p in plugins.load(dataclasses.replace(settings, plugins=("*",)), db)] == ["example"]
    finally:
        plugins.reset()
    assert "example.report" not in jobs.registered_handlers()


def test_plugin_settings_come_from_the_environment(tmp_path):
    from dirhive.config import Settings

    s = Settings.from_env({"DIRHIVE_DATA_DIR": str(tmp_path), "DIRHIVE_PLUGINS": "example, other",
                           "DIRHIVE_PLUGIN_EXAMPLE_COLOR": "blue"})
    assert s.plugins == ("example", "other")
    loaded = plugins.LoadedPlugin(name="example", version="1", title={}, obj=None)
    assert plugins.PluginContext(loaded, s).settings == {"color": "blue"}


_REVISION = """
import sqlalchemy as sa
from alembic import op

revision = {revision!r}
down_revision = {down!r}


def upgrade():
{body}
"""


def test_a_plugins_migration_that_makes_a_table_anew_keeps_what_hangs_on_it(db, tmp_path):
    """As for DirHive's own tables: on SQLite, a table of a plugin that is made anew took the
    rows of its other tables that hang on it."""
    from types import SimpleNamespace

    (tmp_path / "keeps_0001.py").write_text(_REVISION.format(revision="keeps_0001", down=None, body="""
    op.create_table("keeps_owners", sa.Column("id", sa.Integer, primary_key=True), sa.Column("name", sa.String(20)))
    op.create_table("keeps_things", sa.Column("id", sa.Integer, primary_key=True),
                    sa.Column("owner_id", sa.Integer, sa.ForeignKey("keeps_owners.id", ondelete="CASCADE")))
"""))
    (tmp_path / "keeps_0002.py").write_text(_REVISION.format(revision="keeps_0002", down="keeps_0001", body="""
    with op.batch_alter_table("keeps_owners") as batch:
        batch.alter_column("name", type_=sa.String(40))
"""))
    plugin = SimpleNamespace(name="keeps", migrations=tmp_path, metadata=None)
    tables = ("keeps_things", "keeps_owners", "alembic_version_keeps")
    try:
        command.upgrade(plugin_config(db, plugin), "keeps_0001")
        with db.engine.begin() as conn:
            conn.execute(text("INSERT INTO keeps_owners (id, name) VALUES (1, 'ann')"))
            conn.execute(text("INSERT INTO keeps_things (id, owner_id) VALUES (1, 1)"))
        assert upgrade_plugins(db, [plugin]) == [("keeps", "keeps_0001", "keeps_0002")]
        with db.engine.connect() as conn:
            assert conn.execute(text("SELECT owner_id FROM keeps_things")).all() == [(1,)]
    finally:
        with db.engine.begin() as conn:
            for table in tables:
                conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
