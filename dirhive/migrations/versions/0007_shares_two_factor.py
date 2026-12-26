# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors

"""share links; two-step sign-in; when and where each signed-in browser was last seen

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-19
"""
from alembic import op
import sqlalchemy as sa

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

PathText = sa.Text().with_variant(sa.Text(collation="C"), "postgresql")
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("totp_secret", sa.String(64), nullable=True))
        batch.add_column(sa.Column("totp_enabled_at", TS, nullable=True))
        batch.add_column(sa.Column("totp_last_step", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("recovery_codes", sa.JSON(none_as_null=True), nullable=True))
    with op.batch_alter_table("auth_sessions") as batch:
        batch.add_column(sa.Column("last_seen_at", TS, nullable=True))
        batch.add_column(sa.Column("last_ip", sa.String(64), nullable=False, server_default=""))

    op.create_table(
        "shares",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("token", sa.String(64), nullable=False),
        sa.Column("location_id", sa.Integer(), nullable=False),
        sa.Column("path", PathText, nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("is_dir", sa.Boolean(), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("expires_at", TS, nullable=True),
        sa.Column("password_hash", sa.String(255), nullable=True),
        sa.Column("max_downloads", sa.Integer(), nullable=True),
        sa.Column("downloads", sa.Integer(), nullable=False),
        sa.Column("upload_limit_bytes", sa.BigInteger(), nullable=True),
        sa.Column("uploaded_bytes", sa.BigInteger(), nullable=False),
        sa.Column("uploads", sa.Integer(), nullable=False),
        sa.Column("note", sa.String(255), nullable=False),
        sa.Column("last_used_at", TS, nullable=True),
        sa.CheckConstraint("kind IN ('download', 'upload')", name=op.f("ck_shares_kind")),
        sa.ForeignKeyConstraint(["location_id"], ["locations.id"], ondelete="CASCADE",
                                name=op.f("fk_shares_location_id_locations")),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="CASCADE",
                                name=op.f("fk_shares_created_by_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_shares")),
        sa.UniqueConstraint("token", name=op.f("uq_shares_token")),
    )
    op.create_index(op.f("ix_shares_created_by"), "shares", ["created_by"])
    op.create_index("ix_shares_location_path", "shares", ["location_id", "path"])

    with op.batch_alter_table("upload_sessions") as batch:
        batch.add_column(sa.Column("share_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(op.f("fk_upload_sessions_share_id_shares"), "shares", ["share_id"], ["id"],
                                 ondelete="CASCADE")
        batch.create_index(op.f("ix_upload_sessions_share_id"), ["share_id"])


def downgrade() -> None:
    with op.batch_alter_table("upload_sessions") as batch:
        batch.drop_index(op.f("ix_upload_sessions_share_id"))
        batch.drop_constraint(op.f("fk_upload_sessions_share_id_shares"), type_="foreignkey")
        batch.drop_column("share_id")
    op.drop_table("shares")
    with op.batch_alter_table("auth_sessions") as batch:
        batch.drop_column("last_ip")
        batch.drop_column("last_seen_at")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("recovery_codes")
        batch.drop_column("totp_last_step")
        batch.drop_column("totp_enabled_at")
        batch.drop_column("totp_secret")
