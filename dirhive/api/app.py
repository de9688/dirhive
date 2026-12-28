# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""The FastAPI application."""

from __future__ import annotations

import re
import uuid
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import __version__, plugins
from ..config import Settings
from ..db import Database
from . import errors
from .deps import LimitBody, Principal, ReleaseSession, principal
from .routes import (archives, audit, auth, bookmarks, duplicates, editor, files, jobs, locations, notifications,
                     preview, search, shares, text, users, webdav)

_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


def create_app(settings: Settings | None = None, db: Database | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.ensure_data_dir()
    db = db or Database(settings.database_url)
    app = FastAPI(
        title="DirHive",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.settings = settings
    app.state.db = db
    # Added first, which makes it the innermost: what it raises reaches whoever reads the
    # body as it is, not wrapped by the middleware around it.
    app.add_middleware(LimitBody)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        sent = request.headers.get("x-request-id", "")
        request.state.request_id = sent if _REQUEST_ID.match(sent) else uuid.uuid4().hex[:16]
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if request.url.path.startswith(("/s/", "/api/s/")):
            # Share links are not for search engines, wherever someone posted one.
            response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        elif request.url.path == "/dav" or request.url.path.startswith("/dav/"):
            response.headers.setdefault("Cache-Control", "private, no-cache")
        elif request.url.path.startswith("/assets/"):
            # Built file names contain a content hash, so they never change.
            response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
        return response

    app.add_middleware(ReleaseSession)
    errors.install(app)
    for module in (auth, users, locations, search, files, editor, preview, archives, duplicates, text, shares,
                   jobs, notifications, bookmarks, audit):
        app.include_router(module.router)
    app.include_router(text.presets_router)

    # HEAD too, here and for the pages below: what many monitoring tools ask with.
    @app.api_route("/api/health", methods=["HEAD"], include_in_schema=False)
    @app.get("/api/health", tags=["meta"])
    def health():
        return {"status": "ok", "version": __version__}

    @app.get("/api/features", tags=["meta"])
    def features(p: Principal = Depends(principal)):
        """What this server can do beyond the basics, for the web interface."""
        from ..archives import formats
        from ..preview import thumbnail_kinds

        return {"thumbnails": thumbnail_kinds(settings), "archives": formats(settings), "webdav": settings.webdav}

    if settings.webdav:
        app.include_router(webdav.router)
    _add_plugins(app, settings, db)

    _serve_web(app, settings.web_dir or Path(__file__).resolve().parent.parent / "web")
    return app


def _add_plugins(app: FastAPI, settings: Settings, db: Database) -> None:
    for p in plugins.load(settings, db):
        for router, public in p.routers:
            # Signed in by default (principal also checks the CSRF header on changes).
            app.include_router(router, prefix=f"/api/plugins/{p.name}", tags=[f"plugin:{p.name}"],
                               dependencies=[] if public else [Depends(principal)])
        if p.static_dir is not None:
            app.mount(f"/plugins/{p.name}", StaticFiles(directory=p.static_dir), name=f"plugin-{p.name}")

    @app.get("/api/plugins", tags=["meta"])
    def plugin_manifest(p: Principal = Depends(principal)):
        return {"items": plugins.manifest(p.user)}


def _serve_web(app: FastAPI, web_dir: Path) -> None:
    """Serve the built web interface, if there is one, with every page going to index.html."""
    index = web_dir / "index.html"
    if not index.is_file():
        return
    if (web_dir / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=web_dir / "assets"), name="assets")
    root = web_dir.resolve()

    @app.api_route("/{page:path}", methods=["GET", "HEAD"], include_in_schema=False)
    def web_page(page: str, request: Request):
        if page in ("api", "plugins", "dav") or page.startswith(("api/", "plugins/", "dav/")):
            if request.method == "HEAD":  # the pages take HEAD; the API is answered as before
                raise StarletteHTTPException(405, headers={"Allow": "GET"})
            raise errors.ApiError(404, "not_found", "no such API endpoint")
        if page and "/" not in page:
            try:
                candidate = (root / page).resolve()
                if candidate.is_file() and root in candidate.parents:
                    return FileResponse(candidate)  # favicon and the like
            except (OSError, ValueError):
                pass  # a name longer than a file's can be, or with a NUL in it: no such file
        return FileResponse(index, headers={"Cache-Control": "no-cache"})
