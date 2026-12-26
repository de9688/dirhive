# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors

"""trash items

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-18
"""
from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

BigId = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
PathText = sa.Text().with_variant(sa.Text(collation="C"), "postgresql")
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "trash_items",
        sa.Column("id", BigId, nullable=False),
        sa.Column("location_id", sa.Integer(), nullable=False),
        sa.Column("original_path", PathText, nullable=False),
        sa.Column("trash_path", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("files", sa.BigInteger(), nullable=False),
        sa.Column("deleted_by", sa.Integer(), nullable=True),
        sa.Column("deleted_at", TS, nullable=False),
        sa.ForeignKeyConstraint(["deleted_by"], ["users.id"], ondelete="SET NULL",
                                name=op.f("fk_trash_items_deleted_by_users")),
        sa.ForeignKeyConstraint(["location_id"], ["locations.id"], ondelete="CASCADE",
                                name=op.f("fk_trash_items_location_id_locations")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trash_items")),
    )
    op.create_index("ix_trash_items_location", "trash_items", ["location_id", "deleted_at"])


def downgrade() -> None:
    op.drop_table("trash_items")
