# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""What the documents tell people to set and to install, against what the code reads and
what a release publishes."""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# The changelog is left out: it may name a setting that is gone.
DOCUMENTS = [ROOT / "README.md", ROOT / "SECURITY.md", ROOT / "CONTRIBUTING.md", ROOT / "docker-compose.yml",
             ROOT / "examples" / "dirhive-example" / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
_NAME = re.compile(r"DIRHIVE_[A-Z0-9_]*[A-Z0-9]")


def _names(path: Path) -> set[str]:
    return set(_NAME.findall(path.read_text(encoding="utf-8")))


def test_every_setting_the_documents_name_is_one_the_code_reads():
    """Three documents said DIRHIVE_MAX_UPLOAD_BYTES for DIRHIVE_MAX_UPLOAD_MB: set as
    written, it did nothing and nothing said so."""
    read: set[str] = set()
    # In the code a name that is read is a string; in a shell script and in the Compose
    # file it is a variable: ${DIRHIVE_UID:-1000}.
    for source in [*(ROOT / "dirhive").rglob("*.py"), ROOT / "tests" / "conftest.py"]:
        read.update(re.findall(rf"""["']({_NAME.pattern})""", source.read_text(encoding="utf-8")))
    for source in (ROOT / "docker" / "entrypoint.sh", ROOT / "docker-compose.yml"):
        read.update(re.findall(rf"\$\{{({_NAME.pattern})", source.read_text(encoding="utf-8")))
    unknown = {name: sorted(str(d.relative_to(ROOT)) for d in DOCUMENTS if name in _names(d))
               for name in set().union(*map(_names, DOCUMENTS)) - read}
    assert not unknown


def test_every_setting_is_in_the_configuration_page():
    listed = _names(ROOT / "docs" / "configuration.md")
    assert not _names(ROOT / "dirhive" / "config.py") - listed


def test_the_documents_name_the_image_a_release_publishes():
    """They said ghcr.io/dirhive/dirhive, an account that is not this project's: whoever
    takes that name decides what people following the installation page run."""
    with open(ROOT / "pyproject.toml", "rb") as f:
        home = tomllib.load(f)["project"]["urls"]["Homepage"]
    repository = home.removeprefix("https://github.com/")
    assert re.fullmatch(r"[\w.-]+/[\w.-]+", repository), home
    release = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "images: ghcr.io/${{ github.repository }}" in release
    images = {image for d in DOCUMENTS for image in re.findall(r"ghcr\.io/[\w./-]*\w", d.read_text(encoding="utf-8"))}
    assert images == {f"ghcr.io/{repository}"}
