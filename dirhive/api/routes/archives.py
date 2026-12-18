# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Looking inside archives and extracting them."""

from __future__ import annotations


from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ...archives import EXTRACT, PREVIEW_MAX, archive_format, list_archive, read_entry
from ...jobs import enqueue
from ...paths import normalize, split
from ...preview import IMAGE, TEXT_DEFAULT, decode_text
from ...storage import adapter_for
from ..deps import Principal, audit, db_session, load_location, principal
from ..errors import ApiError
from ..out import job_out

router = APIRouter(prefix="/api/locations", tags=["archives"])


class ExtractIn(BaseModel):
    path: str
    dest: str | None = None  # default: the archive's folder
    into_folder: bool = True  # into a new folder named after the archive


def _archive(s: Session, p: Principal, location_id: int, path: str, need: str = "read"):
    location, _ = load_location(s, p, location_id, need)
    rel = normalize(path)
    if not rel or archive_format(split(rel)[1]) is None:
        raise ApiError(400, "not_an_archive", "this is not an archive DirHive can open")
    return location, rel


@router.get("/{location_id}/archive")
def archive_contents(location_id: int, path: str, request: Request,
                     p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Everything in an archive (up to 100,000 entries). Paths are as the archive has
    them; directories may be missing when the archive does not list them."""
    location, rel = _archive(s, p, location_id, path)
    adapter = adapter_for(location)
    s.close()  # reading a large archive takes a while
    return list_archive(request.app.state.settings, location_id, adapter, rel).out()


@router.get("/{location_id}/archive/text")
def archive_text(location_id: int, path: str, entry: str, request: Request,
                 p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """The start of a text file inside an archive, like /text for ordinary files."""
    location, rel = _archive(s, p, location_id, path)
    adapter = adapter_for(location)
    s.close()
    raw, size = read_entry(request.app.state.settings, location_id, adapter, rel, entry, TEXT_DEFAULT,
                           partial=True)
    preview = decode_text(raw, size)
    return {"text": preview.text, "encoding": preview.encoding, "truncated": preview.truncated,
            "binary": preview.binary, "size": preview.size}


@router.get("/{location_id}/archive/image")
def archive_image(location_id: int, path: str, entry: str, request: Request,
                  p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """An image inside an archive (at most 50 MB), to be shown in the browser."""
    location, rel = _archive(s, p, location_id, path)
    name = entry.rsplit("/", 1)[-1]
    ext = name.rpartition(".")[2].lower() if "." in name else ""
    if ext not in IMAGE:
        raise ApiError(400, "not_an_image", "this file is not an image the browser can show")
    adapter = adapter_for(location)
    s.close()
    raw, _size = read_entry(request.app.state.settings, location_id, adapter, rel, entry, PREVIEW_MAX["image"])
    return Response(raw, media_type=IMAGE[ext], headers={
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        "Cache-Control": "private, max-age=3600",
    })


@router.post("/{location_id}/extract", status_code=202)
def start_extract(location_id: int, body: ExtractIn, request: Request,
                  p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Extract an archive in the background into a new folder named after it (or straight
    into ``dest``, renaming what is taken). Encrypted archives are refused."""
    location, rel = _archive(s, p, location_id, body.path, "write")
    dest = normalize(body.dest) if body.dest is not None else split(rel)[0]
    job = enqueue(s, EXTRACT, {"location_id": location.id, "path": rel, "dest": dest,
                               "into_folder": body.into_folder},
                  location_id=location.id, created_by=p.user.id)
    audit(request, s, "file.extract", p.user, target_type="path", target_id=f"{location.id}:{rel}",
          details={"dest": dest, "into_folder": body.into_folder, "job_id": job.id})
    s.commit()
    return job_out(job)
