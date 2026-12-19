# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Which entries of an archive a rule names, for extracting or removing only some of them.

A rule is a list of extensions and a list of name patterns; an entry is chosen when any of
them matches. Matching ignores case.

- An extension (``txt``, ``.jpg``, ``tar.gz``) matches files whose name ends with it.
- A pattern without ``/`` (``*.url``, ``__MACOSX``, ``Thumbs.db``) matches the name of a
  file or a folder; a pattern with ``/`` (``docs/old/*``, ``ads/readme.txt``) matches the
  whole path, and there ``*`` also crosses folders. A pattern ending in ``/`` matches only
  folders. ``*``, ``?`` and ``[abc]`` work as in the shell.
- A folder that matches takes everything below it along, also when the archive does not
  list the folder itself.

web/src/archiveRules.ts does the same for the preview in the browser; keep them in step.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass

MAX_RULES = 200
MAX_RULE_LENGTH = 512


def clean_path(name: str) -> str:
    """The path of an archive entry as the listing shows folders (no ``./``, no ``\\``)."""
    return "/".join(p for p in name.replace("\\", "/").split("/") if p and p != ".")


def is_mac_junk(name: str) -> bool:
    """What macOS adds to the archives it makes: the ``__MACOSX`` folder, the ``._name``
    files holding the rest of a file (its resource fork and attributes) and ``.DS_Store``
    folder settings. None of it is any use elsewhere."""
    parts = clean_path(name).casefold().split("/")
    return "__macosx" in parts or parts[-1] == ".ds_store" or parts[-1].startswith("._")


def pick(entries: list[dict], picked: list[str]) -> set[str]:
    """The ``path`` of every entry that is one of ``picked`` (cleaned paths, as the archive
    browser shows them) or below one of them."""
    wanted = {clean_path(p) for p in picked if clean_path(p)}
    chosen = set()
    for e in entries:
        path = clean_path(e["path"])
        if not path:
            continue
        parts = path.split("/")
        if any("/".join(parts[:i]) in wanted for i in range(1, len(parts) + 1)):
            chosen.add(e["path"])
    return chosen


def _extension(raw: str) -> str:
    return raw.strip().lstrip("*").lstrip(".").casefold()


@dataclass
class Rules:
    extensions: list[str]
    patterns: list[str]

    @classmethod
    def parse(cls, extensions: list[str] | None, patterns: list[str] | None) -> Rules:
        exts = sorted({e for e in (_extension(x) for x in extensions or []) if e})
        pats = []
        for raw in patterns or []:
            text = raw.strip().replace("\\", "/")
            while text.startswith("./"):
                text = text[2:]
            text = text.lstrip("/")
            if text and text not in pats:
                pats.append(text)
        if len(exts) + len(pats) > MAX_RULES or any(len(x) > MAX_RULE_LENGTH for x in (*exts, *pats)):
            raise ValueError("too many or too long rules")
        return cls(exts, pats)

    def __bool__(self) -> bool:
        return bool(self.extensions or self.patterns)

    def out(self) -> dict:
        return {"extensions": self.extensions, "patterns": self.patterns}

    def _compiled(self):
        names, paths, dirs = [], [], []
        for p in self.patterns:
            folder_only = p.endswith("/")
            body = p.rstrip("/")
            if not body:
                continue
            rx = re.compile(fnmatch.translate(body.casefold()), re.S)
            if "/" in body:
                paths.append((rx, folder_only))
            elif folder_only:
                dirs.append(rx)
            else:
                names.append(rx)
        return names, paths, dirs

    def select(self, entries: list[dict]) -> set[str]:
        """The ``path`` of every entry the rules choose, as the listing has it."""
        if not self:
            return set()
        names, paths, dirs = self._compiled()
        exts = tuple("." + e for e in self.extensions)
        folders: dict[str, bool] = {}  # a folder path (cleaned, casefolded) -> chosen

        def folder_chosen(folder: str) -> bool:
            if folder not in folders:
                name = folder.rsplit("/", 1)[-1]
                folders[folder] = (any(rx.fullmatch(name) for rx in names)
                                   or any(rx.fullmatch(name) for rx in dirs)
                                   or any(rx.fullmatch(folder) for rx, _ in paths))
            return folders[folder]

        chosen = set()
        for e in entries:
            path = clean_path(e["path"]).casefold()
            if not path:
                continue
            parts = path.split("/")
            # Below a chosen folder (listed or not)?
            if any(folder_chosen("/".join(parts[:i])) for i in range(1, len(parts))):
                chosen.add(e["path"])
                continue
            name = parts[-1]
            if e["kind"] == "dir":
                hit = folder_chosen(path)
            else:
                hit = ((bool(exts) and name.endswith(exts))
                       or any(rx.fullmatch(name) for rx in names)
                       or any(rx.fullmatch(path) for rx, folder_only in paths if not folder_only))
            if hit:
                chosen.add(e["path"])
        return chosen
