# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Run the Alembic migrations against a Database."""

from __future__ import annotations

import contextlib

from alembic import command
from alembic.config import Config

from .db import Database


def pending(context) -> bool:
    """For the Alembic environments: is the database at another revision than the one asked for?"""
    target = context.get_revision_argument()
    target = set(target) if isinstance(target, (tuple, list)) else ({target} if target else set())
    return set(context.get_context().get_current_heads()) != target


@contextlib.contextmanager
def rows_kept(connection, check: bool = True):
    """For the Alembic environments: wraps a run of migrations, before its transaction begins.

    SQLite cannot change most things about a table in place: the table is made anew, the
    rows are copied and the old table is dropped (Alembic's batch mode). With foreign keys
    on, dropping a table deletes its rows first, and with them go the rows of other tables
    that hang on them: making ``users`` anew deleted every grant and every token, making
    ``locations`` anew the whole index and the trash list. So the keys are off while the
    migrations run. They cannot watch over the rows then: with ``check``, the rows that
    point at a row that is not there are counted before and after, and a run that leaves
    more of them fails saying which.

    Other databases change tables in place: nothing is done for them.
    """
    if connection.dialect.name != "sqlite":
        yield
        return

    def dangling() -> set[tuple]:
        return {tuple(row) for row in connection.exec_driver_sql("PRAGMA foreign_key_check")} if check else set()

    try:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")  # does nothing inside a transaction
        if connection.exec_driver_sql("PRAGMA foreign_keys").scalar():
            raise RuntimeError("foreign keys could not be turned off for the migration")
        before = dangling()
        connection.commit()  # these reads began a transaction for SQLAlchemy; Alembic begins its own
        yield
        left = sorted(dangling() - before, key=str)
        if left:
            sample = ", ".join(f"{table} row {rowid} (to {parent})" for table, rowid, parent, _ in left[:10])
            raise RuntimeError(f"the migration left {len(left)} rows that point at rows that are not there: {sample}")
    finally:
        # Back in the pool, the connection would be handed to a request with the keys still
        # off: it is closed for good, and the next one is made the usual way.
        connection.invalidate()


def alembic_config(db: Database) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", "dirhive:migrations")
    cfg.attributes["engine"] = db.engine
    return cfg


def current_revision(db: Database) -> str | None:
    from alembic.runtime.migration import MigrationContext

    with db.engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def upgrade(db: Database, revision: str = "head") -> None:
    command.upgrade(alembic_config(db), revision)


def plugin_version_table(name: str) -> str:
    return f"alembic_version_{name}"


def plugin_config(db: Database, plugin) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", "dirhive:plugin_migrations")
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("version_locations", str(plugin.migrations))
    cfg.attributes["engine"] = db.engine
    cfg.attributes["metadata"] = plugin.metadata
    cfg.attributes["version_table"] = plugin_version_table(plugin.name)
    return cfg


def plugin_revision(db: Database, plugin) -> str | None:
    from alembic.runtime.migration import MigrationContext

    with db.engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"version_table": plugin_version_table(plugin.name)})
        return ctx.get_current_revision()


def upgrade_plugins(db: Database, plugins) -> list[tuple[str, str | None, str | None]]:
    """Upgrade the tables of every plugin that has migrations: (name, before, after)."""
    done = []
    for plugin in plugins:
        if plugin.migrations is None:
            continue
        before = plugin_revision(db, plugin)
        command.upgrade(plugin_config(db, plugin), "heads")
        done.append((plugin.name, before, plugin_revision(db, plugin)))
    return done
