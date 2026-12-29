# API

Everything the web interface does goes through the same REST API, under `/api`. The full
description, with every route, parameter and answer, is the OpenAPI document at
`/api/openapi.json` on your server; load it into any OpenAPI viewer or client generator.

## Signing in with a token

Make a token in the web interface under your account (**API tokens**), or with the API
while signed in. The token is shown once; DirHive stores only a hash of it.

Send it in the `Authorization` header:

```bash
export DIRHIVE=https://files.example.org
export TOKEN=dh_...
curl -H "Authorization: Bearer $TOKEN" $DIRHIVE/api/auth/me
```

A token acts as the user who made it, with that user's access, until it expires or is
revoked (`DELETE /api/auth/tokens/{id}`). Requests with a token need no CSRF header.
What decides who can sign in is left to a signed-in browser: a token cannot change the
password or two-step sign-in, see or end the browsers signed in (`403`), or make tokens;
`GET /api/auth/tokens` shows it only itself, and it can revoke only itself.

`POST /api/auth/tokens` takes `{"name": ..., "expires_days": ..., "scope": ...}`. The scope
is `api` (the default: the REST API, and WebDAV), `dav` (WebDAV only) or `dav_read`
(WebDAV, reading only); the last two are the **WebDAV passwords** of the account page,
and the API answers them with `401 invalid_token`. Tokens are made only from a signed-in
browser session. See [WebDAV](webdav.md).

Browsers sign in with `POST /api/auth/login` instead, which sets a session cookie and
returns a `csrf_token`; every request that changes something must then send it back in
the `X-CSRF-Token` header.

## Answers and errors

Answers are JSON. Errors have one shape, with a stable `code` to act on:

```json
{"error": {"code": "not_found", "message": "this file does not exist", "request_id": "..."}}
```

`503` with code `busy` means the server is busy making thumbnails or reading archives: try
again a little later (a thumbnail that takes more than 20 seconds to make is answered this
way too, and is there for the request that asks again). `429` (`too_many_attempts`) comes
from sign-in after too many failed attempts, and from the requests that ask for the
password again (a new password, two-step sign-in) after too many wrong passwords or codes.
`422 invalid_request` is a request that does not have the shape it should, also an id too
large to be one. A request body that is not an upload may be 16 MiB (`413 too_large`);
uploads are streamed and have their own limit (`DIRHIVE_MAX_UPLOAD_MB`).

Paths are always relative to the location's top folder, with `/` between parts and no
leading slash (`""` is the top folder itself).

## Examples

```bash
H="Authorization: Bearer $TOKEN"

# The locations you can see, and your access to each
curl -H "$H" $DIRHIVE/api/locations

# A folder's contents, largest first, 200 at a time
curl -H "$H" "$DIRHIVE/api/locations/1/entries?path=Photos/2026&sort=size&order=desc&limit=200"
# The answer has "items" and "next_cursor"; pass the cursor for the next page:
curl -H "$H" "$DIRHIVE/api/locations/1/entries?path=Photos/2026&sort=size&order=desc&limit=200&cursor=..."

# Download a file (supports Range, so curl -C - can resume)
curl -H "$H" -o report.pdf "$DIRHIVE/api/locations/1/download?path=Docs/report.pdf"

# Download a folder as a zip, or some of its files and folders (names=, repeated)
curl -H "$H" -o photos.zip "$DIRHIVE/api/locations/1/zip?dir=Photos/2026"
curl -H "$H" -o two.zip "$DIRHIVE/api/locations/1/zip?dir=Photos/2026&names=Kyoto&names=cover.jpg"

# Upload a file in one request (fails if the name is taken, unless overwrite=true, which
# moves the file that is there to the trash first)
curl -H "$H" -T notes.txt "$DIRHIVE/api/locations/1/upload?path=Docs/notes.txt"

# New folder, rename, move to the trash
curl -H "$H" -H "Content-Type: application/json" -d '{"path": "Docs/2026"}' $DIRHIVE/api/locations/1/folders
curl -H "$H" -H "Content-Type: application/json" -d '{"path": "Docs/2026", "name": "Archive 2026"}' $DIRHIVE/api/locations/1/rename
curl -H "$H" -H "Content-Type: application/json" -d '{"paths": ["Docs/old.txt"]}' $DIRHIVE/api/locations/1/trash
# What is in the trash, the last deleted first (q= finds by name or folder); next_before_id
# goes into before_id for the next page, total and size are of everything found
curl -H "$H" "$DIRHIVE/api/locations/1/trash?limit=200&q=report"
# Moving and trashing take up to 1,000 paths a request (they are done while it waits);
# send more in several requests. Copying, a background job, takes up to 10,000.

# Search a location by name: every word must be in the name (ignoring case)
curl -H "$H" "$DIRHIVE/api/locations/1/search?q=invoice+2026"
# With filters: videos over 1 GB in one folder, largest first
curl -H "$H" "$DIRHIVE/api/locations/1/search?path=Media&type=video&min_size=1073741824&sort=size&order=desc"
# Without words: the 20 most recently changed files; and how many a search finds
curl -H "$H" "$DIRHIVE/api/locations/1/search?kind=file&sort=mtime&order=desc&limit=20"
curl -H "$H" "$DIRHIVE/api/locations/1/search/count?q=invoice"   # stops counting at 10,000

# Where a folder's space goes: what it holds by size, by type, and files not changed for 2 years
curl -H "$H" "$DIRHIVE/api/locations/1/space?path=Media"
curl -H "$H" "$DIRHIVE/api/locations/1/space/types?path=Media"
curl -H "$H" "$DIRHIVE/api/locations/1/space/old?path=Media&days=730"

# Copy to another location: a background job
curl -H "$H" -H "Content-Type: application/json" \
     -d '{"paths": ["Photos/2026"], "target_location_id": 2, "target": "Backup"}' \
     $DIRHIVE/api/locations/1/copy
# -> {"job": {"id": 42, "state": "queued", ...}}
curl -H "$H" $DIRHIVE/api/jobs/42          # state, progress and result
```

## Large uploads

For large files, or connections that break, upload in parts. Each part can be any size,
so this also works through proxies that limit the size of one request:

```bash
# 1. Announce the file
curl -H "$H" -H "Content-Type: application/json" \
     -d '{"path": "Videos/big.mkv", "size": 7516192768}' $DIRHIVE/api/locations/1/uploads
# -> {"id": "UPLOAD", "offset": 0, ...}

# 2. Send parts in order; Upload-Offset says where each one starts
curl -H "$H" -X PATCH -H "Upload-Offset: 0" --data-binary @part1 $DIRHIVE/api/locations/1/uploads/UPLOAD
# -> {"offset": 8388608, "complete": false}

# 3. After a break, ask where to go on from
curl -H "$H" $DIRHIVE/api/locations/1/uploads/UPLOAD
```

