# Changelog

All notable changes are listed here. Versions follow [semantic versioning](https://semver.org);
until 1.0, minor versions may change the API and the database schema (`dirhive migrate`
upgrades the database).

## [Unreleased]

## [0.1.2] - 2027-01-02

### Fixed

- A thumbnail that was not made in time (a picture gets 30 seconds, a video 45), or whose
  helper program could not be started, was treated like a broken file: no thumbnail for a
  day. That is the machine being slow or busy just then, not the file: on the ARM image
  under emulation, on a busy host, one picture took 40 seconds. It is now tried again when
  asked for ten minutes later, then after twice as long each time it happens again, up to
  a day, and the log says so with a warning. A file that has no thumbnail (broken, too
  large) is asked about again after a day, as before.

## [0.1.1] - 2026-12-30

### Added

- `dirhive --version` prints the version that is installed. It starts nothing: no data
  folder is made and no database is opened.

### Fixed

- Docker: on a slow machine the health check of the image took longer than the 10 seconds
  Docker gives it (20 seconds on the ARM image under emulation, where the server itself
  answered in a tenth of a second). The container was marked unhealthy and, with Compose,
  the worker never started. The check now costs about as much as starting Python: it
  loads one module more.
- A thumbnail that took more than 20 seconds to make was answered `503 busy` with "too
  many thumbnails are being made", also when it was the only one. The message now says
  that it is still being made. Asking again, as the answer says to, had the same thumbnail
  made a second time next to the first; the second request now waits for the one being
  made.
- The web interface showed the plain icon for such a thumbnail until the folder was opened
  again. It now asks again by itself, a few times, and shows the picture once it is there.
- The installation page still said that there is no image to pull and no package on PyPI
  "while the releases page is empty".
- The Chinese summary in the README said that encrypted archives are only reported, not
  opened. They open with their password, as the English text says.

## [0.1.0] - 2026-12-29

The first release. The sections up to "Server" say what DirHive does. Those after it list
what was added, changed and fixed between 19 December 2026, when this page was first
written, and the release, for those who ran DirHive from a clone of the repository in
between.

### Files and folders

- Web interface in English and Chinese, light and dark, for desktops and phones: browse
  with folder sizes, sort, select, list or thumbnail grid.
- Upload files and whole folders (button or drag and drop), with resumable uploads in
  parts for large files; download files with resumable ranges, or several as a zip.
- New folder, rename, move, copy (also between disks and locations, in the background,
  with progress and cancel), trash with restore, emptying and a retention period.
- Rename many items of a folder at once: find and replace (text or a regular
  expression), add text, numbering or letter case, with every new name shown first.
- Edit text files up to 2 MB in the browser, keeping their encoding (UTF-8, GB18030,
  UTF-16) and line endings. A save made after someone else changed the file asks first,
  and the version from before each editing session goes to the trash.
- Favourites in the sidebar and a list of recently opened files, for each user; both
  follow renames and moves.
- Nothing is replaced unless asked; new files are written under hidden temporary names
  and appear only when complete. A new version of a file keeps the old one's permissions.

### Finding things

- Search by name in a location or a folder: every word must appear in the name, with
  filters for type, size and date, sorting and counts.
- Space analysis: a folder's contents by size, the disk's free space, totals by type and
  extension, the largest files and files not changed for years.

### Previews, archives, duplicates

- Previews of images, video, audio, PDF and text (encoding detected: UTF-8, UTF-16,
  GB18030), and thumbnails of images and videos made in limited child processes.
- Archives: zip and tar read directly; 7z, RAR and split archives with 7-Zip. Browse
  inside, preview text and images, extract in the background into a new folder or the
  current one. Links, special files and unsafe names are left out; encrypted archives are
  reported and not opened.
- Duplicate files: a search by content that reads only files sharing a size; extra copies
  can be moved to the trash or replaced with hard links after a byte-by-byte check.

### Sharing and access

- Share links to a file or folder for people without an account, with an expiry date, a
  password and a download limit if wanted; or links that collect files into a folder,
  with a space limit, where visitors see nothing of what is there and nothing is
  overwritten. Links follow renames and moves, and stop when their owner loses access;
  each location can turn sharing off.
- WebDAV at `/dav/` (RFC 4918, classes 1 and 2), to use DirHive as a network drive in
  Windows, macOS, Linux, phone apps and rclone. Clients sign in with WebDAV passwords
  made on the account page (read and write, or read only), never the account password.
  Deleted and replaced files go to the trash.
- Two-step sign-in with an authenticator app and ten recovery codes; administrators can
  require it (`DIRHIVE_TWO_FACTOR`) and reset it. The account page lists the browsers
  signed in and signs out any of them.
- Notifications on Telegram (through your own bot) or at a webhook (DirHive JSON or
  Slack-style, signed if wanted), when jobs fail, finish after running a while or are
  cancelled, and when files arrive through a share link.

### Server

- Locations (local folders) added by administrators; users with read, write or manage
  access per location; sessions with CSRF protection, API tokens, sign-in limits and an
  audit log.
- Incremental indexer that writes only what changed, with folder totals, and scheduled
  indexing per location: quick runs skip folders whose times show no change, and a full
  run comes at least once a day (`DIRHIVE_FULL_INDEX_HOURS`).
- Job queue in the database with leases, heartbeats, cancel, retry and recovery after a
  worker stops.
- REST API with an OpenAPI description and cursor pagination.
- SQLite or PostgreSQL, with migrations.
- Plugins: API routes, menu pages, job kinds, permissions, event handlers and tables of
  their own; an example plugin.
- Docker image for linux/amd64 and linux/arm64, and a Compose file.

### Locations

- Administrators can browse the server's folders when adding a location
  (`GET /api/locations/server-folders`): folders only, with whether DirHive can read and
  write each one and which are locations already.
- `DIRHIVE_ALLOWED_ROOTS` limits locations (and browsing) to some folders, separated by
  `:`. The Docker image sets it to `/srv:/mnt:/media`; unset means no limit.
- A location can be moved to another folder (`root` in `PATCH /api/locations/{id}`): its
  index is built again from the new folder; its trash must be empty and no job running.
- When a folder cannot be used, the error says why (`details.reason`: `not_absolute`,
  `not_found`, `not_allowed`, `not_readable`, `data_dir`, `overlap`); for a folder DirHive
  cannot read, which account it runs as and who owns the folder.
- Administrators see `root_writable` for each location: `false` when DirHive cannot write
  to its folder.

### Files

- The trash opens at once however much is in it: the list comes a page at a time (200,000
  items: 0.4 seconds instead of 10), with the number of items and their size, and can be
  searched by name or folder. `GET /api/locations/{id}/trash` takes `q`, `limit` (200, at most
  1,000) and `before_id`, and answers `next_before_id`, `total` and `size`: programs that read
  the whole list must follow the pages.
- Emptying the trash answers at once and deletes the files afterwards.
- Old trash is deleted as fast as it comes in: the housekeeping took at most 200 items every ten
  minutes, less than a job can put there.
- A right click on a file or folder opens a menu with what the selection bar offers: open,
  edit, download, share, favourite, copy to, rename, move to, and move to the trash. A file
  not ticked becomes the selection on its own; a ticked one keeps the selection, so the menu
  acts on all of it. The menu key and Shift+F10 open it too; Shift with a right click shows
  the browser's own menu.
- Moving or trashing more than 1,000 selected items in the web interface failed with
  "a field is not filled in correctly" (the API takes 1,000 paths a request): the page now
  sends them in parts of 1,000. Copying, a background job, takes up to 10,000 items, and a
  bigger selection is told so.
- Copying or moving a big selection is much faster: a job saved its whole list of items after
  every item, and now does so about once a second. After a crash, items finished since the last
  save are recognised instead of being copied a second time or reported missing.
- A folder loads all of itself without scrolling or a "Load more" button: the first 200
  entries show at once and the rest follow in pages of 1,000, with a note of how many are
  in so far. Ticking, select all, select by type, the tools and the selection's actions
  wait until the whole folder is in, so "all" always means the whole folder. The rows are
  drawn 500 at a time as the list is scrolled, so a folder of 50,000 entries stays quick.

### Archives and text files

- Selecting several files or a folder in **By structure** now shows column checkboxes
  for each detected format. Files with the same separator and column count share the
  selection. The API accepts `structure.picks` when keeping each file's own structure.
- By structure can now move unmatched text files to a new folder before tidying the
  rest. The job checks all files, including those beyond the preview, keeps subfolders
  and reports how many files moved with a link to the folder. Choose where to create
  this folder independently of the output file. The API accepts `structure.unmatched_folder`
  and an optional `structure.unmatched_parent` in the same location.

- Tidying many files each on its own ("each file separately", as new files or in place) is
  much faster: files are worked on at the same time by helper processes
  (`DIRHIVE_TEXT_WORKERS`) instead of one after the other, and lines many at a time. On
  generated files with 16 helpers: files of 1 MB from 9 to 79 MB/s, files of 70 MB from 12 to
  86 MB/s; the files written are the same. After a restart such a job keeps to its list of
  files, so new files are not taken for more input, and its counts go on.
- A merge no longer refuses to start for lack of space when there is enough: what its
  temporary files need is worked out from how long the lines are, not taken as four to six
  times the input.
- The jobs page shows how much of a text job is done, its speed now and about how long it
  will take; times over an hour are shown in hours and minutes.
- The structure of lines is found in more files: signs such as `---`, `--`, `||`, `::`, `#`,
  `=`, `/`, `~`, `=>`, `#|#` and ` - ` are tried too; columns of plain text split by a clear
  sign (`----`, `|`, Tab, ...) are found when 60% of the lines have them, 90% before, so long
  notes at the start or end are no hindrance. With one structure for several files, lines of up
  to 20 files from all over the selection are looked at, not only the first big one, and files
  of another format are named (`others`).
- A text with a few zero bytes in it, or in UTF-16 without a byte order mark, is no longer
  skipped as "binary" by the text tools. Archives, images, databases and the like still are.
- The jobs page says how many files a text job skipped, and why.
- When no structure is found for sure, the likely separators can be chosen with a click, with
  how many lines fit each; one chosen by hand is taken from 20% of the lines on, with a note
  of how many do not fit.
- By structure: the separator, columns and column types are found from lines of the start,
  the middle and the end of a file with more than is read (5000 lines or 8 MB, or with each
  file by its own structure 500 lines or 256 KB; a third from each), where before only its
  first lines were read. A file whose first lines are a header, notes or another format had
  the wrong structure found, or none and was skipped when each file has its own. Only whole
  lines are read, in UTF-8, GB18030 and UTF-16 alike; the sample lines shown come from all
  three places too.
- Text tools: files whose encoding is not the same all the way are read right. The encoding
  was told from the first 64 KB alone, so in a GB18030 file that starts with plain English
  text every Chinese character after that was lost, and one wrong byte near the start of a
  UTF-8 file turned all of its Chinese into other characters. It is now told from the start,
  the middle and the end, and each line that is not in it is read in the other one (UTF-8 or
  GB18030); a wrong byte costs only the character it is in. Reading UTF-8 files is faster too.
- By structure: the separator can be typed straight into a box beside the list (up to 20
  characters, such as `##` or `#|#`; `\t` is a Tab), with no need to pick "another
  separator" first. The lines are looked at again a moment after the last key (or on Enter),
  for one file, all files by one structure, or each file by its own; picking from the list
  clears what was typed, and emptying the box goes back to finding it. When no line has the
  separator typed, the page says so.
- By structure into one file, keeping the lines of one structure: a file none of whose lines
  fit is now listed as skipped (`no_line_fit`) and, with "originals to the trash", left where
  it is; before, it was counted as merged and moved to the trash with the others. Merge
  results give `skipped_why`, the files skipped by why, and the page says which were left out
  for having no line of the structure instead of calling them "not text".
- Copy with more than 10,000 items ticked: sent as several copy jobs of 10,000 each, with the
  same result as fewer, where before it said to select fewer.
- Pack and add to archive with more than 10,000 items ticked: greyed, saying how many they
  take and to pack the folder instead, where before the request failed with "a field is not
  right".
- Text tools on a folder with more than 10,000 items all ticked no longer fail with "a field
  is not right": merge, by structure and stats take the folder itself, and say so; compare,
  join and append, which need the files one by one, say how many they take.
- By structure with several files: each file is now checked against a structure of its own
  (`structure: {"each": true}`), the default when more than one file or a folder is chosen.
  Before, all the files were checked against one structure found in their first 5000 lines
  together, so files of different formats chosen together had none found, or only that of
  the first file and the others' lines were all dropped. The dialog shows the structures
  found by separator and number of columns, with some lines and files of each, and the
  files where none was found: those are skipped and left as they are. The lines kept can be
  written with one separator for all (`out`), for one merged file of one format; "the types
  found" checks each file's columns against the types found in it. One structure for all
  the files is still available for a shared format. Detect with `each: true` returns
  the structures of the first 300 files.
- Full-width punctuation now works as a column separator, like its ASCII twin: a
  full-width colon (`：`), semicolon (`；`) and comma (`，`), common in Chinese text,
  are tried when a structure is detected and offered in the separator drop-downs. Before
  this, lines such as `姓名：张三` were found to have no structure.
- A `:` column separator keeps a leading web address whole: its `://` and port no longer
  count as separators, so `URL:user:password` lines split into the right columns and are
  detected by structure. Applies wherever a `:` separator is used.
- Clearer "Merge and tidy" and "By structure" dialogs: options in groups, shorter notes next to
  the option they belong to, the names of the files a split by length will make, a warning
  when moving the originals to the trash would leave lines only there, and the reason when
  the start button is disabled.
- Merging, tidying each file, and extracting by structure can write a file for each line length (`by_length`), such
  as "merged-8 chars.txt" and "merged-9 chars.txt", with the lines outside a range together
  in one more file.
- Merging, and extracting by structure into one file, can move the original files to the
  trash afterwards (`trash_sources`). Files that could not be read or changed meanwhile
  stay, and nothing is moved when no line was written.
- Tidying or extracting each file on its own (`each`) now skips a file whose lines are all
  dropped (none fit the structure, say) and keeps its original untouched, instead of
  replacing it with, or writing next to it, an empty file. Such files are listed as skipped.
- Merging (and comparing, counting, packing) more than about a thousand small files could fail
  at once with "Too many references: cannot splice": more open files were handed to the
  helper processes than the system lets wait. The job now waits for them to take some.
- By structure: the columns to keep are ticked above the sample lines, or chosen from
  drop-downs in the order they are written (they could only be typed as numbers).
- Merging can keep the lines of another length instead of dropping them: with a shortest or
  longest length set, "Save the lines of another length to a new file" (`length_rest` in
  the API) writes them to a second new file, such as only 8-character lines in the merged
  file and the longer ones in "merged (other lengths).txt". They go through the same steps
  (repeats removed among them, sorting); the files are read twice for it.
- Large merges (more than 64 MB of text, also removing the repeats of one file, sorting,
  shuffling and tidying each file on its own) run on several processes at once: the files
  are cut into pieces between lines, each piece is read and tidied by a helper process,
  repeats are found by groups of keys, and the pieces are written back in their order. The
  new file is the same, byte for byte, as before. `DIRHIVE_TEXT_WORKERS` sets how many
  processes (half the processors by default; `1` for the old way). On a 96-processor
  server, removing the repeats of 6.4 GB (530 million lines) went from about 40 minutes
  to under 2.
- Comparing, joining, adding to a master file and counting run on several processes the
  same way when their files hold more than 64 MB, with the same file and result as before.
  On 1 GB against 0.5 GB of passwords (130 million lines), on 48 processes: comparing
  from 12 minutes to 30 seconds, joining from 17 minutes to 36 seconds, counting with
  every value saved from 13 minutes to 51 seconds.
- Splitting is faster. By lines, size or number of parts, the file is copied in large
  chunks instead of line by line (1 GB into 88 parts of a million lines: 68 s to 6 s).
  By a rule, a file of more than 64 MB is sorted into its groups by several processes
  (1 GB by first letter: 182 s to 11 s; by domain: 106 s to 8 s). The files made are the
  same as before.
- Packing a zip archive of more than 64 MB is done by several processes: each file is cut
  into 8 MB parts, deflated at the same time, and put together into one stream per file
  (1.25 GB: 61 s to 4 s, the archive about 3% larger). A file that changes while it is
  packed makes the job fail instead of giving a broken archive. Stored zips (level 0),
  encrypted zips and 7z are made as before.
- A duplicate scan with many files (or bytes) to read hashes them in several processes,
  some files at a time (40,000 files, 8.9 GB read: 30 s to 9 s). The duplicates found
  are the same.
- Extracting a zip with more than 64 MB in it fills its files with several processes: the
  folders and files are first made, empty, in the archive's order (so names that repeat or
  are unsafe are dealt with as before), then the processes each write a share of them
  (1.4 GB in 2,012 files: 7.6 s to 1.5 s, the same files). One very large file is still
  read by one process. An uncompressed tar is extracted the same way, each member read
  from where its data starts (1.4 GB: 3–4 s to 0.6 s). Compressed tars (.tar.gz, .tar.bz2,
  .tar.xz) are one stream that can only be read from the start, and are extracted as
  before; so are encrypted zips.
