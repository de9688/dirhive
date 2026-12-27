# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Notifications: messages about finished jobs and collected uploads, sent to Telegram
chats and webhooks that users set up for themselves.

When something happens, a row is added to ``notifications`` for each channel that wants
it, and the worker sends what is due every few seconds, retrying after network trouble.
Nothing is sent from a request or a job's thread, so a slow or unreachable destination
never holds anything up.

What a channel sends is in its ``options``:

- ``scope``: ``mine`` (jobs the user started) or ``all`` (every job the user can see on
  the jobs page, scheduled index runs of their locations included).
- ``failed``, ``succeeded``, ``cancelled``: which endings to send.
- ``min_minutes``: send a job that succeeded only when it ran at least this long.
- ``uploads``: send the files that arrive through the user's collect links, a minute
  after the last one, so that several files make one message.
- ``language``: ``en`` or ``zh``.

Scheduled index runs are sent only when they fail: their successes are routine.

Webhooks reach only public addresses unless ``DIRHIVE_WEBHOOK_PRIVATE_ADDRESSES`` is on:
the address is looked up and checked before each request and the connection goes to the
address that was checked, so a name that changes its answer cannot slip through.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import html
import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import threading
import urllib.error
import urllib.request
from datetime import timedelta
from typing import Any
from urllib.parse import quote, urlsplit

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, sessionmaker

from . import __version__
from .models import Job, Location, Notification, NotificationChannel, Share, User
from .types import utcnow

log = logging.getLogger("dirhive.notify")

DEFAULT_OPTIONS: dict[str, Any] = {
    "scope": "mine", "failed": True, "succeeded": True, "cancelled": False,
    "min_minutes": 1, "uploads": True, "language": "en",
}
MAX_ATTEMPTS = 5
RETRY_SECONDS = (30, 120, 600, 3600)  # waits before the second, third... attempt
SENDING_TIMEOUT = timedelta(minutes=5)  # a message "being sent" this long is taken over
UPLOAD_QUIET = timedelta(seconds=60)  # uploads are sent this long after the last one...
UPLOAD_LONGEST = timedelta(minutes=5)  # ...or this long after the first, whichever is sooner
KEEP_DAYS = 14  # sent and failed messages are kept this long, for the channel's history
TIMEOUT = 15  # seconds for one wait on the other side
WEBHOOK_SECONDS = 30  # for a whole webhook request, however its answer comes
MAX_FILES_LISTED = 10
USER_AGENT = f"DirHive/{__version__} (notifications)"
# What the path and query of a webhook address keep as they are when the rest is escaped:
# "%" too, so that what is escaped already is not escaped again.
_URL_SAFE = "/?:@!$&'()*+,;=-._~%"

TELEGRAM_TOKEN = re.compile(r"^\d{3,20}:[A-Za-z0-9_-]{30,80}$")
TELEGRAM_CHAT = re.compile(r"^(-?\d{1,20}|@[A-Za-z][A-Za-z0-9_]{3,31})$")
EVENT_NAMES = {"job": "job.finished", "uploads": "share.uploads", "test": "test"}

# Tests swap this for a fake; it follows HTTPS_PROXY and the like, as urllib does.
_urlopen = urllib.request.urlopen


class DeliveryError(Exception):
    """A message could not be sent. ``permanent`` ones are not tried again."""

    def __init__(self, message: str, *, permanent: bool = False, retry_after: int | None = None):
        super().__init__(message)
        self.permanent = permanent
        self.retry_after = retry_after


def options_of(channel: NotificationChannel) -> dict[str, Any]:
    return {**DEFAULT_OPTIONS, **(channel.options or {})}


# -- what to send --------------------------------------------------------------------------


def _seconds(job: Job) -> int:
    if job.started_at is None or job.finished_at is None:
        return 0
    return max(0, int((job.finished_at - job.started_at).total_seconds()))


def wants_job(s: Session, channel: NotificationChannel, owner: User, job: Job) -> bool:
    from .jobs import visible_to

    o = options_of(channel)
    if not owner.is_active or not o.get(job.state):
        return False
    if (job.params or {}).get("scheduled") and job.state != "failed":
        return False
    if o["scope"] == "mine":
        if job.created_by != owner.id:
            return False
    elif not visible_to(s, owner, job):
        return False
    return not (job.state == "succeeded" and o["min_minutes"] and _seconds(job) < o["min_minutes"] * 60)