The file appears under its name only when the last byte has arrived; until then it is a
hidden temporary file. With `"overwrite": true` it then takes the place of a file of that
name, which goes to the trash. A part sent at the wrong offset is refused with `409
offset_mismatch` and the right offset in `details`. Unfinished uploads are removed after
`DIRHIVE_UPLOAD_EXPIRE_HOURS` without activity, or at once with `DELETE`.

## Share links

A share link gives anyone who has it a file or folder to download, or a folder to upload
into, without an account. Making one needs read access (download) or write access (collect
files) to the item, and the location's `sharing` option (on unless turned off).

```sh
# A folder for 7 days, with a password and at most 3 downloads
curl -H "$H" -H 'Content-Type: application/json' -X POST $DIRHIVE/api/locations/1/shares \
  -d '{"path": "photos/2026", "expires_at": "2026-12-25T00:00:00Z", "password": "s3cret", "max_downloads": 3}'
# -> {"id": 5, "token": "TOKEN", "url": "/s/TOKEN", "problem": null, ...}

# A link that collects up to 500 MB in up to 50 files into a folder
curl -H "$H" -H 'Content-Type: application/json' -X POST $DIRHIVE/api/locations/1/shares \
  -d '{"path": "inbox", "kind": "upload", "upload_limit_mb": 500, "max_uploads": 50, "note": "scans from the office"}'

# Your links (administrators: ?all=true for everyone's); the links to one item
curl -H "$H" "$DIRHIVE/api/shares?location_id=1&path=photos/2026"

# Change one (null removes a limit or the password), or delete it
curl -H "$H" -H 'Content-Type: application/json' -X PATCH $DIRHIVE/api/shares/5 -d '{"password": null}'
curl -H "$H" -X DELETE $DIRHIVE/api/shares/5
```

`problem` says why a link does not work now: `expired`, `used_up`, `full`,
`owner_lost_access`, `sharing_off`, `removed` or `missing`. People who open a link see only
that it expired or is used up; anything else answers `404 share_not_found`.

A link is of the file or folder it was made for, not of its path. It follows that through
renames and moves made in DirHive. When that goes to the trash, is deleted, moves to
another location or is found gone by an index run, the link has nothing to share from then
on (`removed`, with the time in `lost_at`), whatever is at its path later: a folder that
somebody else makes or renames there is not what was shared. It works again when what went
to the trash is restored; when DirHive puts a file where a shared file was within a minute
(an upload over it, a save, a program that deletes a file and writes it again: its new
version); and when its owner says so, with `PATCH /api/shares/5 -d '{"relink": true}'`,
which makes it the link of what is at its path now (`409 missing` if nothing is).

A link that collects files takes 1,000 files and 10 GB unless told otherwise
(`max_uploads`, `upload_limit_mb`; `null` for no limit): anyone who has it can upload.

What a link offers, for scripts (no token needed; give the password in `X-Share-Password`):

```sh
S=$DIRHIVE/api/s/TOKEN
curl -H 'X-Share-Password: s3cret' $S                          # what it is
curl -H 'X-Share-Password: s3cret' "$S/entries?path=day1"      # a shared folder's contents
curl -H 'X-Share-Password: s3cret' -OJ "$S/download?path=day1/a.jpg"
curl -H 'X-Share-Password: s3cret' -OJ "$S/zip"                # the whole folder
```

Paths are relative to the shared folder. A download counts when it asks for a file from
its first byte, or gets all of it (as for a `Range` header that is not followed); a zip
counts once. A later part of a file does not count again; with a download limit, only for
the address that began a download of that file within the last day (set
`DIRHIVE_TRUST_PROXY_HEADERS` behind a proxy, or every visitor is the same address). Links
with a download limit do not show files in the browser (`inline`, `/text`). Ten wrong
passwords from one address within 15 minutes (fifty from all addresses) pause that link's
password.

