# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Looking inside archives, extracting them, removing files from them and packing new ones."""

from __future__ import annotations


import threading
import time
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ...archive_rules import MAX_RULE_LENGTH, MAX_RULES, Rules
from ... import jobsecrets
from ...archive_convert import ARCHIVE_CONVERT, MAX_VOLUME_MB, NEW_PARAM
from ...archive_edit import ARCHIVE_EDIT, MAX_RENAMES
from ...archive_pack import ARCHIVE_CREATE
from ...archives import (CLEAN, EXTRACT, MAX_PASSWORD, NESTED_MAX_DEPTH, PREVIEW_MAX, archive_format, archive_key,
                         check_password, list_archive, read_entry, sevenzip_path, valid_password)
from ...jobs import enqueue
from ...paths import normalize, split
from ...preview import IMAGE, TEXT_DEFAULT, decode_text
from ...storage import adapter_for
from ..deps import Principal, audit, db_session, load_location, principal
from ..errors import ApiError
from ..out import job_out
from .files import _name

router = APIRouter(prefix="/api/locations", tags=["archives"])


# -- passwords -------------------------------------------------------------------------
#
# A password given for an archive (POST .../archive/unlock) is kept in this process's memory
# for whoever gave it (the browser session or API token), for that archive, for half an
# hour since it was last used, so its files can be previewed; it is never stored. A job is
# handed the password through jobsecrets, which removes it when the job ends.

_UNLOCK_SECONDS = 30 * 60
_unlocked: dict[tuple, tuple[str, float]] = {}
_failures: dict[str, list[float]] = {}
_lock = threading.Lock()
_MAX_FAILURES = 20  # wrong passwords in 10 minutes, for one session or token


def _who(p: Principal) -> str:
    if p.session is not None:
        return f"s{p.session.token_hash}"
    return f"t{p.token.token_hash}" if p.token is not None else f"u{p.user.id}"


def _remembered(p: Principal, location_id: int, rel: str) -> str | None:
    now = time.monotonic()
    with _lock:
        for key in [k for k, (_, until) in _unlocked.items() if until < now]:
            del _unlocked[key]
        found = _unlocked.get((_who(p), location_id, rel))
        if found is None:
            return None
        _unlocked[(_who(p), location_id, rel)] = (found[0], now + _UNLOCK_SECONDS)
        return found[0]


def _remember(p: Principal, location_id: int, rel: str, password: str) -> None:
    with _lock:
        if len(_unlocked) > 5000:
            _unlocked.clear()
        _unlocked[(_who(p), location_id, rel)] = (password, time.monotonic() + _UNLOCK_SECONDS)


def _failed(p: Principal) -> None:
    now = time.monotonic()
    with _lock:
        recent = [t for t in _failures.get(_who(p), []) if now - t < 600]
        recent.append(now)
        _failures[_who(p)] = recent


def _too_many_failures(p: Principal) -> bool:
    now = time.monotonic()
    with _lock:
        return len([t for t in _failures.get(_who(p), []) if now - t < 600]) >= _MAX_FAILURES


