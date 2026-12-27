# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Database tables. Schema changes go through Alembic migrations in dirhive/migrations."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from .types import UTCDateTime, utcnow

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


# 64-bit ids on PostgreSQL; SQLite needs INTEGER for an auto-increment primary key.
BigId = BigInteger().with_variant(Integer(), "sqlite")
# Byte-order comparison for paths, so "a/" <= path < "a0" selects a whole subtree.
PathText = Text().with_variant(Text(collation="C"), "postgresql")
NullableJSON = JSON(none_as_null=True)

ACCESS_LEVELS = ("read", "write", "manage")
ENTRY_KINDS = ("dir", "file", "symlink", "other")
JOB_STATES = ("queued", "running", "succeeded", "failed", "cancelled")


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str] = mapped_column(String(128), default="")
    password_hash: Mapped[str] = mapped_column(String(255))
    is_admin: Mapped[bool] = mapped_column(default=False)
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    password_changed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # Two-step sign-in with an authenticator app (see dirhive.totp): the shared secret, the
    # last 30-second step a code was accepted for (a code works once), and hashes of the
    # unused recovery codes.
    totp_secret: Mapped[str | None] = mapped_column(String(64))
    totp_enabled_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    totp_last_step: Mapped[int | None] = mapped_column(BigInteger)
    recovery_codes: Mapped[list[str] | None] = mapped_column(NullableJSON)
    permissions: Mapped[list[UserPermission]] = relationship(
        lazy="selectin", cascade="all, delete-orphan", passive_deletes=True)


class UserPermission(Base):
    """A permission declared by a plugin ("plugin.name") and given to a user."""

    __tablename__ = "user_permissions"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    permission: Mapped[str] = mapped_column(String(96), primary_key=True)


class AuthSession(Base):
    """A signed-in browser. Only a hash of the cookie value is stored."""

    __tablename__ = "auth_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    ip: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(255), default="")
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # updated every few minutes
    last_ip: Mapped[str] = mapped_column(String(64), default="")


TOKEN_SCOPES = ("api", "dav", "dav_read")


class ApiToken(Base):
    """A token for scripts and other programs. Only a hash of the token is stored.

    ``scope`` says what it opens: ``api`` the REST API (and WebDAV), ``dav`` WebDAV alone,
    ``dav_read`` WebDAV for reading. WebDAV clients keep their password, so they get a
    token of their own that can be revoked, and that does no more than they need.
    """

    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    prefix: Mapped[str] = mapped_column(String(16))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    scope: Mapped[str] = mapped_column(String(16), default="api")


class Location(Base):
    """A storage root that DirHive indexes and manages."""

    __tablename__ = "locations"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    kind: Mapped[str] = mapped_column(String(16), default="local")
    root: Mapped[str] = mapped_column(Text)
    options: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_indexed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # any whole-location run
    last_full_indexed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # not a quick one


class Grant(Base):
    """What a non-admin user may do in one location: read < write < manage."""

    __tablename__ = "grants"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    location_id: Mapped[int] = mapped_column(
        ForeignKey("locations.id", ondelete="CASCADE"), index=True
    )
    level: Mapped[str] = mapped_column(String(8))

    __table_args__ = (
        UniqueConstraint("user_id", "location_id"),
        CheckConstraint("level IN ('read', 'write', 'manage')", name="level"),
    )