A link that collects files takes them with the same parts protocol as
[large uploads](#large-uploads), at `$S/uploads`. A name already taken gets a number
(`report (2).pdf`) and nothing is replaced; the answers give the name as it was sent, not
the one the file is kept under, which would tell a visitor what is in the folder. Files
are counted when they begin, empty ones too: `413 share_full` says what is left
(`bytes_left`, `files_left`).

Errors at `$S` carry no `details.path`: that is a path in the location, which someone who
has only the link is not told.

## Two-step sign-in

With two-step sign-in on, `POST /api/auth/login` first answers `401 two_factor_required`
for the right password; send it again with `"code"` (from the app, or a recovery code).
Turning it on: `POST /api/auth/2fa/setup` gives a new key (`secret`, `uri`, and `qr`),
then `POST /api/auth/2fa/enable` with `secret`, a `code` from the app and the `password`
turns it on and answers ten recovery codes, shown that once. `GET /api/auth/2fa` tells
the state; `/disable` and `/recovery-codes` take a code and the password. API tokens
cannot change these. Wrong passwords here and at `POST /api/auth/password` are counted
together for the user, like failed sign-ins but apart from them, and wrong codes up to
five; after that the answer is `429 too_many_attempts` until the time counted
(`DIRHIVE_LOGIN_WINDOW_MINUTES`) has passed, also for the right password or code.

The browsers signed in: `GET /api/auth/sessions`, `DELETE /api/auth/sessions/{id}`,
`POST /api/auth/sessions/end-others`, from a signed-in browser only. Administrators:
`POST /api/users/{id}/2fa/reset` and `POST /api/users/{id}/sign-out`.

## Notifications

Each user's own channels, under `/api/notifications`; nobody else sees them, administrators
included. `GET /channels` lists them. `POST /channels` makes one, with `kind`
(`telegram` or `webhook`), a `name`, `options`, and either
`"telegram": {"bot_token": ..., "chat_id": ...}` or
`"webhook": {"url": ..., "format": "json" | "slack", "secret": ...}`. `PATCH
/channels/{id}` changes what it is given (a webhook `secret` of `""` removes it),
`DELETE /channels/{id}` deletes it. Answers never contain the bot token, the webhook's
path or its secret.

```json
"options": {"scope": "mine", "failed": true, "succeeded": true, "min_minutes": 1,
            "cancelled": false, "uploads": true, "language": "en"}
```

`scope` is `mine` (jobs the user started) or `all` (every job they can see).
`POST /channels/{id}/test` sends a test message at once and answers `502 delivery_failed`
with the reason when it does not go (a webhook has 30 seconds to take it), and `429
test_in_progress` while another test of the same user is on its way;
`GET /channels/{id}/history` lists the latest messages and their state. `POST /telegram/chats` with `bot_token` (or the `channel_id` of a
saved channel) lists the chats that wrote to the bot lately, to find the chat ID.

A webhook gets a `POST` with this JSON (with `"format": "slack"`, only `{"text": ...}`):

```json
{"event": "job.finished", "channel": "Team chat",
 "text": "✅ Copy finished\n3 items: Photos → Backup / 2026\n…",
 "url": "https://files.example.com/jobs",
 "data": {"job_id": 42, "kind": "transfer", "op": "copy", "state": "succeeded",
          "location_id": 1, "location": "Photos", "seconds": 75, "...": "..."}}
```

`event` is `job.finished`, `share.uploads` or `test`. With a secret, the request carries
`X-DirHive-Signature: sha256=` and the hex HMAC-SHA256 of the body. Any `2xx` answer is a
success; `408`, `425`, `429` and `5xx` are tried again (after `Retry-After`, if given);
anything else, redirects included, gives up.

## Renaming many items

`POST /api/locations/{id}/rename-batch` gives several items of one folder new names in one
request. The names are worked out by the caller; DirHive checks them and does the work:

```bash
curl -H "$H" -H "Content-Type: application/json" -d '{"items": [
  {"path": "Photos/IMG_001.jpg", "name": "Kyoto 01.jpg"},
  {"path": "Photos/IMG_002.jpg", "name": "Kyoto 02.jpg"}]}' $DIRHIVE/api/locations/1/rename-batch
# -> {"results": [{"path": "Photos/IMG_001.jpg", "ok": true, "to": "Photos/Kyoto 01.jpg"}, ...]}
```

Up to 1,000 items, all in the same folder (else `400 mixed_folders`). Names may be swapped
or passed along (`a` to `b` while `b` becomes `c`): items whose name another item wants
step aside under a hidden name (`.dirhive-renaming-…`) first. Each item gets its own
result; an item fails, and keeps its name, when its new name is not allowed
(`invalid_name`), is wanted by another item too (`duplicate_name`), or belongs to
something that is staying (`already_exists`). Share links, favourites and recent files
follow, as with any rename.

## Editing text files

```bash
# Open: the whole file, decoded, and what is needed to save it back
curl -H "$H" "$DIRHIVE/api/locations/1/edit?path=Docs/notes.txt"
# -> {"text": "...", "encoding": "gb18030", "bom": false, "newline": "crlf",
#     "mixed_newlines": false, "version": "a3f2-1c-18b7...", "writable": true, ...}

# Save: send back the version it was opened at
curl -H "$H" -X PUT -H "Content-Type: application/json" -d '{"path": "Docs/notes.txt",
  "text": "...", "version": "a3f2-1c-18b7...", "encoding": "gb18030", "newline": "crlf",
  "keep_previous": true}' $DIRHIVE/api/locations/1/edit
# -> {"entry": {...}, "version": "<the new version>", "trash_id": 12}

# A new file: no version (fails with already_exists if the name is taken)
curl -H "$H" -X PUT -H "Content-Type: application/json" -d '{"path": "Docs/todo.md",
  "text": "# To do\n", "version": null}' $DIRHIVE/api/locations/1/edit
```

Files up to 2 MB that decode cleanly as UTF-8, GB18030 or UTF-16 (with a byte order mark)
and encode back to exactly the same bytes can be edited; others answer `413 too_large`,
`415 binary_file` or `415 unknown_encoding`. The text comes with `\n` line endings;
`newline` (`lf`, `crlf`, `cr`) and `bom` put the file's own back. If the file changed
after it was opened, saving answers `409 changed` with the file's current version in
`error.details.version` (`null` if it is gone); save again with that version to replace
it. `keep_previous` moves the version being replaced to the trash (the web interface
asks for it on the first save of each editing session). Opening needs read access,
saving write access. A replaced file keeps its permissions.

## Favourites and recent files

Each user's own; only items in locations they can still open are listed, with `exists`
checked on the disk and their paths following renames and moves.

```bash
curl -H "$H" $DIRHIVE/api/favorites
curl -H "$H" -H "Content-Type: application/json" -d '{"location_id": 1, "path": "Photos/2026"}' $DIRHIVE/api/favorites
curl -H "$H" -X DELETE $DIRHIVE/api/favorites/7

curl -H "$H" "$DIRHIVE/api/recent?limit=20"     # newest first; files that are gone are left out
curl -H "$H" -H "Content-Type: application/json" -d '{"location_id": 1, "path": "Docs/notes.txt"}' $DIRHIVE/api/recent
curl -H "$H" -X DELETE $DIRHIVE/api/recent/31   # one; DELETE /api/recent clears the list
```

A user can have 500 favourites (`409 too_many`); the newest 100 recent files are kept.
The web interface adds a file to the recent list when it is shown for a moment, edited or
downloaded.

## Choosing files inside archives

Extracting and removing files take the same rules: `extensions` (`["txt", "jpg"]`, a file
whose name ends with one) and `patterns`, any of which may match, case ignored. A pattern
without `/` matches the name of a file or folder at any depth (`*.url`, `__MACOSX`,
`Thumbs.db`); one with `/` matches the whole path from the top (`docs/old/*`,
`ads/readme.txt`); one ending in `/` matches only folders. `*`, `?` and `[abc]` work as in
the shell. A folder that matches takes everything below it, also when the archive does
not list the folder itself. At most 200 rules of 512 characters each.

```bash
# Extract only the text files and pictures, all side by side in a new folder
curl -H "$H" -H "Content-Type: application/json" -d '{"path": "in/photos.zip",
  "extensions": ["txt", "jpg", "png"], "flatten": true}' $DIRHIVE/api/locations/1/extract

# Remove the ads and clutter: a new archive is written and checked, the original goes to the trash
curl -H "$H" -H "Content-Type: application/json" -d '{"path": "in/photos.zip",
  "extensions": ["url", "html"], "patterns": ["__MACOSX", "广告/"]}' $DIRHIVE/api/locations/1/archive/clean
```

Extraction without rules takes everything, as before; with rules that choose no file the
job fails with `no_match`. `flatten` puts every file straight into the target, numbering
names that are taken ("readme (2).txt"). What macOS adds to the archives it makes
(the `__MACOSX` folder, `._name` files and `.DS_Store`) is left out, with rules or without;
`"skip_junk": false` extracts it too. The result counts it in `junk_skipped`.

`entries` extracts only the entries ticked in the archive browser: paths as the listing
shows them (without `./`), each a file or a folder with everything below it. With rules
too, only what both choose is extracted.

```bash
# Two folders and a file from the archive, into this folder; taken names are replaced
# (what was there goes to the trash), and the archive goes to the trash afterwards
curl -H "$H" -H "Content-Type: application/json" -d '{"path": "in/photos.zip",
  "entries": ["2024", "2025/may", "readme.txt"], "into_folder": false,
  "on_conflict": "replace", "trash_source": true}' $DIRHIVE/api/locations/1/extract
```

`on_conflict` says what happens to a top-level item (a file or folder that lands in the
target folder) whose name is taken: `rename` (the default) gives the new one a number,
`skip` leaves what is there and drops the new one, `replace` moves what is there to the
trash first. A folder that is there is not replaced whole: the new folder's contents go
into it, the same way at every level, so what goes to the trash is only what stands where
the archive has a file (or a file where it has a folder), and everything else in the
folder stays. With `into_folder` and `skip` or
`replace`, an existing folder named after the archive is extracted into (`merged_into` in
the result) instead of making "name (2)". The result counts `renamed`, lists
`kept_existing` and `replaced`. What was replaced is in the trash list also when the job
fails part of the way.

`trash_source` moves the archive, every volume of it, to the trash once its files are out
(`trashed` in the result). A failed extraction leaves it where it is, and so does one that
left something out (a link, an unsafe name, an entry 7-Zip reported an error for, also in
an archive inside it that `nested` extracted): `source_kept` is then true. Entries left out on purpose (`skip_junk`, rules, `entries`) do
not count. A disk that fills up while extracting fails the job with `not_enough_space`;
nothing of what was written is kept.

What is left out is in `skipped` ([path, why], the first 50) and counted in
`skipped_count`: links and special files; a file whose name a link in the archive has
too, or with a link above or below its name; an entry of a zip that is damaged or packed
in a way the server cannot read (the others are extracted; a damaged tar fails as a
whole); and, from 7z, RAR and split archives, a file 7-Zip did not write (its name has a
line break, which 7-Zip lists as `_`). 7-Zip is told the files to extract by name and
never extracts a link, whatever its version; the folders of such an archive are made by
DirHive, with the dates the archive has for them.

An archive may have 100,000 entries (`too_many_entries`) and make 100,000 folders, every
level of every path counted once and the archives inside it (`nested`) included
(`too_many_folders`; an archive inside that would pass the limit is skipped). An archive
split into more than 200 volumes is not opened (`too_many_volumes`).

`archive/clean` needs at least one rule (`400 no_rules`). zip and tar archives are copied
entry by entry without what the rules choose (zip names are then stored as UTF-8, tar
keeps its compression); 7z archives are rewritten by 7-Zip. RAR and split archives cannot
be changed, so the entries that stay are extracted and packed again as `convert_to` (`7z`,
the default, or `zip`); links and special files are then left out. The new archive is
listed before anything is replaced and must hold exactly the files that stay
(`verify_failed` otherwise, and nothing changes). With `replace` (the default) every
volume of the original goes to the trash and the new archive takes its name (or
`name.7z`); with `"replace": false` the new one is saved next to it as "name (2).zip". The
job fails with `nothing_left` when no file would stay and `encrypted_readonly` for
encrypted archives. Its result has `path`, `removed`, `removed_bytes`, `kept`,
`old_size`, `new_size`, `converted` and `trashed`. Both need write access. Besides the
rules, `entries` removes entries ticked in the archive browser (as for extraction).

Jobs that write an archive anew (`archive/clean`, `archive/edit`, `archive/convert`) run
one at a time for each archive, each on what the one before it left. If the archive is
another file by the time the new one is ready (an upload replaced it, say), the job fails
with `changed` and nothing is replaced.

## Archives inside archives

`"nested": 1` (to 3) extracts the archives found among the extracted files too, each into
a new folder next to it named after it ("inner.zip" becomes "inner/"), after which the
inner archive is removed (it is a copy just made); 2 and 3 go on into what those hold.
Split archives inside, archives that cannot be read and encrypted ones without the
password are left as they are. Everything stays within the free space left and at most
500 archives; it all happens in the hidden staging folder, so it is cleaned and checked
like the rest. The result's `nested` has `extracted`, `archives`, `skipped` (path and
reason) and `skipped_count`.

