# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""The audit log: who did what, to what, when, and whether it worked."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from .models import AuditEvent
from .types import utcnow


def record(session: Session, action: str, *, user_id: int | None = None, username: str = "",
           outcome: str = "success", target_type: str = "", target_id: Any = "",
           ip: str = "", request_id: str = "", details: dict | None = None) -> AuditEvent:
    """Add an audit event to the session; it is saved with the caller's commit."""
    event = AuditEvent(
        created_at=utcnow(),
        action=action,
        user_id=user_id,
        username=username[:64],
        outcome=outcome,
        target_type=target_type,
        target_id=str(target_id)[:255],
        ip=ip[:64],
        request_id=request_id[:64],
        details=details or {},
    )
    session.add(event)
    return event
