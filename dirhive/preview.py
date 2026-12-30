# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""What can be previewed, text previews, and cached thumbnails.

Thumbnails are made in limited child processes (see limits.py) from a file the parent
opened, and kept in ``<data dir>/thumbs/<location id>/``, named after the file's path,
inode, size and modification time, so a changed file gets a new one. The worker deletes
thumbnails nobody asked for in ``thumbnail_days``.

A thumbnail that could not be made leaves a mark next to where it would be (``.fail``), and
is not tried again while the mark is fresh. An empty mark is for a file that has none: it
is broken, or too large. A mark that holds a number is for one the machine could not make
just then, that many times in a row: see _retry_seconds.
"""

from __future__ import annotations

import codecs
import hashlib
import importlib.util
import logging
import os
import shutil
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from pathlib import Path

from . import limits
from .paths import new_temp_name

log = logging.getLogger("dirhive.preview")

THUMB_SIZE = 320
THUMB_VERSION = "1"  # change to make every thumbnail again
_FAIL_RETRY_SECONDS = 24 * 3600  # a file that has no thumbnail is asked about again after a day
_SLOW_RETRY_SECONDS = 600  # one the machine was too slow for: sooner, see _retry_seconds

IMAGE = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "jfif": "image/jpeg", "png": "image/png",
         "gif": "image/gif", "webp": "image/webp", "avif": "image/avif", "bmp": "image/bmp",
         "ico": "image/x-icon", "svg": "image/svg+xml"}
# What Pillow reads (it cannot draw SVG; AVIF needs Pillow 11.2+, checked at run time).
THUMB_IMAGE = {"jpg", "jpeg", "jfif", "png", "gif", "webp", "bmp", "ico", "tif", "tiff", "avif"}
VIDEO = {"mp4": "video/mp4", "m4v": "video/mp4", "webm": "video/webm", "mov": "video/quicktime",
         "mkv": "video/x-matroska", "ogv": "video/ogg"}
THUMB_VIDEO = {*VIDEO, "avi", "wmv", "flv", "ts", "m2ts", "mpg", "mpeg", "3gp"}
_DEMUXERS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,asf,flv,mpegts,mpeg,ogg"
AUDIO = {"mp3": "audio/mpeg", "m4a": "audio/mp4", "aac": "audio/aac", "wav": "audio/wav",
         "flac": "audio/flac", "ogg": "audio/ogg", "oga": "audio/ogg", "opus": "audio/ogg"}
PDF = {"pdf": "application/pdf"}
TEXT = {
    "txt", "text", "md", "markdown", "rst", "log", "csv", "tsv", "json", "jsonl", "ndjson",
    "yaml", "yml", "toml", "ini", "conf", "cfg", "properties", "env", "xml", "html", "htm",
    "css", "scss", "less", "js", "mjs", "cjs", "ts", "tsx", "jsx", "vue", "svelte", "py", "rb",
    "go", "rs", "java", "kt", "kts", "scala", "c", "h", "cc", "cpp", "hpp", "cxx", "cs", "swift",
    "php", "pl", "lua", "r", "sh", "bash", "zsh", "fish", "ps1", "bat", "cmd", "sql", "srt",
    "vtt", "ass", "ssa", "nfo", "diff", "patch", "tex", "bib", "gradle", "dockerfile", "make",
    "proto", "graphql", "lock", "gitignore", "editorconfig", "service", "desktop", "m3u", "m3u8",
}
TEXT_NAMES = {"readme", "license", "copying", "makefile", "dockerfile", "changelog", "authors",
              "notice", "todo", "vagrantfile", "procfile", "gemfile"}
INLINE = {**IMAGE, **VIDEO, **AUDIO, **PDF}

TEXT_DEFAULT = 256 * 1024
TEXT_MAX = 2 * 1024 * 1024


def preview_kind(name: str, ext: str) -> str | None:
    """image, video, audio, pdf or text: how the web interface can show the file."""
    ext = ext.lower()
    if ext in IMAGE:
        return "image"
    if ext in VIDEO:
        return "video"
    if ext in AUDIO:
        return "audio"
    if ext in PDF:
        return "pdf"
    if ext in TEXT or (not ext and name.lower().lstrip(".") in TEXT_NAMES):
        return "text"
    return None


# -- text -----------------------------------------------------------------------------


@dataclass
class TextPreview:
    text: str
    encoding: str
    truncated: bool
    binary: bool
    size: int


_BOMS = ((codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF16_LE, "utf-16-le"),
         (codecs.BOM_UTF16_BE, "utf-16-be"))


def read_text(handle, limit: int) -> TextPreview:
    size = os.fstat(handle.fileno()).st_size
    raw = handle.read(limit)
    return decode_text(raw, size)


def decode_text(raw: bytes, size: int) -> TextPreview:
    """``raw`` is the start of a file of ``size`` bytes."""
    truncated = size > len(raw)
    for bom, encoding in _BOMS:
        if raw.startswith(bom):
            body = raw[len(bom):]
            if encoding.startswith("utf-16") and len(body) % 2:
                body = body[:-1]
            return TextPreview(body.decode(encoding.replace("-sig", ""), errors="replace"),
                               encoding.replace("-sig", ""), truncated, False, size)
    if b"\x00" in raw[:8192]:
        return TextPreview("", "", truncated, True, size)
    for encoding in ("utf-8", "gb18030"):
        try:
            return TextPreview(_decode(raw, encoding, truncated), encoding, truncated, False, size)
        except UnicodeDecodeError:
            continue
    text = raw.decode("utf-8", errors="replace")
    binary = text.count("�") > max(16, len(text) // 20)
    return TextPreview("" if binary else text, "" if binary else "utf-8", truncated, binary, size)


def _decode(raw: bytes, encoding: str, truncated: bool) -> str:
    try:
        return raw.decode(encoding)
    except UnicodeDecodeError as exc:
        # The cut may have split the last character.
        if truncated and exc.start >= len(raw) - 4:
            return raw[: exc.start].decode(encoding)
        raise


# -- thumbnails -------------------------------------------------------------------------


class NoThumbnail(Exception):
    pass


class Busy(Exception):
    pass


class StillMaking(Busy):
    """The thumbnail is being made and takes longer than a request waits for it."""


# Thumbnails are made by a few threads of their own (``thumbnail_workers``), one at a time
# each. A request for one that is not made yet asks them for it and waits for the answer,
# which takes none of the threads that answer requests: with a folder of pictures open, those
# would otherwise all be waiting here, and nothing else would be answered meanwhile.
THUMB_WAIT = 20  # seconds a request waits for its thumbnail before it is told to come back
THUMB_QUEUE = 200  # thumbnails asked for and not made yet: the next request is told at once
_makers: ThreadPoolExecutor | None = None
_asked = 0
_in_hand: dict[tuple[int, str], list] = {}  # being made: a lock, and how many hold or wait for it
_makers_lock = threading.Lock()


def ask_thumbnail(settings, location_id: int, adapter, rel: str) -> Future:
    """Has the thumbnail of ``rel`` made when its turn comes: a future of what thumbnail()
    gives. Cancel it when nobody waits any longer. Raises Busy when too many are waiting."""
    global _makers, _asked
    with _makers_lock:
        if _makers is None:
            _makers = ThreadPoolExecutor(max(1, settings.thumbnail_workers), thread_name_prefix="thumbnail")
        if _asked >= THUMB_QUEUE:
            raise Busy()
        _asked += 1
        future = _makers.submit(_make_once, settings, location_id, adapter, rel)
    future.add_done_callback(_answered)
    return future


def _make_once(settings, location_id: int, adapter, rel: str) -> tuple[Path, str]:
    """What a maker thread does. A thumbnail asked for again while it is being made waits
    for that one and finds it made. A request that waited THUMB_WAIT is told to come back,
    and one that did had it made a second time next to the first, on a machine that was
    slow with one."""
    key = (location_id, rel)
    with _makers_lock:
        hand = _in_hand.setdefault(key, [threading.Lock(), 0])
        hand[1] += 1
    try:
        with hand[0]:
            return _thumbnail(settings, location_id, adapter, rel, True)
    finally:
        with _makers_lock:
            hand[1] -= 1
            if not hand[1]:
                del _in_hand[key]


def _answered(_future: Future) -> None:
    global _asked
    with _makers_lock:
        _asked -= 1


def ffmpeg_path(settings) -> str | None:
    if settings.ffmpeg in ("off", "none", ""):
        return None
    return shutil.which(settings.ffmpeg)


def pillow_available() -> bool:
    return importlib.util.find_spec("PIL") is not None


def thumbnail_kinds(settings) -> list[str]:
    if not settings.thumbnails:
        return []
    kinds = []
    if pillow_available():
        kinds.append("image")
    if ffmpeg_path(settings):
        kinds.append("video")
    return kinds


def thumb_dir(settings, location_id: int) -> Path:
    return settings.data_dir / "thumbs" / str(location_id)


def thumb_source(ext: str) -> str | None:
    """image or video: which thumbnailer could handle the file (if the server has it)."""
    ext = ext.lower()
    if ext in THUMB_IMAGE:
        return "image"
    if ext in THUMB_VIDEO:
        return "video"
    return None


def thumbnail(settings, location_id: int, adapter, rel: str) -> tuple[Path, str]:
    """The cached thumbnail of ``rel`` (made now if needed) and its media type. Waits on the
    thread that calls: a request uses cached_thumbnail and ask_thumbnail instead."""
    found = cached_thumbnail(settings, location_id, adapter, rel)
    if found is not None:
        return found
    future = ask_thumbnail(settings, location_id, adapter, rel)
    try:
        return future.result(timeout=THUMB_WAIT)
    except FutureTimeout:
        raise (Busy() if future.cancel() else StillMaking()) from None


def cached_thumbnail(settings, location_id: int, adapter, rel: str) -> tuple[Path, str] | None:
    """The thumbnail of ``rel`` and its media type if it was made before; None when it has
    to be made first (ask_thumbnail)."""
    return _thumbnail(settings, location_id, adapter, rel, False)


def _thumbnail(settings, location_id: int, adapter, rel: str, make: bool) -> tuple[Path, str] | None:
    ext = rel.rsplit("/", 1)[-1].rpartition(".")[2] if "." in rel.rsplit("/", 1)[-1] else ""
    source = thumb_source(ext)
    if source is None or source not in thumbnail_kinds(settings):
        raise NoThumbnail()
    handle = adapter.open_read(rel)
    try:
        st = os.fstat(handle.fileno())
        if st.st_size == 0:
            raise NoThumbnail()
        key = hashlib.sha256(
            f"{rel}\0{st.st_ino}\0{st.st_size}\0{st.st_mtime_ns}\0{THUMB_SIZE}\0{THUMB_VERSION}".encode()
        ).hexdigest()
        folder = thumb_dir(settings, location_id) / key[:2]
        for suffix, media_type in ((".webp", "image/webp"), (".jpg", "image/jpeg")):
            cached = folder / (key + suffix)
            if cached.is_file():
                _touch(cached)
                return cached, media_type
        failed = folder / (key + ".fail")
        try:
            marked = failed.stat().st_mtime
        except FileNotFoundError:
            marked = None
        if marked is not None and time.time() - marked < _retry_seconds(_slow_tries(failed)):
            raise NoThumbnail()
        if not make:
            return None
        try:
            data, suffix, media_type = _make(settings, source, handle.fileno())
        except (NoThumbnail, limits.LimitExceeded, OSError) as exc:
            # Out of time, or the helper could not be started: that says the machine was
            # slow or busy just then, not that the file is broken. Marked like a broken file
            # it had no thumbnail for a day, on a server that was busy for a minute.
            slow = isinstance(exc, OSError) or (isinstance(exc, limits.LimitExceeded) and exc.what == "time")
            tries = _slow_tries(failed) + 1 if slow else 0
            if slow:
                log.warning("no thumbnail for %s:%s for now (%s): it is tried again after %d minutes",
                            location_id, rel, exc, _retry_seconds(tries) // 60)
            else:
                log.info("no thumbnail for %s:%s (%s)", location_id, rel, exc)
            folder.mkdir(parents=True, exist_ok=True)
            failed.write_bytes(str(tries).encode() if slow else b"")
            raise NoThumbnail() from exc
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / (key + suffix)
        temp = folder / new_temp_name()
        temp.write_bytes(data)
        os.replace(temp, target)
        if marked is not None:
            failed.unlink(missing_ok=True)
        return target, media_type
    finally:
        handle.close()


def _slow_tries(mark: Path) -> int:
    """How many times in a row the machine could not make this thumbnail in time: what its
    mark holds. 0 when the mark is that of a file that has none, and when there is no mark."""
    try:
        return max(0, int(mark.read_bytes()[:8] or b"0"))
    except (OSError, ValueError):
        return 0


def _retry_seconds(slow_tries: int) -> int:
    """How long a thumbnail that could not be made is left alone. A file that has none: a
    day. One the machine was too slow for: ten minutes, then twice as long each time it
    happens again, up to a day. A server that was busy for a while has its thumbnails soon
    after; one that is always too slow for a file does not keep trying it."""
    if not slow_tries:
        return _FAIL_RETRY_SECONDS
    return min(_FAIL_RETRY_SECONDS, _SLOW_RETRY_SECONDS * 2 ** min(slow_tries - 1, 16))


def _touch(path: Path) -> None:
    """Mark a thumbnail as used, at most once a day (it is how old ones are found)."""
    try:
        if time.time() - path.stat().st_mtime > 86400:
            os.utime(path)
    except OSError:
        pass


def _make(settings, source: str, fd: int) -> tuple[bytes, str, str]:
    if source == "image":
        result = limits.run(
            [sys.executable, "-I", "-m", "dirhive.thumbnail_child", str(fd), str(THUMB_SIZE),
             str(settings.thumbnail_max_pixels), "1024"],
            pass_fds=(fd,), timeout=30, max_output=4 * 1024 * 1024,
        )
        if result.returncode != 0 or not result.output:
            raise NoThumbnail(result.errors.decode(errors="replace")[-300:])
        return result.output, ".webp", "image/webp"
    ffmpeg = ffmpeg_path(settings)
    if ffmpeg is None:
        raise NoThumbnail("ffmpeg is not available")
    scale = f"scale={THUMB_SIZE}:{THUMB_SIZE}:force_original_aspect_ratio=decrease"
    # Only video containers, read from the open file: playlists and concat lists, which could
    # point ffmpeg at other files, are refused.
    only = ["-format_whitelist", _DEMUXERS, "-protocol_whitelist", "file"]
    for seek in (["-ss", "1"], []):  # a frame after the first second, or the first frame of short clips
        os.lseek(fd, 0, os.SEEK_SET)
        result = limits.run(
            [sys.executable, "-I", "-m", "dirhive.limits", "--memory", "2048", "--cpu", "30", "--",
             ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-threads", "2", *seek, *only,
             "-i", f"/dev/fd/{fd}", "-frames:v", "1", "-vf", scale, "-f", "image2pipe",
             "-c:v", "mjpeg", "-q:v", "5", "-"],
            pass_fds=(fd,), timeout=45, max_output=4 * 1024 * 1024,
        )
        if result.returncode == 0 and result.output:
            return result.output, ".jpg", "image/jpeg"
    raise NoThumbnail(result.errors.decode(errors="replace")[-300:])


def purge_thumbnails(settings, location_ids: set[int]) -> int:
    """Delete thumbnails not used for ``thumbnail_days`` and those of deleted locations."""
    root = settings.data_dir / "thumbs"
    if not root.is_dir():
        return 0
    cutoff = time.time() - settings.thumbnail_days * 86400
    removed = 0
    for location_dir in root.iterdir():
        if not location_dir.is_dir():
            continue
        if not location_dir.name.isdigit() or int(location_dir.name) not in location_ids:
            shutil.rmtree(location_dir, ignore_errors=True)
            continue
        for bucket in location_dir.iterdir():
            if not bucket.is_dir():
                continue
            for item in bucket.iterdir():
                try:
                    if item.stat().st_mtime < cutoff:
                        item.unlink()
                        removed += 1
                except FileNotFoundError:
                    pass
    return removed
