# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Alembic environment for plugin tables: each plugin has its own version table."""

from alembic import context

from dirhive.migrate import pending, rows_kept

config = context.config


def run_online() -> None:
    engine = config.attributes["engine"]
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=config.attributes.get("metadata"),
            version_table=config.attributes["version_table"],
            render_as_batch=connection.dialect.name == "sqlite",
            compare_type=True,
        )
        with rows_kept(connection, check=pending(context)), context.begin_transaction():
            context.run_migrations()


run_online()
