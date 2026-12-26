// SPDX-License-Identifier: AGPL-3.0-only
// Shapes of API responses.

export type Access = 'read' | 'write' | 'manage'
export type EntryKind = 'dir' | 'file' | 'symlink' | 'other'
export type JobState = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled'

export interface User {
  id: number
  username: string
  display_name: string
  is_admin: boolean
  is_active: boolean
  created_at: string
  permissions: string[]
  two_factor?: boolean // two-step sign-in is on
}

export interface TwoFactorStatus {
  enabled: boolean
  enabled_at: string | null
  recovery_codes_left: number
  required: boolean // this server requires it for the account
}

export interface SignedInBrowser {
  id: number
  created_at: string
  last_seen_at: string
  expires_at: string
  ip: string
  last_ip: string
  user_agent: string
  current: boolean
}

export type ShareKind = 'download' | 'upload'

export interface Share {
  id: number
  token: string
  url: string
  kind: ShareKind
  location_id: number
  location: string
  path: string
  name: string
  is_dir: boolean
  created_at: string
  created_by: { id: number; username: string } | null
  expires_at: string | null
  has_password: boolean
  max_downloads: number | null
  downloads: number
  upload_limit_bytes: number | null
  uploaded_bytes: number
  max_uploads: number | null
  uploads: number
  note: string
  last_used_at: string | null
  // When what it shared went away; it then shares nothing until its owner relinks it.
  lost_at: string | null
  // Why it does not work now (expired, used_up, full, owner_lost_access, sharing_off,
  // removed, missing).
  problem: string | null
}

/** What a share link shows to anyone who has it. */
export interface ShareInfo {
  kind: ShareKind
  locked: boolean
  needs_password: boolean
  name?: string
  is_dir?: boolean
  entry?: Entry | null
  shared_by?: string
  expires_at?: string | null
  thumbnails?: string[]
  max_downloads?: number | null
  downloads_left?: number | null
  previews?: boolean
  upload_limit_bytes?: number | null
  upload_bytes_left?: number | null
  max_uploads?: number | null
  uploads_left?: number | null
  max_file_bytes?: number | null
}

export interface Grant {
  location_id: number
  location?: string
  level: Access
}

export interface Location {
  id: number
  name: string
  kind: string
  enabled: boolean
  access: Access
  last_indexed_at: string | null
  last_full_indexed_at: string | null
  index_every_minutes: number
  sharing: boolean // users may make share links
  size: number | null
  files: number | null
  dirs: number | null
  index_job_id: number | null
  root?: string
  root_writable?: boolean // admins only: DirHive can write in the root folder
  options?: { one_filesystem?: boolean; index_every_minutes?: number; sharing?: boolean }
}

/** Why a folder cannot be a location root (details.reason of invalid_root). */
export type RootReason = 'not_absolute' | 'not_found' | 'not_allowed' | 'not_readable' | 'data_dir' | 'overlap'

export interface ServerFolder {
  name: string
  path: string
  readable: boolean
  writable: boolean
  location: { id: number; name: string } | null // a location whose root is exactly this folder
  inside_location: boolean // inside or containing a location
}

/** GET /api/locations/server-folders */
export interface ServerFolders {
  path: string // "" at the top
  parent: string | null
  allowed_roots: string[] // [] when there is no limit
  folders: ServerFolder[]
  truncated: boolean
  current: { readable: boolean; writable: boolean; usable: boolean; reason: RootReason | string | null }
}

export type PreviewKind = 'image' | 'video' | 'audio' | 'pdf' | 'text'

export interface Entry {
  id: number
  path: string
  name: string
  kind: EntryKind
  ext: string
  preview: PreviewKind | null
  thumb: 'image' | 'video' | null
  archive: 'zip' | 'tar' | '7z' | 'rar' | null
  size: number
  files: number | null
  dirs: number | null
  mtime: string
  mtime_ns: number
  nlink: number
  indexed_at: string
}

/** A starred file or folder, or a recently opened file (see bookmarks.ts). */
export interface Bookmark {
  id: number
  location_id: number
  location_name: string
  path: string
  name: string
  kind: 'file' | 'dir'
  exists: boolean
  created_at?: string
  opened_at?: string
  size?: number
  ext?: string
  preview?: PreviewKind | null
  thumb?: 'image' | 'video' | null
  archive?: Entry['archive']
  mtime?: string
  mtime_ns?: number
}

/** A text file opened for editing. */
export interface EditDoc {
  path: string
  name: string
  text: string
  encoding: 'utf-8' | 'gb18030' | 'utf-16-le' | 'utf-16-be'
  bom: boolean
  newline: 'lf' | 'crlf' | 'cr'
  mixed_newlines: boolean
  version: string
  size: number
  mtime: string
  writable: boolean
  max_bytes: number
}

