# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors

"""plugin permissions given to users

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-18
"""
from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_permissions",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("permission", sa.String(96), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE",
                                name=op.f("fk_user_permissions_user_id_users")),
        sa.PrimaryKeyConstraint("user_id", "permission", name=op.f("pk_user_permissions")),
    )


def downgrade() -> None:
    op.drop_table("user_permissions")
