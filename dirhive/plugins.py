# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Plugins: Python packages that add API routes, pages, job kinds, permissions, event
handlers and tables of their own to DirHive.

A plugin is found through the ``dirhive.plugins`` entry point group and runs only when
``DIRHIVE_PLUGINS`` names it ("*" enables every installed plugin). It is an object with:

    name      "example": lower-case letters, digits and "_"; the prefix of everything it adds
    version   its own version
    requires  the DirHive versions it works with, as a PEP 440 specifier (">=0.1,<0.3")
    title     {"en": "...", "zh": "..."} or a plain string
    setup(ctx)  registers its parts on the PluginContext below

Plugins live in the same process as the core: they are trusted code, installed by the
administrator. They should still reach files only through the storage adapters (``ctx``
gives access to them) and use the core's checks (``dirhive.api.deps``) in their routes.
See examples/dirhive-example for a complete plugin.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any
from collections.abc import Callable, Iterable

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

from . import __version__, events, jobs

log = logging.getLogger("dirhive.plugins")

ENTRY_POINT_GROUP = "dirhive.plugins"
_NAME = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
_PART = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")


class PluginError(Exception):
    pass


def _text(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        return {str(k): str(v) for k, v in value.items()}
    return {"en": str(value)}


@dataclass
class Page:
    id: str
    title: dict[str, str]
    module: str  # an ES module in the plugin's static folder; it exports mount(element, host)
    icon: str = "list"
    permission: str | None = None  # shown only to users who have it


@dataclass
class LoadedPlugin:
    name: str
    version: str
    title: dict[str, str]
    obj: Any
    routers: list = field(default_factory=list)  # (router, public)
    jobs: list[str] = field(default_factory=list)
    retry_checks: dict[str, Callable] = field(default_factory=dict)
    permissions: dict[str, dict[str, str]] = field(default_factory=dict)
    pages: list[Page] = field(default_factory=list)
    static_dir: Path | None = None
    migrations: Path | None = None
    metadata: Any = None
    handlers: list[tuple[str, Callable]] = field(default_factory=list)


class PluginContext:
    """What a plugin's ``setup`` gets. Everything it adds is named after the plugin."""

    def __init__(self, loaded: LoadedPlugin, settings, db=None):
        self._p = loaded
        self.name = loaded.name
        self.core_settings = settings
        # Database sessions for event handlers and routes (jobs get their own in JobContext).
        self.sessions = db.sessions if db is not None else None
        prefix = f"DIRHIVE_PLUGIN_{loaded.name.upper()}_"
        # Settings of another plugin whose name starts with this one's ("s3" and "s3_backup")
        # are not this plugin's.
        longer = [f"DIRHIVE_PLUGIN_{n.upper()}_" for n in _known_names(settings)
                  if n.startswith(loaded.name + "_")]
        self.settings = {k[len(prefix):].lower(): v for k, v in settings.plugin_env.items()
                         if k.startswith(prefix) and not any(k.startswith(x) for x in longer)}

    def add_router(self, router, *, public: bool = False) -> None:
        """Serve a FastAPI APIRouter under /api/plugins/<name>. Its routes need a signed-in
        user (and the CSRF header for changes from a browser) unless ``public`` is true."""
        self._p.routers.append((router, public))

    def add_job(self, kind: str, handler: Callable, *, resumable: bool = False,
                can_retry: Callable | None = None, access: Callable | None = None) -> str:
        """Register a job kind "<name>.<kind>" for the core queue and workers.

        ``access(params)`` says what a job with these parameters needs, as a list of
        ``(location_id, "read" | "write" | "manage")``. A queued job whose starter no longer
        has it when a worker takes the job is not run, and whoever has it can retry the job.
        Without it, the starter must still see the location the job was queued for, and a
        failed or cancelled job can be retried by administrators only, or by its starter or
        a manager of its location when ``can_retry(session, user, job)`` returns true:
        check there that the user may still do what the job does.
        """
        if not _PART.match(kind):
            raise PluginError(f"invalid job kind {kind!r}")
        full = f"{self.name}.{kind}"
        jobs.register(full, resumable=resumable, access=access)(handler)
        self._p.jobs.append(full)
        if can_retry is not None:
            self._p.retry_checks[full] = can_retry
        return full

    def add_permission(self, name: str, description: Any) -> str:
        """Declare a permission "<name>.<perm>" that administrators can give to users."""
        if not _PART.match(name):
            raise PluginError(f"invalid permission name {name!r}")
        full = f"{self.name}.{name}"
        self._p.permissions[full] = _text(description)
        return full

    def add_page(self, page_id: str, title: Any, module: str, *, icon: str = "list",
                 permission: str | None = None) -> None:
        """Add a page to the menu. ``module`` is a file in the static folder (see set_static)."""
        if not _PART.match(page_id):
            raise PluginError(f"invalid page id {page_id!r}")
        self._p.pages.append(Page(page_id, _text(title), module, icon, permission))

    def set_static(self, directory: str | Path) -> None:
        """Serve this folder at /plugins/<name>/ (page modules, styles, images)."""
        path = Path(directory).resolve()
        if not path.is_dir():
            raise PluginError(f"static folder {path} does not exist")
        self._p.static_dir = path

    def set_migrations(self, versions_dir: str | Path, metadata=None) -> None:
        """Alembic revisions for the plugin's own tables, kept in their own version table."""
        path = Path(versions_dir).resolve()
        if not path.is_dir():
            raise PluginError(f"migrations folder {path} does not exist")
        self._p.migrations = path
        self._p.metadata = metadata

    def on(self, event: str, handler: Callable) -> None:
        events.on(event, handler)
        self._p.handlers.append((event, handler))


# -- the plugins of this process --------------------------------------------------------

_loaded: dict[str, LoadedPlugin] = {}


def loaded() -> list[LoadedPlugin]:
    return list(_loaded.values())


def get(name: str) -> LoadedPlugin | None:
    return _loaded.get(name)


def permissions() -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for p in _loaded.values():
        out.update(p.permissions)
    return out


def discover() -> dict[str, Any]:
    """Installed plugins by entry point name (not loaded yet)."""
    return {ep.name: ep for ep in entry_points(group=ENTRY_POINT_GROUP)}


def _known_names(settings) -> set[str]:
    return (set(discover()) | set(settings.plugins) | set(_loaded)) - {"*"}


def retry_check(kind: str) -> Callable | None:
    """The ``can_retry`` a loaded plugin gave for its job kind, if any."""
    for p in _loaded.values():
        if kind in p.retry_checks:
            return p.retry_checks[kind]
    return None


def _compatible(requires: str) -> bool:
    if not requires:
        return True
    try:
        spec = SpecifierSet(requires)
    except InvalidSpecifier as exc:
        raise PluginError(f"invalid requires {requires!r}") from exc
    return spec.contains(Version(__version__), prereleases=True)


def load(settings, db=None, found: Iterable[Any] | None = None) -> list[LoadedPlugin]:
    """Load the enabled plugins once per process. ``found`` (plugin objects) is for tests;
    otherwise installed plugins are discovered and filtered by ``settings.plugins``."""
    if found is None:
        wanted = set(settings.plugins)
        if not wanted:
            return loaded()
        objects = []
        for name, ep in discover().items():
            if name in _loaded or ("*" not in wanted and name not in wanted):
                continue
            try:
                obj = ep.load()
            except Exception:
                log.exception("plugin %s could not be imported", name)
                continue
            if getattr(obj, "name", None) != name:
                # Enabling "a" must not load something that calls itself "b".
                log.error("plugin %s was not loaded: its entry point gives a plugin named %r",
                          name, getattr(obj, "name", None))
                continue
            objects.append(obj)
        missing = wanted - {"*"} - set(discover())
        for name in sorted(missing):
            log.error("plugin %s is enabled in DIRHIVE_PLUGINS but not installed", name)
    else:
        objects = list(found)
    for obj in objects:
        try:
            _load_one(obj, settings, db)
        except Exception as exc:
            log.error("plugin %s was not loaded: %s", getattr(obj, "name", obj), exc)
            if found is not None:
                raise
    return loaded()


def _load_one(obj: Any, settings, db) -> None:
    name = getattr(obj, "name", "")
    if not _NAME.match(name or ""):
        raise PluginError(f"invalid plugin name {name!r}")
    if name in _loaded:
        return
    if not _compatible(getattr(obj, "requires", "")):
        raise PluginError(f"plugin {name} needs DirHive {obj.requires}; this is {__version__}")
    p = LoadedPlugin(name=name, version=str(getattr(obj, "version", "0")),
                     title=_text(getattr(obj, "title", name)), obj=obj)
    ctx = PluginContext(p, settings, db)
    try:
        obj.setup(ctx)
    except Exception:
        _undo(p)
        raise
    _loaded[name] = p
    log.info("plugin %s %s loaded", name, p.version)


def _undo(p: LoadedPlugin) -> None:
    for full in p.jobs:
        jobs.unregister(full)
    for _event, handler in p.handlers:
        events.off(handler)


def reset() -> None:
    """Forget every loaded plugin (tests)."""
    for p in _loaded.values():
        _undo(p)
    _loaded.clear()


def manifest(user) -> list[dict]:
    """What the web interface needs to show the plugins' pages to ``user``."""
    from .api.deps import has_permission

    out = []
    for p in _loaded.values():
        pages = [
            {"id": pg.id, "title": pg.title, "icon": pg.icon,
             "module_url": f"/plugins/{p.name}/{pg.module}"}
            for pg in p.pages
            if pg.permission is None or has_permission(user, pg.permission)
        ]
        out.append({"name": p.name, "version": p.version, "title": p.title, "pages": pages,
                    "permissions": [{"name": k, "description": v} for k, v in p.permissions.items()]})
    return out
