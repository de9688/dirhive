// SPDX-License-Identifier: AGPL-3.0-only
// Who is signed in, and the locations they can see.
import { reactive } from 'vue'
import { ApiError, api, setCsrf } from './api'
import { clearFavorites, loadFavorites } from './bookmarks'
import { loadPlugins, plugins } from './plugins'
import type { Access, Location, TwoFactorStatus, User } from './types'

export const session = reactive({
  ready: false,
  user: null as User | null,
  twoFactor: null as TwoFactorStatus | null,
  locations: [] as Location[],
  features: { thumbnails: [] as string[], archives: [] as string[], webdav: false },
})

interface Me { user: User; csrf_token: string | null; two_factor: TwoFactorStatus }

/** The server requires two-step sign-in for this account and it is not on yet: until it
 * is, only the account page works. */
export function setupNeeded(): boolean {
  return !!session.twoFactor && session.twoFactor.required && !session.twoFactor.enabled
}

async function loadRest(): Promise<void> {
  if (setupNeeded()) {
    session.locations = []
    await loadFeatures()
    return
  }
  await Promise.all([refreshLocations(), loadPlugins(), loadFeatures(), loadFavorites()])
}

async function loadFeatures(): Promise<void> {
  try {
    session.features = await api.get<{ thumbnails: string[]; archives: string[]; webdav: boolean }>('/features')
  } catch {
    session.features = { thumbnails: [], archives: [], webdav: false }
  }
}

const RANK: Record<Access, number> = { read: 1, write: 2, manage: 3 }

export async function loadSession(): Promise<void> {
  try {
    const me = await api.get<Me>('/auth/me')
    session.user = me.user
    session.twoFactor = me.two_factor
    setCsrf(me.csrf_token)
    await loadRest()
  } catch {
    session.user = null
  } finally {
    session.ready = true
  }
}

/** Sign in. With two-step sign-in on, the first try without ``code`` fails with
 * two_factor_required, and the same call with the code does it. */
export async function login(username: string, password: string, code?: string): Promise<void> {
  const result = await api.post<{ user: User; csrf_token: string }>('/auth/login', { username, password, code: code || undefined })
  let me: Me
  try {
    me = await api.get<Me>('/auth/me')
  } catch (e) {
    // Signed in, but the browser threw the cookie away: a secure cookie over plain HTTP.
    if (e instanceof ApiError && e.status === 401) throw new ApiError(401, 'cookie_rejected', e.message)
    throw e
  }
  session.user = result.user
  session.twoFactor = me.two_factor
  setCsrf(result.csrf_token)
  await loadRest()
}

/** After two-step sign-in was turned on or off. */
export async function reloadSession(): Promise<void> {
  const me = await api.get<Me>('/auth/me')
  session.user = me.user
  session.twoFactor = me.two_factor
  await loadRest()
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
  session.twoFactor = null
  session.locations = []
  plugins.items = []
  clearFavorites()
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
