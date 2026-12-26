# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors

"""content hashes for finding duplicate files

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-18
"""
from alembic import op
import sqlalchemy as sa

from dirhive.types import UTCDateTime

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

BigId = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "content_hashes",
        sa.Column("entry_id", BigId, nullable=False),
        sa.Column("location_id", sa.Integer(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("mtime_ns", sa.BigInteger(), nullable=False),
        sa.Column("inode", sa.BigInteger(), nullable=False),
        sa.Column("quick", sa.String(32), nullable=False),
        sa.Column("full", sa.String(64), nullable=True),
        sa.Column("hashed_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["entry_id"], ["entries.id"], ondelete="CASCADE",
                                name=op.f("fk_content_hashes_entry_id_entries")),
        sa.ForeignKeyConstraint(["location_id"], ["locations.id"], ondelete="CASCADE",
                                name=op.f("fk_content_hashes_location_id_locations")),
        sa.PrimaryKeyConstraint("entry_id", name=op.f("pk_content_hashes")),
    )
    op.create_index("ix_content_hashes_location_full", "content_hashes", ["location_id", "full"])


def downgrade() -> None:
    op.drop_index("ix_content_hashes_location_full", table_name="content_hashes")
    op.drop_table("content_hashes")
