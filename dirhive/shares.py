# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Share links: whether a share still works, and keeping its path when things move.

A share works while all of these hold:

- it has not expired, and a download share has downloads left;
- the user who made it is active and still has the access it needs in the location
  (read to download, write to upload);
- the location is turned on and allows sharing (its ``sharing`` option, on by default);
- the shared file or folder is still in the index at the share's path.

The path follows renames and moves made through DirHive (see ``follow_move``); something
moved to another location, or changed outside DirHive, breaks the link until it is back.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime

from sqlalchemy import Text, and_, func, literal, or_, select, update
from sqlalchemy.orm import Session

from .models import Entry, Grant, Location, Share, UploadSession, User

NEED = {"download": "read", "upload": "write"}
_RANK = {"read": 1, "write": 2, "manage": 3}

# What can be wrong with a share. Visitors are told only "expired" and "used_up" (the
# others answer "not found", which reveals nothing); owners see every reason.
EXPIRED, USED_UP, FULL = "expired", "used_up", "full"
OWNER_LOST_ACCESS, SHARING_OFF, MISSING = "owner_lost_access", "sharing_off", "missing"


def new_token() -> str:
    return secrets.token_urlsafe(16)  # 128 bits


def sharing_allowed(location: Location) -> bool:
    return location.enabled and bool((location.options or {}).get("sharing", True))


def owner_rank(s: Session, user: User, location_id: int) -> int:
    if not user.is_active:
        return 0
    if user.is_admin:
        return _RANK["manage"]
    level = s.scalar(select(Grant.level).where(Grant.user_id == user.id, Grant.location_id == location_id))
    return _RANK.get(level or "", 0)


def shared_entry(s: Session, share: Share) -> Entry | None:
    entry = s.scalar(select(Entry).where(Entry.location_id == share.location_id, Entry.path == share.path))
    if entry is None or (entry.kind == "dir") != share.is_dir or entry.kind not in ("dir", "file"):
        return None
    return entry


def pending_upload_bytes(s: Session, share: Share) -> int:
    return int(s.scalar(select(func.coalesce(func.sum(UploadSession.size), 0))
                        .where(UploadSession.share_id == share.id)) or 0)


def problem(s: Session, share: Share, now: datetime, *, location: Location | None = None,
            owner: User | None = None) -> str | None:
    """Why the share does not work now, or None. FULL is only a warning: the folder can still
    be opened, but nothing more can be uploaded."""
    if share.expires_at is not None and share.expires_at <= now:
        return EXPIRED
    if share.kind == "download" and share.max_downloads is not None and share.downloads >= share.max_downloads:
        return USED_UP
    location = location or s.get(Location, share.location_id)
    owner = owner or s.get(User, share.created_by)
    if location is None or not sharing_allowed(location):
        return SHARING_OFF
    if owner is None or owner_rank(s, owner, location.id) < _RANK[NEED[share.kind]]:
        return OWNER_LOST_ACCESS
    if shared_entry(s, share) is None:
        return MISSING
    if (share.kind == "upload" and share.upload_limit_bytes is not None
            and share.uploaded_bytes >= share.upload_limit_bytes):
        return FULL
    return None


def unlock_value(share: Share) -> str:
    """The cookie that shows the password was given. It changes with the password, so a new
    password locks out everyone who knew the old one."""
    return hmac.new(share.token.encode(), (share.password_hash or "").encode(), hashlib.sha256).hexdigest()


def follow_move(s: Session, location_id: int, src: str, dst: str) -> None:
    """``src`` was renamed or moved to ``dst`` within the location: shares of it, or of
    anything inside it, follow."""
    if not src or src == dst:
        return
    under = and_(Share.path >= src + "/", Share.path < src + "0")
    s.execute(
        update(Share)
        .where(Share.location_id == location_id, or_(Share.path == src, under))
        .values(path=literal(dst, Text()) + func.substr(Share.path, len(src) + 1, type_=Text()))
        .execution_options(synchronize_session=False)
    )
