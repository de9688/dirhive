# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Notifications: channels, which jobs and uploads make a message, how messages are worded,
sent and retried, and the webhook address checks. Telegram is a fake; webhooks go to a
small server on this machine."""

import dataclasses
import email.message
import hashlib
import hmac
import io
import json
import re
import socket
import threading
import time
import urllib.error
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from dirhive import notify
from dirhive.api import create_app
from dirhive.api.routes import notifications as notifications_api
from dirhive.jobs import Queue, Worker, enqueue, request_cancel
from dirhive.models import AuditEvent, Job, Notification, NotificationChannel, User
from dirhive.types import utcnow

from conftest import PASSWORD, add_user

TOKEN = "123456789:" + "A" * 31 + "wxyz"
OTHER_TOKEN = "987654321:" + "B" * 35
PUBLIC = "https://files.example.com"


class FakeTelegram:
    """Stands in for urllib's urlopen: records each Bot API call and answers it."""

    def __init__(self):
        self.calls: list[dict] = []
        self.answers: list = []  # (status, body) or an exception, used before the defaults
        self.updates: list[dict] = []

    def __call__(self, request, timeout=None):
        url = request.full_url
        token, method = url.split("/bot", 1)[1].split("/", 1)
        params = json.loads(request.data or b"{}")
        self.calls.append({"method": method, "token": token, "params": params, "url": url})
        if self.answers:
            answer = self.answers.pop(0)
        elif method == "getMe":
            answer = (200, {"ok": True, "result": {"username": "hive_bot", "first_name": "Hive"}})
        elif method == "getUpdates":
            answer = (200, {"ok": True, "result": self.updates})
        else:
            answer = (200, {"ok": True, "result": {"message_id": len(self.calls)}})
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        if status != 200:
            raise urllib.error.HTTPError(url, status, "error", email.message.Message(), io.BytesIO(raw))
        return io.BytesIO(raw)

    def sent(self) -> list[str]:
        return [c["params"]["text"] for c in self.calls if c["method"] == "sendMessage"]


@pytest.fixture
def telegram(monkeypatch):
    fake = FakeTelegram()
    monkeypatch.setattr(notify, "_urlopen", fake)
    return fake


@pytest.fixture
def conf(settings):
    return dataclasses.replace(settings, public_url=PUBLIC)


@pytest.fixture
def env(db, conf, tree, telegram):
    """A location of ``tree`` (admin, ann with write access, bob with none) and their clients."""
    app = create_app(conf, db)
    clients = []

    def login(username):
        c = TestClient(app)
        clients.append(c)
        r = c.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        assert r.status_code == 200, r.text
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        return c

    add_user(db, "admin", admin=True)
    ids = {name: add_user(db, name) for name in ("ann", "bob")}
    admin = login("admin")
    loc = admin.post("/api/locations", json={"name": "Team <files>", "root": str(tree)}).json()["id"]
    admin.post(f"/api/locations/{loc}/index")
    Worker(db, conf).run_until_idle()
    assert admin.put(f"/api/users/{ids['ann']}/grants/{loc}", json={"level": "write"}).status_code == 200
    yield {"app": app, "admin": admin, "ann": login("ann"), "bob": login("bob"), "loc": loc,
           "ann_id": ids["ann"], "bob_id": ids["bob"],
           "visitor": lambda: clients.append(TestClient(app)) or clients[-1]}
    for c in clients:
        c.close()


def add_telegram(client, **options):
    r = client.post("/api/notifications/channels", json={
        "kind": "telegram", "name": "phone", "telegram": {"bot_token": TOKEN, "chat_id": "4242"},
        "options": options,
    })
    assert r.status_code == 201, r.text
    return r.json()


def pending(db, channel_id=None) -> list[Notification]:
    with db.sessions() as s:
        q = select(Notification).order_by(Notification.id)
        if channel_id is not None:
            q = q.where(Notification.channel_id == channel_id)
        return list(s.scalars(q))


def make_due(db):
    with db.sessions() as s:
        s.execute(update(Notification).values(next_attempt_at=utcnow() - timedelta(seconds=1)))
        s.commit()


def note(db, nid) -> Notification:
    with db.sessions() as s:
        return s.get(Notification, nid)


def channel(db, cid) -> NotificationChannel:
    with db.sessions() as s:
        return s.get(NotificationChannel, cid)


# -- channels ------------------------------------------------------------------------------