## Encrypted archives

zip (ZipCrypto and AES), 7z and RAR archives with a password are opened by 7-Zip, which
is handed the password on its input, never on its command line. 7z and RAR archives can
encrypt the names too: they are then listed (`encrypted: true`, no entries) only once the
password is given.

```bash
# Check the password and keep it for this session, for listing and previews (half an hour)
curl -H "$H" -H "Content-Type: application/json" -d '{"path": "in/locked.7z",
  "password": "the password"}' $DIRHIVE/api/locations/1/archive/unlock
# Extract with it (given here, or the one given to /archive/unlock)
curl -H "$H" -H "Content-Type: application/json" -d '{"path": "in/locked.7z",
  "password": "the password"}' $DIRHIVE/api/locations/1/extract
```

`archive/unlock` answers with the listing (`unlocked: true`), `422 wrong_password` when the
password does not open the archive (the smallest encrypted file is test-read) and `429
too_many_passwords` after 20 wrong ones in ten minutes. A password is kept in the API's
memory only, for the session or token that gave it. A job is handed it in a file of its
own in the data folder (`secrets/`, readable only by DirHive), whose name goes into the
job's parameters (shown as `"password": true`) and which is removed when the job ends, so
it is never in the database. Retrying such a job (`POST /api/jobs/{id}/retry`) therefore
needs the password again: in the body (`{"password": ..., "new_password": ...}`, the
second for a job that wrote an archive with another password), or the one given to
`archive/unlock`; without either the answer is `409 password_required`, whose `details`
say which is missing. The extraction fails with `encrypted_archive` without the password
and `wrong_password` with a wrong one. Encrypted archives cannot be changed (removing,
adding, renaming: `encrypted_readonly`), but they can be packed again with another
password or none.

## Packing an archive again

```bash
# A RAR archive as 7z in volumes of 100 MB, its password kept
curl -H "$H" -H "Content-Type: application/json" -d '{"path": "in/big.rar", "format": "7z",
  "volume_mb": 100, "password": "its password", "new_password": "keep"}' \
  $DIRHIVE/api/locations/1/archive/convert
# What can still be read of a damaged zip, as a new zip next to it
curl -H "$H" -H "Content-Type: application/json" -d '{"path": "in/hurt.zip", "format": "zip",
  "rescue": true, "replace": false}' $DIRHIVE/api/locations/1/archive/convert
```