def _job_payload(s: Session, job: Job) -> dict[str, Any]:
    names: dict[int, str] = {}

    def loc(location_id) -> str:
        if location_id is None:
            return ""
        location_id = int(location_id)
        if location_id not in names:
            location = s.get(Location, location_id)
            names[location_id] = location.name if location is not None else f"#{location_id}"
        return names[location_id]

    p, r = job.params or {}, job.result or {}
    data: dict[str, Any] = {
        "job_id": job.id, "kind": job.kind, "state": job.state, "op": p.get("op"),
        "location_id": job.location_id, "location": loc(job.location_id),
        "seconds": _seconds(job), "error": (job.error or "")[:500],
        "scheduled": bool(p.get("scheduled")),
    }
    if job.kind == "transfer":
        items = r.get("items") or []
        data.update({
            "from": loc(p.get("source_location_id")), "to": loc(p.get("target_location_id")),
            "target": p.get("target") or "", "count": len(p.get("paths") or []),
            "bytes": r.get("bytes") or 0,
            **{state: sum(1 for i in items if i.get("state") == state) for state in ("done", "skipped", "failed")},
        })
    elif job.kind == "extract":
        data.update({"path": p.get("path") or "", "dest": p.get("dest") or "",
                     "files": r.get("files") or 0, "bytes": r.get("bytes") or 0})
        saved = r.get("error")
        if isinstance(saved, dict) and saved.get("message"):
            data["error"] = str(saved["message"])[:500]
    elif job.kind == "index":
        data.update({"path": p.get("path") or "", "quick": bool(p.get("quick"))})
        data.update({k: r.get(k) or 0 for k in ("files", "dirs", "inserted", "updated", "deleted")})
    elif job.kind == "duplicates":
        data.update({"groups": r.get("groups") or 0, "bytes": r.get("wasted_bytes") or 0})
    elif job.kind == "dedupe":
        data.update({"done": len(r.get("done") or []), "skipped": len(r.get("skipped") or []),
                     "bytes": r.get("freed_bytes") or 0})
    elif job.kind in _TOOL_KINDS:
        data.update({k: r.get(k) or 0 for k in ("removed", "old_size", "new_size", "files", "lines_in",
                                                  "lines_out", "duplicates", "lines", "distinct", "repeated", "size",
                                                  "renamed", "added", "damaged_count")})
        data["path"] = r.get("path") or p.get("path") or ""
        saved = r.get("error")
        if isinstance(saved, dict) and saved.get("message"):
            data["error"] = str(saved["message"])[:500]
    return data


def job_finished(sessions: sessionmaker[Session], job_id: int) -> int:
    """Queue a message about a job that ended for each channel that wants it."""
    with sessions() as s:
        job = s.get(Job, job_id)
        if job is None or job.state not in ("succeeded", "failed", "cancelled"):
            return 0
        rows = s.execute(
            select(NotificationChannel, User).join(User, User.id == NotificationChannel.user_id)
            .where(NotificationChannel.enabled.is_(True))
        ).all()
        payload = None
        added = 0
        for channel, owner in rows:
            try:
                if not wants_job(s, channel, owner, job):
                    continue
            except Exception:
                log.exception("could not tell whether channel %s wants job %s", channel.id, job_id)
                continue
            payload = payload or _job_payload(s, job)
            s.add(Notification(channel_id=channel.id, topic="job", payload=payload, next_attempt_at=utcnow()))
            added += 1
        s.commit()
        return added


def share_upload(s: Session, share: Share, name: str, size: int) -> int:
    """Add a file that arrived through a collect link to the message its owner will get,
    or start one. Commits."""
    owner = s.get(User, share.created_by)
    if owner is None or not owner.is_active:
        return 0
    channels = s.scalars(select(NotificationChannel).where(
        NotificationChannel.user_id == owner.id, NotificationChannel.enabled.is_(True))).all()
    channels = [c for c in channels if options_of(c)["uploads"]]
    if not channels:
        return 0
    location = s.get(Location, share.location_id)
    key = f"share:{share.id}"
    now = utcnow()
    for channel in channels:
        row = s.scalar(select(Notification).where(
            Notification.channel_id == channel.id, Notification.group_key == key,
            Notification.state == "pending").order_by(Notification.id.desc()).limit(1))
        if row is not None:
            payload = _add_file(dict(row.payload), name, size)
            due = min(row.created_at + UPLOAD_LONGEST, now + UPLOAD_QUIET)
            # Only while it still waits: if the worker took it meanwhile, start a new one.
            done = s.execute(update(Notification)
                             .where(Notification.id == row.id, Notification.state == "pending")
                             .values(payload=payload, next_attempt_at=due)
                             .execution_options(synchronize_session=False)).rowcount
            if done:
                continue
        payload = _add_file({
            "share_id": share.id, "location_id": share.location_id,
            "location": location.name if location is not None else "",
            "path": share.path, "name": share.path.rsplit("/", 1)[-1] or (location.name if location else ""),
            "note": share.note, "files": [], "count": 0, "bytes": 0,
        }, name, size)
        s.add(Notification(channel_id=channel.id, topic="uploads", group_key=key, payload=payload,
                           created_at=now, next_attempt_at=now + UPLOAD_QUIET))
    s.commit()
    return len(channels)


