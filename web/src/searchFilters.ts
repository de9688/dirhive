// SPDX-License-Identifier: AGPL-3.0-only
// The search page's filters as they appear in its address, and as API parameters.
import type { LocationQuery, LocationQueryRaw } from 'vue-router'
import type { FileType } from './types'

export const FILE_TYPES: FileType[] = ['video', 'image', 'audio', 'document', 'archive', 'text', 'other']

const MB = 1024 * 1024
const GB = 1024 * MB
export const SIZE_PRESETS: Record<string, { min_size?: number; max_size?: number }> = {
  'min-1M': { min_size: MB },
  'min-100M': { min_size: 100 * MB },
  'min-1G': { min_size: GB },
  'min-10G': { min_size: 10 * GB },
  'max-1M': { max_size: MB - 1 },
}

const DAY = 86400 * 1000
// "7d": changed in the last 7 days; "older-365d": not changed for a year.
export const TIME_PRESETS = ['1d', '7d', '30d', '365d', 'older-365d', 'older-730d', 'older-1095d', 'older-1825d']

export interface SearchState {
  q: string
  path: string
  type: string
  kind: string
  size: string
  modified: string
  sort: 'name' | 'size' | 'mtime'
  order: 'asc' | 'desc'
}

function one(value: LocationQuery[string]): string {
  return typeof value === 'string' ? value : ''
}

export function readState(query: LocationQuery): SearchState {
  const sort = one(query.sort)
  return {
    q: one(query.q),
    path: one(query.path),
    type: FILE_TYPES.includes(one(query.type) as FileType) ? one(query.type) : '',
    kind: ['file', 'dir'].includes(one(query.kind)) ? one(query.kind) : '',
    size: one(query.size) in SIZE_PRESETS ? one(query.size) : '',
    modified: TIME_PRESETS.includes(one(query.modified)) ? one(query.modified) : '',
    sort: sort === 'size' || sort === 'mtime' ? sort : 'name',
    order: one(query.order) === 'desc' ? 'desc' : 'asc',
  }
}

/** Whether there is anything to search for: a folder alone is not a search. */
export function isSearch(state: SearchState): boolean {
  return Boolean(state.q.trim() || state.type || state.kind || state.size || state.modified)
}

/** The page's address for these filters; empty ones and the default order are left out. */
export function stateQuery(state: Partial<SearchState>): LocationQueryRaw {
  const query: LocationQueryRaw = {}
  for (const [key, value] of Object.entries(state)) {
    if (!value || (key === 'sort' && value === 'name') || (key === 'order' && value === 'asc')) continue
    query[key] = value
  }
  return query
}

export function apiFilters(state: SearchState, now = Date.now()): Record<string, string | number | undefined> {
  const params: Record<string, string | number | undefined> = {
    q: state.q.trim() || undefined,
    path: state.path || undefined,
    type: state.type || undefined,
    kind: state.kind || undefined,
    ...SIZE_PRESETS[state.size],
  }
  if (state.modified) {
    const older = state.modified.startsWith('older-')
    const days = Number(state.modified.replace('older-', '').replace('d', ''))
    const when = new Date(now - days * DAY).toISOString()
    if (older) params.modified_before = when
    else params.modified_after = when
  }
  return params
}
