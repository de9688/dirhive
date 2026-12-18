# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Finding entries in the index: by name, type, size and age, inside a location or a folder.

Everything here reads the index only, so it is as current as the last index run (and the
file operations done through DirHive since). Names match when they contain every search
term, ignoring case; on SQLite only ASCII letters are matched without regard to case.

A name that contains a word cannot be looked up in a B-tree, so a name search reads the
location's name index from the start: about a second per three million entries, and much
less when the first page fills up early. There is one such index per sort order (name, size,
date), and each holds every column a search can filter on, so the table is read only for
rows that match. SQLite cannot tell these indexes apart without statistics, so the one to
read is named for it. In a folder that holds a small part of the location, the folder's
own range of paths is read instead.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, func, not_, or_, select
from sqlalchemy.orm import Session

from .filetypes import EXTENSIONS, TYPES
from .models import Entry

MAX_TERMS = 8
MAX_TERM_LENGTH = 255
COUNT_CAP = 10_000  # counts stop here; past it the answer is "more than 10,000"
SORTS = {"name": Entry.name, "size": Entry.size, "mtime": Entry.mtime_ns}
KINDS = ("file", "dir")
FILE_TYPES = (*TYPES, "other")


class SearchError(ValueError):
    """A search that cannot be run as asked (bad cursor, bad filter)."""


@dataclass(frozen=True)
class Filters:
    terms: tuple[str, ...] = ()
    path: str = ""  # only what is inside this folder; "" for the whole location
    kind: str | None = None  # "file" or "dir"
    type: str | None = None  # one of FILE_TYPES; files only
    min_size: int | None = None
    max_size: int | None = None
    modified_after: int | None = None  # ns since the epoch
    modified_before: int | None = None

    @property
    def files_only(self) -> bool:
        return self.kind == "file" or self.type is not None


def split_terms(q: str) -> tuple[str, ...]:
    terms = tuple(dict.fromkeys(t for t in q.split() if t))
    if len(terms) > MAX_TERMS:
        raise SearchError(f"use at most {MAX_TERMS} search words")
    if any(len(t) > MAX_TERM_LENGTH for t in terms):
        raise SearchError(f"a search word can have at most {MAX_TERM_LENGTH} characters")
    return terms


def to_ns(value: datetime | None) -> int | None:
    return None if value is None else int(value.timestamp() * 1_000_000_000)