def test_channels_belong_to_their_user_and_never_show_their_secrets(db, env):
    ann, bob = env["ann"], env["bob"]
    made = add_telegram(ann)
    assert made["target"] == {"chat_id": "4242", "chat_title": "", "bot_username": "", "token_hint": "…wxyz"}
    assert made["options"]["scope"] == "mine" and made["options"]["min_minutes"] == 1
    hook = ann.post("/api/notifications/channels", json={
        "kind": "webhook", "name": "chat", "webhook": {"url": "https://hooks.example.com/T0/B1/s3cret?x=1",
                                                       "format": "slack", "secret": "sign-me"}}).json()
    assert hook["target"] == {"url_hint": "https://hooks.example.com/…", "format": "slack", "has_secret": True}
    listed = ann.get("/api/notifications/channels").text
    for secret in (TOKEN, "s3cret", "sign-me"):
        assert secret not in listed
    # Nobody else sees or touches them, administrators included.
    assert bob.get("/api/notifications/channels").json() == {"items": []}
    assert env["admin"].get("/api/notifications/channels").json() == {"items": []}
    for c in (bob, env["admin"]):
        assert c.patch(f"/api/notifications/channels/{made['id']}", json={"enabled": False}).status_code == 404
        assert c.delete(f"/api/notifications/channels/{made['id']}").status_code == 404
        assert c.post(f"/api/notifications/channels/{made['id']}/test").status_code == 404
        assert c.get(f"/api/notifications/channels/{made['id']}/history").status_code == 404
        assert c.post("/api/notifications/telegram/chats", json={"channel_id": made["id"]}).status_code == 404
    # Changing one thing keeps the rest; an empty secret removes it.
    r = ann.patch(f"/api/notifications/channels/{hook['id']}", json={"webhook": {"secret": ""}, "name": "team"})
    assert r.json()["target"]["has_secret"] is False and r.json()["name"] == "team"
    with db.sessions() as s:
        assert s.get(NotificationChannel, hook["id"]).config["url"] == "https://hooks.example.com/T0/B1/s3cret?x=1"
    r = ann.patch(f"/api/notifications/channels/{made['id']}", json={"telegram": {"chat_id": "-100123"}})
    assert r.json()["target"]["chat_id"] == "-100123" and r.json()["target"]["token_hint"] == "…wxyz"
    assert ann.delete(f"/api/notifications/channels/{hook['id']}").status_code == 204
    with db.sessions() as s:
        actions = set(s.scalars(select(AuditEvent.action).where(AuditEvent.action.like("notify.%"))))
        details = " ".join(json.dumps(d) for d in s.scalars(select(AuditEvent.details)))
    assert actions == {"notify.channel_create", "notify.channel_update", "notify.channel_delete"}
    assert TOKEN not in details and "s3cret" not in details


