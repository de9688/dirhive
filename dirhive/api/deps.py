# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Request dependencies: database session, who is calling, and what they may do."""

from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass
from datetime import timedelta
from collections.abc import Iterator

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import audit as audit_log
from ..models import ApiToken, AuditEvent, AuthSession, Grant, Location, User
from ..security import token_digest
from ..types import utcnow
from .errors import ApiError

log = logging.getLogger("dirhive.api")
_proxy_warned = False

SESSION_COOKIE = "dirhive_session"
CSRF_HEADER = "x-csrf-token"
TOKEN_PREFIX = "dh_"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
RANK = {"read": 1, "write": 2, "manage": 3}
RANK_NAME = {1: "read", 2: "write", 3: "manage"}
# What a browser may still reach while its user has to turn on two-step sign-in first.
_SETUP_PATHS = ("/api/auth/me", "/api/auth/logout", "/api/auth/password", "/api/features", "/api/plugins")
_SETUP_PREFIXES = ("/api/auth/2fa", "/api/auth/sessions")
_SEEN_EVERY = timedelta(minutes=5)


def db_session(request: Request) -> Iterator[Session]:
    with request.app.state.db.sessions() as session:
        yield session


@dataclass
class Principal:
    user: User
    via: str  # "session" or "token"
    session: AuthSession | None = None
    token: ApiToken | None = None


def client_ip(request: Request) -> str:
    global _proxy_warned
    forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
    if request.app.state.settings.trust_proxy_headers:
        if forwarded:
            # The last address is the one the proxy saw; anything before it the client sent.
            return forwarded.rsplit(",", 1)[-1].strip()[:64]
    elif forwarded and not _proxy_warned:
        _proxy_warned = True
        log.warning("requests come with an X-Forwarded-For header, but DIRHIVE_TRUST_PROXY_HEADERS is off: "
                    "every client counts as the proxy's address in sign-in limits and the audit log")
    return (request.client.host if request.client else "")[:64]


def two_factor_required(settings, user: User) -> bool:
    """Whether this server requires two-step sign-in for the user (DIRHIVE_TWO_FACTOR)."""
    return settings.two_factor == "all" or (settings.two_factor == "admins" and user.is_admin)


def principal(request: Request, s: Session = Depends(db_session)) -> Principal:
    now = utcnow()
    authorization = request.headers.get("authorization", "")
    if authorization[:7].lower() == "bearer ":
        raw = authorization[7:].strip()
        row = s.execute(
            select(ApiToken, User)
            .join(User, ApiToken.user_id == User.id)
            .where(ApiToken.token_hash == token_digest(raw))
        ).first()
        if row is None:
            raise ApiError(401, "invalid_token", "the API token is not valid")
        token, user = row
        if (token.revoked_at is not None or not user.is_active
                or (token.expires_at is not None and token.expires_at <= now)):
            raise ApiError(401, "invalid_token", "the API token is not valid")
        if token.scope != "api":
            raise ApiError(401, "invalid_token", "this is a WebDAV password; it does not open the API")
        if token.last_used_at is None or now - token.last_used_at > timedelta(minutes=5):
            token.last_used_at = now
            s.commit()
        return Principal(user, "token", token=token)

    raw = request.cookies.get(SESSION_COOKIE)
    if raw:
        row = s.execute(
            select(AuthSession, User)
            .join(User, AuthSession.user_id == User.id)
            .where(AuthSession.token_hash == token_digest(raw))
        ).first()
        if row is not None and row[0].expires_at > now and row[1].is_active:
            session_row, user = row
            if request.method not in SAFE_METHODS:
                sent = request.headers.get(CSRF_HEADER, "")
                if not hmac.compare_digest(sent.encode(), session_row.csrf_token.encode()):
                    raise ApiError(403, "csrf_failed", "missing or wrong X-CSRF-Token header")
            if (user.totp_enabled_at is None and two_factor_required(request.app.state.settings, user)
                    and request.url.path not in _SETUP_PATHS
                    and not request.url.path.startswith(_SETUP_PREFIXES)):
                raise ApiError(403, "two_factor_setup_required",
                               "turn on two-step sign-in first: this server requires it for your account")
            if session_row.last_seen_at is None or now - session_row.last_seen_at > _SEEN_EVERY:
                session_row.last_seen_at, session_row.last_ip = now, client_ip(request)
                s.commit()
            return Principal(user, "session", session=session_row)
    raise ApiError(401, "not_authenticated", "sign in first")


def require_admin(p: Principal = Depends(principal)) -> Principal:
    if not p.user.is_admin:
        raise ApiError(403, "forbidden", "only administrators can do this")
    return p


def has_permission(user: User, permission: str) -> bool:
    """Plugin permissions; administrators have them all."""
    return user.is_admin or any(p.permission == permission for p in user.permissions)


def require_permission(permission: str):
    """A dependency for plugin routes: ``Depends(require_permission("example.reports"))``."""

    def check(p: Principal = Depends(principal)) -> Principal:
        if not has_permission(p.user, permission):
            raise ApiError(403, "forbidden", f"this needs the permission {permission}")
        return p

    return check


def access_rank(s: Session, user: User, location_id: int) -> int:
    if user.is_admin:
        return RANK["manage"]
    level = s.scalar(
        select(Grant.level).where(Grant.user_id == user.id, Grant.location_id == location_id)
    )
    return RANK.get(level or "", 0)


def load_location(s: Session, p: Principal, location_id: int, need: str) -> tuple[Location, int]:
    """Return the location and the caller's rank in it, or fail.

    Locations the caller cannot see at all answer 404, so their existence is not revealed.
    """
    location = s.get(Location, location_id)
    rank = access_rank(s, p.user, location_id) if location is not None else 0
    if location is None or rank == 0 or (not location.enabled and not p.user.is_admin):
        raise ApiError(404, "not_found", "location not found")
    if rank < RANK[need]:
        raise ApiError(403, "forbidden", f"this needs {need} access to the location")
    return location, rank


def audit(request: Request, s: Session, action: str, user: User | None = None, **kw) -> AuditEvent:
    username = kw.pop("username", user.username if user is not None else "")
    return audit_log.record(
        s, action,
        user_id=user.id if user is not None else None,
        username=username,
        ip=client_ip(request),
        request_id=getattr(request.state, "request_id", ""),
        **kw,
    )
