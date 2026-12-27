# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""The interface every storage backend implements, and its errors."""

from __future__ import annotations

import stat as stat_mod
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import BinaryIO
from collections.abc import Callable, Iterable, Iterator


@dataclass(frozen=True)
class EntryInfo:
    """What a backend reports about one entry. Links are described, never followed."""

    path: str
    name: str
    kind: str  # dir | file | symlink | other
    size: int
    mtime_ns: int
    ctime_ns: int
    dev: int
    inode: int
    nlink: int
    mode: int


def kind_of(mode: int) -> str:
    if stat_mod.S_ISDIR(mode):
        return "dir"
    if stat_mod.S_ISREG(mode):
        return "file"
    if stat_mod.S_ISLNK(mode):
        return "symlink"
    return "other"


def entry_info(path: str, name: str, st) -> EntryInfo:
    return EntryInfo(
        path=path,
        name=name,
        kind=kind_of(st.st_mode),
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        ctime_ns=st.st_ctime_ns,
        dev=st.st_dev,
        inode=st.st_ino,
        nlink=st.st_nlink,
        mode=st.st_mode,
    )


@dataclass
class CopyStats:
    """What a copy did. Entries that were not copied are listed (a sample) with the reason."""

    files: int = 0
    dirs: int = 0
    links: int = 0
    bytes: int = 0
    skipped_count: int = 0
    skipped: list[str] = field(default_factory=list)

    def skip(self, path: str, reason: str) -> None:
        self.skipped_count += 1
        if len(self.skipped) < 50:
            self.skipped.append(f"{path}: {reason}")


@dataclass
class KeptStats:
    """What deleting the original of a copy removed, and what it left where it was (a
    sample) with the reason: entries the copy does not hold as they are now."""

    removed: int = 0
    kept_count: int = 0
    kept: list[str] = field(default_factory=list)

    def keep(self, path: str, reason: str) -> None:
        self.kept_count += 1
        if len(self.kept) < 50:
            self.kept.append(f"{path}: {reason}")


class StorageError(Exception):
    code = "storage_error"
    status = 500
    default_message = "the storage operation failed"

    def __init__(self, path: str = "", message: str | None = None, *, code: str | None = None,
                 status: int | None = None):
        self.path = path
        self.message = message or self.default_message
        if code:
            self.code = code
        if status:
            self.status = status
        super().__init__(f"{self.message}: {path}" if path else self.message)


class NotFound(StorageError):
    code, status, default_message = "not_found", 404, "no such file or folder"


class AlreadyExists(StorageError):
    code, status, default_message = "already_exists", 409, "something with this name already exists"


class NotADirectory(StorageError):
    code, status, default_message = "not_a_directory", 400, "not a folder"


class IsADirectory(StorageError):
    code, status, default_message = "is_a_directory", 400, "this is a folder"


class UnsafePath(StorageError):
    code, status, default_message = "unsafe_path", 400, "symbolic links are not followed"


class PermissionDenied(StorageError):
    code, status, default_message = (
        "permission_denied", 403, "the DirHive server account cannot access this path"
    )


@dataclass
class StagingStats:
    files: int = 0
    dirs: int = 0
    bytes: int = 0
    top: list[tuple[str, bool]] = field(default_factory=list)  # (name, is a folder) directly inside
    removed: list[tuple[str, str]] = field(default_factory=list)  # (path, why), first 50
    removed_count: int = 0

    def remove(self, path: str, why: str) -> None:
        self.removed_count += 1
        if len(self.removed) < 50:
            self.removed.append((path, why))


class OffsetMismatch(StorageError):
    """A resumable upload chunk did not start where the file ends."""

    code, status, default_message = "offset_mismatch", 409, "the upload is at a different offset"

    def __init__(self, path: str, offset: int):
        super().__init__(path, f"the upload has {offset} bytes; send the next chunk from there")
        self.offset = offset


