# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors

"""saved text tool settings

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-19
"""
from alembic import op
import sqlalchemy as sa

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "text_presets",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("tool", sa.String(16), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("values", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE",
                                name=op.f("fk_text_presets_user_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_text_presets")),
        sa.UniqueConstraint("user_id", "tool", "name", name=op.f("uq_text_presets_user_id")),
    )


def downgrade() -> None:
    op.drop_table("text_presets")
