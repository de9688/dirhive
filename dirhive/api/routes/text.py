# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Merging, tidying, splitting, comparing and counting text files (background jobs, see
textmerge.py and texttools.py)."""

from __future__ import annotations

from typing import Literal

import json

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field, StrictInt, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...jobs import enqueue
from ...models import TextPreset
from ...types import utcnow
from ...paths import normalize, split
from ...storage import adapter_for
from ...textmerge import TEXT_MERGE, _wanted, check_steps, extensions_of, folder_of
from ...texttools import (EACH_FILES, MAX_PARTS, MAX_TOP, TEXT_APPEND, TEXT_COMPARE, TEXT_JOIN, TEXT_SPLIT, TEXT_STATS,
                          check_key, detect_each, detect_structure, spread)
from ..deps import Principal, audit, db_session, load_location, principal
from ..errors import ApiError
from ..out import job_out
from .files import _name

router = APIRouter(prefix="/api/locations", tags=["files"])
DETECT_FILES = 20  # files sampled to find the structure of lines, from among the first
DETECT_AMONG = 2000
presets_router = APIRouter(prefix="/api", tags=["text"])

Text = Field(default="", max_length=1000)


class ColumnIn(BaseModel):
    separator: str = Field(min_length=1, max_length=20)  # ":", "----", "\t", ","
    fields: str = Field(min_length=1, max_length=200)  # "2", "1,3", "2-4", "3-"


class ReplaceIn(BaseModel):
    find: str = Field(min_length=1, max_length=1000)
    to: str = Text
    regex: bool = False
    ignore_case: bool = False


class FilterIn(BaseModel):
    mode: Literal["keep", "drop"] = "keep"  # keep the lines with any of the words, or drop them
    words: list[str] = Field(default_factory=list, max_length=200)
    regex: bool = False
    ignore_case: bool = True


class CheckIn(BaseModel):
    format: Literal["email", "phone", "mobile_cn", "integer", "number", "url", "ipv4", "date", "hex",
                    "letters_digits", "address", "regex"]
    pattern: str | None = Field(default=None, max_length=1000)  # format "regex"
    separator: str | None = Field(default=None, min_length=1, max_length=20)  # none: the whole line
    fields: str = Field(default="1", min_length=1, max_length=200)
    keep: Literal["valid", "invalid"] = "valid"


ColumnType = Literal["text", "email", "phone", "mobile_cn", "integer", "number", "url", "ipv4", "date", "hex",
                     "letters_digits", "address"]


class StructurePickIn(BaseModel):
    """Columns to write for one format in a per-file preview."""
    separator: str = Field(min_length=1, max_length=20)
    columns: int = Field(ge=2, le=1000)
    fields: list[StrictInt] = Field(min_length=1, max_length=1000)


class StructureIn(BaseModel):
    # each: every file is checked against a structure of its own, found when the job runs (then
    # separator, if given, is the only one tried, and columns and types are not given)
    each: bool = False
    separator: str | None = Field(default=None, min_length=1, max_length=20)
    columns: int | None = Field(default=None, ge=2, le=1000)  # exactly this many columns
    mode: Literal["keep", "drop"] = "keep"  # keep only those lines, or remove them
    types: list[ColumnType | None] = Field(default_factory=list, max_length=1000)  # each column's format
    typed: bool = False  # each: every file's columns of the formats found in it
    picks: list[StructurePickIn] = Field(default_factory=list, max_length=EACH_FILES)
    unmatched_folder: str | None = Field(default=None, min_length=1, max_length=255)
    unmatched_parent: str | None = Field(default=None, max_length=4096)  # absent: dest, empty: location root
    out: str | None = Field(default=None, min_length=1, max_length=20)  # the columns kept joined by this

    @model_validator(mode="after")
    def _shape(self):
        if self.unmatched_parent is not None and self.unmatched_folder is None:
            raise ValueError("unmatched_parent requires unmatched_folder")
        if not self.each and (self.separator is None or self.columns is None):
            raise ValueError("give the separator and the number of columns, or each")
        if self.each and (self.columns is not None or self.types):
            raise ValueError("with each, every file's columns are found when the job runs")
        return self


class Sources(BaseModel):
    recursive: bool = True  # folders: also their subfolders
    extensions: list[str] = Field(default_factory=lambda: ["txt"], max_length=50)  # files taken from folders


class MergeIn(Sources):
    paths: list[str] = Field(min_length=1, max_length=10_000)  # files and folders, in order
    dest: str | None = None  # default: the folder of the first path
    name: str = Field(min_length=1, max_length=255)  # a taken name gets a number
    trim: bool = False  # remove spaces at the start and end of lines
    column: ColumnIn | None = None  # keep only some columns
    replace: list[ReplaceIn] = Field(default_factory=list, max_length=20)
    filter: FilterIn | None = None
    min_length: int | None = Field(default=None, ge=0, le=1_000_000)
    max_length: int | None = Field(default=None, ge=0, le=1_000_000)
    # The lines dropped for their length go to this new file instead (one merged file only).
    length_rest: str | None = Field(default=None, min_length=1, max_length=255)
    # Each line length to a file of its own: "stem" + length_suffix + ext; the lines outside
    # min_length..max_length to "stem" + other_suffix + ext. With each, both lengths are needed.
    by_length: bool = False
    length_suffix: str = Field(default="-{n}", max_length=50)
    other_suffix: str = Field(default="-other", min_length=1, max_length=50)
    trash_sources: bool = False  # one merged file: afterwards the files read go to the trash
    drop_empty: bool = False  # remove empty lines (also lines of only spaces)
    check: CheckIn | None = None  # keep the lines whose columns have a format (or the others)
    structure: StructureIn | None = None  # keep (or drop) the lines of exactly this structure
    dedupe: bool = True  # remove repeated lines, keeping the first
    dedupe_key: ColumnIn | None = None  # repeats by these columns only; the line is kept whole
    keep: Literal["first", "last"] = "first"  # which copy of a repeat stays
    each: bool = False  # tidy every file on its own instead of merging them
    each_mode: Literal["new", "replace"] = "new"  # each: a new file next to it, or in its place (to the trash)
    name_suffix: str | None = Field(default=None, max_length=50)  # each, new: "stem" + this + ext
    ignore_case: bool = False  # "ABC" and "abc" are repeats (and sort together)
    case: Literal["none", "upper", "lower"] = "none"
    sort: Literal["none", "asc", "desc", "shuffle"] = "none"
    sort_numeric: bool = False  # lines starting with a number sort by it
    prefix: str = Text  # put before every line written
    suffix: str = Text  # put after every line written
    headers: bool = False  # start each file's part with "==> path <==" (not when sorting)
    newline: Literal["lf", "crlf"] = "lf"


class SplitIn(BaseModel):
    path: str
    by: Literal["lines", "bytes", "parts", "rule"] = "lines"
    count: int = Field(default=1, ge=1, le=1 << 50)  # lines or bytes a part, or how many parts
    rule: Literal["first_char", "domain", "column"] | None = None  # with "by": "rule"
    separator: str | None = Field(default=None, min_length=1, max_length=20)  # rule "column"
    field: int | None = Field(default=None, ge=1, le=1000)  # rule "column": which column, from 1
    dest: str | None = None  # default: the file's folder
    name: str | None = Field(default=None, max_length=255)  # the new folder; default "stem (split)"


class CompareIn(Sources):
    a: list[str] = Field(min_length=1, max_length=10_000)
    b: list[str] = Field(min_length=1, max_length=10_000)
    mode: Literal["only_a", "both", "only_b"] = "only_a"
    key: ColumnIn | None = None  # match lines by these columns (the line is kept whole)
    ignore_case: bool = False
    trim: bool = True
    dedupe: bool = True
    dest: str | None = None  # default: the folder of the first file kept from
    name: str = Field(min_length=1, max_length=255)
    newline: Literal["lf", "crlf"] = "lf"


class JoinIn(Sources):
    a: list[str] = Field(min_length=1, max_length=10_000)  # every line of these is written
    b: list[str] = Field(min_length=1, max_length=10_000)  # looked up by the key
    key: ColumnIn  # A's key columns (and B's, unless key_b)
    key_b: ColumnIn | None = None
    take: Literal["rest", "line"] = "rest"  # B's other columns, or its whole line
    unmatched: Literal["keep", "drop"] = "keep"  # A's lines without a match
    ignore_case: bool = False
    trim: bool = True
    dest: str | None = None  # default: the folder of the first A path
    name: str = Field(min_length=1, max_length=255)
    newline: Literal["lf", "crlf"] = "lf"


class AppendIn(Sources):
    paths: list[str] = Field(min_length=1, max_length=10_000)  # where the new lines come from
    target: str = Field(min_length=1)  # the master file, changed in place
    key: ColumnIn | None = None  # new by these columns only
    ignore_case: bool = False
    trim: bool = True


class StatsIn(Sources):
    paths: list[str] = Field(min_length=1, max_length=10_000)
    ignore_case: bool = False
    trim: bool = False
    top: int = Field(default=20, ge=1, le=MAX_TOP)
    group: Literal["line", "column", "domain"] = "line"  # what is counted
    column: ColumnIn | None = None  # group "column"
    save: str | None = Field(default=None, max_length=255)  # also write every value and its count


def _new_name(name: str) -> str:
    """The name of a file or folder a job is to make. One the job could only fail on (longer
    than 255 bytes, which 86 Chinese characters are; with a NUL; one of the names of the
    files DirHive is still writing) is refused now, as ``invalid_path``."""
    name = _name(name)
    normalize(name)
    return name


def _key_checked(spec: ColumnIn | None, required: bool = False) -> None:
    try:
        check_key(spec.model_dump() if spec else None, required=required)
    except ValueError as exc:
        raise ApiError(400, "bad_steps", str(exc)) from exc


def _paths(raw: list[str]) -> list[str]:
    paths = [normalize(x) for x in raw]
    if any(not x for x in paths) and len(paths) > 1:
        raise ApiError(400, "invalid_path", "the location root cannot be taken with other paths")
    return paths


def _start(request: Request, s: Session, p: Principal, location, kind: str, params: dict, action: str,
           target: str, details: dict):
    job = enqueue(s, kind, params, location_id=location.id, created_by=p.user.id)
    audit(request, s, action, p.user, target_type="path", target_id=f"{location.id}:{target}",
          details={**details, "job_id": job.id})
    s.commit()
    return job_out(job)


@router.post("/{location_id}/text/merge", status_code=202)
def start_merge(location_id: int, body: MergeIn, request: Request,
                p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Merge text files (and the text files in folders) into a new UTF-8 file, in the
    background, tidying the lines on the way; one file gives a tidied copy of it."""
    location, _ = load_location(s, p, location_id, "write")
    paths = _paths(body.paths)
    dest = normalize(body.dest) if body.dest is not None else split(paths[0])[0]
    # With each, every file gets a name of its own and this one is not used.
    params = {"location_id": location.id, "paths": paths, "dest": dest,
              "name": _name(body.name) if body.each else _new_name(body.name),
              **body.model_dump(exclude={"paths", "dest", "name"})}
    if body.length_rest is not None:
        params["length_rest"] = _new_name(body.length_rest)
    move: dict[str, str] = {}
    if body.structure and body.structure.unmatched_folder is not None:
        move["unmatched_folder"] = normalize(_name(body.structure.unmatched_folder))
        if body.structure.unmatched_parent is not None:
            move["unmatched_parent"] = folder_of(adapter_for(location), body.structure.unmatched_parent)
        params["structure"].update(move)
    try:
        check_steps(params)
    except ValueError as exc:
        raise ApiError(400, "bad_steps", str(exc)) from exc
    return _start(request, s, p, location, TEXT_MERGE, params, "file.text_merge", dest,
                  {"count": len(paths), "name": params["name"], "dedupe": body.dedupe, "sort": body.sort,
                   **({"each": body.each_mode} if body.each else {}),
                   **({"trash_sources": True} if body.trash_sources else {}),
                   **move,
                   **({"by_length": True} if body.by_length else {}),
                   **({"key": body.dedupe_key.fields} if body.dedupe_key else {})})


