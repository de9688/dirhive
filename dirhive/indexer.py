# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""The indexer: walks a location and writes only what changed.

Each folder's children are compared with what the database already has, by kind, size,
times, device, inode, link count and mode. New entries are inserted, changed ones updated,
missing ones deleted (a missing folder takes its whole subtree with it). Folder totals
(size, file and folder counts below it) are rebuilt bottom-up during the same walk and
written only when they differ. A rescan of an unchanged tree writes nothing.

Work is committed folder by folder, so the API keeps serving reads, and a cancelled run
leaves a consistent index: finished folders are up to date, and the totals of folders
that were not finished keep their previous values.

Files are uploaded, moved and deleted through DirHive while a run goes on, and each such
request writes its own rows (dirhive.index_ops). A run and a request must not undo each
other's work, nor fail on it:

- the index's rows of a folder are read before the folder is: a row saved while the folder
  is read is then not taken for one whose file is gone;
- a row that is there already when the run comes to add it stays as the request wrote it;
- before a run changes what the index has of a folder, it makes sure the folder's own row
  is still there under the path it is being read by, and keeps it so until the commit: a
  folder that was moved or removed meanwhile is left to the next run;
- on PostgreSQL, whoever writes rows of a location takes the row of its top folder first
  (``take``), so a run and a request wait for each other in turn and cannot end up each
  waiting for a row the other holds.

A run stops before it changes anything when the location's folder is another folder than the
one that was indexed and has nothing of what was in it (``another_folder``): most often its
disk is not mounted, and what is at the path is the empty folder it is mounted on. Taking
that for "everything was deleted" would empty the index, checksums included, and bring it
all back as new once the disk is there again. ``accept_empty=True`` indexes it all the same.

A quick run (``quick=True``, used by scheduled scans) does not list a folder whose own
times, inode and link count are what the index recorded: nothing was added to it, removed
from it or renamed in it since, so its children are taken from the index and only its
subfolders are looked at. Changes inside existing files (a file that grew in place) do not
touch the folder's times, so quick runs miss them; a full run picks them up. A folder's own
row is updated only after its contents have been listed, and the row of a folder that is
new says so until then (``_NOT_LISTED``), so a run that stops halfway never leaves a folder
looking up to date when its contents were not checked.
"""

from __future__ import annotations

import os
import time
from dataclasses import asdict, dataclass, field
from collections.abc import Callable

from sqlalchemy import and_, delete, func, insert, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session, sessionmaker

from . import shares
from .models import Entry, Job, UploadSession
from .paths import join, normalize
from .storage.base import EntryInfo, StorageAdapter, StorageError
from .types import utcnow

_COMPARED = ("kind", "size", "mtime_ns", "ctime_ns", "dev", "inode", "nlink", "mode")
_CHILD_COLUMNS = (
    Entry.id, Entry.name, Entry.path, Entry.size, Entry.tree_files, Entry.tree_dirs,
    Entry.kind, Entry.mtime_ns, Entry.ctime_ns, Entry.dev, Entry.inode, Entry.nlink, Entry.mode,
)
_PROBLEM_SAMPLES = 20
_DELETE_CHUNK = 500

# The change time in the row of a folder that a run has found and not listed yet. No folder
# has it, so the row does not match the folder: a later run lists it, a quick one too.
_NOT_LISTED = -1


def take(s: Session, location_id: int) -> None:
    """Call before the first change to a location's rows in a transaction. On PostgreSQL it
    takes the row of the location's top folder until the commit, and waits for whoever has
    it. Nearly every change ends at that row (the totals of the folders above), so without
    this an index run and an upload each took rows on their way there and could end up
    waiting for each other: the database then fails one of them. SQLite lets one connection
    write at a time anyway.

    A location that is indexed for the first time has no such row until the run's first
    commit, and a request finds no folder to record anything under until then."""
    if s.get_bind().dialect.name == "postgresql":
        s.execute(select(Entry.id).where(Entry.location_id == location_id, Entry.path == "")
                  .with_for_update(key_share=True))

# Rows deleted in one statement. A folder of a million entries deleted in one takes most of
# a minute, and for as long nothing else is written to an SQLite database: nobody signs in,
# no upload goes on, and a job cannot say it is still alive, so it is started a second time.
REMOVE_ROWS = 5000


def remove_below(s: Session, location_id: int, path: str, commit=None) -> int:
    """Deletes what the index has below ``path`` except for the last few rows, a part at a
    time, and commits (``commit``, or the session) after each. The rows go from the last
    path on: one that is deleted takes those under it along, and they come after it.
    Returns how many rows went. The folders above keep counting them: their totals are the
    caller's to set, with what is left."""
    high = path + "0"  # byte order: every path under "a/b" sorts between "a/b/" and "a/b0"
    below = and_(Entry.location_id == location_id, Entry.path >= path + "/", Entry.path < high)
    removed = 0
    while True:
        first = s.scalar(select(Entry.path).where(below).order_by(Entry.path.desc())
                         .offset(REMOVE_ROWS - 1).limit(1))
        if first is None:
            return removed
        s.execute(delete(Entry).where(Entry.location_id == location_id, Entry.path >= first, Entry.path < high)
                  .execution_options(synchronize_session=False))
        removed += REMOVE_ROWS
        (commit or s.commit)()