class Entry(Base):
    """One file, directory or link in a location, as last seen by the indexer.

    ``path`` is relative to the location root ("" is the root itself). For directories,
    ``size``/``tree_files``/``tree_dirs`` are totals for everything below them.
    """

    __tablename__ = "entries"

    id: Mapped[int] = mapped_column(BigId, primary_key=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id", ondelete="CASCADE"))
    parent_id: Mapped[int | None] = mapped_column(
        BigId, ForeignKey("entries.id", ondelete="CASCADE")
    )
    path: Mapped[str] = mapped_column(PathText)
    name: Mapped[str] = mapped_column(Text)
    ext: Mapped[str] = mapped_column(String(32), default="")
    kind: Mapped[str] = mapped_column(String(8))
    sort_group: Mapped[int] = mapped_column(SmallInteger)  # 0 = directory, 1 = everything else
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    tree_files: Mapped[int] = mapped_column(BigInteger, default=0)
    tree_dirs: Mapped[int] = mapped_column(BigInteger, default=0)
    mtime_ns: Mapped[int] = mapped_column(BigInteger)
    ctime_ns: Mapped[int] = mapped_column(BigInteger)
    dev: Mapped[int] = mapped_column(BigInteger)
    inode: Mapped[int] = mapped_column(BigInteger)
    nlink: Mapped[int] = mapped_column(Integer)
    mode: Mapped[int] = mapped_column(Integer)
    indexed_at: Mapped[datetime] = mapped_column(UTCDateTime)

    __table_args__ = (
        UniqueConstraint("location_id", "path"),
        CheckConstraint("kind IN ('dir', 'file', 'symlink', 'other')", name="kind"),
        Index("ix_entries_parent_name", "parent_id", "sort_group", "name"),
        Index("ix_entries_parent_size", "parent_id", "sort_group", "size"),
        Index("ix_entries_parent_mtime", "parent_id", "sort_group", "mtime_ns"),
        # Search and space analysis, one index per sort order. Each also holds every column a
        # search can filter on, so filters are checked in the index and only the rows that
        # match are read from the table (see dirhive.search).
        Index("ix_entries_location_name", "location_id", "name", "id", "kind", "ext", "size", "mtime_ns"),
        Index("ix_entries_location_size", "location_id", "kind", "size", "mtime_ns", "ext"),
        Index("ix_entries_location_mtime", "location_id", "kind", "mtime_ns", "size", "ext"),
    )


_RUNNING_KEY = "state = 'running' AND concurrency_key IS NOT NULL"


class Job(Base):
    """A background task. Workers claim queued jobs and hold a renewable lease while running."""

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(BigId, primary_key=True)
    kind: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16), default="queued")
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    result: Mapped[dict[str, Any] | None] = mapped_column(NullableJSON)
    error: Mapped[str] = mapped_column(Text, default="")
    message: Mapped[str] = mapped_column(Text, default="")
    progress_done: Mapped[int | None] = mapped_column(BigInteger)
    progress_total: Mapped[int | None] = mapped_column(BigInteger)
    location_id: Mapped[int | None] = mapped_column(
        ForeignKey("locations.id", ondelete="SET NULL"), index=True
    )
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    concurrency_key: Mapped[str | None] = mapped_column(String(128))
    priority: Mapped[int] = mapped_column(default=0)
    attempts: Mapped[int] = mapped_column(default=0)
    max_attempts: Mapped[int] = mapped_column(default=3)
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    __table_args__ = (
        CheckConstraint(
            "state IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')", name="state"
        ),
        Index("ix_jobs_claim", "state", "kind", "priority", "id"),
        Index("ix_jobs_concurrency_key", "concurrency_key"),
        # At most one running job per concurrency key, enforced by the database.
        Index(
            "uq_jobs_running_key",
            "concurrency_key",
            unique=True,
            sqlite_where=text(_RUNNING_KEY),
            postgresql_where=text(_RUNNING_KEY),
        ),
    )


