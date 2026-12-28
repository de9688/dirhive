# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Every database test runs on SQLite, and on PostgreSQL too when DIRHIVE_TEST_PG_URL is set.

The PostgreSQL database is emptied before and after each test: point it at a throwaway database.
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from dirhive.config import Settings
from dirhive.db import Database
from dirhive.models import Base, Location, User
from dirhive.security import hash_password

# The tests make their own settings. What this machine sets for a DirHive of its own (the
# Docker image sets DIRHIVE_ALLOWED_ROOTS and DIRHIVE_DATA_DIR) would reach every test that
# runs a command or starts the app from the environment, and change what it does.
for _name in [n for n in os.environ if n.startswith("DIRHIVE_") and not n.startswith("DIRHIVE_TEST_")]:
    del os.environ[_name]

PG_URL = os.environ.get("DIRHIVE_TEST_PG_URL")
BACKENDS = ["sqlite"] + (["postgresql"] if PG_URL else [])
PASSWORD = "correct horse battery"


def _reset_pg(database: Database) -> None:
    Base.metadata.drop_all(database.engine)
    with database.engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS alembic_version"))


@pytest.fixture(params=BACKENDS)
def db(request, tmp_path):
    if request.param == "sqlite":
        database = Database(f"sqlite:///{tmp_path / 'db' / 'test.db'}")
    else:
        database = Database(PG_URL)
        _reset_pg(database)
    Base.metadata.create_all(database.engine)
    yield database
    if request.param == "postgresql":
        _reset_pg(database)
    database.dispose()


@pytest.fixture
def settings(db, tmp_path):
    return Settings(data_dir=tmp_path / "data", database_url=db.url_string(), cookie_secure=False,
                    login_max_failures=3, job_lease_seconds=30)


@pytest.fixture
def tree(tmp_path):
    """root/ with a/one.bin, a/b/two.bin, a/b/c/three.bin, d/four.TXT and top.txt (650 bytes)."""
    root = tmp_path / "root"
    for folder in ("a/b/c", "d"):
        (root / folder).mkdir(parents=True)
    for path, size in {"top.txt": 10, "a/one.bin": 100, "a/b/two.bin": 200,
                       "a/b/c/three.bin": 300, "d/four.TXT": 40}.items():
        (root / path).write_bytes(b"x" * size)
    return root


def add_user(db, username, *, admin=False, password=PASSWORD, active=True) -> int:
    with db.sessions() as s:
        user = User(username=username, password_hash=hash_password(password), is_admin=admin,
                    is_active=active)
        s.add(user)
        s.commit()
        return user.id


def add_location(db, root, name="test") -> int:
    with db.sessions() as s:
        location = Location(name=name, kind="local", root=str(root), options={"one_filesystem": True})
        s.add(location)
        s.commit()
        return location.id