The archive (any that can be listed, split ones too) is extracted next to it, without
links and special files, packed again by 7-Zip as `format` (`7z`, the default, or `zip`)
at `level`, checked against what was extracted and only then put in its place, as for
removing entries: with `replace` (the default) every volume of the original goes to the
trash, otherwise the new one gets a free name. `password` is the archive's own (or the
one given to `archive/unlock`); `new_password` is `keep` (the default: the same one, if it
had any), `none`, or `new` with `new_password_value` (zip: ASCII only). Both are handed
to the job as described above, never stored. `volume_mb` (7z only) writes "name.7z.001",
"name.7z.002", ... of that many MB each, at most 1000 (`bad_volumes`).

A file 7-Zip reports as damaged (a wrong checksum, data cut off) fails the job with
`archive_damaged`. With `"rescue": true` those files are left out and the rest is packed;
it also works for archives that cannot be listed any more, such as a zip whose central
directory is gone (7-Zip then reads the files one after the other) or a tar that is cut
short: 7-Zip lists what it still reads, and those files are extracted. The archive must
be what its name says (a zip named `.tar` is `archive_unreadable`). An archive with
nothing readable fails with `archive_unreadable`. The result has `path` (the first
volume), `format`, `volumes` (0 for one file), `files`, `encrypted`, `rescued`, `damaged`
([name, what 7-Zip said], the first 50), `damaged_count`, `skipped`, `old_size`,
`new_size` and `trashed`. Needs write access and 7-Zip (`no_sevenzip`).

## Adding files to an archive and renaming inside it

```bash
# Rename a folder and a file inside, and add two files of in/ under "extra/"
curl -H "$H" -H "Content-Type: application/json" -d '{"path": "in/photos.zip",
  "rename": [["2024", "old/2024"], ["readme.txt", "README.md"]],
  "add": ["in/list.txt", "in/notes"], "add_to": "extra"}' $DIRHIVE/api/locations/1/archive/edit
```

`rename` takes entry paths as the listing shows them (a folder takes everything below it,
also when the archive does not list the folder itself); `add` files and folders of one
folder of the location, with all below them, under `add_to` ("" for the top). An added
file whose name the archive has replaces it (`"on_conflict": "skip"` keeps the old one).
The job fails, and nothing changes, for a name that is not there (`not_found`), a rename
into itself or inside another (`bad_rename`), two entries or a file and a folder of one
name (`name_taken`), a name that cannot be used (`invalid_name`), adding the archive to
itself (`invalid_path`) or nothing to do (`nothing_to_change`). zip and tar are copied
entry by entry with the changes (tar keeps its compression); 7z archives are extracted,
changed and packed again by 7-Zip; RAR and split archives become `convert_to` (7z or zip)
as for removing. The new archive is checked like a cleaned one and replaces the original
(to the trash) unless `"replace": false`. The result has `path`, `renamed`, `added`,
`overwritten`, `left_alone`, `skipped` (links and special files that were not added),
`old_size`, `new_size`, `converted` and `trashed`. Needs write access.

## Packing files into an archive

```bash
# A folder and a file into "photos.7z" (or zip, the default) in the same folder
curl -H "$H" -H "Content-Type: application/json" -d '{"paths": ["in/photos", "in/list.txt"],
  "name": "photos", "format": "7z", "level": 5}' $DIRHIVE/api/locations/1/archive/create
```

`paths` must all be in one folder (`400 invalid_path` otherwise); folders are packed with
everything below them, under their own name. `name` gets `.zip` or `.7z` when it does not
end with it, and a number when it is taken, in `dest` (default: that folder). `level` is 0
(store only) to 9 (smallest), default 5. zip is written by DirHive (names in UTF-8, ZIP64
for large files); 7z needs 7-Zip (`400 no_sevenzip` without it). Symbolic links and
special files are left out and listed in `skipped`. The archive is written into a hidden
folder, listed back and checked against what was packed before it gets its name
(`verify_failed` otherwise). The result has `path`, `files`, `dirs`, `bytes_in`, `size`,
`skipped` and `encrypted`. Needs write access.

`password` encrypts it (with 7-Zip): a 7z archive with its names encrypted too, a zip
archive with AES-256, which 7-Zip, WinRAR and macOS open but Windows' built-in zip folders
do not. 7-Zip takes only ASCII passwords for zip (`400 bad_password` otherwise; 7z takes
any).

## Merging text files

```bash
# Merge two files and a folder's .txt files (with its subfolders), removing repeated lines
curl -H "$H" -H "Content-Type: application/json" -d '{"paths": ["lists/a.txt", "lists/b.txt", "more"],
  "dest": "lists", "name": "all.txt", "dedupe": true, "ignore_case": true, "trim": true,
  "drop_empty": true}' $DIRHIVE/api/locations/1/text/merge

# One file: its repeated lines removed, into a new file
curl -H "$H" -H "Content-Type: application/json" -d '{"paths": ["lists/a.txt"], "name": "a.txt"}' \
  $DIRHIVE/api/locations/1/text/merge          # -> lists/a (2).txt
```

Files are read in the order given, a folder's files (`extensions`, default `["txt"]`;
`["*"]` for all; `recursive`, default true) sorted by path. Each is decoded on its own:
UTF-16 (with a byte order mark, or without one when every other byte shows it), otherwise
UTF-8 or GB18030, whichever most lines of its start, middle and end are in, and a line that
is not in it is read in the other. A file with a line of more than 64 MiB is not read as
lines of text: the job fails with `long_line` (with `each`, the file is skipped). Files that look binary are
skipped and listed in the result; a few zero bytes in a text do not make it so, and stay in its lines. The result is a new UTF-8 file in `dest` (default: the
folder of the first path) with `newline` `lf` (default) or `crlf`; a taken name gets a
number and nothing is replaced. `dedupe` (default true) keeps the first copy of each line,
`ignore_case` compares without case, `trim` removes spaces at both ends of each line,
`drop_empty` removes empty lines, `headers` starts each file's part with
`==> path <==`. Line order is kept. Large inputs (more than 64 MB) are cut into pieces
read by several helper processes at once (`DIRHIVE_TEXT_WORKERS`), with work files in the
data folder, which needs about four times the input size free (six when sorting); the
new file is the same as with one process. The result has `path`,
`files`, `lines_in`, `lines_out`, `duplicates`, `empty`, `encodings` and `skipped`.

Each line can also go through these steps, in this order (any that are left out are not
done; a request that cannot be used answers `400 bad_steps`):

```bash
curl -H "$H" -H "Content-Type: application/json" -d '{"paths": ["accounts.txt"], "name": "users.txt",
  "trim": true,
  "column": {"separator": ":", "fields": "1"},
  "replace": [{"find": "@old.example", "to": "@new.example"},
              {"find": "\\s+", "to": " ", "regex": true}],
  "filter": {"mode": "drop", "words": ["test", "^#"], "regex": true, "ignore_case": true},
  "min_length": 3, "max_length": 64, "drop_empty": true,
  "dedupe": true, "sort": "asc", "sort_numeric": false}' $DIRHIVE/api/locations/1/text/merge
```

