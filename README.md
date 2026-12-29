# DirHive

DirHive is a self-hosted file manager and indexer for servers with large local disks:
hundreds of thousands to millions of files, browsed and sorted without waiting, through a
web interface and a REST API, for several users with access per folder.

> **Status: 0.1, the first release.** Until 1.0 the API and the database schema may
> change between minor versions. `dirhive migrate` (run by the Docker image on start)
> brings the database up to date; read the [changelog](https://github.com/de9688/dirhive/blob/main/CHANGELOG.md) before upgrading.

## Features

- **Web interface** (Vue 3, English and Chinese, light and dark, works on phones): browse
  with folder sizes, sort, select, upload files or whole folders (by button or drag and
  drop, with a choice when a name is taken), new folder, rename, move and copy (also to
  another location, with progress and cancel), move to trash, restore, empty the trash,
  download files or a zip of several, refresh one folder; a list or a thumbnail grid;
  favourites in the sidebar and a list of recently opened files; rename many items at
  once (find and replace, add text, numbering, letter case, with a preview); edit text
  files in the browser, keeping their encoding and line endings; jobs; account and API
  tokens; administration of users, access, locations and the audit log.
- **Previews**: images, video and audio play in the browser, PDF files open in the
  browser's viewer, and text files are shown with their encoding detected (UTF-8, UTF-16,
  GB18030), with previous / next through the folder. Thumbnails of images (Pillow) and
  videos (ffmpeg, if installed) are made in child processes with memory, CPU and time
  limits, from a file the server opened itself, and cached in the data folder.
- **Archives**: zip and tar (also .tar.gz, .bz2, .xz) are read by DirHive itself; 7z,
  RAR and archives split into volumes (`.7z.001`, `.part1.rar`, `.r00`, `.z01`) need the
  7-Zip program. Browse inside an archive, look at its text files and images, and extract
  it in the background into a new folder or the current one. Extraction runs in a limited
  child process into a hidden folder that is checked before it appears: links, special
  files and unsafe names are left out and nothing is replaced. Zip files with Chinese
  names written by Windows tools are read correctly. Encrypted archives (zip, 7z, RAR)
  open with their password, which is never stored; archives inside an archive can be
  extracted too, up to three levels deep.
  Extract only some files, chosen by extension or by name and path patterns (with a
  preview of what will come out), keeping the archive's folders or putting everything side
  by side. Remove files from an archive the same way, for example ads, web links and
  `__MACOSX`: a new archive is written and checked, and the original goes to the trash
  (RAR and split archives are packed again as 7z or zip). Tick files and folders in the
  archive browser to extract only those; choose whether taken names are numbered,
  skipped or replaced (into the trash); move the archive to the trash once it is
  extracted. Pack files and folders into a new zip or 7z archive on the server, with a
  password if wanted. Rename files and folders inside an archive, remove the ticked ones,
  and add files and folders to it. Pack an archive again as 7z or zip, with its password
  kept, changed or taken away, in volumes, or with only the files of a damaged archive
  that can still be read.
