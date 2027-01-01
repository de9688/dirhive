# Configuration

DirHive is configured with environment variables. The same variables apply to
`dirhive serve`, `dirhive worker` and the other commands: give the server and the
workers the same values.

Values that are true or false accept `true`/`false`, `1`/`0`, `yes`/`no` and `on`/`off`.

## Data and database

| Variable | Default | Meaning |
|---|---|---|
| `DIRHIVE_DATA_DIR` | `./data` | Where DirHive keeps its own files: the SQLite database, thumbnails, temporary files. Created readable by the server account only, as is a new SQLite database |
| `DIRHIVE_DATABASE_URL` | SQLite file in the data folder | Another database, e.g. `postgresql+psycopg://user:pass@host/dirhive` (needs `pip install 'dirhive[postgres]'`) |
| `DIRHIVE_AUTO_MIGRATE` | `1` | Docker image only: `serve` brings the database up to date before it starts; `0` turns that off |

Inside each location, the trash is kept in a hidden `.dirhive` folder at the top, and
files being uploaded, copied or extracted are written under hidden temporary names
(`.dirhive-…`) next to where they will go until they are complete. The interface and the
API never show either. A temporary file or folder that was left behind (the server was
killed while it copied, extracted or took an upload) is removed by the location's next
full index run once it is a day old, older than every job that has started and not
ended, and not the file of an upload that can still be resumed.

## Signing in

