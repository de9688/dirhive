# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors

"""audit events: what the limits on attempts count an address by

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-27
"""
from datetime import UTC, datetime, timedelta

from alembic import op
import sqlalchemy as sa

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    with op.batch_alter_table("audit_events") as batch:
        batch.add_column(sa.Column("source", sa.String(64), nullable=False, server_default=""))
    # Limits look back a day at most. The events of that day keep counting, each address by
    # itself as it did until now; older ones are never looked at again and stay as they are,
    # so that a log of any size is brought up to date in a moment.
    events = sa.table("audit_events", sa.column("ip"), sa.column("source"), sa.column("created_at", TS))
    since = datetime.now(UTC) - timedelta(days=1)
    if op.get_bind().dialect.name == "sqlite":
        since = since.replace(tzinfo=None)  # stored as naive UTC there
    op.execute(events.update().where(events.c.created_at >= since).values(source=events.c.ip))
    op.drop_index("ix_audit_action_ip", table_name="audit_events")
    op.create_index("ix_audit_action_source", "audit_events", ["action", "source", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_audit_action_source", table_name="audit_events")
    op.create_index("ix_audit_action_ip", "audit_events", ["action", "ip", "created_at"])
    with op.batch_alter_table("audit_events") as batch:
        batch.drop_column("source")