- A 7z archive with more than 64 MB in it whose files are packed in several blocks (one
  block a file, when it is not solid) is extracted by several 7-Zips at once, each given
  whole blocks (2.0 GB in 2,000 files packed one a block: 52 s to 2.2 s, the same files).
  A solid archive of one block is still read by one 7-Zip, which decodes it with several
  threads itself. No more 7-Zips run than free memory holds at 3 GB each.
- RAR archives that are not solid are extracted the same way, each file on its own (2.0 GB
  in 2,000 files: 18 s to 1.1 s; split into volumes, 22 s to 1.2 s); in a solid RAR each
  file needs the ones before it, and it is still read by one 7-Zip.
- The Docker image can extract RAR archives: Debian's 7-Zip lists them but cannot decode
  them, so every file failed with "Unsupported Method". The image now installs 7zip-rar,
  from Debian's non-free section (the unRAR licence allows extracting; it is not an open
  source licence); `--build-arg TOOLS="ffmpeg 7zip"` leaves it out.
- A **Toolbox** page in the left menu lists every text and archive tool with what it does
  and what it works on; picking one opens the file page with a banner saying what to tick,
  and starts the tool from there.
- The tools are easier to find: a **Tools** menu on the file page lists every text and
  archive tool with a line on what it does, greys out the ones that cannot be used yet and
  says what to tick first; with nothing ticked, the text tools work on the folder shown. In
  the selection bar the archive and text tools are grouped into two menus, each text tool
  tab has a line on what it does, and "Select by type" has a label.
