# Changelog

All notable changes are listed here. Versions follow [semantic versioning](https://semver.org);
until 1.0, minor versions may change the API and the database schema (`dirhive migrate`
upgrades the database).

## [0.1.0] - Unreleased

The first release.

### Files and folders

- Web interface in English and Chinese, light and dark, for desktops and phones: browse
  with folder sizes, sort, select, list or thumbnail grid.
- Upload files and whole folders (button or drag and drop), with resumable uploads in
  parts for large files; download files with resumable ranges, or several as a zip.
- New folder, rename, move, copy (also between disks and locations, in the background,
  with progress and cancel), trash with restore, emptying and a retention period.
- Nothing is replaced unless asked; new files are written under hidden temporary names
  and appear only when complete.

### Previews, archives, duplicates

- Previews of images, video, audio, PDF and text (encoding detected: UTF-8, UTF-16,
  GB18030), and thumbnails of images and videos made in limited child processes.
- Archives: zip and tar read directly; 7z, RAR and split archives with 7-Zip. Browse
  inside, preview text and images, extract in the background into a new folder or the
  current one. Links, special files and unsafe names are left out; encrypted archives are
  reported and not opened.
- Duplicate files: a search by content that reads only files sharing a size; extra copies
  can be moved to the trash or replaced with hard links after a byte-by-byte check.

### Server

- Locations (local folders) added by administrators; users with read, write or manage
  access per location; sessions with CSRF protection, API tokens, sign-in limits and an
  audit log.
- Incremental indexer that writes only what changed, with folder totals.
- Job queue in the database with leases, heartbeats, cancel, retry and recovery after a
  worker stops.
- REST API with an OpenAPI description and cursor pagination.
- SQLite or PostgreSQL, with migrations.
- Plugins: API routes, menu pages, job kinds, permissions, event handlers and tables of
  their own; an example plugin.
- Docker image and Compose file.

[0.1.0]: https://github.com/dirhive/dirhive/releases/tag/v0.1.0