def _add_file(payload: dict[str, Any], name: str, size: int) -> dict[str, Any]:
    files = list(payload.get("files") or [])
    if len(files) < MAX_FILES_LISTED:
        files.append({"name": name, "size": size})
    payload.update(files=files, count=int(payload.get("count") or 0) + 1,
                   bytes=int(payload.get("bytes") or 0) + size)
    return payload


# -- the words -----------------------------------------------------------------------------

_TOOL_KINDS = ("archive_clean", "archive_create", "archive_edit", "archive_convert", "text_merge", "text_split",
               "text_compare", "text_stats", "text_join", "text_append")
_KINDS = {
    "en": {"index": "Index", "copy": "Copy", "move": "Move", "transfer": "Copy or move", "extract": "Extract",
           "duplicates": "Find duplicates", "dedupe": "Remove duplicates",
           "archive_clean": "Remove files from an archive", "text_merge": "Merge text files",
           "text_split": "Split a text file", "text_compare": "Compare text files", "text_stats": "Count lines",
           "text_join": "Join text files", "text_append": "Add to a master file",
           "archive_create": "Pack into an archive", "archive_edit": "Change an archive",
           "archive_convert": "Pack an archive again"},
    "zh": {"index": "建立索引", "copy": "复制", "move": "移动", "transfer": "复制或移动", "extract": "解压",
           "duplicates": "查找重复文件", "dedupe": "清理重复文件",
           "archive_clean": "删除压缩包里的文件", "text_merge": "合并文本",
           "text_split": "拆分文本", "text_compare": "比对文本", "text_stats": "统计行数",
           "text_join": "关联文本", "text_append": "追加到总库",
           "archive_create": "打包压缩", "archive_edit": "修改压缩包", "archive_convert": "重新打包压缩包"},
}
_WORDS = {
    "en": {
        "succeeded": "✅ {title} finished", "failed": "❌ {title} failed", "cancelled": "⏹ {title} cancelled",
        "whole": "{location} (whole location)", "scheduled": "scheduled", "quick": "quick",
        "transfer": "{n} item: {src} → {dst}|{n} items: {src} → {dst}",
        "index_sum": "{files} files, {dirs} folders · {inserted} new, {updated} changed, {deleted} removed",
        "transfer_sum": "{done} done, {skipped} skipped, {failed} failed · {size}",
        "extract_sum": "{files} files · {size}",
        "duplicates_sum": "{groups} group of duplicates · {size} could be freed"
                          "|{groups} groups of duplicates · {size} could be freed",
        "dedupe_sum": "{done} done, {skipped} left alone · {size} freed",
        "archive_clean_sum": "{removed} files removed · {old} → {new}",
        "text_merge_sum": "{files} files · {lines_in} lines → {lines_out} · {duplicates} repeats removed",
        "text_split_sum": "{files} files",
        "archive_create_sum": "{files} files · {size}",
        "archive_edit_sum": "{renamed} renamed · {added} added · {size}",
        "archive_convert_sum": "{files} files · {old} → {new}",
        "archive_convert_damaged": "{n} damaged file left out|{n} damaged files left out",
        "text_compare_sum": "{lines_out} lines",
        "text_join_sum": "{lines_out} lines · {matched} matched",
        "text_append_sum": "{added} new lines added",
        "text_stats_sum": "{lines} lines · {distinct} different · {repeated} repeats",
        "took": "Took {time}", "error": "Error: {error}",
        "uploads": "📥 {n} file ({size}) arrived in “{name}” through a share link"
                   "|📥 {n} files ({size}) arrived in “{name}” through a share link",
        "more": "… and {n} more", "note": "Link note: {note}",
        "test": "🔔 DirHive test message", "test_body": "This channel works.",
        "s": "{s}s", "ms": "{m}m {s}s", "hm": "{h}h {m}m",
    },
    "zh": {
        "succeeded": "✅ {title}完成", "failed": "❌ {title}失败", "cancelled": "⏹ {title}已取消",
        "whole": "{location}（整个位置）", "scheduled": "定时", "quick": "快速",
        "transfer": "{n} 项：{src} → {dst}",
        "index_sum": "{files} 个文件、{dirs} 个文件夹 · 新增 {inserted}、变化 {updated}、移除 {deleted}",
        "transfer_sum": "完成 {done}，跳过 {skipped}，失败 {failed} · {size}",
        "extract_sum": "{files} 个文件 · {size}",
        "duplicates_sum": "{groups} 组重复 · 可腾出 {size}",
        "dedupe_sum": "完成 {done}，未处理 {skipped} · 腾出 {size}",
        "archive_clean_sum": "删掉 {removed} 个文件 · {old} → {new}",
        "text_merge_sum": "{files} 个文件 · {lines_in} 行 → {lines_out} 行 · 去掉重复 {duplicates} 行",
        "text_split_sum": "{files} 个文件",
        "archive_create_sum": "{files} 个文件 · {size}",
        "archive_edit_sum": "重命名 {renamed} 个 · 加入 {added} 个 · {size}",
        "archive_convert_sum": "{files} 个文件 · {old} → {new}",
        "archive_convert_damaged": "{n} 个损坏的文件没有放进去",
        "text_compare_sum": "{lines_out} 行",
        "text_join_sum": "{lines_out} 行 · 匹配上 {matched} 行",
        "text_append_sum": "新增 {added} 行",
        "text_stats_sum": "{lines} 行 · 不同的 {distinct} 行 · 重复 {repeated} 行",
        "took": "用时 {time}", "error": "错误：{error}",
        "uploads": "📥 有人通过分享链接往「{name}」传了 {n} 个文件（{size}）",
        "more": "…还有 {n} 个", "note": "链接备注：{note}",
        "test": "🔔 DirHive 测试消息", "test_body": "这个通知渠道可以用了。",
        "s": "{s} 秒", "ms": "{m} 分 {s} 秒", "hm": "{h} 小时 {m} 分",
    },
}


