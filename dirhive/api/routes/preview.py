# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Text previews and thumbnails. Files are opened through the storage adapter, as always."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from ...paths import normalize
from ...preview import TEXT_DEFAULT, TEXT_MAX, Busy, NoThumbnail, read_text, thumbnail
from ...storage import adapter_for
from ..deps import Principal, db_session, load_location, principal
from ..errors import ApiError

router = APIRouter(prefix="/api/locations", tags=["preview"])


def _file(s: Session, p: Principal, location_id: int, path: str):
    location, _ = load_location(s, p, location_id, "read")
    rel = normalize(path)
    if not rel:
        raise ApiError(400, "is_a_directory", "the location root is a folder")
    return location, rel


@router.get("/{location_id}/text")
def text_preview(location_id: int, path: str, limit: int = Query(TEXT_DEFAULT, ge=1024, le=TEXT_MAX),
                 p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """The start of a text file, decoded (UTF-8, UTF-16 with a byte order mark, or GB18030)."""
    location, rel = _file(s, p, location_id, path)
    return text_of(adapter_for(location), rel, limit)


def text_of(adapter, rel: str, limit: int) -> dict:
    handle = adapter.open_read(rel)
    try:
        preview = read_text(handle, limit)
    finally:
        handle.close()
    return {"text": preview.text, "encoding": preview.encoding, "truncated": preview.truncated,
            "binary": preview.binary, "size": preview.size}


@router.get("/{location_id}/thumb")
def thumb(location_id: int, path: str, request: Request,
          p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """A thumbnail of an image or video, at most 320 pixels on its longer side.

    404 no_thumbnail when there is none (an unknown or broken file); 503 busy when too many
    are being made. Add the file's modification time to the URL: the answer is cached.
    """
    location, rel = _file(s, p, location_id, path)
    adapter = adapter_for(location)
    s.close()  # making one can take seconds: do not hold a database connection meanwhile
    return thumb_response(request, location_id, adapter, rel)


def thumb_response(request: Request, location_id: int, adapter, rel: str) -> FileResponse:
    try:
        file, media_type = thumbnail(request.app.state.settings, location_id, adapter, rel)
    except NoThumbnail:
        raise ApiError(404, "no_thumbnail", "there is no thumbnail for this file") from None
    except Busy:
        raise ApiError(503, "busy", "too many thumbnails are being made; try again") from None
    return FileResponse(file, media_type=media_type,
                        headers={"Cache-Control": "private, max-age=604800"})
