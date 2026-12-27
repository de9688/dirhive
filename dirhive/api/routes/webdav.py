# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""WebDAV at /dav/ (RFC 4918, classes 1 and 2), to use DirHive as a network drive.

``/dav/`` lists the locations the user can open, by name; ``/dav/<location>/<path>`` is a
file or folder in one. Clients sign in with HTTP Basic: the user name and a WebDAV password
(an API token, normally one made for WebDAV alone), never the account password, so that
two-step sign-in is not bypassed and a lost device's password can be revoked by itself.
Wrong passwords count against limits like those of the sign-in page.

It works as the web interface does: the same access rules (read access to read, write
access to change, and a read-only WebDAV password only reads), the same index updates,
audit log and events. What a client deletes or replaces goes to the trash, except empty
files and the notes systems leave behind (.DS_Store, ._* and the like). Locks are kept in
the database and bind WebDAV clients only. Not offered: listings with Depth: infinity, and
storing arbitrary properties (PROPPATCH is answered; file times are kept, the rest is not).
"""

from __future__ import annotations

import base64
import binascii
import html
import logging
import mimetypes
import os
import re
import uuid
import xml.etree.ElementTree as ET  # nosec B405 - documents with a DTD are refused first (see _parse_xml)
import xml.parsers.expat as expat  # nosec B406 - used to refuse them
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import formatdate, parsedate_to_datetime
from urllib.parse import quote, unquote, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ... import events, index_ops
from ...audit import source_of
from ...models import ApiToken, AuditEvent, DavLock, Grant, Location, TrashItem, User
from ...paths import PathError, normalize
from ...security import token_digest
from ...storage import adapter_for
from ...storage.base import EntryInfo, StorageError
from ...tasks import queue_index
from ...types import utcnow
from ..deps import RANK, access_rank, audit, client_ip
from .locations import file_response

log = logging.getLogger("dirhive.webdav")
router = APIRouter(include_in_schema=False)

PREFIX = "/dav"
METHODS = ("OPTIONS", "PROPFIND", "PROPPATCH", "GET", "HEAD", "PUT", "DELETE", "MKCOL", "COPY", "MOVE",
           "LOCK", "UNLOCK")
_READING = {"GET", "HEAD", "PROPFIND"}
DAV = "DAV:"
MS = "urn:schemas-microsoft-com:"
MAX_XML = 256 * 1024  # request bodies other than PUT are small XML documents
LOCK_DEFAULT_SECONDS = 600
LOCK_MAX_SECONDS = 3600  # a client that went away does not keep a file locked for long
LOCKS_PER_USER = 1000
LISTING_PAGE_MAX = 5000  # entries on the plain HTML page a browser gets for a folder
_UPLOAD_BUFFER = 1024 * 1024
_SEEN_EVERY = timedelta(minutes=5)
_LOCK_TOKEN = re.compile(r"<((?:opaquelocktoken|urn:uuid):[^<>\s]+)>")
# The notes Windows and macOS leave everywhere, by how each begins. Only a file that is one
# counts as one: a file that was merely given such a name is kept like any other.
_JUNK = {
    ".ds_store": (b"\x00\x00\x00\x01Bud1",),
    "thumbs.db": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    "desktop.ini": (b"[", b"\xef\xbb\xbf[", b"\xff\xfe[\x00"),
}
_APPLE_DOUBLE = (b"\x00\x05\x16\x07",)  # the "._name" files macOS keeps beside every file
_JUNK_MAX = 64 * 1024  # they are a few kB
_XML = "application/xml; charset=utf-8"
_LIVE = ("resourcetype", "displayname", "getcontentlength", "getlastmodified", "creationdate", "getetag",
         "getcontenttype", "supportedlock", "lockdiscovery")
_QUOTA = ("quota-available-bytes", "quota-used-bytes")  # only when asked for by name (RFC 4331)
_SUPPORTED_LOCK = "".join(
    f"<D:lockentry><D:lockscope><D:{scope}/></D:lockscope><D:locktype><D:write/></D:locktype></D:lockentry>"
    for scope in ("exclusive", "shared")
)
_STATUS_TEXT = {200: "OK", 403: "Forbidden", 404: "Not Found", 409: "Conflict", 424: "Failed Dependency"}
# Storage error codes -> WebDAV answers.
_STORAGE_STATUS = {
    "not_found": 404, "already_exists": 412, "not_a_directory": 409, "is_a_directory": 405,
    "unsafe_path": 403, "permission_denied": 403, "invalid_move": 403, "invalid_path": 403, "not_a_file": 403,
    "no_space": 507, "unsupported_storage": 502,
}


# What XML 1.0 has no way to write, not even as "&#1;": most control characters.
_NOT_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _esc(text: str) -> str:
    """Text for XML content (attributes go through html.escape with quotes). A file name
    can hold what XML cannot, such as a control character: it is shown as U+FFFD, so that
    one such name does not make a whole listing something no client can read. The address
    of the file is written another way (percent-escaped) and stays exact."""
    return html.escape(_NOT_XML.sub("\ufffd", text), quote=False)


def _listed(entry: EntryInfo) -> bool:
    """Whether a folder's entry is offered: files and folders (links are not followed), and
    those only under names that are UTF-8. A name that is not cannot be written in an
    address or in XML and is refused in every path; the index leaves such files out too.
    One of them must not keep the folder it is in from being listed."""
    if entry.kind not in ("file", "dir"):
        return False
    try:
        entry.name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class DavError(Exception):
    """An answer other than success. ``condition`` names a DAV: precondition (RFC 4918 16)."""

    def __init__(self, status: int, message: str = "", *, condition: str | None = None,
                 href: str | None = None, headers: dict[str, str] | None = None):
        super().__init__(message or str(status))
        self.status = status
        self.message = message
        self.condition = condition
        self.href = href
        self.headers = headers or {}

    def response(self) -> Response:
        if self.condition:
            inner = f"<D:href>{_esc(self.href)}</D:href>" if self.href else ""
            body = (f'<?xml version="1.0" encoding="utf-8"?>\n<D:error xmlns:D="DAV:">'
                    f"<D:{self.condition}>{inner}</D:{self.condition}></D:error>")
            return Response(body, self.status, self.headers, media_type=_XML)
        text = f"{self.message}\n" if self.message else ""
        return Response(text, self.status, self.headers, media_type="text/plain; charset=utf-8")


def _unauthorized() -> DavError:
    return DavError(401, "sign in with your user name and a WebDAV password",
                    headers={"WWW-Authenticate": 'Basic realm="DirHive", charset="UTF-8"'})


@dataclass
class Caller:
    user: User
    token: ApiToken

    @property
    def writable(self) -> bool:
        return self.token.scope != "dav_read"


@dataclass
class Target:
    location: Location | None  # None: the top level, which lists the locations
    rel: str = ""  # the path inside the location
    rank: int = 0  # what the caller may do there (a read-only password caps it at read)


@dataclass
class Call:
    request: Request
    s: Session
    caller: Caller
    target: Target
    body: bytes = b""


@dataclass
class Resource:
    """One entry of a PROPFIND answer."""

    href: str
    name: str
    folder: bool
    info: EntryInfo | None = None
    locks: tuple[DavLock, ...] = ()
    adapter: object | None = None  # for quota properties
    location_name: str | None = None


# -- the endpoint -----------------------------------------------------------------------


def options_response() -> Response:
    return Response(status_code=200, headers={
        "DAV": "1, 2", "MS-Author-Via": "DAV", "Allow": ", ".join(METHODS), "Accept-Ranges": "bytes",
    })


@router.api_route("/", methods=["OPTIONS"])
def server_options():
    """Windows asks the server root what it supports before it maps a drive."""
    return options_response()


@router.api_route(PREFIX, methods=list(METHODS))
@router.api_route(PREFIX + "/{rest:path}", methods=list(METHODS))
async def webdav(request: Request):
    if request.method == "OPTIONS":
        return options_response()  # clients ask before they sign in
    s = request.app.state.db.sessions()
    try:
        return await _handle(request, s)
    except DavError as exc:
        return exc.response()
    except PathError as exc:
        return DavError(403, str(exc)).response()
    except StorageError as exc:
        return _storage_failure(exc).response()
    finally:
        await run_in_threadpool(s.close)


async def _handle(request: Request, s: Session) -> Response:
    caller = await run_in_threadpool(_authenticate, request, s)
    reading = request.method in _READING
    target = await run_in_threadpool(_resolve, s, caller, request.scope["path"], reading)
    call = Call(request, s, caller, target)
    if request.method == "PUT":
        return await _put(call)
    call.body = await _read_body(request)
    return await run_in_threadpool(_HANDLERS[request.method], call)


async def _read_body(request: Request) -> bytes:
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_XML:
            raise DavError(413, "the request body is too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _storage_failure(exc: StorageError) -> DavError:
    status = _STORAGE_STATUS.get(exc.code, 500)
    if status == 500:
        log.warning("WebDAV storage error: %s", exc)
    return DavError(status, exc.message)


# -- signing in ---------------------------------------------------------------------------


def _authenticate(request: Request, s: Session) -> Caller:
    settings = request.app.state.settings
    header = request.headers.get("authorization", "")
    if header[:6].lower() != "basic ":
        raise _unauthorized()  # clients first try without, then ask for the password
    try:
        decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        raise _unauthorized() from None
    username, sep, password = decoded.partition(":")
    username = username.strip().lower()[:64]
    if not sep or not username or not password:
        raise _unauthorized()
    # The same kind of limits as the sign-in page, counted apart from it. A blocked attempt
    # is not written down: clients repeat every request, and the log would fill up.
    source = source_of(client_ip(request))  # the addresses of one IPv6 network count as one
    since = utcnow() - timedelta(minutes=settings.login_window_minutes)
    failed = select(func.count()).select_from(AuditEvent).where(
        AuditEvent.action == "dav.login", AuditEvent.outcome == "failure", AuditEvent.created_at >= since,
    )
    limit = settings.login_max_failures
    if (s.scalar(failed.where(AuditEvent.username == username, AuditEvent.source == source)) >= limit
            or s.scalar(failed.where(AuditEvent.source == source)) >= limit * 5
            or s.scalar(failed.where(AuditEvent.username == username)) >= limit * 10):
        raise DavError(429, "too many wrong passwords; try again later",
                       headers={"Retry-After": str(settings.login_window_minutes * 60)})
    now = utcnow()
    row = s.execute(
        select(ApiToken, User).join(User, ApiToken.user_id == User.id)
        .where(ApiToken.token_hash == token_digest(password))
    ).first()
    if (row is None or row[1].username != username or not row[1].is_active or row[0].revoked_at is not None
            or (row[0].expires_at is not None and row[0].expires_at <= now)):
        audit(request, s, "dav.login", username=username, outcome="failure")
        s.commit()
        raise _unauthorized()
    token, user = row
    # Like API tokens, WebDAV passwords keep working while a user still has to turn on a
    # required two-step sign-in: they are made only from a signed-in browser, never the
    # account password, so they do not get around it.
    if token.last_used_at is None or now - token.last_used_at > _SEEN_EVERY:
        token.last_used_at = now
        s.commit()
    return Caller(user, token)


# -- paths ----------------------------------------------------------------------------------


def _visible_locations(s: Session, user: User) -> list[Location]:
    query = select(Location).where(Location.enabled.is_(True)).order_by(Location.name)
    if not user.is_admin:
        query = query.join(Grant, (Grant.location_id == Location.id) & (Grant.user_id == user.id))
    # A name with a slash cannot be one segment of an address.
    return [loc for loc in s.scalars(query) if "/" not in loc.name and loc.name not in (".", "..")]


def _resolve(s: Session, caller: Caller, path: str, reading: bool) -> Target:
    """``/dav/<location>/<path>`` -> where it is and what the caller may do there."""
    parts = [p for p in path[len(PREFIX):].split("/") if p]
    if not parts:
        return Target(None, "", RANK["read"])
    location = s.scalar(select(Location).where(Location.name == parts[0]))
    rank = access_rank(s, caller.user, location.id) if location is not None else 0
    if location is None or not location.enabled or rank == 0:
        raise DavError(404, "not found")  # as if it did not exist
    try:
        rel = normalize("/".join(parts[1:]))
    except PathError as exc:
        # DirHive's own folder and the names of files being written are not shown.
        raise DavError(404 if reading else 403, str(exc)) from None
    if not caller.writable:
        rank = min(rank, RANK["read"])
    return Target(location, rel, rank)


def _href(location_name: str | None, rel: str = "", folder: bool = False) -> str:
    if location_name is None:
        return PREFIX + "/"
    parts = [PREFIX, quote(location_name, safe="")]
    parts += [quote(part, safe="") for part in rel.split("/") if part]
    return "/".join(parts) + ("/" if folder else "")


def _destination(call: Call) -> Target:
    raw = call.request.headers.get("destination", "")
    if not raw:
        raise DavError(400, "the Destination header is missing")
    path = unquote(urlsplit(raw).path)
    if path != PREFIX and not path.startswith(PREFIX + "/"):
        raise DavError(502, "the destination is not on this WebDAV server")
    target = _resolve(call.s, call.caller, path, reading=False)
    if target.location is None or not target.rel:
        raise DavError(403, "the destination must be inside a location")
    if target.rank < RANK["write"]:
        raise DavError(403, "you can only read at the destination")
    return target


def _need_write(target: Target) -> None:
    if target.location is None:
        raise DavError(403, "the top level lists the locations; it cannot be changed")
    if target.rank < RANK["write"]:
        raise DavError(403, "you can only read here")


def _stat(adapter, rel: str) -> EntryInfo:
    """The file or folder at ``rel``; links and other special files count as missing."""
    try:
        info = adapter.stat(rel)
    except StorageError as exc:
        if exc.code in ("not_found", "not_a_directory", "unsafe_path"):
            raise DavError(404, "not found") from None
        raise
    if info.kind not in ("file", "dir"):
        raise DavError(404, "not found")
    return info


def _stat_or_none(adapter, rel: str) -> EntryInfo | None:
    try:
        return _stat(adapter, rel)
    except DavError:
        return None


def _need_folder(adapter, rel: str) -> None:
    """The folder something new goes in must exist (else 409, RFC 4918 9.7.1)."""
    info = _stat_or_none(adapter, rel)
    if info is None or info.kind != "dir":
        raise DavError(409, "the folder it goes in does not exist")


# -- locks --------------------------------------------------------------------------------


def _active_locks(s: Session, location_id: int) -> list[DavLock]:
    return list(s.scalars(select(DavLock).where(DavLock.location_id == location_id,
                                                DavLock.expires_at > utcnow())))


def _covers(lock: DavLock, path: str) -> bool:
    """Does the lock apply to ``path``?"""
    return lock.path == path or (lock.infinite and (lock.path == "" or path.startswith(lock.path + "/")))


def _below(lock: DavLock, path: str) -> bool:
    """Is the lock on ``path`` or on something inside it?"""
    return path == "" or lock.path == path or lock.path.startswith(path + "/")


def _submitted(request: Request) -> set[str]:
    # The If header can say much more (RFC 4918 10.4); the lock tokens in it are what count here.
    return set(_LOCK_TOKEN.findall(request.headers.get("if", "")))


def _check_locks(call: Call, target: Target, *, deep: bool = False, members: bool = False) -> None:
    """423 unless the caller sent the token of every lock that protects ``target``: its own,
    with ``deep`` also those inside it, and with ``members`` a lock on its folder, whose
    contents change when an entry is added or taken away."""
    tokens = _submitted(call.request)
    parent = index_ops.parent_of(target.rel) if target.rel else None
    for lock in _active_locks(call.s, target.location.id):
        hit = (_covers(lock, target.rel) or (deep and _below(lock, target.rel))
               or (members and parent is not None and _covers(lock, parent)))
        if hit and not (lock.token in tokens and lock.user_id == call.caller.user.id):
            raise DavError(423, "locked", condition="lock-token-submitted",
                           href=_href(target.location.name, lock.path))


def _drop_locks(s: Session, location_id: int, path: str) -> None:
    """Locks end with what they protect (deleted or moved away)."""
    where = [DavLock.location_id == location_id]
    if path:
        where.append(or_(DavLock.path == path, DavLock.path.startswith(path + "/", autoescape=True)))
    s.execute(delete(DavLock).where(*where))


def _timeout(header: str | None) -> int:
    for part in (header or "").split(","):
        part = part.strip().lower()
        if part == "infinite":
            return LOCK_MAX_SECONDS
        if part.startswith("second-") and part[7:].isdigit():
            return max(1, min(int(part[7:]), LOCK_MAX_SECONDS))
    return LOCK_DEFAULT_SECONDS


def _activelock(lock: DavLock, root: str) -> str:
    remaining = max(0, round((lock.expires_at - utcnow()).total_seconds()))
    owner = f"<D:owner>{lock.owner}</D:owner>" if lock.owner else ""
    return (
        "<D:activelock><D:locktype><D:write/></D:locktype>"
        f"<D:lockscope><D:{'exclusive' if lock.exclusive else 'shared'}/></D:lockscope>"
        f"<D:depth>{'infinity' if lock.infinite else '0'}</D:depth>{owner}"
        f"<D:timeout>Second-{remaining}</D:timeout>"
        f"<D:locktoken><D:href>{_esc(lock.token)}</D:href></D:locktoken>"
        f"<D:lockroot><D:href>{_esc(root)}</D:href></D:lockroot></D:activelock>"
    )


def _owner_xml(element: ET.Element | None) -> str:
    """The <owner> a client sent, to give back as it was (it is the client's note)."""
    if element is None:
        return ""
    text = _esc(element.text or "") + "".join(ET.tostring(child, encoding="unicode") for child in element)
    return text if len(text) <= 4096 else ""


# -- XML ------------------------------------------------------------------------------------


def _parse_xml(body: bytes) -> ET.Element | None:
    if not body.strip():
        return None
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        raise DavError(400, "XML request bodies must be UTF-8") from None
    # No document type: with one come entities, which can be made to grow without end. The
    # parser is asked, since it is the one that knows a declaration when it meets it: the
    # letters "<!DOCTYPE" are not in a document it reads as UTF-16, which bytes that pass
    # for UTF-8 can be. It stops at the declaration, before anything in it is looked at.
    look = expat.ParserCreate()
    look.StartDoctypeDeclHandler = _no_doctype
    try:
        look.Parse(body, True)
    except _HasDoctype:
        raise DavError(400, "XML with a document type declaration is not accepted") from None
    except expat.ExpatError:
        raise DavError(400, "the request body is not valid XML") from None
    try:
        return ET.fromstring(body)  # nosec B314 - without a DTD there are no entities to expand
    except ET.ParseError:
        raise DavError(400, "the request body is not valid XML") from None


class _HasDoctype(Exception):
    pass


def _no_doctype(*_declaration) -> None:
    raise _HasDoctype


def _name_of(tag: str) -> tuple[str, str]:
    """'{DAV:}getetag' -> ('DAV:', 'getetag')."""
    if tag.startswith("{"):
        ns, _, name = tag[1:].partition("}")
        return ns, name
    return "", tag


def _tag(ns: str, name: str, inner: str | None = None) -> str:
    if ns == DAV:
        opening = closing = f"D:{name}"
    elif ns:
        opening, closing = f'X:{name} xmlns:X="{html.escape(ns)}"', f"X:{name}"
    else:
        opening, closing = f'{name} xmlns=""', name
    return f"<{opening}/>" if not inner else f"<{opening}>{inner}</{closing}>"


def _propstat(props: list[str], status: int) -> str:
    return (f"<D:propstat><D:prop>{''.join(props)}</D:prop>"
            f"<D:status>HTTP/1.1 {status} {_STATUS_TEXT[status]}</D:status></D:propstat>")


def _multistatus(parts: Iterable[str]) -> Iterator[bytes]:
    yield b'<?xml version="1.0" encoding="utf-8"?>\n<D:multistatus xmlns:D="DAV:">'
    for part in parts:
        yield part.encode("utf-8")
    yield b"</D:multistatus>"


# -- properties -----------------------------------------------------------------------------


def _etag(info: EntryInfo) -> str:
    # The same as downloads send (locations.file_response), so caches agree.
    return f'"{info.inode:x}-{info.size:x}-{info.mtime_ns:x}"'


def _live(res: Resource, name: str) -> str | None:
    """A DAV: property's XML content, or None if the resource has no such property."""
    if name == "resourcetype":
        return "<D:collection/>" if res.folder else ""
    if name == "displayname":
        return _esc(res.name)
    if name == "supportedlock":
        return _SUPPORTED_LOCK
    if name == "lockdiscovery":
        return "".join(_activelock(lock, _lock_root(res, lock)) for lock in res.locks)
    info = res.info
    if info is None:
        return None
    if name == "getlastmodified":
        return formatdate(info.mtime_ns / 1e9, usegmt=True)
    if name == "creationdate":
        # Linux keeps no creation time that can be read here; this is never later than the change.
        return datetime.fromtimestamp(info.mtime_ns / 1e9, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if name == "getetag":
        return _esc(_etag(info))
    if res.folder:
        return None
    if name == "getcontentlength":
        return str(info.size)
    if name == "getcontenttype":
        return _esc(mimetypes.guess_type(info.name)[0] or "application/octet-stream")
    return None


def _lock_root(res: Resource, lock: DavLock) -> str:
    if res.info is not None and lock.path == res.info.path:
        return res.href
    return _href(res.location_name, lock.path, folder=True)  # a folder above, locked with all inside


def _quota(res: Resource, name: str) -> str | None:
    if not res.folder or res.adapter is None or res.info is None:
        return None
    space = res.adapter.disk_space(res.info.path)
    if space is None:
        return None
    total, free = space
    return str(free) if name == "quota-available-bytes" else str(max(0, total - free))


def _response(res: Resource, mode: str, names: list[tuple[str, str]]) -> str:
    found: list[str] = []
    missing: list[str] = []
    if mode == "propname":
        found = [_tag(DAV, n) for n in _LIVE if _live(res, n) is not None]
    elif mode == "allprop":
        for n in _LIVE:
            value = _live(res, n)
            if value is not None:
                found.append(_tag(DAV, n, value))
    else:
        for ns, n in names:
            value = None
            if ns == DAV:
                value = _live(res, n) if n in _LIVE else _quota(res, n) if n in _QUOTA else None
            if value is None:
                missing.append(_tag(ns, n))
            else:
                found.append(_tag(ns, n, value))
    out = f"<D:response><D:href>{_esc(res.href)}</D:href>"
    if found:
        out += _propstat(found, 200)
    if missing:
        out += _propstat(missing, 404)
    return out + "</D:response>"


def _propfind_request(body: bytes) -> tuple[str, list[tuple[str, str]]]:
    root = _parse_xml(body)
    if root is None:
        return "allprop", []  # an empty body asks for everything
    if root.tag != f"{{{DAV}}}propfind":
        raise DavError(400, "expected a propfind element")
    for child in root:
        if child.tag == f"{{{DAV}}}allprop":
            return "allprop", []
        if child.tag == f"{{{DAV}}}propname":
            return "propname", []
        if child.tag == f"{{{DAV}}}prop":
            return "prop", [_name_of(el.tag) for el in child]
    raise DavError(400, "a propfind needs prop, allprop or propname")


# -- methods --------------------------------------------------------------------------------


def _propfind(call: Call) -> Response:
    # Depth: infinity would walk whole trees in one answer; RFC 4918 lets servers refuse it.
    # Without the header we answer as for 1, which is what clients that leave it out expect.
    depth = call.request.headers.get("depth", "1").strip().lower()
    if depth not in ("0", "1"):
        raise DavError(403, "listings go one level at a time", condition="propfind-finite-depth")
    mode, names = _propfind_request(call.body)
    target = call.target
    if target.location is None:
        items = [Resource(_href(None), "DirHive", True)]
        if depth == "1":
            for loc in _visible_locations(call.s, call.caller.user):
                adapter = adapter_for(loc)
                try:
                    info = adapter.stat("")
                except StorageError:
                    continue  # its disk is not there; the web interface says so
                locks = tuple(lock for lock in _active_locks(call.s, loc.id) if _covers(lock, ""))
                items.append(Resource(_href(loc.name, "", True), loc.name, True, info, locks, adapter, loc.name))
        parts = [_response(res, mode, names) for res in items]
        return Response(b"".join(_multistatus(parts)), 207, media_type=_XML)
    location = target.location
    adapter = adapter_for(location)
    info = _stat(adapter, target.rel)
    locks = _active_locks(call.s, location.id)

    def resource(entry: EntryInfo) -> Resource:
        folder = entry.kind == "dir"
        name = entry.name or location.name
        return Resource(_href(location.name, entry.path, folder), name, folder, entry,
                        tuple(lock for lock in locks if _covers(lock, entry.path)), adapter, location.name)

    first = resource(info)
    if depth == "0" or info.kind != "dir":
        return Response(b"".join(_multistatus([_response(first, mode, names)])), 207, media_type=_XML)

    def listing() -> Iterator[str]:
        yield _response(first, mode, names)
        try:
            for entry in adapter.list_dir(target.rel):
                if _listed(entry):
                    yield _response(resource(entry), mode, names)
        except StorageError as exc:
            log.warning("WebDAV listing of %s:%s stopped: %s", location.id, target.rel, exc)

    # Streamed, so that a folder with many files does not have to fit in memory first.
    return StreamingResponse(_multistatus(listing()), status_code=207, media_type=_XML)


def _folder_page(title: str, rows: list[tuple[str, str]]) -> Response:
    items = "".join(f'<li><a href="{html.escape(href)}">{html.escape(label)}</a></li>' for label, href in rows)
    body = (f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title></head>'
            f"<body><h1>{html.escape(title)}</h1><ul>{items}</ul>"
            "<p>DirHive WebDAV: connect a WebDAV client to this address.</p></body></html>")
    return Response(body, media_type="text/html; charset=utf-8",
                    headers={"Content-Security-Policy": "default-src 'none'"})


def _get(call: Call) -> Response:
    target = call.target
    if target.location is None:
        rows = [(f"{loc.name}/", _href(loc.name, "", True)) for loc in _visible_locations(call.s, call.caller.user)]
        return _folder_page("DirHive", rows)
    adapter = adapter_for(target.location)
    info = _stat(adapter, target.rel)
    if info.kind == "dir":
        up = _href(target.location.name, index_ops.parent_of(target.rel), True) if target.rel else _href(None)
        rows = [("../", up)]
        for entry in adapter.list_dir(target.rel):
            if _listed(entry):
                folder = entry.kind == "dir"
                rows.append((entry.name + ("/" if folder else ""), _href(target.location.name, entry.path, folder)))
                if len(rows) > LISTING_PAGE_MAX:
                    rows.append(("…", up))
                    break
        return _folder_page(f"{target.location.name}/{target.rel}", rows)
    if call.request.method == "HEAD":
        return Response(status_code=200, headers={
            "Content-Length": str(info.size), "ETag": _etag(info), "Accept-Ranges": "bytes",
            "Last-Modified": formatdate(info.mtime_ns / 1e9, usegmt=True),
            "Content-Type": "application/octet-stream",
        })
    return file_response(call.request, adapter, target.rel)


def _disposable(adapter, rel: str, info: EntryInfo) -> bool:
    """Replaced or deleted for good rather than kept in the trash: empty files (clients make
    them to hold a name before they write) and the notes Windows and macOS leave everywhere."""
    if info.kind != "file":
        return False
    if info.size == 0:
        return True
    name = info.name.casefold()
    starts = _JUNK.get(name) or (_APPLE_DOUBLE if name.startswith("._") else None)
    if starts is None or info.size > _JUNK_MAX:
        return False
    try:
        with adapter.open_read(rel) as fh:
            return fh.read(16).startswith(starts)
    except StorageError:
        return False


def _take_away(call: Call, location: Location, adapter, rel: str, info: EntryInfo) -> bool:
    """Move ``rel`` to the trash (True), or delete it if it is disposable (False)."""
    user_id = call.caller.user.id
    if _disposable(adapter, rel, info):
        # Only the file that was looked at: what took its name since is not disposable.
        if adapter.remove_file(rel, info):
            index_ops.record_removed(call.s, location.id, rel)
            call.s.commit()
            events.emit("file.removed", location_id=location.id, path=rel, user_id=user_id, trashed=False)
            return False
        info = _stat(adapter, rel)
    trash_path = adapter.move_to_trash(rel)
    now = utcnow()  # also of the share links that lose it: restoring finds them by it
    size, files, _ = index_ops.record_removed(call.s, location.id, rel, when=now)
    call.s.add(TrashItem(location_id=location.id, original_path=rel, trash_path=trash_path, kind=info.kind,
                         size=size, files=files, deleted_by=user_id, deleted_at=now))
    call.s.commit()
    events.emit("file.removed", location_id=location.id, path=rel, user_id=user_id, trashed=True)
    return True


def _audit_path(call: Call, action: str, location: Location, rel: str, **details) -> None:
    audit(call.request, call.s, action, call.caller.user, target_type="path", target_id=f"{location.id}:{rel}",
          details={**details, "via": "webdav"})


async def _put(call: Call) -> Response:
    target = call.target
    _need_write(target)
    if not target.rel:
        raise DavError(405, "a location is a folder")
    request = call.request
    limit = request.app.state.settings.max_upload_bytes
    for header in ("content-length", "x-expected-entity-length"):  # the second: macOS, sending in chunks
        declared = request.headers.get(header, "")
        if limit and declared.isdigit() and int(declared) > limit:
            raise DavError(413, f"uploads are limited to {limit} bytes")
    location = target.location
    adapter = adapter_for(location)

    def prepare():
        _need_folder(adapter, index_ops.parent_of(target.rel))
        try:
            existing = adapter.stat(target.rel)
        except StorageError as exc:
            if exc.code != "not_found":
                raise
            existing = None
        if existing is not None and existing.kind == "dir":
            raise DavError(405, "this is a folder")
        if existing is not None and existing.kind != "file":
            raise DavError(403, "only regular files can be replaced")
        _check_locks(call, target, members=existing is None)
        return existing, adapter.begin_write(target.rel, overwrite=existing is not None)

    existing, pending = await run_in_threadpool(prepare)
    try:
        buffer = bytearray()
        async for chunk in request.stream():
            buffer += chunk
            if limit and pending.size + len(buffer) > limit:
                raise DavError(413, f"uploads are limited to {limit} bytes")
            if len(buffer) >= _UPLOAD_BUFFER:
                await run_in_threadpool(pending.write, bytes(buffer))
                buffer.clear()
        if buffer:
            await run_in_threadpool(pending.write, bytes(buffer))
    except BaseException:
        pending.abort()
        raise

    def finish() -> Response:
        try:
            if existing is not None:
                # The old version goes to the trash just before the new one takes its place.
                current = _stat_or_none(adapter, target.rel)
                if current is not None and current.kind == "file" and not _disposable(adapter, target.rel, current):
                    _take_away(call, location, adapter, target.rel, current)
            info = pending.commit()
        except BaseException:
            pending.abort()
            raise
        index_ops.record_created(call.s, location.id, info)
        _audit_path(call, "file.upload", location, target.rel, size=info.size, overwrite=existing is not None)
        call.s.commit()
        events.emit("file.created", location_id=location.id, path=target.rel, kind="file",
                    user_id=call.caller.user.id)
        return Response(status_code=204 if existing is not None else 201, headers={"ETag": _etag(info)})

    return await run_in_threadpool(finish)


def _delete(call: Call) -> Response:
    target = call.target
    _need_write(target)
    if not target.rel:
        raise DavError(403, "a location cannot be deleted from here")
    adapter = adapter_for(target.location)
    info = _stat(adapter, target.rel)
    _check_locks(call, target, deep=True, members=True)
    trashed = _take_away(call, target.location, adapter, target.rel, info)
    _drop_locks(call.s, target.location.id, target.rel)
    _audit_path(call, "file.trash" if trashed else "file.delete", target.location, target.rel)
    call.s.commit()
    return Response(status_code=204)


def _mkcol(call: Call) -> Response:
    target = call.target
    _need_write(target)
    if call.body:
        raise DavError(415, "MKCOL takes no request body")
    adapter = adapter_for(target.location)
    if not target.rel or _stat_or_none(adapter, target.rel) is not None:
        raise DavError(405, "something with this name already exists")
    _need_folder(adapter, index_ops.parent_of(target.rel))
    _check_locks(call, target, members=True)
    info = adapter.mkdir(target.rel)
    index_ops.record_created(call.s, target.location.id, info)
    _audit_path(call, "file.mkdir", target.location, target.rel)
    call.s.commit()
    events.emit("file.created", location_id=target.location.id, path=target.rel, kind="dir",
                user_id=call.caller.user.id)
    return Response(status_code=201)


def _copy(call: Call) -> Response:
    return _copy_or_move(call, move=False)


def _move(call: Call) -> Response:
    return _copy_or_move(call, move=True)


def _copy_or_move(call: Call, *, move: bool) -> Response:
    source = call.target
    if source.location is None or not source.rel:
        raise DavError(403, "choose something inside a location")
    if move:
        _need_write(source)
    dest = _destination(call)
    headers = call.request.headers
    overwrite = headers.get("overwrite", "T").strip().upper() != "F"
    depth = headers.get("depth", "infinity").strip().lower()
    src_adapter, dst_adapter = adapter_for(source.location), adapter_for(dest.location)
    info = _stat(src_adapter, source.rel)
    if depth not in ("0", "infinity") or (move and info.kind == "dir" and depth != "infinity"):
        raise DavError(400, "Depth must be infinity (or 0, to copy a folder without its contents)")
    same = dest.location.id == source.location.id
    # Compared on disk (locations never overlap, so between two locations none of these hold).
    here, there = _on_disk(src_adapter, source.rel), _on_disk(dst_adapter, dest.rel)
    if here == there:
        raise DavError(403, "the source and the destination are the same")
    if there.startswith(here + os.sep):
        raise DavError(403, "a folder cannot go inside itself")
    if here.startswith(there + os.sep):
        # Replacing the folder it is in would put the source in the trash with it.
        raise DavError(403, "the destination holds the source")
    _need_folder(dst_adapter, index_ops.parent_of(dest.rel))
    existing = _stat_or_none(dst_adapter, dest.rel)
    if existing is not None and not overwrite:
        raise DavError(412, "the destination exists (and Overwrite is F)")
    if move:
        _check_locks(call, source, deep=True, members=True)
    _check_locks(call, dest, deep=True, members=existing is None)
    if existing is not None:
        _take_away(call, dest.location, dst_adapter, dest.rel, existing)
    user_id = call.caller.user.id
    if move:
        try:
            if same:
                new = src_adapter.rename(source.rel, dest.rel)
            else:
                new = src_adapter.move_to(source.rel, dst_adapter, dest.rel)
            in_place = True
        except StorageError as exc:
            if exc.code != "cross_device":
                raise
            # Another disk: copy, then delete of the original what the copy holds.
            new, stats = src_adapter.copy_to(source.rel, dst_adapter, dest.rel)
            in_place = False
            if stats.skipped_count:
                raise _copied_in_part(call, source, dest, new, not_copied=stats.skipped_count) from None
            kept = src_adapter.remove_copied(source.rel, dst_adapter, new.path)
            if kept.kept_count:
                if kept.removed:  # the folder is still there, with less in it
                    queue_index(call.s, source.location.id, source.rel, user_id)
                raise _copied_in_part(call, source, dest, new, left_behind=kept.kept_count) from None
        if same and in_place:
            index_ops.record_moved(call.s, source.location.id, source.rel, new)
        else:
            index_ops.record_removed(call.s, source.location.id, source.rel)
            _record_new(call, dest.location.id, new)
        _drop_locks(call.s, source.location.id, source.rel)
        audit(call.request, call.s, "file.move", call.caller.user, target_type="path",
              target_id=f"{source.location.id}:{source.rel}",
              details={"to": dest.rel, "to_location_id": dest.location.id, "via": "webdav"})
        call.s.commit()
        events.emit("file.moved", location_id=source.location.id, path=source.rel, to=new.path,
                    to_location_id=dest.location.id, user_id=user_id)
    else:
        if info.kind == "dir" and depth == "0":
            new = dst_adapter.mkdir(dest.rel)
        else:
            new, stats = src_adapter.copy_to(source.rel, dst_adapter, dest.rel)
            if stats.skipped_count:
                raise _copied_in_part(call, source, dest, new, not_copied=stats.skipped_count)
        _record_new(call, dest.location.id, new)
        audit(call.request, call.s, "file.copy", call.caller.user, target_type="path",
              target_id=f"{source.location.id}:{source.rel}",
              details={"to": dest.rel, "to_location_id": dest.location.id, "via": "webdav"})
        call.s.commit()
        events.emit("file.created", location_id=dest.location.id, path=new.path, kind=new.kind, user_id=user_id)
    return Response(status_code=204 if existing is not None else 201)


def _copied_in_part(call: Call, source: Target, dest: Target, new: EntryInfo, *, not_copied: int = 0,
                    left_behind: int = 0) -> DavError:
    """The answer when a copy is there but the request did not do all it was asked: some
    entries could not be copied (a move then keeps the whole original), or a move found
    entries that were added or changed meanwhile, which stay in the original. The copy is
    recorded, so nothing on disk is unknown to the index."""
    _record_new(call, dest.location.id, new)
    audit(call.request, call.s, "file.copy", call.caller.user, target_type="path",
          target_id=f"{source.location.id}:{source.rel}",
          details={"to": dest.rel, "to_location_id": dest.location.id, "via": "webdav", "incomplete": True,
                   "not_copied": not_copied, "left_behind": left_behind})
    call.s.commit()
    events.emit("file.created", location_id=dest.location.id, path=new.path, kind=new.kind,
                user_id=call.caller.user.id)
    if not_copied:
        return DavError(403, f"{not_copied} entries could not be copied; the original is whole")
    return DavError(403, f"{left_behind} entries were added or changed while they were being copied; "
                         "they stay in the original")


def _on_disk(adapter, rel: str) -> str:
    # Location roots are real paths, and nothing below them is a link DirHive follows.
    return os.path.join(adapter.root, rel)


def _record_new(call: Call, location_id: int, info: EntryInfo) -> None:
    entry = index_ops.record_created(call.s, location_id, info)
    if entry is not None and info.kind == "dir":
        queue_index(call.s, location_id, info.path, call.caller.user.id)  # what is inside it


def _lock(call: Call) -> Response:
    target = call.target
    _need_write(target)
    location = target.location
    s = call.s
    now = utcnow()
    s.execute(delete(DavLock).where(DavLock.expires_at <= now))  # ended locks are not kept
    timeout = _timeout(call.request.headers.get("timeout"))
    root = _parse_xml(call.body)
    adapter = adapter_for(location)
    if root is None:  # no body: make one of the caller's locks last longer
        tokens = _submitted(call.request)
        lock = next((lock for lock in _active_locks(s, location.id) if lock.token in tokens
                     and lock.user_id == call.caller.user.id and _covers(lock, target.rel)), None)
        if lock is None:
            raise DavError(412, "no lock of yours to refresh here", condition="lock-token-matches-request-uri")
        lock.timeout_seconds = timeout
        lock.expires_at = now + timedelta(seconds=timeout)
        s.commit()
        info = _stat_or_none(adapter, target.rel)
        return _lock_answer(lock, _href(location.name, lock.path, info is not None and info.kind == "dir"), 200)
    if root.tag != f"{{{DAV}}}lockinfo":
        raise DavError(400, "expected a lockinfo element")
    scope = root.find(f"{{{DAV}}}lockscope")
    exclusive = scope is None or scope.find(f"{{{DAV}}}shared") is None
    kind = root.find(f"{{{DAV}}}locktype")
    if kind is not None and kind.find(f"{{{DAV}}}write") is None:
        raise DavError(400, "only write locks exist")
    depth = call.request.headers.get("depth", "infinity").strip().lower()
    if depth not in ("0", "infinity"):
        raise DavError(400, "Depth must be 0 or infinity")
    info = _stat_or_none(adapter, target.rel)
    infinite = depth == "infinity" and info is not None and info.kind == "dir"
    for lock in _active_locks(s, location.id):
        if (_covers(lock, target.rel) or (infinite and _below(lock, target.rel))) and (lock.exclusive or exclusive):
            raise DavError(423, "already locked", condition="no-conflicting-lock",
                           href=_href(location.name, lock.path))
    mine = s.scalar(select(func.count()).select_from(DavLock).where(DavLock.user_id == call.caller.user.id,
                                                                     DavLock.expires_at > now))
    if mine >= LOCKS_PER_USER:
        raise DavError(403, "you hold too many locks; unlock some first")
    created = info is None
    if created:
        # Locking a name that is free makes an empty file there (RFC 4918 7.3); clients do
        # this to keep the name while they write.
        _need_folder(adapter, index_ops.parent_of(target.rel))
        _check_locks(call, target, members=True)
        info = adapter.begin_write(target.rel).commit()
        index_ops.record_created(s, location.id, info)
        _audit_path(call, "file.upload", location, target.rel, size=0, overwrite=False)
    lock = DavLock(token=f"opaquelocktoken:{uuid.uuid4()}", user_id=call.caller.user.id, location_id=location.id,
                   path=target.rel, infinite=infinite, exclusive=exclusive,
                   owner=_owner_xml(root.find(f"{{{DAV}}}owner")),
                   timeout_seconds=timeout, created_at=now, expires_at=now + timedelta(seconds=timeout))
    s.add(lock)
    s.commit()
    if created:
        events.emit("file.created", location_id=location.id, path=target.rel, kind="file",
                    user_id=call.caller.user.id)
    return _lock_answer(lock, _href(location.name, target.rel, info.kind == "dir"), 201 if created else 200,
                        token_header=True)


def _lock_answer(lock: DavLock, root: str, status: int, *, token_header: bool = False) -> Response:
    body = (f'<?xml version="1.0" encoding="utf-8"?>\n<D:prop xmlns:D="DAV:"><D:lockdiscovery>'
            f"{_activelock(lock, root)}</D:lockdiscovery></D:prop>")
    headers = {"Lock-Token": f"<{lock.token}>"} if token_header else {}
    return Response(body, status, headers, media_type=_XML)


def _unlock(call: Call) -> Response:
    target = call.target
    if target.location is None:
        raise DavError(403, "nothing is locked at the top level")
    found = _LOCK_TOKEN.search(call.request.headers.get("lock-token", ""))
    if found is None:
        raise DavError(400, "the Lock-Token header is missing")
    lock = call.s.get(DavLock, found.group(1))
    if (lock is None or lock.location_id != target.location.id or lock.expires_at <= utcnow()
            or not _covers(lock, target.rel)):
        raise DavError(409, "no such lock here", condition="lock-token-matches-request-uri")
    if lock.user_id != call.caller.user.id:
        raise DavError(403, "this lock belongs to someone else")
    call.s.delete(lock)
    call.s.commit()
    return Response(status_code=204)


def _proppatch(call: Call) -> Response:
    """File times are kept (clients that copy files set them); other properties are answered
    as set, which clients expect, but not stored; DAV: properties cannot be changed."""
    target = call.target
    _need_write(target)
    root = _parse_xml(call.body)
    if root is None or root.tag != f"{{{DAV}}}propertyupdate":
        raise DavError(400, "expected a propertyupdate element")
    adapter = adapter_for(target.location)
    info = _stat(adapter, target.rel)
    _check_locks(call, target)
    results: list[tuple[str, str, int]] = []
    mtime: datetime | None = None
    for action in root:
        setting = action.tag == f"{{{DAV}}}set"
        prop = action.find(f"{{{DAV}}}prop")
        if prop is None or action.tag not in (f"{{{DAV}}}set", f"{{{DAV}}}remove"):
            continue
        for element in prop:
            ns, name = _name_of(element.tag)
            status = 200
            if setting and (ns, name) in ((MS, "Win32LastModifiedTime"), (DAV, "getlastmodified")):
                try:
                    mtime = parsedate_to_datetime((element.text or "").strip())
                except (TypeError, ValueError):
                    status = 409
            elif ns == DAV:
                status = 403  # live properties are the server's
            results.append((ns, name, status))
    if any(status != 200 for _, _, status in results):
        # All or nothing (RFC 4918 9.2): the ones that would have worked are not done either.
        results = [(ns, name, 424 if status == 200 else status) for ns, name, status in results]
    elif mtime is not None:
        if mtime.tzinfo is None:
            mtime = mtime.replace(tzinfo=UTC)
        info = adapter.set_mtime(target.rel, round(mtime.timestamp() * 1e9))
        index_ops.record_created(call.s, target.location.id, info)
        call.s.commit()
    groups: dict[int, list[str]] = {}
    for ns, name, status in results:
        groups.setdefault(status, []).append(_tag(ns, name))
    folder = info.kind == "dir"
    part = (f"<D:response><D:href>{_esc(_href(target.location.name, target.rel, folder))}</D:href>"
            + "".join(_propstat(props, status) for status, props in groups.items()) + "</D:response>")
    return Response(b"".join(_multistatus([part])), 207, media_type=_XML)


_HANDLERS = {
    "PROPFIND": _propfind, "PROPPATCH": _proppatch, "GET": _get, "HEAD": _get, "DELETE": _delete,
    "MKCOL": _mkcol, "COPY": _copy, "MOVE": _move, "LOCK": _lock, "UNLOCK": _unlock,
}
