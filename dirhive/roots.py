# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Checks for the folder of a new location, for the API and the command line."""

from __future__ import annotations

import os

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Location


class RootError(ValueError):
    pass


def _overlap(a: str, b: str) -> bool:
    a, b = a.rstrip(os.sep) + os.sep, b.rstrip(os.sep) + os.sep
    return a.startswith(b) or b.startswith(a)


def check_root(settings, session: Session, raw: str) -> str:
    """The real path of ``raw`` if it can be a location's folder, or RootError.

    Locations cannot be inside each other: the outer one would show the inner one's
    trash and temporary files, which only DirHive may touch.
    """
    root = raw.strip()
    if not os.path.isabs(root):
        raise RootError("the root must be an absolute path on the server")
    real = os.path.realpath(root)
    if not os.path.isdir(real):
        raise RootError("the root is not a folder on the server")
    if not os.access(real, os.R_OK | os.X_OK):
        raise RootError("the DirHive server account cannot read this folder")
    if _overlap(real, str(settings.data_dir.resolve())):
        raise RootError("a location cannot contain or be inside DirHive's data folder")
    for name, other in session.execute(select(Location.name, Location.root)):
        if _overlap(real, other):
            raise RootError(f"this folder overlaps the location {name} ({other}); "
                            "locations cannot be inside each other")
    return real
