// SPDX-License-Identifier: AGPL-3.0-only
// Talking to the DirHive API. Cookies carry the session; writes add the CSRF token.
import type { Entry } from './types'

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public requestId = '',
    public details: unknown = null,
  ) {
    super(message)
  }
}

type Query = Record<string, string | number | boolean | null | undefined>

let csrfToken = ''
let onUnauthorized: (() => void) | null = null

export function setCsrf(token: string | null | undefined) {
  csrfToken = token ?? ''
}

export function setUnauthorizedHandler(handler: () => void) {
  onUnauthorized = handler
}

export function apiUrl(path: string, query?: Query): string {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value !== undefined && value !== null && value !== '') params.set(key, String(value))
  }
  const search = params.toString()
  return `/api${path}${search ? `?${search}` : ''}`
}

function errorFrom(status: number, statusText: string, body: unknown): ApiError {
  const error = (body as { error?: { code?: string; message?: string; request_id?: string; details?: unknown } } | null)?.error
  return new ApiError(status, error?.code ?? `http_${status}`, error?.message ?? statusText, error?.request_id ?? '',
    error?.details ?? null)
}

export async function request<T>(method: string, path: string, options: { query?: Query; body?: unknown } = {}): Promise<T> {
  const headers: Record<string, string> = { Accept: 'application/json' }
  let body: string | undefined
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json'
    body = JSON.stringify(options.body)
  }
  if (method !== 'GET' && csrfToken) headers['X-CSRF-Token'] = csrfToken
  let res: Response
  try {
    res = await fetch(apiUrl(path, options.query), { method, headers, body, credentials: 'same-origin' })
  } catch {
    throw new ApiError(0, 'network_error', 'cannot reach the server')
  }
  if (!res.ok) {
    let data: unknown = null
    try {
      data = await res.json()
    } catch {
      // not JSON
    }
    if (res.status === 401 && path !== '/auth/login' && path !== '/auth/me') onUnauthorized?.()
    throw errorFrom(res.status, res.statusText, data)
  }
  if (res.status === 204) return undefined as T
  return (await res.json()) as T
}

export const api = {
  get: <T>(path: string, query?: Query) => request<T>('GET', path, { query }),
  post: <T>(path: string, body?: unknown) => request<T>('POST', path, { body }),
  put: <T>(path: string, body?: unknown) => request<T>('PUT', path, { body }),
  patch: <T>(path: string, body?: unknown) => request<T>('PATCH', path, { body }),
  del: <T = void>(path: string) => request<T>('DELETE', path),
}

function sendBody<T>(
  method: string,
  url: string,
  body: Blob,
  headers: Record<string, string>,
  onProgress: (loaded: number) => void,
  signal?: AbortSignal,
): Promise<T> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(new ApiError(0, 'aborted', 'cancelled'))
    const xhr = new XMLHttpRequest()
    xhr.open(method, url)
    xhr.setRequestHeader('X-CSRF-Token', csrfToken)
    xhr.setRequestHeader('Content-Type', 'application/octet-stream')
    for (const [name, value] of Object.entries(headers)) xhr.setRequestHeader(name, value)
    xhr.upload.onprogress = (event) => onProgress(event.loaded)
    xhr.onload = () => {
      let data: unknown = null
      try {
        data = JSON.parse(xhr.responseText)
      } catch {
        // not JSON
      }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data as T)
      else reject(errorFrom(xhr.status, xhr.statusText, data))
    }
    xhr.onerror = () => reject(new ApiError(0, 'network_error', 'cannot reach the server'))
    xhr.ontimeout = xhr.onerror
    xhr.onabort = () => reject(new ApiError(0, 'aborted', 'cancelled'))
    signal?.addEventListener('abort', () => xhr.abort(), { once: true })
    xhr.send(body)
  })
}

/** Upload one file as the raw request body, reporting progress. */
export function uploadFile(
  locationId: number,
  path: string,
  file: File,
  options: { overwrite: boolean; mkdirs: boolean },
  onProgress: (loaded: number) => void,
  signal?: AbortSignal,
): Promise<Entry> {
  const url = apiUrl(`/locations/${locationId}/upload`, { path, overwrite: options.overwrite, mkdirs: options.mkdirs })
  return sendBody<Entry>('PUT', url, file, {}, onProgress, signal)
}

export interface UploadStatus {
  id: string
  path: string
  size: number
  offset: number
  complete: boolean
  entry?: Entry
}

/** Add the next part of a resumable upload, which must start at ``offset``. */
export function uploadChunk(
  locationId: number,
  uploadId: string,
  offset: number,
  chunk: Blob,
  onProgress: (loaded: number) => void,
  signal?: AbortSignal,
): Promise<{ offset: number; complete: boolean; entry?: Entry }> {
  const url = apiUrl(`/locations/${locationId}/uploads/${uploadId}`)
  return sendBody('PATCH', url, chunk, { 'Upload-Offset': String(offset) }, onProgress, signal)
}

export function downloadUrl(locationId: number, path: string): string {
  return apiUrl(`/locations/${locationId}/download`, { path })
}

/** The file shown in the browser (images, video, audio, PDF); other files still download. */
export function inlineUrl(locationId: number, path: string): string {
  return apiUrl(`/locations/${locationId}/download`, { path, inline: 'true' })
}

/** The thumbnail; ``version`` (the modification time) makes a changed file load a new one. */
export function thumbUrl(locationId: number, path: string, version: number | string): string {
  return apiUrl(`/locations/${locationId}/thumb`, { path, v: version })
}

export function zipUrl(locationId: number, dir: string, names: string[]): string {
  const params = new URLSearchParams()
  params.set('dir', dir)
  for (const name of names) params.append('names', name)
  return `/api/locations/${locationId}/zip?${params.toString()}`
}