| Variable | Default | Meaning |
|---|---|---|
| `DIRHIVE_SESSION_HOURS` | `12` | How long a sign-in lasts |
| `DIRHIVE_COOKIE_SECURE` | `true` | Send the session cookie over HTTPS only (browsers also keep it on http://localhost). Set `false` only to try DirHive over plain HTTP on a trusted network |
| `DIRHIVE_LOGIN_MAX_FAILURES` | `10` | Failed sign-ins for one user name from one address before that is paused. One address may fail five times as often in all, and one user name ten times as often from all addresses together. Attempts made while paused do not count. An IPv6 address counts as its /64 network. Wrong passwords where a signed-in user is asked for the password again are limited by the same number, per user |
| `DIRHIVE_LOGIN_WINDOW_MINUTES` | `15` | The window in which failed sign-ins are counted |
| `DIRHIVE_ADMIN_PASSWORD` | none | Read by `dirhive create-admin` instead of asking for the password |
| `DIRHIVE_TWO_FACTOR` | `optional` | Two-step sign-in: `optional` (each user decides), `admins` (required for administrators) or `all` (required for everyone). Until a required user turns it on, they can only reach their account page; API tokens and WebDAV passwords keep working |

Two-step sign-in uses an authenticator app (time-based codes, RFC 6238, six digits every
30 seconds) and gives ten recovery codes, each good for one sign-in. A code is accepted
once only, and five wrong codes for one user name in the sign-in window pause sign-ins
for that name. Someone who lost both their phone and their recovery codes can be helped by
an administrator (Users → Reset two-step sign-in); for the last administrator, run
`dirhive reset-two-factor USERNAME` on the server, which also ends that user's sign-ins.

**The database holds secrets**: the keys for two-step sign-in, the share links
themselves (so their owners can copy them again), and the Telegram bot tokens and webhook
addresses of notifications. Keep backups of it as private as the
server.

## Behind a reverse proxy

| Variable | Default | Meaning |
|---|---|---|
| `DIRHIVE_TRUST_PROXY_HEADERS` | `false` | Take the client's address from the last entry of `X-Forwarded-For`, the one the proxy added (for the audit log and sign-in limits). Turn on only when DirHive is reachable through one proxy alone |

## Background jobs

| Variable | Default | Meaning |
|---|---|---|
| `DIRHIVE_WORKER_CONCURRENCY` | `index=1,transfer=2` | How many jobs of each kind one worker runs at once, as `kind=N,...`. Kinds not listed run one at a time; `0` turns a kind off for this worker. Kinds: `index`, `transfer`, `extract`, `duplicates`, `dedupe`, and those of plugins |
| `DIRHIVE_JOB_LEASE_SECONDS` | `60` | A running job whose worker has been silent this long is given to another worker |
| `DIRHIVE_FULL_INDEX_HOURS` | `24` | Scheduled index runs are quick, but a run is a full one when the last full run of the location is older than this |
| `DIRHIVE_TEXT_WORKERS` | `0` | Helper processes one large merge, comparison, join, addition to a master file, count or split by a rule (more than 64 MB of text) runs on; also the processes compressing a large zip archive (more than 64 MB), the processes hashing files when looking for duplicates and those extracting a zip, an uncompressed tar or a 7z or RAR archive of several blocks with more than 64 MB in it. `0` means half the processors, at most 64 and no more than one per GB of free memory; `1` does the work in the job's own process, except the steps of a text job that use a regular expression of the user's: those always run in one helper, which can be stopped when an expression does not finish. Each helper holds up to about 1 GB. The result is the same whatever the number |

How often each location is indexed again is set per location, in the web interface
(Administration, Locations) or with `index_every_minutes` in `PATCH /api/locations/{id}`.
A worker that runs index jobs checks every minute which locations are due; the next run
comes that long after the last one ended.

Several workers may share one database, on one machine or several (each must see the
locations at the same paths).

## Locations

| Variable | Default | Meaning |
|---|---|---|
| `DIRHIVE_ALLOWED_ROOTS` | none (any folder); `/srv:/mnt:/media` in the Docker image | The folders locations must be inside, separated by `:` like `PATH`. Each must be an absolute path. Administrators can only add locations, and browse the server's folders, inside these. Empty means no limit |

When adding a location or changing its folder, administrators can browse the server's
folders (**Browse…**, or `GET /api/locations/server-folders`). A folder can be used when
the account DirHive runs as can read and enter it, it is inside the allowed folders, and
it neither contains nor is inside DirHive's data folder or another location. A location
whose folder DirHive cannot write to is marked read-only: it can be browsed and
downloaded from, but uploads and other changes fail.

## Uploads and trash

| Variable | Default | Meaning |
|---|---|---|
| `DIRHIVE_MAX_UPLOAD_MB` | `0` | Largest file that can be uploaded; `0` means no limit |
| `DIRHIVE_UPLOAD_EXPIRE_HOURS` | `24` | Unfinished resumable uploads idle this long are removed |
| `DIRHIVE_TRASH_DAYS` | `30` | Trash older than this is deleted for good by the worker; `0` keeps it until emptied |
| `DIRHIVE_AUDIT_DAYS` | `0` | Audit events older than this many days are deleted by the worker; `0` keeps them all. Failed sign-ins and wrong share passwords are audit events too, and anyone can cause those |
| `DIRHIVE_JOB_DAYS` | `0` | Jobs that ended more than this many days ago are deleted by the worker, with their events; `0` keeps them all. What a job found goes with it, such as the result of the last duplicate search |

## Previews and thumbnails

| Variable | Default | Meaning |
|---|---|---|
| `DIRHIVE_THUMBNAILS` | `true` | Make thumbnails of images and videos |
| `DIRHIVE_THUMBNAIL_WORKERS` | `2` | Thumbnails one server process makes at once; more requests wait up to 20 seconds, then are told to retry, and at once when 200 are waiting |
| `DIRHIVE_THUMBNAIL_MAX_MEGAPIXELS` | `100` | Images larger than this get no thumbnail |
| `DIRHIVE_THUMBNAIL_DAYS` | `60` | Thumbnails not shown for this long are deleted |
| `DIRHIVE_FFMPEG` | `ffmpeg` | The ffmpeg program for video thumbnails; `off` for none |

A picture gets 30 seconds to become a thumbnail and a video 45. One that is not made in
time, on a machine that is slow or busy just then, shows its icon and is tried again when
asked for ten minutes later, then after twice as long each time it happens again, up to a
day; the log has a warning for each. A file that cannot have one (broken, larger than
`DIRHIVE_THUMBNAIL_MAX_MEGAPIXELS`) is asked about again after a day.

## Archives

| Variable | Default | Meaning |
|---|---|---|
| `DIRHIVE_7Z` | `7z` | The 7-Zip program for 7z, RAR and split archives; `off` for none. To extract RAR, Debian's and Ubuntu's 7zip also needs the 7zip-rar package (the Docker image has it). It must be 7-Zip 22 or newer, which refuses links that point out of the folder it extracts into: p7zip and older versions are not used, and `7zz` is tried instead. Zip and tar need nothing extra |
| `DIRHIVE_ARCHIVE_TIMEOUT_MINUTES` | `360` | An extraction running longer is stopped |

## Notifications

Each user sets up their own notifications on the account page: a Telegram chat, through a
bot they make with @BotFather, or a webhook. They choose what is sent: failed jobs,
finished jobs that ran at least a few minutes, cancelled jobs, and files uploaded through
their share links (one message a minute after the last file). Scheduled index runs are
sent only when they fail.

The worker sends the messages, a few seconds after they are queued; it needs to reach
`api.telegram.org` and the webhooks. A message that cannot be sent is tried again after
30 seconds, 2, 10 and 60 minutes, then given up on; answers that will not change (a wrong
token, a chat the bot cannot write to, a webhook that answers 4xx) give up at once. Each
channel shows its messages of the last two weeks.

| Variable | Default | Meaning |
|---|---|---|
| `DIRHIVE_PUBLIC_URL` | none | The address people use to reach DirHive, such as `https://files.example.com`. Messages then link to the jobs page, or to the folder where the files arrived |
| `DIRHIVE_TELEGRAM_API` | `https://api.telegram.org` | Where the Telegram Bot API is: a [local Bot API server](https://github.com/tdlib/telegram-bot-api), or a relay where Telegram is blocked |
| `DIRHIVE_WEBHOOK_PRIVATE_ADDRESSES` | `false` | Let webhooks reach private, loopback and link-local addresses (a chat server on your own network). Off, DirHive looks up each webhook's name before sending and refuses any that points to such an address, so that users cannot make it reach services only the server can see |

Telegram is reached through `HTTPS_PROXY` (and `NO_PROXY`) when they are set; webhooks
are not, because DirHive connects to the very address it checked. Redirects are not
followed.

## WebDAV

| Variable | Default | Meaning |
|---|---|---|
| `DIRHIVE_WEBDAV` | `true` | Serve WebDAV at `/dav/`, for using DirHive as a network drive. Clients sign in with WebDAV passwords made on the account page; wrong ones count against limits like `DIRHIVE_LOGIN_MAX_FAILURES` |

See [WebDAV](webdav.md) for clients and reverse proxies. `DIRHIVE_MAX_UPLOAD_MB`
applies to WebDAV uploads too.

## Web interface

| Variable | Default | Meaning |
|---|---|---|
| `DIRHIVE_WEB_DIR` | built into the package | Serve the web interface from another folder (the output of `npm run build`) |

## Plugins

| Variable | Default | Meaning |
|---|---|---|
| `DIRHIVE_PLUGINS` | none | Plugins to load, comma separated; `*` loads every installed one |
| `DIRHIVE_PLUGIN_<NAME>_<SETTING>` | none | Settings for one plugin, given to it as `ctx.settings` (see the [plugin guide](plugins.md)) |
