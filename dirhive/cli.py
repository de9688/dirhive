# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""The `dirhive` command."""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import signal
import sys

from sqlalchemy import delete as sa_delete
from sqlalchemy import select

from . import __version__
from .config import Settings
from .db import Database
from .security import MIN_PASSWORD_LENGTH, hash_password


def _password() -> str:
    password = os.environ.get("DIRHIVE_ADMIN_PASSWORD")
    if password is None:
        password = getpass.getpass("Password: ")
        if getpass.getpass("Again: ") != password:
            raise SystemExit("the passwords do not match")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise SystemExit(f"the password must be at least {MIN_PASSWORD_LENGTH} characters")
    return password


def cmd_migrate(db: Database, settings: Settings, args) -> int:
    from .migrate import current_revision, upgrade

    before = current_revision(db)
    upgrade(db)
    after = current_revision(db)
    if before == after:
        print(f"database is up to date (revision {after})")
    else:
        print(f"database upgraded from {before or 'an empty database'} to revision {after}")
    from . import plugins
    from .migrate import upgrade_plugins

    for name, old, new in upgrade_plugins(db, plugins.load(settings, db)):
        state = f"up to date (revision {new})" if old == new else f"upgraded from {old or 'nothing'} to {new}"
        print(f"plugin {name}: tables {state}")
    return 0


def cmd_plugins(db: Database, settings: Settings, args) -> int:
    from . import plugins

    installed = plugins.discover()
    if not installed:
        print("no plugins are installed")
        return 0
    loaded = {p.name: p for p in plugins.load(settings, db)}
    for name in sorted(installed):
        p = loaded.get(name)
        if p is not None:
            parts = [f"{len(p.pages)} pages", f"{len(p.jobs)} job kinds", f"{len(p.permissions)} permissions"]
            print(f"{name} {p.version}: enabled ({', '.join(parts)})")
        elif "*" in settings.plugins or name in settings.plugins:
            print(f"{name}: enabled but failed to load (see the log above); DirHive is {__version__}")
        else:
            print(f"{name}: installed, not enabled (add it to DIRHIVE_PLUGINS)")
    return 0


def cmd_create_admin(db: Database, settings: Settings, args) -> int:
    from .models import User

    username = args.username.strip().lower()
    with db.sessions() as s:
        if s.scalar(select(User.id).where(User.username == username)) is not None:
            raise SystemExit(f"user {username} already exists")
        s.add(User(username=username, display_name=args.display_name, is_admin=True,
                   password_hash=hash_password(_password())))
        s.commit()
    print(f"created administrator {username}")
    return 0


def cmd_reset_two_factor(db: Database, settings: Settings, args) -> int:
    """For someone who lost both their phone and their recovery codes, the only
    administrator among them included."""
    from .audit import record
    from .models import AuthSession, User

    username = args.username.strip().lower()
    with db.sessions() as s:
        user = s.scalar(select(User).where(User.username == username))
        if user is None:
            raise SystemExit(f"there is no user {username}")
        if user.totp_enabled_at is None and user.totp_secret is None:
            print(f"two-step sign-in is not on for {username}")
            return 0
        user.totp_secret = user.totp_enabled_at = user.totp_last_step = user.recovery_codes = None
        # Whoever holds the lost phone may also hold a signed-in browser on it.
        ended = s.execute(sa_delete(AuthSession).where(AuthSession.user_id == user.id)).rowcount
        record(s, "user.2fa_reset", username="(command line)", target_type="user", target_id=user.id,
               details={"username": username, "was_on": True, "sessions": ended, "via": "cli"})
        s.commit()
    print(f"two-step sign-in is off for {username}, and {ended} sign-in(s) were ended; "
          "they sign in with the password alone and can turn it on again")
    return 0


def cmd_add_location(db: Database, settings: Settings, args) -> int:
    from .models import Location

    from .roots import RootError, check_root

    with db.sessions() as s:
        if s.scalar(select(Location.id).where(Location.name == args.name)) is not None:
            raise SystemExit(f"a location named {args.name} already exists")
        try:
            root = check_root(settings, s, os.path.abspath(args.root))
        except RootError as exc:
            raise SystemExit(f"cannot add {args.root}: {exc}") from None
        s.add(Location(name=args.name, kind="local", root=root, options={"one_filesystem": True}))
        s.commit()
    print(f"added location {args.name} -> {root}")
    return 0


