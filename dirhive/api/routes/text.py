# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Merging text files and removing repeated lines (a background job, see textmerge.py)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ...jobs import enqueue
from ...paths import normalize, split
from ...textmerge import TEXT_MERGE
from ..deps import Principal, audit, db_session, load_location, principal
from ..errors import ApiError
from ..out import job_out
from .files import _name

router = APIRouter(prefix="/api/locations", tags=["files"])


class MergeIn(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=10_000)  # files and folders, in order
    dest: str | None = None  # default: the folder of the first path
    name: str = Field(min_length=1, max_length=255)  # a taken name gets a number
    recursive: bool = True  # folders: also their subfolders
    extensions: list[str] = Field(default_factory=lambda: ["txt"], max_length=50)  # files taken from folders
    dedupe: bool = True  # remove repeated lines, keeping the first
    ignore_case: bool = False  # "ABC" and "abc" are repeats
    trim: bool = False  # remove spaces at the start and end of lines
    drop_empty: bool = False  # remove empty lines (also lines of only spaces)
    headers: bool = False  # start each file's part with "==> path <=="
    newline: Literal["lf", "crlf"] = "lf"


@router.post("/{location_id}/text/merge", status_code=202)
def start_merge(location_id: int, body: MergeIn, request: Request,
                p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Merge text files (and the text files in folders) into a new UTF-8 file, in the
    background; one file with ``dedupe`` removes its repeated lines into a new file."""
    location, _ = load_location(s, p, location_id, "write")
    paths = [normalize(x) for x in body.paths]
    if any(not x for x in paths) and len(paths) > 1:
        raise ApiError(400, "invalid_path", "the location root cannot be merged with other paths")
    dest = normalize(body.dest) if body.dest is not None else split(paths[0])[0]
    params = {"location_id": location.id, "paths": paths, "dest": dest, "name": _name(body.name),
              **body.model_dump(exclude={"paths", "dest", "name"})}
    job = enqueue(s, TEXT_MERGE, params, location_id=location.id, created_by=p.user.id)
    audit(request, s, "file.text_merge", p.user, target_type="path", target_id=f"{location.id}:{dest}",
          details={"count": len(paths), "name": params["name"], "dedupe": body.dedupe, "job_id": job.id})
    s.commit()
    return job_out(job)
