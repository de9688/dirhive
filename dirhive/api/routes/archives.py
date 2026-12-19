# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Looking inside archives, extracting them, removing files from them and packing new ones."""

from __future__ import annotations


from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ...archive_rules import MAX_RULE_LENGTH, MAX_RULES, Rules
from ...archive_pack import ARCHIVE_CREATE
from ...archives import CLEAN, EXTRACT, PREVIEW_MAX, archive_format, list_archive, read_entry, sevenzip_path
from ...jobs import enqueue
from ...paths import normalize, split
from ...preview import IMAGE, TEXT_DEFAULT, decode_text
from ...storage import adapter_for
from ..deps import Principal, audit, db_session, load_location, principal
from ..errors import ApiError
from ..out import job_out
from .files import _name

router = APIRouter(prefix="/api/locations", tags=["archives"])


class RulesIn(BaseModel):
    # Which entries: files ending with one of the extensions, or entries matching a pattern
    # (see archive_rules.py). Both empty: every entry (extract) / refused (clean).
    extensions: list[str] = Field(default_factory=list, max_length=MAX_RULES)
    patterns: list[str] = Field(default_factory=list, max_length=MAX_RULES)

    def rules(self) -> Rules:
        if any(len(x) > MAX_RULE_LENGTH for x in (*self.extensions, *self.patterns)):
            raise ApiError(400, "bad_rules", f"a rule is longer than {MAX_RULE_LENGTH} characters")
        try:
            return Rules.parse(self.extensions, self.patterns)
        except ValueError:
            raise ApiError(400, "bad_rules", "there are too many rules") from None


class ExtractIn(RulesIn):
    path: str
    dest: str | None = None  # default: the archive's folder
    into_folder: bool = True  # into a new folder named after the archive
    flatten: bool = False  # every file straight into the target, without the archive's folders
    skip_junk: bool = True  # leave out __MACOSX, ._name files and .DS_Store
    entries: list[str] = Field(default_factory=list, max_length=10_000)  # ticked entries (and what is below them)
    on_conflict: Literal["rename", "skip", "replace"] = "rename"  # replace: what was there goes to the trash
    trash_source: bool = False  # afterwards, the archive (every volume) goes to the trash


class PackIn(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=10_000)  # files and folders of one folder
    dest: str | None = None  # default: that folder
    name: str = Field(min_length=1, max_length=255)  # ".zip" or ".7z" is added when missing
    format: Literal["zip", "7z"] = "zip"
    level: int = Field(default=5, ge=0, le=9)  # 0 stores without compressing


class CleanIn(RulesIn):
    path: str
    replace: bool = True  # the original goes to the trash; otherwise the new one gets a new name
    convert_to: Literal["7z", "zip"] = "7z"  # for RAR and split archives, which cannot be changed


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
    rules = body.rules()
    dest = normalize(body.dest) if body.dest is not None else split(rel)[0]
    if any(len(x) > 4096 for x in body.entries):
        raise ApiError(400, "invalid_path", "an entry path is too long")
    params = {"location_id": location.id, "path": rel, "dest": dest, "into_folder": body.into_folder,
              "flatten": body.flatten, "skip_junk": body.skip_junk, "on_conflict": body.on_conflict,
              "trash_source": body.trash_source, **({"entries": body.entries} if body.entries else {}),
              **(rules.out() if rules else {})}
    job = enqueue(s, EXTRACT, params, location_id=location.id, created_by=p.user.id)
    audit(request, s, "file.extract", p.user, target_type="path", target_id=f"{location.id}:{rel}",
          details={"dest": dest, "into_folder": body.into_folder, "flatten": body.flatten,
                   "skip_junk": body.skip_junk, "on_conflict": body.on_conflict, "trash_source": body.trash_source,
                   "entries": len(body.entries),
                   **(rules.out() if rules else {}), "job_id": job.id})
    s.commit()
    return job_out(job)


@router.post("/{location_id}/archive/clean", status_code=202)
def start_clean(location_id: int, body: CleanIn, request: Request,
                p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Remove the entries the rules choose from an archive, in the background. A new
    archive is written and checked first; with ``replace`` the original then goes to the
    trash and the new one takes its name. RAR and split archives become 7z (or zip)."""
    location, rel = _archive(s, p, location_id, body.path, "write")
    rules = body.rules()
    if not rules:
        raise ApiError(400, "no_rules", "say which files to remove from the archive")
    job = enqueue(s, CLEAN, {"location_id": location.id, "path": rel, "replace": body.replace,
                             "convert_to": body.convert_to, **rules.out()},
                  location_id=location.id, created_by=p.user.id)
    audit(request, s, "file.archive_clean", p.user, target_type="path", target_id=f"{location.id}:{rel}",
          details={"replace": body.replace, "convert_to": body.convert_to, **rules.out(), "job_id": job.id})
    s.commit()
    return job_out(job)


@router.post("/{location_id}/archive/create", status_code=202)
def start_pack(location_id: int, body: PackIn, request: Request,
               p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Pack files and folders of one folder into a new zip or 7z archive, in the background.
    The archive is checked before it gets its name; a taken name gets a number."""
    location, _ = load_location(s, p, location_id, "write")
    paths = [normalize(x) for x in body.paths]
    if any(not x for x in paths) or len({split(x)[0] for x in paths}) != 1:
        raise ApiError(400, "invalid_path", "choose files and folders in one folder")
    if body.format == "7z" and not sevenzip_path(request.app.state.settings):
        raise ApiError(400, "no_sevenzip", "this server has no 7-Zip to write 7z archives")
    dest = normalize(body.dest) if body.dest is not None else split(paths[0])[0]
    params = {"location_id": location.id, "paths": paths, "dest": dest, "name": _name(body.name),
              "format": body.format, "level": body.level}
    job = enqueue(s, ARCHIVE_CREATE, params, location_id=location.id, created_by=p.user.id)
    audit(request, s, "file.archive_create", p.user, target_type="path", target_id=f"{location.id}:{dest}",
          details={"count": len(paths), "name": params["name"], "format": body.format, "job_id": job.id})
    s.commit()
    return job_out(job)