- `column`: split each line at `separator` and keep the `fields` given, counted from 1
  (`"2"`, `"1,3"`, `"2-4"`, `"3-"`), joined by the same separator. A line with none of
  them is dropped (`no_column` in the result).
- `replace`: up to 20 replacements, done one after the other; plain text unless `regex`
  (Python syntax; `\1` in `to` refers to a group). `replaced` counts the changed lines.
  An expression (here, in `filter` or in `check`) that takes more than about ten seconds
  of processor time on one line fails the job with `slow_pattern`: some expressions, such
  as `(a+)+$`, take longer than anyone would wait on a line they almost match.
- `filter`: `keep` only the lines containing one of `words`, or `drop` them (`filtered`).
  With `regex` each word is an expression of its own: it may begin with flags (`(?i)admin`),
  and its groups and `\1` are its own.
- `structure`: `{"separator", "columns", "mode", "types"}`: a line has the structure when
  it splits into exactly `columns` columns of `separator` (and, with `types`, a list of a
  format or `null`/`"text"` per column, each column has its format). `mode` `keep` (the
  default) keeps only those lines, `drop` removes them. Applied first, on the line as
  read; `column` then picks the columns written (`"fields": "3,1"` reorders them). The
  result counts the removed lines in `structure`.
  With `{"each": true}` inside `structure`, each file uses its own separator and column
  count. An optional `separator` limits detection to that separator. `typed` checks the
  detected column types before any columns are removed. In `keep` mode, use
  `"picks": [{"separator": "|", "columns": 3, "fields": [1, 3]}]` inside `structure`
  to write columns 1 and 3 of every three-column file separated by `|`. Each entry
  matches one group from the preview by separator and column count. Give each format
  once, with at least one distinct, one-based column number in the order to write.
  Formats without an entry keep all their columns, including new formats found after
  the preview. `out` joins the selected columns with a new separator. Without it, each
  file keeps its own separator.
  The outer `each` setting controls whether each file has its own output.
- `check`: `{"format", "separator", "fields", "keep", "pattern"}`: the chosen columns of the
  line as read (before `column`; without `separator` the whole line), spaces around them
  ignored, must have `format`: `email`, `phone` (7 to 15 digits, with `+ ( ) -` and
  spaces), `mobile_cn`, `integer`, `number`, `url` (http or https), `ipv4`, `date`
  (year-month-day, a real date), `hex`, `letters_digits`, `address` (an address with any
  scheme, or a bare domain or IP with an optional port and path) or `regex` (`pattern` must match
  the whole value). A line without the columns fails. `keep` is `valid` (the default:
  the lines that fail are dropped) or `invalid` (only they are kept). The result counts
  the dropped lines in `invalid`.
- `dedupe_key`: `{"separator", "fields"}` (as for `column`): lines are repeats when those
  columns are the same (trimmed; `ignore_case` applies), and the line is kept whole, such
  as one line per e-mail of `email:password` lines. A line without the separator is its
  own first column; a line without the columns at all is never a repeat.
- `keep`: `first` (the default) or `last`: which copy of a repeat stays, in its place.
- `case`: `upper` or `lower`, after the replacements (so repeats are found and words
  matched in that case).
- `min_length`, `max_length`: in characters, after the steps above (`by_length`).
  `length_rest`: a file name; the lines dropped for their length are written to this
  second new file in `dest` instead (a taken name gets a number), through the same
  steps (repeats removed among them, sorted, and so on). The files are read a second
  time for it. Needs `min_length` or `max_length`, and not `each`. The result adds
  `rest_path`, `rest_lines` and `rest_duplicates`.
- `by_length`: a file for each line length instead of one: `name` without its extension +
  `length_suffix` (default `-{n}`, `{n}` the length) + the extension. The lines outside
  `min_length`..`max_length` are not dropped but go together to a file with `other_suffix`
  (default `-other`), as do the lengths with the fewest lines beyond 200 files. Prefix and
  suffix do not count; with `column` it is the length of the columns kept. Not with `length_rest`; `headers` are left out. The result has
  `lengths`: [length or null, file, lines].
- A `:` separator keeps a leading web address whole (its `://` and `:port` are not separators),
  so `URL:user:password` dumps split into the right columns. This holds wherever a `:` column
  separator is used (structure, column, dedupe key, compare/join keys, stats). With another
  separator, the scheme of a web address that it cut from its `//` gets its colon back
  (`https<TAB>//a.com` is `https://a.com`; for http, https, ftp, ftps, sftp, ws, wss and
  android only). With `each` every file makes its own set
  (`length_files` in all); both lengths are needed then, at most 100 apart.
- `trash_sources`: once the new file is written, move the files merged to the trash (not
  with `each`). Files that were skipped or changed meanwhile stay, and all of them do when
  no line was written. The result adds `trashed` and `trash_left`, how many stayed.
- `sort`: `asc` or `desc`, after the repeats are removed; `sort_numeric` puts lines that
  start with a number first, by its value; `ignore_case` also applies. `shuffle` puts the
  lines in a random order instead. There are no `headers` when sorting or shuffling. Large
  inputs are cut into ranges of the order, each sorted (or shuffled) by its own process.
- `prefix`, `suffix`: put before and after every line as it is written (at most 1000
  characters, no line breaks).

With `"each": true` the chosen files (and the files in the chosen folders) are tidied one
by one instead of merged: `"each_mode": "new"` (the default) writes "stem" + `name_suffix`
+ ext next to each, `"replace"` puts the result in the file's place, written out of
sight first, the original going to the trash. Either way the new file has the
permissions of its original. A file that changed after the job started
is skipped (`changed`); a job that is started again after a crash passes over the files it
had replaced already instead of tidying them a second time. These
outputs ignore `name` and `dest`. The folder for unmatched files defaults to being created
under `dest`. Files that cannot be read (binary, gone) are skipped and listed, the
others go on; the job fails with `no_text_files` only when none could be read. The result
has `each`, `replace`, `files`, `outputs` ([source, result, lines in, lines out], the first
50), the summed counts, `trashed` and `skipped`.

### Moving unmatched files before tidying

```json
{
  "paths": ["inbox"],
  "dest": "inbox",
  "name": "tidied.txt",
  "structure": {"each": true, "unmatched_parent": "review", "unmatched_folder": "Unmatched files"}
}
```

