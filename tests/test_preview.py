# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Inline viewing, text previews, thumbnails and the limited helper processes."""

import dataclasses
import io
import os
import shutil
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from dirhive import limits, maintenance, preview
from dirhive.api import create_app
from dirhive.jobs import Worker
from dirhive.preview import preview_kind, read_text

from conftest import PASSWORD, add_user

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") is not None


def _png(width=800, height=600, color=(200, 30, 30), mode="RGB") -> bytes:
    out = io.BytesIO()
    Image.new(mode, (width, height), color).save(out, "PNG")
    return out.getvalue()


@pytest.fixture
def media(tmp_path):
    root = tmp_path / "media"
    (root / "pics").mkdir(parents=True)
    (root / "pics" / "red.png").write_bytes(_png())
    (root / "pics" / "tall.png").write_bytes(_png(100, 1000, (0, 0, 255, 128), "RGBA"))
    (root / "pics" / "broken.jpg").write_bytes(b"\xff\xd8\xff\xe0 this is not really a jpeg")
    (root / "pics" / "empty.png").write_bytes(b"")
    (root / "pics" / "page.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>')
    (root / "doc.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
    (root / "notes.txt").write_text("hello\nworld\n")
    (root / "chinese-gbk.txt").write_bytes("中文内容，GBK 编码。".encode("gb18030"))
    (root / "utf16.txt").write_bytes("﻿wide text".encode("utf-16-le"))
    (root / "blob.bin").write_bytes(b"\x00\x01\x02" * 100)
    (root / "README").write_text("read me")
    (root / "song.mp3").write_bytes(b"ID3" + b"\x00" * 100)
    return root


@pytest.fixture
def client(db, settings, media):
    app = create_app(settings, db)
    add_user(db, "admin", admin=True)
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        loc = c.post("/api/locations", json={"name": "media", "root": str(media)}).json()["id"]
        c.post(f"/api/locations/{loc}/index")
        Worker(db, settings).run_until_idle()
        yield c, loc


def test_preview_kinds():
    assert preview_kind("a.JPG", "JPG") == "image"
    assert preview_kind("a.mkv", "mkv") == "video"
    assert preview_kind("a.flac", "flac") == "audio"
    assert preview_kind("a.pdf", "pdf") == "pdf"
    assert preview_kind("a.py", "py") == "text"
    assert preview_kind("README", "") == "text"
    assert preview_kind("a.exe", "exe") is None


def test_entries_say_how_they_can_be_previewed(client):
    c, loc = client
    items = {e["name"]: e for e in c.get(f"/api/locations/{loc}/entries", params={"limit": 50}).json()["items"]}
    assert items["pics"]["preview"] is None
    assert items["doc.pdf"]["preview"] == "pdf"
    assert items["notes.txt"]["preview"] == "text"
    assert items["blob.bin"]["preview"] is None and items["blob.bin"]["thumb"] is None
    assert items["song.mp3"]["thumb"] is None
    pics = c.get(f"/api/locations/{loc}/entries", params={"path": "pics"}).json()["items"]
    thumbs = {e["name"]: e["thumb"] for e in pics}
    assert thumbs == {"broken.jpg": "image", "empty.png": None, "page.svg": None, "red.png": "image",
                      "tall.png": "image"}


def test_inline_view_headers(client):
    c, loc = client
    r = c.get(f"/api/locations/{loc}/download", params={"path": "pics/red.png", "inline": "true"})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.headers["content-disposition"].startswith("inline;")
    assert "sandbox" in r.headers["content-security-policy"]
    svg = c.get(f"/api/locations/{loc}/download", params={"path": "pics/page.svg", "inline": "true"})
    assert svg.headers["content-type"].startswith("image/svg+xml")
    assert "sandbox" in svg.headers["content-security-policy"]
    assert "default-src 'none'" in svg.headers["content-security-policy"]
    pdf = c.get(f"/api/locations/{loc}/download", params={"path": "doc.pdf", "inline": "true"})
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["content-security-policy"] == "frame-ancestors 'self'"
    assert pdf.headers["x-frame-options"] == "SAMEORIGIN"
    # Ranges still work, so video can seek.
    part = c.get(f"/api/locations/{loc}/download", params={"path": "song.mp3", "inline": "true"},
                 headers={"Range": "bytes=0-2"})
    assert part.status_code == 206 and part.content == b"ID3" and part.headers["content-type"] == "audio/mpeg"
    # Other files are always downloads.
    other = c.get(f"/api/locations/{loc}/download", params={"path": "notes.txt", "inline": "true"})
    assert other.headers["content-type"] == "application/octet-stream"
    assert other.headers["content-disposition"].startswith("attachment;")
    plain = c.get(f"/api/locations/{loc}/download", params={"path": "pics/red.png"})
    assert plain.headers["content-disposition"].startswith("attachment;")


def test_text_preview(client, media):
    c, loc = client
    r = c.get(f"/api/locations/{loc}/text", params={"path": "notes.txt"}).json()
    assert r == {"text": "hello\nworld\n", "encoding": "utf-8", "truncated": False, "binary": False, "size": 12}
    gbk = c.get(f"/api/locations/{loc}/text", params={"path": "chinese-gbk.txt"}).json()
    assert gbk["text"] == "中文内容，GBK 编码。" and gbk["encoding"] == "gb18030"
    wide = c.get(f"/api/locations/{loc}/text", params={"path": "utf16.txt"}).json()
    assert wide["text"] == "wide text" and wide["encoding"] == "utf-16-le"
    blob = c.get(f"/api/locations/{loc}/text", params={"path": "blob.bin"}).json()
    assert blob["binary"] and blob["text"] == ""
    assert c.get(f"/api/locations/{loc}/text", params={"path": "pics"}).json()["error"]["code"] == "is_a_directory"
    assert c.get(f"/api/locations/{loc}/text", params={"path": "notes.txt", "limit": 10}).status_code == 422


def test_text_preview_cut_inside_a_character(tmp_path):
    path = tmp_path / "long.txt"
    path.write_text("é" * 3000)  # 2 bytes each
    with open(path, "rb") as f:
        result = read_text(f, 1025)  # cuts the 513th character in half
    assert result.truncated and result.text == "é" * 512 and result.encoding == "utf-8"


def test_image_thumbnails_are_made_once_and_cached(client, settings):
    c, loc = client
    r = c.get(f"/api/locations/{loc}/thumb", params={"path": "pics/red.png"})
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    assert "max-age" in r.headers["cache-control"]
    image = Image.open(io.BytesIO(r.content))
    assert image.size == (320, 240) and image.format == "WEBP"
    tall = Image.open(io.BytesIO(c.get(f"/api/locations/{loc}/thumb", params={"path": "pics/tall.png"}).content))
    assert tall.size == (32, 320) and tall.mode == "RGBA"
    cached = list((settings.data_dir / "thumbs" / str(loc)).rglob("*.webp"))
    assert len(cached) == 2
    before = cached[0].stat().st_mtime_ns
    assert c.get(f"/api/locations/{loc}/thumb", params={"path": "pics/red.png"}).content == r.content
    assert len(list((settings.data_dir / "thumbs" / str(loc)).rglob("*.webp"))) == 2
    assert cached[0].stat().st_mtime_ns == before


def test_thumbnails_waiting_to_be_made_take_no_thread_that_answers_requests(client, media, monkeypatch):
    """A folder of pictures asks for dozens at once, and two are made at a time: the rest
    waited on the threads that answer every request, and nothing else was answered."""
    c, loc = client
    for i in range(60):
        (media / "pics" / f"p{i}.png").write_bytes(b"a picture that takes a while %d" % i)
    making, go, made = threading.Semaphore(0), threading.Event(), []

    def slow(settings, source, fd):
        made.append(fd)
        making.release()
        go.wait(20)
        raise preview.NoThumbnail

    monkeypatch.setattr(preview, "_make", slow)
    answers: list[int] = []

    def thumb(i: int) -> None:
        answers.append(c.get(f"/api/locations/{loc}/thumb", params={"path": f"pics/p{i}.png"}).status_code)

    threads = [threading.Thread(target=thumb, args=(i,)) for i in range(60)]
    for t in threads:
        t.start()
    try:
        assert making.acquire(timeout=10) and making.acquire(timeout=10)  # two are being made
        time.sleep(0.5)  # the others have asked by now
        other = threading.Thread(target=lambda: answers.append(c.get("/api/health").status_code))
        other.start()
        other.join(timeout=5)
        assert not other.is_alive() and answers == [200]
        assert len(made) == 2
    finally:
        go.set()
        for t in threads:
            t.join(timeout=30)
    assert answers == [200] + [404] * 60


def test_a_thumbnail_nobody_waits_for_any_longer_is_not_made(client, media, monkeypatch):
    c, loc = client
    for i in range(6):
        (media / "pics" / f"q{i}.png").write_bytes(b"another picture %d" % i)
    go, made = threading.Event(), []

    def slow(settings, source, fd):
        made.append(fd)
        go.wait(20)
        raise preview.NoThumbnail

    # Long enough for five requests to be waiting at once and a sixth to be answered while
    # they still are, also on a machine that is busy with something else.
    wait = 2.0
    monkeypatch.setattr(preview, "_make", slow)
    monkeypatch.setattr(preview, "THUMB_WAIT", wait)
    monkeypatch.setattr(preview, "THUMB_QUEUE", 5)
    answers: list[tuple[int, str]] = []

    def thumb(i: int) -> None:
        r = c.get(f"/api/locations/{loc}/thumb", params={"path": f"pics/q{i}.png"})
        answers.append((r.status_code, r.json()["error"]["code"]))

    threads = [threading.Thread(target=thumb, args=(i,)) for i in range(5)]
    try:
        for t in threads:
            t.start()
        began = time.monotonic()
        while len(made) < 2 or preview._asked < 5:
            assert time.monotonic() - began < wait, "the five were never waiting at once"
            time.sleep(0.01)
        began = time.monotonic()
        thumb(5)  # five are waiting: the sixth is told at once
        assert answers == [(503, "busy")] and time.monotonic() - began < wait / 2
        for t in threads:
            t.join(timeout=10)
        assert answers == [(503, "busy")] * 6  # none waited longer than it was willing to
    finally:
        go.set()
    deadline = time.monotonic() + 10
    while preview._asked and time.monotonic() < deadline:
        time.sleep(0.01)
    assert preview._asked == 0 and len(made) == 2  # the three that only waited were dropped


def test_a_thumbnail_that_takes_long_is_made_once_and_is_there_for_who_asks_again(client, media, monkeypatch):
    """On a slow machine (the ARM image under emulation) the first picture took longer than a
    request waits for it. The answer was "too many thumbnails are being made", with one, and
    asking again, as it says, had the same picture made a second time next to the first."""
    c, loc = client
    go, started, made = threading.Event(), threading.Semaphore(0), []
    real = preview._make

    def slow(settings, source, fd):
        made.append(fd)
        started.release()
        go.wait(30)
        return real(settings, source, fd)

    monkeypatch.setattr(preview, "_make", slow)
    monkeypatch.setattr(preview, "THUMB_WAIT", 1.0)
    answers: list = []

    def thumb() -> None:
        answers.append(c.get(f"/api/locations/{loc}/thumb", params={"path": "pics/red.png"}))

    try:
        thumb()
        error = answers.pop().json()["error"]
        assert error["code"] == "busy" and "still being made" in error["message"]
        assert started.acquire(timeout=10)

        monkeypatch.setattr(preview, "THUMB_WAIT", 30)
        again = threading.Thread(target=thumb)
        again.start()
        began = time.monotonic()
        while preview._asked < 2:
            assert time.monotonic() - began < 10, "the second request never asked"
            time.sleep(0.01)
        assert not started.acquire(timeout=1.5)  # it waits for the one being made
    finally:
        go.set()
    again.join(timeout=30)
    assert [r.status_code for r in answers] == [200] and len(made) == 1
    assert Image.open(io.BytesIO(answers[0].content)).size == (320, 240)
    deadline = time.monotonic() + 10
    while preview._asked and time.monotonic() < deadline:
        time.sleep(0.01)
    assert preview._asked == 0 and not preview._in_hand


def test_a_changed_file_gets_a_new_thumbnail(client, media):
    c, loc = client
    first = c.get(f"/api/locations/{loc}/thumb", params={"path": "pics/red.png"}).content
    (media / "pics" / "red.png").write_bytes(_png(400, 400, (0, 200, 0)))
    second = c.get(f"/api/locations/{loc}/thumb", params={"path": "pics/red.png"}).content
    assert first != second and Image.open(io.BytesIO(second)).size == (320, 320)


def test_files_without_a_thumbnail(client, settings):
    c, loc = client
    for path in ("pics/broken.jpg", "pics/empty.png", "pics/page.svg", "notes.txt"):
        r = c.get(f"/api/locations/{loc}/thumb", params={"path": path})
        assert r.status_code == 404 and r.json()["error"]["code"] == "no_thumbnail", path
    assert list((settings.data_dir / "thumbs" / str(loc)).rglob("*.fail"))  # broken.jpg is not tried again
    assert c.get(f"/api/locations/{loc}/thumb", params={"path": "nope.png"}).status_code == 404


def _aged(mark, seconds):
    """The mark of a thumbnail that could not be made, as if it were left that long ago."""
    then = time.time() - seconds
    os.utime(mark, (then, then))


def _asking(c, loc, monkeypatch, make):
    """ask() asks for the thumbnail of pics/red.png, which is made by ``make``, and says what
    was answered and how many times making it was tried so far."""
    tries = []

    def counted(*args):
        tries.append(1)
        return make(*args)

    monkeypatch.setattr(preview, "_make", counted)
    return lambda: (c.get(f"/api/locations/{loc}/thumb", params={"path": "pics/red.png"}).status_code, len(tries))


@pytest.mark.parametrize("failure", [limits.LimitExceeded("time"), OSError(12, "Cannot allocate memory")],
                         ids=["out of time", "the helper could not be started"])
def test_a_thumbnail_the_machine_was_too_slow_for_is_tried_again_soon(client, settings, monkeypatch, failure):
    """It was marked like a broken file: no thumbnail for a day. On the ARM image under
    emulation, on a busy host, a picture took 40 seconds where 30 are given."""
    c, loc = client
    real = preview._make

    def too_slow(*args):
        raise failure

    ask = _asking(c, loc, monkeypatch, too_slow)
    assert ask() == (404, 1)
    (mark,) = (settings.data_dir / "thumbs" / str(loc)).rglob("*.fail")
    assert ask() == (404, 1)  # not at once: every look at the folder asks for it
    _aged(mark, 9 * 60)
    assert ask() == (404, 1)
    _aged(mark, 11 * 60)
    assert ask() == (404, 2)  # ten minutes later it is tried
    _aged(mark, 11 * 60)
    assert ask() == (404, 2)  # too slow again: left alone twice as long
    _aged(mark, 21 * 60)
    assert ask() == (404, 3)
    mark.write_bytes(b"40")  # a machine that is always too slow for it: once a day at most
    _aged(mark, 23 * 3600)
    assert ask() == (404, 3)
    _aged(mark, 25 * 3600)
    assert ask() == (404, 4)

    ask = _asking(c, loc, monkeypatch, real)  # the machine has time again
    _aged(mark, 25 * 3600)
    assert ask() == (200, 1) and not mark.exists()


@pytest.mark.parametrize("failure", [preview.NoThumbnail("cannot identify image file"),
                                     limits.LimitExceeded("cpu"), limits.LimitExceeded("output")],
                         ids=["broken", "out of processor time", "too much output"])
def test_a_file_that_has_no_thumbnail_is_asked_about_again_after_a_day(client, settings, monkeypatch, failure):
    c, loc = client
    kinds = [limits.LimitExceeded("time"), failure, failure]

    def fails(*args):
        raise kinds.pop(0)

    ask = _asking(c, loc, monkeypatch, fails)
    assert ask() == (404, 1)  # out of time once, before
    (mark,) = (settings.data_dir / "thumbs" / str(loc)).rglob("*.fail")
    _aged(mark, 11 * 60)
    assert ask() == (404, 2)
    for hours, tried in ((1, 2), (23, 2), (25, 3)):
        _aged(mark, hours * 3600)
        assert ask() == (404, tried), hours


def test_thumbnails_can_be_turned_off(db, settings, media):
    off = dataclasses.replace(settings, thumbnails=False)
    app = create_app(off, db)
    add_user(db, "admin", admin=True)
    with TestClient(app) as c:
        signed_in = c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
        c.headers["X-CSRF-Token"] = signed_in.json()["csrf_token"]
        assert c.get("/api/features").json()["thumbnails"] == []
        loc = c.post("/api/locations", json={"name": "m", "root": str(media)}).json()["id"]
        assert c.get(f"/api/locations/{loc}/thumb", params={"path": "pics/red.png"}).status_code == 404


def test_thumbnail_cleanup(client, settings, db):
    c, loc = client
    c.get(f"/api/locations/{loc}/thumb", params={"path": "pics/red.png"})
    c.get(f"/api/locations/{loc}/thumb", params={"path": "pics/tall.png"})
    files = sorted((settings.data_dir / "thumbs" / str(loc)).rglob("*.webp"))
    old = time.time() - 61 * 86400
    os.utime(files[0], (old, old))
    stray = settings.data_dir / "thumbs" / "9999"
    stray.mkdir()
    assert maintenance.run(db.sessions, settings)["thumbnails_purged"] == 1
    assert not files[0].exists() and files[1].exists() and not stray.exists()
    assert c.delete(f"/api/locations/{loc}").status_code == 204
    assert not (settings.data_dir / "thumbs" / str(loc)).exists()


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg is not installed")
def test_video_thumbnails(client, media):
    c, loc = client
    import subprocess

    for name, seconds in (("clip.mp4", 3), ("short.mp4", 0.2)):
        source = f"testsrc=size=640x360:rate=10:duration={seconds}"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source,
                        "-pix_fmt", "yuv420p", str(media / name)], check=True)
        r = c.get(f"/api/locations/{loc}/thumb", params={"path": name})
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg", name
        assert Image.open(io.BytesIO(r.content)).size == (320, 180)
    assert "video" in c.get("/api/features").json()["thumbnails"]