# Before reading a folder from disk, commit when others have been kept waiting this long
# (SQLite: every writer; PostgreSQL: whoever changes this location's rows, see take), or
# when the folder looks big (a folder's own size grows with the names in it: 64 KiB is
# about 2,000 names on ext4), so nobody waits for a slow read.
_HOLD_SECONDS = 0.25
_BIG_FOLDER_BYTES = 64 * 1024
_BIG_FOLDER_ENTRIES = 2000


def _i64(value: int) -> int:
    """Fit an unsigned 64-bit number (device, inode) into a signed BIGINT."""
    return value - (1 << 64) if value >= (1 << 63) else value


def another_folder(s: Session, location_id: int, adapter: StorageAdapter) -> bool:
    """True when the location's folder is not the folder that was indexed (another disk, or a
    new folder under the old name) and holds nothing of what the index has at its top."""
    try:
        now = adapter.stat("")
    except StorageError:
        return False  # for the caller to run into
    root = s.execute(select(Entry.id, Entry.dev, Entry.inode)
                     .where(Entry.location_id == location_id, Entry.path == "")).first()
    dev = _i64(now.dev)
    if root is None or (root.dev, root.inode) == (dev, _i64(now.inode)):
        return False
    had = {name: was for name, was in s.execute(select(Entry.name, Entry.dev).where(Entry.parent_id == root.id))}
    if not had:
        return False
    try:
        there = {info.name for info in adapter.list_dir("")}
    except StorageError:
        return False
    # On another disk, what was written since (an upload into the empty folder) has that
    # disk's number in the index: it is not something that was in the folder indexed.
    return not any(name in there and (root.dev == dev or was != dev) for name, was in had.items())


def _utf8(name: str) -> bool:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _values(info: EntryInfo) -> dict:
    return {
        "kind": info.kind,
        "size": 0 if info.kind == "dir" else info.size,
        "mtime_ns": info.mtime_ns,
        "ctime_ns": info.ctime_ns,
        "dev": _i64(info.dev),
        "inode": _i64(info.inode),
        "nlink": info.nlink,
        "mode": info.mode,
    }


def _differs(row, values: dict) -> bool:
    for key in _COMPARED:
        if key == "size" and values["kind"] == "dir":
            continue  # a folder's size is its subtree total, maintained separately
        if getattr(row, key) != values[key]:
            return True
    return False


@dataclass
class IndexStats:
    dirs: int = 0
    files: int = 0
    others: int = 0
    inserted: int = 0
    updated: int = 0
    deleted: int = 0
    total_size: int = 0
    skipped_names: int = 0
    skipped_mounts: int = 0
    unreadable_dirs: int = 0
    reused_dirs: int = 0  # quick runs: folders taken from the index without listing them
    temp_removed: int = 0  # full runs: temporary files and folders that a killed job or upload left
    problems: list[str] = field(default_factory=list)

    @property
    def writes(self) -> int:
        return self.inserted + self.updated + self.deleted

    def note(self, message: str) -> None:
        if len(self.problems) < _PROBLEM_SAMPLES:
            self.problems.append(message)

    def as_dict(self) -> dict:
        return asdict(self)


LEFTOVER_SECONDS = 24 * 3600
_CLOCK_SLACK = 3600  # a network disk stamps files by its own clock