def cmd_index(db: Database, settings: Settings, args) -> int:
    from .jobs import Worker
    from .models import Job, Location
    from .tasks import request_index

    with db.sessions() as s:
        location = s.scalar(select(Location).where(Location.name == args.location))
        if location is None:
            raise SystemExit(f"no location named {args.location}")
        # A run of the whole location, as asked: the refresh of one folder that happens to
        # be waiting is not one.
        job, _existing = request_index(s, location.id, quick=args.quick, accept_empty=args.accept_empty)
        s.commit()
        job_id = job.id
    print(f"index job {job_id} queued")
    if args.wait:
        Worker(db, settings).run_one(job_id)  # this job only: the others are the worker's
        with db.sessions() as s:
            job = s.get(Job, job_id)
            print(f"job {job_id}: {job.state}")
            if job.result:
                for key in ("dirs", "files", "inserted", "updated", "deleted", "total_size", "reused_dirs"):
                    print(f"  {key}: {job.result.get(key)}")
            return 0 if job.state == "succeeded" else 1
    return 0


def cmd_serve(db: Database, settings: Settings, args) -> int:
    import uvicorn

    from .api import create_app

    uvicorn.run(create_app(settings, db), host=args.host, port=args.port, proxy_headers=False)
    return 0


def cmd_maintenance(db: Database, settings: Settings, args) -> int:
    from .maintenance import run

    done = run(db.sessions, settings)
    print(f"trash items deleted for good: {done['trash_purged']}; "
          f"expired uploads removed: {done['uploads_expired']}")
    return 0


def cmd_worker(db: Database, settings: Settings, args) -> int:
    from . import plugins
    from .jobs import Worker

    plugins.load(settings, db)  # their job kinds
    worker = Worker(db, settings)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: worker.stop())
    worker.run_forever()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dirhive", description="DirHive file manager")
    # Answered while the arguments are read: no settings, data folder or database yet.
    parser.add_argument("--version", action="version", version=f"dirhive {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="create or upgrade the database")
    p = sub.add_parser("create-admin",
                       help="create an administrator (password from DIRHIVE_ADMIN_PASSWORD or a prompt)")
    p.add_argument("--username", required=True)
    p.add_argument("--display-name", default="")
    p = sub.add_parser("reset-two-factor",
                       help="turn off a user's two-step sign-in and end their sign-ins (lost phone and codes)")
    p.add_argument("username")
    p = sub.add_parser("add-location", help="add a local folder as a location")
    p.add_argument("--name", required=True)
    p.add_argument("--root", required=True)
    p = sub.add_parser("index", help="queue an index job for a location")
    p.add_argument("location", help="location name")
    p.add_argument("--wait", action="store_true",
                   help="run it in this process and wait (or wait for the worker that has it); "
                        "other queued jobs are left to the worker")
    p.add_argument("--quick", action="store_true",
                   help="do not list folders whose own times are unchanged (misses edits inside files)")
    p.add_argument("--accept-empty", action="store_true",
                   help="index although the folder is another one than was indexed and has nothing that "
                        "was in it (a new folder, not a disk that is not mounted): the index is emptied")
    p = sub.add_parser("serve", help="run the API server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    sub.add_parser("worker", help="run background jobs")
    sub.add_parser("plugins", help="list installed plugins and whether they are enabled")
    sub.add_parser("maintenance", help="empty old trash and drop abandoned uploads now "
                                       "(the worker also does this every 10 minutes)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("alembic").setLevel(logging.WARNING)  # keep migrations quiet unless something is wrong
    settings = Settings.from_env()
    settings.ensure_data_dir()
    db = Database(settings.database_url)
    commands = {
        "migrate": cmd_migrate,
        "create-admin": cmd_create_admin,
        "reset-two-factor": cmd_reset_two_factor,
        "add-location": cmd_add_location,
        "index": cmd_index,
        "serve": cmd_serve,
        "worker": cmd_worker,
        "maintenance": cmd_maintenance,
        "plugins": cmd_plugins,
    }
    try:
        return commands[args.command](db, settings, args)
    finally:
        db.dispose()


if __name__ == "__main__":
    sys.exit(main())