class DetectIn(Sources):
    paths: list[str] = Field(min_length=1, max_length=10_000)
    separator: str | None = Field(default=None, min_length=1, max_length=20)  # try only this one
    each: bool = False  # the structure of each file on its own, put together by structure


@router.post("/{location_id}/text/detect")
def detect(location_id: int, body: DetectIn, p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """The separator and columns most of the lines looked at of the chosen files have (5000
    lines or 8 MB, right away, shared out between up to 20 of the files; of a bigger file,
    lines of its start, middle and end), some lines split up and each column's likely type:
    e-mail, url, address, ... or text. ``found`` says whether enough lines fit, ``others``
    how many of the files have another structure."""
    location, _ = load_location(s, p, location_id, "read")
    adapter = adapter_for(location)
    extensions = extensions_of(body.model_dump())
    if body.each:
        return _detect_each(adapter, body, extensions)
    files: list[tuple[str, int]] = []
    for path in _paths(body.paths):  # a sample is enough
        info = adapter.stat(path)
        if info.kind == "file":
            files.append((info.path, info.size))
        elif info.kind == "dir":
            below = adapter.walk(path, skipped=[]) if body.recursive else adapter.list_dir(path)
            for item in below:
                if item.kind == "file" and _wanted(item.name, extensions):
                    files.append((item.path, item.size))
                    if len(files) >= DETECT_AMONG:
                        break
        if len(files) >= DETECT_AMONG:
            break
    if not files:
        raise ApiError(400, "no_text_files", "no text file was found in what was chosen")
    return detect_structure(adapter, spread(files, DETECT_FILES), body.separator)


def _detect_each(adapter, body: DetectIn, extensions: list[str]) -> dict:
    """detect with each: the first EACH_FILES files, each on its own (texttools.detect_each)."""
    files: list[tuple[str, int]] = []
    more = False
    seen: set[str] = set()

    def add(path: str, size: int) -> bool:
        nonlocal more
        if path in seen:  # a folder and one of its files can both be selected
            return True
        seen.add(path)
        if len(files) >= EACH_FILES:
            more = True
            return False
        files.append((path, size))
        return True

    for path in _paths(body.paths):
        info = adapter.stat(path)
        if info.kind == "file":
            if not add(info.path, info.size):
                break
        elif info.kind == "dir":
            below = adapter.walk(path, skipped=[]) if body.recursive else adapter.list_dir(path)
            if not all(add(item.path, item.size) for item in below
                       if item.kind == "file" and _wanted(item.name, extensions)):
                break
    if not files:
        raise ApiError(400, "no_text_files", "no text file was found in what was chosen")
    return detect_each(adapter, files, body.separator, more)


@router.post("/{location_id}/text/split", status_code=202)
def start_split(location_id: int, body: SplitIn, request: Request,
                p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Cut a text file between lines into a new folder of numbered files."""
    location, _ = load_location(s, p, location_id, "write")
    path = normalize(body.path)
    if not path:
        raise ApiError(400, "invalid_path", "choose a file")
    if body.by == "parts" and body.count > MAX_PARTS:
        raise ApiError(400, "bad_split", f"at most {MAX_PARTS} parts")
    if body.by == "rule" and (body.rule is None or (body.rule == "column" and not (body.separator and body.field))):
        raise ApiError(400, "bad_split", "say which rule (and for a column its separator and number)")
    params = {"location_id": location.id, "path": path, "by": body.by, "count": body.count,
              "dest": normalize(body.dest) if body.dest is not None else split(path)[0],
              "name": _new_name(body.name) if body.name else None}
    if body.by == "rule":
        params.update(rule=body.rule, separator=body.separator, field=body.field)
    return _start(request, s, p, location, TEXT_SPLIT, params, "file.text_split", path,
                  {"by": body.by, "count": body.count, **({"rule": body.rule} if body.rule else {})})


@router.post("/{location_id}/text/compare", status_code=202)
def start_compare(location_id: int, body: CompareIn, request: Request,
                  p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """The lines of A not in B (``only_a``), in both, or of B not in A, into a new file."""
    location, _ = load_location(s, p, location_id, "write")
    _key_checked(body.key)
    a, b = _paths(body.a), _paths(body.b)
    first = b if body.mode == "only_b" else a
    dest = normalize(body.dest) if body.dest is not None else split(first[0])[0]
    params = {"location_id": location.id, "a": a, "b": b, "dest": dest, "name": _new_name(body.name),
              **body.model_dump(exclude={"a", "b", "dest", "name"})}
    return _start(request, s, p, location, TEXT_COMPARE, params, "file.text_compare", dest,
                  {"a": len(a), "b": len(b), "mode": body.mode, "name": params["name"],
                   **({"key": body.key.fields} if body.key else {})})


@router.post("/{location_id}/text/join", status_code=202)
def start_join(location_id: int, body: JoinIn, request: Request,
               p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Every line of A with the matching B line's columns added, into a new file."""
    location, _ = load_location(s, p, location_id, "write")
    _key_checked(body.key, True)
    _key_checked(body.key_b)
    a, b = _paths(body.a), _paths(body.b)
    dest = normalize(body.dest) if body.dest is not None else split(a[0])[0]
    params = {"location_id": location.id, "a": a, "b": b, "dest": dest, "name": _new_name(body.name),
              **body.model_dump(exclude={"a", "b", "dest", "name"})}
    return _start(request, s, p, location, TEXT_JOIN, params, "file.text_join", dest,
                  {"a": len(a), "b": len(b), "key": body.key.fields, "name": params["name"]})


@router.post("/{location_id}/text/append", status_code=202)
def start_append(location_id: int, body: AppendIn, request: Request,
                 p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Add the lines the master file has not got to its end (the file is changed in place)."""
    location, _ = load_location(s, p, location_id, "write")
    _key_checked(body.key)
    target = normalize(body.target)
    if not target:
        raise ApiError(400, "invalid_path", "say which file the lines go into")
    paths = _paths(body.paths)
    params = {"location_id": location.id, "paths": paths, "target": target,
              **body.model_dump(exclude={"paths", "target"})}
    return _start(request, s, p, location, TEXT_APPEND, params, "file.text_append", target,
                  {"count": len(paths), **({"key": body.key.fields} if body.key else {})})


@router.post("/{location_id}/text/stats", status_code=202)
def start_stats(location_id: int, body: StatsIn, request: Request,
                p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """Count the lines of text files: how many, how many different, which repeat most
    (reads whole files in the background, so like the duplicate scan it needs write access)."""
    location, _ = load_location(s, p, location_id, "write")
    if body.group == "column":
        _key_checked(body.column, True)
    paths = _paths(body.paths)
    params = {"location_id": location.id, "paths": paths, **body.model_dump(exclude={"paths", "save"}),
              "save": _new_name(body.save) if body.save else None}
    return _start(request, s, p, location, TEXT_STATS, params, "file.text_stats", paths[0],
                  {"count": len(paths)})


# -- saved settings ----------------------------------------------------------------------

MAX_PRESETS = 100
MAX_PRESET_BYTES = 20_000
PresetTool = Literal["merge", "structure", "split", "compare", "join", "append", "stats"]


class PresetIn(BaseModel):
    tool: PresetTool
    name: str = Field(min_length=1, max_length=100)
    values: dict = Field(default_factory=dict)


def _preset_out(row: TextPreset) -> dict:
    return {"id": row.id, "tool": row.tool, "name": row.name, "values": row.values, "updated_at": row.updated_at}


@presets_router.get("/text-presets")
def list_presets(tool: PresetTool | None = None, p: Principal = Depends(principal),
                 s: Session = Depends(db_session)):
    """The user's own saved settings of the text tools, by name."""
    query = select(TextPreset).where(TextPreset.user_id == p.user.id)
    if tool:
        query = query.where(TextPreset.tool == tool)
    return {"items": [_preset_out(row) for row in s.scalars(query.order_by(TextPreset.name))]}


@presets_router.put("/text-presets")
def save_preset(body: PresetIn, response: Response, p: Principal = Depends(principal),
                s: Session = Depends(db_session)):
    """Saves settings under a name; a name already used for the tool is replaced."""
    name = body.name.strip()
    if not name:
        raise ApiError(400, "invalid_name", "give the settings a name")
    if len(json.dumps(body.values)) > MAX_PRESET_BYTES:
        raise ApiError(413, "too_large", "these settings are too large to save")
    row = s.scalar(select(TextPreset).where(TextPreset.user_id == p.user.id, TextPreset.tool == body.tool,
                                            TextPreset.name == name))
    if row is None:
        count = s.scalar(select(func.count(TextPreset.id)).where(TextPreset.user_id == p.user.id)) or 0
        if count >= MAX_PRESETS:
            raise ApiError(409, "too_many", f"you can save at most {MAX_PRESETS} settings")
        row = TextPreset(user_id=p.user.id, tool=body.tool, name=name)
        s.add(row)
        response.status_code = 201
    row.values = body.values
    row.updated_at = utcnow()
    s.commit()
    return _preset_out(row)


@presets_router.delete("/text-presets/{preset_id}", status_code=204)
def delete_preset(preset_id: int, p: Principal = Depends(principal), s: Session = Depends(db_session)):
    row = s.get(TextPreset, preset_id)
    if row is None or row.user_id != p.user.id:
        raise ApiError(404, "not_found", "these saved settings do not exist")
    s.delete(row)
    s.commit()
    return Response(status_code=204)
