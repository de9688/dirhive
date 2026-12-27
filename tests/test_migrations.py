# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import MetaData, event, func, inspect, select, text

from dirhive.migrate import alembic_config, rows_kept, upgrade
from dirhive.models import ApiToken, AuditEvent, Base, Entry, Grant, Location, Share, TrashItem, User
from dirhive.types import utcnow


def test_migrations_build_exactly_the_model_schema(db):
    Base.metadata.drop_all(db.engine)
    upgrade(db)
    with db.engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        assert compare_metadata(context, Base.metadata) == []
        partial = [i for i in inspect(conn).get_indexes("jobs") if i["name"] == "uq_jobs_running_key"]
        assert partial and partial[0]["unique"]
    upgrade(db)  # running it again is harmless


def test_links_of_what_is_gone_are_marked_so_when_the_schema_learns_of_it(db):
    """Before 0012 a link whose file or folder was gone came back for whatever was put at
    its path later. Links that are in that state when the schema is brought up to date
    must not."""
    Base.metadata.drop_all(db.engine)
    upgrade(db, "0011")
    old = MetaData()
    old.reflect(db.engine)
    now = datetime(2026, 12, 1, tzinfo=UTC)
    if db.dialect == "sqlite":
        now = now.replace(tzinfo=None)
    with db.engine.begin() as conn:
        user = conn.execute(old.tables["users"].insert().values(
            username="ann", display_name="", password_hash="x", is_admin=False, is_active=True,
            created_at=now, password_changed_at=now).returning(old.tables["users"].c.id)).scalar_one()
        indexed, never = (conn.execute(old.tables["locations"].insert().values(
            name=name, kind="local", root=f"/srv/{name}", options={}, enabled=True, created_at=now)
            .returning(old.tables["locations"].c.id)).scalar_one() for name in ("indexed", "never"))
        for path, kind in (("", "dir"), ("kept", "dir"), ("f.txt", "file"), ("was a folder", "file")):
            conn.execute(old.tables["entries"].insert().values(
                location_id=indexed, path=path, name=path, ext="", kind=kind, sort_group=0 if kind == "dir" else 1,
                size=0, tree_files=0, tree_dirs=0, mtime_ns=0, ctime_ns=0, dev=1, inode=1, nlink=1, mode=0,
                indexed_at=now))
        links = [(indexed, "kept", True), (indexed, "f.txt", False), (indexed, "", True),
                 (indexed, "gone", True), (indexed, "kept/gone.txt", False), (indexed, "was a folder", True),
                 (never, "anything", True)]
        for n, (location, path, is_dir) in enumerate(links):
            conn.execute(old.tables["shares"].insert().values(
                token=f"token-{n:02d}", location_id=location, path=path, kind="download", is_dir=is_dir,
                created_by=user, created_at=now, updated_at=now, downloads=0, uploaded_bytes=0, uploads=0, note=""))
    upgrade(db)
    with db.sessions() as s:
        rows = {(location, path): lost for location, path, lost in
                s.execute(select(Share.location_id, Share.path, Share.lost_at))}
    assert {key for key, lost in rows.items() if lost is not None} == {
        (indexed, "gone"), (indexed, "kept/gone.txt"), (indexed, "was a folder")}
    lost = rows[indexed, "gone"]
    assert lost.tzinfo is not None and abs((datetime.now(UTC) - lost).total_seconds()) < 300


def test_attempts_of_the_last_day_keep_counting_when_the_schema_learns_what_they_count_by(db):
    """0013 gives audit events what limits count them by. The events limits still look at
    get it (each address by itself, as until now), so that someone guessing does not start
    from nothing when the server is upgraded; the rest of a log of any size is left alone."""
    Base.metadata.drop_all(db.engine)
    upgrade(db, "0012")
    old = MetaData()
    old.reflect(db.engine)
    now = datetime.now(UTC)
    if db.dialect == "sqlite":
        now = now.replace(tzinfo=None)
    with db.engine.begin() as conn:
        for age, ip in ((timedelta(minutes=5), "198.51.100.7"), (timedelta(hours=20), "2001:db8:1:2::9"),
                        (timedelta(days=3), "203.0.113.9")):
            conn.execute(old.tables["audit_events"].insert().values(
                created_at=now - age, username="carol", action="auth.login", outcome="failure", target_type="",
                target_id="", ip=ip, request_id="", details={}))
    upgrade(db)
    with db.sessions() as s:
        assert dict(s.execute(select(AuditEvent.ip, AuditEvent.source)).all()) == {
            "198.51.100.7": "198.51.100.7", "2001:db8:1:2::9": "2001:db8:1:2::9", "203.0.113.9": ""}
    with db.engine.connect() as conn:
        names = {i["name"] for i in inspect(conn).get_indexes("audit_events")}
    assert "ix_audit_action_source" in names and "ix_audit_action_ip" not in names


