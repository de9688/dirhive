# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Share links: whether a share still works, and keeping its path when things move.

A share works while all of these hold:

- it has not expired, and a download share has downloads left;
- the user who made it is active and still has the access it needs in the location
  (read to download, write to upload);
- the location is turned on and allows sharing (its ``sharing`` option, on by default);
- what was shared is still there: the share has not lost it (``lost_at``), and a file
  or folder is in the index at the share's path.

The path follows renames and moves made through DirHive (see ``follow_move``). A share
loses what it shared when that goes to the trash, is deleted, moves to another location,
or is found gone by an index run. It is then the link of nothing, whatever comes to be at
its path later: a folder made or renamed there by someone else is not what was shared.
Three things bring it back:

- restoring from the trash what went there (``restored``);
- a file that DirHive puts in the place of a shared file within a minute of its going
  (``file_took_place``): an upload over it, a save, or a program that deletes a file and
  writes it again are new versions of that file. A folder is never taken for another;
- its owner saying so (``PATCH /api/shares/{id}`` with ``relink``).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

from sqlalchemy import Text, and_, false, func, literal, or_, select, update
from sqlalchemy.orm import Session

from .models import Entry, Grant, Location, Share, UploadSession, User

NEED = {"download": "read", "upload": "write"}
_RANK = {"read": 1, "write": 2, "manage": 3}

# What can be wrong with a share. Visitors are told only "expired" and "used_up" (the
# others answer "not found", which reveals nothing); owners see every reason.
EXPIRED, USED_UP, FULL = "expired", "used_up", "full"
OWNER_LOST_ACCESS, SHARING_OFF, MISSING = "owner_lost_access", "sharing_off", "missing"
REMOVED = "removed"  # what was shared went away (lost_at); MISSING: nothing is at the path

# What a link that collects files takes when its maker names no limit. Anyone who has the
# link can upload, so without limits anyone can fill the disk, with empty files too.
DEFAULT_MAX_UPLOADS = 1000
DEFAULT_UPLOAD_LIMIT_MB = 10 * 1024
# A file put where a shared file was, this long after it went at most, is its new version.
REPLACE_WINDOW = timedelta(seconds=60)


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


def pending_uploads(s: Session, share: Share) -> tuple[int, int]:
    """The bytes and the number of the files being uploaded through the share now."""
    size, files = s.execute(select(func.coalesce(func.sum(UploadSession.size), 0), func.count())
                            .where(UploadSession.share_id == share.id)).one()
    return int(size or 0), int(files or 0)


def pending_upload_bytes(s: Session, share: Share) -> int:
    return pending_uploads(s, share)[0]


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
    if share.lost_at is not None:
        return REMOVED
    if shared_entry(s, share) is None:
        return MISSING
    if share.kind == "upload" and (
            (share.upload_limit_bytes is not None and share.uploaded_bytes >= share.upload_limit_bytes)
            or (share.max_uploads is not None and share.uploads >= share.max_uploads)):
        return FULL
    return None


def unlock_value(share: Share) -> str:
    """The cookie that shows the password was given. It changes with the password, so a new
    password locks out everyone who knew the old one."""
    return hmac.new(share.token.encode(), (share.password_hash or "").encode(), hashlib.sha256).hexdigest()


def _at(location_id: int, path: str, *, itself: bool = True):
    """Shares of ``path`` in the location, or of anything inside it."""
    # Byte order: every path under "a/b" sorts between "a/b/" and "a/b0".
    under = and_(Share.path >= path + "/", Share.path < path + "0") if path else Share.path != ""
    return and_(Share.location_id == location_id, or_(Share.path == path, under) if itself else under)


def follow_move(s: Session, location_id: int, src: str, dst: str) -> None:
    """``src`` was renamed or moved to ``dst`` within the location: shares of it, or of
    anything inside it, follow. Shares that lost what was at these paths earlier stay: what
    moves now is not theirs."""
    if not src or src == dst:
        return
    s.execute(
        update(Share)
        .where(_at(location_id, src), Share.lost_at.is_(None))
        .values(path=literal(dst, Text()) + func.substr(Share.path, len(src) + 1, type_=Text()))
        .execution_options(synchronize_session=False)
    )


def lose(s: Session, location_id: int, path: str, when: datetime, *, itself: bool = True) -> None:
    """What is at ``path`` went away (with ``itself`` false: only what was inside it): its
    shares, and those of anything inside, are of nothing from now on. Give the time a trash
    item gets as ``when``, and ``restored`` finds them again."""
    s.execute(update(Share).where(_at(location_id, path, itself=itself), Share.lost_at.is_(None))
              .values(lost_at=when).execution_options(synchronize_session=False))


def lose_files(s: Session, location_id: int, paths: list[str], when: datetime) -> None:
    """lose() for files, many at a time."""
    if paths:
        s.execute(update(Share).where(Share.location_id == location_id, Share.path.in_(paths),
                                      Share.lost_at.is_(None))
                  .values(lost_at=when).execution_options(synchronize_session=False))


def restored(s: Session, location_id: int, path: str, deleted_at: datetime) -> None:
    """What went to the trash from ``path`` at ``deleted_at`` is back there: the shares
    that lost it then have it again. Those that lost something else at this path, before or
    after, do not."""
    s.execute(update(Share).where(_at(location_id, path), Share.lost_at == deleted_at)
              .values(lost_at=None).execution_options(synchronize_session=False))


def file_took_place(s: Session, location_id: int, path: str, now: datetime) -> None:
    """DirHive put a file at ``path``: for a shared file that went from there a moment
    ago, it is the new version."""
    s.execute(update(Share).where(Share.location_id == location_id, Share.path == path,
                                  Share.is_dir == false(), Share.lost_at >= now - REPLACE_WINDOW)
              .values(lost_at=None).execution_options(synchronize_session=False))