class ContentHash(Base):
    """What a file's contents hash to, for finding duplicates. Valid only while the entry
    still has the size, modification time and inode it had when it was hashed.

    ``quick`` covers the size and the first and last 64 KiB; ``full`` the whole file, and
    is only worked out when another file of the same size has the same quick hash.
    """

    __tablename__ = "content_hashes"

    entry_id: Mapped[int] = mapped_column(BigId, ForeignKey("entries.id", ondelete="CASCADE"), primary_key=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id", ondelete="CASCADE"))
    size: Mapped[int] = mapped_column(BigInteger)
    mtime_ns: Mapped[int] = mapped_column(BigInteger)
    inode: Mapped[int] = mapped_column(BigInteger)
    quick: Mapped[str] = mapped_column(String(32))
    full: Mapped[str | None] = mapped_column(String(64))
    hashed_at: Mapped[datetime] = mapped_column(UTCDateTime)

    __table_args__ = (Index("ix_content_hashes_location_full", "location_id", "full"),)


class TrashItem(Base):
    """Something deleted through DirHive, now in the location's trash folder."""

    __tablename__ = "trash_items"

    id: Mapped[int] = mapped_column(BigId, primary_key=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id", ondelete="CASCADE"))
    original_path: Mapped[str] = mapped_column(PathText)
    trash_path: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(8))
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    files: Mapped[int] = mapped_column(BigInteger, default=0)
    deleted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    deleted_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    __table_args__ = (Index("ix_trash_items_location", "location_id", "deleted_at"),)


class UploadSession(Base):
    """A resumable upload in progress: the data so far is in a hidden file next to ``path``.

    The temporary file's size is the true offset; ``received`` is only a cached copy.
    """

    __tablename__ = "upload_sessions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # random, unguessable
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    path: Mapped[str] = mapped_column(PathText)
    temp_name: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(BigInteger)
    received: Mapped[int] = mapped_column(BigInteger, default=0)
    overwrite: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # Set for an upload through a share link; user_id is then the share's owner.
    share_id: Mapped[int | None] = mapped_column(ForeignKey("shares.id", ondelete="CASCADE"), index=True)

    __table_args__ = (Index("ix_upload_sessions_updated", "updated_at"),)


SHARE_KINDS = ("download", "upload")


class Share(Base):
    """A link that lets anyone who has it download a file or folder, or upload files into
    a folder, without an account.

    The share works only while the user who made it still has the access it needs (read to
    download, write to upload) and the location allows sharing. The path follows renames
    and moves made through DirHive. The token is stored as it is, so that the owner can
    copy the link again.

    ``lost_at`` is when what was shared went away (to the trash, for good, to another
    location, or an index run found it gone). From then on the link is of nothing, also
    when something else comes to be at its path; see dirhive.shares.
    """

    __tablename__ = "shares"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id", ondelete="CASCADE"))
    path: Mapped[str] = mapped_column(PathText)
    kind: Mapped[str] = mapped_column(String(8))
    is_dir: Mapped[bool] = mapped_column(default=False)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    max_downloads: Mapped[int | None] = mapped_column(Integer)
    downloads: Mapped[int] = mapped_column(Integer, default=0)
    upload_limit_bytes: Mapped[int | None] = mapped_column(BigInteger)
    uploaded_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    max_uploads: Mapped[int | None] = mapped_column(Integer)
    uploads: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(String(255), default="")
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    lost_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    __table_args__ = (
        CheckConstraint("kind IN ('download', 'upload')", name="kind"),
        Index("ix_shares_location_path", "location_id", "path"),
    )


class JobEvent(Base):
    __tablename__ = "job_events"

    id: Mapped[int] = mapped_column(BigId, primary_key=True)
    job_id: Mapped[int] = mapped_column(BigId, ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    level: Mapped[str] = mapped_column(String(8), default="info")
    message: Mapped[str] = mapped_column(Text)
    data: Mapped[dict[str, Any] | None] = mapped_column(NullableJSON)


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(BigId, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    username: Mapped[str] = mapped_column(String(64), default="")
    action: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(16), default="success")
    target_type: Mapped[str] = mapped_column(String(32), default="")
    target_id: Mapped[str] = mapped_column(String(255), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")
    # What limits count ``ip`` by (audit.source_of): itself, or the network of an IPv6 address.
    source: Mapped[str] = mapped_column(String(64), default="")
    request_id: Mapped[str] = mapped_column(String(64), default="")
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    __table_args__ = (
        Index("ix_audit_action_user", "action", "username", "created_at"),
        Index("ix_audit_action_source", "action", "source", "created_at"),
    )


NOTIFY_KINDS = ("telegram", "webhook")
NOTIFICATION_STATES = ("pending", "sending", "sent", "failed")


class NotificationChannel(Base):
    """Somewhere a user's notifications go: a Telegram chat or a webhook.

    ``config`` holds what is needed to send (the bot token, the webhook address): it is a
    secret and never shown back in full. ``options`` says what to send (see notify.py).
    """

    __tablename__ = "notification_channels"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(128), default="")
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    options: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_error_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    __table_args__ = (CheckConstraint("kind IN ('telegram', 'webhook')", name="kind"),)


class Notification(Base):
    """A message waiting to be sent, or sent: the worker sends what is due and retries."""

    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(BigId, primary_key=True)
    channel_id: Mapped[int] = mapped_column(
        ForeignKey("notification_channels.id", ondelete="CASCADE"), index=True
    )
    topic: Mapped[str] = mapped_column(String(16))  # job, uploads, test
    # Messages with the same key are sent as one while the first is still waiting.
    group_key: Mapped[str | None] = mapped_column(String(128))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    state: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    # When it is due; while it is being sent, when another worker may take it over.
    next_attempt_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    error: Mapped[str] = mapped_column(Text, default="")

    __table_args__ = (
        CheckConstraint("state IN ('pending', 'sending', 'sent', 'failed')", name="state"),
        Index("ix_notifications_due", "state", "next_attempt_at"),
    )


class DavLock(Base):
    """A WebDAV lock (RFC 4918): while it lasts, only requests that send its token may
    change the resource (and, with depth infinity, what is below it). Clients ask for
    them before writing; they end when unlocked or when their time runs out."""

    __tablename__ = "dav_locks"

    token: Mapped[str] = mapped_column(String(80), primary_key=True)  # opaquelocktoken:<uuid>
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id", ondelete="CASCADE"))
    path: Mapped[str] = mapped_column(PathText)
    infinite: Mapped[bool] = mapped_column(default=False)  # depth infinity: also what is below
    exclusive: Mapped[bool] = mapped_column(default=True)
    owner: Mapped[str] = mapped_column(Text, default="")  # the client's <owner> element, as sent
    timeout_seconds: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)

    __table_args__ = (Index("ix_dav_locks_location_path", "location_id", "path"),)


class Favorite(Base):
    """A file or folder a user starred, to find it again from the sidebar. The path follows
    renames and moves made through DirHive; if the item goes away, the star stays (shown as
    missing) until the user removes it, so that restoring it from the trash brings it back."""

    __tablename__ = "favorites"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id", ondelete="CASCADE"))
    path: Mapped[str] = mapped_column(PathText)
    kind: Mapped[str] = mapped_column(String(8))  # file | dir
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "location_id", "path"),
        Index("ix_favorites_location_path", "location_id", "path"),
    )


class TextPreset(Base):
    """Settings of a text tool a user saved under a name, to use them again (the web page's
    own form values; the server only keeps them)."""

    __tablename__ = "text_presets"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    tool: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(100))
    values: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    __table_args__ = (UniqueConstraint("user_id", "tool", "name"),)


class RecentItem(Base):
    """A file a user opened in the web interface (shown, edited or downloaded). Only the
    newest ones are kept; nobody else sees them. The path follows renames and moves."""

    __tablename__ = "recent_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id", ondelete="CASCADE"))
    path: Mapped[str] = mapped_column(PathText)
    kind: Mapped[str] = mapped_column(String(8))  # file | dir
    opened_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "location_id", "path"),
        Index("ix_recent_items_user_opened", "user_id", "opened_at"),
        Index("ix_recent_items_location_path", "location_id", "path"),
    )
