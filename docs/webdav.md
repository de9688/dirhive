# WebDAV: DirHive as a network drive

DirHive serves its locations over WebDAV at `/dav/`, so they can be opened as a drive in
Windows File Explorer, macOS Finder, Linux file managers, phone apps and tools such as
rclone. The address is `https://files.example.org/dav/`; the account page shows yours.

The top level lists the locations you can open, by name, and each is a folder. What you
may do is what you may do in the web interface: read access to read, write access to
change. Locations that are turned off are not shown, nor are names that contain a slash.
Files whose names are not UTF-8 are not listed (the web interface does not show them
either), and a control character in a name is shown as `�`; the file is opened under the
address the listing gives.

## WebDAV passwords

WebDAV clients sign in with your user name and a **WebDAV password**, never your account
password. Make one on the account page, under **Network drive (WebDAV)**: give it the name
of the device and choose **Read and write** or **Read only**. Make one per device, so that
a lost one can be revoked without touching the others. The password is shown once.

- A WebDAV password opens WebDAV only; the REST API refuses it. An API token also works
  for WebDAV, as the user who made it.
- Read only keeps a device from changing anything, whatever the account may do.
- Two-step sign-in is not bypassed: WebDAV never takes the account password, and new
  WebDAV passwords are made from a signed-in browser. When the server starts to require
  two-step sign-in, existing ones keep working, as API tokens do.
- Wrong passwords are limited like sign-ins (`DIRHIVE_LOGIN_MAX_FAILURES` and
  `DIRHIVE_LOGIN_WINDOW_MINUTES`), counted apart from the sign-in page: per user name and
  address, five times that per address, ten times that per user name. A paused client gets
  `429 Too Many Requests` with `Retry-After`. Failed attempts are in the audit log as
  `dav.login`.

## What clients can do

- **Read**: list folders, download, and read parts of files (byte ranges, so downloads
  resume and media players can seek).
- **Write**: upload (streamed to disk under a hidden temporary name, and in place only once
  complete), new folders, rename and move, copy, delete. `DIRHIVE_MAX_UPLOAD_BYTES` applies.
- **Deleted and replaced files go to the trash**, so they can be restored from the web
  interface. Exceptions, deleted for good: empty files (clients make them to hold a name
  before writing) and the notes systems leave in every folder: `.DS_Store`, `._*`,
  `Thumbs.db`, `desktop.ini`. Those go by more than the name: only a file of at most
  64 KiB that starts the way such a note does is deleted for good, so another file given
  one of these names goes to the trash like any other.
- **Copy and move** work within a location and between locations. They are done during the
  request, so a large folder may take longer than a proxy or client waits; for those, use
  the web interface, which runs them as background jobs. A move to another disk copies
  first and then deletes from the original only what the copy holds. When something could
  not be copied (a link, a special file), or was added or changed in the original
  meanwhile, the answer is `403`: the copy made so far stays, and so does everything in the
  original that is not in it.
- **Locks** (exclusive and shared, on a file or on a folder with everything in it) keep two
  clients from writing the same file; Office and macOS take them before saving. They last
  at most an hour unless the client renews them, and bind WebDAV clients only: the web
  interface does not wait for them. Locking a free name creates an empty file there.
- **File times**: clients that keep a file's modification time (Windows does) have it
  kept. Other properties clients set are accepted but not stored.
- **Free space**: folders report the disk's free and used space (`quota-available-bytes`,
  `quota-used-bytes`), which Finder and Explorer show.

Everything is written to the index at once, to the audit log (`file.upload`, `file.mkdir`,
`file.move`, `file.copy`, `file.trash`, `file.delete`, with `"via": "webdav"` in the
details) and to plugin events, as in the web interface. Folders copied in are indexed in
the background.

Not offered: listing a whole tree in one request (`Depth: infinity`, which RFC 4918 lets
servers refuse). Not shown: DirHive's own folder in each location, files still being
written, and symbolic links and other special files, which DirHive never follows.

## Connecting

Use HTTPS. Windows refuses to send a password over plain HTTP, and others would send it
unencrypted.

### Windows

1. In File Explorer, right-click **This PC** and choose **Map network drive**.
2. As the folder, enter the address (`https://files.example.org/dav/`) and tick **Connect
   using different credentials**.
3. Sign in with your user name and a WebDAV password.

Windows copies files of at most 50 MB over WebDAV until the limit is raised: in the
registry, set `HKEY_LOCAL_MACHINE\SYSTEM\CurrentControlSet\Services\WebClient\Parameters\FileSizeLimitInBytes`
(DWORD) to `4294967295` (4 GB, the most it allows) and restart the **WebClient** service, or
the computer. Mapping needs that service; Microsoft has marked it deprecated, and where it
does not start by itself, start it in Services.

### macOS

In Finder choose **Go › Connect to Server** (⌘K), enter the address, choose **Connect**,
then **Registered User**, and sign in.

### Linux

- GNOME Files: **Other Locations**, then `davs://files.example.org/dav/`.
- KDE Dolphin: `webdavs://files.example.org/dav/` in the location bar.
- davfs2: `mount -t davfs https://files.example.org/dav/ /mnt/dirhive`.
- rclone:

  ```ini
  [dirhive]
  type = webdav
  url = https://files.example.org/dav/
  vendor = other
  user = alice
  pass = (the output of: rclone obscure 'dh_...')
  ```

  `rclone mount dirhive: ~/DirHive` mounts it; `rclone copy`, `sync` and `check` work
  too, and copies within DirHive are done on the server.

### Phones

The iPhone and iPad Files app connects only to SMB servers. Use an app with WebDAV, such as
Documents by Readdle or FE File Explorer, and add a WebDAV server with the address. On
Android, use a file manager with WebDAV, such as Solid Explorer.

## Behind a reverse proxy

The proxy settings in [installation](installation.md#reverse-proxy) work for WebDAV too,
if the proxy:

- passes every method through: besides GET, HEAD, PUT and DELETE, WebDAV uses OPTIONS,
  PROPFIND, PROPPATCH, MKCOL, COPY, MOVE, LOCK and UNLOCK (nginx and Caddy do; some web
  application firewalls do not);
- passes the headers `Depth`, `Destination`, `Overwrite`, `If`, `Lock-Token` and `Timeout`
  unchanged;
- serves DirHive at the root of its address, since `Destination` must point to `/dav/…`;
- sets no body size limit for `/dav/` (clients upload whole files in one request), with
  request buffering off and long timeouts, as in the nginx example.

If the proxy puts DirHive behind a sign-in of its own, let `/dav` and `/dav/…` through,
and `OPTIONS` requests for `/`, which Windows sends before it maps a drive: WebDAV clients
cannot get through a sign-in page, and DirHive asks for the WebDAV password itself.

`DIRHIVE_WEBDAV=false` turns WebDAV off; `/dav/` then answers 404.