In a `text/merge` request, `structure.unmatched_folder` is an optional **folder name**.
The worker checks every selected file before writing any output. With `structure.each`
it moves the text files for which no structure was found. With a shared structure, it
moves those where fewer than 60% of sampled lines have the selected separator and
column count. Column types and line filters apply later, to individual lines.
Omit the option to keep the previous behaviour without moving files.

Use **Choose folder** to select where the new folder goes. In the API, set
`structure.unmatched_parent` to an existing directory relative to the same location's
root. Use `""` for the root or omit the field to use `dest`. In the example, the worker
moves unmatched files to `review/Unmatched files` and writes `inbox/tidied.txt`.
If the selected directory disappears before the move, the job stops.

The worker creates the folder only when there are both matching and unmatched files.
A taken name gets a number. Files keep their original contents and
subfolders relative to `dest` (relative to the location root if any moved file is outside
`dest`). They are excluded from every output mode and from `trash_sources`. Unreadable and
binary files stay where they are. If no file matches, the job fails with `no_structure`
before moving anything. If a move fails, tidying does not start. Completed moves remain
in place. The job reports `moved_count` and the actual location-relative `unmatched_folder`
separately from `skipped_count` and `trashed`.

## Splitting, comparing and counting text files

```bash
# Cut a file into parts of 100 000 lines (or "by": "bytes", or "parts": how many files)
curl -H "$H" -H "Content-Type: application/json" -d '{"path": "big.txt", "by": "lines",
  "count": 100000}' $DIRHIVE/api/locations/1/text/split      # -> folder "big (split)"

# The lines of A that are not in B
curl -H "$H" -H "Content-Type: application/json" -d '{"a": ["all.txt"], "b": ["used.txt"],
  "mode": "only_a", "name": "unused.txt"}' $DIRHIVE/api/locations/1/text/compare

# Count lines and find the ones repeated most
curl -H "$H" -H "Content-Type: application/json" -d '{"paths": ["lists"], "top": 20}' \
  $DIRHIVE/api/locations/1/text/stats

# Add the phone numbers in phones.txt to users.txt, matched by the e-mail in column 1
curl -H "$H" -H "Content-Type: application/json" -d '{"a": ["users.txt"], "b": ["phones.txt"],
  "key": {"separator": ":", "fields": "1"}, "name": "users-phones.txt"}' $DIRHIVE/api/locations/1/text/join

# Add the lines of new.txt that all.txt has not got to the end of all.txt
curl -H "$H" -H "Content-Type: application/json" -d '{"paths": ["new.txt"], "target": "all.txt"}' \
  $DIRHIVE/api/locations/1/text/append
```

`text/split` writes "stem-001.ext", "stem-002.ext", ... into a new folder (`name`, by
default "stem (split)", numbered if taken) next to the file or in `dest`. Lines are never
cut: with `bytes` a part ends after the line that reaches the size; with `parts` the file
is cut into that many parts of about the same size, each ending with the line that reaches
its share of the file (fewer parts only when the file has fewer lines than that, or lines
longer than a part near its end). The bytes are copied as they
are, so the parts keep the file's encoding; UTF-16 files are written as UTF-8. The result
has `path` (the folder), `files`, `names` (the first 20), `lines` and `encoding`; an empty
file fails with `empty_file`, a binary one with `binary_file`.