def leftovers_before(s: Session) -> float:
    """The time before which a temporary file or folder of DirHive's was left by something
    that is over: a day ago, and before the oldest job that has begun and not ended was
    started. What a job makes, it makes after it starts, however long it then runs; one
    that waits to go on after a restart still needs what it made."""
    before = time.time() - LEFTOVER_SECONDS
    oldest = s.scalar(select(func.min(Job.started_at)).where(Job.state.in_(("queued", "running"))))
    return before if oldest is None else min(before, oldest.timestamp() - _CLOCK_SLACK)


@dataclass
class _Frame:
    path: str
    entry_id: int
    old: tuple[int, int, int]  # stored (size, tree_files, tree_dirs)
    size: int = 0
    files: int = 0
    dirs: int = 0
    pending: list[_Frame] | None = None
    keep_old: bool = False
    unchanged: bool = False  # the folder's own row matches what is on disk
    defer: dict | None = None  # changes to the folder's own row, written once it is listed
    fresh: bool = False  # this run found the folder: its row is new
    written: tuple[int, int, int] | None = None  # totals this run has written already (see _hold)
    own_size: int = 0  # the folder's size on disk (not its contents'), a hint of how many names it has

    def add(self, child: _Frame) -> None:
        self.size += child.size
        self.files += child.files
        self.dirs += child.dirs


