# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Signing in and out, the current user, password changes and API tokens."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ...models import ApiToken, AuditEvent, AuthSession, Grant, User
from ...security import MIN_PASSWORD_LENGTH, hash_password, new_token, token_digest, verify_password
from ...types import utcnow
from ..deps import (
    SESSION_COOKIE,
    TOKEN_PREFIX,
    Principal,
    audit,
    client_ip,
    db_session,
    principal,
)
from ..errors import ApiError
from ..out import user_out

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)


class PasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)
    new_password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=1024)


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    expires_days: int | None = Field(default=None, ge=1, le=3650)


def _token_out(token: ApiToken) -> dict:
    return {
        "id": token.id,
        "name": token.name,
        "prefix": token.prefix,
        "created_at": token.created_at,
        "last_used_at": token.last_used_at,
        "expires_at": token.expires_at,
    }


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response, s: Session = Depends(db_session)):
    settings = request.app.state.settings
    username = body.username.strip().lower()
    ip = client_ip(request)
    # The attempt is written down first, as a failure, so that attempts made at the same
    # time all count; it becomes a success below. Limits: a user name from one address, an
    # address in all, and a user name from all addresses together (so that one address
    # cannot lock anyone out, and many cannot guess one password forever).
    attempt = audit(request, s, "auth.login", username=username, outcome="failure")
    s.commit()
    since = utcnow() - timedelta(minutes=settings.login_window_minutes)
    failed = select(func.count()).select_from(AuditEvent).where(
        AuditEvent.action == "auth.login", AuditEvent.outcome == "failure",
        AuditEvent.created_at >= since,
    )
    limit = settings.login_max_failures
    if (s.scalar(failed.where(AuditEvent.username == username, AuditEvent.ip == ip)) > limit
            or s.scalar(failed.where(AuditEvent.ip == ip)) > limit * 5
            or s.scalar(failed.where(AuditEvent.username == username)) > limit * 10):
        attempt.outcome = "blocked"  # kept in the log, but not counted
        s.commit()
        raise ApiError(429, "too_many_attempts", "too many failed sign-ins; try again later")

    user = s.scalar(select(User).where(User.username == username))
    ok = verify_password(body.password, user.password_hash if user is not None else None)
    if not ok or user is None or not user.is_active:
        raise ApiError(401, "invalid_credentials", "wrong username or password")

    now = utcnow()
    raw, csrf = new_token(), new_token()
    s.execute(delete(AuthSession).where(AuthSession.user_id == user.id, AuthSession.expires_at <= now))
    s.add(AuthSession(
        token_hash=token_digest(raw), user_id=user.id, csrf_token=csrf, created_at=now,
        expires_at=now + timedelta(hours=settings.session_hours), ip=ip,
        user_agent=request.headers.get("user-agent", "")[:255],
    ))
    attempt.outcome, attempt.user_id = "success", user.id
    s.commit()
    response.set_cookie(
        SESSION_COOKIE, raw, max_age=settings.session_hours * 3600, httponly=True,
        secure=settings.cookie_secure, samesite="lax", path="/",
    )
    return {"user": user_out(user), "csrf_token": csrf}


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response, p: Principal = Depends(principal),
           s: Session = Depends(db_session)):
    if p.session is not None:
        s.delete(p.session)
        audit(request, s, "auth.logout", p.user)
        s.commit()
    response.delete_cookie(SESSION_COOKIE, path="/", secure=request.app.state.settings.cookie_secure,
                           httponly=True, samesite="lax")


@router.get("/me")
def me(p: Principal = Depends(principal), s: Session = Depends(db_session)):
    grants = s.execute(
        select(Grant.location_id, Grant.level).where(Grant.user_id == p.user.id).order_by(Grant.location_id)
    ).all()
    return {
        "user": user_out(p.user),
        "via": p.via,
        "csrf_token": p.session.csrf_token if p.session is not None else None,
        "grants": [{"location_id": g.location_id, "level": g.level} for g in grants],
    }


@router.post("/password", status_code=204)
def change_password(body: PasswordIn, request: Request, p: Principal = Depends(principal),
                    s: Session = Depends(db_session)):
    if not verify_password(body.current_password, p.user.password_hash):
        audit(request, s, "auth.password", p.user, outcome="failure")
        s.commit()
        raise ApiError(400, "invalid_credentials", "the current password is wrong")
    p.user.password_hash = hash_password(body.new_password)
    p.user.password_changed_at = utcnow()
    keep = p.session.id if p.session is not None else -1
    s.execute(delete(AuthSession).where(AuthSession.user_id == p.user.id, AuthSession.id != keep))
    audit(request, s, "auth.password", p.user)
    s.commit()


@router.get("/tokens")
def list_tokens(p: Principal = Depends(principal), s: Session = Depends(db_session)):
    tokens = s.scalars(
        select(ApiToken)
        .where(ApiToken.user_id == p.user.id, ApiToken.revoked_at.is_(None))
        .order_by(ApiToken.id)
    ).all()
    return {"items": [_token_out(t) for t in tokens]}


@router.post("/tokens", status_code=201)
def create_token(body: TokenIn, request: Request, p: Principal = Depends(principal),
                 s: Session = Depends(db_session)):
    if p.via != "session":
        raise ApiError(403, "forbidden", "API tokens can only be created from a signed-in session")
    raw = new_token(TOKEN_PREFIX)
    now = utcnow()
    token = ApiToken(
        user_id=p.user.id, name=body.name, prefix=raw[:10], token_hash=token_digest(raw),
        created_at=now,
        expires_at=now + timedelta(days=body.expires_days) if body.expires_days else None,
    )
    s.add(token)
    s.flush()
    audit(request, s, "token.create", p.user, target_type="token", target_id=token.id,
          details={"name": body.name})
    s.commit()
    # The only time the token itself is shown.
    return {**_token_out(token), "token": raw}


@router.delete("/tokens/{token_id}", status_code=204)
def revoke_token(token_id: int, request: Request, p: Principal = Depends(principal),
                 s: Session = Depends(db_session)):
    token = s.get(ApiToken, token_id)
    if token is None or token.user_id != p.user.id or token.revoked_at is not None:
        raise ApiError(404, "not_found", "token not found")
    token.revoked_at = utcnow()
    audit(request, s, "token.revoke", p.user, target_type="token", target_id=token.id)
    s.commit()
