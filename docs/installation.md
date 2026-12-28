# Installation

DirHive runs on Linux. It has two programs that share one database and one data folder:

- `dirhive serve`, the web interface and the API;
- `dirhive worker`, which runs the background jobs (indexing, copies and moves,
  extraction, duplicate searches, cleanup).

Both need to read, and for changes write, the folders you add as locations. Run them as
an ordinary user that owns those folders (or has access to them), never as root.

## Docker Compose

```bash
git clone https://github.com/de9688/dirhive.git && cd dirhive
```

Edit `docker-compose.yml`:

1. Under `volumes`, mount each folder DirHive should manage, at the same path inside the
   container, for example `- /srv/files:/srv/files`. Mount them under `/srv`, `/mnt` or
   `/media`: the image only lets locations be inside these (`DIRHIVE_ALLOWED_ROOTS`; set
   it to `""` to allow any folder of the container).
2. The containers run as uid and gid 1000. If the folders belong to someone else, set
   `DIRHIVE_UID` and `DIRHIVE_GID` (in the environment or a `.env` file next to the compose
   file) to their owner. DirHive's own data volume is given to that user each time the
   containers start, by the `data-owner` service: it ends at once, and is the only one that
   runs as root, with that volume and no network.
3. Sign-in cookies are sent over HTTPS only. Browsers such as Chrome keep them on
   http://localhost and http://127.0.0.1 as well, so the steps below work on the server
   itself. To try DirHive from another machine over plain HTTP on a trusted network, start
   it with `DIRHIVE_COOKIE_SECURE=false docker compose up -d` (the sign-in page says so
   when the browser drops the cookie).

Then:

```bash
docker compose up -d --build
docker compose exec api dirhive create-admin --username admin
```

Open http://127.0.0.1:8000, sign in, and add a location under **Administration →
Locations** (for example `/srv/files`, or pick it with **Browse…**); its first index run
starts by itself. Locations cannot be inside one another, or contain DirHive's data folder.

The `api` container brings the database up to date each time it starts (turn that off with
`DIRHIVE_AUTO_MIGRATE=0`); the `worker` container waits for it.

**PostgreSQL**: set `POSTGRES_PASSWORD` (in `.env`), uncomment `DIRHIVE_DATABASE_URL` in
the compose file and start with `docker compose --profile postgres up -d --build`.

