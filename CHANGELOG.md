# Changelog

All notable changes are listed here. Versions follow [semantic versioning](https://semver.org);
until 1.0, minor versions may change the API and the database schema (`dirhive migrate`
upgrades the database).

## [Unreleased]

### Added

- Search by name in a location or a folder, with filters for type, size and date, sorting,
  and counts; the web interface previews, downloads or opens the folder of a result.
- Space analysis: a folder's contents by size, the disk's free space, totals by type and
  extension, the largest files and files not changed for years.
- Scheduled indexing per location, with quick runs that skip unchanged folders and a full
  run at least every `DIRHIVE_FULL_INDEX_HOURS` (24). `dirhive index --quick` and
  `{"quick": true}` in `POST /api/locations/{id}/index` run one by hand.
- Database revision 0006: three indexes of the entries table for search and space
  analysis. On a large database the upgrade takes a while (about 30 seconds per three
  million entries) and the database grows by about a third.
- Share links: a link to a file or folder that anyone can open without an account, with
  an expiry date, a password and a download limit if wanted; or a link that collects
  files into a folder, with a space limit, where visitors see nothing of what is there and
  nothing is overwritten. Links keep working when the item is renamed or moved, and stop
  when their owner loses access. "Share links" in the menu lists them;
  administrators see everyone's. Each location can turn sharing off.
- Two-step sign-in with an authenticator app (time-based codes, RFC 6238), with ten
  single-use recovery codes. `DIRHIVE_TWO_FACTOR=admins` or `all` requires it.
  Administrators can reset it for a user who lost their phone.
- The account page lists the browsers signed in, with their address and last activity,
  and signs out any of them; administrators can sign a user out everywhere.
- Database revision 0007: the shares table, the two-step columns of users, and the last
  activity of sign-ins.
- Notifications: each user can have messages sent to a Telegram chat, through their own
  bot (the setup finds the chat ID), or to a webhook (DirHive JSON or Slack-style text,
  signed with HMAC-SHA256 if wanted), when jobs fail, finish after running at least a set
  time, or are cancelled, for their own jobs or every job they can see, and when files
  arrive through their share links. Messages wait in the database; the worker sends them
  within seconds and tries again for about an hour. `DIRHIVE_PUBLIC_URL` adds links to
  them, `DIRHIVE_TELEGRAM_API` points to another Bot API server, and webhooks reach
  private addresses only with `DIRHIVE_WEBHOOK_PRIVATE_ADDRESSES`.
- Database revision 0008: notification channels and the messages to send.
- WebDAV at `/dav/` (RFC 4918, classes 1 and 2), to use DirHive as a network drive in
  Windows, macOS, Linux, phone apps and rclone. The top level lists the user's locations.
  Clients sign in with WebDAV passwords (API tokens with the new scope `dav`, or
  `dav_read` for reading only), made on the account page, which the REST API refuses; the
  account password never works there, and wrong passwords are limited like sign-ins.
  Access follows the grants; deleted and replaced files go to the trash (except empty
  files and `.DS_Store`, `._*`, `Thumbs.db`, `desktop.ini`); copies and moves work within
  and between locations; locks are kept in the database; Windows file times are kept.
  Everything updates the index, the audit log (`"via": "webdav"`) and plugin events.
  `DIRHIVE_WEBDAV=false` turns it off. See docs/webdav.md.
- `POST /api/auth/tokens` takes a `scope` (`api`, `dav`, `dav_read`), and tokens are
  listed with theirs.
- Database revision 0009: WebDAV locks, and the scope of API tokens (existing tokens get
  `api`).
- Favourites: star files and folders to find them in the sidebar and on the new
  "Favourites" page; they follow renames and moves and stay, marked missing, while the
  item is in the trash. "Recent" lists the files you showed, edited or downloaded (the
  newest 100; only you see them). API: `/api/favorites` and `/api/recent`.
- Batch rename: select several items of a folder and rename them all, by find and replace
  (plain text or a regular expression), adding text before or after the name, numbering
  or letter case, with the new names shown first and conflicts marked. Swaps and chains
  of names work. API: `POST /api/locations/{id}/rename-batch`.
- Editing text files in the browser (up to 2 MB): from the preview or the selection bar,
  and "New text file". The encoding (UTF-8, GB18030, UTF-16), byte order mark and line
  endings are kept; files that would not come back byte for byte are not opened for
  editing. A save made after someone else changed the file asks before replacing their
  version, and the first save of each editing session puts the old version in the trash.
  API: `GET`/`PUT /api/locations/{id}/edit`.
- A new version of a file (an upload or WebDAV save that replaces it, or an edit) keeps
  the permissions of the file it replaces.
- Database revision 0010: the favorites and recent_items tables.
- Storage: `set_mtime` in the adapter interface, and a full disk is reported as
  `507 no_space` instead of a general error.
- New dependency: [segno](https://pypi.org/project/segno/) (BSD) draws the QR code for
  setting up two-step sign-in.

### Changed

- The `job.finished` event is now also sent for jobs given up on because their worker
  stopped responding, and for queued jobs that are cancelled before they start.

### Fixed

- With SQLite, indexing a large tree could fail with "database is locked": the indexer
  kept its write lock while reporting progress and while reading the next folder from
  disk, so the job's progress, its lease and other writes (sign-ins, uploads) had to wait.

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
