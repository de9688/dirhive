# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Storage backends. Only local folders for now; the interface is ready for S3, WebDAV, SFTP."""

from __future__ import annotations

from .base import StorageAdapter, StorageError
from .local import LocalStorage

__all__ = ["LocalStorage", "StorageAdapter", "StorageError", "adapter_for"]


def adapter_for(location) -> StorageAdapter:
    if location.kind == "local":
        return LocalStorage(location.root)
    raise StorageError(location.name, f"unsupported storage kind {location.kind!r}",
                       code="unsupported_storage")