class StorageAdapter(ABC):
    """Paths are relative to the location root and already normalized by the caller or here.

    Implementations must never let a path reach outside the root, including through links.
    """

    kind: str

    @abstractmethod
    def stat(self, path: str = "") -> EntryInfo: ...

    @abstractmethod
    def list_dir(self, path: str = "") -> Iterator[EntryInfo]: ...

    @abstractmethod
    def open_read(self, path: str) -> BinaryIO: ...

    @abstractmethod
    def mkdir(self, path: str) -> EntryInfo: ...

    @abstractmethod
    def begin_write(self, path: str, *, overwrite: bool = False):
        """Start writing a file. The returned object has ``write(bytes)``, ``commit() -> EntryInfo``
        and ``abort()``. Readers never see a half-written file. Fails early if ``path`` exists
        and ``overwrite`` is false."""

    @abstractmethod
    def write(self, path: str, chunks: Iterable[bytes], *, overwrite: bool = False) -> EntryInfo:
        """Write a whole file in one call."""

    @abstractmethod
    def rename(self, src: str, dst: str) -> EntryInfo:
        """Move or rename. Never replaces an existing entry."""

    @abstractmethod
    def move_to_trash(self, path: str, *, expect: EntryInfo | None = None) -> str:
        """Move an entry into the location's trash and return its path there. With ``expect``
        only the entry it describes (the same file, size and time) is moved: something else
        that has the name by now stays, and that fails with code ``changed``."""

    @abstractmethod
    def restore_from_trash(self, trash_path: str, dst: str) -> EntryInfo:
        """Move an entry from the trash back to ``dst``. Never replaces anything."""

    @abstractmethod
    def purge_trash(self, trash_path: str) -> None:
        """Delete a trash entry for good."""

    @abstractmethod
    def clear_trash(self) -> None:
        """Delete the whole trash of the location, and DirHive's own folder if it is then empty."""

    @abstractmethod
    def makedirs(self, path: str) -> list[EntryInfo]:
        """Create a folder and any missing parents. Returns the folders created, top first."""

    @abstractmethod
    def remove(self, path: str) -> None:
        """Delete a file or a whole folder for good: only for what the caller made itself and
        is taking back. For the original of a copy there is ``remove_copied``."""

    @abstractmethod
    def remove_file(self, path: str, expect: EntryInfo) -> bool:
        """Delete the file at ``path`` for good if it is still the file ``expect`` describes
        (the same file, size and time). False, and nothing is deleted, if something else has
        that name by now. Never deletes a folder."""

    @abstractmethod
    def move_to(self, src: str, dest: StorageAdapter, dst: str) -> EntryInfo:
        """Rename ``src`` to ``dst`` in another location of the same kind. Never replaces
        anything; fails with code ``cross_device`` when the two are on different filesystems."""

    @abstractmethod
    def copy_to(self, src: str, dest: StorageAdapter, dst: str, *,
                on_bytes: Callable[[int], None] | None = None,
                check: Callable[[], None] | None = None,
                one_filesystem: bool = True) -> tuple[EntryInfo, CopyStats]:
        """Copy a file, link or whole folder to ``dst`` (in this or another location).
        The copy appears at ``dst`` only when complete; ``check`` may raise to stop it,
        and then nothing is left behind."""

    @abstractmethod
    def remove_copied(self, src: str, dest: StorageAdapter, dst: str, *,
                      check: Callable[[], None] | None = None) -> KeptStats:
        """Delete ``src`` for good once it was copied to ``dst`` (a move between disks), but
        only what the copy holds: a file when the copy has it with the same size and time, a
        link when the copy has the same link, a folder when nothing is left in it. Whatever
        was added or changed since it was copied, or is still being written, stays and is
        listed; so does everything when the copy is not there."""

    @abstractmethod
    def walk(self, path: str, *, one_filesystem: bool = True,
             skipped: list[tuple[str, str]] | None = None) -> Iterator[EntryInfo]:
        """Everything below the folder ``path``, each folder before its contents."""

    # -- resumable uploads: a hidden temporary file next to the target -----------------

    @abstractmethod
    def create_temp(self, path: str, *, overwrite: bool = False, check: bool = True) -> str:
        """Create an empty temporary file for ``path`` and return its name. With ``check``
        false, what is at ``path`` now is not looked at; commit_temp() looks when it is time."""

    @abstractmethod
    def temp_size(self, path: str, temp: str) -> int: ...

    @abstractmethod
    def open_temp(self, path: str, temp: str, offset: int):
        """Open the temporary file to add data at ``offset`` (which must be its size).
        Only one writer at a time; returns an object with ``write``, ``truncate``, ``close``."""

    @abstractmethod
    def commit_temp(self, path: str, temp: str, *, overwrite: bool = False,
                    mode: int | None = None) -> EntryInfo:
        """Put the finished upload in place. It keeps the permissions of the file it replaces;
        ``mode`` gives them when that file was moved to the trash first."""

    @abstractmethod
    def discard_temp(self, path: str, temp: str) -> None: ...

    def sweep_temp(self, path: str, before: float, keep: Iterable[str] = ()) -> list[str]:
        """Removes from the folder ``path`` DirHive's own temporary files and folders (see
        paths.is_temp_name) that nothing has changed since the time ``before`` and that are
        not named in ``keep``: the names removed. They are what a job or an upload leaves
        when its process is killed; no listing shows them, so nobody else could remove them."""
        return []

    # Staging folders: a hidden folder (with a temporary name) inside ``folder``, filled by
    # a helper process through the returned fd, cleaned, then renamed into place.

    @abstractmethod
    def create_staging(self, folder: str) -> tuple[str, int]:
        """Make an empty staging folder; return its name and an open fd of it (caller closes)."""

    @abstractmethod
    def clean_staging(self, folder: str, staging: str) -> StagingStats:
        """Remove links, special files and reserved names; count what is left."""

    @abstractmethod
    def adopt_staging(self, folder: str, staging: str, item: str | None, name: str) -> EntryInfo:
        """Rename the staging folder (item None) or one item in it to ``folder/name``."""

    @abstractmethod
    def merge_staging(self, folder: str, staging: str, item: str, name: str,
                      replaced: list[tuple[str, str, EntryInfo]]) -> EntryInfo:
        """Move what is in the folder ``item`` of a staging folder into the folder
        ``folder/name``, which is there already. A folder both have is gone into in the same
        way; anything else whose name is taken goes to the trash first and is added to
        ``replaced`` as (path, trash path, what it was), also when this fails part of the
        way. Nothing else in ``folder/name`` is touched."""

    @abstractmethod
    def remove_staging(self, folder: str, staging: str) -> None: ...

    def open_folder(self, path: str) -> int:
        """An fd of the folder ``path`` (not following links), for a child process to read
        from; the caller closes it."""
        raise StorageError(path, "this storage cannot hand out folders", code="unsupported_storage")

    def flatten_staging(self, folder: str, staging: str) -> int:
        """Move all files in the staging folder's subfolders up into it (numbering taken
        names) and remove the subfolders; returns how many were moved."""
        raise StorageError(folder, "this storage cannot do this", code="unsupported", status=400)

    def replace_with_link(self, source: str, path: str, *, expect: tuple[int, int, int],
                          expect_source: tuple[int, int, int] | None = None) -> EntryInfo:
        """Replace the file at ``path`` with a hard link to ``source``, but only while it is
        still the file ``expect`` (inode, size, mtime_ns) describes, and ``source`` the file
        ``expect_source`` describes."""
        raise StorageError(path, "this storage cannot make hard links", code="unsupported", status=400)

    def set_mtime(self, path: str, mtime_ns: int) -> EntryInfo:
        """Set the modification time of a file or folder (as clients that copy files keep
        theirs). Links are not followed."""
        raise StorageError(path, "this storage cannot set times", code="unsupported", status=400)

    def free_space(self, path: str) -> int | None:
        """Bytes free for this program at ``path``, if the backend knows."""
        return None

    def disk_space(self, path: str) -> tuple[int, int] | None:
        """(total, free) bytes of the disk ``path`` is on, if the backend knows. Free is what
        this program may use."""
        return None
