// SPDX-License-Identifier: AGPL-3.0-only
import { createRouter, createWebHistory } from 'vue-router'
import { setUnauthorizedHandler } from './api'
import { forget, loadSession, session, setupNeeded } from './session'

declare module 'vue-router' {
  interface RouteMeta {
    public?: boolean
    admin?: boolean
    bare?: boolean // for anyone, whether signed in or not: no session is loaded
  }
}

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/login', name: 'login', component: () => import('./views/LoginView.vue'), meta: { public: true } },
    { path: '/s/:token', name: 'share', component: () => import('./views/ShareView.vue'), meta: { public: true, bare: true } },
    { path: '/', name: 'home', component: () => import('./views/HomeView.vue') },
    { path: '/files/:id(\\d+)/:path(.*)*', name: 'files', component: () => import('./views/FilesView.vue') },
    { path: '/trash/:id(\\d+)', name: 'trash', component: () => import('./views/TrashView.vue') },
    { path: '/duplicates/:id(\\d+)', name: 'duplicates', component: () => import('./views/DuplicatesView.vue') },
    { path: '/search/:id(\\d+)', name: 'search', component: () => import('./views/SearchView.vue') },
    { path: '/space/:id(\\d+)/:path(.*)*', name: 'space', component: () => import('./views/SpaceView.vue') },
    { path: '/tools', name: 'tools', component: () => import('./views/ToolsView.vue') },
    { path: '/jobs', name: 'jobs', component: () => import('./views/JobsView.vue') },
    { path: '/recent', name: 'recent', component: () => import('./views/BookmarksView.vue') },
    { path: '/favorites', name: 'favorites', component: () => import('./views/BookmarksView.vue') },
    { path: '/account', name: 'account', component: () => import('./views/AccountView.vue') },
    { path: '/shares', name: 'shares', component: () => import('./views/SharesView.vue') },
    { path: '/ext/:plugin/:page', name: 'plugin', component: () => import('./views/PluginView.vue') },
    { path: '/admin/users', name: 'users', component: () => import('./views/admin/UsersView.vue'), meta: { admin: true } },
    {
      path: '/admin/locations',
      name: 'admin-locations',
      component: () => import('./views/admin/LocationsView.vue'),
      meta: { admin: true },
    },
    { path: '/admin/audit', name: 'audit', component: () => import('./views/admin/AuditView.vue'), meta: { admin: true } },
    { path: '/:rest(.*)*', redirect: '/' },
  ],
})

router.beforeEach(async (to) => {
  if (to.meta.bare) return true
  if (!session.ready) await loadSession()
  if (to.meta.public) return session.user && to.name === 'login' ? { name: 'home' } : true
  if (!session.user) return { name: 'login', query: to.fullPath === '/' ? {} : { next: to.fullPath } }
  if (setupNeeded() && to.name !== 'account') return { name: 'account', query: { setup: '2fa' } }
  if (to.meta.admin && !session.user.is_admin) return { name: 'home' }
  return true
})

// The session ended (expired, signed out elsewhere, account turned off): back to sign-in.
setUnauthorizedHandler(() => {
  if (!session.user) return
  forget()
  const current = router.currentRoute.value
  if (!current.meta.public) router.replace({ name: 'login', query: { next: current.fullPath } })
})
