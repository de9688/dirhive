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

Browsers sign in with `POST /api/auth/login` instead, which sets a session cookie and
returns a `csrf_token`; every request that changes something must then send it back in
the `X-CSRF-Token` header.

## Answers and errors

Answers are JSON. Errors have one shape, with a stable `code` to act on:

```json
{"error": {"code": "not_found", "message": "this file does not exist", "request_id": "..."}}
```

`503` with code `busy` means the server is busy making thumbnails or reading archives: try
again a little later. `429` (`too_many_attempts`) comes from sign-in after too many failed
attempts.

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

# Upload a file in one request (fails if the name is taken, unless overwrite=true)
curl -H "$H" -T notes.txt "$DIRHIVE/api/locations/1/upload?path=Docs/notes.txt"

# New folder, rename, move to the trash
curl -H "$H" -H "Content-Type: application/json" -d '{"path": "Docs/2026"}' $DIRHIVE/api/locations/1/folders
curl -H "$H" -H "Content-Type: application/json" -d '{"path": "Docs/2026", "name": "Archive 2026"}' $DIRHIVE/api/locations/1/rename
curl -H "$H" -H "Content-Type: application/json" -d '{"paths": ["Docs/old.txt"]}' $DIRHIVE/api/locations/1/trash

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
hidden temporary file. A part sent at the wrong offset is refused with `409
offset_mismatch` and the right offset in `details`. Unfinished uploads are removed after
`DIRHIVE_UPLOAD_EXPIRE_HOURS` without activity, or at once with `DELETE`.

## Jobs

Long work (indexing, copies and moves between disks or locations, extraction, duplicate
searches) runs as jobs. Starting one answers `202` with `{"job": {...}}` (and
`"existing": true` when the same work was already queued or running); follow it with
`GET /api/jobs/{id}` (state `queued`, `running`, `succeeded`, `failed` or `cancelled`,
plus `progress` and, at the end, `result`), stop it with `POST /api/jobs/{id}/cancel`.
