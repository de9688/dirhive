# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Local folders.

Every operation walks from the root one component at a time with ``openat``-style calls
and ``O_NOFOLLOW``, so a symbolic link anywhere in a path is refused instead of followed,
even if someone swaps a folder for a link while DirHive is working.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import os
import shutil
import stat
import time
import uuid
from datetime import datetime, UTC
from typing import BinaryIO
from collections.abc import Callable, Iterable, Iterator

from ..paths import RESERVED_DIR, PathError, is_temp_name, join, new_temp_name, normalize
from .base import (
    AlreadyExists,
    CopyStats,
    EntryInfo,
    IsADirectory,
    KeptStats,
    NotADirectory,
    NotFound,
    OffsetMismatch,
    PermissionDenied,
    StagingStats,
    StorageAdapter,
    StorageError,
    UnsafePath,
    entry_info,
)

_O_PATH = getattr(os, "O_PATH", 0)
_WALK = (_O_PATH or os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_LIST = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_APPEND = os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
_RENAME_NOREPLACE = 1
_BUFFER = 1024 * 1024
_COPY_CHUNK = 8 * 1024 * 1024


def _load_renameat2():
    try:
        fn = ctypes.CDLL(None, use_errno=True).renameat2
    except (OSError, AttributeError):
        return None
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    return fn


_renameat2 = _load_renameat2()


def _load_syncfs():
    try:
        fn = ctypes.CDLL(None, use_errno=True).syncfs
    except (OSError, AttributeError):
        return None
    fn.argtypes = [ctypes.c_int]
    fn.restype = ctypes.c_int
    return fn


_syncfs = _load_syncfs()


def _sync_filesystem(dir_fd: int) -> None:
    """Flush the filesystem that holds ``dir_fd`` to disk, so a copy is safe before the
    original is deleted. Only where syncfs is missing (not Linux) are all filesystems synced."""
    if _syncfs is None:
        os.sync()
        return
    # syncfs needs a real handle; ours are often O_PATH ones.
    fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        if _syncfs(fd) != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
    finally:
        os.close(fd)


def _exists(dir_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _remove_entry(dir_fd: int, name: str) -> None:
    """Delete a file, link or folder tree for good, without following links."""
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(name, dir_fd=dir_fd)  # fd-based, never follows links (Python >= 3.11)
    else:
        os.unlink(name, dir_fd=dir_fd)


def _check_temp(temp: str) -> None:
    if not is_temp_name(temp):
        raise PathError("not a temporary file name")


def _rename_noreplace(src_fd: int, src: str, dst_fd: int, dst: str) -> None:
    """Rename without ever replacing ``dst``; atomic where the kernel and filesystem allow."""
    if _renameat2 is not None:
        if _renameat2(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), _RENAME_NOREPLACE) == 0:
            return
        err = ctypes.get_errno()
        # EINVAL/ENOSYS/EOPNOTSUPP: this filesystem cannot do it; fall back below.
        if err not in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
            raise OSError(err, os.strerror(err))
    try:
        os.stat(dst, dir_fd=dst_fd, follow_symlinks=False)
    except FileNotFoundError:
        os.rename(src, dst, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
    else:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)


def _translate(exc: OSError, path: str) -> StorageError:
    code = exc.errno
    if code == errno.ENOENT:
        return NotFound(path)
    if code in (errno.EEXIST, errno.ENOTEMPTY):
        return AlreadyExists(path)
    if code == errno.ENOTDIR:
        return NotADirectory(path)
    if code == errno.EISDIR:
        return IsADirectory(path)
    if code == errno.ELOOP:
        return UnsafePath(path)
    if code in (errno.EACCES, errno.EPERM):
        return PermissionDenied(path)
    if code in (errno.ENOSPC, errno.EDQUOT):
        return StorageError(path, "the disk is full", code="no_space", status=507)
    if code == errno.EXDEV:
        return StorageError(path, "source and target are on different filesystems",
                            code="cross_device", status=409)
    if code == errno.EINVAL:
        return StorageError(path, "a folder cannot be moved into itself", code="invalid_move",
                            status=400)
    return StorageError(path, exc.strerror or str(exc), code="io_error")


def _open_below(fd: int, parts: tuple[str, ...], rel: str) -> int:
    """An fd, to list it, of the folder ``parts`` below the folder ``fd``; no link is followed."""
    at = os.dup(fd)
    try:
        for part in parts:
            nfd = os.open(part, _LIST, dir_fd=at)
            os.close(at)
            at = nfd
    except OSError as exc:
        os.close(at)
        raise _translate(exc, rel) from exc
    return at


def _check_target(pfd: int, name: str, rel: str, overwrite: bool) -> os.stat_result | None:
    """May a new file be written at ``name``? Returns what is there now, if anything."""
    try:
        st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _translate(exc, rel) from exc
    if stat.S_ISDIR(st.st_mode):
        raise IsADirectory(rel)
    if not overwrite:
        raise AlreadyExists(rel)
    if not stat.S_ISREG(st.st_mode):
        raise UnsafePath(rel, "only regular files can be replaced")
    return st


_DISCARDED = "discarded-"  # in DirHive's own folder: a trash emptied, to be deleted

class LocalStorage(StorageAdapter):
    kind = "local"

    def __init__(self, root: str):
        if not os.path.isabs(root):
            raise ValueError("the root of a local location must be an absolute path")
        # Links in the configured root itself are resolved once, here; below it none are followed.
        self.root = os.path.realpath(root)

    # -- path walking ---------------------------------------------------------

    def _parts(self, path: str, *, internal: bool = False) -> list[str]:
        rel = normalize(path, allow_reserved=internal)
        return rel.split("/") if rel else []

    def _component_error(self, exc: OSError, dir_fd: int, name: str, rel: str) -> StorageError:
        if exc.errno in (errno.ENOTDIR, errno.ELOOP):
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                st = None
            if st is not None and stat.S_ISLNK(st.st_mode):
                return UnsafePath(rel)
        return _translate(exc, rel)

    def _open_dir(self, parts: list[str], *, listable: bool = False) -> int:
        """Open the folder at ``parts`` and return its fd; the caller closes it."""
        try:
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError as exc:
            raise _translate(exc, "") from exc
        try:
            for i, part in enumerate(parts):
                rel = "/".join(parts[: i + 1])
                flags = _LIST if listable and i == len(parts) - 1 else _WALK
                try:
                    nfd = os.open(part, flags, dir_fd=fd)
                except OSError as exc:
                    raise self._component_error(exc, fd, part, rel) from exc
                os.close(fd)
                fd = nfd
                # O_PATH|O_NOFOLLOW can hand back the link itself; make sure it is a folder.
                if not stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise UnsafePath(rel, "not a folder (or a symbolic link)")
            return fd
        except BaseException:
            os.close(fd)
            raise

    @contextlib.contextmanager
    def _parent(self, path: str, *, internal: bool = False):
        parts = self._parts(path, internal=internal)
        if not parts:
            raise PathError("this needs a path inside the location, not the root")
        fd = self._open_dir(parts[:-1])
        try:
            yield fd, parts[-1], "/".join(parts)
        finally:
            os.close(fd)

    def _makedirs(self, parts: list[str]) -> None:
        fd = self._open_dir([])
        try:
            for i, part in enumerate(parts):
                rel = "/".join(parts[: i + 1])
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
                try:
                    nfd = os.open(part, _WALK, dir_fd=fd)
                except OSError as exc:
                    raise self._component_error(exc, fd, part, rel) from exc
                os.close(fd)
                fd = nfd
                if not stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise UnsafePath(rel, "not a folder (or a symbolic link)")
        finally:
            os.close(fd)

    # -- reading ----------------------------------------------------------------

    def stat(self, path: str = "") -> EntryInfo:
        if not self._parts(path):
            fd = self._open_dir([])
            try:
                return entry_info("", "", os.fstat(fd))
            finally:
                os.close(fd)
        with self._parent(path) as (pfd, name, rel):
            try:
                st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
            except OSError as exc:
                raise _translate(exc, rel) from exc
            return entry_info(rel, name, st)

    def list_dir(self, path: str = "") -> Iterator[EntryInfo]:
        parts = self._parts(path)
        rel = "/".join(parts)
        fd = self._open_dir(parts, listable=True)
        try:
            with os.scandir(fd) as it:
                for de in it:
                    if (not rel and de.name.casefold() == RESERVED_DIR) or is_temp_name(de.name):
                        continue
                    try:
                        st = de.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue  # removed while we were listing
                    except OSError as exc:
                        raise _translate(exc, join(rel, de.name)) from exc
                    yield entry_info(join(rel, de.name), de.name, st)
        except OSError as exc:
            raise _translate(exc, rel) from exc
        finally:
            os.close(fd)

    def open_read(self, path: str) -> BinaryIO:
        with self._parent(path) as (pfd, name, rel):
            try:
                fd = os.open(name, _READ, dir_fd=pfd)
            except OSError as exc:
                raise self._component_error(exc, pfd, name, rel) from exc
        try:
            st = os.fstat(fd)
            if stat.S_ISDIR(st.st_mode):
                raise IsADirectory(rel)
            if not stat.S_ISREG(st.st_mode):
                raise StorageError(rel, "only regular files can be read", code="not_a_file",
                                   status=400)
            os.set_blocking(fd, True)
            return os.fdopen(fd, "rb", buffering=_BUFFER)
        except BaseException:
            os.close(fd)
            raise

    # -- writing ----------------------------------------------------------------

    def mkdir(self, path: str) -> EntryInfo:
        with self._parent(path) as (pfd, name, rel):
            try:
                os.mkdir(name, 0o755, dir_fd=pfd)
                return entry_info(rel, name, os.stat(name, dir_fd=pfd, follow_symlinks=False))
            except OSError as exc:
                raise _translate(exc, rel) from exc

    def begin_write(self, path: str, *, overwrite: bool = False) -> PendingWrite:
        parts = self._parts(path)
        if not parts:
            raise PathError("this needs a path inside the location, not the root")
        rel = "/".join(parts)
        pfd = self._open_dir(parts[:-1])
        try:
            old = _check_target(pfd, parts[-1], rel, overwrite)
            tmp = new_temp_name()
            try:
                fd = os.open(tmp, _CREATE, 0o644, dir_fd=pfd)
            except OSError as exc:
                raise _translate(exc, rel) from exc
            if old is not None:
                # A new version keeps the permissions of the file it replaces (a script stays
                # executable), but never set-user-ID and the like.
                with contextlib.suppress(OSError):
                    os.fchmod(fd, stat.S_IMODE(old.st_mode) & 0o777)
        except BaseException:
            os.close(pfd)
            raise
        return PendingWrite(pfd, parts[-1], rel, tmp, fd, overwrite)

    def write(self, path: str, chunks: Iterable[bytes], *, overwrite: bool = False) -> EntryInfo:
        pending = self.begin_write(path, overwrite=overwrite)
        try:
            for chunk in chunks:
                pending.write(chunk)
            return pending.commit()
        except BaseException:
            pending.abort()
            raise

    def rename(self, src: str, dst: str) -> EntryInfo:
        with self._parent(src) as (sfd, sname, srel), self._parent(dst) as (dfd, dname, drel):
            try:
                _rename_noreplace(sfd, sname, dfd, dname)
                return entry_info(drel, dname, os.stat(dname, dir_fd=dfd, follow_symlinks=False))
            except OSError as exc:
                raise _translate(exc, drel if exc.errno == errno.EEXIST else srel) from exc

    def move_to_trash(self, path: str, *, expect: EntryInfo | None = None) -> str:
        if not self._parts(path):
            raise PathError("the location root cannot be moved to the trash")
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        bucket = [RESERVED_DIR, "trash", f"{stamp}-{uuid.uuid4().hex[:12]}"]
        self._makedirs(bucket)
        other = False
        with self._parent(path) as (sfd, name, rel):
            dfd = self._open_dir(bucket)
            try:
                _rename_noreplace(sfd, name, dfd, name)
                if expect is not None:
                    # Looked at once it is moved: what is in the trash now is what had the name,
                    # whatever was done to that name a moment before.
                    st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                    other = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != (
                        expect.dev, expect.inode, expect.size, expect.mtime_ns)
                    if other:
                        _rename_noreplace(dfd, name, sfd, name)
            except OSError as exc:
                if not other:
                    raise _translate(exc, rel) from exc
                # The name was taken again before it could go back: it stays in the trash, as
                # one more entry the caller moved there.
                other = False
            finally:
                os.close(dfd)
        if other:
            self._drop_empty_trash(bucket)
            raise StorageError(rel, "it is not what it was when it was looked at", code="changed", status=409)
        return "/".join([*bucket, name])

    def _drop_empty_trash(self, bucket: list[str]) -> None:
        with contextlib.suppress(OSError, StorageError):
            fd = self._open_dir(bucket[:-1])
            try:
                os.rmdir(bucket[-1], dir_fd=fd)
            finally:
                os.close(fd)

    def restore_from_trash(self, trash_path: str, dst: str) -> EntryInfo:
        """Move an entry out of the trash back into the location (never replacing anything)."""
        tparts = self._parts(trash_path, internal=True)
        if len(tparts) != 4 or tparts[:2] != [RESERVED_DIR, "trash"]:
            raise PathError("not a trash path")
        with self._parent(trash_path, internal=True) as (sfd, sname, srel), \
                self._parent(dst) as (dfd, dname, drel):
            try:
                _rename_noreplace(sfd, sname, dfd, dname)
                info = entry_info(drel, dname, os.stat(dname, dir_fd=dfd, follow_symlinks=False))
            except OSError as exc:
                raise _translate(exc, drel if exc.errno == errno.EEXIST else srel) from exc
        self.purge_trash(trash_path)  # remove the now-empty bucket
        return info

    def purge_trash(self, trash_path: str) -> None:
        """Delete a trash entry for good, together with its bucket folder."""
        tparts = self._parts(trash_path, internal=True)
        if len(tparts) != 4 or tparts[:2] != [RESERVED_DIR, "trash"]:
            raise PathError("not a trash path")
        fd = self._open_dir(tparts[:2])
        try:
            # fd-based and never follows links (Python >= 3.11).
            shutil.rmtree(tparts[2], dir_fd=fd)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise _translate(exc, "/".join(tparts[:3])) from exc
        finally:
            os.close(fd)


    def discard_trash(self) -> None:
        """Takes the whole trash out of the way in one step, however much it holds;
        delete_discarded deletes it."""
        try:
            fd = self._open_dir([RESERVED_DIR])
        except StorageError as exc:
            if exc.code == "not_found":
                return
            raise
        try:
            with contextlib.suppress(FileNotFoundError):
                os.rename("trash", f"{_DISCARDED}{uuid.uuid4().hex[:12]}", src_dir_fd=fd, dst_dir_fd=fd)
        except OSError as exc:
            raise _translate(exc, f"{RESERVED_DIR}/trash") from exc
        finally:
            os.close(fd)

    def delete_discarded(self, older: float = 0.0) -> int:
        """Deletes for good what discard_trash took away (at least ``older`` seconds ago),
        also what an earlier try left when it was stopped: how many it found."""
        try:
            fd = self._open_dir([RESERVED_DIR], listable=True)
        except StorageError as exc:
            if exc.code == "not_found":
                return 0
            raise
        try:
            found = [name for name in os.listdir(fd) if name.startswith(_DISCARDED)
                     and time.time() - os.stat(name, dir_fd=fd, follow_symlinks=False).st_ctime >= older]
            for name in found:
                shutil.rmtree(name, ignore_errors=True, dir_fd=fd)
        except OSError as exc:
            raise _translate(exc, RESERVED_DIR) from exc
        finally:
            os.close(fd)
        if found:
            self._drop_empty_reserved()
        return len(found)

    def _drop_empty_reserved(self) -> None:
        fd = self._open_dir([])
        try:
            with contextlib.suppress(OSError):  # not empty: something else of ours is there
                os.rmdir(RESERVED_DIR, dir_fd=fd)
        finally:
            os.close(fd)

    def clear_trash(self) -> None:
        self.delete_discarded()
        fd = self._open_dir([])
        try:
            try:
                rfd = os.open(RESERVED_DIR, _LIST, dir_fd=fd)
            except FileNotFoundError:
                return
            except OSError as exc:
                raise self._component_error(exc, fd, RESERVED_DIR, RESERVED_DIR) from exc
            try:
                with contextlib.suppress(FileNotFoundError):
                    shutil.rmtree("trash", dir_fd=rfd)
            except OSError as exc:
                raise _translate(exc, f"{RESERVED_DIR}/trash") from exc
            finally:
                os.close(rfd)
            with contextlib.suppress(OSError):  # not empty: something else of ours is there
                os.rmdir(RESERVED_DIR, dir_fd=fd)
        finally:
            os.close(fd)

    def makedirs(self, path: str) -> list[EntryInfo]:
        parts = self._parts(path)
        created: list[EntryInfo] = []
        fd = self._open_dir([])
        try:
            for i, part in enumerate(parts):
                rel = "/".join(parts[: i + 1])
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                    made = True
                except FileExistsError:
                    made = False
                except OSError as exc:
                    raise _translate(exc, rel) from exc
                try:
                    nfd = os.open(part, _WALK, dir_fd=fd)
                except OSError as exc:
                    raise self._component_error(exc, fd, part, rel) from exc
                os.close(fd)
                fd = nfd
                if not stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise NotADirectory(rel, "a file with this name is in the way")
                if made:
                    created.append(entry_info(rel, part, os.fstat(fd)))
            return created
        finally:
            os.close(fd)

    def remove(self, path: str) -> None:
        with self._parent(path) as (pfd, name, rel):
            if not _exists(pfd, name):
                raise NotFound(rel)
            try:
                _remove_entry(pfd, name)
            except OSError as exc:
                raise _translate(exc, rel) from exc

    def _same_kind(self, dest: StorageAdapter) -> LocalStorage:
        if not isinstance(dest, LocalStorage):
            raise StorageError("", "both locations must be local folders", code="unsupported_storage")
        return dest

    def _inside(self, src: str, dest: LocalStorage, dst: str) -> bool:
        """Is ``dst`` (in ``dest``) the same as, or inside, ``src`` (here)? Roots are real paths
        and nothing below them is a link we follow, so comparing strings is enough."""
        a = os.path.join(self.root, src)
        b = os.path.join(dest.root, dst)
        return b == a or b.startswith(a + os.sep)

    def remove_file(self, path: str, expect: EntryInfo) -> bool:
        with self._parent(path) as (pfd, name, rel):
            try:
                st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
                same = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) == (
                    expect.dev, expect.inode, expect.size, expect.mtime_ns)
                if not stat.S_ISREG(st.st_mode) or not same:
                    return False
                os.unlink(name, dir_fd=pfd)  # refuses a folder, should one have taken the name just now
            except OSError as exc:
                if exc.errno in (errno.EISDIR, errno.EPERM):
                    with contextlib.suppress(OSError):
                        if stat.S_ISDIR(os.stat(name, dir_fd=pfd, follow_symlinks=False).st_mode):
                            return False
                raise _translate(exc, rel) from exc
        return True

    def move_to(self, src: str, dest: StorageAdapter, dst: str) -> EntryInfo:
        dest = self._same_kind(dest)
        if self._inside(normalize(src), dest, normalize(dst)):
            raise StorageError(dst, "a folder cannot be moved into itself", code="invalid_move", status=400)
        with self._parent(src) as (sfd, sname, srel), dest._parent(dst) as (dfd, dname, drel):
            try:
                _rename_noreplace(sfd, sname, dfd, dname)
                return entry_info(drel, dname, os.stat(dname, dir_fd=dfd, follow_symlinks=False))
            except OSError as exc:
                raise _translate(exc, drel if exc.errno == errno.EEXIST else srel) from exc

    def copy_to(self, src: str, dest: StorageAdapter, dst: str, *,
                on_bytes: Callable[[int], None] | None = None,
                check: Callable[[], None] | None = None,
                one_filesystem: bool = True) -> tuple[EntryInfo, CopyStats]:
        dest = self._same_kind(dest)
        sparts, dparts = self._parts(src), dest._parts(dst)
        if not sparts or not dparts:
            raise PathError("this needs a path inside the location, not the root")
        srel, drel = "/".join(sparts), "/".join(dparts)
        if os.path.join(self.root, srel) == os.path.join(dest.root, drel):
            raise AlreadyExists(drel)
        if self._inside(srel, dest, drel):
            raise StorageError(drel, "a folder cannot be copied into itself", code="invalid_move", status=400)
        stats = CopyStats()
        copier = _Copier(stats, on_bytes, check or (lambda: None), one_filesystem)
        spfd = self._open_dir(sparts[:-1])
        try:
            dpfd = dest._open_dir(dparts[:-1])
            try:
                sname, dname = sparts[-1], dparts[-1]
                try:
                    st = os.stat(sname, dir_fd=spfd, follow_symlinks=False)
                except OSError as exc:
                    raise _translate(exc, srel) from exc
                if _exists(dpfd, dname):
                    raise AlreadyExists(drel)
                tmp = new_temp_name()
                try:
                    copier.copy(spfd, sname, st, dpfd, tmp, srel)
                    _sync_filesystem(dpfd)
                    _rename_noreplace(dpfd, tmp, dpfd, dname)
                except OSError as exc:
                    raise _translate(exc, drel if exc.errno == errno.EEXIST else srel) from exc
                finally:
                    with contextlib.suppress(OSError):
                        _remove_entry(dpfd, tmp)  # only there if something went wrong
                info = entry_info(drel, dname, os.stat(dname, dir_fd=dpfd, follow_symlinks=False))
                return info, stats
            finally:
                os.close(dpfd)
        finally:
            os.close(spfd)

    def remove_copied(self, src: str, dest: StorageAdapter, dst: str, *,
                      check: Callable[[], None] | None = None) -> KeptStats:
        dest = self._same_kind(dest)
        dparts = dest._parts(dst)
        if not dparts:
            raise PathError("this needs a path inside the location, not the root")
        stats = KeptStats()
        with self._parent(src) as (spfd, sname, srel):
            try:
                st = os.stat(sname, dir_fd=spfd, follow_symlinks=False)
            except OSError as exc:
                raise _translate(exc, srel) from exc
            try:
                dpfd = dest._open_dir(dparts[:-1])
            except StorageError:
                dpfd = -1  # the folder of the copy is gone, and the copy with it: everything stays
            try:
                _CopyRemover(stats, check or (lambda: None)).remove(spfd, sname, st, dpfd, dparts[-1], srel)
            finally:
                if dpfd >= 0:
                    os.close(dpfd)
        return stats

    def walk(self, path: str, *, one_filesystem: bool = True,
             skipped: list[tuple[str, str]] | None = None) -> Iterator[EntryInfo]:
        start = self.stat(path)
        if start.kind != "dir":
            raise NotADirectory(start.path)
        stack = [start.path]
        while stack:
            current = stack.pop()
            try:
                children = sorted(self.list_dir(current), key=lambda e: e.name)
            except StorageError as exc:
                if skipped is not None:
                    skipped.append((current, exc.message))
                continue
            below = []
            for info in children:
                if info.kind == "dir" and one_filesystem and info.dev != start.dev:
                    if skipped is not None:
                        skipped.append((info.path, "another filesystem is mounted here"))
                    continue
                yield info
                if info.kind == "dir":
                    below.append(info.path)
            stack.extend(reversed(below))

    # -- resumable uploads ---------------------------------------------------------

    def create_temp(self, path: str, *, overwrite: bool = False, check: bool = True) -> str:
        with self._parent(path) as (pfd, name, rel):
            if check:
                _check_target(pfd, name, rel, overwrite)
            temp = new_temp_name()
            try:
                os.close(os.open(temp, _CREATE, 0o644, dir_fd=pfd))
            except OSError as exc:
                raise _translate(exc, rel) from exc
            return temp

    def temp_size(self, path: str, temp: str) -> int:
        _check_temp(temp)
        with self._parent(path) as (pfd, _name, rel):
            try:
                return os.stat(temp, dir_fd=pfd, follow_symlinks=False).st_size
            except FileNotFoundError:
                raise NotFound(rel, "the upload's temporary file is gone") from None

    def open_temp(self, path: str, temp: str, offset: int) -> TempFile:
        _check_temp(temp)
        with self._parent(path) as (pfd, _name, rel):
            try:
                fd = os.open(temp, _APPEND, dir_fd=pfd)
            except FileNotFoundError:
                raise NotFound(rel, "the upload's temporary file is gone") from None
            except OSError as exc:
                raise self._component_error(exc, pfd, temp, rel) from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise UnsafePath(rel, "not a regular file")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StorageError(rel, "another request is adding to this upload",
                                   code="upload_busy", status=409) from None
            size = os.fstat(fd).st_size
            if size != offset:
                raise OffsetMismatch(rel, size)
            os.lseek(fd, offset, os.SEEK_SET)
            return TempFile(fd, rel, offset)
        except BaseException:
            os.close(fd)
            raise

    def commit_temp(self, path: str, temp: str, *, overwrite: bool = False,
                    mode: int | None = None) -> EntryInfo:
        _check_temp(temp)
        with self._parent(path) as (pfd, name, rel):
            old = _check_target(pfd, name, rel, overwrite)  # something may have appeared meanwhile
            if old is not None:
                mode = old.st_mode
            try:
                fd = os.open(temp, _APPEND, dir_fd=pfd)
                try:
                    if mode is not None:  # keep the permissions of the file being replaced
                        with contextlib.suppress(OSError):
                            os.fchmod(fd, stat.S_IMODE(mode) & 0o777)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                if overwrite:
                    os.replace(temp, name, src_dir_fd=pfd, dst_dir_fd=pfd)
                else:
                    _rename_noreplace(pfd, temp, pfd, name)
                return entry_info(rel, name, os.stat(name, dir_fd=pfd, follow_symlinks=False))
            except OSError as exc:
                raise _translate(exc, rel) from exc

    def sweep_temp(self, path: str, before: float, keep: Iterable[str] = ()) -> list[str]:
        keep = set(keep)
        gone: list[str] = []
        fd = self._open_dir(self._parts(path), listable=True)
        try:
            with os.scandir(fd) as it:
                names = [de.name for de in it if is_temp_name(de.name) and de.name not in keep]
            for name in names:
                try:
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    # When the entry itself last changed, which no program can set back: no
                    # earlier than when it was made, so later than ``before`` for what a
                    # running job made, and for a file that is still written to.
                    if max(st.st_ctime, st.st_mtime) >= before:
                        continue
                    _remove_entry(fd, name)
                except OSError:
                    continue
                gone.append(name)
        except OSError as exc:
            raise _translate(exc, path) from exc
        finally:
            os.close(fd)
        return gone

    def discard_temp(self, path: str, temp: str) -> None:
        _check_temp(temp)
        try:
            with self._parent(path) as (pfd, _name, _rel), contextlib.suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=pfd)
        except (StorageError, PathError):
            pass  # the folder itself is gone


    # -- staging folders (archive extraction) ---------------------------------------

    def _staging_fd(self, folder: str, staging: str) -> tuple[int, int]:
        """(parent fd, staging fd); the caller closes both."""
        _check_temp(staging)
        pfd = self._open_dir(self._parts(folder))
        try:
            sfd = os.open(staging, _LIST, dir_fd=pfd)
        except OSError as exc:
            os.close(pfd)
            raise _translate(exc, join(folder, staging)) from exc
        return pfd, sfd

    def open_folder(self, path: str) -> int:
        return self._open_dir(self._parts(path), listable=True)

    def create_staging(self, folder: str) -> tuple[str, int]:
        name = new_temp_name()
        pfd = self._open_dir(self._parts(folder))
        try:
            try:
                os.mkdir(name, 0o700, dir_fd=pfd)
                fd = os.open(name, _LIST, dir_fd=pfd)
            except OSError as exc:
                raise _translate(exc, folder) from exc
        finally:
            os.close(pfd)
        return name, fd

    def clean_staging(self, folder: str, staging: str) -> StagingStats:
        stats = StagingStats()
        pfd, sfd = self._staging_fd(folder, staging)
        try:
            stats.top = sorted(_clean_tree(sfd, "", stats, top=True))
        finally:
            os.close(sfd)
            os.close(pfd)
        return stats

    def replace_with_link(self, source: str, path: str, *, expect: tuple[int, int, int],
                          expect_source: tuple[int, int, int] | None = None) -> EntryInfo:
        """Make ``path`` a hard link to ``source``. ``expect`` (and ``expect_source``) are the
        (inode, size, mtime) the files had when they were compared."""
        with self._parent(source) as (sfd, sname, srel), self._parent(path) as (dfd, dname, drel):
            try:
                src = os.stat(sname, dir_fd=sfd, follow_symlinks=False)
                cur = os.stat(dname, dir_fd=dfd, follow_symlinks=False)
            except OSError as exc:
                raise _translate(exc, drel) from exc
            if not stat.S_ISREG(src.st_mode) or not stat.S_ISREG(cur.st_mode):
                raise StorageError(drel, "only regular files can be linked", code="not_a_file", status=400)
            if (cur.st_ino, cur.st_size, cur.st_mtime_ns) != expect:
                raise StorageError(drel, "the file changed since it was compared", code="changed", status=409)
            if cur.st_dev != src.st_dev:
                raise StorageError(drel, "hard links cannot cross file systems", code="cross_device", status=400)
            if cur.st_ino != src.st_ino:
                temp = new_temp_name()
                try:
                    os.link(sname, temp, src_dir_fd=sfd, dst_dir_fd=dfd, follow_symlinks=False)
                except OSError as exc:
                    raise _translate(exc, drel) from exc
                try:
                    # The new link is the file to keep exactly as it was compared, or nothing.
                    lst = os.stat(temp, dir_fd=dfd, follow_symlinks=False)
                    if expect_source is not None and (lst.st_ino, lst.st_size, lst.st_mtime_ns) != expect_source:
                        raise StorageError(srel, "the file to keep changed since it was compared",
                                           code="changed", status=409)
                    os.rename(temp, dname, src_dir_fd=dfd, dst_dir_fd=dfd)
                except (OSError, StorageError) as exc:
                    with contextlib.suppress(OSError):
                        os.unlink(temp, dir_fd=dfd)
                    if isinstance(exc, StorageError):
                        raise
                    raise _translate(exc, drel) from exc
            return entry_info(drel, dname, os.stat(dname, dir_fd=dfd, follow_symlinks=False))

    def set_mtime(self, path: str, mtime_ns: int) -> EntryInfo:
        with self._parent(path) as (pfd, name, rel):
            try:
                st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
                if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                    raise StorageError(rel, "only files and folders have times set", code="not_a_file", status=400)
                os.utime(name, ns=(st.st_atime_ns, mtime_ns), dir_fd=pfd, follow_symlinks=False)
                return entry_info(rel, name, os.stat(name, dir_fd=pfd, follow_symlinks=False))
            except OSError as exc:
                raise _translate(exc, rel) from exc

    def free_space(self, path: str) -> int | None:
        space = self.disk_space(path)
        return space[1] if space else None

    def disk_space(self, path: str) -> tuple[int, int] | None:
        fd = self._open_dir(self._parts(path))
        try:
            st = os.fstatvfs(fd)
            return st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
        except OSError:
            return None
        finally:
            os.close(fd)

    def adopt_staging(self, folder: str, staging: str, item: str | None, name: str) -> EntryInfo:
        rel = join(folder, name)
        pfd, sfd = self._staging_fd(folder, staging)
        try:
            src_fd, src_name = (pfd, staging) if item is None else (sfd, item)
            if item is None:
                # An ordinary folder now: it was private while it was being filled.
                os.chmod(sfd, 0o755)  # nosec B103
            try:
                _rename_noreplace(src_fd, src_name, pfd, name)
                return entry_info(rel, name, os.stat(name, dir_fd=pfd, follow_symlinks=False))
            except OSError as exc:
                raise _translate(exc, rel) from exc
        finally:
            os.close(sfd)
            os.close(pfd)

    def merge_staging(self, folder: str, staging: str, item: str, name: str,
                      replaced: list[tuple[str, str, EntryInfo]]) -> EntryInfo:
        rel = join(folder, name)
        pfd, sfd = self._staging_fd(folder, staging)
        try:
            # One folder at a time, each opened from the top: a tree of any shape, few fds.
            pending: list[tuple[str, ...]] = [()]
            while pending:
                below = pending.pop()
                at = "/".join((rel, *below))
                src = dst = -1
                try:
                    src = _open_below(sfd, (item, *below), at)
                    dst = _open_below(pfd, (name, *below), at)
                    for entry in sorted(os.listdir(src)):
                        path = f"{at}/{entry}"
                        new = os.stat(entry, dir_fd=src, follow_symlinks=False)
                        try:
                            old = os.stat(entry, dir_fd=dst, follow_symlinks=False)
                        except FileNotFoundError:
                            old = None
                        if old is not None and stat.S_ISDIR(new.st_mode) and stat.S_ISDIR(old.st_mode):
                            pending.append((*below, entry))
                            continue
                        if old is not None:
                            replaced.append((path, self.move_to_trash(path), entry_info(path, entry, old)))
                        _rename_noreplace(src, entry, dst, entry)
                except OSError as exc:
                    raise _translate(exc, at) from exc
                finally:
                    for fd in (src, dst):
                        if fd >= 0:
                            os.close(fd)
            try:
                return entry_info(rel, name, os.stat(name, dir_fd=pfd, follow_symlinks=False))
            except OSError as exc:
                raise _translate(exc, rel) from exc
        finally:
            os.close(sfd)
            os.close(pfd)

    def remove_staging(self, folder: str, staging: str) -> None:
        _check_temp(staging)
        try:
            pfd = self._open_dir(self._parts(folder))
        except (StorageError, PathError):
            return  # the folder itself is gone
        try:
            with contextlib.suppress(FileNotFoundError):
                shutil.rmtree(staging, dir_fd=pfd)
        except OSError as exc:
            raise _translate(exc, join(folder, staging)) from exc
        finally:
            os.close(pfd)

    def flatten_staging(self, folder: str, staging: str) -> int:
        """Move every file below the staging folder's subfolders up into it, numbering names
        that are taken ("a (2).txt"), and remove the then empty subfolders. Call it after
        clean_staging, when only folders and regular files are left. Returns files moved."""
        pfd, sfd = self._staging_fd(folder, staging)
        moved = 0
        try:
            with os.scandir(sfd) as it:
                top = sorted((e.name, e.is_dir(follow_symlinks=False)) for e in it)
            taken = {name for name, _ in top}
            for name, is_dir in top:
                if not is_dir:
                    continue
                stack = [(os.open(name, _LIST, dir_fd=sfd))]
                while stack:
                    fd = stack.pop()
                    try:
                        with os.scandir(fd) as it:
                            children = sorted(it, key=lambda e: e.name)
                        subdirs = []
                        for child in children:
                            if child.is_dir(follow_symlinks=False):
                                subdirs.append(os.open(child.name, _LIST, dir_fd=fd))
                                continue
                            target = _numbered_name(child.name, taken)
                            _rename_noreplace(fd, child.name, sfd, target)
                            taken.add(target)
                            moved += 1
                        stack.extend(reversed(subdirs))
                    finally:
                        os.close(fd)
                shutil.rmtree(name, dir_fd=sfd)
                taken.discard(name)
        except OSError as exc:
            raise _translate(exc, folder) from exc
        finally:
            os.close(sfd)
            os.close(pfd)
        return moved


