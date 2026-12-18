# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""An example DirHive plugin: a file type report per location, and the latest changes.

It shows every part of the plugin interface: API routes, a job kind, a permission, a
page, an event handler, and tables of its own with their own migrations.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import JSON, Integer, String, Text, delete, func, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from dirhive.api.deps import Principal, audit, db_session, load_location, require_permission
from dirhive.api.out import job_out
from dirhive.jobs import JobContext, enqueue
from dirhive.models import Entry
from dirhive.types import UTCDateTime, utcnow

HERE = Path(__file__).resolve().parent
KEEP_CHANGES = 200


class Base(DeclarativeBase):
    """The plugin's own tables, kept apart from the core's."""


class Report(Base):
    __tablename__ = "example_reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    location_id: Mapped[int] = mapped_column(Integer, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    rows: Mapped[list] = mapped_column(JSON)


class Change(Base):
    __tablename__ = "example_changes"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    event: Mapped[str] = mapped_column(String(32))
    location_id: Mapped[int] = mapped_column(Integer, index=True)
    path: Mapped[str] = mapped_column(Text)


class ReportIn(BaseModel):
    location_id: int


class ExamplePlugin:
    name = "example"
    version = "0.1.0"
    requires = ">=0.1.0.dev0,<0.2"
    title: ClassVar[dict[str, str]] = {"en": "Example", "zh": "示例"}

    def setup(self, ctx) -> None:
        self.sessions = ctx.sessions
        perm = ctx.add_permission("reports", {"en": "See file type reports",
                                               "zh": "查看文件类型统计"})
        kind = ctx.add_job("report", self.make_report)
        ctx.set_static(HERE / "static")
        ctx.add_page("types", {"en": "File types", "zh": "文件类型"}, "page.js", icon="list",
                     permission=perm)
        ctx.set_migrations(HERE / "migrations", Base.metadata)
        for event in ("file.created", "file.moved", "file.removed"):
            ctx.on(event, self.remember)
        ctx.add_router(self.router(perm, kind))

    # -- API -------------------------------------------------------------------------

    def router(self, perm: str, kind: str) -> APIRouter:
        router = APIRouter()
        allowed = require_permission(perm)

        @router.post("/reports", status_code=202)
        def start_report(body: ReportIn, request: Request, p: Principal = Depends(allowed),
                         s: Session = Depends(db_session)):
            location, _ = load_location(s, p, body.location_id, "read")
            job = enqueue(s, kind, {"location_id": location.id}, location_id=location.id,
                          created_by=p.user.id)
            audit(request, s, "example.report", p.user, target_type="location", target_id=location.id)
            s.commit()
            return job_out(job)

        @router.get("/reports/latest")
        def latest_report(location_id: int, p: Principal = Depends(allowed),
                          s: Session = Depends(db_session)):
            location, _ = load_location(s, p, location_id, "read")
            report = s.scalars(select(Report).where(Report.location_id == location.id)
                               .order_by(Report.id.desc()).limit(1)).first()
            if report is None:
                return {"report": None}
            return {"report": {"created_at": report.created_at, "rows": report.rows}}

        @router.get("/changes")
        def changes(location_id: int, p: Principal = Depends(allowed),
                    s: Session = Depends(db_session)):
            location, _ = load_location(s, p, location_id, "read")
            rows = s.scalars(select(Change).where(Change.location_id == location.id)
                             .order_by(Change.id.desc()).limit(50))
            return {"items": [{"at": c.at, "event": c.event, "path": c.path} for c in rows]}

        return router

    # -- the job ---------------------------------------------------------------------

    def make_report(self, ctx: JobContext, params: dict) -> dict:
        location_id = int(params["location_id"])
        with ctx.sessions() as s:
            rows = s.execute(
                select(Entry.ext, func.count(), func.coalesce(func.sum(Entry.size), 0))
                .where(Entry.location_id == location_id, Entry.kind == "file")
                .group_by(Entry.ext)
                .order_by(func.sum(Entry.size).desc())
                .limit(50)
            ).all()
            out = [{"ext": ext or "", "files": int(n), "bytes": int(size)} for ext, n, size in rows]
            s.add(Report(location_id=location_id, created_at=utcnow(), rows=out))
            s.commit()
        ctx.progress(done=len(out), total=len(out), message="done", force=True)
        return {"types": len(out)}

    # -- events ----------------------------------------------------------------------

    def remember(self, event: str, data: dict[str, Any]) -> None:
        if self.sessions is None:
            return
        with self.sessions() as s:
            s.add(Change(at=utcnow(), event=event, location_id=data["location_id"],
                         path=data.get("to") or data["path"]))
            s.flush()
            oldest_kept = s.scalar(select(Change.id).order_by(Change.id.desc())
                                   .offset(KEEP_CHANGES - 1).limit(1))
            if oldest_kept is not None:
                s.execute(delete(Change).where(Change.id < oldest_kept))
            s.commit()


plugin = ExamplePlugin()
