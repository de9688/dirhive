# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Signing in and out, the current user, password changes, two-step sign-in, signed-in
browsers and API tokens."""

from __future__ import annotations

from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from ... import totp
from ... import audit as audit_log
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
    two_factor_required,
)
from ..errors import ApiError
from ..out import user_out

router = APIRouter(prefix="/api/auth", tags=["auth"])


# Wrong codes for one user name, from all addresses together, before code checks pause.
# Together with the password limits this keeps guessing six digits out of reach.
TWO_FACTOR_MAX_FAILURES = 5


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)
    code: str | None = Field(default=None, max_length=32)  # authenticator or recovery code


class SecondStepIn(BaseModel):
    password: str = Field(min_length=1, max_length=1024)
    code: str = Field(min_length=1, max_length=32)


class TwoFactorEnableIn(SecondStepIn):
    secret: str = Field(min_length=32, max_length=64)


class PasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)
    new_password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=1024)


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    expires_days: int | None = Field(default=None, ge=1, le=3650)
    # api: the REST API (and WebDAV); dav: WebDAV only; dav_read: WebDAV, reading only.
    scope: Literal["api", "dav", "dav_read"] = "api"


def _token_out(token: ApiToken) -> dict:
    return {
        "id": token.id,
        "name": token.name,
        "prefix": token.prefix,
        "created_at": token.created_at,
        "last_used_at": token.last_used_at,
        "expires_at": token.expires_at,
        "scope": token.scope,
    }


def _second_step(s: Session, user: User, code: str) -> str | None:
    """Check a code from the authenticator app, or a recovery code (used up by this).
    Returns which one it was, or None."""
    if totp.looks_like_recovery_code(code):
        s.refresh(user, with_for_update=True)  # two requests cannot both use one code
        digest = totp.recovery_hash(code)
        codes = list(user.recovery_codes or [])
        if digest not in codes:
            return None
        codes.remove(digest)
        user.recovery_codes = codes
        return "recovery"
    if not user.totp_secret:
        return None
    step = totp.matching_step(user.totp_secret, code, after=user.totp_last_step)
    if step is None:
        return None
    # Record the step only if no other request took it first: a code works once.
    taken = s.execute(
        update(User)
        .where(User.id == user.id, or_(User.totp_last_step.is_(None), User.totp_last_step < step))
        .values(totp_last_step=step)
        .execution_options(synchronize_session=False)
    ).rowcount
    return "code" if taken else None


# What asks someone who is signed in for their password again (and for a code).
_ASKED_AGAIN = ("auth.password", "auth.2fa_enable", "auth.2fa_disable", "auth.2fa_recovery_codes")


def _asked_again(request: Request, s: Session, user: User, action: str, password: str,
                 wrong: str = "the password is wrong") -> AuditEvent:
    """Check the password someone who is signed in gives to confirm ``action``. Returns the
    attempt, written down as a failure: the caller makes it a success when all was right.

    Whoever sits at a browser its user left open, or holds its cookie, would otherwise have
    as many tries at the password as they liked, which the sign-in page gives nobody. Wrong
    answers are counted for the user, over everything that asks and apart from sign-ins:
    only someone signed in as the user can make them, and they keep nobody from signing in.
    The attempt is written down before it is looked at, so that those made at once all count.
    """
    settings = request.app.state.settings
    attempt = audit(request, s, action, user, outcome="failure", details={"reason": "password"})
    s.commit()
    since = utcnow() - timedelta(minutes=settings.login_window_minutes)
    if s.scalar(_wrong_answers(user, since)) > settings.login_max_failures:
        audit_log.blocked(s, attempt, since)
        raise ApiError(429, "too_many_attempts", "too many wrong passwords or codes; try again later")
    if not verify_password(password, user.password_hash):
        raise ApiError(400, "invalid_credentials", wrong)
    return attempt


def _wrong_answers(user: User, since):
    return select(func.count()).select_from(AuditEvent).where(
        AuditEvent.action.in_(_ASKED_AGAIN), AuditEvent.username == user.username, AuditEvent.user_id == user.id,
        AuditEvent.outcome == "failure", AuditEvent.created_at >= since)


def _confirmed(attempt: AuditEvent) -> None:
    attempt.outcome, attempt.target_type, attempt.details = "success", "", {}


def _session_only(p: Principal, what: str = "two-step sign-in can only be changed") -> None:
    """What decides who can sign in as the user is not for an API token: one that leaked
    from a script would otherwise be the whole account, and for good."""
    if p.via != "session":
        raise ApiError(403, "forbidden", f"{what} from a signed-in browser")


def _two_factor_out(settings, user: User) -> dict:
    return {
        "enabled": user.totp_enabled_at is not None,
        "enabled_at": user.totp_enabled_at,
        "recovery_codes_left": len(user.recovery_codes or []) if user.totp_enabled_at else 0,
        "required": two_factor_required(settings, user),
    }


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response, s: Session = Depends(db_session)):
    settings = request.app.state.settings
    username = body.username.strip().lower()
    ip = client_ip(request)
    # The attempt is written down first, as a failure, so that attempts made at the same
    # time all count; it becomes a success below. Limits: a user name from one address, an
    # address in all, and a user name from all addresses together (so that one address
    # cannot lock anyone out, and many cannot guess one password forever). An address is
    # what audit.source_of makes of it: the addresses of one IPv6 network count as one.
    attempt = audit(request, s, "auth.login", username=username, outcome="failure")
    source = attempt.source
    s.commit()
    since = utcnow() - timedelta(minutes=settings.login_window_minutes)
    failed = select(func.count()).select_from(AuditEvent).where(
        AuditEvent.action == "auth.login", AuditEvent.outcome == "failure",
        AuditEvent.created_at >= since,
    )
    limit = settings.login_max_failures
    if (s.scalar(failed.where(AuditEvent.username == username, AuditEvent.source == source)) > limit
            or s.scalar(failed.where(AuditEvent.source == source)) > limit * 5
            or s.scalar(failed.where(AuditEvent.username == username)) > limit * 10):
        audit_log.blocked(s, attempt, since)  # not counted, and not one row for each of them
        raise ApiError(429, "too_many_attempts", "too many failed sign-ins; try again later")

    user = s.scalar(select(User).where(User.username == username))
    ok = verify_password(body.password, user.password_hash if user is not None else None)
    if not ok or user is None or not user.is_active:
        raise ApiError(401, "invalid_credentials", "wrong username or password")
    second_step = None
    if user.totp_enabled_at is not None:
        if not body.code:
            # The password was right; this is not a failure. The client asks for the code
            # and sends all three again.
            attempt.outcome = "second_step"
            s.commit()
            raise ApiError(401, "two_factor_required", "enter the code from your authenticator app")
        attempt.target_type = "two_factor"
        s.commit()
        if s.scalar(failed.where(AuditEvent.username == username,
                                 AuditEvent.target_type == "two_factor")) > TWO_FACTOR_MAX_FAILURES:
            attempt.outcome = "blocked"
            s.commit()
            raise ApiError(429, "too_many_attempts", "too many wrong codes; try again later")
        second_step = _second_step(s, user, body.code)
        if second_step is None:
            s.rollback()
            raise ApiError(401, "invalid_code", "the code is wrong, or it was used already")

    now = utcnow()
    raw, csrf = new_token(), new_token()
    s.execute(delete(AuthSession).where(AuthSession.user_id == user.id, AuthSession.expires_at <= now))
    s.add(AuthSession(
        token_hash=token_digest(raw), user_id=user.id, csrf_token=csrf, created_at=now,
        expires_at=now + timedelta(hours=settings.session_hours), ip=ip,
        user_agent=request.headers.get("user-agent", "")[:255], last_seen_at=now, last_ip=ip,
    ))
    attempt.outcome, attempt.user_id = "success", user.id
    if second_step:
        attempt.details = {"second_step": second_step}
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
def me(request: Request, p: Principal = Depends(principal), s: Session = Depends(db_session)):
    grants = s.execute(
        select(Grant.location_id, Grant.level).where(Grant.user_id == p.user.id).order_by(Grant.location_id)
    ).all()
    return {
        "user": user_out(p.user),
        "via": p.via,
        "csrf_token": p.session.csrf_token if p.session is not None else None,
        "grants": [{"location_id": g.location_id, "level": g.level} for g in grants],
        "two_factor": _two_factor_out(request.app.state.settings, p.user),
    }


@router.post("/password", status_code=204)
def change_password(body: PasswordIn, request: Request, p: Principal = Depends(principal),
                    s: Session = Depends(db_session)):
    _session_only(p, "the password can only be changed")
    attempt = _asked_again(request, s, p.user, "auth.password", body.current_password,
                           "the current password is wrong")
    p.user.password_hash = hash_password(body.new_password)
    p.user.password_changed_at = utcnow()
    s.execute(delete(AuthSession).where(AuthSession.user_id == p.user.id, AuthSession.id != p.session.id))
    _confirmed(attempt)
    s.commit()


# -- two-step sign-in -----------------------------------------------------------------
#
# GET  /2fa                   whether it is on, and recovery codes left
# POST /2fa/setup             a new secret and its QR code (nothing is saved yet)
# POST /2fa/enable            {secret, code, password} -> the recovery codes, shown once
# POST /2fa/disable           {password, code}
# POST /2fa/recovery-codes    {password, code} -> new recovery codes; the old ones stop working


@router.get("/2fa")
def two_factor_status(request: Request, p: Principal = Depends(principal)):
    return _two_factor_out(request.app.state.settings, p.user)


@router.post("/2fa/setup")
def two_factor_setup(p: Principal = Depends(principal)):
    _session_only(p)
    if p.user.totp_enabled_at is not None:
        raise ApiError(409, "already_enabled", "two-step sign-in is already on; turn it off first")
    secret = totp.new_secret()
    uri = totp.otpauth_uri(secret, p.user.username)
    return {"secret": secret, "uri": uri, "qr": totp.qr_rows(uri)}


@router.post("/2fa/enable")
def two_factor_enable(body: TwoFactorEnableIn, request: Request, p: Principal = Depends(principal),
                      s: Session = Depends(db_session)):
    _session_only(p)
    user = p.user
    if user.totp_enabled_at is not None:
        raise ApiError(409, "already_enabled", "two-step sign-in is already on")
    attempt = _asked_again(request, s, user, "auth.2fa_enable", body.password)
    secret = body.secret.strip().replace(" ", "").upper()
    step = totp.matching_step(secret, body.code, after=None) if totp.valid_secret(secret) else None
    if step is None:
        # The secret is the one this browser was just given: a code that does not match it
        # is a clock that is off or a slip of the finger, not a guess at anything.
        s.delete(attempt)
        s.commit()
        if not totp.valid_secret(secret):
            raise ApiError(400, "invalid_secret", "the secret is not valid; start again")
        raise ApiError(400, "invalid_code", "the code does not match; check the time on your phone")
    codes = totp.new_recovery_codes()
    user.totp_secret, user.totp_enabled_at, user.totp_last_step = secret, utcnow(), step
    user.recovery_codes = [totp.recovery_hash(c) for c in codes]
    # Whoever else is signed in did so without the second step.
    s.execute(delete(AuthSession).where(AuthSession.user_id == user.id, AuthSession.id != p.session.id))
    _confirmed(attempt)
    s.commit()
    return {**_two_factor_out(request.app.state.settings, user), "recovery_codes": codes}


def _confirm(request: Request, s: Session, p: Principal, body: SecondStepIn, action: str) -> AuditEvent:
    """The password and a code, for turning two-step sign-in off or its recovery codes into
    new ones. Wrong codes are counted like the sign-in page counts them: a code has six
    digits, and whoever knows the password would otherwise try them all here."""
    _session_only(p)
    if p.user.totp_enabled_at is None:
        raise ApiError(409, "not_enabled", "two-step sign-in is off")
    attempt = _asked_again(request, s, p.user, action, body.password)
    attempt.target_type, attempt.details = "two_factor", {"reason": "code"}
    s.commit()
    since = utcnow() - timedelta(minutes=request.app.state.settings.login_window_minutes)
    if s.scalar(_wrong_answers(p.user, since).where(AuditEvent.target_type == "two_factor")) > TWO_FACTOR_MAX_FAILURES:
        audit_log.blocked(s, attempt, since)
        raise ApiError(429, "too_many_attempts", "too many wrong codes; try again later")
    if _second_step(s, p.user, body.code) is None:
        s.rollback()
        raise ApiError(400, "invalid_code", "the code is wrong, or it was used already")
    return attempt


@router.post("/2fa/disable")
def two_factor_disable(body: SecondStepIn, request: Request, p: Principal = Depends(principal),
                       s: Session = Depends(db_session)):
    settings = request.app.state.settings
    if p.user.totp_enabled_at is not None and two_factor_required(settings, p.user):
        raise ApiError(409, "two_factor_required", "this server requires two-step sign-in for your account")
    attempt = _confirm(request, s, p, body, "auth.2fa_disable")
    user = p.user
    user.totp_secret = user.totp_enabled_at = user.totp_last_step = user.recovery_codes = None
    _confirmed(attempt)
    s.commit()
    return _two_factor_out(settings, user)


@router.post("/2fa/recovery-codes")
def new_recovery_codes(body: SecondStepIn, request: Request, p: Principal = Depends(principal),
                       s: Session = Depends(db_session)):
    attempt = _confirm(request, s, p, body, "auth.2fa_recovery_codes")
    codes = totp.new_recovery_codes()
    p.user.recovery_codes = [totp.recovery_hash(c) for c in codes]
    _confirmed(attempt)
    s.commit()
    return {**_two_factor_out(request.app.state.settings, p.user), "recovery_codes": codes}


# -- signed-in browsers ----------------------------------------------------------------


def _session_out(row: AuthSession, current: AuthSession | None) -> dict:
    return {
        "id": row.id,
        "created_at": row.created_at,
        "last_seen_at": row.last_seen_at or row.created_at,
        "expires_at": row.expires_at,
        "ip": row.ip,
        "last_ip": row.last_ip or row.ip,
        "user_agent": row.user_agent,
        "current": current is not None and row.id == current.id,
    }


@router.get("/sessions")
def list_sessions(p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """The browsers signed in to this account, most recently used first."""
    _session_only(p, "signed-in browsers can only be seen")
    rows = s.scalars(
        select(AuthSession)
        .where(AuthSession.user_id == p.user.id, AuthSession.expires_at > utcnow())
        .order_by(func.coalesce(AuthSession.last_seen_at, AuthSession.created_at).desc(), AuthSession.id.desc())
    ).all()
    return {"items": [_session_out(r, p.session) for r in rows]}


@router.delete("/sessions/{session_id}", status_code=204)
def end_session(session_id: int, request: Request, response: Response, p: Principal = Depends(principal),
                s: Session = Depends(db_session)):
    _session_only(p, "signed-in browsers can only be signed out")
    row = s.get(AuthSession, session_id)
    if row is None or row.user_id != p.user.id:
        raise ApiError(404, "not_found", "this browser is not signed in")
    current = row.id == p.session.id
    audit(request, s, "auth.session_end", p.user, target_type="session", target_id=row.id,
          details={"user_agent": row.user_agent, "ip": row.last_ip or row.ip})
    s.delete(row)
    s.commit()
    if current:
        response.delete_cookie(SESSION_COOKIE, path="/", secure=request.app.state.settings.cookie_secure,
                               httponly=True, samesite="lax")


@router.post("/sessions/end-others")
def end_other_sessions(request: Request, p: Principal = Depends(principal), s: Session = Depends(db_session)):
    _session_only(p, "signed-in browsers can only be signed out")
    ended = s.execute(delete(AuthSession).where(AuthSession.user_id == p.user.id,
                                                AuthSession.id != p.session.id)).rowcount
    audit(request, s, "auth.session_end", p.user, details={"others": ended})
    s.commit()
    return {"ended": ended}


@router.get("/tokens")
def list_tokens(p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """The account's tokens and WebDAV passwords. Asked with a token: that token alone."""
    query = select(ApiToken).where(ApiToken.user_id == p.user.id, ApiToken.revoked_at.is_(None))
    if p.token is not None:
        query = query.where(ApiToken.id == p.token.id)
    tokens = s.scalars(query.order_by(ApiToken.id)).all()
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
        created_at=now, scope=body.scope,
        expires_at=now + timedelta(days=body.expires_days) if body.expires_days else None,
    )
    s.add(token)
    s.flush()
    audit(request, s, "token.create", p.user, target_type="token", target_id=token.id,
          details={"name": body.name, "scope": body.scope})
    s.commit()
    # The only time the token itself is shown.
    return {**_token_out(token), "token": raw}


@router.delete("/tokens/{token_id}", status_code=204)
def revoke_token(token_id: int, request: Request, p: Principal = Depends(principal),
                 s: Session = Depends(db_session)):
    token = s.get(ApiToken, token_id)
    if (token is None or token.user_id != p.user.id or token.revoked_at is not None
            or (p.token is not None and token.id != p.token.id)):  # a token knows of itself only
        raise ApiError(404, "not_found", "token not found")
    token.revoked_at = utcnow()
    audit(request, s, "token.revoke", p.user, target_type="token", target_id=token.id)
    s.commit()