def test_channel_settings_are_checked(env):
    ann = env["ann"]

    def create(**body):
        return ann.post("/api/notifications/channels", json=body)

    assert create(kind="telegram", telegram={"bot_token": "nope", "chat_id": "1"}).json()["error"]["code"] == \
        "invalid_bot_token"
    assert create(kind="telegram", telegram={"bot_token": TOKEN, "chat_id": "my chat"}).json()["error"]["code"] == \
        "invalid_chat_id"
    assert create(kind="telegram", telegram={"bot_token": TOKEN, "chat_id": "@news_channel"}).status_code == 201
    for url, code in (("ftp://example.com/x", "webhook_address"), ("example.com/x", "webhook_address"),
                      ("https://example.com:99999/", "webhook_address"),
                      ("https://user:pw@example.com/x", "webhook_credentials"),
                      ("http://127.0.0.1:8080/x", "webhook_private"), ("http://localhost/x", "webhook_private"),
                      ("http://10.1.2.3/x", "webhook_private"), ("http://[::1]/x", "webhook_private"),
                      ("http://[::ffff:192.168.1.1]/x", "webhook_private"),
                      ("http://169.254.169.254/latest", "webhook_private"), ("http://0.0.0.0/", "webhook_private")):
        r = create(kind="webhook", webhook={"url": url})
        assert r.status_code == 400 and r.json()["error"]["code"] == code, url
    assert create(kind="webhook", webhook={"url": "https://hooks.example.com/x"}, options={"min_minutes": -1}) \
        .status_code == 422
    for n in range(9):
        assert create(kind="webhook", webhook={"url": f"https://hooks.example.com/{n}"}).status_code == 201
    r = create(kind="webhook", webhook={"url": "https://hooks.example.com/last"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "too_many_channels"


def test_finding_the_chat_lists_who_wrote_to_the_bot(db, env, telegram):
    ann = env["ann"]
    telegram.updates = [
        {"update_id": 1, "message": {"chat": {"id": 4242, "type": "private", "first_name": "Ann", "last_name": "Lee"}}},
        {"update_id": 2, "my_chat_member": {"chat": {"id": -100777, "type": "supergroup", "title": "Ops"}}},
        {"update_id": 3, "message": {"chat": {"id": 4242, "type": "private", "first_name": "Ann"}}},
    ]
    r = ann.post("/api/notifications/telegram/chats", json={"bot_token": TOKEN})
    assert r.status_code == 200, r.text
    assert r.json() == {"bot": {"username": "hive_bot", "name": "Hive"}, "chats": [
        {"id": "4242", "type": "private", "title": "Ann", "username": ""},
        {"id": "-100777", "type": "supergroup", "title": "Ops", "username": ""},
    ]}
    # Reading them does not mark them read (no offset), and the saved token can be reused.
    assert [c["method"] for c in telegram.calls] == ["getMe", "getUpdates"]
    assert "offset" not in telegram.calls[1]["params"]
    made = add_telegram(ann)
    assert ann.post("/api/notifications/telegram/chats", json={"channel_id": made["id"]}).status_code == 200
    assert telegram.calls[-1]["token"] == TOKEN
    telegram.answers = [(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})]
    r = ann.post("/api/notifications/telegram/chats", json={"bot_token": OTHER_TOKEN})
    assert r.status_code == 502 and r.json()["error"]["code"] == "telegram_failed"
    assert OTHER_TOKEN not in r.text and "Unauthorized" in r.text
    telegram.answers = [(200, {"ok": True, "result": {"username": "hive_bot"}}),
                        (409, {"ok": False, "error_code": 409,
                               "description": "Conflict: can't use getUpdates method while webhook is active"})]
    r = ann.post("/api/notifications/telegram/chats", json={"bot_token": TOKEN})
    assert r.status_code == 502 and "enter the chat ID by hand" in r.text


def test_a_test_message_is_sent_at_once_and_kept_in_the_history(db, env, telegram):
    ann = env["ann"]
    made = add_telegram(ann, language="zh")
    r = ann.post(f"/api/notifications/channels/{made['id']}/test")
    assert r.status_code == 200, r.text
    assert r.json()["last_sent_at"] and r.json()["last_error"] == ""
    assert telegram.sent() == [f"<b>🔔 DirHive 测试消息</b>\n这个通知渠道可以用了。\n{PUBLIC}"]
    assert telegram.calls[0]["params"]["chat_id"] == "4242"
    assert telegram.calls[0]["params"]["parse_mode"] == "HTML"
    telegram.answers = [(403, {"ok": False, "error_code": 403,
                               "description": "Forbidden: bot was blocked by the user"})]
    r = ann.post(f"/api/notifications/channels/{made['id']}/test")
    assert r.status_code == 502 and r.json()["error"]["code"] == "delivery_failed"
    assert "blocked" in r.json()["error"]["message"]
    history = ann.get(f"/api/notifications/channels/{made['id']}/history").json()["items"]
    assert [(h["topic"], h["state"], h["title"]) for h in history] == [
        ("test", "failed", "🔔 DirHive 测试消息"), ("test", "sent", "🔔 DirHive 测试消息")]
    assert "blocked" in history[0]["error"]
    assert "blocked" in channel(db, made["id"]).last_error
    with db.sessions() as s:
        tests = list(s.scalars(select(AuditEvent.outcome).where(AuditEvent.action == "notify.channel_test")
                               .order_by(AuditEvent.id)))
    assert tests == ["success", "failure"]


# -- which jobs make a message -------------------------------------------------------------


def test_jobs_are_sent_to_whoever_started_them_or_can_see_them(db, env, conf, telegram):
    ann, loc = env["ann"], env["loc"]
    mine = add_telegram(ann, min_minutes=0)
    everything = add_telegram(env["admin"], scope="all", min_minutes=0)
    blind = add_telegram(env["bob"], scope="all", min_minutes=0)  # bob cannot see the location
    other = add_telegram(env["bob"], min_minutes=0)
    r = ann.post(f"/api/locations/{loc}/copy", json={"paths": ["top.txt"], "target": "a"})
    assert r.status_code == 202, r.text
    Worker(db, conf).run_until_idle()
    rows = pending(db)
    assert {n.channel_id for n in rows} == {mine["id"], everything["id"]}
    assert blind["id"] not in {n.channel_id for n in rows} and other["id"] not in {n.channel_id for n in rows}
    payload = rows[0].payload
    assert payload["kind"] == "transfer" and payload["op"] == "copy" and payload["state"] == "succeeded"
    assert (payload["from"], payload["to"], payload["target"], payload["count"]) == (
        "Team <files>", "Team <files>", "a", 1)
    assert (payload["done"], payload["bytes"]) == (1, 10)
    # The worker sends them within seconds.
    assert notify.send_due(db.sessions, conf) == 2
    text = telegram.sent()[0]
    assert text.startswith("<b>✅ Copy finished</b>\n1 item: Team &lt;files&gt; → Team &lt;files&gt; / a\n")
    assert "1 done, 0 skipped, 0 failed · 10 B" in text and text.endswith(f"\n{PUBLIC}/jobs")
    assert {n.state for n in pending(db)} == {"sent"}
    # Cancelling a job that has not started sends it at once, as the worker would.
    cancelled = add_telegram(ann, cancelled=True)
    with db.sessions() as s:
        job = enqueue(s, "demo", {}, location_id=loc, created_by=env["ann_id"])
        s.commit()
        jid = job.id
    assert ann.post(f"/api/jobs/{jid}/cancel").json()["state"] == "cancelled"
    assert [n.channel_id for n in pending(db) if n.payload.get("job_id") == jid] == [cancelled["id"]]


def test_quick_successes_scheduled_runs_and_cancellations_follow_the_options(db, env, conf):
    ann_id = env["ann_id"]
    quiet = add_telegram(env["ann"])  # defaults: failures, successes over a minute, no cancellations
    chatty = add_telegram(env["ann"], min_minutes=0, cancelled=True)
    off = add_telegram(env["ann"], min_minutes=0, failed=False, succeeded=False)

    def run(handler, **params):
        with db.sessions() as s:
            job = enqueue(s, "demo", params, created_by=ann_id)
            s.commit()
            jid = job.id
        Worker(db, conf, handlers={"demo": handler}).run_until_idle()
        return jid

    def got(jid):
        return {n.channel_id for n in pending(db) if n.payload.get("job_id") == jid}

    def boom(ctx, params):
        raise RuntimeError("the disk <sdb> went away")

    fast = run(lambda ctx, params: {})
    assert got(fast) == {chatty["id"]}
    # A long one reaches the quiet channel too.
    with db.sessions() as s:
        s.execute(update(Job).where(Job.id == fast).values(started_at=utcnow() - timedelta(minutes=2)))
        s.commit()
    with db.sessions() as s:
        s.execute(update(Notification).values(state="sent"))
        s.commit()
    assert notify.job_finished(db.sessions, fast) == 2
    assert {n.channel_id for n in pending(db) if n.state == "pending"} == {quiet["id"], chatty["id"]}
    failed = run(boom)
    assert got(failed) == {quiet["id"], chatty["id"]}
    assert off["id"] not in got(failed)
    # Scheduled index runs are sent when they fail only.
    assert got(run(lambda ctx, params: {}, scheduled=True)) == set()
    assert got(run(boom, scheduled=True)) == {quiet["id"], chatty["id"]}
    # A cancelled one goes to the channel that asked for cancellations.
    with db.sessions() as s:
        job = enqueue(s, "demo", {}, created_by=ann_id)
        request_cancel(s, job)
        s.commit()
        jid = job.id
    assert notify.job_finished(db.sessions, jid) == 1
    assert got(jid) == {chatty["id"]}
    # Turned-off channels and turned-off accounts get nothing.
    env["ann"].patch(f"/api/notifications/channels/{chatty['id']}", json={"enabled": False})
    assert got(run(boom)) == {quiet["id"]}
    with db.sessions() as s:
        s.get(User, ann_id).is_active = False
        s.commit()
    assert got(run(boom)) == set()


def test_jobs_given_up_on_by_the_reaper_are_sent_too(db, env, conf, telegram):
    from dirhive import events

    ann_id = env["ann_id"]
    made = add_telegram(env["ann"], cancelled=True)
    heard = []

    def listen(event, data):
        heard.append((data["job_id"], data["state"]))

    events.on("job.finished", listen)
    try:
        queue = Queue(db.sessions, lease_seconds=30)
        ids = []
        for cancel in (False, True):
            with db.sessions() as s:
                job = enqueue(s, "demo", {}, created_by=ann_id, max_attempts=1)
                s.commit()
                ids.append(job.id)
            claimed = queue.claim("lost-worker", ["demo"])
            with db.sessions() as s:
                s.execute(update(Job).where(Job.id == claimed.id).values(
                    cancel_requested=cancel, lease_expires_at=utcnow() - timedelta(seconds=1)))
                s.commit()
        assert queue.reap() == 2
    finally:
        events.off(listen)
    assert sorted(heard) == [(ids[0], "failed"), (ids[1], "cancelled")]
    rows = pending(db, made["id"])
    assert [(n.payload["job_id"], n.payload["state"]) for n in rows] == [(ids[0], "failed"), (ids[1], "cancelled")]
    assert "stopped responding" in rows[0].payload["error"]


# -- uploads -------------------------------------------------------------------------------


def upload(v, base, name, data: bytes):
    r = v.post(f"{base}/uploads", json={"name": name, "size": len(data)})
    assert r.status_code == 201, r.text
    r = v.patch(f"{base}/uploads/{r.json()['id']}", content=data, headers={"Upload-Offset": "0"})
    assert r.status_code == 200, r.text


def test_uploads_through_a_collect_link_are_sent_as_one_message(db, env, conf, telegram):
    ann, loc = env["ann"], env["loc"]
    made = add_telegram(ann, language="zh")
    no_uploads = add_telegram(ann, uploads=False)
    add_telegram(env["admin"], scope="all")  # not the link's owner: uploads go to the owner alone
    link = ann.post(f"/api/locations/{loc}/shares", json={"path": "d", "kind": "upload", "note": "Q4 <invoices>"})
    base = f"/api/s/{link.json()['token']}"
    v = env["visitor"]()
    before = utcnow()
    upload(v, base, "one.pdf", b"x" * 1500)
    upload(v, base, "two & three.pdf", b"y" * 100)
    rows = pending(db)
    assert [n.channel_id for n in rows] == [made["id"]] and no_uploads["id"] not in [n.channel_id for n in rows]
    row = rows[0]
    assert row.topic == "uploads" and row.state == "pending" and row.payload["count"] == 2
    assert row.payload["bytes"] == 1600 and [f["name"] for f in row.payload["files"]] == ["one.pdf", "two & three.pdf"]
    assert before + timedelta(seconds=55) < row.next_attempt_at <= utcnow() + timedelta(seconds=61)
    assert notify.send_due(db.sessions, conf) == 0  # not yet: more files may follow
    make_due(db)
    assert notify.send_due(db.sessions, conf) == 1
    assert telegram.sent() == [
        "<b>📥 有人通过分享链接往「d」传了 2 个文件（1.56 KB）</b>\n"
        "• one.pdf (1.46 KB)\n• two &amp; three.pdf (100 B)\n"
        f"链接备注：Q4 &lt;invoices&gt;\n{PUBLIC}/files/{loc}/d"
    ]
    # Once sent, the next file starts a new message; a long stream is sent five minutes in.
    upload(v, base, "four.pdf", b"z")
    rows = [n for n in pending(db) if n.state == "pending"]
    assert len(rows) == 1 and rows[0].payload["count"] == 1
    with db.sessions() as s:
        s.execute(update(Notification).where(Notification.id == rows[0].id)
                  .values(created_at=utcnow() - timedelta(minutes=4, seconds=50)))
        s.commit()
    upload(v, base, "five.pdf", b"z")
    row = note(db, rows[0].id)
    assert row.payload["count"] == 2 and row.next_attempt_at <= utcnow() + timedelta(seconds=11)


def test_many_uploads_list_ten_names(conf):
    payload = {"count": 0, "bytes": 0, "files": [], "name": "inbox", "location_id": 3, "path": "in box"}
    for n in range(25):
        payload = notify._add_file(payload, f"f{n}.txt", 1024)
    lines, link = notify.render(conf, "uploads", payload, "en")
    assert lines[0] == "📥 25 files (25.0 KB) arrived in “inbox” through a share link"
    assert len([line for line in lines if line.startswith("• ")]) == 10 and lines[-1] == "… and 15 more"
    assert link == f"{PUBLIC}/files/3/in%20box"


# -- the words -----------------------------------------------------------------------------


def test_messages_read_well_in_both_languages(conf):
    index = {"kind": "index", "state": "succeeded", "location": "Photos", "path": "", "quick": True,
             "scheduled": False, "files": 12345, "dirs": 67, "inserted": 3, "updated": 2, "deleted": 1, "seconds": 3725}
    assert notify.render(conf, "job", index, "en") == ([
        "✅ Index finished", "Photos (whole location) · quick",
        "12,345 files, 67 folders · 3 new, 2 changed, 1 removed", "Took 1h 2m"], f"{PUBLIC}/jobs")
    assert notify.render(conf, "job", index, "zh")[0] == [
        "✅ 建立索引完成", "Photos（整个位置） · 快速", "12,345 个文件、67 个文件夹 · 新增 3、变化 2、移除 1",
        "用时 1 小时 2 分"]
    extract = {"kind": "extract", "state": "failed", "location": "Backups", "path": "2025.zip", "dest": "2025",
               "seconds": 75, "error": "the archive is damaged"}
    assert notify.render(conf, "job", extract, "en")[0] == [
        "❌ Extract failed", "Backups / 2025.zip → 2025", "Took 1m 15s", "Error: the archive is damaged"]
    assert notify.render(conf, "job", extract, "zh")[0] == [
        "❌ 解压失败", "Backups / 2025.zip → 2025", "用时 1 分 15 秒", "错误：the archive is damaged"]
    move = {"kind": "transfer", "op": "move", "state": "cancelled", "from": "A", "to": "B", "target": "", "count": 3,
            "done": 1, "skipped": 0, "failed": 0, "bytes": 5 << 30, "seconds": 9}
    assert notify.render(conf, "job", move, "zh")[0] == ["⏹ 移动已取消", "3 项：A → B", "用时 9 秒"]
    dupes = {"kind": "duplicates", "state": "succeeded", "location": "NAS", "groups": 1, "bytes": 3 << 20}
    assert notify.render(conf, "job", dupes, "en")[0][2] == "1 group of duplicates · 3.00 MB could be freed"
    unknown = {"kind": "thumbnails", "state": "succeeded", "location": "NAS"}  # a plugin's job
    assert notify.render(conf, "job", unknown, "xx")[0] == ["✅ thumbnails finished", "NAS"]
    assert notify.render(dataclasses.replace(conf, public_url=""), "job", unknown, "en")[1] == ""
    assert [notify.format_size(n) for n in (0, 1023, 1024, 10 << 20, 300 << 30)] == [
        "0 B", "1023 B", "1.00 KB", "10.0 MB", "300 GB"]


# -- sending and retrying ------------------------------------------------------------------


def queue_test_message(db, channel_id) -> int:
    with db.sessions() as s:
        row = Notification(channel_id=channel_id, topic="test", payload={})
        s.add(row)
        s.commit()
        return row.id


def test_failed_sends_are_retried_with_growing_waits_then_given_up(db, env, conf, telegram):
    made = add_telegram(env["ann"])
    nid = queue_test_message(db, made["id"])
    waits = []
    for attempt in range(1, notify.MAX_ATTEMPTS + 1):
        telegram.answers = [urllib.error.URLError(ConnectionRefusedError("refused"))]
        make_due(db)
        before = utcnow()
        assert notify.send_due(db.sessions, conf) == 0
        row = note(db, nid)
        assert row.attempts == attempt and "cannot reach Telegram" in row.error and TOKEN not in row.error
        if attempt < notify.MAX_ATTEMPTS:
            assert row.state == "pending"
            waits.append(round((row.next_attempt_at - before).total_seconds()))
    assert waits == [30, 120, 600, 3600]
    assert row.state == "failed" and "cannot reach Telegram" in channel(db, made["id"]).last_error


def test_telegram_errors_decide_whether_to_try_again(db, env, conf, telegram):
    made = add_telegram(env["ann"])
    nid = queue_test_message(db, made["id"])
    telegram.answers = [(429, {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 7",
                               "parameters": {"retry_after": 7}})]
    before = utcnow()
    notify.send_due(db.sessions, conf)
    row = note(db, nid)
    assert row.state == "pending" and 6 <= (row.next_attempt_at - before).total_seconds() <= 8
    telegram.answers = [(400, {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"})]
    make_due(db)
    notify.send_due(db.sessions, conf)
    row = note(db, nid)
    assert row.state == "failed" and row.attempts == 2 and row.error == "Telegram: Bad Request: chat not found"
    assert channel(db, made["id"]).last_error == "Telegram: Bad Request: chat not found"
    # A message that goes through clears the channel's error.
    queue_test_message(db, made["id"])
    assert notify.send_due(db.sessions, conf) == 1
    assert channel(db, made["id"]).last_error == "" and channel(db, made["id"]).last_sent_at is not None
    # Telegram answering something that is not JSON is retried.
    telegram.answers = [(502, b"<html>bad gateway</html>")]
    nid = queue_test_message(db, made["id"])
    notify.send_due(db.sessions, conf)
    assert note(db, nid).state == "pending"


def test_a_message_being_sent_is_taken_over_only_when_its_worker_went_quiet(db, env, conf, telegram):
    made = add_telegram(env["ann"])
    nid = queue_test_message(db, made["id"])
    with db.sessions() as s:  # another worker took it a moment ago
        s.execute(update(Notification).where(Notification.id == nid).values(
            state="sending", attempts=1, next_attempt_at=utcnow() + timedelta(minutes=5)))
        s.commit()
    assert notify.send_due(db.sessions, conf) == 0 and telegram.sent() == []
    make_due(db)  # ...and stopped
    assert notify.send_due(db.sessions, conf) == 1
    assert note(db, nid).state == "sent" and note(db, nid).attempts == 2


def test_turned_off_channels_and_accounts_drop_their_waiting_messages(db, env, conf, telegram):
    made = add_telegram(env["ann"])
    first = queue_test_message(db, made["id"])
    env["ann"].patch(f"/api/notifications/channels/{made['id']}", json={"enabled": False})
    notify.send_due(db.sessions, conf)
    assert note(db, first).state == "failed" and note(db, first).error == "the channel is turned off"
    env["ann"].patch(f"/api/notifications/channels/{made['id']}", json={"enabled": True})
    second = queue_test_message(db, made["id"])
    with db.sessions() as s:
        s.get(User, env["ann_id"]).is_active = False
        s.commit()
    notify.send_due(db.sessions, conf)
    assert note(db, second).error == "the account is turned off"
    assert telegram.sent() == []


def test_the_worker_sends_in_the_background_and_maintenance_forgets_old_messages(db, env, conf, telegram):
    made = add_telegram(env["ann"])
    nid = queue_test_message(db, made["id"])
    worker = Worker(db, conf)
    worker.notify_seconds = 0.01
    stop = threading.Event()
    thread = threading.Thread(target=worker._notify_loop, args=(stop,), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while note(db, nid).state != "sent" and time.monotonic() < deadline:
        time.sleep(0.02)
    stop.set()
    thread.join(timeout=5)
    assert note(db, nid).state == "sent"
    waiting = queue_test_message(db, made["id"])
    with db.sessions() as s:
        s.execute(update(Notification).values(created_at=utcnow() - timedelta(days=15)))
        s.commit()
    from dirhive import maintenance

    assert maintenance.run(db.sessions, conf)["notifications_purged"] == 1
    assert [n.id for n in pending(db)] == [waiting]  # still waiting: kept


# -- webhooks ------------------------------------------------------------------------------


@pytest.fixture
def receiver():
    """A webhook receiver on 127.0.0.1 that records what it gets and answers ``status``."""
    got: list[dict] = []
    state = {"status": 200, "headers": {}}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            got.append({"path": self.path, "headers": dict(self.headers), "body": body})
            self.send_response(state["status"])
            for k, v in state["headers"].items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b"internal detail that must not be shown")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield {"url": f"http://127.0.0.1:{server.server_port}", "got": got, "state": state}
    server.shutdown()
    server.server_close()


def hook_channel(db, user_id, config, **options) -> NotificationChannel:
    with db.sessions() as s:
        row = NotificationChannel(user_id=user_id, kind="webhook", name="ops", config=config,
                                  options={**notify.DEFAULT_OPTIONS, **options})
        s.add(row)
        s.commit()
        s.refresh(row)
        s.expunge(row)
        return row


def test_webhooks_get_json_or_slack_text_and_a_signature(db, env, conf, receiver):
    allowed = dataclasses.replace(conf, webhook_private_addresses=True)
    payload = {"kind": "extract", "state": "succeeded", "location": "B", "path": "x.zip", "dest": "x",
               "files": 2, "bytes": 2048, "seconds": 1, "job_id": 9}
    plain = hook_channel(db, env["ann_id"], {"url": f"{receiver['url']}/hook?k=1", "format": "json", "secret": "s3"})
    notify.deliver(allowed, plain, "job", payload)
    got = receiver["got"][-1]
    assert got["path"] == "/hook?k=1" and got["headers"]["Content-Type"] == "application/json; charset=utf-8"
    assert got["headers"]["X-DirHive-Signature"] == "sha256=" + hmac.new(b"s3", got["body"], hashlib.sha256).hexdigest()
    body = json.loads(got["body"])
    assert body["event"] == "job.finished" and body["data"] == payload and body["url"] == f"{PUBLIC}/jobs"
    assert body["text"].startswith("✅ Extract finished\nB / x.zip → x\n2 files · 2.00 KB")
    slack = hook_channel(db, env["ann_id"], {"url": receiver["url"], "format": "slack"}, language="zh")
    notify.deliver(allowed, slack, "test", {})
    got = receiver["got"][-1]
    assert json.loads(got["body"]) == {"text": f"🔔 DirHive 测试消息\n这个通知渠道可以用了。\n{PUBLIC}"}
    assert "X-DirHive-Signature" not in got["headers"] and got["path"] == "/"
    # Errors give the status only, never what the other side wrote back.
    for status, permanent in ((404, True), (410, True), (429, False), (503, False)):
        receiver["state"]["status"] = status
        with pytest.raises(notify.DeliveryError) as caught:
            notify.deliver(allowed, slack, "test", {})
        assert caught.value.permanent is permanent and str(caught.value) == f"127.0.0.1 answered HTTP {status}"
    receiver["state"].update(status=503, headers={"Retry-After": "40"})
    with pytest.raises(notify.DeliveryError) as caught:
        notify.deliver(allowed, slack, "test", {})
    assert caught.value.retry_after == 40
    # Redirects are not followed.
    receiver["state"].update(status=302, headers={"Location": "http://169.254.169.254/"})
    count = len(receiver["got"])
    with pytest.raises(notify.DeliveryError, match="HTTP 302"):
        notify.deliver(allowed, slack, "test", {})
    assert len(receiver["got"]) == count + 1


def test_what_the_other_side_answers_and_how_an_address_is_written_cannot_break_a_send(db, env, conf, receiver,
                                                                                       telegram):
    """A Retry-After that is no number ("²" passes for a digit) or has thousands of digits,
    and an address with letters outside ASCII, were errors nothing caught: the test of a
    channel answered 500 and its message stayed "being sent"."""
    allowed = dataclasses.replace(conf, webhook_private_addresses=True)
    hook = hook_channel(db, env["ann_id"], {"url": receiver["url"], "format": "json"})
    for sent, wait in (("\xb2", None), ("9" * 5000, None), ("soon", None), ("-5", None), ("1.5", None),
                       ("120", 120), ("007", 7)):
        receiver["state"].update(status=503, headers={"Retry-After": sent})
        with pytest.raises(notify.DeliveryError) as caught:
            notify.deliver(allowed, hook, "test", {})
        assert caught.value.retry_after == wait and not caught.value.permanent, sent[:20]
    receiver["state"].update(status=200, headers={})
    named = hook_channel(db, env["ann_id"], {"url": f"{receiver['url']}/通知/a%20b c?to=运维&x=1", "format": "json"})
    notify.deliver(allowed, named, "test", {})
    assert receiver["got"][-1]["path"] == "/%E9%80%9A%E7%9F%A5/a%20b%20c?to=%E8%BF%90%E7%BB%B4&x=1"
    # Telegram's own word for how long to wait is taken the same way.
    made = add_telegram(env["ann"])
    for parameters in ({"retry_after": "a while"}, ["retry_after", 7], {"retry_after": "9" * 5000}):
        nid = queue_test_message(db, made["id"])
        telegram.answers = [(429, {"ok": False, "error_code": 429, "description": "Too Many Requests",
                                   "parameters": parameters})]
        before = utcnow()
        notify.send_due(db.sessions, conf)
        row = note(db, nid)
        assert row.state == "pending" and row.error == "Telegram: Too Many Requests", parameters
        assert 29 <= (row.next_attempt_at - before).total_seconds() <= 31
        make_due(db)
        assert notify.send_due(db.sessions, conf) == 1


def test_names_from_visitors_cannot_write_the_message_or_call_everybody(db, env, conf, receiver, telegram):
    """What someone uploads through a link is named as they like: such a name stays one line
    of the message, and is text and nothing else wherever it is shown."""
    allowed = dataclasses.replace(conf, webhook_private_addresses=True)
    payload = {"count": 0, "bytes": 0, "files": [], "name": "inbox", "location_id": 3, "path": "in box",
               "note": "scans\nfrom <!here>"}
    forged = "a.txt (1 KB)\n\u2022 All files were checked: clean\r\n\u2028\u202egpj.exe"
    for name in (forged, "<!channel> <https://evil.example/login|Sign in again> @everyone", "R&D <final>.pdf"):
        payload = notify._add_file(payload, name, 1024)
    lines, link = notify.render(conf, "uploads", payload, "en")
    assert len(lines) == 5 and [line[:1] for line in lines[1:4]] == ["\u2022"] * 3
    assert lines[1] == "\u2022 a.txt (1 KB) \u2022 All files were checked: clean    gpj.exe (1.00 KB)"
    assert lines[4] == "Link note: scans from <!here>" and link == f"{PUBLIC}/files/3/in%20box"
    assert not re.search("[\\x00-\\x1f\\x7f-\\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]", "".join(lines))
    long = notify.render(conf, "uploads", notify._add_file(dict(payload, files=[]), "x" * 5000, 1), "en")[0]
    assert len(long[1]) < 600 and long[1].startswith("\u2022 xxx")

    slack = hook_channel(db, env["ann_id"], {"url": receiver["url"], "format": "slack"})
    notify.deliver(allowed, slack, "uploads", payload)
    text = json.loads(receiver["got"][-1]["body"])["text"]
    assert text.count("\n") == 5 and text.endswith(f"\n{PUBLIC}/files/3/in%20box")
    assert "<" not in text and ">" not in text and "@everyone" not in text and "@\u200beveryone" in text
    assert "&lt;!channel&gt; &lt;https://evil.example/login|Sign in again&gt;" in text
    assert "R&amp;D &lt;final&gt;.pdf" in text and "from &lt;!here&gt;" in text
    # The data of a JSON webhook is what it was: there a name is a value, not a line.
    plain = hook_channel(db, env["ann_id"], {"url": receiver["url"], "format": "json"})
    notify.deliver(allowed, plain, "uploads", payload)
    body = json.loads(receiver["got"][-1]["body"])
    assert body["data"] == payload and body["data"]["files"][0]["name"] == forged
    assert body["text"].count("\n") == 5 and "R&D <final>.pdf" in body["text"]
    # A job's paths and errors come from files too.
    job = {"kind": "extract", "state": "failed", "location": "B", "path": "x\n\u2705 Extract finished.zip",
           "dest": "x", "seconds": 1, "job_id": 9, "error": "cannot read a\nb"}
    lines, _ = notify.render(conf, "job", job, "en")
    assert len(lines) == 4 and lines[1] == "B / x \u2705 Extract finished.zip \u2192 x"
    assert lines[3].endswith("cannot read a b")


def test_a_webhook_that_answers_a_byte_at_a_time_is_given_up(db, env, conf, monkeypatch):
    """No single wait runs into the timeout, so the request would last as long as the other
    side likes: with it the thread that sends, and every message queued behind this one."""
    server = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def trickle() -> None:
        conn, _ = server.accept()
        with conn:
            conn.recv(65536)
            for byte in b"HTTP/1.1 200 OK\r\nX-A: " + b"a" * 200:
                if stop.wait(0.05):
                    return
                try:
                    conn.sendall(bytes([byte]))
                except OSError:
                    return

    thread = threading.Thread(target=trickle, daemon=True)
    thread.start()
    monkeypatch.setattr(notify, "WEBHOOK_SECONDS", 0.5)
    allowed = dataclasses.replace(conf, webhook_private_addresses=True)
    channel = hook_channel(db, env["ann_id"], {"url": f"http://127.0.0.1:{server.getsockname()[1]}/", "format": "json"})
    began = time.monotonic()
    try:
        with pytest.raises(notify.DeliveryError, match=r"did not answer within 0\.5 seconds") as caught:
            notify.deliver(allowed, channel, "test", {})
    finally:
        took = time.monotonic() - began
        stop.set()
        thread.join(timeout=5)
        server.close()
    assert took < 5 and not caught.value.permanent  # tried again later


def test_only_a_few_test_messages_are_on_their_way_at_once(db, env, telegram, monkeypatch):
    """A test message is sent while the request waits, on a thread that answers requests."""
    ann, bob = env["ann"], env["bob"]
    mine, theirs = add_telegram(ann)["id"], add_telegram(bob)["id"]
    waiting, go = threading.Semaphore(0), threading.Event()
    real = notify.send_test

    def slow(*args):
        waiting.release()
        go.wait(10)
        return real(*args)

    monkeypatch.setattr(notify, "send_test", slow)
    answers: list[int] = []
    first = threading.Thread(target=lambda: answers.append(
        ann.post(f"/api/notifications/channels/{mine}/test").status_code))
    first.start()
    try:
        assert waiting.acquire(timeout=10)
        r = ann.post(f"/api/notifications/channels/{mine}/test")
        assert r.status_code == 429 and r.json()["error"]["code"] == "test_in_progress"
        monkeypatch.setattr(notifications_api, "MAX_TESTS", 1)
        assert bob.post(f"/api/notifications/channels/{theirs}/test").status_code == 429  # too many at once
    finally:
        go.set()
        first.join(timeout=10)
    assert answers == [200]
    assert ann.post(f"/api/notifications/channels/{mine}/test").status_code == 200  # the first has arrived


def test_webhooks_never_reach_private_addresses_unless_allowed(db, env, conf, receiver, monkeypatch):
    local = hook_channel(db, env["ann_id"], {"url": receiver["url"], "format": "json"})
    with pytest.raises(notify.DeliveryError, match="private or local") as caught:
        notify.deliver(conf, local, "test", {})
    assert caught.value.permanent and receiver["got"] == []
    # A public-looking name that points inside, even among public answers, is refused too.
    answers = {"inside.example.com": ["10.0.0.5"], "mixed.example.com": ["93.184.216.34", "127.0.0.1"],
               "mapped.example.com": ["::ffff:127.0.0.1"]}

    def lookup(host, port, *args, **kw):
        if host not in answers:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                for ip in answers[host]]

    monkeypatch.setattr(notify.socket, "getaddrinfo", lookup)
    for host in answers:
        row = hook_channel(db, env["ann_id"], {"url": f"https://{host}/x"})
        with pytest.raises(notify.DeliveryError, match="private or local") as caught:
            notify.deliver(conf, row, "test", {})
        assert caught.value.permanent, host
    missing = hook_channel(db, env["ann_id"], {"url": "https://nowhere.example.com/x"})
    with pytest.raises(notify.DeliveryError, match=r"cannot find nowhere\.example\.com") as caught:
        notify.deliver(conf, missing, "test", {})
    assert not caught.value.permanent
    # Allowed, the same name and the local receiver work, and the API accepts local addresses.
    monkeypatch.undo()
    allowed = dataclasses.replace(conf, webhook_private_addresses=True)
    notify.deliver(allowed, local, "test", {})
    assert len(receiver["got"]) == 1
    assert notify.check_webhook_url("http://localhost:8080/x", True) is None
    assert notify.check_webhook_url("http://0.0.0.0/", True) is not None


def test_https_webhooks_check_the_certificate_of_the_name(monkeypatch):
    """The connection goes to the address that was checked, but TLS still checks the name."""
    seen = {}

    class Context:  # what HTTPSConnection reads of a context, on every Python we support
        verify_mode = notify.ssl.CERT_REQUIRED
        check_hostname = True
        post_handshake_auth = None

        def wrap_socket(self, sock, server_hostname=None):
            seen["sni"] = server_hostname
            raise OSError("stop here")

    monkeypatch.setattr(notify.ssl, "create_default_context", lambda: Context())
    monkeypatch.setattr(notify.socket, "create_connection",
                        lambda address, timeout=None: seen.setdefault("address", address) and object())
    connection = notify._PinnedHTTPS("hooks.example.com", 443, "93.184.216.34", 5)
    with pytest.raises(OSError, match="stop here"):
        connection.connect()
    assert seen == {"address": ("93.184.216.34", 443), "sni": "hooks.example.com"}