- Extract or remove the lines of one structure, such as `address|account|password`
  (`structure` in the merge), optionally writing only some of the columns. The separator
  and number of columns are found from the first lines (`POST .../text/detect`), shown
  with examples and the likely type of each column; the tool starts once one is found.
- A format for addresses with any scheme or none (`address`).
- Format checks in the merge (`check`): keep the lines whose columns are a valid e-mail
  address, phone number, number, web address, IPv4 address, date or match a regular
  expression, or only the ones that are not.
- Saved settings of the text tools, per user (`/api/text-presets`), shown as "Saved
  settings" in each tab of the dialog.
- Join two text files by a column (`POST /api/locations/{id}/text/join`): every line of A
  with B's other columns (or B's whole line) added.
- Add only the new lines to a master file, by whole lines or by some columns
  (`POST /api/locations/{id}/text/append`).
- Compare by some columns only (`key`), such as the lines of A whose e-mail is in B.
- Count the values of some columns or the e-mail domains instead of whole lines
  (`group`), and save every value with its count (`save`).
- Search results: text files found can be chosen (all of them across pages too) and
  handed to the text tools.
- Extract only some files of an archive, chosen by extension or by name and path
  patterns, with a preview of what will be extracted and an option to put every file side
  by side without the archive's folders. What macOS adds to archives (`__MACOSX`,
  `._name` files, `.DS_Store`) is skipped when extracting, unless asked for.
