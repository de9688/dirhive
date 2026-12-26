# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors

"""example plugin tables

Revision ID: example_0001
Revises:
Create Date: 2026-12-18
"""
from alembic import op
import sqlalchemy as sa

revision = "example_0001"
down_revision = None
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "example_reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("location_id", sa.Integer(), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("rows", sa.JSON(), nullable=False),
    )
    op.create_index("ix_example_reports_location_id", "example_reports", ["location_id"])
    op.create_table(
        "example_changes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("at", TS, nullable=False),
        sa.Column("event", sa.String(32), nullable=False),
        sa.Column("location_id", sa.Integer(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
    )
    op.create_index("ix_example_changes_location_id", "example_changes", ["location_id"])


def downgrade() -> None:
    op.drop_table("example_changes")
    op.drop_table("example_reports")