@router.post("/{location_id}/archive/convert", status_code=202)
def start_convert(location_id: int, body: ConvertIn, request: Request,
                  p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Pack an archive again, in the background: as 7z or zip, with its password kept, taken
    away or changed, split into volumes, or with only the files that can still be read."""
    settings = request.app.state.settings
    location, rel = _archive(s, p, location_id, body.path, "write")
    if not sevenzip_path(settings):
        raise ApiError(400, "no_sevenzip", "this server has no 7-Zip to pack archives again")
    if body.volume_mb and body.format != "7z":
        raise ApiError(400, "bad_volumes", "only 7z archives can be split into volumes")
    source = _password(body.password) or _remembered(p, location.id, rel)
    if body.new_password == "new":
        new = _password(body.new_password_value)
        if new is None:
            raise ApiError(400, "bad_password", "give the new password")
    else:
        new = source if body.new_password == "keep" else None
    if new and body.format == "zip" and not new.isascii():
        raise ApiError(400, "bad_password", "a zip password can only use ASCII letters, digits and symbols; "
                       "choose 7z for others")
    params = {"location_id": location.id, "path": rel, "format": body.format, "level": body.level,
              "volume_mb": body.volume_mb, "rescue": body.rescue, "replace": body.replace}
    if source is not None:
        params[jobsecrets.PARAM] = jobsecrets.put(settings, source)
    if new is not None:
        params[NEW_PARAM] = jobsecrets.put(settings, new)
        if new == source:
            params["same_password"] = True  # a retry asks for one password, not for two
    job = enqueue(s, ARCHIVE_CONVERT, params, location_id=location.id, created_by=p.user.id,
                  concurrency_key=archive_key(location.id, rel))
    audit(request, s, "file.archive_convert", p.user, target_type="path", target_id=f"{location.id}:{rel}",
          details={"format": body.format, "volume_mb": body.volume_mb, "rescue": body.rescue,
                   "replace": body.replace, "password": source is not None, "new_password": body.new_password,
                   "job_id": job.id})
    s.commit()
    return job_out(job)


def _password(value: str | None) -> str | None:
    try:
        return valid_password(value)
    except ValueError as exc:
        raise ApiError(400, "bad_password", str(exc)) from None


def _job_password(params: dict, settings, p: Principal, location_id: int, rel: str | None,
                  given: str | None) -> None:
    """Hand a job the password given now, or the one given for the archive before."""
    password = _password(given) or (_remembered(p, location_id, rel) if rel else None)
    if password is not None:
        params[jobsecrets.PARAM] = jobsecrets.put(settings, password)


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
    password: str | None = Field(default=None, max_length=MAX_PASSWORD)  # else the one given to /archive/unlock
    nested: int = Field(default=0, ge=0, le=NESTED_MAX_DEPTH)  # also extract archives inside, this many levels


class UnlockIn(BaseModel):
    path: str
    password: str = Field(min_length=1, max_length=MAX_PASSWORD)


class EditIn(BaseModel):
    path: str
    rename: list[tuple[str, str]] = Field(default_factory=list, max_length=MAX_RENAMES)  # [old, new] entry paths
    add: list[str] = Field(default_factory=list, max_length=10_000)  # files and folders of one folder
    add_to: str = Field(default="", max_length=4096)  # the folder inside the archive they go into
    on_conflict: Literal["replace", "skip"] = "replace"  # an added file whose name the archive has
    replace: bool = True
    convert_to: Literal["7z", "zip"] = "7z"


class ConvertIn(BaseModel):
    path: str
    format: Literal["7z", "zip"] = "7z"
    level: int = Field(default=5, ge=0, le=9)
    password: str | None = Field(default=None, max_length=MAX_PASSWORD)  # the archive's own (or the one unlocked)
    new_password: Literal["keep", "none", "new"] = "keep"  # what the new archive gets
    new_password_value: str | None = Field(default=None, max_length=MAX_PASSWORD)  # with "new"
    volume_mb: int = Field(default=0, ge=0, le=MAX_VOLUME_MB)  # 7z only: volumes of this many MB
    rescue: bool = False  # leave out the files that cannot be read whole instead of failing
    replace: bool = True


class PackIn(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=10_000)  # files and folders of one folder
    dest: str | None = None  # default: that folder
    name: str = Field(min_length=1, max_length=255)  # ".zip" or ".7z" is added when missing
    format: Literal["zip", "7z"] = "zip"
    level: int = Field(default=5, ge=0, le=9)  # 0 stores without compressing
    password: str | None = Field(default=None, max_length=MAX_PASSWORD)  # zip: AES-256; 7z: names encrypted too


class CleanIn(RulesIn):
    path: str
    replace: bool = True  # the original goes to the trash; otherwise the new one gets a new name
    convert_to: Literal["7z", "zip"] = "7z"  # for RAR and split archives, which cannot be changed
    entries: list[str] = Field(default_factory=list, max_length=10_000)  # ticked entries, with the rules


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
    password = _remembered(p, location_id, rel)
    return {**list_archive(request.app.state.settings, location_id, adapter, rel, password).out(),
            "unlocked": password is not None}


@router.post("/{location_id}/archive/unlock")
def archive_unlock(location_id: int, body: UnlockIn, request: Request,
                   p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Check a password for an encrypted archive and keep it for this session (half an
    hour), so its files can be listed and previewed; the archive's listing."""
    location, rel = _archive(s, p, location_id, body.path)
    password = _password(body.password)
    if _too_many_failures(p):
        raise ApiError(429, "too_many_passwords", "too many wrong passwords; wait a few minutes")
    adapter = adapter_for(location)
    s.close()
    try:
        listing = check_password(request.app.state.settings, location_id, adapter, rel, password)
    except Exception as exc:
        if getattr(exc, "code", "") == "wrong_password":
            _failed(p)
        raise
    _remember(p, location_id, rel, password)
    return {**listing.out(), "unlocked": True}


@router.get("/{location_id}/archive/text")
def archive_text(location_id: int, path: str, entry: str, request: Request,
                 p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """The start of a text file inside an archive, like /text for ordinary files."""
    location, rel = _archive(s, p, location_id, path)
    adapter = adapter_for(location)
    s.close()
    raw, size = read_entry(request.app.state.settings, location_id, adapter, rel, entry, TEXT_DEFAULT,
                           partial=True, password=_remembered(p, location_id, rel))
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
    raw, _size = read_entry(request.app.state.settings, location_id, adapter, rel, entry, PREVIEW_MAX["image"],
                            password=_remembered(p, location_id, rel))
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
              **({"nested": body.nested} if body.nested else {}), **(rules.out() if rules else {})}
    _job_password(params, request.app.state.settings, p, location.id, rel, body.password)
    job = enqueue(s, EXTRACT, params, location_id=location.id, created_by=p.user.id)
    audit(request, s, "file.extract", p.user, target_type="path", target_id=f"{location.id}:{rel}",
          details={"dest": dest, "into_folder": body.into_folder, "flatten": body.flatten,
                   "skip_junk": body.skip_junk, "on_conflict": body.on_conflict, "trash_source": body.trash_source,
                   "entries": len(body.entries), "nested": body.nested,
                   "password": jobsecrets.PARAM in params, **(rules.out() if rules else {}), "job_id": job.id})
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
    if not rules and not body.entries:
        raise ApiError(400, "no_rules", "say which files to remove from the archive")
    if any(len(x) > 4096 for x in body.entries):
        raise ApiError(400, "invalid_path", "an entry path is too long")
    job = enqueue(s, CLEAN, {"location_id": location.id, "path": rel, "replace": body.replace,
                             "convert_to": body.convert_to, **(rules.out() if rules else {}),
                             **({"entries": body.entries} if body.entries else {})},
                  location_id=location.id, created_by=p.user.id, concurrency_key=archive_key(location.id, rel))
    audit(request, s, "file.archive_clean", p.user, target_type="path", target_id=f"{location.id}:{rel}",
          details={"replace": body.replace, "convert_to": body.convert_to, **(rules.out() if rules else {}),
                   "entries": len(body.entries), "job_id": job.id})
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
    password = _password(body.password)
    if password and body.format == "zip" and not password.isascii():
        raise ApiError(400, "bad_password", "a zip password can only use ASCII letters, digits and symbols; "
                       "choose 7z for others")
    if (body.format == "7z" or password) and not sevenzip_path(request.app.state.settings):
        raise ApiError(400, "no_sevenzip", "this server has no 7-Zip to write 7z or encrypted archives")
    dest = normalize(body.dest) if body.dest is not None else split(paths[0])[0]
    params = {"location_id": location.id, "paths": paths, "dest": dest, "name": _name(body.name),
              "format": body.format, "level": body.level}
    _job_password(params, request.app.state.settings, p, location.id, None, password)
    job = enqueue(s, ARCHIVE_CREATE, params, location_id=location.id, created_by=p.user.id)
    audit(request, s, "file.archive_create", p.user, target_type="path", target_id=f"{location.id}:{dest}",
          details={"count": len(paths), "name": params["name"], "format": body.format,
                   "password": password is not None, "job_id": job.id})
    s.commit()
    return job_out(job)


@router.post("/{location_id}/archive/edit", status_code=202)
def start_edit(location_id: int, body: EditIn, request: Request,
               p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Rename entries of an archive and add files and folders to it, in the background. A
    new archive is written and checked first; with ``replace`` the original then goes to
    the trash and the new one takes its name. RAR and split archives become 7z (or zip)."""
    location, rel = _archive(s, p, location_id, body.path, "write")
    if not body.rename and not body.add:
        raise ApiError(400, "nothing_to_change", "say what to add or rename")
    adds = [normalize(x) for x in body.add]
    if adds and (any(not x for x in adds) or len({split(x)[0] for x in adds}) != 1):
        raise ApiError(400, "invalid_path", "choose files and folders in one folder")
    if any(len(a) > 4096 or len(b) > 4096 for a, b in body.rename):
        raise ApiError(400, "invalid_path", "an entry path is too long")
    params = {"location_id": location.id, "path": rel, "rename": [list(x) for x in body.rename], "add": adds,
              "add_to": body.add_to, "on_conflict": body.on_conflict, "replace": body.replace,
              "convert_to": body.convert_to}
    job = enqueue(s, ARCHIVE_EDIT, params, location_id=location.id, created_by=p.user.id,
                  concurrency_key=archive_key(location.id, rel))
    audit(request, s, "file.archive_edit", p.user, target_type="path", target_id=f"{location.id}:{rel}",
          details={"rename": len(body.rename), "add": len(adds), "add_to": body.add_to,
                   "on_conflict": body.on_conflict, "replace": body.replace, "job_id": job.id})
    s.commit()
    return job_out(job)
