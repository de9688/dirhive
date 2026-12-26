# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors

"""webdav: locks, and what each API token is for

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-19
"""
from alembic import op
import sqlalchemy as sa

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)
PathText = sa.Text().with_variant(sa.Text(collation="C"), "postgresql")


def upgrade() -> None:
    with op.batch_alter_table("api_tokens") as batch:
        batch.add_column(sa.Column("scope", sa.String(16), nullable=False, server_default="api"))
    op.create_table(
        "dav_locks",
        sa.Column("token", sa.String(80), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("location_id", sa.Integer(), nullable=False),
        sa.Column("path", PathText, nullable=False),
        sa.Column("infinite", sa.Boolean(), nullable=False),
        sa.Column("exclusive", sa.Boolean(), nullable=False),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("expires_at", TS, nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE",
                                name=op.f("fk_dav_locks_user_id_users")),
        sa.ForeignKeyConstraint(["location_id"], ["locations.id"], ondelete="CASCADE",
                                name=op.f("fk_dav_locks_location_id_locations")),
        sa.PrimaryKeyConstraint("token", name=op.f("pk_dav_locks")),
    )
    op.create_index(op.f("ix_dav_locks_user_id"), "dav_locks", ["user_id"])
    op.create_index(op.f("ix_dav_locks_expires_at"), "dav_locks", ["expires_at"])
    op.create_index("ix_dav_locks_location_path", "dav_locks", ["location_id", "path"])


def downgrade() -> None:
    op.drop_table("dav_locks")
    with op.batch_alter_table("api_tokens") as batch:
        batch.drop_column("scope")