HANGING = (User, Location, Grant, ApiToken, Entry, TrashItem)


def _rows_that_hang_on_each_other(db) -> None:
    with db.sessions() as s:
        user = User(username="ann", password_hash="x")
        location = Location(name="media", kind="local", root="/srv/media", options={})
        s.add_all([user, location])
        s.flush()
        s.add_all([
            Grant(user_id=user.id, location_id=location.id, level="manage"),
            ApiToken(user_id=user.id, name="script", prefix="dh_", token_hash="h"),
            Entry(location_id=location.id, path="", name="", ext="", kind="dir", sort_group=0, size=0, tree_files=0,
                  tree_dirs=0, mtime_ns=0, ctime_ns=0, dev=1, inode=1, nlink=1, mode=0, indexed_at=utcnow()),
            TrashItem(location_id=location.id, original_path="a", trash_path=".dirhive/trash/x/a", kind="file",
                      deleted_by=user.id),
        ])
        s.commit()


def _counts(db) -> list[int]:
    with db.engine.connect() as conn:
        return [conn.execute(select(func.count()).select_from(text(model.__tablename__))).scalar() for model in HANGING]


def test_making_a_table_anew_does_not_take_the_rows_that_hang_on_it(db):
    """SQLite changes a table by making a new one and dropping the old. With foreign keys
    on, the drop deleted the old table's rows and, with them, what hangs on them in other
    tables: going back to 0005 makes ``users`` and ``locations`` anew, and took every grant
    and token, the index and the trash list. So would an upgrade that changes those tables."""
    Base.metadata.drop_all(db.engine)
    upgrade(db)
    _rows_that_hang_on_each_other(db)
    command.downgrade(alembic_config(db), "0005")
    assert _counts(db) == [1] * len(HANGING)
    upgrade(db)
    assert _counts(db) == [1] * len(HANGING)
    # Every start of the server comes by here. With nothing to migrate, the rows are not gone
    # through: that reads the whole index.
    statements = []

    def note(conn, cursor, statement, *more):
        statements.append(statement)

    event.listen(db.engine, "before_cursor_execute", note)
    upgrade(db)
    event.remove(db.engine, "before_cursor_execute", note)
    assert statements and not [s for s in statements if "foreign_key_check" in s]
    # The keys are on again for whoever uses the database next: what hangs on a row goes with it.
    for _connection in range(3):
        with db.sessions() as s:
            assert db.dialect != "sqlite" or s.execute(text("PRAGMA foreign_keys")).scalar() == 1
    with db.sessions() as s:
        s.execute(text("DELETE FROM users"))
        s.commit()
    assert _counts(db) == [0, 1, 0, 0, 1, 1]


def test_a_migration_that_leaves_rows_pointing_at_nothing_fails(db):
    """With the keys off, nothing keeps a migration from leaving such rows: they are looked
    for when it is done (not those that were there before: they are not its doing)."""
    if db.dialect != "sqlite":
        pytest.skip("only SQLite runs its migrations with foreign keys off")
    _rows_that_hang_on_each_other(db)
    with db.engine.connect() as conn, rows_kept(conn):
        conn.execute(text("DELETE FROM api_tokens"))  # a change that leaves nothing hanging
        conn.commit()
    said = r"left 2 rows that point at rows that are not there: .*grants row 1 \(to users\)"
    with pytest.raises(RuntimeError, match=said), db.engine.connect() as conn, rows_kept(conn):
        conn.execute(text("DELETE FROM users"))  # no cascade: the grant and the trash item still name the user
        conn.commit()
    with db.engine.connect() as conn, rows_kept(conn):  # those two were there before
        conn.execute(text("UPDATE locations SET name = 'films'"))
        conn.commit()
    with db.engine.connect() as conn, rows_kept(conn, check=False):  # nothing to migrate: nothing is looked for
        conn.execute(text("DELETE FROM locations"))
        conn.commit()
    with db.engine.connect() as conn:
        conn.execute(text("UPDATE users SET username = 'bob'"))  # in a transaction, the keys stay on
        with pytest.raises(RuntimeError, match="could not be turned off"), rows_kept(conn):
            pytest.fail("the migration would run with the keys on")
    with db.sessions() as s:
        assert s.execute(text("PRAGMA foreign_keys")).scalar() == 1
