// SPDX-License-Identifier: AGPL-3.0-only
// The signed-in user's favourites (shown in the sidebar) and recently opened files.
import { computed, reactive } from 'vue'
import { api } from './api'
import type { Bookmark } from './types'

export const favorites = reactive({ items: [] as Bookmark[] })

const key = (locationId: number, path: string) => `${locationId}:${path}`

export async function loadFavorites(): Promise<void> {
  try {
    favorites.items = (await api.get<{ items: Bookmark[] }>('/favorites')).items
  } catch {
    favorites.items = []
  }
}

export function clearFavorites(): void {
  favorites.items = []
}

const byKey = computed(() => new Map(favorites.items.map((f) => [key(f.location_id, f.path), f])))

export function favoriteOf(locationId: number, path: string): Bookmark | undefined {
  return byKey.value.get(key(locationId, path))
}

/** Star or unstar; resolves to whether it is a favourite now. */
export async function toggleFavorite(locationId: number, path: string): Promise<boolean> {
  const existing = favoriteOf(locationId, path)
  if (existing) {
    await api.del(`/favorites/${existing.id}`)
    favorites.items = favorites.items.filter((f) => f.id !== existing.id)
    return false
  }
  const added = await api.post<Bookmark>('/favorites', { location_id: locationId, path })
  if (!favoriteOf(locationId, path)) favorites.items = [...favorites.items, added]
  return true
}

/** Note that a file was opened. Failures do not matter to the user: they are ignored. */
export function recordOpened(locationId: number, path: string): void {
  void api.post('/recent', { location_id: locationId, path }).catch(() => undefined)
}

/** Where to go to show an item: its folder, or the folder that holds it with the file
 * selected (and shown, if ``open``). */
export function bookmarkRoute(item: Pick<Bookmark, 'location_id' | 'path' | 'kind'>, open = true) {
  const parts = item.path.split('/')
  if (item.kind === 'dir') return { name: 'files', params: { id: item.location_id, path: parts } }
  const name = parts.pop() ?? ''
  return { name: 'files', params: { id: item.location_id, path: parts }, query: open ? { select: name, open: '1' } : { select: name } }
}
