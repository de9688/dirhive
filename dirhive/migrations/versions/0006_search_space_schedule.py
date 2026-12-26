# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors

"""indexes for search and space analysis; time of the last full index run

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-19
"""
from alembic import op
import sqlalchemy as sa

from dirhive.types import UTCDateTime

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("locations") as batch:
        batch.add_column(sa.Column("last_full_indexed_at", UTCDateTime(), nullable=True))
    # Every index run so far was a full one.
    op.execute("UPDATE locations SET last_full_indexed_at = last_indexed_at")
    op.create_index("ix_entries_location_name", "entries",
                    ["location_id", "name", "id", "kind", "ext", "size", "mtime_ns"])
    op.create_index("ix_entries_location_size", "entries", ["location_id", "kind", "size", "mtime_ns", "ext"])
    op.create_index("ix_entries_location_mtime", "entries", ["location_id", "kind", "mtime_ns", "size", "ext"])


def downgrade() -> None:
    op.drop_index("ix_entries_location_mtime", table_name="entries")
    op.drop_index("ix_entries_location_size", table_name="entries")
    op.drop_index("ix_entries_location_name", table_name="entries")
    with op.batch_alter_table("locations") as batch:
        batch.drop_column("last_full_indexed_at")
