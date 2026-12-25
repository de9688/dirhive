# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Separate whole text files before any of the matching files are tidied."""

from __future__ import annotations

import json
import os
from pathlib import Path

from . import textmerge as tm
from .jobs import JobContext
from .models import Location
from .paths import join, split
from .storage.base import NotFound, StorageAdapter, StorageError
from .tasks import _record_move, free_name


def classify(ctx: JobContext, adapter: StorageAdapter, files: list[tuple[str, int]], params: dict,
             walk_skipped: list[tuple[str, str]], dest: str, *, unmatched: dict | None = None,
             originals: dict | None = None) -> tuple[list[tuple[str, int]], dict]:
    """Find each file's structure. Keep a separate list of files to move when requested."""
    shapes: dict[str, dict] = {}
    kept: list[tuple[str, int]] = []
    for n, (path, size) in enumerate(files):
        ctx.check()
        ctx.progress(done=0, total=1, message=f"structure {n + 1}/{len(files)}")
        try:
            if unmatched is not None or originals is not None:
                before = adapter.stat(path)
                if before.kind != "file" or before.size != size:
                    walk_skipped.append((path, "changed"))
                    continue
            found = tm.file_structure(adapter, path, size, params)
        except StorageError as exc:
            walk_skipped.append((path, exc.code or "unreadable"))
            continue
        if found is None:
            if unmatched is None:
                walk_skipped.append((path, "no_structure"))
            else:
                unmatched[path] = tm.file_identity(before)
            continue
        if originals is not None:
            originals[path] = tm.file_identity(before)
        if tm.per_file(params):
            shapes[path] = found
        kept.append((path, size))
    if not kept:
        raise tm.TextError(dest, "no structure was found in any of the files", "no_structure")
    return kept, shapes


def _plan(ctx: JobContext, location: Location, adapter: StorageAdapter, params: dict, dest: str) -> dict:
    skipped: list[tuple[str, str]] = []
    files = tm.gather(adapter, params["paths"], tm.extensions_of(params), params.get("recursive", True), skipped)
    if not files:
        raise tm.TextError(dest, "no text file was found in what was chosen", "no_text_files")

    unmatched: dict[str, list] = {}
    protect = params.get("trash_sources") or (params.get("each") and params.get("each_mode") == "replace")
    originals = {} if protect else None
    kept, shapes = classify(ctx, adapter, files, params, skipped, dest, unmatched=unmatched, originals=originals)
    plan = {"files": kept, "skipped": skipped, "shapes": shapes, "unmatched": unmatched, "originals": originals}
    if unmatched:
        ctx.check()
        # Keep the same relative paths even when the new folder goes elsewhere.
        prefix = dest + "/" if dest and all(p.startswith(dest + "/") for p in unmatched) else ""
        chosen = params["structure"].get("unmatched_parent")
        parent = dest if chosen is None else tm.folder_of(adapter, chosen)
        name = free_name(adapter, parent, params["structure"]["unmatched_folder"], True)
        folder = adapter.mkdir(join(parent, name))
        tm.created(ctx, location, folder)
        plan.update(folder=folder.path, prefix=prefix, folder_id=[folder.dev, folder.inode])
    return plan


def _move(ctx: JobContext, location: Location, adapter: StorageAdapter, plan: dict, report: dict) -> None:
    """Resume safely even if the worker stopped between a rename and a checkpoint."""
    folder = plan["folder"]
    total = len(plan["unmatched"])
    done = ctx.resume.get("moved_count", 0) if ctx.resume.get("unmatched_folder") == folder else 0
    report.update(unmatched_folder=folder, moved_count=done)
    if done == total:
        return  # keep the subsequent tidy phase's checkpoint intact
    info = adapter.stat(folder)
    if info.kind != "dir" or [info.dev, info.inode] != plan["folder_id"]:
        raise tm.TextError(folder, "the folder for unmatched files changed", "changed", 409)
    known = {folder}
    for n, (path, identity) in enumerate(plan["unmatched"].items()):
        if n < done:
            continue
        ctx.check()
        ctx.progress(done=0, total=1, message=f"move {n + 1}/{total}", force=n == done)
        relative = path.removeprefix(plan["prefix"])
        target = join(folder, relative)
        try:
            current = adapter.stat(path)
        except NotFound:
            moved = adapter.stat(target)
            if tm.file_identity(moved) != identity:
                raise tm.TextError(target, "the moved file changed", "changed", 409) from None
        else:
            if tm.file_identity(current) != identity:
                raise tm.TextError(path, "the file changed after detection", "changed", 409)
            parent = split(target)[0]
            if parent not in known:
                for sub in adapter.makedirs(parent):
                    tm.created(ctx, location, sub)
                known.add(parent)
            moved = adapter.rename(path, target)  # no overwrite, no copy-and-delete fallback
        report["moved_count"] = n + 1
        _record_move(ctx, location.id, location.id, path, moved)
        ctx.checkpoint(report, every=1.0)
    ctx.checkpoint(report)
    ctx.check()
    ctx.progress(done=0, total=1, message="", force=True)


def prepare(ctx: JobContext, location: Location, adapter: StorageAdapter, params: dict, dest: str,
            saved: Path, report: dict) -> dict:
    """Freeze the list before moving anything. A restart must not scan the new folder, lose
    explicitly selected paths, or learn a different structure from an already replaced file."""
    if saved.exists():
        plan = json.loads(saved.read_text("utf-8"))
    else:
        if ctx.resume:
            raise tm.TextError(dest, "the saved list of files is missing", "changed", 409)
        plan = _plan(ctx, location, adapter, params, dest)
        saved.parent.mkdir(parents=True, exist_ok=True)
        new = saved.with_suffix(".new")
        with new.open("w", encoding="utf-8") as output:
            json.dump(plan, output, ensure_ascii=False, separators=(",", ":"))
        os.replace(new, saved)
    if plan["unmatched"]:
        _move(ctx, location, adapter, plan, report)
    return plan
