# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect

from dirhive.migrate import upgrade
from dirhive.models import Base


def test_migrations_build_exactly_the_model_schema(db):
    Base.metadata.drop_all(db.engine)
    upgrade(db)
    with db.engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        assert compare_metadata(context, Base.metadata) == []
        partial = [i for i in inspect(conn).get_indexes("jobs") if i["name"] == "uq_jobs_running_key"]
        assert partial and partial[0]["unique"]
    upgrade(db)  # running it again is harmless
