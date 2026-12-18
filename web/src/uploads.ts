// SPDX-License-Identifier: AGPL-3.0-only
// The upload queue: two files at a time, with progress, and a choice when a name is taken.
// Files larger than one chunk go up in parts that are retried after a network break and
// can be picked up again later (the upload id is kept in localStorage for a day).
import { reactive } from 'vue'
import { api, ApiError, uploadChunk, uploadFile, type UploadStatus } from './api'
import { joinPath } from './format'
import { errorText } from './i18n'
import type { Entry } from './types'

export type UploadState = 'waiting' | 'uploading' | 'done' | 'failed' | 'conflict' | 'skipped'

export interface UploadItem {
  id: number
  file: File
  locationId: number
  dir: string // the folder the upload was started in
  relPath: string // the path below it: "photos/2024/a.jpg" when a folder is uploaded
  path: string
  loaded: number
  state: UploadState
  error: string
  overwrite: boolean
  retrying: boolean
  controller: AbortController | null
}

export interface PickedFile {
  file: File
  relPath: string
}

const PARALLEL = 2
const CHUNK = 8 * 1024 * 1024
const RETRIES = 8
let nextId = 1
const listeners = new Set<(locationId: number, dir: string) => void>()

export const uploads = reactive({ items: [] as UploadItem[], open: false })

/** Called after each file finishes, so an open folder can show it. */
export function onUploaded(listener: (locationId: number, dir: string) => void): () => void {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

export function addUploads(locationId: number, dir: string, files: PickedFile[]): void {
  for (const { file, relPath } of files) {
    uploads.items.push({
      id: nextId++, file, locationId, dir, relPath, path: joinPath(dir, relPath), loaded: 0,
      state: 'waiting', error: '', overwrite: false, retrying: false, controller: null,
    })
  }
  uploads.open = true
  pump()
}

export function replace(item: UploadItem): void {
  item.overwrite = true
  item.state = 'waiting'
  item.error = ''
  pump()
}

export function skip(item: UploadItem): void {
  item.state = 'skipped'
}

export function retry(item: UploadItem): void {
  item.state = 'waiting'
  item.error = ''
  pump()
}

export function replaceAll(): void {
  for (const item of uploads.items) if (item.state === 'conflict') replace(item)
}

export function skipAll(): void {
  for (const item of uploads.items) if (item.state === 'conflict') skip(item)
}

export function cancel(item: UploadItem): void {
  if (item.state === 'uploading') item.controller?.abort()
  else if (item.state === 'waiting' || item.state === 'conflict') item.state = 'skipped'
}

export function clearFinished(): void {
  uploads.items = uploads.items.filter((i) => i.state === 'waiting' || i.state === 'uploading' || i.state === 'conflict')
  if (!uploads.items.length) uploads.open = false
}

export function summary() {
  const total = uploads.items.length
  const done = uploads.items.filter((i) => i.state === 'done' || i.state === 'skipped').length
  const active = uploads.items.some((i) => i.state === 'waiting' || i.state === 'uploading')
  const conflicts = uploads.items.filter((i) => i.state === 'conflict').length
  return { total, done, active, conflicts }
}

// Leaving the page stops uploads: ask first. (Large files can be resumed by adding them again.)
window.addEventListener('beforeunload', (event) => {
  if (uploads.items.some((i) => i.state === 'uploading' || i.state === 'waiting')) event.preventDefault()
})

function pump(): void {
  // Items are reactive proxies: change them through the array so the panel updates.
  let running = uploads.items.filter((i) => i.state === 'uploading').length
  for (const item of uploads.items) {
    if (running >= PARALLEL) break
    if (item.state !== 'waiting') continue
    running++
    void run(item)
  }
}

async function run(item: UploadItem): Promise<void> {
  item.state = 'uploading'
  item.loaded = 0
  item.retrying = false
  item.controller = new AbortController()
  const mkdirs = item.relPath.includes('/')
  try {
    if (item.file.size > CHUNK) await runResumable(item, mkdirs, item.controller.signal)
    else await uploadFile(item.locationId, item.path, item.file, { overwrite: item.overwrite, mkdirs },
      (n) => (item.loaded = n), item.controller.signal)
    item.state = 'done'
    item.loaded = item.file.size
    listeners.forEach((listener) => listener(item.locationId, item.dir))
  } catch (e) {
    if (e instanceof ApiError && e.code === 'already_exists') {
      item.state = 'conflict'
    } else if (e instanceof ApiError && e.code === 'aborted') {
      item.state = 'skipped'
    } else {
      item.state = 'failed'
      item.error = errorText(e)
    }
  } finally {
    item.controller = null
    item.retrying = false
    pump()
  }
}

// -- resumable uploads ---------------------------------------------------------------

interface Saved {
  id: string
  overwrite: boolean
}

function savedKey(item: UploadItem): string {
  return `dirhive.upload:${item.locationId}:${item.path}:${item.file.size}:${item.file.lastModified}`
}

function sleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const timer = window.setTimeout(resolve, ms)
    signal.addEventListener('abort', () => {
      window.clearTimeout(timer)
      reject(new ApiError(0, 'aborted', 'cancelled'))
    }, { once: true })
  })
}

