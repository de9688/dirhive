# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Database engine and sessions. SQLite by default; PostgreSQL through psycopg."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.dialects.sqlite.base import SQLiteCompiler
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import sessionmaker


class _SQLiteCompiler(SQLiteCompiler):
    """Renders ``select().with_hint(table, "INDEXED BY ix_name", "sqlite")`` after the table
    name, which SQLAlchemy's own SQLite compiler leaves out. Searches use it to pick an index
    SQLite cannot choose well by itself (see dirhive.search)."""

    def get_from_hint_text(self, table, text):
        return text


class Database:
    def __init__(self, url: str | URL, *, echo: bool = False):
        self.url = make_url(url)
        self.dialect = self.url.get_backend_name()
        if self.dialect == "sqlite":
            database = self.url.database or ""
            if not database or database == ":memory:":
                raise ValueError("DirHive needs a SQLite file; in-memory databases are not supported")
            Path(database).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with contextlib.suppress(FileExistsError):
                # An empty file is an empty database; made here so that only we can read it
                # (SQLite gives its journal files the same permissions).
                os.close(os.open(database, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            # As many connections as PostgreSQL gets below: one for each thread that answers
            # requests (forty) or runs a job. The default of five and ten more was fewer.
            self.engine = create_engine(
                self.url,
                echo=echo,
                connect_args={"timeout": 30, "check_same_thread": False},
                pool_size=10,
                max_overflow=30,
            )
            event.listen(self.engine, "connect", _sqlite_on_connect)
            self.engine.dialect.statement_compiler = _SQLiteCompiler
        else:
            self.engine = create_engine(
                self.url, echo=echo, pool_pre_ping=True, pool_size=10, max_overflow=30
            )
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    def url_string(self) -> str:
        return self.url.render_as_string(hide_password=False)

    def dispose(self) -> None:
        self.engine.dispose()


def _sqlite_on_connect(dbapi_conn, _record) -> None:
    cur = dbapi_conn.cursor()
    try:
        # WAL lets the API keep reading while the indexer writes.
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=30000")
    finally:
        cur.close()