- Remove files from an archive by the same rules (`POST /api/locations/{id}/archive/clean`).
  A new archive is written and checked before anything changes; the original goes to the
  trash or is kept next to it. zip and tar are rewritten by DirHive, 7z by 7-Zip, and RAR
  and split archives are packed again as 7z or zip.
- Merge text files and folders into a new UTF-8 file, removing repeated lines, empty
  lines and spaces at the ends of lines (`POST /api/locations/{id}/text/merge`); also
  for removing the repeats of a single file. Large inputs go through bucket files on
  disk, so memory stays bounded.
- While merging, lines can also be cut down to some columns, changed by find and replace,
  kept or dropped by words or regular expressions and by length, and sorted (A to Z or
  back, numbers by value; large inputs through sorted runs on disk).
- Split a text file by lines, size or number of parts into a new folder
  (`POST /api/locations/{id}/text/split`); compare two sets of text files
  (`POST /api/locations/{id}/text/compare`); count lines, distinct lines and the most
  repeated ones (`POST /api/locations/{id}/text/stats`). In the web interface these are
  the tabs of one "Text tools" dialog.
- Tick files and folders in the archive browser and extract only those (`entries`).
- When extracting, names that are taken can be numbered (as before), skipped, or replaced,
  what was there going to the trash (`on_conflict`); with skip or replace an existing
  folder named after the archive is extracted into. The archive, every volume of it, can
  go to the trash once it is extracted (`trash_source`).
- Pack files and folders into a new zip or 7z archive on the server
  (`POST /api/locations/{id}/archive/create`), checked before it gets its name; links
  and special files are left out.
- Encrypted archives: give the password in the archive browser to list (also 7z and RAR
  archives with encrypted names) and preview them (`POST .../archive/unlock`), or with an
  extraction. Passwords are handed to 7-Zip on its input and never stored: jobs get them
  through a file in the data folder that is removed when the job ends. Packing can
  encrypt (7z with names, zip with AES-256).
- Extract the archives inside an archive too, up to three levels (`nested`).
- Rename files and folders inside an archive and add files and folders to it
  (`POST /api/locations/{id}/archive/edit`); remove the ticked entries of the archive
  browser (`entries` for `archive/clean`). Encrypted archives cannot be changed.
- Pack an archive again (`POST /api/locations/{id}/archive/convert`): as 7z or zip, with
  its password kept, changed or taken away, split into 7z volumes, or rescuing the files
  of a damaged archive that can still be read (the damaged ones are left out and listed).
- When merging text: make lines upper or lower case, add a prefix and a suffix to each
  line, and shuffle the lines (large inputs through bucket files on disk).
- Repeats by some columns only, keeping whole lines (`dedupe_key`), and keeping the last
  copy instead of the first (`keep`).
- Tidy each chosen text file on its own (`each`): into a new file next to it, or in its
  place with the original in the trash.
- Selecting files: "Select everything in this folder" loads the rest of a long folder; a
  toolbar button selects files by extension; the text tools leave out chosen files that
  are not text instead of hiding themselves.
- Split a text file by a rule: one file per first letter, per e-mail or web domain, or
  per value of a column (`"by": "rule"` for `text/split`).

### Fixes: files that could be lost or changed

- A move to another disk deleted the whole original folder once the copy was made, also
  what had been added to it or changed in it while it was being copied (an upload still
  being written, a file another program saved). Now only what the copy holds, the same size
  and time, is deleted from the original; the rest stays where it was, and the item fails
  with `original_changed` and says how many entries stayed (`left_behind`). The same over
  WebDAV, where a move or copy that left something out answers `403` instead of `201`.
- Retrying a move that had stopped between copying and deleting the original deleted the
  original without looking for the copy. It is now copied again when the copy is gone.
- Uploading over a file (`overwrite`, also for uploads in parts) replaced it for good; the
  old version now goes to the trash, as it does over WebDAV and in the editor.
