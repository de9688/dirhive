# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Editing text files in the browser.

GET /api/locations/{id}/edit?path=   the whole file, decoded, and what is needed to save it
PUT /api/locations/{id}/edit         save it (or, with no version, create a new file)

A save says which version of the file it was made from; if the file has changed since
(someone else saved it, or it was replaced over WebDAV), it is refused with 409 changed,
and the client can save again with the version it was told about. The first save of an
editing session can put the old version in the trash, so a bad edit can be undone.
"""

from __future__ import annotations

import os
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ... import bookmarks, events, index_ops
from ...models import TrashItem
from ...paths import normalize
from ...storage import adapter_for
from ...storage.base import StorageError, entry_info
from ...textedit import EDIT_MAX, NotEditable, decode_for_edit, encode_for_save, version_of
from ...types import ns_to_datetime, utcnow
from ..deps import RANK, Principal, audit, db_session, load_location, principal
from ..errors import ApiError
from ..out import entry_out
from .files import _info_out

router = APIRouter(prefix="/api/locations", tags=["files"])


class EditSave(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    text: str = Field(max_length=EDIT_MAX)
    version: str | None = Field(default=None, max_length=64)  # None: a new file
    encoding: Literal["utf-8", "gb18030", "utf-16-le", "utf-16-be"] = "utf-8"
    bom: bool = False
    newline: Literal["lf", "crlf", "cr"] = "lf"
    keep_previous: bool = False  # put the version being replaced in the trash


def _path(path: str) -> str:
    rel = normalize(path)
    if not rel:
        raise ApiError(400, "is_a_directory", "the location root is a folder")
    return rel


def _stat_or_none(adapter, rel: str):
    try:
        return adapter.stat(rel)
    except StorageError as exc:
        if exc.code == "not_found":
            return None
        raise


@router.get("/{location_id}/edit")
def open_for_edit(location_id: int, path: str, p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, rank = load_location(s, p, location_id, "read")
    rel = _path(path)
    handle = adapter_for(location).open_read(rel)
    try:
        st = os.fstat(handle.fileno())
        if st.st_size > EDIT_MAX:
            raise ApiError(413, "too_large", f"files over {EDIT_MAX // (1024 * 1024)} MB cannot be edited here")
        raw = handle.read(EDIT_MAX + 1)
    finally:
        handle.close()
    if len(raw) > EDIT_MAX:  # it grew while being read
        raise ApiError(413, "too_large", f"files over {EDIT_MAX // (1024 * 1024)} MB cannot be edited here")
    try:
        doc = decode_for_edit(raw)
    except NotEditable as exc:
        raise ApiError(415, exc.code, exc.message) from None
    info = entry_info(rel, rel.rsplit("/", 1)[-1], st)
    return {"path": rel, "name": info.name, "text": doc.text, "encoding": doc.encoding, "bom": doc.bom,
            "newline": doc.newline, "mixed_newlines": doc.mixed_newlines, "version": version_of(info),
            "size": info.size, "mtime": ns_to_datetime(info.mtime_ns), "writable": rank >= RANK["write"],
            "max_bytes": EDIT_MAX}


@router.put("/{location_id}/edit")
def save_text(location_id: int, body: EditSave, request: Request,
              p: Principal = Depends(principal), s: Session = Depends(db_session)):
    location, _ = load_location(s, p, location_id, "write")
    rel = _path(body.path)
    try:
        data = encode_for_save(body.text, body.encoding, body.bom, body.newline)
    except UnicodeEncodeError:
        raise ApiError(400, "cannot_encode", f"the text has characters that {body.encoding} cannot hold") from None
    limit = request.app.state.settings.max_upload_bytes
    if len(data) > EDIT_MAX or (limit and len(data) > limit):
        raise ApiError(413, "too_large", "the text is too long to save here")
    adapter = adapter_for(location)
    current = _stat_or_none(adapter, rel)
    if body.version is None:
        if current is not None:
            raise ApiError(409, "already_exists", "something with this name already exists")
    elif current is None or current.kind != "file" or version_of(current) != body.version:
        changed = current if current is not None and current.kind == "file" else None
        raise ApiError(409, "changed", "the file changed after it was opened", {
            "version": version_of(changed) if changed else None,
            "size": changed.size if changed else None,
            "mtime": ns_to_datetime(changed.mtime_ns).isoformat() if changed else None,
        })

    pending = adapter.begin_write(rel, overwrite=current is not None)
    trash_id = None
    try:
        pending.write(data)
        if current is not None and body.keep_previous and current.size > 0:
            # The old version goes to the trash just before the new one takes its place.
            trash_path = adapter.move_to_trash(rel)
            # The file's share links are lost with it, until the new version is in its place
            # (or, if that fails, the old one is restored: found by this time).
            now = utcnow()
            size, files, _ = index_ops.record_removed(s, location.id, rel, when=now)
            item = TrashItem(location_id=location.id, original_path=rel, trash_path=trash_path, kind="file",
                             size=size or current.size, files=files or 1, deleted_by=p.user.id,
                             deleted_at=now)
            s.add(item)
            s.commit()
            trash_id = item.id
            events.emit("file.removed", location_id=location.id, path=rel, user_id=p.user.id, trashed=True)
        info = pending.commit()
    except BaseException:
        pending.abort()
        raise
    entry = index_ops.record_created(s, location.id, info)
    bookmarks.record_recent(s, p.user.id, location.id, rel, "file")
    audit(request, s, "file.edit", p.user, target_type="path", target_id=f"{location.id}:{rel}",
          details={"size": info.size, "created": current is None, "trash_id": trash_id})
    s.commit()
    events.emit("file.created", location_id=location.id, path=rel, kind="file", user_id=p.user.id)
    return {"entry": entry_out(entry) if entry is not None else _info_out(info), "version": version_of(info),
            "trash_id": trash_id}
