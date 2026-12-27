# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""The audit log: who did what, to what, when, and whether it worked."""

from __future__ import annotations

import ipaddress
import time
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from .models import AuditEvent
from .types import utcnow


def source_of(ip: str) -> str:
    """What the limits on attempts count an address by.

    An IPv4 address is counted by itself. An IPv6 address is counted by its /64 network:
    whoever has one address there has all 2^64 of them (it is what one line or one machine
    is given), and counted one by one they would be as many tries as anyone liked, each
    from an address never seen before. An IPv4 address written as IPv6 is the IPv4 address.
    """
    try:
        address = ipaddress.ip_address(ip.partition("%")[0])  # without the zone of a link-local one
    except ValueError:
        return ip[:64]
    if address.version == 6:
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network((int(address) >> 64 << 64, 64)))
    return str(address)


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
        source=source_of(ip),
        request_id=request_id[:64],
        details=details or {},
    )
    session.add(event)
    return event


def blocked(session: Session, attempt: AuditEvent, since: datetime) -> None:
    """``attempt``, written down as a failure, was refused because of those before it.

    The first that is refused from an address (for a share link: at that link) since
    ``since`` stays in the log as "blocked", so that it shows; the others are taken out
    again. Whoever keeps trying needs no account for it, and a row for every request would
    make the database as large as they like. An address is what ``source_of`` makes of it,
    so the addresses of one IPv6 network leave one row between them. Commits.
    """
    before = session.scalar(select(AuditEvent.id).where(
        AuditEvent.action == attempt.action, AuditEvent.source == attempt.source, AuditEvent.created_at >= since,
        AuditEvent.outcome == "blocked", AuditEvent.target_type == attempt.target_type,
        AuditEvent.target_id == attempt.target_id).limit(1))
    if before is None:
        attempt.outcome = "blocked"
    else:
        session.delete(attempt)
    session.commit()


_PURGE_ROWS = 5000


def purge(sessions: sessionmaker[Session], days: int, seconds: float = 20.0) -> int:
    """Deletes the events older than ``days`` (0 keeps them all), a part at a time and for
    about ``seconds``: the rest waits for the next round. Returns how many went."""
    if days <= 0:
        return 0
    cutoff, until, gone = utcnow() - timedelta(days=days), time.monotonic() + seconds, 0
    while time.monotonic() < until:
        with sessions() as s:
            ids = s.scalars(select(AuditEvent.id).where(AuditEvent.created_at < cutoff)
                            .order_by(AuditEvent.created_at).limit(_PURGE_ROWS)).all()
            if not ids:
                break
            s.execute(delete(AuditEvent).where(AuditEvent.id.in_(ids)).execution_options(synchronize_session=False))
            s.commit()
            gone += len(ids)
    return gone
