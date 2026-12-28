# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Settings, read from DIRHIVE_* environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Mapping
from urllib.parse import urlsplit

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _bool(value: str, name: str) -> bool:
    v = value.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    raise ValueError(f"{name} must be true or false, got {value!r}")


def _int(value: str, name: str, minimum: int = 1) -> int:
    try:
        n = int(value)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {value!r}") from None
    if n < minimum:
        raise ValueError(f"{name} must be at least {minimum}, got {n}")
    return n


def parse_concurrency(value: str) -> dict[str, int]:
    """Parse ``kind=N,kind=N``. N=0 turns a job kind off for this worker."""
    limits: dict[str, int] = {}
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        kind, sep, n = item.partition("=")
        if not sep or not kind.strip():
            raise ValueError(f"DIRHIVE_WORKER_CONCURRENCY: {item!r} should look like kind=N")
        limits[kind.strip()] = _int(n.strip(), "DIRHIVE_WORKER_CONCURRENCY", minimum=0)
    return limits


TWO_FACTOR_POLICIES = ("optional", "admins", "all")


def parse_allowed_roots(value: str) -> tuple[Path, ...]:
    """Parse ``/srv:/mnt``: the folders locations must be inside, as real paths."""
    roots: list[Path] = []
    for item in value.split(":"):
        item = item.strip()
        if not item:
            continue
        if not os.path.isabs(item):
            raise ValueError(f"DIRHIVE_ALLOWED_ROOTS: {item!r} is not an absolute path")
        root = Path(os.path.realpath(item))
        if root not in roots:
            roots.append(root)
    return tuple(roots)


