# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Share links: making and managing them (signed in), and using them (anyone with the link).

Signed in:

    POST   /api/locations/{id}/shares   {path, kind, expires_at, password, max_downloads,
                                         upload_limit_mb, max_uploads, note}
    GET    /api/shares                  your shares (?all=true: everyone's, administrators)
    PATCH  /api/shares/{id}             change expiry, password, limits, note; relink
    DELETE /api/shares/{id}

With the link (/s/{token} in the web interface):

    GET    /api/s/{token}               what is shared
    POST   /api/s/{token}/unlock        {password}: sets a cookie for this share
    GET    /api/s/{token}/entries       a shared folder's contents (path inside it)
    GET    /api/s/{token}/download      a file (counts as a download unless it resumes)
    GET    /api/s/{token}/zip           a folder, or some of its entries, as a zip
    GET    /api/s/{token}/thumb, /text  thumbnails and text previews
    POST   /api/s/{token}/uploads       {name, size}: upload into a collecting folder,
    PATCH/GET/DELETE /api/s/{token}/uploads/{upload}    in parts, as for signed-in uploads

Visitors see paths inside the shared folder only, never the location or the folders
above it. A password can also be sent in an X-Share-Password header, for scripts.
"""

from __future__ import annotations

import hmac
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ... import events, index_ops, notify, shares
from ... import audit as audit_log
from ...models import AuditEvent, Location, Share, UploadSession, User
from ...paths import PathError, join, normalize
from ...preview import TEXT_DEFAULT, TEXT_MAX, thumbnail_kinds
from ...security import hash_password, verify_password
from ...storage import adapter_for
from ...storage.base import AlreadyExists, IsADirectory, OffsetMismatch
from ...tasks import free_name
from ...types import utcnow
from ..deps import Principal, audit, client_ip, db_session, load_location, principal
from ..errors import ApiError
from ..out import entry_out
from .files import _UPLOAD_BUFFER, _check_limit, _name
from .locations import file_response, first_byte, folder_page, zip_response
from .preview import text_of, thumb_response

log = logging.getLogger("dirhive.shares")

router = APIRouter(tags=["shares"])

SHARE_COOKIE = "dirhive_share"
PASSWORD_HEADER = "x-share-password"
MIN_SHARE_PASSWORD = 4
# Wrong passwords for one share before it pauses: from one address, and from all together.
UNLOCK_MAX_FAILURES = 10
UNLOCK_WINDOW = timedelta(minutes=15)
MAX_EXPIRY_DAYS = 3650
# With a download limit, a part of a file that does not begin at its first byte is the
# same download going on only for an address that began one of that file this long ago at
# most. Otherwise it is another download: all of a file can be asked for in such parts.
RESUME_WINDOW = timedelta(hours=24)
_RESUME_LOOK = 500  # downloads of one address looked at for that
_NAME_TRIES = 20  # names tried for an uploaded file whose own name is taken


def _utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _check_expiry(value: datetime | None) -> datetime | None:
    value = _utc(value)
    if value is not None:
        now = utcnow()
        if value <= now:
            raise ValueError("the expiry must be in the future")
        if value > now + timedelta(days=MAX_EXPIRY_DAYS):
            raise ValueError(f"the expiry can be at most {MAX_EXPIRY_DAYS} days away")
    return value


class ShareIn(BaseModel):
    """A link that collects files gets limits when none are sent (shares.DEFAULT_...);
    null for one means no limit."""

    path: str = Field(default="", max_length=4096)
    kind: Literal["download", "upload"] = "download"
    expires_at: datetime | None = None
    password: str | None = Field(default=None, min_length=MIN_SHARE_PASSWORD, max_length=1024)
    max_downloads: int | None = Field(default=None, ge=1, le=1_000_000)
    upload_limit_mb: int | None = Field(default=None, ge=1, le=100_000_000)
    max_uploads: int | None = Field(default=None, ge=1, le=1_000_000)
    note: str = Field(default="", max_length=255)

    _expiry = field_validator("expires_at")(_check_expiry)


class SharePatch(BaseModel):
    """Only the fields sent change; null removes an expiry, password or limit."""

    expires_at: datetime | None = None
    password: str | None = Field(default=None, min_length=MIN_SHARE_PASSWORD, max_length=1024)
    max_downloads: int | None = Field(default=None, ge=1, le=1_000_000)
    upload_limit_mb: int | None = Field(default=None, ge=1, le=100_000_000)
    max_uploads: int | None = Field(default=None, ge=1, le=1_000_000)
    note: str | None = Field(default=None, max_length=255)
    # What the link shared went away, and its owner wants it to share what is at its path now.
    relink: bool = False

    _expiry = field_validator("expires_at")(_check_expiry)


class UnlockIn(BaseModel):
    password: str = Field(min_length=1, max_length=1024)


class ShareUploadStart(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    size: int = Field(ge=0)


# -- for signed-in users ---------------------------------------------------------------


def _name_of(share: Share, location: Location) -> str:
    return share.path.rsplit("/", 1)[-1] if share.path else location.name


def _share_out(s: Session, share: Share, location: Location, owner: User | None, now: datetime) -> dict:
    return {
        "id": share.id,
        "token": share.token,
        "url": f"/s/{share.token}",
        "kind": share.kind,
        "location_id": share.location_id,
        "location": location.name,
        "path": share.path,
        "name": _name_of(share, location),
        "is_dir": share.is_dir,
        "created_at": share.created_at,
        "created_by": {"id": owner.id, "username": owner.username} if owner is not None else None,
        "expires_at": share.expires_at,
        "has_password": share.password_hash is not None,
        "max_downloads": share.max_downloads,
        "downloads": share.downloads,
        "upload_limit_bytes": share.upload_limit_bytes,
        "uploaded_bytes": share.uploaded_bytes,
        "max_uploads": share.max_uploads,
        "uploads": share.uploads,
        "note": share.note,
        "last_used_at": share.last_used_at,
        "lost_at": share.lost_at,
        "problem": shares.problem(s, share, now, location=location, owner=owner),
    }


def _one_out(s: Session, share: Share) -> dict:
    return _share_out(s, share, s.get(Location, share.location_id), s.get(User, share.created_by), utcnow())


@router.post("/api/locations/{location_id}/shares", status_code=201)
def create_share(location_id: int, body: ShareIn, request: Request,
                 p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, _ = load_location(s, p, location_id, shares.NEED[body.kind])
    if not shares.sharing_allowed(location):
        raise ApiError(403, "sharing_off", "sharing is turned off for this location")
    rel = normalize(body.path)
    entry = index_ops.get_entry(s, location.id, rel)
    if entry is None:
        raise ApiError(404, "not_found", "this path is not in the index")
    if entry.kind not in ("dir", "file"):
        raise ApiError(400, "not_shareable", "only files and folders can be shared")
    if body.kind == "upload" and entry.kind != "dir":
        raise ApiError(400, "not_a_directory", "files can only be collected into a folder")
    if body.kind == "upload" and body.max_downloads is not None:
        raise ApiError(400, "invalid_share", "a download limit applies to download links only")
    if body.kind == "download" and (body.upload_limit_mb is not None or body.max_uploads is not None):
        raise ApiError(400, "invalid_share", "an upload limit applies to upload links only")
    limit_mb, max_uploads = body.upload_limit_mb, body.max_uploads
    if body.kind == "upload":
        if "upload_limit_mb" not in body.model_fields_set:
            limit_mb = shares.DEFAULT_UPLOAD_LIMIT_MB
        if "max_uploads" not in body.model_fields_set:
            max_uploads = shares.DEFAULT_MAX_UPLOADS
    now = utcnow()
    share = Share(
        token=shares.new_token(), location_id=location.id, path=rel, kind=body.kind,
        is_dir=entry.kind == "dir", created_by=p.user.id, created_at=now, updated_at=now,
        expires_at=body.expires_at,
        password_hash=hash_password(body.password) if body.password else None,
        max_downloads=body.max_downloads,
        upload_limit_bytes=limit_mb * 1024 * 1024 if limit_mb else None, max_uploads=max_uploads,
        downloads=0, uploaded_bytes=0, uploads=0, note=body.note.strip(),
    )
    s.add(share)
    s.flush()
    audit(request, s, "share.create", p.user, target_type="share", target_id=share.id,
          details={"location_id": location.id, "path": rel, "kind": body.kind,
                   "expires_at": body.expires_at.isoformat() if body.expires_at else None,
                   "password": share.password_hash is not None, "max_downloads": body.max_downloads,
                   "upload_limit_mb": limit_mb, "max_uploads": max_uploads})
    s.commit()
    return _share_out(s, share, location, p.user, now)


@router.get("/api/shares")
def list_shares(all: bool = False, location_id: int | None = None, path: str | None = None,
                limit: int = Query(default=500, ge=1, le=1000),
                p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Your share links, newest first; ``all=true`` lists everyone's (administrators only).
    ``location_id`` and ``path`` narrow it to the links of one file or folder."""
    if all and not p.user.is_admin:
        raise ApiError(403, "forbidden", "only administrators can see everyone's share links")
    query = select(Share, Location, User).join(Location, Share.location_id == Location.id) \
        .join(User, Share.created_by == User.id)
    if not all:
        query = query.where(Share.created_by == p.user.id)
    if location_id is not None:
        query = query.where(Share.location_id == location_id)
        if path is not None:
            query = query.where(Share.path == normalize(path))
    now = utcnow()
    rows = s.execute(query.order_by(Share.id.desc()).limit(limit)).all()
    return {"items": [_share_out(s, share, location, owner, now) for share, location, owner in rows]}


def _own_share(s: Session, p: Principal, share_id: int) -> Share:
    share = s.get(Share, share_id)
    if share is None or (share.created_by != p.user.id and not p.user.is_admin):
        raise ApiError(404, "not_found", "share link not found")
    return share


@router.patch("/api/shares/{share_id}")
def update_share(share_id: int, body: SharePatch, request: Request,
                 p: Principal = Depends(principal), s: Session = Depends(db_session)):
    share = _own_share(s, p, share_id)
    sent = body.model_fields_set
    if "max_downloads" in sent and share.kind != "download" and body.max_downloads is not None:
        raise ApiError(400, "invalid_share", "a download limit applies to download links only")
    if "upload_limit_mb" in sent and share.kind != "upload" and body.upload_limit_mb is not None:
        raise ApiError(400, "invalid_share", "an upload limit applies to upload links only")
    if "max_uploads" in sent and share.kind != "upload" and body.max_uploads is not None:
        raise ApiError(400, "invalid_share", "an upload limit applies to upload links only")
    relinked = body.relink and share.lost_at is not None
    if relinked:
        if shares.shared_entry(s, share) is None:
            raise ApiError(409, "missing", "there is no " + ("folder" if share.is_dir else "file")
                           + " at this link's path now")
        share.lost_at = None
    if "expires_at" in sent:
        share.expires_at = body.expires_at
    if "password" in sent:
        share.password_hash = hash_password(body.password) if body.password else None
    if "max_downloads" in sent:
        share.max_downloads = body.max_downloads
    if "upload_limit_mb" in sent:
        share.upload_limit_bytes = body.upload_limit_mb * 1024 * 1024 if body.upload_limit_mb else None
    if "max_uploads" in sent:
        share.max_uploads = body.max_uploads
    if "note" in sent and body.note is not None:
        share.note = body.note.strip()
    share.updated_at = utcnow()
    audit(request, s, "share.update", p.user, target_type="share", target_id=share.id,
          details={"changed": sorted(sent - {"relink"}), **({"relinked_to": share.path} if relinked else {})})
    s.commit()
    return _one_out(s, share)


@router.delete("/api/shares/{share_id}", status_code=204)
def delete_share(share_id: int, request: Request, p: Principal = Depends(principal),
                 s: Session = Depends(db_session)):
    share = _own_share(s, p, share_id)
    location = s.get(Location, share.location_id)
    adapter = adapter_for(location)
    for upload in s.scalars(select(UploadSession).where(UploadSession.share_id == share.id)):
        adapter.discard_temp(upload.path, upload.temp_name)
    audit(request, s, "share.delete", p.user, target_type="share", target_id=share.id,
          details={"location_id": share.location_id, "path": share.path, "kind": share.kind})
    s.delete(share)
    s.commit()
    return Response(status_code=204)


# -- for anyone with the link ------------------------------------------------------------


def _visitor_audit(request: Request, s: Session, action: str, share: Share, **kw) -> AuditEvent:
    return audit(request, s, action, None, username="", target_type="share", target_id=share.id, **kw)


def _find(s: Session, token: str) -> tuple[Share, Location]:
    """The share for a token, if it works now; visitors learn only expired / used up."""
    share = s.scalar(select(Share).where(Share.token == token)) if 8 <= len(token) <= 64 else None
    if share is None:
        raise ApiError(404, "share_not_found", "this link does not exist or no longer works")
    location = s.get(Location, share.location_id)
    trouble = shares.problem(s, share, utcnow(), location=location)
    if trouble == shares.EXPIRED:
        raise ApiError(410, "share_expired", "this link has expired")
    if trouble == shares.USED_UP:
        raise ApiError(410, "share_used_up", "this link has been downloaded as often as it may be")
    if trouble not in (None, shares.FULL):
        raise ApiError(404, "share_not_found", "this link does not exist or no longer works")
    return share, location


def _unlock_failures(s: Session, share: Share, source: str) -> tuple[int, int]:
    since = utcnow() - UNLOCK_WINDOW
    failed = select(func.count()).select_from(AuditEvent).where(
        AuditEvent.action == "share.unlock", AuditEvent.outcome == "failure",
        AuditEvent.target_type == "share", AuditEvent.target_id == str(share.id),
        AuditEvent.created_at >= since)
    return s.scalar(failed.where(AuditEvent.source == source)), s.scalar(failed)


def _try_password(request: Request, s: Session, share: Share, password: str, *, log_success: bool = True) -> bool:
    # Written down first as a failure, so that attempts made at the same time all count.
    attempt = _visitor_audit(request, s, "share.unlock", share, outcome="failure")
    s.commit()
    here, everywhere = _unlock_failures(s, share, attempt.source)
    if here > UNLOCK_MAX_FAILURES or everywhere > UNLOCK_MAX_FAILURES * 5:
        audit_log.blocked(s, attempt, utcnow() - UNLOCK_WINDOW)
        raise ApiError(429, "too_many_attempts", "too many wrong passwords; try again later")
    if not verify_password(password, share.password_hash):
        return False
    if log_success:
        attempt.outcome = "success"
    else:  # a script sending the password with every request: one line per request is noise
        s.delete(attempt)
    s.commit()
    return True


def _unlocked(request: Request, s: Session, share: Share) -> bool:
    if share.password_hash is None:
        return True
    cookie = request.cookies.get(SHARE_COOKIE, "")
    # As bytes: a cookie can hold anything, and compare_digest takes text only when it is ASCII.
    if cookie and hmac.compare_digest(cookie.encode(), shares.unlock_value(share).encode()):
        return True
    sent = request.headers.get(PASSWORD_HEADER)
    return bool(sent) and _try_password(request, s, share, sent, log_success=False)


def _open(request: Request, s: Session, token: str, kind: str | None = None) -> tuple[Share, Location]:
    share, location = _find(s, token)
    if kind is not None and share.kind != kind:
        raise ApiError(404, "not_found", "this link does not do that")
    if not _unlocked(request, s, share):
        raise ApiError(401, "share_locked", "this link needs its password")
    return share, location


def _inside(share: Share, path: str) -> str:
    """The location path of ``path`` inside the share ("" is the shared item itself)."""
    sub = normalize(path)
    if sub and not share.is_dir:
        raise ApiError(404, "not_found", "a shared file has nothing inside it")
    return join(share.path, sub) if sub else share.path


def _relative(share: Share, path: str) -> str:
    return path[len(share.path):].lstrip("/") if share.path else path


def _visitor_entry(share: Share, entry) -> dict:
    out = entry_out(entry)
    out["path"] = _relative(share, entry.path)
    return out


def _info(request: Request, s: Session, share: Share, location: Location) -> dict:
    settings = request.app.state.settings
    owner = s.get(User, share.created_by)
    base = {"kind": share.kind, "locked": False, "needs_password": share.password_hash is not None}
    # Someone who brings files to a folder sees its name only, nothing of what is in it.
    entry = shares.shared_entry(s, share) if share.kind == "download" else None
    out = {
        **base,
        "name": _name_of(share, location),
        "is_dir": share.is_dir,
        "entry": _visitor_entry(share, entry) if entry is not None else None,
        "shared_by": (owner.display_name or owner.username) if owner is not None else "",
        "expires_at": share.expires_at,
        "thumbnails": thumbnail_kinds(settings),
    }
    if share.kind == "download":
        left = None if share.max_downloads is None else max(0, share.max_downloads - share.downloads)
        # With a download limit, files are not shown in the browser, which would be
        # downloads that are not counted.
        out.update(max_downloads=share.max_downloads, downloads_left=left, previews=share.max_downloads is None)
    else:
        limit = share.upload_limit_bytes
        pending_bytes, pending_files = shares.pending_uploads(s, share)
        left = None if limit is None else max(0, limit - share.uploaded_bytes - pending_bytes)
        files_left = None if share.max_uploads is None else max(0, share.max_uploads - share.uploads - pending_files)
        out.update(upload_limit_bytes=limit, upload_bytes_left=left,
                   max_uploads=share.max_uploads, uploads_left=files_left,
                   max_file_bytes=settings.max_upload_bytes or None)
    return out


@router.get("/api/s/{token}")
def share_info(token: str, request: Request, s: Session = Depends(db_session)):
    share, location = _find(s, token)
    if not _unlocked(request, s, share):
        return {"kind": share.kind, "locked": True, "needs_password": True}
    return _info(request, s, share, location)


@router.post("/api/s/{token}/unlock")
def unlock(token: str, body: UnlockIn, request: Request, response: Response, s: Session = Depends(db_session)):
    share, location = _find(s, token)
    if share.password_hash is None:
        return _info(request, s, share, location)
    if not _try_password(request, s, share, body.password):
        raise ApiError(401, "wrong_password", "the password is wrong")
    settings = request.app.state.settings
    response.set_cookie(SHARE_COOKIE, shares.unlock_value(share), max_age=settings.session_hours * 3600,
                        httponly=True, secure=settings.cookie_secure, samesite="lax", path=f"/api/s/{token}")
    return _info(request, s, share, location)


@router.get("/api/s/{token}/entries")
def share_entries(token: str, request: Request, path: str = "",
                  sort: Literal["name", "size", "mtime"] = "name", order: Literal["asc", "desc"] = "asc",
                  limit: int = Query(default=100, ge=1, le=1000), cursor: str | None = None,
                  s: Session = Depends(db_session)):
    share, location = _open(request, s, token, "download")
    if not share.is_dir:
        raise ApiError(400, "not_a_directory", "a file is shared, not a folder")
    parent, rows, next_cursor = folder_page(s, location.id, _inside(share, path), sort, order, limit, cursor)
    return {"parent": _visitor_entry(share, parent), "items": [_visitor_entry(share, e) for e in rows],
            "next_cursor": next_cursor}


def _began_here(request: Request, s: Session, share: Share, path: str) -> bool:
    """Whether this address began a download of ``path`` that was counted, a while ago at most."""
    began = s.scalars(select(AuditEvent.details).where(
        AuditEvent.action == "share.download", AuditEvent.target_type == "share",
        AuditEvent.target_id == str(share.id), AuditEvent.source == audit_log.source_of(client_ip(request)),
        AuditEvent.created_at >= utcnow() - RESUME_WINDOW).order_by(AuditEvent.id.desc()).limit(_RESUME_LOOK))
    return any(d and d.get("what") == "file" and d.get("path") == path for d in began)


def _counts(request: Request, s: Session, share: Share, path: str, size: int) -> bool:
    """A request for the whole file, or for a part from its first byte, is a download; a
    later part is one that goes on. What the request asks for is read the way the answer is
    made: a Range header that is not followed gets the whole file, and counts."""
    first = first_byte(request, size)
    if not first:
        return first == 0  # a range the file does not have is answered without any of it
    return share.max_downloads is not None and not _began_here(request, s, share, path)


def _count_download(request: Request, s: Session, share: Share, path: str, what: str) -> None:
    now = utcnow()
    counted = s.execute(
        update(Share)
        .where(Share.id == share.id,
               or_(Share.max_downloads.is_(None), Share.downloads < Share.max_downloads))
        .values(downloads=Share.downloads + 1, last_used_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount
    if not counted:
        s.rollback()
        raise ApiError(410, "share_used_up", "this link has been downloaded as often as it may be")
    _visitor_audit(request, s, "share.download", share, details={"path": path, "what": what})
    s.commit()


@router.get("/api/s/{token}/download")
def share_download(token: str, request: Request, path: str = "", inline: bool = False,
                   s: Session = Depends(db_session)):
    share, location = _open(request, s, token, "download")
    rel = _inside(share, path)
    if inline and share.max_downloads is not None:
        raise ApiError(403, "previews_off", "files of a link with a download limit are not shown in the browser")
    adapter = adapter_for(location)
    info = adapter.stat(rel)
    if info.kind != "file":
        raise ApiError(400, "not_a_file", "only files download one by one; folders download as a zip")
    inside = _relative(share, rel)
    if _counts(request, s, share, inside, info.size):
        _count_download(request, s, share, inside, "file")
    return file_response(request, adapter, rel, inline)


@router.get("/api/s/{token}/zip")
def share_zip(token: str, request: Request, path: str = "",
              names: list[str] = Query(default=[], max_length=1000), s: Session = Depends(db_session)):
    share, location = _open(request, s, token, "download")
    if not share.is_dir:
        raise ApiError(400, "not_a_directory", "a file is shared, not a folder")
    folder = _inside(share, path)
    response = zip_response(request.app.state.settings, adapter_for(location), folder, names,
                            _name_of(share, location),
                            bool((location.options or {}).get("one_filesystem", True)), top=share.path)
    _count_download(request, s, share, _relative(share, folder), "zip")
    return response


@router.get("/api/s/{token}/thumb")
async def share_thumb(token: str, request: Request, path: str = "", s: Session = Depends(db_session)):
    def found():
        share, location = _open(request, s, token, "download")
        rel = _inside(share, path)
        adapter = adapter_for(location)
        location_id = location.id
        s.close()
        return location_id, adapter, rel

    return await thumb_response(request, *await run_in_threadpool(found))


@router.get("/api/s/{token}/text")
def share_text(token: str, request: Request, path: str = "",
               limit: int = Query(TEXT_DEFAULT, ge=1024, le=TEXT_MAX), s: Session = Depends(db_session)):
    share, location = _open(request, s, token, "download")
    if share.max_downloads is not None:
        raise ApiError(403, "previews_off", "files of a link with a download limit are not shown in the browser")
    return text_of(adapter_for(location), _inside(share, path), limit)


# -- collecting files ------------------------------------------------------------------------


def _upload_out(upload: UploadSession, share: Share, offset: int) -> dict:
    # The name as it was sent. Under which name the file is kept when that one is taken is
    # not for the visitor to know: it would tell what is in the folder.
    return {"id": upload.id, "name": _relative(share, upload.path), "size": upload.size, "offset": offset}


def _load_upload(request: Request, s: Session, token: str, upload_id: str) -> tuple[Share, Location, UploadSession]:
    share, location = _open(request, s, token, "upload")
    upload = s.get(UploadSession, upload_id)
    if upload is None or upload.share_id != share.id:
        raise ApiError(404, "not_found", "this upload does not exist or has expired")
    return share, location, upload


def _finish(request: Request, s: Session, share: Share, location: Location, upload: UploadSession) -> dict:
    adapter = adapter_for(location)
    folder = index_ops.parent_of(upload.path)
    path = upload.path
    asked = _relative(share, path)
    for attempt in range(_NAME_TRIES):
        try:
            info = adapter.commit_temp(path, upload.temp_name)
            break
        except (AlreadyExists, IsADirectory):  # the name is taken: never replace, pick another
            # Again if that one was taken meanwhile (two files of one name that end together).
            if attempt == _NAME_TRIES - 1:
                raise ApiError(409, "already_exists", "the file could not be put in place; send it again") from None
            path = join(folder, free_name(adapter, folder, asked.rsplit("/", 1)[-1], False))
    index_ops.record_created(s, location.id, info)
    s.execute(update(Share).where(Share.id == share.id)
              .values(uploaded_bytes=Share.uploaded_bytes + info.size, uploads=Share.uploads + 1,
                      last_used_at=utcnow())
              .execution_options(synchronize_session=False))
    _visitor_audit(request, s, "share.upload", share,
                   details={"path": _relative(share, info.path), "size": info.size})
    s.delete(upload)
    s.commit()
    events.emit("file.created", location_id=location.id, path=info.path, kind="file",
                user_id=share.created_by, share_id=share.id)
    try:
        notify.share_upload(s, share, _relative(share, info.path), info.size)
    except Exception:  # the file is saved; a missing message must not fail the upload
        s.rollback()
        log.exception("could not queue the notification for an upload to share %s", share.id)
    return {"name": asked, "size": info.size}


@router.post("/api/s/{token}/uploads", status_code=201)
def share_upload_start(token: str, body: ShareUploadStart, request: Request, s: Session = Depends(db_session)):
    share, location = _open(request, s, token, "upload")
    _check_limit(request, body.size)
    adapter = adapter_for(location)
    folder = share.path
    try:
        name = normalize(join(folder, _name(body.name))).rsplit("/", 1)[-1]
    except PathError as exc:
        raise ApiError(400, "invalid_name", str(exc)) from None
    # One upload of a link begins at a time (this takes the share's row until the commit
    # below): several that began together would each find room that only one of them has.
    s.execute(update(Share).where(Share.id == share.id).values(updated_at=Share.updated_at)
              .execution_options(synchronize_session=False))
    s.refresh(share)
    pending_bytes, pending_files = shares.pending_uploads(s, share)
    full = None
    if share.upload_limit_bytes is not None:
        left = share.upload_limit_bytes - share.uploaded_bytes - pending_bytes
        if body.size > left:
            full = {"bytes_left": max(0, left)}
    # Files are counted too, begun ones included: an empty file takes none of the bytes.
    if share.max_uploads is not None and share.uploads + pending_files >= share.max_uploads:
        full = {**(full or {}), "files_left": 0}
    if full is not None:
        s.rollback()
        raise ApiError(413, "share_full", "this link cannot take that much more", full)
    # Kept under this name if it is free when the file is complete, else under another.
    # Whether it is free is not looked at now: the answer would tell what is in the folder.
    path = join(folder, name)
    temp = adapter.create_temp(path, check=False)
    now = utcnow()
    upload = UploadSession(id=secrets.token_hex(16), location_id=location.id, user_id=share.created_by,
                           share_id=share.id, path=path, temp_name=temp, size=body.size, received=0,
                           overwrite=False, created_at=now, updated_at=now)
    s.add(upload)
    s.commit()
    out = {**_upload_out(upload, share, 0), "complete": False}
    if body.size == 0:
        out.update(complete=True, file=_finish(request, s, share, location, upload))
    return out


@router.get("/api/s/{token}/uploads/{upload_id}")
def share_upload_status(token: str, upload_id: str, request: Request, s: Session = Depends(db_session)):
    share, location, upload = _load_upload(request, s, token, upload_id)
    offset = adapter_for(location).temp_size(upload.path, upload.temp_name)
    return {**_upload_out(upload, share, offset), "complete": False}


@router.patch("/api/s/{token}/uploads/{upload_id}")
async def share_upload_chunk(token: str, upload_id: str, request: Request,
                             upload_offset: int = Header(alias="Upload-Offset", ge=0),
                             s: Session = Depends(db_session)):
    share, location, upload = await run_in_threadpool(_load_upload, request, s, token, upload_id)
    adapter = adapter_for(location)
    try:
        handle = await run_in_threadpool(adapter.open_temp, upload.path, upload.temp_name, upload_offset)
    except OffsetMismatch as exc:
        raise ApiError(409, "offset_mismatch", exc.message, {"offset": exc.offset}) from None
    try:
        buffer = bytearray()
        async for chunk in request.stream():
            buffer += chunk
            if handle.offset + len(buffer) > upload.size:
                raise ApiError(400, "too_much_data", f"the file was announced as {upload.size} bytes")
            if len(buffer) >= _UPLOAD_BUFFER:
                await run_in_threadpool(handle.write, bytes(buffer))
                buffer.clear()
        if buffer:
            await run_in_threadpool(handle.write, bytes(buffer))
    finally:
        offset = handle.offset
        handle.close()

    def save() -> dict:
        upload.received = offset
        upload.updated_at = utcnow()
        s.commit()
        if offset == upload.size:
            return {"offset": offset, "complete": True, "file": _finish(request, s, share, location, upload)}
        return {"offset": offset, "complete": False}

    return await run_in_threadpool(save)


@router.delete("/api/s/{token}/uploads/{upload_id}", status_code=204)
def share_upload_cancel(token: str, upload_id: str, request: Request, s: Session = Depends(db_session)):
    _share, location, upload = _load_upload(request, s, token, upload_id)
    adapter_for(location).discard_temp(upload.path, upload.temp_name)
    s.delete(upload)
    s.commit()
    return Response(status_code=204)