- WebDAV deleted files named like system notes (`._x`, `.DS_Store`, `Thumbs.db`,
  `desktop.ini`) for good whatever they were, so renaming a file and deleting it went
  around the trash. Only small files that start the way such notes do are deleted for good
  now. An empty file that became a folder between the check and the delete is no longer
  deleted with everything in it.
- `text/append` wrote a master file that was not UTF-8 out again as UTF-8. The master is
  now left byte for byte as it is, and the new lines are added in its encoding.
- In a GB18030 file, a line of Russian, Greek, Hebrew, Arabic or accented Latin text saved
  as UTF-8 was read as Chinese characters and written out wrong. Such lines are recognised
  where the bytes cannot be ordinary Chinese text. A word whose only other letters are ones
  like é or ü, or a Russian word of fewer than four letters, still reads as GB18030: the
  same bytes are common Chinese words.
- Tidying text files in place (`each`), stopped by a crash and started again, tidied files
  a second time that it had finished since its last saved step. It now knows each original
  by its size and time and passes over files it replaced before.
- A disk that filled up while a zip or tar archive was extracted left empty and cut-off
  files, called the job done and, when asked, moved the archive to the trash. The job now
  fails with `not_enough_space` and keeps nothing of what it wrote. An archive is only moved
  to the trash (`trash_source`) when everything in it came out; otherwise it stays and the
  result says so (`source_kept`).
- Extracting into the current folder with `replace` moved a whole folder of the same name
  to the trash, also for one new file in it. Folders are gone into now: only files the
  archive has under the same name are replaced. When such a job failed part of the way,
  what it had moved to the trash was missing from the trash list; it is listed now.
- Two jobs on one archive (remove entries and add files, say) both started from the same
  archive, and the one that finished last undid the other. They run one after the other
  now, and a job whose archive was replaced by something else meanwhile fails with
  `changed` instead of taking the new one away.
- An index run while the location's disk was not mounted read the empty folder as
  "everything was deleted" and emptied the index, checksums included; old trash items of
  that location were dropped from the trash list. The run now fails with `another_folder`
  and changes nothing (`accept_empty`, or `dirhive index --accept-empty`, for a folder
  that really is new and empty), and the trash list is kept.

### Fixes: share links

- A download limit could be passed with a `Range` header: only requests that began with
  `bytes=0-` counted, so one that is not followed (`Range: x`, and the whole file is sent),
  the last bytes (`bytes=-999999999`) or all but the first byte (`bytes=1-`) were free, as
  often as anyone liked. What counts is what is sent: all of a file, or a part from its
  first byte. A later part is free only for the address that began a download of that file
  within the last day.
- A link that collects files had no limit on their number (empty files took none of its
  space), no limit at all unless one was set, and several uploads begun at the same moment
  each found the room that only one of them had. New links take 1,000 files and 10 GB
  unless told otherwise (`max_uploads`, `upload_limit_mb`; existing links keep what they
  had), files are counted when they begin, and uploads of one link begin one at a time.
- The same links told what is in their folder: the answer to an upload gave the name the
  file would be kept under, `four (2).TXT` when there is a `four.TXT`, before a byte was
  sent. The answers give the name as it was sent. Errors answered to someone who has only
  a link no longer carry the path in the location either (`a/b/missing.bin` for a link
  of `a/b`), which told where the shared folder is.
- A link whose file or folder was deleted came back for whatever was put at the same path
  later: a new folder of that name, or another one renamed to it, was shared by the old
  link without anyone saying so. A link now is of what it was made for: when that goes to
  the trash, is deleted, moves to another location or is found gone by an index run, the
  link shares nothing from then on (`problem` `removed`, `lost_at`). Restoring it from the
  trash brings the link back, a file put in the place of a shared file within a minute is
  its new version, and the owner can make the link share what is at its path now
  (`relink`, also a button where links are edited). Links whose item is not in the index
  when the database is brought up to date are marked the same way.
- The names of files uploaded through a link went into notifications as they were: in a
  webhook of the Slack format, a name could call everybody (`<!channel>`) or be a link
  with other words, and a name with line breaks wrote lines of the message. Names, notes,
  paths and errors are one line each, and in the Slack format they are text and nothing
  else.

### Fixes: requests and jobs that could hang or take the server down

- A regular expression in a text job (`replace`, `filter` or `check`) that never finished
  on some line kept the job running for ever: it could not be cancelled, its lease ran out
  and it was started again. Steps with an expression of the user's now always run in a
  helper process, and a line that takes more than about ten seconds of processor time
  (more for a line of many megabytes) ends the job with `slow_pattern`.
- A large UTF-16 file whose last two or three bytes followed the last place to cut it made
  a text job with helper processes loop for ever.
- Text jobs could take all the memory: comparing and adding to a master file looked at one
  side only to decide whether to work on disk, removing repeats from more than about 8 GB
  kept all of one part in memory, and a file without line breaks was read as one line. Both
  sides count now, parts that come out too large are split again, and a line of more than
  64 MiB fails the job with `long_line` (with `each`, that file is skipped).
- Every download in progress kept a database connection until its last byte was sent. A
  few slow downloads used them all up, and every other request waited and failed. The
  connection is given back when the answer begins.
- A webhook that answered a byte at a time kept the request that tested it, or the worker
  that sent it, busy without end: each wait was limited, the whole was not. It has 30
  seconds in all now. One test message per user is sent at a time, four in all
  (`429 test_in_progress`).
- Thumbnail requests waited for their turn on the threads that answer every request: a
  page of pictures, also in a shared folder, kept the whole server from answering for up
  to 20 seconds. They wait without a thread now, and when 200 are waiting the next is told
  `503 busy` at once.
- Opening an archive split into volumes opened every volume before anything else, also to
  answer from a listing it had kept: two requests for an archive of a thousand volumes
  used up the files the server may have open. A kept listing opens nothing, requests that
  wait for their turn have opened nothing yet, and an archive of more than 200 volumes is
  refused (`too_many_volumes`); such archives could not be read before either.
- Removing a folder of very many files from the index (moving it to the trash, deleting
  it, an index run finding it gone) was one statement: for a million entries nothing else
  could be written to an SQLite database for most of a minute, so sign-ins and uploads
  failed and jobs lost their leases. The rows are deleted 5,000 at a time.