def _base_url(value: str, name: str) -> str:
    value = value.strip().rstrip("/")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
        raise ValueError(f"{name} should be an address like https://files.example.com, got {value!r}")
    return value


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    database_url: str
    session_hours: int = 12
    cookie_secure: bool = True
    trust_proxy_headers: bool = False
    job_lease_seconds: int = 60
    login_max_failures: int = 10
    login_window_minutes: int = 15
    two_factor: str = "optional"  # who must use two-step sign-in: optional, admins or all
    worker_concurrency: Mapping[str, int] = field(default_factory=lambda: {"index": 1, "transfer": 2})
    max_upload_bytes: int = 0  # 0 = no limit (the reverse proxy may still have one)
    trash_days: int = 30  # trash older than this is deleted for good; 0 = keep it
    audit_days: int = 0  # audit events older than this are deleted; 0 = keep them all
    job_days: int = 0  # jobs that ended longer ago are deleted, with their events; 0 = keep them all
    upload_expire_hours: int = 24  # unfinished resumable uploads idle this long are dropped
    thumbnails: bool = True
    thumbnail_workers: int = 2  # thumbnails made at once by one server process
    thumbnail_max_pixels: int = 100_000_000  # larger images get no thumbnail
    thumbnail_days: int = 60  # thumbnails not shown for this long are deleted
    ffmpeg: str = "ffmpeg"  # for video thumbnails; "off" turns them off
    sevenzip: str = "7z"  # for 7z, RAR and split archives; "off" turns them off
    archive_timeout_minutes: int = 360  # an extraction running longer is stopped
    full_index_hours: int = 24  # scheduled scans are quick, but one at least this often is full
    public_url: str = ""  # how people reach DirHive, e.g. https://files.example.com, for links in messages
    telegram_api: str = "https://api.telegram.org"  # or a local Bot API server, or a relay
    webhook_private_addresses: bool = False  # let webhooks reach private, loopback and link-local addresses
    webdav: bool = True  # serve WebDAV at /dav/ (signed in with WebDAV passwords, never the account password)
    plugins: tuple[str, ...] = ()  # enabled plugins; "*" enables every installed one
    plugin_env: Mapping[str, str] = field(default_factory=dict)  # DIRHIVE_PLUGIN_* variables
    web_dir: Path | None = None  # built web interface; default: the copy inside the package
    allowed_roots: tuple[Path, ...] = ()  # locations must be inside one of these; () = anywhere
    text_workers: int = 0  # helper processes for one large text job; 0 = half the processors, 1 = none

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        data_dir = Path(env.get("DIRHIVE_DATA_DIR", "./data")).expanduser().resolve()
        url = env.get("DIRHIVE_DATABASE_URL") or f"sqlite:///{data_dir / 'dirhive.db'}"
        kw: dict = {}
        ints = {
            "session_hours": "DIRHIVE_SESSION_HOURS",
            "job_lease_seconds": "DIRHIVE_JOB_LEASE_SECONDS",
            "login_max_failures": "DIRHIVE_LOGIN_MAX_FAILURES",
            "login_window_minutes": "DIRHIVE_LOGIN_WINDOW_MINUTES",
            "upload_expire_hours": "DIRHIVE_UPLOAD_EXPIRE_HOURS",
            "thumbnail_workers": "DIRHIVE_THUMBNAIL_WORKERS",
            "thumbnail_days": "DIRHIVE_THUMBNAIL_DAYS",
            "archive_timeout_minutes": "DIRHIVE_ARCHIVE_TIMEOUT_MINUTES",
            "full_index_hours": "DIRHIVE_FULL_INDEX_HOURS",
        }
        for attr, name in ints.items():
            if env.get(name):
                kw[attr] = _int(env[name], name, minimum=5 if attr == "job_lease_seconds" else 1)
        if env.get("DIRHIVE_TEXT_WORKERS"):
            kw["text_workers"] = _int(env["DIRHIVE_TEXT_WORKERS"], "DIRHIVE_TEXT_WORKERS", 0)
        if env.get("DIRHIVE_TRASH_DAYS"):
            kw["trash_days"] = _int(env["DIRHIVE_TRASH_DAYS"], "DIRHIVE_TRASH_DAYS", 0)
        if env.get("DIRHIVE_AUDIT_DAYS"):
            kw["audit_days"] = _int(env["DIRHIVE_AUDIT_DAYS"], "DIRHIVE_AUDIT_DAYS", 0)
        if env.get("DIRHIVE_JOB_DAYS"):
            kw["job_days"] = _int(env["DIRHIVE_JOB_DAYS"], "DIRHIVE_JOB_DAYS", 0)
        bools = {
            "cookie_secure": "DIRHIVE_COOKIE_SECURE",
            "trust_proxy_headers": "DIRHIVE_TRUST_PROXY_HEADERS",
            "thumbnails": "DIRHIVE_THUMBNAILS",
            "webhook_private_addresses": "DIRHIVE_WEBHOOK_PRIVATE_ADDRESSES",
            "webdav": "DIRHIVE_WEBDAV",
        }
        for attr, name in bools.items():
            if env.get(name):
                kw[attr] = _bool(env[name], name)
        if env.get("DIRHIVE_MAX_UPLOAD_MB"):
            kw["max_upload_bytes"] = _int(env["DIRHIVE_MAX_UPLOAD_MB"], "DIRHIVE_MAX_UPLOAD_MB", 0) * 1024 * 1024
        if env.get("DIRHIVE_THUMBNAIL_MAX_MEGAPIXELS"):
            kw["thumbnail_max_pixels"] = _int(env["DIRHIVE_THUMBNAIL_MAX_MEGAPIXELS"],
                                              "DIRHIVE_THUMBNAIL_MAX_MEGAPIXELS", 1) * 1_000_000
        if env.get("DIRHIVE_TWO_FACTOR"):
            policy = env["DIRHIVE_TWO_FACTOR"].strip().lower()
            if policy not in TWO_FACTOR_POLICIES:
                raise ValueError(f"DIRHIVE_TWO_FACTOR must be one of {', '.join(TWO_FACTOR_POLICIES)}, "
                                 f"got {env['DIRHIVE_TWO_FACTOR']!r}")
            kw["two_factor"] = policy
        for attr, name in (("public_url", "DIRHIVE_PUBLIC_URL"), ("telegram_api", "DIRHIVE_TELEGRAM_API")):
            if env.get(name):
                kw[attr] = _base_url(env[name], name)
        if env.get("DIRHIVE_FFMPEG"):
            kw["ffmpeg"] = env["DIRHIVE_FFMPEG"]
        if env.get("DIRHIVE_7Z"):
            kw["sevenzip"] = env["DIRHIVE_7Z"]
        if env.get("DIRHIVE_WEB_DIR"):
            kw["web_dir"] = Path(env["DIRHIVE_WEB_DIR"]).expanduser().resolve()
        if env.get("DIRHIVE_ALLOWED_ROOTS"):
            kw["allowed_roots"] = parse_allowed_roots(env["DIRHIVE_ALLOWED_ROOTS"])
        if env.get("DIRHIVE_PLUGINS"):
            kw["plugins"] = tuple(n.strip() for n in env["DIRHIVE_PLUGINS"].split(",") if n.strip())
        kw["plugin_env"] = {k: v for k, v in env.items() if k.startswith("DIRHIVE_PLUGIN_")}
        if env.get("DIRHIVE_WORKER_CONCURRENCY"):
            kw["worker_concurrency"] = parse_concurrency(env["DIRHIVE_WORKER_CONCURRENCY"])
        return cls(data_dir=data_dir, database_url=url, **kw)

    def ensure_data_dir(self) -> None:
        """Make the data folder if needed, readable by the server account only: it holds the
        database (password hashes) and thumbnails of every location."""
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