def _like_pattern(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def conditions(dialect: str, location_id: int, f: Filters) -> list:
    """WHERE clauses for entries matching ``f``; the folder ``f.path`` itself is left out."""
    where = [Entry.location_id == location_id]
    if f.path:
        where += [Entry.path >= f.path + "/", Entry.path < f.path + "0"]
    elif not f.terms and not f.files_only and f.kind != "file":
        # Leave out the location's own top folder (the only entry without a name); the
        # name is in the name index, the path in none of these.
        where.append(Entry.name != "")
    for term in f.terms:
        pattern = _like_pattern(term)
        # SQLite's LIKE already ignores ASCII case, and lower() would not do more.
        where.append(Entry.name.like(pattern, escape="\\") if dialect == "sqlite"
                     else Entry.name.ilike(pattern, escape="\\"))
    if f.files_only:
        where.append(Entry.kind == "file")
    elif f.kind:
        where.append(Entry.kind == f.kind)
    if f.type == "other":
        known = sorted(set().union(*EXTENSIONS.values()))
        where.append(not_(Entry.ext.in_(known)))
    elif f.type:
        where.append(Entry.ext.in_(sorted(EXTENSIONS[f.type])))
    if f.min_size is not None:
        where.append(Entry.size >= f.min_size)
    if f.max_size is not None:
        where.append(Entry.size <= f.max_size)
    if f.modified_after is not None:
        where.append(Entry.mtime_ns >= f.modified_after)
    if f.modified_before is not None:
        where.append(Entry.mtime_ns < f.modified_before)
    return where


def _dialect(s: Session) -> str:
    return s.get_bind().dialect.name


NAME_INDEX = "ix_entries_location_name"
SIZE_INDEX = "ix_entries_location_size"
MTIME_INDEX = "ix_entries_location_mtime"
SMALL_FOLDER = 0.2  # below this share of the location's entries, read the folder's paths


def use_index(query, index: str | None):
    """Tell SQLite which index to read (see the module's notes); others pick their own."""
    return query.with_hint(Entry, f"INDEXED BY {index}", "sqlite") if index else query


def _small_folder(s: Session, location_id: int, path: str) -> bool:
    counts = dict(s.execute(
        select(Entry.path, Entry.tree_files + Entry.tree_dirs)
        .where(Entry.location_id == location_id, Entry.path.in_(["", path]))
    ).all())
    total = counts.get("") or 0
    return (counts.get(path) or 0) < total * SMALL_FOLDER or total == 0


def index_for(s: Session, location_id: int, f: Filters, sort: str | None) -> str | None:
    """The index a search should read; None leaves it to the database."""
    if f.path and _small_folder(s, location_id, f.path):
        return None
    if not f.terms and (f.files_only or f.kind) and sort in (None, "size"):
        return SIZE_INDEX
    if not f.terms and (f.files_only or f.kind) and sort == "mtime":
        return MTIME_INDEX
    return NAME_INDEX


def _encode_cursor(sort: str, order: str, value, entry_id: int) -> str:
    raw = json.dumps([sort, order, value, entry_id], separators=(",", ":"), ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str, sort: str, order: str) -> tuple:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        c_sort, c_order, value, entry_id = json.loads(raw)
    except (ValueError, TypeError):
        raise SearchError("the cursor is not valid") from None
    value_type = str if sort == "name" else int
    if c_sort != sort or c_order != order or type(value) is not value_type or type(entry_id) is not int:
        raise SearchError("the cursor does not match this search")
    return value, entry_id


def find(s: Session, location_id: int, f: Filters, *, sort: str = "name", order: str = "asc",
         limit: int = 100, cursor: str | None = None) -> tuple[list[Entry], str | None]:
    """One page of matching entries, and the cursor of the next page (None on the last)."""
    column = SORTS[sort]
    descending = order == "desc"
    # Ids first, then the rows: the ids often come from an index alone.
    query = use_index(select(Entry.id, column).where(*conditions(_dialect(s), location_id, f)),
                      index_for(s, location_id, f, sort))
    if cursor:
        value, entry_id = _decode_cursor(cursor, sort, order)
        query = query.where(
            or_(column < value, and_(column == value, Entry.id < entry_id)) if descending
            else or_(column > value, and_(column == value, Entry.id > entry_id))
        )
    keys = (column.desc(), Entry.id.desc()) if descending else (column.asc(), Entry.id.asc())
    found = s.execute(query.order_by(*keys).limit(limit + 1)).all()
    next_cursor = None
    if len(found) > limit:
        found = found[:limit]
        next_cursor = _encode_cursor(sort, order, found[-1][1], found[-1][0])
    ids = [row[0] for row in found]
    by_id = {e.id: e for e in s.scalars(select(Entry).where(Entry.id.in_(ids)))} if ids else {}
    return [by_id[i] for i in ids if i in by_id], next_cursor


def count(s: Session, location_id: int, f: Filters, *, cap: int = COUNT_CAP) -> dict:
    """How many entries match and their total size; counting stops after ``cap``."""
    inner = use_index(select(Entry.size).where(*conditions(_dialect(s), location_id, f)),
                      index_for(s, location_id, f, None)).limit(cap + 1).subquery()
    n, size = s.execute(select(func.count(), func.coalesce(func.sum(inner.c.size), 0))).one()
    if n > cap:
        return {"count": cap, "more": True, "size": None}
    return {"count": n, "more": False, "size": int(size)}