const retryable = (e: ApiError) =>
  e.status === 0 || e.status >= 500 || e.status === 408 || e.status === 429 || e.code === 'upload_busy'

async function runResumable(item: UploadItem, mkdirs: boolean, signal: AbortSignal): Promise<void> {
  const base = `/locations/${item.locationId}/uploads`
  const key = savedKey(item)
  let id = ''
  let offset = 0
  const saved = JSON.parse(localStorage.getItem(key) ?? 'null') as Saved | null
  if (saved) {
    if (saved.overwrite === item.overwrite) {
      try {
        offset = (await api.get<UploadStatus>(`${base}/${saved.id}`)).offset
        id = saved.id
      } catch {
        // expired or gone: start again
      }
    }
    if (!id) {
      localStorage.removeItem(key)
      void api.del(`${base}/${saved.id}`).catch(() => undefined)
    }
  }
  if (!id) {
    const started = await api.post<UploadStatus>(base, {
      path: item.path, size: item.file.size, overwrite: item.overwrite, mkdirs,
    })
    id = started.id
    localStorage.setItem(key, JSON.stringify({ id, overwrite: item.overwrite } satisfies Saved))
  }
  try {
    let failures = 0
    item.loaded = offset
    while (offset < item.file.size) {
      const start = offset
      const chunk = item.file.slice(start, Math.min(start + CHUNK, item.file.size))
      try {
        const result = await uploadChunk(item.locationId, id, start, chunk, (n) => (item.loaded = start + n), signal)
        offset = result.offset
        item.loaded = offset
        failures = 0
        item.retrying = false
        if (result.complete) break
      } catch (e) {
        if (!(e instanceof ApiError) || e.code === 'aborted') throw e
        if (e.code === 'offset_mismatch') {
          offset = (e.details as { offset: number }).offset
          continue
        }
        if (!retryable(e) || ++failures > RETRIES) throw e
        item.retrying = true
        await sleep(Math.min(30_000, 1000 * 2 ** (failures - 1)), signal)
        try {
          offset = (await api.get<UploadStatus>(`${base}/${id}`)).offset
        } catch (e2) {
          // The last answer may have been lost after the file was complete.
          if (e2 instanceof ApiError && e2.code === 'not_found' && (await arrived(item))) break
          if (e2 instanceof ApiError && !retryable(e2)) throw e2
        }
      }
    }
    localStorage.removeItem(key)
  } catch (e) {
    if (e instanceof ApiError && e.code === 'aborted') {
      localStorage.removeItem(key)
      void api.del(`${base}/${id}`).catch(() => undefined)
    }
    throw e
  }
}

async function arrived(item: UploadItem): Promise<boolean> {
  try {
    const entry = await api.get<Entry>(`/locations/${item.locationId}/entry`, { path: item.path })
    return entry.kind === 'file' && entry.size === item.file.size
  } catch {
    return false
  }
}