`"by": "rule"` puts each line into a file named after what `rule` finds in it instead:
`first_char` (a.txt to z.txt, 0-9.txt), `domain` (an e-mail address's domain or a web
address's host, in lower case: alice@Gmail.com goes into gmail.com.txt) or `column`
(`separator` and `field`, counted from 1: "x:red" into red.txt). Lines in which the rule
finds nothing go into other.txt. A name is cut to fit a file name (255 bytes). The lines are copied as they are, in their order; the
folder is filled out of sight and appears when it is complete. More than 1000 files fail
with `too_many_files`. The result also has `groups`, the 20 biggest as [name, lines].

`text/compare` reads the files and folders in `a` and in `b` like a merge does and writes
the lines of A that are not in B (`only_a`), that are in both (`both`), or the lines of B
not in A (`only_b`), in their order, into the new file `name` (in `dest`, by default the
folder of the first file of the side kept). `trim` (default true) and `ignore_case` apply
to the comparison; `dedupe` (default true) writes each line once. The result has `path`,
`lines_a`, `lines_b`, `lines_out` and `duplicates`. With `key` (`{"separator", "fields"}`,
as for a merge's `column`) lines are matched by those columns only and written whole, such
as the lines of A whose e-mail is in B; a line without the columns is never in the other
side.

`text/join` writes every line of A with the first B line of the same key added after it:
`key` gives A's key columns (and B's, unless `key_b` gives other ones); `take` is `rest`
(B's other columns, the default) or `line` (the whole B line), joined with A's key
separator. `unmatched` is `keep` (A's lines without a match stay as they are, the default)
or `drop`. `trim` (default true) and `ignore_case` apply to the keys. The result has `path`,
`lines_a`, `lines_b`, `lines_out`, `matched` and `unmatched`.

`text/append` adds the lines of `paths` (files and folders; `target` itself is left out)
that the master file `target` has not got to its end, each once: by the whole line, or by
`key`. The master is changed in place, not copied to the trash. What it holds is copied
byte for byte whatever its encoding, and the new lines are written in that encoding
(UTF-8, GB18030, UTF-16) with its line ends (LF or CRLF). A master that changed meanwhile
fails the job with `changed`; with nothing new the file is not touched. The result has `added`, `already` (lines the master
had), `duplicates` (repeated among the new lines), `lines_in`, `encoding` and `rewritten`
(always false now).

`text/stats` writes nothing. Its result has `lines`, `empty`, `distinct`, `repeated`
(lines that repeat an earlier one), `longest` and `average` (in characters), and `top`:
the most repeated lines, `[line, count]`, longest first by count (`top`, 1 to 100,
default 20). Like the duplicate search it reads whole files, so it needs write access.
`group` counts something else instead of whole lines: `column` (the values of the columns
in `column`, `{"separator", "fields"}`) or `domain` (an e-mail address's domain or a web
address's host); then `top` holds the most common values, `no_value` the lines without
one. `save` (a file name) also writes every value and its count, `value<TAB>count`, most
common first, next to the first chosen file (`saved` in the result).

Like a merge, `text/compare`, `text/join`, `text/append`, `text/stats` and `text/split` by a
rule run on several helper processes when their files hold more than 64 MB together
(`DIRHIVE_TEXT_WORKERS`),
with work files in the data folder; the file and result are the same as with one process.

### Finding the structure of lines

`POST /api/locations/{id}/text/detect` with `{"paths", "extensions", "recursive",
"separator"}` answers right away (it needs only read access): it reads 5000
non-empty lines (at most 8 MB) of up to 20 of the text files chosen (from the start, the
middle and the end of the list), shared out between them; of a
file with more, a third of them (and of the bytes) from its start, its middle and its end,
whole lines only. It tries `----`, `|`, Tab, `;`, `,`, `:` and space, signs one after the
other that many lines have (`---`, `||`, `=>`, `#|#`), and when none of these is found `#`,
`=`, `/`, `~`, `^`, `*`, `&`, `\` and ` - ` (or only `separator`), and gives the one most
lines split the same way with (of those about as common, the one with most columns):
`separator`, `columns`, `matching`, `lines`, `share`, `found`, `samples` (up to 5 lines
split up), `types` (each column's likely format, or `text`), `candidates` (the best five
tried) and `others` with `other_names` (files that have another structure of their own).
`found` needs 60% of the lines. When every column is plain text and the separator is one
that ordinary text has too (`,`, `:`, ...) it needs 90%, and is never so with spaces:
`unsure` then. With `separator` given 20% will do, or 60% with `each`.

With `"each": true` the preview checks up to 300 distinct files individually, sampling
up to 500 lines or 256 KB per file. It returns `groups`, `checked`, `none` (the number of
texts without a structure), `none_names` (up to five examples), `skipped`, and `more`.
In the web interface, tick the headers of each group to select its output columns.
Expand additional groups below the first five to edit them. If `more` is true, files
outside the preview may still match. The preview never moves
files. The worker makes the decision again for the entire selection when the job runs.

### Saved settings

`GET /api/text-presets` (`?tool=merge` for one tool) lists the user's own saved settings of
the text tools: `{"items": [{"id", "tool", "name", "values", "updated_at"}]}`.
`PUT /api/text-presets` with `{"tool", "name", "values"}` saves them (`201`), or replaces
the ones of that tool with that name (`200`); `values` is whatever the web page keeps (at
most 20 000 bytes as JSON, at most 100 saved settings a user).
`DELETE /api/text-presets/{id}` removes them. Nobody sees another user's settings.

## Managing locations (administrators)

`POST /api/locations` with `{"name", "root", ...}` adds a location; `PATCH
/api/locations/{id}` changes any of `name`, `root`, `enabled`, `one_filesystem`,
`index_every_minutes` and `sharing`; `DELETE` forgets it (its files stay). For
administrators every location also has `root` and `root_writable` (`false`: DirHive
cannot write to the folder, so only browsing and downloading work).

```bash
# The folders of a server folder, to choose a location's folder from ("" = the allowed
# folders, or / when there is no limit). Folders only, by name, at most 1000.
curl -H "$H" "$DIRHIVE/api/locations/server-folders?path=/srv"
# -> {"path": "/srv", "parent": null, "allowed_roots": ["/srv", "/mnt", "/media"],
#     "folders": [{"name": "files", "path": "/srv/files", "readable": true, "writable": true,
#                  "location": {"id": 1, "name": "Files"}, "inside_location": false}, ...],
#     "truncated": false,
#     "current": {"readable": true, "writable": true, "usable": false, "reason": "overlap"}}

# Move a location to another folder
curl -H "$H" -H 'Content-Type: application/json' -X PATCH $DIRHIVE/api/locations/1 \
     -d '{"root": "/srv/files-new"}'
# -> the location, with "index_job_id" of the index run that was started
```

`location` is the location whose folder this is, `inside_location` says the folder is
inside or contains one; neither can be chosen. `current.usable` says whether `path` itself
can be a location's folder (`reason` says why not). Add `exclude_id={id}` when choosing a
new folder for location `{id}`, so that its own folder does not count.

A folder that cannot be used answers `400` with code `invalid_root` and
`"details": {"reason": ...}`: `not_absolute`, `not_found`, `not_allowed` (outside
`DIRHIVE_ALLOWED_ROOTS`), `not_readable` (the message says which account DirHive runs as
and who owns the folder), `data_dir` (contains or is inside DirHive's data folder) or
`overlap` (another location).

Changing `root` drops the location's index and builds it again from the new folder (a
full index job, when the location is on); its thumbnails and unfinished uploads are
removed. Favourites, recent files and share links keep their paths, which now point into
the new folder. It answers `409` with `job_running` while the location has jobs, and with
`trash_not_empty` until its trash is emptied (the trash is kept inside the old folder). The
same folder again changes nothing.

`POST /api/locations/{id}/index` starts an index run (`"quick": true` skips folders whose
own times are unchanged; `"path"` refreshes one folder). It answers `200` with
`"existing": true` and a job that is there already when that job does what is asked: a
waiting job for the same folder or a folder above it, or, for the whole location, the
run that is going on. A quick run is not taken where a full one is asked for; one that
waits for the same folder is made a full one. Otherwise a new job is queued (`202`); the
index jobs of one location run one after the other. A run fails with `another_folder`
and leaves the index alone when the location's folder is not the folder that was indexed
(another disk, or a new folder under the old name) and holds nothing of what was at its
top: most often the disk is not mounted, and reading the empty folder it is mounted on as
"everything was deleted" would empty the index, checksums included. If the folder really
is a new, empty one, send `"accept_empty": true` (or run `dirhive index <location>
--accept-empty`). While a location is in that state, old items in its trash list are kept.
A full run also removes the hidden temporary files and folders a killed copy, extraction
or upload left in the location (`temp_removed` in the result): those a day old and older
than every job that has started and not ended, except the file of an upload that can
still be resumed.

Files can be uploaded, moved and deleted while a run goes on. A folder that is moved or
removed at the moment it is being indexed is left as the index has it and listed in the
result's `problems` (`...: moved or removed while it was being indexed; left for the next
run`); the next run, a quick one too, lists it again.

## Jobs

Long work (indexing, copies and moves between disks or locations, extraction, removing
files from archives, packing, merging, splitting, comparing and counting text files,
duplicate searches) runs as jobs. Starting one answers `202` with `{"job": {...}}` (and
`"existing": true` when the same work was already queued or running); follow it with
`GET /api/jobs/{id}` (state `queued`, `running`, `succeeded`, `failed` or `cancelled`,
plus `progress` and, at the end, `result`), stop it with `POST /api/jobs/{id}/cancel`.

A failed or cancelled job is queued again with `POST /api/jobs/{id}/retry` (`202` with the
new job), by anyone who could start one like it now: write access to the job's location
for most, to both locations for a move, manage for an index run of a whole location. A
job that had a password needs it again (see [Encrypted archives](#encrypted-archives)).

A job runs with the access its starter has when a worker takes it. If the location was
taken away from them or their account turned off while it waited, it ends `failed` with
the error `not run: ...` and nothing is done. Index runs are done whoever asked for them,
and a job that is already running is not stopped.