- Four things had no limit: a request body that is not an upload (now 16 MiB, `413
  too_large`; uploads are streamed as before and keep their own limit); the memory a zip
  download took, about a kilobyte per file until its end (now none per file; the zip file
  is byte for byte what it was); the listings kept of archives, counted in entries whatever
  the length of their names (now 256 MiB in all); and the folders an archive makes when it
  is extracted, every level of every path, which the limit on entries did not see (now
  100,000 for a job, `too_many_folders`, and they count as space needed).
- Every sign-in and every share password refused for too many attempts added a row to the
  audit log, so anyone could make the database as large as they liked. The log keeps the
  first one refused from an address in the time counted, as WebDAV sign-ins already did.
  New: `DIRHIVE_AUDIT_DAYS` deletes audit events older than that many days (default `0`:
  keep them all).
- When a job's lease ran out while the database could not be reached, the worker that was
  still running it took it a second time: two threads did the same work at once, and the
  first never learned that the job was no longer its own. A worker no longer takes a job
  it still has a thread for.
- A job that was asked to stop just before its worker was restarted went back to "queued"
  with the request still on it, where no worker takes it: it stayed there for ever and
  kept the location's next index run from starting. It is cancelled instead, and jobs
  already left that way are cancelled when a worker next looks.

### Fixes: accounts and the API

- Sign-in limits counted every IPv6 address by itself. Whoever has one has all the
  addresses of its /64, so each guess came from an address never seen before: no limit for
  an address was reached, and the only one left, for the user name from anywhere, locked
  the user out instead of the guesser. Sign-ins, WebDAV sign-ins and share passwords now
  count an IPv6 address by its /64 network (an IPv4 address as before). The audit log
  still shows each address as it was; `dirhive migrate` adds the column the limits count
  by (`audit_events.source`).
- Where the password is asked for again (a new password, turning two-step sign-in on or
  off, new recovery codes), wrong answers were not counted: a browser left open, or a
  stolen session, could try passwords and codes without end. Wrong passwords there are now
  limited like sign-ins (`DIRHIVE_LOGIN_MAX_FAILURES` in `DIRHIVE_LOGIN_WINDOW_MINUTES`,
  per user) and wrong codes to five, then `429 too_many_attempts`. They are counted apart
  from sign-ins, so they do not keep the user from signing in.
- An API token could change the account's password, trying the current one as often as it
  liked, and could list and sign out the user's browsers and revoke the other tokens and
  WebDAV passwords: a token that leaked was the whole account. `POST /api/auth/password`
  and `/api/auth/sessions` now answer a token `403`; `GET /api/auth/tokens` shows a token
  only itself, and it can revoke only itself.
- Requests that were answered `500`: a page address with a NUL in it or longer than a file
  name can be (`/%00`; anyone could send these), a share link's cookie with a byte outside
  ASCII, an id or `before_id` too large for the database and, on PostgreSQL, a user name
  or other text with a NUL character in it (both now `422 invalid_request`), a
  two-step code typed in full-width digits (now taken as the same code), and, when testing
  a notification channel, a webhook address with letters outside ASCII (they are now sent
  percent-encoded) or a `Retry-After` that is not a plain number.
- Failed text and archive jobs showed a Retry button to everyone, and it answered "only an
  administrator can retry this job". A job can now be retried by whoever may start one
  like it. A retried job on an encrypted archive could only fail, since its password is
  removed when a job ends: `POST /api/jobs/{id}/retry` now takes `password` (and
  `new_password`), uses the one the archive was unlocked with when there is one, and
  otherwise answers `409 password_required`; the Jobs page asks for it.
- `dirhive index NAME --wait` ran every queued job in its own process, as whoever typed
  the command: a user's copy or extraction was done as root, and its files were root's. It
  now runs the index job it queued and nothing else, or waits for the worker that has it.
