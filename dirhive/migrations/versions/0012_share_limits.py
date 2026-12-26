# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors

"""share links: how many files one collects; when what one shared went away

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-26
"""
from datetime import UTC, datetime

from alembic import op
import sqlalchemy as sa

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    with op.batch_alter_table("shares") as batch:
        batch.add_column(sa.Column("max_uploads", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("lost_at", TS, nullable=True))
    # A link whose file or folder is not in the index now is of something that went away
    # before: it must not come to be the link of whatever is put at its path later. Where a
    # location has no index at all (never indexed, or dropped), nothing can be told.
    shares = sa.table("shares", sa.column("location_id"), sa.column("path"), sa.column("is_dir", sa.Boolean()),
                      sa.column("lost_at", TS))
    entries = sa.table("entries", sa.column("location_id"), sa.column("path"), sa.column("kind"))
    root = entries.alias("root")
    indexed = sa.exists().where(root.c.location_id == shares.c.location_id, root.c.path == "")
    there = sa.exists().where(
        entries.c.location_id == shares.c.location_id, entries.c.path == shares.c.path,
        sa.or_(sa.and_(entries.c.kind == "dir", shares.c.is_dir.is_(sa.true())),
               sa.and_(entries.c.kind == "file", shares.c.is_dir.is_(sa.false()))))
    now = datetime.now(UTC)
    if op.get_bind().dialect.name == "sqlite":
        now = now.replace(tzinfo=None)  # stored as naive UTC there
    op.execute(shares.update().where(indexed, sa.not_(there)).values(lost_at=now))


def downgrade() -> None:
    with op.batch_alter_table("shares") as batch:
        batch.drop_column("lost_at")
        batch.drop_column("max_uploads")
