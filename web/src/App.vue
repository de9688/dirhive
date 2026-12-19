<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Icon from './components/Icon.vue'
import UploadPanel from './components/UploadPanel.vue'
import { bookmarkRoute, favorites } from './bookmarks'
import { formatSize } from './format'
import { locale, setLocale, t } from './i18n'
import { localText, plugins } from './plugins'
import { logout, session } from './session'
import { dismiss, toasts } from './toast'

const route = useRoute()
const router = useRouter()
const navOpen = ref(false)
const FAVORITES_SHOWN = 12
const currentLocation = computed(() => (route.params.id ? Number(route.params.id) : session.locations[0]?.id))

watch(() => route.fullPath, () => (navOpen.value = false))

async function signOut() {
  await logout()
  router.replace({ name: 'login' })
}

function toggleLanguage() {
  setLocale(locale.value === 'zh' ? 'en' : 'zh')
}
</script>

<template>
  <router-view v-if="route.meta.public" />
  <!-- Signed out on a private page: show nothing while the router moves to sign-in. -->
  <div v-else-if="session.user" class="shell" :class="{ 'nav-open': navOpen }" @click.self="navOpen = false">
    <aside class="sidebar">
      <div class="brand"><Icon name="hive" :size="24" /> DirHive</div>
      <nav class="nav">
        <div class="nav-title">{{ t('nav.locations') }}</div>
        <router-link
          v-for="loc in session.locations"
          :key="loc.id"
          :to="{ name: 'files', params: { id: loc.id, path: [] } }"
          class="nav-item"
          :class="{ active: ['files', 'trash', 'duplicates', 'search', 'space'].includes(String(route.name)) && Number(route.params.id) === loc.id }"
        >
          <Icon name="database" />
          <span class="grow">{{ loc.name }}</span>
          <span class="meta">{{ loc.size !== null ? formatSize(loc.size) : '' }}</span>
        </router-link>
        <div v-if="!session.locations.length" class="nav-item faint">{{ t('nav.noLocations') }}</div>

        <template v-if="favorites.items.length">
          <router-link :to="{ name: 'favorites' }" class="nav-title nav-title-link">{{ t('nav.favorites') }}</router-link>
          <router-link
            v-for="fav in favorites.items.slice(0, FAVORITES_SHOWN)"
            :key="fav.id"
            :to="bookmarkRoute(fav)"
            class="nav-item"
            :class="{ faint: !fav.exists }"
            :title="`${fav.location_name} / ${fav.path}`"
          >
            <Icon :name="fav.kind === 'dir' ? 'folder' : 'file'" />
            <span class="grow ellipsis">{{ fav.name }}</span>
          </router-link>
          <router-link v-if="favorites.items.length > FAVORITES_SHOWN" :to="{ name: 'favorites' }" class="nav-item faint">
            {{ t('nav.moreFavorites', { n: favorites.items.length - FAVORITES_SHOWN }) }}
          </router-link>
        </template>

        <div class="nav-title">{{ t('nav.activity') }}</div>
        <router-link
          v-if="currentLocation"
          :to="{ name: 'search', params: { id: currentLocation } }"
          class="nav-item"
          active-class="active"
        >
          <Icon name="search" />{{ t('nav.search') }}
        </router-link>
        <router-link
          v-if="currentLocation"
          :to="{ name: 'space', params: { id: currentLocation, path: [] } }"
          class="nav-item"
          :class="{ active: route.name === 'space' }"
        >
          <Icon name="pie" />{{ t('nav.space') }}
        </router-link>
        <router-link :to="{ name: 'tools' }" class="nav-item" active-class="active"><Icon name="menu" />{{ t('nav.tools') }}</router-link>
        <router-link :to="{ name: 'recent' }" class="nav-item" :class="{ active: route.name === 'recent' || route.name === 'favorites' }">
          <Icon name="clock" />{{ t('nav.recent') }}
        </router-link>
        <router-link :to="{ name: 'jobs' }" class="nav-item" active-class="active"><Icon name="activity" />{{ t('nav.jobs') }}</router-link>
        <router-link :to="{ name: 'shares' }" class="nav-item" active-class="active"><Icon name="share" />{{ t('nav.shares') }}</router-link>
        <router-link
          v-if="currentLocation"
          :to="{ name: 'trash', params: { id: currentLocation } }"
          class="nav-item"
          active-class="active"
        >
          <Icon name="trash" />{{ t('nav.trash') }}
        </router-link>
        <router-link
          v-if="currentLocation"
          :to="{ name: 'duplicates', params: { id: currentLocation } }"
          class="nav-item"
          active-class="active"
        >
          <Icon name="copy" />{{ t('nav.duplicates') }}
        </router-link>

        <template v-if="plugins.items.some((p) => p.pages.length)">
          <div class="nav-title">{{ t('nav.plugins') }}</div>
          <template v-for="plugin in plugins.items" :key="plugin.name">
            <router-link
              v-for="page in plugin.pages"
              :key="page.id"
              :to="{ name: 'plugin', params: { plugin: plugin.name, page: page.id } }"
              class="nav-item"
              active-class="active"
            ><Icon :name="page.icon" />{{ localText(page.title) }}</router-link>
          </template>
        </template>

        <template v-if="session.user?.is_admin">
          <div class="nav-title">{{ t('nav.admin') }}</div>
          <router-link :to="{ name: 'admin-locations' }" class="nav-item" active-class="active"><Icon name="database" />{{ t('nav.manageLocations') }}</router-link>
          <router-link :to="{ name: 'users' }" class="nav-item" active-class="active"><Icon name="users" />{{ t('nav.users') }}</router-link>
          <router-link :to="{ name: 'audit' }" class="nav-item" active-class="active"><Icon name="list" />{{ t('nav.audit') }}</router-link>
        </template>
      </nav>
      <div class="sidebar-foot">
        <router-link :to="{ name: 'account' }" class="nav-item grow" active-class="active">
          <span class="avatar">{{ (session.user?.display_name || session.user?.username || '?').slice(0, 1).toUpperCase() }}</span>
          <span class="grow">{{ session.user?.display_name || session.user?.username }}</span>
        </router-link>
        <button class="btn btn-ghost icon-btn" :title="t('nav.language')" @click="toggleLanguage"><Icon name="globe" /></button>
        <button class="btn btn-ghost icon-btn" :title="t('nav.signOut')" @click="signOut"><Icon name="logout" /></button>
      </div>
    </aside>
    <main class="main" @click="navOpen && (navOpen = false)">
      <button class="btn btn-ghost icon-btn menu-button" :title="t('nav.menu')" @click.stop="navOpen = !navOpen">
        <Icon name="menu" />
      </button>
      <router-view :key="route.name === 'files' ? 'files' : route.fullPath" />
    </main>
    <UploadPanel />
  </div>
  <div class="toasts" aria-live="polite">
    <div v-for="toast in toasts" :key="toast.id" class="toast" :class="toast.kind">
      <span class="grow">{{ toast.text }}</span>
      <button class="btn btn-ghost btn-sm icon-btn" @click="dismiss(toast.id)"><Icon name="x" :size="14" /></button>
    </div>
  </div>
</template>