def _w(lang: str, key: str, n: int | None = None, **params: Any) -> str:
    text = _WORDS[lang][key]
    if "|" in text:
        one, many = text.split("|", 1)
        text = one if n == 1 else many
    return text.format(n=n, **params)


def format_size(n: int | None) -> str:
    value = float(n or 0)
    if value < 1024:
        return f"{int(value)} B"
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        value /= 1024
        if value < 1024 or unit == "PB":
            digits = 0 if value >= 100 else 1 if value >= 10 else 2
            return f"{value:.{digits}f} {unit}"
    return f"{value:.0f} PB"


def _duration(seconds: int, lang: str) -> str:
    if seconds < 60:
        return _w(lang, "s", s=seconds)
    if seconds < 3600:
        return _w(lang, "ms", m=seconds // 60, s=seconds % 60)
    return _w(lang, "hm", h=seconds // 3600, m=seconds % 3600 // 60)


def _num(n: Any) -> str:
    return f"{int(n or 0):,}"


# File names come from whoever uploads through a link, notes and errors from other people
# too: in a message each is one line and reads from left to right. Line breaks and other
# control characters, and the marks that turn the direction of text, become a space.
_NOT_IN_A_LINE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_LINE_MAX = 500


def _in_a_line(value: Any) -> Any:
    """``value`` with every text in it (also in its lists and dicts) fit for one line."""
    if isinstance(value, str):
        text = _NOT_IN_A_LINE.sub(" ", value)
        return text if len(text) <= _LINE_MAX else text[:_LINE_MAX - 1] + "…"
    if isinstance(value, dict):
        return {k: _in_a_line(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_in_a_line(v) for v in value]
    return value


def _slack(line: str) -> str:
    """A line as Slack and the services that take its format show it and nothing more: in
    its text, ``<!channel>`` calls everybody and ``<https://…|words>`` is a link, and others
    take ``@channel`` or ``@everyone`` as they are (a zero-width space keeps them words)."""
    return line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("@", "@\u200b")


def render(settings, topic: str, payload: dict[str, Any], lang: str) -> tuple[list[str], str]:
    """The lines of a message (the first is its title) and a link to open, or ""."""
    lang = lang if lang in _WORDS else "en"
    base = settings.public_url
    if topic == "test":
        return [_w(lang, "test"), _w(lang, "test_body")], base
    folder = payload.get("path") or ""  # for the link, as it is
    payload = _in_a_line(payload)
    if topic == "uploads":
        lines = [_w(lang, "uploads", payload.get("count", 0), size=format_size(payload.get("bytes")),
                    name=payload.get("name") or payload.get("location") or "/")]
        files = payload.get("files") or []
        lines += [f"• {f['name']} ({format_size(f.get('size'))})" for f in files]
        if payload.get("count", 0) > len(files):
            lines.append(_w(lang, "more", payload["count"] - len(files)))
        if payload.get("note"):
            lines.append(_w(lang, "note", note=payload["note"]))
        link = f"{base}/files/{payload.get('location_id')}/{quote(folder, safe='/')}" if base else ""
        return lines, link.rstrip("/")

    kind = payload.get("kind", "")
    kinds = _KINDS[lang]
    title = kinds.get(payload.get("op") or "", "") if kind == "transfer" else ""
    title = title or kinds.get(kind, kind)
    ending = payload.get("state") if payload.get("state") in ("succeeded", "failed", "cancelled") else "failed"
    lines = [_w(lang, ending, title=title)]
    location = payload.get("location", "")
    if kind == "transfer":
        dst = f"{payload.get('to', '')} / {payload.get('target', '')}".rstrip(" /")
        lines.append(_w(lang, "transfer", payload.get("count", 0), src=payload.get("from", ""), dst=dst))
    elif kind == "extract":
        lines.append(f"{location} / {payload.get('path', '')} → {payload.get('dest') or '/'}")
    elif kind in _TOOL_KINDS:
        lines.append(f"{location} / {payload.get('path', '')}".rstrip(" /"))
    elif kind == "index":
        where = f"{location} / {payload['path']}" if payload.get("path") else _w(lang, "whole", location=location)
        how = [_w(lang, k) for k in ("scheduled", "quick") if payload.get(k)]
        lines.append(" · ".join([where, ", ".join(how)]) if how else where)
    elif location:
        lines.append(location)
    state = payload.get("state")
    if state == "succeeded":
        if kind == "index":
            counts = {k: _num(payload.get(k)) for k in ("files", "dirs", "inserted", "updated", "deleted")}
            lines.append(_w(lang, "index_sum", **counts))
        elif kind == "extract":
            lines.append(_w(lang, "extract_sum", files=_num(payload.get("files")),
                            size=format_size(payload.get("bytes"))))
        elif kind == "duplicates":
            lines.append(_w(lang, "duplicates_sum", payload.get("groups", 0), groups=_num(payload.get("groups")),
                            size=format_size(payload.get("bytes"))))
        elif kind == "dedupe":
            lines.append(_w(lang, "dedupe_sum", done=payload.get("done", 0), skipped=payload.get("skipped", 0),
                            size=format_size(payload.get("bytes"))))
        elif kind == "archive_clean":
            lines.append(_w(lang, "archive_clean_sum", removed=_num(payload.get("removed")),
                            old=format_size(payload.get("old_size")), new=format_size(payload.get("new_size"))))
        elif kind == "text_merge":
            lines.append(_w(lang, "text_merge_sum", files=_num(payload.get("files")),
                            lines_in=_num(payload.get("lines_in")), lines_out=_num(payload.get("lines_out")),
                            duplicates=_num(payload.get("duplicates"))))
        elif kind == "text_split":
            lines.append(_w(lang, "text_split_sum", files=_num(payload.get("files"))))
        elif kind == "archive_create":
            lines.append(_w(lang, "archive_create_sum", files=_num(payload.get("files")),
                            size=format_size(payload.get("size"))))
        elif kind == "archive_edit":
            lines.append(_w(lang, "archive_edit_sum", renamed=_num(payload.get("renamed")),
                            added=_num(payload.get("added")), size=format_size(payload.get("new_size"))))
        elif kind == "archive_convert":
            lines.append(_w(lang, "archive_convert_sum", files=_num(payload.get("files")),
                            old=format_size(payload.get("old_size")), new=format_size(payload.get("new_size"))))
            if payload.get("damaged_count"):
                lines.append(_w(lang, "archive_convert_damaged", int(payload["damaged_count"])))
        elif kind == "text_compare":
            lines.append(_w(lang, "text_compare_sum", lines_out=_num(payload.get("lines_out"))))
        elif kind == "text_join":
            lines.append(_w(lang, "text_join_sum", lines_out=_num(payload.get("lines_out")),
                            matched=_num(payload.get("matched"))))
        elif kind == "text_append":
            lines.append(_w(lang, "text_append_sum", added=_num(payload.get("added"))))
        elif kind == "text_stats":
            lines.append(_w(lang, "text_stats_sum", lines=_num(payload.get("lines")),
                            distinct=_num(payload.get("distinct")), repeated=_num(payload.get("repeated"))))
    moved = payload.get("done") or payload.get("failed") or payload.get("skipped")
    if kind == "transfer" and state != "cancelled" and moved:
        lines.append(_w(lang, "transfer_sum", done=payload.get("done", 0), skipped=payload.get("skipped", 0),
                        failed=payload.get("failed", 0), size=format_size(payload.get("bytes"))))
    if payload.get("seconds"):
        lines.append(_w(lang, "took", time=_duration(int(payload["seconds"]), lang)))
    if state == "failed" and payload.get("error"):
        lines.append(_w(lang, "error", error=payload["error"]))
    return lines, f"{base}/jobs" if base else ""


# -- sending -------------------------------------------------------------------------------


def deliver(settings, channel: NotificationChannel, topic: str, payload: dict[str, Any]) -> None:
    """Send one message now. Raises DeliveryError."""
    lines, link = render(settings, topic, payload, options_of(channel)["language"])
    config = channel.config or {}
    if channel.kind == "telegram":
        text = f"<b>{html.escape(lines[0], quote=False)}</b>"
        text += "".join(f"\n{html.escape(line, quote=False)}" for line in lines[1:])
        if link:
            text += f"\n{html.escape(link, quote=False)}"
        telegram_call(settings, config.get("bot_token", ""), "sendMessage", {
            "chat_id": config.get("chat_id", ""), "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True,
        })
        return
    plain = "\n".join(lines + ([link] if link else []))
    if config.get("format") == "slack":
        body: dict[str, Any] = {"text": "\n".join([_slack(line) for line in lines] + ([link] if link else []))}
    else:
        body = {"event": EVENT_NAMES.get(topic, topic), "text": plain, "url": link or None,
                "data": payload, "channel": channel.name}
    post_webhook(settings, config, json.dumps(body, ensure_ascii=False).encode())


def telegram_call(settings, token: str, method: str, params: dict[str, Any] | None = None) -> Any:
    """Call the Bot API. Errors never contain the token."""
    if not TELEGRAM_TOKEN.match(token or ""):
        raise DeliveryError("the bot token does not look right", permanent=True)
    request = urllib.request.Request(
        f"{settings.telegram_api}/bot{token}/{method}", data=json.dumps(params or {}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT}, method="POST")
    status = 200
    try:
        # The address is DIRHIVE_TELEGRAM_API, checked to be http(s) when the settings are read.
        with _urlopen(request, timeout=TIMEOUT) as response:  # nosec B310
            raw = response.read(1 << 20)
    except urllib.error.HTTPError as exc:  # Telegram explains its errors in a JSON body
        status, raw = exc.code, exc.read(1 << 16)
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        raise DeliveryError(f"cannot reach Telegram: {reason}") from None
    try:
        answer = json.loads(raw or b"{}")
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise DeliveryError(f"Telegram answered HTTP {status} without JSON")
    if answer.get("ok"):
        return answer.get("result")
    code = answer.get("error_code") or status
    description = str(answer.get("description") or f"HTTP {code}")[:300]
    if code == 429:
        parameters = answer.get("parameters")
        retry = _wait_seconds(parameters.get("retry_after") if isinstance(parameters, dict) else None)
        raise DeliveryError(f"Telegram: {description}", retry_after=retry or 30)
    raise DeliveryError(f"Telegram: {description}", permanent=code in (400, 401, 403, 404))


def telegram_chats(settings, token: str) -> dict[str, Any]:
    """The bot, and the chats that sent it something lately (Telegram keeps a day of them).
    Reading them does not mark them read."""
    me = telegram_call(settings, token, "getMe") or {}
    try:
        updates = telegram_call(settings, token, "getUpdates", {"limit": 100, "timeout": 0}) or []
    except DeliveryError as exc:
        if "webhook" in str(exc).lower():
            raise DeliveryError("this bot has a webhook, so its messages cannot be read here: "
                                "enter the chat ID by hand", permanent=True) from None
        raise
    chats: dict[Any, dict[str, str]] = {}
    for update_ in updates:
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat = (update_.get(key) or {}).get("chat") or {}
            if "id" not in chat:
                continue
            person = " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x)
            chats.pop(chat["id"], None)  # keep the latest last
            chats[chat["id"]] = {"id": str(chat["id"]), "type": str(chat.get("type") or ""),
                                 "title": str(chat.get("title") or person or chat.get("username") or ""),
                                 "username": str(chat.get("username") or "")}
    return {"bot": {"username": str(me.get("username") or ""), "name": str(me.get("first_name") or "")},
            "chats": list(reversed(chats.values()))[:20]}


def _check_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, allow_private: bool) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_unspecified or ip.is_multicast:
        return False
    return allow_private or (ip.is_global and not ip.is_reserved)


def check_webhook_url(url: str, allow_private: bool) -> tuple[str, str] | None:
    """Why the address cannot be a webhook, as (code, message), or None. Names are looked up
    when sending."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "webhook_address", "the address must start with http:// or https:// and name a host"
    if parts.username or parts.password:
        return ("webhook_credentials",
                "put no user name or password in the address; use the secret to sign messages instead")
    try:
        parts.port  # noqa: B018 - raises for a bad port
    except ValueError:
        return "webhook_address", "the port is not valid"
    private = "webhook_private", "webhooks may not send to private or local addresses"
    host = parts.hostname.rstrip(".").lower()
    if not allow_private and (host == "localhost" or host.endswith(".localhost")):
        return private
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    return None if _check_ip(ip, allow_private) else private


def _wait_seconds(value: Any) -> int | None:
    """The seconds an answer asks to wait, if it says so in a way that can be used: what
    comes from the other side is not always a number, or one of a length that can be read."""
    text = str(value).strip() if value is not None else ""
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 9 else None


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, ip: str, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, ip: str, timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)  # where _Limit finds it
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


class _Limit:
    """Ends what a connection is doing once ``seconds`` have passed. The timeout of
    http.client is for each wait: an answer that comes a byte at a time never runs into it,
    and whoever sends would wait for as long as the other side likes."""

    def __init__(self, connection: http.client.HTTPConnection, seconds: float):
        self.connection = connection
        self.passed = False
        self._over = threading.Event()
        self._thread = threading.Thread(target=self._watch, args=(seconds,), daemon=True)
        self._thread.start()

    def _watch(self, seconds: float) -> None:
        if self._over.wait(seconds):
            return
        self.passed = True
        while True:  # the socket may be on its way: until the request has ended
            sock = self.connection.sock
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)  # wakes whoever waits on it
            if self._over.wait(0.2):
                return

    def end(self) -> None:
        self._over.set()


def _address_for(host: str, port: int, allow_private: bool) -> str:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise DeliveryError(f"cannot find {host}: {getattr(exc, 'strerror', None) or exc}") from None
    addresses = [ipaddress.ip_address(info[4][0].split("%", 1)[0]) for info in infos]
    if not addresses:
        raise DeliveryError(f"cannot find {host}")
    if not all(_check_ip(ip, allow_private) for ip in addresses):  # any bad answer: none at all
        raise DeliveryError(f"{host} is a private or local address; webhooks may not send there "
                            "(see DIRHIVE_WEBHOOK_PRIVATE_ADDRESSES)", permanent=True)
    return str(addresses[0])


def post_webhook(settings, config: dict[str, Any], body: bytes) -> None:
    url = str(config.get("url") or "")
    why = check_webhook_url(url, settings.webhook_private_addresses)
    if why:
        raise DeliveryError(why[1], permanent=True)
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    ip = _address_for(host, port, settings.webhook_private_addresses)
    # As a browser would send it: an address may be written with letters of any language,
    # and a request line takes ASCII only. What is escaped already stays as it is.
    target = quote((parts.path or "/") + (f"?{parts.query}" if parts.query else ""), safe=_URL_SAFE)
    headers = {"Content-Type": "application/json; charset=utf-8", "User-Agent": USER_AGENT}
    if config.get("secret"):
        digest = hmac.new(str(config["secret"]).encode(), body, hashlib.sha256).hexdigest()
        headers["X-DirHive-Signature"] = f"sha256={digest}"
    connection = (_PinnedHTTPS if parts.scheme == "https" else _PinnedHTTP)(host, port, ip, TIMEOUT)
    limit = _Limit(connection, WEBHOOK_SECONDS)
    try:
        connection.request("POST", target, body=body, headers=headers)
        response = connection.getresponse()
        response.read(4096)
        status = response.status
        retry_after = response.getheader("Retry-After")
    except (OSError, http.client.HTTPException) as exc:
        if limit.passed:
            raise DeliveryError(f"{host} did not answer within {WEBHOOK_SECONDS:g} seconds") from None
        raise DeliveryError(f"cannot reach {host}: {exc}") from None
    except ValueError as exc:  # a host name or header that cannot be put into a request
        raise DeliveryError(f"cannot send to {host}: {exc}", permanent=True) from None
    finally:
        limit.end()
        connection.close()
    if 200 <= status < 300:
        return
    # Only the status: the body of whatever answered is not shown to the channel's owner.
    if status in (408, 425, 429) or status >= 500:
        raise DeliveryError(f"{host} answered HTTP {status}", retry_after=_wait_seconds(retry_after))
    raise DeliveryError(f"{host} answered HTTP {status}", permanent=True)


def send_due(sessions: sessionmaker[Session], settings, *, limit: int = 20) -> int:
    """Send the messages that are due. Returns how many were sent."""
    now = utcnow()
    with sessions() as s:
        ids = s.scalars(
            select(Notification.id)
            .where(Notification.state.in_(("pending", "sending")), Notification.next_attempt_at <= now)
            .order_by(Notification.next_attempt_at, Notification.id).limit(limit)
        ).all()
    return sum(1 for nid in ids if _send_one(sessions, settings, nid))


def _send_one(sessions: sessionmaker[Session], settings, nid: int) -> bool:
    now = utcnow()
    with sessions() as s:
        # Take it, so that other workers leave it alone; a worker that dies while sending
        # leaves it to be taken over after SENDING_TIMEOUT.
        taken = s.execute(
            update(Notification)
            .where(Notification.id == nid, Notification.state.in_(("pending", "sending")),
                   Notification.next_attempt_at <= now)
            .values(state="sending", attempts=Notification.attempts + 1, next_attempt_at=now + SENDING_TIMEOUT)
            .execution_options(synchronize_session=False)
        ).rowcount
        s.commit()
        if not taken:
            return False
        note = s.get(Notification, nid)
        channel = s.get(NotificationChannel, note.channel_id) if note is not None else None
        owner = s.get(User, channel.user_id) if channel is not None else None
        if note is None:
            return False
        problem = ("the channel is turned off" if channel is None or not channel.enabled
                   else "the account is turned off" if owner is None or not owner.is_active else "")
        topic, payload, attempts = note.topic, dict(note.payload or {}), note.attempts
        if not problem:
            s.expunge(channel)  # sent from outside the transaction: no database lock while waiting
        s.commit()
    error: DeliveryError | None = DeliveryError(problem, permanent=True) if problem else None
    if error is None:
        try:
            deliver(settings, channel, topic, payload)
        except DeliveryError as exc:
            error = exc
        except Exception as exc:  # a bug, not the destination: say so and do not retry forever
            log.exception("sending notification %s failed", nid)
            error = DeliveryError(f"{type(exc).__name__}: {exc}")
    _record(sessions, nid, error, attempts)
    return error is None


def _record(sessions: sessionmaker[Session], nid: int, error: DeliveryError | None, attempts: int) -> None:
    now = utcnow()
    with sessions() as s:
        note = s.get(Notification, nid)
        if note is None:
            return
        channel = s.get(NotificationChannel, note.channel_id)
        if error is None:
            note.state, note.sent_at, note.error = "sent", now, ""
            if channel is not None:
                channel.last_sent_at, channel.last_error, channel.last_error_at = now, "", None
        else:
            note.error = str(error)[:1000]
            if error.permanent or attempts >= MAX_ATTEMPTS:
                note.state = "failed"
                if channel is not None:
                    channel.last_error, channel.last_error_at = note.error, now
                log.warning("notification %s for channel %s failed: %s", nid, note.channel_id, note.error)
            else:
                note.state = "pending"
                wait = error.retry_after or RETRY_SECONDS[min(attempts, len(RETRY_SECONDS)) - 1]
                note.next_attempt_at = now + timedelta(seconds=min(int(wait), 3600))
        s.commit()


def send_test(sessions: sessionmaker[Session], settings, channel_id: int) -> DeliveryError | None:
    """Send a test message now and keep it in the channel's history. Returns the error, if any."""
    now = utcnow()
    with sessions() as s:
        channel = s.get(NotificationChannel, channel_id)
        s.expunge(channel)  # sent from outside the transaction
        note = Notification(channel_id=channel_id, topic="test", payload={}, state="sending", attempts=1,
                            created_at=now, next_attempt_at=now + SENDING_TIMEOUT)
        s.add(note)
        s.commit()
        nid = note.id
    error = None
    try:
        deliver(settings, channel, "test", {})
    except DeliveryError as exc:
        error = exc
    _record(sessions, nid, error and DeliveryError(str(error), permanent=True), 1)
    return error


def purge(sessions: sessionmaker[Session], days: int = KEEP_DAYS) -> int:
    with sessions() as s:
        gone = s.execute(delete(Notification).where(
            Notification.state.in_(("sent", "failed")),
            Notification.created_at < utcnow() - timedelta(days=days))).rowcount
        s.commit()
    return gone


def title_of(settings, note: Notification, lang: str) -> str:
    try:
        return render(settings, note.topic, note.payload or {}, lang)[0][0]
    except Exception:
        return note.topic