export interface Listing {
  parent: Entry
  items: Entry[]
  next_cursor: string | null
}

export type FileType = 'video' | 'image' | 'audio' | 'document' | 'archive' | 'text' | 'other'

export interface SearchPage {
  items: Entry[]
  next_cursor: string | null
}

export interface SearchCount {
  count: number
  more: boolean
  size: number | null
}

export interface SpaceOverview {
  folder: Entry
  disk: { total: number; free: number } | null
  items: Entry[]
  more: { count: number; size: number }
}

export interface SpaceTypes {
  types: { type: FileType; count: number; size: number }[]
  extensions: { ext: string; type: FileType; count: number; size: number }[]
  files: number
  size: number
}

export interface SpaceOld {
  days: number
  before: string
  count: number
  size: number
}

export interface Job {
  id: number
  kind: string
  state: JobState
  params: {
    location_id?: number
    path?: string
    quick?: boolean
    scheduled?: boolean
    op?: 'copy' | 'move'
    source_location_id?: number
    target_location_id?: number
    target?: string
    dest?: string
    into_folder?: boolean
    keep?: string
    others?: string[]
    action?: 'trash' | 'link'
    paths?: string[]
    name?: string
    a?: string[]
    b?: string[]
    each?: boolean  // text_merge: every file on its own
    check?: { format: string; keep?: 'valid' | 'invalid' }
    each_mode?: 'new' | 'replace'
    trash_sources?: boolean
    by_length?: boolean
  }
  result: Record<string, unknown> | null
  error: string
  progress: { done: number | null; total: number | null; message: string }
  location_id: number | null
  created_by: number | null
  attempts: number
  max_attempts: number
  cancel_requested: boolean
  created_at: string
  started_at: string | null
  finished_at: string | null
  updated_at: string
}

export interface JobEvent {
  id: number
  created_at: string
  level: string
  message: string
}

export interface TrashItem {
  id: number
  original_path: string
  name: string
  kind: EntryKind
  size: number
  files: number
  deleted_by: number | null
  deleted_at: string
}

export interface TrashPage {
  items: TrashItem[]
  next_before_id: number | null
  total: number // of all that was looked for, not only of this page
  size: number
  retention_days: number
}

/** api: the REST API (and WebDAV); dav: WebDAV only; dav_read: WebDAV, reading only. */
export type TokenScope = 'api' | 'dav' | 'dav_read'

export interface Token {
  id: number
  name: string
  prefix: string
  scope: TokenScope
  created_at: string
  last_used_at: string | null
  expires_at: string | null
  token?: string
}

export interface AuditEvent {
  id: number
  created_at: string
  user_id: number | null
  username: string
  action: string
  outcome: string
  target_type: string
  target_id: string
  ip: string
  request_id: string
  details: Record<string, unknown>
}

export interface TransferItem {
  path: string
  state: 'pending' | 'copied' | 'done' | 'skipped' | 'failed'
  to?: string
  error?: { code: string; message: string }
  not_copied?: number
  left_behind?: number // added or changed in the original while it was copied, and still there
}

export interface ArchiveEntry {
  path: string
  kind: 'dir' | 'file' | 'link' | 'special'
  size: number
  mtime: string | null
  encrypted: boolean
}

export interface ArchiveListing {
  format: string
  volumes: string[]
  encrypted: boolean
  truncated: boolean
  entries: ArchiveEntry[]
  files: number
  total_size: number
  encrypted_entries: number
  unlocked?: boolean  // its password was given in this session
}

export interface ExtractResult {
  target?: string
  created?: string[]
  files?: number
  dirs?: number
  bytes?: number
  skipped?: [string, string][]
  skipped_count?: number
  errors?: string[]
  chosen?: number | null
  junk_skipped?: number
  merged_into?: string | null
  renamed?: number
  kept_existing?: string[]
  kept_existing_count?: number
  replaced?: string[]
  replaced_count?: number
  trashed?: string[]
  source_kept?: boolean // asked to go to the trash, left alone: something in it was not extracted
  nested?: {
    extracted: number
    archives: string[]
    skipped: [string, string][]
    skipped_count: number
    left_out?: number // entries of the archives inside that did not come out
  } | null
  error?: { code: string; message: string }
}

export interface CleanResult {
  path?: string
  format?: string
  converted?: boolean
  replaced?: boolean
  removed?: number
  removed_bytes?: number
  kept?: number
  old_size?: number
  new_size?: number
  trashed?: string[]
  error?: { code: string; message: string }
}