def _numbered_name(name: str, taken: set[str]) -> str:
    if name not in taken:
        return name
    stem, ext = os.path.splitext(name)
    if not stem:
        stem, ext = name, ""
    for n in range(2, 1_000_000):
        candidate = f"{stem} ({n}){ext}"
        if candidate not in taken and len(candidate.encode("utf-8", "surrogateescape")) <= 255:
            return candidate
    raise OSError(17, "no free name")


def _clean_tree(root_fd: int, prefix: str, stats: StagingStats, *, top: bool = False) -> list[tuple[str, bool]]:
    """Walk a staging folder by fd: keep folders and regular files, remove everything else."""
    kept: list[tuple[str, bool]] = []
    stack = [(os.dup(root_fd), prefix)]
    first = True
    while stack:
        fd, rel = stack.pop()
        try:
            with os.scandir(fd) as it:
                names = sorted(e.name for e in it)
            for name in names:
                path = f"{rel}/{name}" if rel else name
                try:
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                why = None
                if name.casefold() == RESERVED_DIR or is_temp_name(name):
                    why = "reserved name"
                elif stat.S_ISLNK(st.st_mode):
                    why = "symbolic link"
                elif not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                    why = "special file"
                elif stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                    # Nothing DirHive extracts has two names. A second one may be outside the
                    # staging folder: a file of somebody else that only looks extracted.
                    why = "hard link"
                if why:
                    _remove_entry(fd, name)
                    stats.remove(path, why)
                    continue
                if first:
                    kept.append((name, stat.S_ISDIR(st.st_mode)))
                # The staging folder is private and the extracting program has ended, so the
                # name is still what was checked above. No setuid, setgid or sticky bits.
                if stat.S_ISDIR(st.st_mode):
                    stats.dirs += 1
                    if st.st_mode & 0o7700 != 0o700:
                        os.chmod(name, (stat.S_IMODE(st.st_mode) & 0o777) | 0o700, dir_fd=fd)
                    stack.append((os.open(name, _LIST, dir_fd=fd), path))
                else:
                    stats.files += 1
                    stats.bytes += st.st_size
                    if st.st_mode & 0o7000:
                        os.chmod(name, stat.S_IMODE(st.st_mode) & 0o777, dir_fd=fd)
        finally:
            os.close(fd)
        first = False
    return kept if top else []


