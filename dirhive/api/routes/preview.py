# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Text previews and thumbnails. Files are opened through the storage adapter, as always."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ... import preview
from ...paths import normalize
from ...preview import TEXT_DEFAULT, TEXT_MAX, Busy, NoThumbnail, StillMaking, read_text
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
async def thumb(location_id: int, path: str, request: Request,
                p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """A thumbnail of an image or video, at most 320 pixels on its longer side.

    404 no_thumbnail when there is none: an unknown or broken file, or one the server could
    not make in time (30 seconds for a picture, 45 for a video), which is tried again when
    asked for ten minutes later. 503 busy when too many are being made, or when this one
    takes more than 20 seconds (it is made all the same: ask again). Add the file's
    modification time to the URL: the answer is cached.
    """
    def found():
        location, rel = _file(s, p, location_id, path)
        adapter = adapter_for(location)
        s.close()  # making one can take seconds: do not hold a database connection meanwhile
        return adapter, rel

    return await thumb_response(request, location_id, *await run_in_threadpool(found))


async def thumb_response(request: Request, location_id: int, adapter, rel: str) -> FileResponse:
    """The thumbnail of ``rel``. While it waits for one to be made, the request takes no
    thread: a page of pictures asks for dozens at once, and they are made a few at a time."""
    settings = request.app.state.settings
    try:
        made = await run_in_threadpool(preview.cached_thumbnail, settings, location_id, adapter, rel)
        if made is None:
            asked = preview.ask_thumbnail(settings, location_id, adapter, rel)
            try:
                made = await asyncio.wait_for(asyncio.wrap_future(asked), preview.THUMB_WAIT)
            except TimeoutError:
                # Its turn had not come: it is dropped, there are too many before it. Being
                # made by now: it goes on, and is there for the request that asks again.
                raise (Busy() if asked.cancel() else StillMaking()) from None
    except NoThumbnail:
        raise ApiError(404, "no_thumbnail", "there is no thumbnail for this file") from None
    except StillMaking:
        raise ApiError(503, "busy", "the thumbnail is still being made; try again") from None
    except Busy:
        raise ApiError(503, "busy", "too many thumbnails are being made; try again") from None
    file, media_type = made
    return FileResponse(file, media_type=media_type,
                        headers={"Cache-Control": "private, max-age=604800"})