def test_helpers_run_with_limits(tmp_path):
    ok = limits.run([sys.executable, "-c", "print('hi')"])
    assert ok.returncode == 0 and ok.output == b"hi\n"
    with pytest.raises(limits.LimitExceeded) as e:
        limits.run([sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.5)
    assert e.value.what == "time"
    with pytest.raises(limits.LimitExceeded) as e:
        limits.run([sys.executable, "-c", "import sys; sys.stdout.write('x' * 100000)"], max_output=1000)
    assert e.value.what == "output"
    eat = [sys.executable, "-I", "-m", "dirhive.limits", "--memory", "200", "--cpu", "5", "--",
           sys.executable, "-c", "b = bytearray(400 * 1024 * 1024)"]
    assert limits.run(eat).returncode != 0  # MemoryError
    write = [sys.executable, "-I", "-m", "dirhive.limits", "--memory", "500", "--cpu", "5", "--",
             sys.executable, "-c", f"f = open({str(tmp_path / 'x')!r}, 'wb', buffering=0); f.write(b'data')"]
    # Python ignores SIGXFSZ, so the write fails with an error instead of killing it.
    assert limits.run(write).returncode != 0 and (tmp_path / "x").stat().st_size == 0
    shell = [sys.executable, "-I", "-m", "dirhive.limits", "--memory", "500", "--cpu", "5", "--",
             "sh", "-c", f"echo data > {tmp_path / 'y'}"]
    with pytest.raises(limits.LimitExceeded) as e:
        limits.run(shell)
    assert e.value.what == "file write"
    spin = [sys.executable, "-I", "-m", "dirhive.limits", "--memory", "500", "--cpu", "1", "--",
            sys.executable, "-c", "while True: pass"]
    with pytest.raises(limits.LimitExceeded) as e:
        limits.run(spin, timeout=20)
    assert e.value.what == "cpu"


def test_decompression_bombs_get_no_thumbnail(client, media, settings, db):
    c, loc = client
    Image.new("1", (12000, 12000)).save(media / "bomb.png")  # 144 megapixels, a small file
    r = c.get(f"/api/locations/{loc}/thumb", params={"path": "bomb.png"})
    assert r.status_code == 404
