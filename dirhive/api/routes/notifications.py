# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Each user's notification channels: Telegram chats and webhooks, what they get, a test
message, and the latest messages sent. Channels belong to their user alone; nobody else,
administrators included, sees or changes them through the API."""

from __future__ import annotations

import contextlib
import threading
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ... import notify
from ...models import Notification, NotificationChannel
from ...types import utcnow
from ..deps import Principal, audit, db_session, principal
from ..errors import ApiError

router = APIRouter(prefix="/api/notifications", tags=["notifications"])

MAX_CHANNELS = 10


class TelegramIn(BaseModel):
    bot_token: str | None = Field(default=None, max_length=100)
    chat_id: str | None = Field(default=None, max_length=40)
    chat_title: str | None = Field(default=None, max_length=255)  # shown in the list only
    bot_username: str | None = Field(default=None, max_length=64)  # shown in the list only


class WebhookIn(BaseModel):
    url: str | None = Field(default=None, max_length=2048)
    format: Literal["json", "slack"] | None = None
    secret: str | None = Field(default=None, max_length=256)  # signs each message; "" removes it


class OptionsIn(BaseModel):
    scope: Literal["mine", "all"] = "mine"
    failed: bool = True
    succeeded: bool = True
    cancelled: bool = False
    min_minutes: int = Field(default=1, ge=0, le=1440)
    uploads: bool = True
    language: Literal["en", "zh"] = "en"


class ChannelIn(BaseModel):
    kind: Literal["telegram", "webhook"]
    name: str = Field(default="", max_length=128)
    enabled: bool = True
    options: OptionsIn = Field(default_factory=OptionsIn)
    telegram: TelegramIn | None = None
    webhook: WebhookIn | None = None


class ChannelPatch(BaseModel):
    name: str | None = Field(default=None, max_length=128)
    enabled: bool | None = None
    options: OptionsIn | None = None
    telegram: TelegramIn | None = None
    webhook: WebhookIn | None = None


class ChatsIn(BaseModel):
    bot_token: str | None = Field(default=None, max_length=100)
    channel_id: int | None = None  # use the token saved in this channel


def channel_out(channel: NotificationChannel) -> dict[str, Any]:
    config = channel.config or {}
    if channel.kind == "telegram":
        token = str(config.get("bot_token") or "")
        target: dict[str, Any] = {
            "chat_id": config.get("chat_id", ""), "chat_title": config.get("chat_title", ""),
            "bot_username": config.get("bot_username", ""), "token_hint": f"…{token[-4:]}" if token else "",
        }
    else:
        # Webhook addresses often carry a secret in the path: only the host is shown again.
        parts = urlsplit(str(config.get("url") or ""))
        hidden = parts.path not in ("", "/") or bool(parts.query)
        target = {"url_hint": f"{parts.scheme}://{parts.netloc}/{'…' if hidden else ''}",
                  "format": config.get("format", "json"), "has_secret": bool(config.get("secret"))}
    return {
        "id": channel.id, "kind": channel.kind, "name": channel.name, "enabled": channel.enabled,
        "options": notify.options_of(channel), "target": target,
        "created_at": channel.created_at, "updated_at": channel.updated_at,
        "last_sent_at": channel.last_sent_at, "last_error": channel.last_error,
        "last_error_at": channel.last_error_at,
    }


def _config(request: Request, kind: str, body: ChannelIn | ChannelPatch, old: dict[str, Any]) -> dict[str, Any]:
    config = dict(old)
    if kind == "telegram":
        part = body.telegram
        if part is not None:
            for key in ("bot_token", "chat_id", "chat_title", "bot_username"):
                value = getattr(part, key)
                if value is not None:
                    config[key] = value.strip()
        if not notify.TELEGRAM_TOKEN.match(config.get("bot_token", "")):
            raise ApiError(400, "invalid_bot_token", "the bot token should look like 123456789:AA… (from @BotFather)")
        if not notify.TELEGRAM_CHAT.match(config.get("chat_id", "")):
            raise ApiError(400, "invalid_chat_id", "the chat ID is a number (groups: a negative one) or @channelname")
        return config
    part = body.webhook
    if part is not None:
        if part.url is not None:
            config["url"] = part.url.strip()
        if part.format is not None:
            config["format"] = part.format
        if part.secret is not None:
            if part.secret:
                config["secret"] = part.secret
            else:
                config.pop("secret", None)
    config.setdefault("format", "json")
    why = notify.check_webhook_url(config.get("url", ""), request.app.state.settings.webhook_private_addresses)
    if why:
        raise ApiError(400, *why)
    return config


def _own(s: Session, p: Principal, channel_id: int) -> NotificationChannel:
    channel = s.get(NotificationChannel, channel_id)
    if channel is None or channel.user_id != p.user.id:
        raise ApiError(404, "not_found", "channel not found")
    return channel


@router.get("/channels")
def list_channels(p: Principal = Depends(principal), s: Session = Depends(db_session)):
    rows = s.scalars(select(NotificationChannel).where(NotificationChannel.user_id == p.user.id)
                     .order_by(NotificationChannel.id)).all()
    return {"items": [channel_out(c) for c in rows]}


@router.post("/channels", status_code=201)
def create_channel(body: ChannelIn, request: Request, p: Principal = Depends(principal),
                   s: Session = Depends(db_session)):
    count = s.scalar(select(func.count()).select_from(NotificationChannel)
                     .where(NotificationChannel.user_id == p.user.id))
    if count >= MAX_CHANNELS:
        raise ApiError(409, "too_many_channels", f"one account can have {MAX_CHANNELS} channels")
    now = utcnow()
    channel = NotificationChannel(
        user_id=p.user.id, kind=body.kind, name=body.name.strip(), enabled=body.enabled,
        config=_config(request, body.kind, body, {}), options=body.options.model_dump(),
        created_at=now, updated_at=now,
    )
    s.add(channel)
    s.flush()
    audit(request, s, "notify.channel_create", p.user, target_type="notification_channel", target_id=channel.id,
          details={"kind": channel.kind, "name": channel.name})
    s.commit()
    return channel_out(channel)


@router.patch("/channels/{channel_id}")
def update_channel(channel_id: int, body: ChannelPatch, request: Request, p: Principal = Depends(principal),
                   s: Session = Depends(db_session)):
    channel = _own(s, p, channel_id)
    changed = sorted(body.model_fields_set)
    if body.name is not None:
        channel.name = body.name.strip()
    if body.enabled is not None:
        channel.enabled = body.enabled
    if body.options is not None:
        channel.options = body.options.model_dump()
    if body.telegram is not None or body.webhook is not None:
        channel.config = _config(request, channel.kind, body, channel.config or {})
    channel.updated_at = utcnow()
    audit(request, s, "notify.channel_update", p.user, target_type="notification_channel", target_id=channel.id,
          details={"kind": channel.kind, "name": channel.name, "changed": changed})
    s.commit()
    return channel_out(channel)


@router.delete("/channels/{channel_id}", status_code=204)
def delete_channel(channel_id: int, request: Request, p: Principal = Depends(principal),
                   s: Session = Depends(db_session)):
    channel = _own(s, p, channel_id)
    audit(request, s, "notify.channel_delete", p.user, target_type="notification_channel", target_id=channel.id,
          details={"kind": channel.kind, "name": channel.name})
    s.delete(channel)
    s.commit()
    return Response(status_code=204)


# A test message is sent while the request waits, on one of the threads that answer every
# request: the other side decides how long that takes (up to notify.WEBHOOK_SECONDS), so
# only a few may wait at once, and one for each user.
MAX_TESTS = 4
_tests: set[int] = set()
_tests_lock = threading.Lock()


@contextlib.contextmanager
def _testing(user_id: int):
    with _tests_lock:
        if user_id in _tests or len(_tests) >= MAX_TESTS:
            raise ApiError(429, "test_in_progress", "a test message is on its way; wait until it has arrived")
        _tests.add(user_id)
    try:
        yield
    finally:
        with _tests_lock:
            _tests.discard(user_id)


@router.post("/channels/{channel_id}/test")
def test_channel(channel_id: int, request: Request, p: Principal = Depends(principal),
                 s: Session = Depends(db_session)):
    """Send a test message now; the answer says whether it went."""
    channel = _own(s, p, channel_id)
    s.commit()  # nothing held open while the message goes out
    with _testing(p.user.id):
        error = notify.send_test(request.app.state.db.sessions, request.app.state.settings, channel.id)
    audit(request, s, "notify.channel_test", p.user, target_type="notification_channel", target_id=channel.id,
          outcome="failure" if error else "success", details={"kind": channel.kind, "name": channel.name})
    s.commit()
    if error is not None:
        raise ApiError(502, "delivery_failed", str(error))
    s.refresh(channel)
    return channel_out(channel)


@router.get("/channels/{channel_id}/history")
def channel_history(channel_id: int, request: Request, limit: int = Query(default=20, ge=1, le=100),
                    p: Principal = Depends(principal), s: Session = Depends(db_session)):
    """The latest messages for the channel (kept for two weeks), newest first."""
    channel = _own(s, p, channel_id)
    lang = notify.options_of(channel)["language"]
    settings = request.app.state.settings
    rows = s.scalars(select(Notification).where(Notification.channel_id == channel.id)
                     .order_by(Notification.id.desc()).limit(limit)).all()
    return {"items": [{
        "id": n.id, "topic": n.topic, "state": n.state, "attempts": n.attempts,
        "title": notify.title_of(settings, n, lang), "created_at": n.created_at, "sent_at": n.sent_at,
        "next_attempt_at": n.next_attempt_at if n.state == "pending" else None, "error": n.error,
    } for n in rows]}


@router.post("/telegram/chats")
def telegram_chats(body: ChatsIn, request: Request, p: Principal = Depends(principal),
                   s: Session = Depends(db_session)):
    """The chats that recently wrote to the bot, to pick the one to send to: write anything
    to the bot (or add it to a group and write there) first."""
    token = (body.bot_token or "").strip()
    if not token and body.channel_id is not None:
        channel = _own(s, p, body.channel_id)
        token = str((channel.config or {}).get("bot_token") or "")
    if not notify.TELEGRAM_TOKEN.match(token):
        raise ApiError(400, "invalid_bot_token", "the bot token should look like 123456789:AA… (from @BotFather)")
    s.commit()
    try:
        return notify.telegram_chats(request.app.state.settings, token)
    except notify.DeliveryError as exc:
        raise ApiError(502, "telegram_failed", str(exc)) from None
