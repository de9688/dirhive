# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Secrets a job needs, such as an archive's password, kept out of the database.

A job's parameters are stored, shown in the jobs list and copied when it is retried, so a
password is not put there. The API writes it to a file of its own in the data folder
(which the API and the worker share), readable only by DirHive, and puts the file's random
name in the parameters ("secret"). The worker reads it when the job runs and the file is
removed when the job ends, whatever the outcome. Files left behind (a crash, a job that
was cancelled before it ran) are removed by the maintenance: once no job that is queued
or running names them, and after a day at the latest.
"""

from __future__ import annotations

import os
import re
import secrets
import time
from pathlib import Path

PARAM = "secret"
MAX_AGE_SECONDS = 24 * 3600
IDLE_SECONDS = 600  # a secret is written just before its job is: not yet named by one for a moment
_NAME = re.compile(r"^[A-Za-z0-9_-]{32,64}$")


def _folder(settings) -> Path:
    folder = Path(settings.data_dir) / "secrets"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    return folder


def put(settings, value: str) -> str:
    """Keep ``value`` for a job; the name to put in its parameters."""
    name = secrets.token_urlsafe(32)
    fd = os.open(_folder(settings) / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(value)
    return name


def get(settings, name: str | None) -> str | None:
    """The value kept under ``name``, or None when there is none (any more)."""
    if not name or not _NAME.match(name):
        return None
    try:
        fd = os.open(_folder(settings) / name, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, encoding="utf-8") as f:
        return f.read()


def drop(settings, name: str | None) -> None:
    if name and _NAME.match(name):
        try:
            os.unlink(_folder(settings) / name)
        except FileNotFoundError:
            pass


def sweep(settings, max_age: float = MAX_AGE_SECONDS, *, in_use: set[str] | None = None,
          idle: float = IDLE_SECONDS) -> int:
    """Remove secrets older than ``max_age`` seconds, and with ``in_use`` (the names that
    jobs still to run have) those older than ``idle`` seconds that are not among them; how
    many."""
    removed = 0
    now = time.time()
    folder = _folder(settings)
    for entry in os.scandir(folder):
        try:
            age = now - entry.stat(follow_symlinks=False).st_mtime
            if age > max_age or (in_use is not None and entry.name not in in_use and age > idle):
                os.unlink(entry.path)
                removed += 1
        except FileNotFoundError:
            continue
    return removed
