# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""One error format for the whole API:

    {"error": {"code": "not_found", "message": "...", "request_id": "..."}}

Clients branch on ``code``; ``message`` is for people and may change.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DataError
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..paths import PathError
from ..storage.base import StorageError

log = logging.getLogger("dirhive.api")

_STATUS_CODES = {
    400: "bad_request",
    401: "not_authenticated",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "too_large",
    415: "unsupported_media_type",
    422: "invalid_request",
    429: "too_many_requests",
}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def error_response(request: Request, status: int, code: str, message: str, details=None,
                   headers=None) -> JSONResponse:
    body = {"code": code, "message": message,
            "request_id": getattr(request.state, "request_id", "")}
    if details is not None:
        body["details"] = details
    return JSONResponse({"error": body}, status_code=status, headers=headers)


def install(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError):
        return error_response(request, exc.status, exc.code, exc.message, exc.details)

    @app.exception_handler(PathError)
    async def _path_error(request: Request, exc: PathError):
        return error_response(request, 400, exc.code, str(exc))

    @app.exception_handler(StorageError)
    async def _storage_error(request: Request, exc: StorageError):
        # The path is the one in the location. Someone who has only a share link is not
        # told it: it says where the shared folder is, and under which name a file is kept.
        route = getattr(request.scope.get("route"), "path", None) or request.url.path
        visitor = route.startswith("/api/s/")
        return error_response(request, exc.status, exc.code, exc.message,
                              {"path": exc.path} if exc.path and not visitor else None)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        code = _STATUS_CODES.get(exc.status_code, "error")
        message = exc.detail if isinstance(exc.detail, str) else code.replace("_", " ")
        return error_response(request, exc.status_code, code, message,
                              headers=getattr(exc, "headers", None))

    @app.exception_handler(OverflowError)
    async def _too_large_a_number(request: Request, exc: OverflowError):
        # An id of thirty digits passes as an integer, and SQLite then has no place for it.
        log.info("a number in the request was too large (request %s): %s",
                 getattr(request.state, "request_id", ""), exc)
        return error_response(request, 422, "invalid_request", "a number in the request is too large")

    @app.exception_handler(DataError)
    async def _not_for_the_database(request: Request, exc: DataError):
        # PostgreSQL says the same of such a number itself ("bigint out of range", 22003).
        # With no SQLSTATE the driver would not send a value at all: text with a NUL
        # character in it, which PostgreSQL cannot keep and nothing here has a use for.
        state = getattr(exc.orig, "sqlstate", None)
        if state not in ("22003", None):
            raise exc  # anything else the database would not take is an error of ours
        log.info("a value in the request was not one the database takes (request %s): %s",
                 getattr(request.state, "request_id", ""), exc.orig)
        return error_response(request, 422, "invalid_request",
                              "a number in the request is too large" if state else
                              "text in the request has a character that cannot be kept")

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        # Never echo the submitted values back: they may contain passwords.
        details = [{"loc": list(e.get("loc", ())), "message": e.get("msg", "")} for e in exc.errors()]
        return error_response(request, 422, "invalid_request", "the request is not valid", details)

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception):
        log.exception("unhandled error (request %s)", getattr(request.state, "request_id", ""))
        return error_response(request, 500, "internal_error", "something went wrong on the server")
