# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Reading the audit log. Administrators only."""

from __future__ import annotations


from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...models import AuditEvent
from ..deps import Principal, db_session, require_admin

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("")
def list_audit(
    action: str | None = None,
    username: str | None = None,
    before_id: int | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    p: Principal = Depends(require_admin),
    s: Session = Depends(db_session),
):
    query = select(AuditEvent)
    if action:
        query = query.where(AuditEvent.action == action)
    if username:
        query = query.where(AuditEvent.username == username.lower())
    if before_id is not None:
        query = query.where(AuditEvent.id < before_id)
    rows = list(s.scalars(query.order_by(AuditEvent.id.desc()).limit(limit + 1)))
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": [
            {
                "id": e.id, "created_at": e.created_at, "user_id": e.user_id, "username": e.username,
                "action": e.action, "outcome": e.outcome, "target_type": e.target_type,
                "target_id": e.target_id, "ip": e.ip, "request_id": e.request_id, "details": e.details,
            }
            for e in rows
        ],
        "next_before_id": rows[-1].id if more else None,
    }
