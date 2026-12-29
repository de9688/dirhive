# Contributing to DirHive

Thank you for helping. Bug reports, fixes, documentation and translations are all
welcome. For a larger change, open an issue first so we can agree on the approach.

Security problems: please do not open an issue; see [SECURITY.md](SECURITY.md).

## Setting up

DirHive is developed on Linux with Python 3.11+ and Node 22.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[postgres,test]' ruff bandit
cd web && npm ci && cd ..
```

Optional, for the tests that need them: `ffmpeg` and `7zip` from your distribution.

Run the server and the worker against a scratch data folder, and the web interface with
hot reload (Vite passes `/api` to the server on port 8000):

```bash
export DIRHIVE_DATA_DIR=./data DIRHIVE_COOKIE_SECURE=false
dirhive migrate && dirhive create-admin --username admin
dirhive serve --port 8000 &
dirhive worker &
cd web && npm run dev
```

## Checks

Run these before sending a pull request; CI runs the same on Python 3.12, and on every
supported version before a release:

```bash
ruff check .
bandit -q -r dirhive -x dirhive/web -ll
pytest                                     # SQLite
cd web && npm run build                    # type check and build
```

To run the tests on PostgreSQL as well, start a throwaway database (it is emptied before
and after every test) and point the tests at it:

```bash
docker run --rm -d --name dirhive-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=dirhive \
  -p 127.0.0.1:55432:5432 postgres:17-alpine
DIRHIVE_TEST_PG_URL=postgresql+psycopg://postgres:test@127.0.0.1:55432/dirhive pytest
docker rm -f dirhive-test-pg
```

## Conventions

- **Code, comments and commit messages in English.** Comments say why, not what.
- **Every source file starts with a license header**:
  `# SPDX-License-Identifier: AGPL-3.0-only` and
  `# Copyright (C) 2026 DirHive contributors` (or the comment syntax of the file type).
- **Files are only touched through the storage adapter** (`dirhive/storage`), which walks
  paths without following links. Never open a path from a request with `open()` or
  `os.*` directly.
- **Nothing is replaced or deleted unless the user asked for exactly that.** New files
  are written under a hidden temporary name and renamed into place when complete.
- **Database changes come with an Alembic migration** in `dirhive/migrations/versions`.
  `tests/test_migrations.py` checks that the migrations and the models agree, on SQLite
  and PostgreSQL.
- **Programs that read untrusted files run in a child process with limits**
  (`dirhive/limits.py`), from a file descriptor the server opened itself.
- **Interface text lives in `web/src/i18n.ts`**, in English and Chinese. Add the English
  text; add the Chinese one too if you can, or say in the pull request that it is missing.
- **Tests come with the change**: a bug fix with a test that fails without it.

## Releases

A release is made by pushing a tag. `.github/workflows/release.yml` does the rest, one
after the other: the checks on every supported Python version, the packages, the image for
both platforms, PyPI, and the GitHub release with the changelog entry.

1. Set the version in `dirhive/__init__.py` (`web/package.json` and its lock file carry it
   too). In `CHANGELOG.md`, put what is under `[Unreleased]` under a heading with the
   version and the day, and add the link for it at the end.
2. Once that is on main, rehearse: **Actions → Release → Run workflow**. It does all of
   that but publishing.
3. Tag that commit and push the tag: `git tag v0.2.0 && git push origin v0.2.0`.

A run that fails before the image is pushed has published nothing: put it right on main,
move the tag there (`git tag -f v0.2.0`, `git push -f origin v0.2.0`) and it starts anew.
When a later job fails (PyPI, the GitHub release), put the cause right and run the failed
jobs again from the page of the run: a version that is on PyPI cannot be uploaded a second
time.

The upload to PyPI is made with an API token, kept as the secret `PYPI_API_TOKEN` of the
`pypi` environment (**Settings → Environments**), which only the job that uploads is
handed. A token for the project `dirhive` alone is enough once the first version is on
PyPI: before that the project does not exist there, and only a token for the whole account
can create it.

## Licence of contributions

DirHive is licensed under the GNU AGPL v3.0 only. By sending a contribution you agree
that it is licensed under the same terms, and you confirm that you have the right to do
so.