**Prebuilt image**: each [release](https://github.com/de9688/dirhive/releases) is published
as `ghcr.io/de9688/dirhive` (tags `latest`, `0.1`, `0.1.0`, …) for `linux/amd64` and
`linux/arm64` (64-bit Raspberry Pi OS, ARM servers, Docker Desktop on Apple silicon); Docker
picks the right one. To use it instead of building, replace `build: .` and `image:` in the
compose file with `image: ghcr.io/de9688/dirhive:0.1`. While the releases page is empty
there is no image to pull: build it as above.

The image includes ffmpeg (video thumbnails) and 7-Zip (7z, RAR and split archives), and
is about 240 MB to download, 930 MB on disk; most of that is ffmpeg and the libraries it
brings. Without video thumbnails it is about 75 MB to download, 300 MB on disk:

```bash
docker build --build-arg TOOLS="7zip 7zip-rar" -t dirhive:latest .   # 7-Zip only
docker build --build-arg TOOLS= -t dirhive:latest .       # neither
```

`docker build` makes an image for the machine it runs on. To build the ARM image on an
x86 machine, register QEMU emulation first (`docker run --privileged --rm
tonistiigi/binfmt --install arm64`), then
`docker buildx build --platform linux/arm64 -t dirhive:latest .`. Expect it to take
10–15 minutes, since the system packages and Python dependencies install under emulation.

## With pip

The Python package comes with each [release](https://github.com/de9688/dirhive/releases),
as `dirhive` on PyPI. While the releases page is empty, or to run the code as it is in the
repository, install from a clone instead: build the web interface into the package first
(`cd web && npm ci && npm run build`, with Node 22), then give `pip` the folder in place
of the name (`/opt/dirhive/bin/pip install '.[postgres]'`).

```bash
sudo useradd --system --home-dir /var/lib/dirhive --create-home dirhive
sudo python3 -m venv /opt/dirhive
sudo /opt/dirhive/bin/pip install 'dirhive[postgres]'    # or just dirhive for SQLite only
sudo apt install ffmpeg 7zip                              # optional: video thumbnails, 7z/RAR
sudo apt install 7zip-rar   # Debian (non-free) and Ubuntu (multiverse): RAR, which Debian's 7zip cannot extract

sudo -u dirhive env DIRHIVE_DATA_DIR=/var/lib/dirhive /opt/dirhive/bin/dirhive migrate
sudo -u dirhive env DIRHIVE_DATA_DIR=/var/lib/dirhive /opt/dirhive/bin/dirhive create-admin --username admin
```

### systemd

Put the settings in `/etc/dirhive.env`, readable by root and the `dirhive` user only:

```ini
DIRHIVE_DATA_DIR=/var/lib/dirhive
# DIRHIVE_DATABASE_URL=postgresql+psycopg://dirhive:secret@127.0.0.1/dirhive
DIRHIVE_TRUST_PROXY_HEADERS=true
```

`/etc/systemd/system/dirhive.service`:

```ini
[Unit]
Description=DirHive web interface and API
After=network.target

[Service]
User=dirhive
EnvironmentFile=/etc/dirhive.env
ExecStartPre=/opt/dirhive/bin/dirhive migrate
ExecStart=/opt/dirhive/bin/dirhive serve --host 127.0.0.1 --port 8000
Restart=on-failure
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
# The data folder and every location DirHive may change:
ReadWritePaths=/var/lib/dirhive /srv/files

[Install]
WantedBy=multi-user.target
```

`/etc/systemd/system/dirhive-worker.service` is the same with `Description=DirHive
background jobs`, `After=dirhive.service`, no `ExecStartPre` and
`ExecStart=/opt/dirhive/bin/dirhive worker`.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now dirhive dirhive-worker
```

If a location is under `/home`, change `ProtectHome=read-only` to `ProtectHome=no` or add
its path to `ReadWritePaths`.

## Reverse proxy

Serve DirHive over HTTPS through a reverse proxy, and set
`DIRHIVE_TRUST_PROXY_HEADERS=true` so the audit log and the sign-in limits see the real
client address. DirHive takes the **last** address in `X-Forwarded-For`, the one your proxy
added, so a proxy that replaces the header and one that appends to it both work; what the
client sent before it is ignored. This assumes one proxy in front of DirHive. Without the
setting, every client counts as the proxy, and DirHive logs a warning.

**Share links** are opened by people without an account, at `/s/…` (the page) and
`/api/s/…` (its data), and the page needs `/assets/…` and `/favicon.svg`. If the proxy
puts DirHive behind its own sign-in or an IP allow-list, let those paths through, or share
links work only for people who can already reach DirHive. Match them strictly (a share
token is 22 characters of `A–Z a–z 0–9 _ -`) and refuse requests whose path holds `..`
or encoded slashes, so nothing else can be reached through them. Answers on those paths carry
`X-Robots-Tag: noindex`, so search engines do not list shared files.

**WebDAV** clients (network drives, see [WebDAV](webdav.md)) use `/dav/…`, and Windows also
sends `OPTIONS /`. They cannot get through a sign-in page or an allow-list of the proxy's
own, so let those through too if you want network drives; DirHive asks for a WebDAV
password itself. The proxy must pass the WebDAV methods (PROPFIND, MKCOL, COPY, MOVE, LOCK
and the others) and the headers `Destination`, `Depth`, `Overwrite`, `If`, `Lock-Token`
and `Timeout` through unchanged, and serve DirHive at the root of its address.

Uploads larger than 8 MB from the web interface are sent in 8 MB parts, so a 16 MB body
limit is enough for it; API clients that upload large files in one request need a higher
limit or none, and so do WebDAV clients, which upload each file in one request. DirHive
itself takes at most 16 MiB in a request that is not an upload, whatever the proxy allows.
Downloads and zip downloads are streamed and can run for a long time.

### nginx

```nginx
server {
    listen 443 ssl;
    server_name files.example.org;
    # ssl_certificate ...; ssl_certificate_key ...;

    client_max_body_size 0;          # or e.g. 16m to allow only the web interface's parts
    proxy_request_buffering off;     # stream uploads to DirHive as they arrive
    proxy_buffering off;             # stream downloads without temporary files
    proxy_read_timeout 1h;
    proxy_send_timeout 1h;
    proxy_cache off;                 # see below

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Keep nginx's proxy cache off for DirHive even if another configuration turns it on for the
whole server (some hosting panels, such as BT/aaPanel, put `proxy_cache` in the `http`
block). While it is on, nginx drops the `Range` header, so interrupted downloads start
again from the beginning, and its cache key does not tell signed-in users apart.

### Caddy

```caddy
files.example.org {
    reverse_proxy 127.0.0.1:8000
}
```

Caddy sets `X-Forwarded-For` to the client's address itself and does not trust what the
client sent, unless `trusted_proxies` is configured.

## First steps

1. Sign in as the administrator.
2. **Administration → Locations**: add a folder. Indexing starts at once; a large folder
   can take minutes (400,000 files took about 30 seconds on a test server).
3. **Administration → Users**: add users and give each one read, write or manage access
   to locations. Administrators can do everything everywhere.
4. Each user can make API tokens under their account (see [API](api.md)).

The index is kept up to date by DirHive's own changes. Changes made to the folders by
other programs show up after the next index run (**Refresh** on a folder, or the index
button on the location), so schedule `dirhive index <location>` (for example nightly with
a systemd timer or cron) if other programs write there too.

If a location is on a disk of its own and that disk is not mounted, an index run fails
("this is not the folder that was indexed, and nothing that was in it is here") instead of
taking the empty folder for the location with everything deleted: mount the disk and index
again. For a folder that really was replaced by a new, empty one, run
`dirhive index <location> --accept-empty` once.

## Monitoring

`/api/health` answers `200` with the version to anyone, signed in or not: point an uptime
check at it, or at `/`. `GET` and `HEAD` both work there.

## Backups

- **The database** (keep its backups private: it holds the share links and the keys for
  two-step sign-in): with SQLite, `dirhive.db` in the data folder. Copy it with
  `sqlite3 /var/lib/dirhive/dirhive.db ".backup /backup/dirhive.db"` while DirHive runs,
  or stop both services and copy the file. With PostgreSQL, use `pg_dump`.
- **The rest of the data folder** holds thumbnails (`thumbs/`) and temporary files
  (`tmp/`), which DirHive makes again when needed: no need to back them up.
- **The locations themselves** are ordinary folders: back them up as you would anyway. Each
  holds its trash in a hidden `.dirhive` folder at the top.

## Upgrades

1. Read the [changelog](../CHANGELOG.md) for the versions in between.
2. Back up the database.
3. Install the new version (`docker compose pull` or rebuild, or
   `/opt/dirhive/bin/pip install -U dirhive`).
4. Stop the worker, run `dirhive migrate` (the Docker image and the systemd unit above do
   this when `serve` starts), then start both again.