class TempFile:
    """The temporary file of a resumable upload, locked for one writer."""

    def __init__(self, fd: int, path: str, offset: int):
        self.fd = fd
        self.path = path
        self.offset = offset

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        try:
            while view:
                view = view[os.write(self.fd, view):]
        except OSError as exc:
            raise _translate(exc, self.path) from exc
        self.offset += len(data)

    def truncate(self, size: int) -> None:
        os.ftruncate(self.fd, size)
        os.lseek(self.fd, size, os.SEEK_SET)
        self.offset = size

    def close(self) -> None:
        with contextlib.suppress(OSError):
            os.close(self.fd)  # also releases the lock


class _Copier:
    """Copies one entry (a whole folder tree, iteratively) between two open folders."""

    def __init__(self, stats: CopyStats, on_bytes, check, one_filesystem: bool):
        self.stats = stats
        self.on_bytes = on_bytes
        self.check = check
        self.one_filesystem = one_filesystem

    def copy(self, spfd: int, sname: str, st, dpfd: int, dname: str, rel: str) -> None:
        if stat.S_ISREG(st.st_mode):
            if not self._file(spfd, sname, dpfd, dname, rel):
                raise PermissionDenied(rel)
        elif stat.S_ISLNK(st.st_mode):
            self._link(spfd, sname, dpfd, dname)
        elif stat.S_ISDIR(st.st_mode):
            self._tree(spfd, sname, st, dpfd, dname, rel)
        else:
            raise StorageError(rel, "only files, folders and links can be copied", code="not_a_file",
                               status=400)

    def _tree(self, spfd: int, sname: str, st, dpfd: int, dname: str, rel: str) -> None:
        stack: list[list] = []

        def enter(sp: int, sn: str, sst, dp: int, dn: str, r: str) -> bool:
            try:
                sfd = os.open(sn, _LIST, dir_fd=sp)
            except PermissionError:
                if not stack:
                    raise
                self.stats.skip(r, "cannot be read")
                return False
            try:
                os.mkdir(dn, 0o700, dir_fd=dp)
                dfd = os.open(dn, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dp)
            except BaseException:
                os.close(sfd)
                raise
            try:
                names = sorted(os.listdir(sfd), reverse=True)
            except PermissionError:
                names = []
                self.stats.skip(r, "its contents cannot be read")
            stack.append([sfd, dfd, names, sst, r])
            self.stats.dirs += 1
            return True

        try:
            enter(spfd, sname, st, dpfd, dname, rel)
            while stack:
                sfd, dfd, names, sst, r = stack[-1]
                if names:
                    self.check()
                    name = names.pop()
                    if is_temp_name(name):
                        continue  # something still being written
                    crel = f"{r}/{name}"
                    try:
                        cst = os.stat(name, dir_fd=sfd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISDIR(cst.st_mode):
                        if self.one_filesystem and cst.st_dev != st.st_dev:
                            self.stats.skip(crel, "another filesystem is mounted here")
                        else:
                            enter(sfd, name, cst, dfd, name, crel)
                    elif stat.S_ISREG(cst.st_mode):
                        self._file(sfd, name, dfd, name, crel)
                    elif stat.S_ISLNK(cst.st_mode):
                        self._link(sfd, name, dfd, name)
                    else:
                        self.stats.skip(crel, "special files are not copied")
                    continue
                # Folder done: now give it the original's permissions (never setuid, setgid or
                # sticky: the copy belongs to DirHive's account) and times.
                os.chmod(dfd, stat.S_IMODE(sst.st_mode) & 0o777)
                os.utime(dfd, ns=(sst.st_atime_ns, sst.st_mtime_ns))
                os.close(sfd)
                os.close(dfd)
                stack.pop()
        finally:
            for sfd, dfd, *_ in stack:
                os.close(sfd)
                os.close(dfd)

    def _file(self, spfd: int, sname: str, dpfd: int, dname: str, rel: str) -> bool:
        try:
            sfd = os.open(sname, _READ, dir_fd=spfd)
        except PermissionError:
            self.stats.skip(rel, "cannot be read")
            return False
        try:
            st = os.fstat(sfd)
            if not stat.S_ISREG(st.st_mode):
                self.stats.skip(rel, "changed while it was being copied")
                return False
            os.set_blocking(sfd, True)
            dfd = os.open(dname, _CREATE, 0o600, dir_fd=dpfd)
            try:
                self._data(sfd, dfd)
                os.chmod(dfd, stat.S_IMODE(st.st_mode) & 0o777)  # not setuid or setgid, as above
                os.utime(dfd, ns=(st.st_atime_ns, st.st_mtime_ns))
            finally:
                os.close(dfd)
            self.stats.files += 1
            return True
        finally:
            os.close(sfd)

    def _data(self, sfd: int, dfd: int) -> None:
        in_kernel = hasattr(os, "copy_file_range")
        while True:
            self.check()
            if in_kernel:
                try:
                    n = os.copy_file_range(sfd, dfd, _COPY_CHUNK)
                except OSError as exc:
                    if exc.errno in (errno.EXDEV, errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.EPERM):
                        in_kernel = False  # older kernel or filesystem: copy through memory
                        continue
                    raise
            else:
                data = os.read(sfd, _COPY_CHUNK)
                view = memoryview(data)
                while view:
                    view = view[os.write(dfd, view):]
                n = len(data)
            if n == 0:
                return
            self.stats.bytes += n
            if self.on_bytes:
                self.on_bytes(n)

    def _link(self, spfd: int, sname: str, dpfd: int, dname: str) -> None:
        # Copied as a link; DirHive never follows it, wherever it points.
        os.symlink(os.readlink(sname, dir_fd=spfd), dname, dir_fd=dpfd)
        self.stats.links += 1


# Coarser time units of filesystems a copy may be on: NTFS 100 ns, some network shares 1 µs,
# exFAT 10 ms, ext3 and HFS+ 1 s, FAT 2 s.
_TIME_UNITS = (100, 1_000, 10_000_000, 1_000_000_000, 2_000_000_000)


def _same_time(original_ns: int, copy_ns: int) -> bool:
    """A copy is given its original's modification time; a filesystem that keeps coarser
    times cuts or rounds it, to a multiple of its unit less than one unit away."""
    if original_ns == copy_ns:
        return True
    apart = abs(original_ns - copy_ns)
    return any(copy_ns % unit == 0 and apart < unit for unit in _TIME_UNITS)


class _CopyRemover:
    """Deletes the original of a copy (a whole folder tree, iteratively), but only what the
    copy holds as it is now: what was added or changed while it was being copied stays."""

    def __init__(self, stats: KeptStats, check):
        self.stats = stats
        self.check = check

    def remove(self, spfd: int, sname: str, st, dpfd: int, dname: str, rel: str) -> None:
        if stat.S_ISDIR(st.st_mode):
            self._tree(spfd, sname, dpfd, dname, rel)
        elif self._copied(spfd, sname, st, dpfd, dname, rel):
            self._delete(os.unlink, spfd, sname, rel)

    def _delete(self, how, pfd: int, name: str, rel: str) -> bool:
        try:
            how(name, dir_fd=pfd)
        except FileNotFoundError:
            return True
        except OSError as exc:
            if how is os.rmdir and exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                self.stats.keep(rel, "something was added to it")  # after it was listed
            else:
                self.stats.keep(rel, f"could not be deleted: {exc.strerror or exc}")
            return False
        self.stats.removed += 1
        return True

    def _copied(self, spfd: int, sname: str, st, dpfd: int, dname: str, rel: str) -> bool:
        """Does the copy hold this file or link as it is now? Lists it as kept if not."""
        cst = None
        if dpfd >= 0:
            with contextlib.suppress(OSError):
                cst = os.stat(dname, dir_fd=dpfd, follow_symlinks=False)
        if cst is None:
            self.stats.keep(rel, "it is not in the copy")
            return False
        try:
            if stat.S_ISREG(st.st_mode):
                same = (stat.S_ISREG(cst.st_mode) and cst.st_size == st.st_size
                        and _same_time(st.st_mtime_ns, cst.st_mtime_ns))
            elif stat.S_ISLNK(st.st_mode):
                same = (stat.S_ISLNK(cst.st_mode)
                        and os.readlink(sname, dir_fd=spfd) == os.readlink(dname, dir_fd=dpfd))
            else:
                self.stats.keep(rel, "special files are not copied")
                return False
        except OSError:
            same = False
        if not same:
            self.stats.keep(rel, "it changed after it was copied")
        return same

    def _tree(self, spfd: int, sname: str, dpfd: int, dname: str, rel: str) -> None:
        # One frame for each open folder: its fd, the fd of its copy, the names still to look
        # at, where it is (parent fd, name, path) and whether something in it was kept.
        stack: list[list] = []

        def enter(sp: int, sn: str, dp: int, dn: str, r: str) -> bool:
            dfd = -1
            if dp >= 0:
                with contextlib.suppress(OSError):
                    dfd = os.open(dn, _LIST, dir_fd=dp)
            if dfd < 0:
                self.stats.keep(r, "it is not in the copy")
                return False
            try:
                sfd = os.open(sn, _LIST, dir_fd=sp)
                try:
                    names = os.listdir(sfd)
                except BaseException:
                    os.close(sfd)
                    raise
            except OSError as exc:
                os.close(dfd)
                self.stats.keep(r, f"cannot be read: {exc.strerror or exc}")
                return False
            stack.append([sfd, dfd, names, sp, sn, r, False])
            return True

        try:
            enter(spfd, sname, dpfd, dname, rel)
            while stack:
                frame = stack[-1]
                sfd, dfd, names, sp, sn, r, kept = frame
                if names:
                    self.check()
                    name = names.pop()
                    crel = f"{r}/{name}"
                    if is_temp_name(name):
                        self.stats.keep(crel, "it is still being written")
                        frame[6] = True
                        continue
                    try:
                        cst = os.stat(name, dir_fd=sfd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISDIR(cst.st_mode):
                        # A folder the copy left out (another filesystem mounted there, or not
                        # readable) is not in the copy, and stays.
                        if not enter(sfd, name, dfd, name, crel):
                            frame[6] = True
                    elif not (self._copied(sfd, name, cst, dfd, name, crel)
                              and self._delete(os.unlink, sfd, name, crel)):
                        frame[6] = True
                    continue
                os.close(sfd)
                os.close(dfd)
                stack.pop()
                if not kept:
                    kept = not self._delete(os.rmdir, sp, sn, r)
                if kept and stack:
                    stack[-1][6] = True
        finally:
            for sfd, dfd, *_ in stack:
                os.close(sfd)
                os.close(dfd)


class PendingWrite:
    """A file being written to a hidden temporary name; ``commit`` puts it in place."""

    def __init__(self, parent_fd: int, name: str, rel: str, tmp: str, fd: int, overwrite: bool):
        self._pfd = parent_fd
        self._name = name
        self.path = rel
        self._tmp = tmp
        self._fh = os.fdopen(fd, "wb", buffering=_BUFFER)
        self._overwrite = overwrite
        self._done = False
        self.size = 0

    def write(self, data: bytes) -> None:
        self._fh.write(data)
        self.size += len(data)

    def commit(self) -> EntryInfo:
        try:
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._fh.close()
            if self._overwrite:
                os.replace(self._tmp, self._name, src_dir_fd=self._pfd, dst_dir_fd=self._pfd)
            else:
                _rename_noreplace(self._pfd, self._tmp, self._pfd, self._name)
            st = os.stat(self._name, dir_fd=self._pfd, follow_symlinks=False)
        except OSError as exc:
            self.abort()
            raise _translate(exc, self.path) from exc
        self._done = True
        os.close(self._pfd)
        return entry_info(self.path, self._name, st)

    def abort(self) -> None:
        if self._done:
            return
        self._done = True
        with contextlib.suppress(OSError):
            self._fh.close()
        with contextlib.suppress(OSError):
            os.unlink(self._tmp, dir_fd=self._pfd)
        os.close(self._pfd)