export interface MergeResult {
  path?: string
  files?: number
  bytes_in?: number
  bytes_out?: number
  lines_in?: number
  lines_out?: number
  duplicates?: number
  empty?: number
  no_column?: number
  filtered?: number
  by_length?: number
  replaced?: number
  invalid?: number
  structure?: number
  skipped?: [string, string][]
  skipped_count?: number
  skipped_why?: Record<string, number> // files skipped, by why ("no_line_fit", "binary", ...)
  each?: boolean
  outputs?: [string, string, number, number][]
  trashed?: number
  rest_path?: string // the lines of another length (length_rest)
  rest_lines?: number
  lengths?: [number | null, string, number][] // by_length: length (null: the others), file, lines
  length_files?: number // by_length with each: files made
  moved_count?: number // moved before tidying, excluded from skipped_count and trashed
  unmatched_folder?: string // actual location-relative folder after numbering
  trash_left?: number // originals not moved to the trash (trash_sources)
  error?: { code: string; message: string }
}

export interface ConvertResult {
  path?: string
  format?: string
  volumes?: number
  files?: number
  encrypted?: boolean
  rescued?: boolean
  damaged?: [string, string][]
  damaged_count?: number
  old_size?: number
  new_size?: number
  error?: { code: string; message: string }
}

export interface EditResult {
  path?: string
  format?: string
  converted?: boolean
  renamed?: number
  added?: number
  overwritten?: number
  left_alone_count?: number
  skipped_count?: number
  old_size?: number
  new_size?: number
  error?: { code: string; message: string }
}

export interface PackResult {
  encrypted?: boolean
  path?: string
  format?: 'zip' | '7z'
  files?: number
  dirs?: number
  bytes_in?: number
  size?: number
  skipped?: [string, string][]
  skipped_count?: number
  error?: { code: string; message: string }
}

export interface SplitResult {
  path?: string
  files?: number
  names?: string[]
  lines?: number
  bytes?: number
  error?: { code: string; message: string }
}

export interface CompareResult {
  path?: string
  mode?: 'only_a' | 'both' | 'only_b'
  lines_a?: number
  lines_b?: number
  lines_out?: number
  duplicates?: number
  skipped_count?: number
  error?: { code: string; message: string }
}

export interface StatsResult {
  files?: number
  bytes?: number
  lines?: number
  empty?: number
  distinct?: number
  repeated?: number
  longest?: number
  average?: number
  top?: [string, number][]
  group?: 'line' | 'column' | 'domain'
  no_value?: number
  saved?: string | null
  skipped_count?: number
  error?: { code: string; message: string }
}

export interface JoinResult {
  path?: string
  lines_a?: number
  lines_b?: number
  lines_out?: number
  matched?: number
  unmatched?: number
  skipped_count?: number
  error?: { code: string; message: string }
}

export interface AppendResult {
  path?: string
  files?: number
  lines_in?: number
  added?: number
  already?: number
  duplicates?: number
  skipped_count?: number
  error?: { code: string; message: string }
}

export interface DuplicateItem {
  path: string
  name: string
  mtime_ns: number
  linked: boolean
  copy: number
}

export interface DuplicateGroup {
  hash: string
  size: number
  copies: number
  files: number
  wasted: number
  items: DuplicateItem[]
}

export interface DuplicateList {
  groups: number
  files: number
  wasted_bytes: number
  items: DuplicateGroup[]
  scan: Job | null
  last_scan: Job | null
}

export interface TransferResult {
  op: 'copy' | 'move'
  items: TransferItem[]
  done?: number
  skipped?: number
  failed?: number
  bytes?: number
}

export interface OpResult {
  path: string
  ok: boolean
  queued?: boolean
  to?: string
  trash_id?: number
  unchanged?: boolean
  error?: { code: string; message: string }
}

export interface Page<T> {
  items: T[]
  next_before_id?: number | null
}

export type ChannelKind = 'telegram' | 'webhook'

export interface ChannelOptions {
  scope: 'mine' | 'all'
  failed: boolean
  succeeded: boolean
  cancelled: boolean
  min_minutes: number
  uploads: boolean
  language: 'en' | 'zh'
}

export interface NotificationChannel {
  id: number
  kind: ChannelKind
  name: string
  enabled: boolean
  options: ChannelOptions
  // Never the secrets themselves: the end of the bot token, the webhook's host.
  target: {
    chat_id?: string
    chat_title?: string
    bot_username?: string
    token_hint?: string
    url_hint?: string
    format?: 'json' | 'slack'
    has_secret?: boolean
  }
  created_at: string
  updated_at: string
  last_sent_at: string | null
  last_error: string
  last_error_at: string | null
}

export interface NotificationEntry {
  id: number
  topic: 'job' | 'uploads' | 'test'
  state: 'pending' | 'sending' | 'sent' | 'failed'
  attempts: number
  title: string
  created_at: string
  sent_at: string | null
  next_attempt_at: string | null
  error: string
}

export interface TelegramChat {
  id: string
  type: string
  title: string
  username: string
}

export interface TelegramChats {
  bot: { username: string; name: string }
  chats: TelegramChat[]
}
