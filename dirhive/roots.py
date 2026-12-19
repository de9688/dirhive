# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Checks for the folder of a location, for the API and the command line."""

from __future__ import annotations

import os
import stat

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Location

# Why a folder cannot be a location's folder, in the order they are checked.
REASONS = ("not_absolute", "not_allowed", "not_found", "not_readable", "data_dir", "overlap")


class RootError(ValueError):
    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.reason = reason


def _overlap(a: str, b: str) -> bool:
    a, b = a.rstrip(os.sep) + os.sep, b.rstrip(os.sep) + os.sep
    return a.startswith(b) or b.startswith(a)


def inside(path: str, root: str) -> bool:
    """``path`` is ``root`` or somewhere under it (both real paths)."""
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def allowed(settings, real: str) -> bool:
    roots = getattr(settings, "allowed_roots", ())
    return not roots or any(inside(real, str(r)) for r in roots)


def _user_name(uid: int) -> str | None:
    try:
        import pwd

        return pwd.getpwuid(uid).pw_name
    except (ImportError, KeyError):
        return None


def _account(uid: int, extra: str = "") -> str:
    name = _user_name(uid)
    ids = f"uid {uid}{extra}"
    return f"{name} ({ids})" if name else ids


def server_account() -> str:
    """Who DirHive runs as, for messages: 'dirhive (uid 1000, gid 1000)'."""
    return _account(os.getuid(), f", gid {os.getgid()}")


def readable(path: str) -> bool:
    return os.access(path, os.R_OK | os.X_OK)


def writable(path: str) -> bool:
    try:
        return os.access(path, os.W_OK | os.X_OK)
    except (OSError, ValueError):
        return False


def not_readable_message(real: str, st: os.stat_result | None) -> str:
    me = server_account()
    if st is None:
        return (f"DirHive runs as {me} and cannot reach {real}: a folder above it is not open "
                "to that account")
    return (f"{real} is owned by {_account(st.st_uid)}, mode {stat.S_IMODE(st.st_mode):04o}; "
            f"DirHive runs as {me} and cannot read it: give it read access, e.g. "
            f"chown -R {os.getuid()}:{os.getgid()} {real}")


def check_root(settings, session: Session, raw: str, *, exclude_id: int | None = None) -> str:
    """The real path of ``raw`` if it can be a location's folder, or RootError (with a reason).

    Locations cannot be inside each other: the outer one would show the inner one's
    trash and temporary files, which only DirHive may touch. ``exclude_id``: the location
    whose folder is being changed, which may overlap its old folder.
    """
    root = raw.strip()
    if not os.path.isabs(root):
        raise RootError("the root must be an absolute path on the server", "not_absolute")
    real = os.path.realpath(root)
    roots = getattr(settings, "allowed_roots", ())
    # Outside the allowed folders first, so nothing is said about whether such a path exists.
    if not allowed(settings, real):
        raise RootError("locations must be inside one of the allowed folders: "
                        + ", ".join(str(r) for r in roots) + " (DIRHIVE_ALLOWED_ROOTS)", "not_allowed")
    try:
        st: os.stat_result | None = os.stat(real)
    except PermissionError:
        st = None  # a folder above it is closed to us
    except (OSError, ValueError):
        raise RootError("the root is not a folder on the server", "not_found") from None
    if st is not None and not stat.S_ISDIR(st.st_mode):
        raise RootError("the root is not a folder on the server", "not_found")
    if st is None or not readable(real):
        raise RootError(not_readable_message(real, st), "not_readable")
    if _overlap(real, str(settings.data_dir.resolve())):
        raise RootError("a location cannot contain or be inside DirHive's data folder", "data_dir")
    query = select(Location.name, Location.root)
    if exclude_id is not None:
        query = query.where(Location.id != exclude_id)
    for name, other in session.execute(query):
        if _overlap(real, other):
            raise RootError(f"this folder overlaps the location {name} ({other}); "
                            "locations cannot be inside each other", "overlap")
    return real
