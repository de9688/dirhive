// SPDX-License-Identifier: AGPL-3.0-only
// Who is signed in, and the locations they can see.
import { reactive } from 'vue'
import { ApiError, api, setCsrf } from './api'
import { loadPlugins, plugins } from './plugins'
import type { Access, Location, User } from './types'

export const session = reactive({
  ready: false,
  user: null as User | null,
  locations: [] as Location[],
  features: { thumbnails: [] as string[], archives: [] as string[] },
})

async function loadFeatures(): Promise<void> {
  try {
    session.features = await api.get<{ thumbnails: string[]; archives: string[] }>('/features')
  } catch {
    session.features = { thumbnails: [], archives: [] }
  }
}

const RANK: Record<Access, number> = { read: 1, write: 2, manage: 3 }

export async function loadSession(): Promise<void> {
  try {
    const me = await api.get<{ user: User; csrf_token: string | null }>('/auth/me')
    session.user = me.user
    setCsrf(me.csrf_token)
    await Promise.all([refreshLocations(), loadPlugins(), loadFeatures()])
  } catch {
    session.user = null
  } finally {
    session.ready = true
  }
}

export async function login(username: string, password: string): Promise<void> {
  const result = await api.post<{ user: User; csrf_token: string }>('/auth/login', { username, password })
  try {
    await api.get('/auth/me')
  } catch (e) {
    // Signed in, but the browser threw the cookie away: a secure cookie over plain HTTP.
    if (e instanceof ApiError && e.status === 401) throw new ApiError(401, 'cookie_rejected', e.message)
    throw e
  }
  session.user = result.user
  setCsrf(result.csrf_token)
  await Promise.all([refreshLocations(), loadPlugins(), loadFeatures()])
}

export async function logout(): Promise<void> {
  try {
    await api.post('/auth/logout')
  } finally {
    forget()
  }
}

export function forget(): void {
  session.user = null
  session.locations = []
  plugins.items = []
  setCsrf(null)
}

export async function refreshLocations(): Promise<void> {
  session.locations = (await api.get<{ items: Location[] }>('/locations')).items
}

export function locationById(id: number): Location | undefined {
  return session.locations.find((l) => l.id === id)
}

export function can(location: Location | undefined, need: Access): boolean {
  return !!location && RANK[location.access] >= RANK[need]
}
