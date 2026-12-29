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


def test_the_links_of_the_readme_lead_somewhere_on_pypi_too():
    """PyPI shows the README as the page of the package. A link to a file of the repository,
    written as docs/api.md, leads nowhere from there."""
    links = re.findall(r"\]\(([^)\s]+)", (ROOT / "README.md").read_text(encoding="utf-8"))
    assert links and not [link for link in links if not link.startswith("https://")]


def test_a_release_uploads_to_pypi_after_all_that_can_fail_on_its_own():
    """A version on PyPI can never be uploaded again. The upload ran beside the build of the
    image for two platforms: had that failed, the version was used up with no image and no
    release to it. A changelog without the version stopped the release after the upload."""
    jobs = _release_jobs()
    needs = {name: re.findall(r"^    needs: (.+)$", body, re.M) for name, body in jobs.items()}
    assert needs == {"checks": [], "build": ["checks"], "image": ["build"], "pypi": ["image"],
                     "github-release": ["pypi"]}
    assert "CHANGELOG.md > notes.md" in jobs["build"] and "CHANGELOG.md" not in jobs["github-release"]


def test_the_upload_to_pypi_is_handed_the_token_and_no_other_job_is():
    """Without a password the upload turns to trusted publishing, which nobody has set up on
    PyPI for this repository: the release would stop there, with the image already out."""
    jobs = _release_jobs()
    assert "    environment: pypi\n" in jobs["pypi"]
    assert "password: ${{ secrets.PYPI_API_TOKEN }}\n" in jobs["pypi"]
    assert not [name for name, body in jobs.items() if name != "pypi" and "PYPI_API_TOKEN" in body]


def _release_jobs() -> dict[str, str]:
    """The jobs of the release workflow, each with the text under its name."""
    release = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    parts = re.split(r"^  ([\w-]+):\n", release.split("\njobs:\n", 1)[1], flags=re.M)
    return dict(zip(parts[1::2], parts[2::2], strict=True))
