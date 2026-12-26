# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors

"""favourites and recently opened files

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-19
"""
from alembic import op
import sqlalchemy as sa

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)
PathText = sa.Text().with_variant(sa.Text(collation="C"), "postgresql")


def _table(name: str, time_column: str) -> None:
    op.create_table(
        name,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("location_id", sa.Integer(), nullable=False),
        sa.Column("path", PathText, nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column(time_column, TS, nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE",
                                name=op.f(f"fk_{name}_user_id_users")),
        sa.ForeignKeyConstraint(["location_id"], ["locations.id"], ondelete="CASCADE",
                                name=op.f(f"fk_{name}_location_id_locations")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{name}")),
        sa.UniqueConstraint("user_id", "location_id", "path", name=op.f(f"uq_{name}_user_id")),
    )
    op.create_index(f"ix_{name}_location_path", name, ["location_id", "path"])


def upgrade() -> None:
    _table("favorites", "created_at")
    _table("recent_items", "opened_at")
    op.create_index("ix_recent_items_user_opened", "recent_items", ["user_id", "opened_at"])


def downgrade() -> None:
    op.drop_table("recent_items")
    op.drop_table("favorites")
