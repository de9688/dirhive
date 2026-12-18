# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""User accounts and per-location grants. Administrators only."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from ... import plugins
from ...models import ApiToken, AuthSession, Grant, Location, User, UserPermission
from ...security import MIN_PASSWORD_LENGTH, hash_password
from ...types import utcnow
from ..deps import Principal, audit, db_session, require_admin
from ..errors import ApiError
from ..out import user_out

router = APIRouter(prefix="/api/users", tags=["users"])

USERNAME_PATTERN = r"^[a-z0-9][a-z0-9_.-]{0,63}$"


class UserIn(BaseModel):
    username: str = Field(pattern=USERNAME_PATTERN)
    password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=1024)
    display_name: str = Field(default="", max_length=128)
    is_admin: bool = False


class UserPatch(BaseModel):
    display_name: str | None = Field(default=None, max_length=128)
    is_admin: bool | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=MIN_PASSWORD_LENGTH, max_length=1024)
    permissions: list[str] | None = Field(default=None, max_length=200)  # plugin permissions


class GrantIn(BaseModel):
    level: Literal["read", "write", "manage"] | None


def _grants(s: Session, user_id: int) -> list[dict]:
    rows = s.execute(
        select(Grant.location_id, Location.name, Grant.level)
        .join(Location, Grant.location_id == Location.id)
        .where(Grant.user_id == user_id)
        .order_by(Location.name)
    ).all()
    return [{"location_id": r.location_id, "location": r.name, "level": r.level} for r in rows]


def _load_user(s: Session, user_id: int) -> User:
    user = s.get(User, user_id)
    if user is None:
        raise ApiError(404, "not_found", "user not found")
    return user


@router.get("")
def list_users(p: Principal = Depends(require_admin), s: Session = Depends(db_session)):
    return {"items": [user_out(u) for u in s.scalars(select(User).order_by(User.username))]}


@router.post("", status_code=201)
def create_user(body: UserIn, request: Request, p: Principal = Depends(require_admin),
                s: Session = Depends(db_session)):
    if s.scalar(select(User.id).where(User.username == body.username)) is not None:
        raise ApiError(409, "username_taken", "this username is already taken")
    user = User(username=body.username, display_name=body.display_name, is_admin=body.is_admin,
                password_hash=hash_password(body.password))
    s.add(user)
    s.flush()
    audit(request, s, "user.create", p.user, target_type="user", target_id=user.id,
          details={"username": user.username, "is_admin": user.is_admin})
    s.commit()
    return user_out(user)


@router.get("/{user_id}")
def get_user(user_id: int, p: Principal = Depends(require_admin), s: Session = Depends(db_session)):
    user = _load_user(s, user_id)
    return {**user_out(user), "grants": _grants(s, user.id)}


@router.patch("/{user_id}")
def update_user(user_id: int, body: UserPatch, request: Request,
                p: Principal = Depends(require_admin), s: Session = Depends(db_session)):
    user = _load_user(s, user_id)
    if user.id == p.user.id and (body.is_admin is False or body.is_active is False):
        raise ApiError(409, "cannot_lock_out_self",
                       "you cannot remove your own administrator rights or turn off your own account")
    changed = []
    permission_change = None
    if body.display_name is not None:
        user.display_name = body.display_name
        changed.append("display_name")
    if body.is_admin is not None:
        user.is_admin = body.is_admin
        changed.append("is_admin")
    if body.is_active is not None:
        user.is_active = body.is_active
        changed.append("is_active")
    if body.password is not None:
        user.password_hash = hash_password(body.password)
        user.password_changed_at = utcnow()
        changed.append("password")
    if body.permissions is not None:
        known = plugins.permissions()
        wanted = set(body.permissions)
        unknown = sorted(wanted - set(known))
        if unknown:
            raise ApiError(400, "unknown_permission", f"no enabled plugin declares {', '.join(unknown)}")
        # Permissions of plugins that are not enabled now are kept as they are.
        have = {q.permission for q in user.permissions}
        for q in [q for q in user.permissions if q.permission in known and q.permission not in wanted]:
            user.permissions.remove(q)
        for name in sorted(wanted - have):
            user.permissions.append(UserPermission(permission=name))
        changed.append("permissions")
        permission_change = {"added": sorted(wanted - have),
                             "removed": sorted(have & set(known) - wanted)}
    if body.password is not None or body.is_active is False:
        # Sign the user out everywhere.
        s.execute(delete(AuthSession).where(AuthSession.user_id == user.id))
    if body.password is not None or body.is_active is False:
        # A new password from an administrator usually means the old one got out: the
        # user's API tokens go too.
        s.execute(update(ApiToken).where(ApiToken.user_id == user.id, ApiToken.revoked_at.is_(None))
                  .values(revoked_at=utcnow()))
    details = {"changed": changed}
    if permission_change is not None:
        details["permissions"] = permission_change
    audit(request, s, "user.update", p.user, target_type="user", target_id=user.id, details=details)
    s.commit()
    return user_out(user)


@router.post("/{user_id}/2fa/reset")
def reset_two_factor(user_id: int, request: Request, p: Principal = Depends(require_admin),
                     s: Session = Depends(db_session)):
    """Turn off a user's two-step sign-in, for example after they lost their phone and
    their recovery codes. They sign in with the password alone next time (and must turn it
    on again if the server requires it)."""
    user = _load_user(s, user_id)
    was_on = user.totp_enabled_at is not None
    user.totp_secret = user.totp_enabled_at = user.totp_last_step = user.recovery_codes = None
    audit(request, s, "user.2fa_reset", p.user, target_type="user", target_id=user.id,
          details={"username": user.username, "was_on": was_on})
    s.commit()
    return user_out(user)


@router.post("/{user_id}/sign-out")
def sign_out_everywhere(user_id: int, request: Request, p: Principal = Depends(require_admin),
                        s: Session = Depends(db_session)):
    """End every signed-in browser of the user (API tokens stay; revoke them separately)."""
    user = _load_user(s, user_id)
    keep = p.session.id if p.session is not None and user.id == p.user.id else -1
    ended = s.execute(delete(AuthSession).where(AuthSession.user_id == user.id, AuthSession.id != keep)).rowcount
    audit(request, s, "user.sign_out", p.user, target_type="user", target_id=user.id,
          details={"username": user.username, "sessions": ended})
    s.commit()
    return {"ended": ended}


@router.put("/{user_id}/grants/{location_id}")
def set_grant(user_id: int, location_id: int, body: GrantIn, request: Request,
              p: Principal = Depends(require_admin), s: Session = Depends(db_session)):
    user = _load_user(s, user_id)
    if s.get(Location, location_id) is None:
        raise ApiError(404, "not_found", "location not found")
    grant = s.scalar(select(Grant).where(Grant.user_id == user.id, Grant.location_id == location_id))
    if body.level is None:
        if grant is not None:
            s.delete(grant)
    elif grant is None:
        s.add(Grant(user_id=user.id, location_id=location_id, level=body.level))
    else:
        grant.level = body.level
    audit(request, s, "grant.set", p.user, target_type="user", target_id=user.id,
          details={"location_id": location_id, "level": body.level})
    s.commit()
    return {"user_id": user.id, "grants": _grants(s, user.id)}