class Indexer:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        location_id: int,
        adapter: StorageAdapter,
        *,
        check: Callable[[], None] | None = None,
        progress: Callable[[IndexStats, str], None] | None = None,
        one_filesystem: bool = True,
        commit_seconds: float = 1.0,
        commit_rows: int = 5000,
        path: str = "",
        quick: bool = False,
        accept_empty: bool = False,
    ):
        self.start = normalize(path)
        self.quick = quick
        self.accept_empty = accept_empty
        self.sessions = sessions
        self.location_id = location_id
        self.adapter = adapter
        self.check = check or (lambda: None)
        self.progress = progress
        self.one_filesystem = one_filesystem
        self.commit_seconds = commit_seconds
        self.commit_rows = commit_rows
        self.stats = IndexStats()
        self.leftovers: tuple[float, set[str]] | None = None  # see _sweep_temp

    # -- driver -------------------------------------------------------------------

    def run(self) -> IndexStats:
        root_info = self.adapter.stat("")
        if root_info.kind != "dir":
            raise StorageError("", "the location root is not a folder", code="not_a_directory")
        self.root_dev = root_info.dev
        start_info = self.adapter.stat(self.start) if self.start else root_info
        if start_info.kind != "dir":
            raise StorageError(self.start, "not a folder", code="not_a_directory", status=400)
        self.now = utcnow()
        self.session = self.sessions()
        self._sqlite = self.session.get_bind().dialect.name == "sqlite"
        # A row that is there already stays as it is: a request saved it a moment ago.
        new_rows = sqlite.insert if self._sqlite else postgresql.insert
        self._insert = (new_rows(Entry).on_conflict_do_nothing(index_elements=["location_id", "path"])
                        .returning(Entry.id, Entry.name))
        self._taken = False  # this transaction has the location's top row (see take)
        self._uncommitted = 0
        self._last_commit = self._last_report = time.monotonic()
        try:
            if not self.accept_empty and another_folder(self.session, self.location_id, self.adapter):
                raise StorageError(
                    "", "this is not the folder that was indexed, and nothing that was in it is here "
                    "(is its disk mounted?); the index was left as it is", code="another_folder", status=409)
            root = self._sync_root(start_info)
            stack = [root]
            while stack:
                frame = stack[-1]
                if frame.pending is None:
                    self._check()
                    frame.pending = self._sync_children(frame)
                    self._report(frame.path)
                if frame.pending:
                    stack.append(frame.pending.pop())
                    continue
                stack.pop()
                self._finish(frame)
                if stack:
                    stack[-1].add(frame)
            self.stats.total_size = root.size
            if self.start:
                # Only part of the tree was walked: pass the change on to the folders above it.
                from .index_ops import adjust_ancestors

                self._take()
                adjust_ancestors(self.session, self.location_id, self.start,
                                 root.size - root.old[0], root.files - root.old[1],
                                 root.dirs - root.old[2])
            self.session.commit()
        except BaseException:
            self.session.rollback()
            raise
        finally:
            self.session.close()
        if self.progress:
            self.progress(self.stats, "")
        return self.stats

    def _check(self) -> None:
        try:
            self.check()
        except BaseException:
            # Stopping between folders: everything done so far is consistent, keep it.
            self._commit()
            raise

    def _report(self, path: str) -> None:
        if self.progress and time.monotonic() - self._last_report >= 1.0:
            self._last_report = time.monotonic()
            # Progress is saved by another connection: on SQLite it would wait for this one's
            # write lock. Between folders the work done so far is consistent, so commit it.
            self._commit()
            self.progress(self.stats, path)

    def _maybe_commit(self) -> None:
        if (
            self._uncommitted >= self.commit_rows
            or time.monotonic() - self._last_commit >= self.commit_seconds
        ):
            self._commit()

    def _before_reading(self, frame: _Frame, *, entries: int = 0) -> None:
        # What a run has written and not committed makes others wait: on SQLite every other
        # write (sign-ins, file operations, the job's own lease), on PostgreSQL every change
        # to this location's rows (see take). Reading a big folder on a slow disk can take
        # minutes.
        if not self._uncommitted:
            return
        if (time.monotonic() - self._last_commit >= _HOLD_SECONDS
                or frame.own_size >= _BIG_FOLDER_BYTES
                or max(entries, frame.old[1] + frame.old[2]) >= _BIG_FOLDER_ENTRIES):
            self._commit()

    def _commit(self) -> None:
        self.session.commit()
        self._taken = False
        self._uncommitted = 0
        self._last_commit = time.monotonic()

    def _take(self) -> None:
        if not (self._taken or self._sqlite):
            take(self.session, self.location_id)
            self._taken = True
            self._uncommitted += 1  # others wait from now on: see _before_reading

    def _commit_and_go_on(self) -> None:
        self._commit()
        self._take()

    def _hold(self, frame: _Frame, totals: tuple[int, int, int] | None = None, *,
              listed: bool = True) -> bool:
        """Before the index's rows of a folder are changed: is the folder's own row still
        there, under the path the folder was read by? False when a request has moved or
        removed the folder since. Rows added now would hang on a row that is gone, which
        fails the run, or come under a path nothing is at, where no later run finds them;
        rows deleted now would be those of the folder where it is now.

        It asks by writing the row, which is this transaction's from then on (SQLite: the
        write lock; PostgreSQL: the location's top row, which a request takes before it
        changes anything, see take). With ``listed``, what is found in the folder is
        written in this same transaction, and so is what is known of the folder itself by
        now, so that asking costs no statement of its own: its new times, and its totals
        where they are final (``totals``: it has no folders in it)."""
        self._take()
        values = dict(frame.defer or {}) if listed else {}
        if totals is not None:
            values.update(size=totals[0], tree_files=totals[1], tree_dirs=totals[2])
        result = self.session.execute(
            update(Entry).where(Entry.id == frame.entry_id, Entry.path == frame.path)
            .values(indexed_at=self.now, **values).execution_options(synchronize_session=False))
        self._uncommitted += 1
        if not result.rowcount:
            return False
        if listed:
            self.stats.updated += bool(frame.defer and not frame.fresh)
            frame.defer = None
        if totals is not None and totals != frame.old:
            self.stats.updated += 1
            frame.written = totals
        return True

    # -- one folder ---------------------------------------------------------------

    def _sync_root(self, info: EntryInfo) -> _Frame:
        s = self.session
        row = s.execute(
            select(*_CHILD_COLUMNS).where(Entry.location_id == self.location_id, Entry.path == self.start)
        ).first()
        values = _values(info)
        if row is None and self.start:
            raise StorageError(self.start, "this folder is not in the index yet", code="not_indexed",
                               status=404)
        if row is None:
            entry_id = s.execute(
                insert(Entry).values(
                    location_id=self.location_id, parent_id=None, path="", name="", ext="",
                    sort_group=0, tree_files=0, tree_dirs=0, indexed_at=self.now, **values,
                ).returning(Entry.id)
            ).scalar_one()
            self.stats.inserted += 1
            self._uncommitted += 1
            return _Frame("", entry_id, (0, 0, 0), own_size=info.size)
        frame = _Frame(self.start, row.id, (row.size, row.tree_files, row.tree_dirs), own_size=info.size)
        self._compare(frame, row, values)
        return frame

    @staticmethod
    def _compare(frame: _Frame, row, values: dict) -> None:
        if _differs(row, values):
            values.pop("size")
            frame.defer = values
        else:
            frame.unchanged = True

    def _new_row(self, parent: _Frame, info: EntryInfo, values: dict) -> dict:
        is_dir = values["kind"] == "dir"
        ext = "" if values["kind"] != "file" else os.path.splitext(info.name)[1][1:].lower()[:32]
        return {
            "location_id": self.location_id,
            "parent_id": parent.entry_id,
            "path": join(parent.path, info.name),
            "name": info.name,
            "ext": ext,
            "sort_group": 0 if is_dir else 1,
            "tree_files": 0,
            "tree_dirs": 0,
            "indexed_at": self.now,
            **values,
            # A run that stops before it gets to a new folder must not leave it looking
            # listed: a quick run would take what is in it from the index, which has nothing.
            **({"ctime_ns": _NOT_LISTED} if is_dir else {}),
        }

    def _sweep_temp(self, folder: str) -> None:
        """A full run goes through every folder, so it is also what finds the temporary
        files a killed job or upload left there: hidden from every listing, they would stay
        for good."""
        if self.leftovers is None:
            # An upload that can still be resumed keeps its file. Those of every location:
            # one location's folder may lie inside another's.
            uploads = select(UploadSession.temp_name)
            self.leftovers = leftovers_before(self.session), set(self.session.scalars(uploads))
        try:
            self.stats.temp_removed += len(self.adapter.sweep_temp(folder, *self.leftovers))
        except StorageError:
            pass  # the folder is listed all the same

    def _sync_children(self, frame: _Frame) -> list[_Frame]:
        if self.quick and frame.unchanged:
            children = self._reuse_children(frame)
            if children is not None:
                return children
        s = self.session
        self._before_reading(frame)
        # The index first, then the folder. What a request saves while the folder is read is
        # then not among these rows and is left alone. Read after the folder, the row of a
        # file that arrived a moment later was taken for one whose file is gone, and deleted.
        stored = {r.name: r for r in s.execute(
            select(*_CHILD_COLUMNS).where(Entry.parent_id == frame.entry_id)
        )}
        try:
            listing = list(self.adapter.list_dir(frame.path))
        except StorageError as exc:
            # Leave what we knew about this folder alone and reuse its old totals.
            self.stats.unreadable_dirs += 1
            self.stats.note(f"{frame.path or '/'}: {exc.message}")
            frame.keep_old = True
            return []
        if not self.quick:
            self._sweep_temp(frame.path)

        # A row whose path is not the folder's and its name: left by a run during which the
        # folder was renamed, before runs made sure of the folder first (_hold). Nothing is
        # found by such a path, and no comparison below would ever put it right.
        prefix = frame.path + "/" if frame.path else ""
        strays = [row.id for name, row in stored.items() if row.path != prefix + name]
        if strays:
            stored = {name: row for name, row in stored.items() if row.path == prefix + name}
        seen: set[str] = set()
        inserts: list[dict] = []
        updates: list[dict] = []
        dir_rows: dict[str, tuple[object, dict]] = {}  # name -> (stored row, values on disk)
        doomed_trees: list[str] = []
        doomed_ids: list[int] = []
        doomed_paths: list[str] = []  # of doomed_ids, for the share links of what is gone
        dirs: dict[str, tuple[EntryInfo, object]] = {}  # name -> (info, stored row or None)
        files = others = size = 0

        for info in listing:
            name = info.name
            if not _utf8(name):
                self.stats.skipped_names += 1
                self.stats.note(f"{frame.path or '/'}: skipped a name that is not valid UTF-8")
                continue
            seen.add(name)
            values = _values(info)
            kind = values["kind"]
            row = stored.get(name)
            if row is not None and (row.kind == "dir") != (kind == "dir"):
                # A folder became a file or the other way round: replace the entry.
                if row.kind == "dir":
                    doomed_trees.append(row.path)
                else:
                    doomed_ids.append(row.id)
                    doomed_paths.append(row.path)
                row = None
            if row is None:
                inserts.append(self._new_row(frame, info, values))
            elif kind == "dir":
                dir_rows[name] = (row, values)  # its own row is updated when it is listed
            elif _differs(row, values):
                updates.append({"id": row.id, **values, "indexed_at": self.now})
            if kind == "dir":
                dirs[name] = (info, row)
            elif kind == "file":
                files += 1
                size += info.size
            else:
                others += 1

        for name, row in stored.items():
            if name not in seen:
                if row.kind == "dir":
                    doomed_trees.append(row.path)
                else:
                    doomed_ids.append(row.id)
                    doomed_paths.append(row.path)

        if doomed_trees or inserts or updates or doomed_ids or strays:
            if doomed_trees and self._hold(frame, listed=False):
                # Deletes first, so a replaced entry's path is free for its new row. A big
                # tree is deleted a part at a time, each committed. The folder may be moved
                # between two of them, so it is made sure of once more after them; and a
                # run may end there, so the folder's row does not say yet that it is listed.
                for path in doomed_trees:
                    self._delete_tree(path, include_self=True)
            # From here on nothing is committed until what was found in the folder is written.
            final = None if dirs else (size, files, 0)  # nothing under it is still to be counted
            if not self._hold(frame, final):
                self.stats.note(f"{frame.path or '/'}: moved or removed while it was being indexed; "
                                "left for the next run")
                # Where the folder is now, its row says what the request saw: that it is as
                # it was indexed. What was found in it just now is not in the index, though.
                self._update(frame.entry_id, {"ctime_ns": _NOT_LISTED}, count=False)
                frame.keep_old = True
                return []
        for i in range(0, len(doomed_ids), _DELETE_CHUNK):
            chunk = doomed_ids[i : i + _DELETE_CHUNK]
            shares.lose_files(s, self.location_id, doomed_paths[i : i + _DELETE_CHUNK], self.now)
            result = s.execute(
                delete(Entry).where(Entry.id.in_(chunk)).execution_options(synchronize_session=False)
            )
            self.stats.deleted += result.rowcount
        for i in range(0, len(strays), _DELETE_CHUNK):
            # By id, and what hangs on a row goes with it: under their paths others may be.
            result = s.execute(delete(Entry).where(Entry.id.in_(strays[i : i + _DELETE_CHUNK]))
                               .execution_options(synchronize_session=False))
            self.stats.deleted += result.rowcount
        new_ids: dict[str, int] = {}
        if inserts:
            new_ids = {name: entry_id for entry_id, name in s.execute(self._insert, inserts)}
            self.stats.inserted += len(new_ids)
            if len(new_ids) < len(inserts):
                self._keep_theirs(frame, [row["name"] for row in inserts if row["name"] not in new_ids],
                                  dirs, dir_rows)
        if updates:
            s.execute(update(Entry), updates)
            self.stats.updated += len(updates)
        self._uncommitted += len(inserts) + len(updates) + len(doomed_ids) + len(strays)
        if frame.defer and not frame.fresh:  # this folder has now been listed: record its own new times
            self._update(frame.entry_id, frame.defer)
            frame.defer = None

        self.stats.dirs += len(dirs)
        self.stats.files += files
        self.stats.others += others
        frame.dirs += len(dirs)
        frame.files += files
        frame.size += size
        children: list[_Frame] = []
        for name, (info, row) in dirs.items():
            path = join(frame.path, name)
            if row is None:
                child = _Frame(path, new_ids[name], (0, 0, 0), own_size=info.size, fresh=True,
                               defer={"ctime_ns": _i64(info.ctime_ns)})
            else:
                child = _Frame(path, row.id, (row.size, row.tree_files, row.tree_dirs), own_size=info.size)
                self._compare(child, *dir_rows[name])
            self._skip_if_mount(child, info, existed=row is not None)
            children.append(child)
        # Walk children in name order (the stack pops from the end).
        children.sort(key=lambda c: c.path, reverse=True)
        self._maybe_commit()
        return children

    def _keep_theirs(self, frame: _Frame, names: list[str], dirs: dict, dir_rows: dict) -> None:
        """``names`` were not in the index when it was read and are there now: a request
        saved them meanwhile (an upload that ended, a folder that was made). The rows stay as
        they are: the request knows the file as it left it. A folder among them is gone into
        like any other the index has."""
        theirs = {}
        for i in range(0, len(names), _DELETE_CHUNK):
            theirs.update((r.name, r) for r in self.session.execute(
                select(*_CHILD_COLUMNS).where(Entry.parent_id == frame.entry_id,
                                              Entry.name.in_(names[i : i + _DELETE_CHUNK]))))
        for name in names:
            if name not in dirs:
                continue
            row = theirs.get(name)
            if row is None or row.kind != "dir":
                del dirs[name]  # what has the path now is not this folder: nothing to go into it by
            else:
                dirs[name] = (dirs[name][0], row)
                dir_rows[name] = (row, _values(dirs[name][0]))

    def _skip_if_mount(self, child: _Frame, info: EntryInfo, *, existed: bool) -> None:
        if not (self.one_filesystem and info.dev != self.root_dev):
            return
        # Another filesystem is mounted here: record the folder, don't go inside.
        self.stats.skipped_mounts += 1
        self.stats.note(f"{child.path}: another filesystem is mounted here; not indexed")
        if existed:
            self._delete_tree(child.path, include_self=False)
        if child.defer:  # it will not be listed, so record its own row now
            self._update(child.entry_id, child.defer, count=not child.fresh)
            child.defer = None
        child.pending = []

    def _reuse_children(self, frame: _Frame) -> list[_Frame] | None:
        """Quick runs, for a folder whose own row matches the disk: take its children from the
        index and look only at its subfolders. None when a subfolder is not what the index
        says (the caller then lists the folder as usual)."""
        rows = self.session.execute(
            select(*_CHILD_COLUMNS).where(Entry.parent_id == frame.entry_id)
        ).all()
        subfolders = sum(row.kind == "dir" for row in rows)
        if subfolders:
            self._before_reading(frame, entries=subfolders * 20)  # a stat costs less than a listing
        children: list[_Frame] = []
        size = files = others = 0
        for row in rows:
            if row.kind == "file":
                files += 1
                size += row.size
                continue
            if row.kind != "dir":
                others += 1
                continue
            try:
                info = self.adapter.stat(row.path)
            except StorageError:
                return None
            if info.kind != "dir":
                return None
            child = _Frame(row.path, row.id, (row.size, row.tree_files, row.tree_dirs), own_size=info.size)
            self._compare(child, row, _values(info))
            self._skip_if_mount(child, info, existed=True)
            children.append(child)
        frame.size += size
        frame.files += files
        frame.dirs += len(children)
        self.stats.files += files
        self.stats.dirs += len(children)
        self.stats.others += others
        self.stats.reused_dirs += 1
        children.sort(key=lambda c: c.path, reverse=True)
        self._maybe_commit()
        return children

    def _finish(self, frame: _Frame) -> None:
        if frame.keep_old:
            frame.size, frame.files, frame.dirs = frame.old
            return
        totals = (frame.size, frame.files, frame.dirs)
        changed = totals != (frame.written or frame.old)
        values = {"size": frame.size, "tree_files": frame.files, "tree_dirs": frame.dirs} if changed else {}
        if frame.fresh and frame.defer:
            # A new folder with nothing in it: it is listed from now on.
            values.update(frame.defer)
            frame.defer = None
        if values:
            self._update(frame.entry_id, values, count=changed)
            self._maybe_commit()

    # -- writes -----------------------------------------------------------------

    def _update(self, entry_id: int, values: dict, *, count: bool = True) -> None:
        self._take()
        self.session.execute(
            update(Entry)
            .where(Entry.id == entry_id)
            .values(indexed_at=self.now, **values)
            .execution_options(synchronize_session=False)
        )
        self.stats.updated += count
        self._uncommitted += 1

    def _delete_tree(self, path: str, *, include_self: bool) -> None:
        # Byte order: every path under "a/b" sorts between "a/b/" and "a/b0".
        below = and_(Entry.path >= path + "/", Entry.path < path + "0")
        condition = and_(Entry.location_id == self.location_id,
                         or_(Entry.path == path, below) if include_self else below)
        # Count first: the parent_id cascade removes children before the DELETE reaches them,
        # so the statement's own row count is too low.
        self._take()
        count = self.session.scalar(select(func.count()).select_from(Entry).where(condition))
        # What was shared here is gone: its links do not pass to what comes to be here later.
        shares.lose(self.session, self.location_id, path, self.now, itself=include_self)
        # A part at a time, each committed: one statement for a folder of a million entries
        # keeps everything else from writing for most of a minute.
        remove_below(self.session, self.location_id, path, self._commit_and_go_on)
        self.session.execute(
            delete(Entry).where(condition).execution_options(synchronize_session=False)
        )
        self.stats.deleted += count
        self._uncommitted += min(count, REMOVE_ROWS)