- A queued job ran with the access its user had when it was queued. If an administrator
  took the location away or turned the account off before a worker got to it, the copy,
  extraction or deletion was done all the same. A job is now checked again when a worker
  takes it, and fails with `not run: ...` when its starter no longer has the access it
  needs. Index runs are exempt (they are the location's own), and a job already running is
  not stopped. Plugins: `ctx.add_job(..., access=...)` says what a job needs.
- WebDAV: one file with a name that is not UTF-8 kept its whole folder from being listed,
  and a control character in a name made the listing XML no client can read. Such names
  are left out, as they are in the index, and control characters are shown as `�` (the
  address of the file is unchanged). A request body with a document type (`<!DOCTYPE`) is
  refused whatever its encoding; in UTF-16 it used to get through.

### Fixes: archives

- 7-Zip was told which links to leave out by a list of their names, and a name with a
  line break cannot be put in a list: such a link was made by 7-Zip and removed
  afterwards. Whether that was safe hung on 7-Zip's own check of where a link leads,
  which had a hole until 25.01 (CVE-2025-55188), while Debian 12 has 22.01 and Ubuntu
  24.04 has 23.01. 7-Zip is now told the files to extract, each by name, and nothing
  else, so no version of it is asked to make a link; folders are made by DirHive, with
  the dates the archive has for them. This holds wherever 7-Zip extracts: extracting,
  archives inside archives, converting, rescuing, and changing RAR and split archives. A
  file whose name a link has too, or with a link above or below its name, is left out and
  listed in `skipped`, and so is a file 7-Zip did not write. The minimum stays 7-Zip 22.
- Rescuing an archive that cannot be listed any more let 7-Zip extract whatever it found.
  7-Zip now lists what it can still read of it and is told the files of that list. The
  archive must be what its name says: a zip named `.tar` is no longer handed to 7-Zip to
  make sense of.
- A hard link in a staging folder is removed when the folder is cleaned, as symbolic links
  are: its other name may be a file outside the folder.
- A carriage return in a name inside a 7z, RAR or split archive ended the name where
  DirHive read 7-Zip's listing, and what followed was read as a line of the listing: a
  link could be listed as a folder. Names are now read whole.
- Names 7-Zip cannot read from a list file as they are (spaces at either end, quotes
  around the name, a carriage return) were left out or made a job fail: ticked entries
  that were not extracted, files missing from a new 7z archive. They are now given to
  7-Zip on its command line. List files are written as UTF-16: 7-Zip 22 and 23 refuse a
  UTF-8 list with an emoji in it, which failed every such job there.
- Packing a folder as 7z, or as a zip with a password, failed (`verify_failed`) while an
  upload, copy or extraction into it was going on, and for as long as a killed one's
  leftovers stayed there: 7-Zip packed DirHive's hidden temporary files too. They are now
  left out by name.
- An encrypted zip whose names are not UTF-8 (written by Windows in China, for one):
  extracting ticked entries or by rules extracted nothing, and `archive/unlock` took any
  password. DirHive lists such a zip itself and reads the names as GBK; 7-Zip, which
  decrypts it, reads them another way and was told DirHive's. It is now told the names
  as it lists them itself. The files it extracts are given the names the zip is listed
  with: they were written under the bytes the zip has, names no listing shows.
- One entry in a zip with zeros where its date should be ("no date"), or with 60 seconds,
  made the whole zip unreadable. Such an entry is listed without a date (60 seconds as 59).
- One entry of a zip that is damaged, or packed in a way Python cannot read (Deflate64,
  which Windows uses for files over 2 GB), failed the whole extraction. The others are now
  extracted and that one is listed in `skipped`; the archive is then not moved to the
  trash (`source_kept`). A damaged tar still fails as a whole: it is read from its start.
  So does converting such a zip (`archive_damaged`), whose result takes the zip's place.
- Changing a tar (adding, renaming, removing entries):
  - one with a symbolic or hard link in it could not be changed at all: the check on the
    new archive took the links for missing files;
  - an entry whose name is long or not ASCII kept its old name, so the change failed; a
    hard link now follows the file it stands for when that is renamed;
  - a file with holes (written by `tar -S`) came out empty, with the original in the
    trash, or the new archive could not be read. It is written whole.
  The check on a rewritten archive (after adding, renaming or removing entries) now
  compares the sizes of the files as well as their names.
- Rescuing: what is kept of 7-Zip's error output ends at 64 KB, so of many damaged files
  those reported after that were packed into the new archive as if they were good. Every
  line is now read as it comes. A damaged file with spaces at an end of its name is
  left out too.
- Leftovers of jobs and uploads whose process was killed (a crash, a power cut, the
  system out of memory) are removed:
  - in a location, the hidden temporary files and folders (`.dirhive-….part`) of
    copies, extractions and uploads, which no listing shows and nobody could delete: by
    the next full index run, once they are a day old and older than every job that has
    started and not ended, unless an upload that can still be resumed owns them
    (`temp_removed` in the run's result). That also covers an upload whose folder was
    renamed meanwhile;
  - in the data folder, what jobs keep in `tmp` while they run: by the maintenance, by
    the same rule;
  - the file that keeps a job's password until the job has run stayed, in clear, for a
    day when the job was cancelled before it started. It is removed when the job is
    cancelled, and by the maintenance once no queued or running job names it.

### Fixes: indexing

- Asking for an index run was answered with whatever index job the location already had,
  and that job often did not do what was asked:
  - a run of the whole location, from the button or from `dirhive index <location>` (the
    nightly timer the installation guide suggests), was answered with the refresh of one
    folder that happened to be waiting, and never done;
  - the refresh of one folder was answered with the refresh of another, or with a job
    that had started and could be past the folder already;
  - what a copy, an extraction or a restore from the trash had put into a new folder was
    left to a quick scheduled run that happened to be waiting. A quick run takes a folder
    whose own times are unchanged from the index, which had nothing of it: the contents
    stayed out of the index until the next full run.
  A job that is there is now taken for the request only when it does what is asked: it is
  for that folder or one above it, it is not a quick run where a full one is wanted, and
  it has not started (a running run of the whole location still answers the button, as
  before). `dirhive index <location> --accept-empty` and a full run now also reach a run
  of the location that is already waiting, as the API did.
- Scheduled indexing counted any index job of the location as its last run, and waited
  while one was queued. Every copy, extraction and **Refresh** makes such a job for one
  folder, so a location in use was never due, and changes made by other programs outside
  those folders never showed up. Only runs of the whole location count now.
- A file operation and an index run of the same folder at the same moment undid each
  other's work or failed:
  - the run failed (`UNIQUE constraint failed`), with everything it had not got to, when
    an upload ended or a folder was made in the folder it was reading, between its look
    at the folder and at the index. The row the request saved now stays as it is;
  - the other way round, the upload was answered with a server error after the file had
    been saved;
  - a file that arrived just after the folder was read lost its row: the run took it for
    a file that was gone. The file was on disk and in no listing until the next run;
  - a folder that was moved to the trash while it was being indexed failed the run
    (`FOREIGN KEY constraint failed`);
  - a folder that was renamed while it was being indexed got rows for what the run had
    just found in it under its old path. Nothing opens such a row, and no later run put
    them right. A run now makes sure of the folder's own row before it changes anything
    under it; a folder that was moved or removed meanwhile is left to the next run, which
    is said in the run's `problems`. Rows of that kind left by earlier runs are replaced
    the next time their folder is listed;
  - a run that was stopped (cancelled, or the worker restarted) just after it had found a
    new folder left that folder looking up to date: quick runs passed over what was in it
    until the next full run. A new folder's row now says that it has not been listed.
- PostgreSQL: an index run and an upload, a delete or a rename in the same location
  could end up each waiting for a row the other had. The database then fails one of them
  (`deadlock detected`): the request, after the file was saved, or the whole run. Whoever
  changes a location's rows now takes the row of its top folder first, so they wait for
  each other in turn; an index run commits before it reads a folder from disk, as it did
  on SQLite, so requests do not wait for a slow disk.
- A duplicate search failed when all the files it had just read were removed before
  their checksums were saved (`INSERT INTO content_hashes DEFAULT VALUES`), which a big
  clean-up during a scan of some hours can do. On PostgreSQL, a file removed between the
  check that it is still there and the saving of its checksum failed the scan as well.
- SQLite: `dirhive migrate` ran with foreign keys on. SQLite changes most things about a
  table by making it anew and dropping the old one, and the drop deleted the rows of
  other tables that hang on its rows. Taking a database back with Alembic deleted every
  grant and API token (to revision 0006), then the whole index and the trash list (to
  0005); an upgrade that makes `users`, `locations` or `entries` anew would have done the
  same. Migrations now run with the keys off, and end with an error that names the rows
  if they leave rows that point at rows that are not there. The same goes for the tables
  of plugins.

### Fixes: text tools

- With a separator other than `:`, any first column before a column that begins with `//`
  was taken for the scheme of a web address and the two were made one, with a `:` that was
  not in the file: `logo,//cdn.example.com/logo.png` gave `logo://cdn.example.com/logo.png`
  as its first column. Only http, https, ftp, ftps, sftp, ws, wss and android get their
  colon back now.
- A file tidied in its place (`each`, `"each_mode": "replace"`) that only its owner could
  read came out readable by everyone on the server, and so did the tidied copy written
  next to it (`"each_mode": "new"`). Both now have the permissions of the original, as a
  saved file and a copy do.
- Regular expressions in `filter` were put into one expression. A word that began with
  flags of its own (`(?i)admin`) and two words that named a group alike failed the job
  with an error of the regular expression library, and `\1` in a word meant a group of the
  word before it, so its lines were not found and nothing said so. Each word is now looked
  for as it was written.
- Requests that were accepted and then failed in the job with an internal error:
  - splitting a UTF-16 file with half a character in it (an odd number of bytes, half a
    surrogate pair): it is now read with a replacement character there, as a merge reads it;
  - splitting by a column whose value is longer than a file name may be (a name was cut to
    100 characters, which can be 300 bytes or more): the name is cut to 255 bytes;
  - tidying each file, splitting, or sorting by length a file whose own name is so long
    that "name (tidy).txt", "name-001.txt", "name (split)" or "name-8.txt" is too long:
    less of the name is used;
  - a `name_suffix` with a NUL: refused with `400 bad_steps`;
  - a `name`, `length_rest` or `save` that no file can have (longer than 255 bytes, which
    86 Chinese characters are; with a NUL; the name of a file DirHive is still writing):
    refused with `400 invalid_path` by `text/merge`, `text/split`, `text/compare`,
    `text/join` and `text/stats`.
- `text/split` with `"by": "parts"` made fewer parts than asked for: 199 for 200 of a file
  of 10,000 lines, and half of them for a UTF-16 file. Every part is a little longer than
  its share, as it ends with a whole line, and each was measured from where it began, so
  the file ran out before the last parts; a UTF-16 file was measured in the UTF-8 bytes
  written. Part k of n now ends with the line that reaches k/n of the file, so the parts
  are as many as asked for and no part makes the next ones shorter. Small files are cut at
  other lines than before (ten lines of the same length into three: 4, 3, 3 lines, not
  4, 4, 2).
- A file of text of one byte a character with a zero byte at every even or every odd
  place (records of 50 bytes that each end in a zero and a line end) was taken for UTF-16
  without a byte order mark and written out as Chinese characters. It is now skipped as
  not being text, like the same file with its zeros at the other places.
- A line of a UTF-8 file with bytes that are wrong in UTF-8 and in GB18030 was read as
  GB18030 when that left fewer characters unread, also when it did so by reading a wrong
  byte and the ASCII character after it as one character: `abc\xff\xfedef` lost its `d`.
  The characters lost this way are counted now. A line that is GB18030 is read as before.
- Merging with helper processes listed the files without a line of the structure
  (`skipped`, `no_line_fit`) in the order the processes got done with them: another order
  each time, and with more than 50 such files, other files. They are listed in the order
  of the files, as without helpers.

### Fixes: installing and running

- Docker Compose with `DIRHIVE_UID` or `DIRHIVE_GID` set to anything but 1000, as the
  installation page says to do for folders that belong to someone else, did not start:
  the data volume belongs to uid 1000, and only that user can write there. A service that
  runs first, `data-owner`, now gives the volume to the user the others run as. It ends
  at once and is the only one that runs as root, with that volume and no network; a
  volume that is that user's already is left as it is.
- `docker build` stopped at its first step ("failed to parse platform") on a Docker
  without the buildx plugin, which Ubuntu's `docker.io` package does not bring. The
  Dockerfile builds there too now.
- The installation page named the image `ghcr.io/dirhive/dirhive`, an account that is
  not this project's: a release publishes `ghcr.io/de9688/dirhive`. The plugin guide said
  `pip install dirhive-example`, a package that is not on PyPI: the example is installed
  from a clone, `pip install ./examples/dirhive-example`. The installation page now also
  says how to install DirHive itself from a clone, for a version that is not released.
- Three pages named the setting for the largest upload `DIRHIVE_MAX_UPLOAD_BYTES`. It is
  `DIRHIVE_MAX_UPLOAD_MB`; set as the pages had it, it did nothing.
- `HEAD` for the pages (`/`, share links) and for `/api/health` was answered `405`, so
  monitoring tools that ask with it took DirHive for down. It is answered like `GET`,
  without the body.
- Jobs and their events were kept for ever, and every scheduled index run is a job. New:
  `DIRHIVE_JOB_DAYS` deletes jobs that ended more than that many days ago, with their
  events and what they found (default `0`: keep them all, as before).
- For those who run the tests: `DIRHIVE_…` variables of the machine reached them, and one
  failed inside the Docker image, which sets `DIRHIVE_ALLOWED_ROOTS`; extraction with
  several 7-Zips was tested only where 9 GiB of memory were free, and failed elsewhere; a
  test of thumbnails and one of WebDAV locks failed now and then on a busy machine. CI now
  also runs for every commit that reaches main, and starts the image with Compose as
  another user.

[Unreleased]: https://github.com/de9688/dirhive/compare/v0.1.2...HEAD
[0.1.2]: https://github.com/de9688/dirhive/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/de9688/dirhive/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/de9688/dirhive/releases/tag/v0.1.0
