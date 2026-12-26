# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Request dependencies: database session, who is calling, and what they may do."""

from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass
from datetime import timedelta
from collections.abc import Iterator

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers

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
        request.state.db_session = session  # for ReleaseSession
        yield session


class ReleaseSession:
    """Closes the request's database session when its answer begins to go out.

    FastAPI leaves ``db_session`` only after the last byte of the answer has been sent, and a
    download takes as long as its client likes: every download in progress kept a connection
    of the pool, and once they were all out every other request waited and then failed. What
    answers a request has done its work on the database by the time it returns; should the
    body it sends need the session again, the session takes a connection for that while.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})  # what request.state keeps its values in

        async def sending(message) -> None:
            if message["type"] == "http.response.start":
                session = state.pop("db_session", None)
                if session is not None:
                    if session.in_transaction():  # a connection to give back: not on this thread
                        await run_in_threadpool(session.close)
                    else:
                        session.close()
            await send(message)

        await self.app(scope, receive, sending)


MAX_BODY = 16 * 1024 * 1024  # bytes of a request body that is read whole into memory


class LimitBody:
    """Refuses a request body larger than MAX_BODY where FastAPI reads it for the endpoint.

    Such a body is read whole into memory and then made into objects that take many times
    as much, before anyone has looked at who sent it: without a limit one request, signed in
    or not, could take all the memory there is. Nothing DirHive is sent this way comes near
    the limit: the longest are a file saved from the editor and a list of ten thousand paths.

    An endpoint that declares no body is left alone: an upload reads its own a piece at a
    time and keeps to its own limit, and what an answer in progress hears from its client
    is nobody's to count.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        size = -1  # nothing asked for yet

        async def limited():
            nonlocal size
            # Which endpoint it is for is known by the time the body is asked for.
            if getattr(scope.get("route"), "body_field", None) is None:
                return await receive()
            # FastAPI's own exception, which it lets through where it reads a body: anything
            # else is a 400 to it.
            too_large = HTTPException(413, f"the request body is larger than {MAX_BODY // 2**20} MiB")
            if size < 0:
                size = 0
                declared = Headers(scope=scope).get("content-length", "")
                if declared.isdigit() and int(declared) > MAX_BODY:
                    raise too_large  # without reading any of it
            message = await receive()
            if message["type"] == "http.request":
                size += len(message.get("body", b""))
                if size > MAX_BODY:
                    raise too_large
            return message

        await self.app(scope, limited, send)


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