- **Text files**: merge files and folders of text files into one new UTF-8 file, removing
  repeated lines (also ignoring case), spaces at the ends of lines and empty lines; on
  the way, keep only some columns (`user:pass` → `user`), find and replace (also with
  regular expressions), keep or drop lines with given words, drop lines too short or too
  long, remove repeats by some columns only (one line per e-mail, the first or the last
  kept), tidy many files each on its own (into new files or in place), make lines upper
  or lower case, add text before and after each line, and sort
  (also by number) or shuffle. Split a file by lines, size or number of parts, or by a
  rule (first letter, e-mail or web domain, value of a column);
  compare two sets of files (lines only in A, in both, only in B, also by some columns);
  join two files by a column (add B's columns to A's lines); add only the new lines to a
  master file; count lines, repeats and the most repeated lines, or the values of a
  column or the e-mail domains, and save the counts. Text files found by a search can be
  chosen and handled the same way. Keep or find the lines whose columns are not a valid
  e-mail, phone number, number, web address, IP address, date or match a pattern; save
  the settings of a tool under a name to use them again. Lines of one structure, such as
  `address|account|password`, can be extracted or removed: the separator and columns are
  found from lines of the start, middle and end of the files (or chosen), shown with examples,
  and used once found. With several files, tick the columns to keep for each format.
  By structure can [move unmatched text files](https://github.com/de9688/dirhive/blob/main/docs/api.md#moving-unmatched-files-before-tidying)
  to a new folder in a directory you choose before tidying the rest. GB18030 and UTF-16 files are read correctly,
  also when only part of a file is in GB18030, and memory
  stays bounded for files of any size.
- **Duplicate files**: a background search per location finds files with the same
  contents. Only files that share a size are read, first their start and end, and in full
  only when those match; hard links to one file count as one copy, and hashes are kept, so
  the next search reads only what changed. The extra copies can be moved to the trash or
  replaced with hard links; each one is compared byte by byte again right before, and
  left alone if it differs.
- **Search** by name across a whole location or one folder: every word must appear in the
  name, ignoring case. Filter by type (videos, pictures, documents, archives…), size and
  date, sort by name, size or date, and from a result preview it, download it or open its
  folder. Answers come from the index, so millions of files take well under a second.
- **Share links**: send a file or folder to someone without an account, with an expiry
  date, a password and a download limit if you like, or make a link that collects files
  from others into a folder. Links survive renames and moves, and the owner sees how often
  each was used.
- **Notifications**: a message on Telegram (through your own bot) or at a webhook (JSON,
  or Slack-style text) when a job fails, when one finishes after running a while, or when
  files arrive through your share links. Each user sets up their own on the account page;
  messages that cannot be sent are tried again.
- **Network drive (WebDAV)**: open your locations in Windows File Explorer, macOS
  Finder, Linux file managers, phone apps or rclone, at `/dav/`. Devices sign in with
  WebDAV passwords made on the account page (read and write, or read only; one per
  device, revoked one by one), never the account password. Deleted and replaced files go
  to the trash, and locks let Office and Finder save in place.
- **Space analysis**: for any folder, what takes the space (folder totals include
  everything below them), the disk's free space, totals by file type and extension, the
  largest files and the files not changed for one to five years.
- **Scheduled indexing**: each location can be indexed again every 15 minutes to once a
  week. Scheduled runs skip folders whose own times show nothing was added, removed or
  renamed in them; at least once a day (`DIRHIVE_FULL_INDEX_HOURS`) the run is a full one,
  which also notices files changed in place.
- **File operations** through the API, each one checked, logged and reflected in the
  index at once: nothing is ever replaced unless asked, uploads and copies are written
  under a hidden temporary name first, and deleting moves things to a per-location trash.
- **Large files**: uploads bigger than 8 MB go up in parts that are retried after a
  network break and can be resumed later (`POST/PATCH /api/locations/{id}/uploads`); this
  also gets them past proxies that limit one request. Downloads support byte ranges, so
  they can be resumed. Folders and selections download as a zip built on the fly.
- **Copy and move in the background**: copies, and moves to another disk or location,
  run as jobs that report bytes done, can be cancelled without leaving partial files, and
  continue where they stopped when retried. A move deletes the originals only after
  everything was copied and flushed to disk.
- **Trash upkeep**: trash older than `DIRHIVE_TRASH_DAYS` is deleted by the worker, and
  abandoned resumable uploads are cleaned up (`dirhive maintenance` does it at once). What
  a killed job or upload left behind under a hidden temporary name is removed by the next
  full index run, a day later.
- **Locations**: local folders, each one added by an administrator, who can browse the
  server's folders to pick one, limit them to some folders (`DIRHIVE_ALLOWED_ROOTS`) and
  move a location to another folder later.
- **Safe file access**: every path is walked one component at a time with `O_NOFOLLOW`,
  so symbolic links are never followed and nothing outside a location can be reached.
- **Incremental indexer**: only changed entries are written; a rescan of an unchanged
  tree writes nothing. Folder sizes and counts are kept for every folder.
- **Job queue** in the database: leases with heartbeats, cancel, retry, recovery after a
  worker crash, and at most one job per target (such as one index run per location).
- **Accounts**: users, administrators, read / write / manage access per location,
  sessions with CSRF protection, two-step sign-in with an authenticator app (can be
  required), a list of signed-in browsers to sign out, API tokens, sign-in rate limiting,
  an audit log.
- **REST API**, described at `/api/openapi.json`. Listings use cursor pagination, so the
  last page is as fast as the first.
- **SQLite** (default) or **PostgreSQL**, with Alembic migrations.
- **Plugins**: Python packages that add API routes, menu pages, job kinds, permissions
  that administrators give to users, event handlers, and tables of their own. See
  the [plugin guide](https://github.com/de9688/dirhive/blob/main/docs/plugins.md) and the example in `examples/dirhive-example`.

## Requirements

- **Linux.** File access relies on Linux features (`O_PATH` directory handles,
  `renameat2`, `syncfs`, `/proc/self/fd`); other systems are not supported.
- Python 3.11 or newer, or Docker.
- Optional: **ffmpeg** for video thumbnails, and **7-Zip 22 or newer** (`7z` or `7zz`; on
  Debian and Ubuntu the `7zip` package) for 7z, RAR and split archives. The old p7zip is
  not used. The Docker image includes both.
- Optional: **PostgreSQL** instead of the built-in SQLite (tested with PostgreSQL 17).

## Quick start

### Docker Compose

```bash
git clone https://github.com/de9688/dirhive.git && cd dirhive
# Edit docker-compose.yml first: mount the folders DirHive should manage under /srv.
docker compose up -d --build
docker compose exec api dirhive create-admin --username admin
```

Then open http://127.0.0.1:8000, sign in and add a location under **Administration →
Locations**: **Browse…** shows the server's folders to pick from. The image only allows
locations inside `/srv`, `/mnt` and `/media` (`DIRHIVE_ALLOWED_ROOTS`). The compose file
explains PostgreSQL, ownership of the mounted folders and HTTPS.

### With pip

```bash
python3 -m venv /opt/dirhive && . /opt/dirhive/bin/activate
pip install dirhive                 # or 'dirhive[postgres]' for PostgreSQL
export DIRHIVE_DATA_DIR=/var/lib/dirhive
dirhive migrate
dirhive create-admin --username admin
dirhive add-location --name media --root /srv/media
dirhive worker &                    # runs background jobs
dirhive index media                 # queue the first index run
dirhive serve --port 8000           # web interface and API on 127.0.0.1:8000
```

Put a reverse proxy with HTTPS in front of `dirhive serve`: session cookies are sent over
HTTPS only unless `DIRHIVE_COOKIE_SECURE=false`. [Installation](https://github.com/de9688/dirhive/blob/main/docs/installation.md) has
systemd units, nginx and Caddy examples, backups and upgrades. PyPI and the image registry
hold [releases](https://github.com/de9688/dirhive/releases) only; it also says how to
install from a clone of the repository.

## Documentation

- [Installation](https://github.com/de9688/dirhive/blob/main/docs/installation.md): Docker, pip, systemd, reverse proxy, backups, upgrades
- [Configuration](https://github.com/de9688/dirhive/blob/main/docs/configuration.md): every setting
- [API](https://github.com/de9688/dirhive/blob/main/docs/api.md): tokens, examples, the OpenAPI description
- [WebDAV](https://github.com/de9688/dirhive/blob/main/docs/webdav.md): connecting Windows, macOS, Linux and phones as a network drive
- [Plugins](https://github.com/de9688/dirhive/blob/main/docs/plugins.md): extending DirHive
- [Contributing](https://github.com/de9688/dirhive/blob/main/CONTRIBUTING.md) and [security](https://github.com/de9688/dirhive/blob/main/SECURITY.md)

## Known limitations

- Locations are local folders only; remote storage (S3, WebDAV, SFTP) is planned.
- Search is by name only, not by what files contain.
- A quick (scheduled) index run does not notice a file changed in place until the next
  full run, because changing a file's contents does not change its folder.
- Job progress is polled every one or two seconds; there is no live push.
- With PostgreSQL, a path longer than about 2,700 bytes cannot be indexed (a limit of
  PostgreSQL's B-tree indexes); SQLite has no such limit.
- Previews are chosen by file extension.
- Share links that collect files take single files; a folder dropped on the page is
  skipped. Links are not sent by email: copy them and send them yourself.

## License

DirHive is free software under the GNU Affero General Public License v3.0 only
(`AGPL-3.0-only`). See [LICENSE](https://github.com/de9688/dirhive/blob/main/LICENSE).

---

## 中文简介

DirHive 是一款自托管的文件管理和索引系统，面向本地盘很大、文件很多（几十万到上百万个）的 Linux 服务器，
提供网页界面和 REST 接口，支持多用户、按存储位置授权。当前是第一个版本 0.1，1.0 之前接口和数据库结构可能变化，
升级前请看更新日志。

功能：网页界面（中英文、深浅色、手机可用；浏览、文件夹大小、排序、上传文件和整个文件夹、新建、重命名、
移动和复制（可跨存储位置，后台进行，可看进度、可取消）、回收站、下载和打包下载、刷新单个文件夹、任务、账号、
用户和权限、存储位置、操作日志）；收藏（侧栏里直接打开，重命名和移动后照常可用）和最近打开的文件；
批量重命名（查找替换、加前后缀、编号、大小写，改之前先预览，互换名称也行）；在网页里编辑文本文件（2 MB 以内，
保留原来的编码和换行符，别人改过会先提醒，第一次保存前的版本进回收站）；预览（图片、视频、音频、PDF、文本，自动识别编码）和缩略图（在受限的子进程里生成）；
压缩包（zip、tar 直接读，7z、RAR 和分卷需要 7-Zip；包内浏览、预览，后台解压，链接和不安全的文件名不会解压出来，
不覆盖已有文件；加密的输入密码后打开，密码不保存）；重复文件（按内容查找，多余副本移到回收站或换成硬链接，动手前逐字节再比一次）；
分享链接（文件或文件夹发给没有账号的人，可设有效期、密码、下载次数；也可以生成「收集文件」链接让别人上传到指定文件夹，
看不到已有文件、不覆盖；重命名和移动后链接照常可用）；
任务通知（任务失败、较长的任务完成、有人通过分享链接传文件时，发到自己的 Telegram 机器人或 Webhook，发不出去会重试）；
网络盘（WebDAV，在 Windows 资源管理器、macOS 访达、Linux 文件管理器、手机应用或 rclone 里当成一个盘用；用账号页生成的 WebDAV 密码登录，可选只读，每台设备一个，删除和被覆盖的文件进回收站，见 [docs/webdav.md](https://github.com/de9688/dirhive/blob/main/docs/webdav.md)）；按文件名搜索（整个位置或某个文件夹，可按类型、大小、修改时间筛选，结果里直接预览、下载或打开所在文件夹，几百万个文件也不到一秒）；
空间分析（文件夹按大小排序、磁盘剩余、按类型和扩展名统计、最大的文件、很久没动过的文件）；
定时重新建立索引（每个位置单独设置，没改动的文件夹直接跳过，每天至少完整检查一次）；
大文件分片续传和断点下载；不跟随符号链接的安全文件访问；只写变化的增量索引；带租约和心跳的任务队列；
两步验证（手机验证器 App，10 个恢复码，可要求管理员或所有人开启）和登录设备管理；API 令牌；
审计日志；插件接口；SQLite 或 PostgreSQL；Docker 部署。

安装和配置见 [docs/installation.md](https://github.com/de9688/dirhive/blob/main/docs/installation.md) 和 [docs/configuration.md](https://github.com/de9688/dirhive/blob/main/docs/configuration.md)。
许可证为 AGPL-3.0。
