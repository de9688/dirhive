# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""In-process events for plugins.

Events are sent after the change is saved, in the process that made it (the API server
for file operations done in requests, the worker for jobs). A handler that fails is
logged and does not affect the operation or other handlers. Handlers run in the caller's
thread: keep them short, and queue a job for anything slow.

Events and their data:

- ``file.created``  location_id, path, kind, user_id      upload, new folder, restore, copy
                   (uploads through a share link add share_id; user_id is the link's owner)
- ``file.moved``    location_id, path, to, to_location_id, user_id
- ``file.removed``  location_id, path, user_id, trashed (bool)
- ``job.finished``  job_id, kind, state, location_id
"""

from __future__ import annotations

import logging
from typing import Any
from collections.abc import Callable

log = logging.getLogger("dirhive.events")

Handler = Callable[[str, dict[str, Any]], None]
_handlers: dict[str, list[Handler]] = {}

EVENTS = ("file.created", "file.moved", "file.removed", "job.finished")


def on(event: str, handler: Handler) -> None:
    """Call ``handler(event, data)`` for ``event``, or for every event with "*"."""
    if event != "*" and event not in EVENTS:
        raise ValueError(f"unknown event {event!r}; known: {', '.join(EVENTS)}")
    _handlers.setdefault(event, []).append(handler)


def off(handler: Handler) -> None:
    for handlers in _handlers.values():
        while handler in handlers:
            handlers.remove(handler)


def emit(event: str, **data: Any) -> None:
    for handler in [*_handlers.get(event, ()), *_handlers.get("*", ())]:
        try:
            handler(event, data)
        except Exception:
            log.exception("event handler %r failed for %s", handler, event)
