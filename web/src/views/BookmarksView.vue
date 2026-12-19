<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Recently opened files, and favourites (also in the sidebar), to go back to them. -->
<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { api } from '../api'
import { bookmarkRoute, favorites, loadFavorites, toggleFavorite } from '../bookmarks'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import FileIcon from '../components/FileIcon.vue'
import Icon from '../components/Icon.vue'
import { formatDate, formatSize } from '../format'
import { t } from '../i18n'
import { notifyError } from '../toast'
import type { Bookmark, Entry } from '../types'

const route = useRoute()
const tab = computed<'recent' | 'favorites'>(() => (route.name === 'favorites' ? 'favorites' : 'recent'))
const recent = ref<Bookmark[]>([])
const loaded = ref(false)
const clearing = ref(false)
const items = computed(() => (tab.value === 'recent' ? recent.value : favorites.items))

async function load() {
  loaded.value = false
  try {
    if (tab.value === 'recent') recent.value = (await api.get<{ items: Bookmark[] }>('/recent', { limit: 100 })).items
    else await loadFavorites()
  } catch (e) {
    notifyError(e)
  } finally {
    loaded.value = true
  }
}

async function remove(item: Bookmark) {
  try {
    if (tab.value === 'recent') {
      await api.del(`/recent/${item.id}`)
      recent.value = recent.value.filter((r) => r.id !== item.id)
    } else await toggleFavorite(item.location_id, item.path)
  } catch (e) {
    notifyError(e)
  }
}

async function clearAll() {
  await api.del('/recent')
  recent.value = []
}

function folderText(item: Bookmark): string {
  const folder = item.path.split('/').slice(0, -1).join('/')
  return folder ? `${item.location_name} / ${folder}` : item.location_name
}

/** What FileIcon needs to draw a thumbnail or the right file icon. */
function asEntry(item: Bookmark): Entry {
  return {
    id: item.id, path: item.path, name: item.name, kind: item.kind, ext: item.ext ?? '', preview: item.preview ?? null,
    thumb: item.thumb ?? null, archive: item.archive ?? null, size: item.size ?? 0, files: null, dirs: null,
    mtime: item.mtime ?? '', mtime_ns: item.mtime_ns ?? 0, nlink: 1, indexed_at: '',
  }
}

watch(tab, load)
onMounted(load)
</script>

<template>
  <header class="topbar">
    <h1 class="grow">{{ t(tab === 'recent' ? 'nav.recent' : 'nav.favorites') }}</h1>
    <div class="segmented" role="tablist">
      <router-link class="btn btn-sm" :class="{ active: tab === 'recent' }" :to="{ name: 'recent' }" role="tab" :aria-selected="tab === 'recent'">
        <Icon name="clock" :size="15" />{{ t('nav.recent') }}
      </router-link>
      <router-link class="btn btn-sm" :class="{ active: tab === 'favorites' }" :to="{ name: 'favorites' }" role="tab" :aria-selected="tab === 'favorites'">
        <Icon name="star" :size="15" />{{ t('nav.favorites') }}
      </router-link>
    </div>
    <button v-if="tab === 'recent' && recent.length" class="btn btn-sm" @click="clearing = true"><Icon name="trash" :size="15" />{{ t('recent.clear') }}</button>
  </header>
  <section class="content">
    <div v-if="loaded && !items.length" class="card empty">
      <Icon :name="tab === 'recent' ? 'clock' : 'star'" :size="40" />
      <div class="title">{{ t(tab === 'recent' ? 'recent.empty' : 'favorites.empty') }}</div>
      <p>{{ t(tab === 'recent' ? 'recent.emptyHint' : 'favorites.emptyHint') }}</p>
    </div>
    <div v-else-if="items.length" class="table-wrap">
      <table class="table">
        <thead>
          <tr>
            <th>{{ t('common.name') }}</th>
            <th class="hide-narrow">{{ t('recent.where') }}</th>
            <th class="num hide-narrow">{{ t('common.size') }}</th>
            <th class="hide-narrow">{{ t(tab === 'recent' ? 'recent.opened' : 'favorites.addedAt') }}</th>
            <th style="width: 44px"></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in items" :key="item.id">
            <td>
              <div class="name-cell">
                <Icon v-if="item.kind === 'dir'" name="folder" class="icon-folder" />
                <FileIcon v-else-if="item.exists" :entry="asEntry(item)" :location-id="item.location_id" :size="item.thumb ? 28 : 18" class="icon-file" />
                <Icon v-else name="file" class="icon-file" />
                <router-link v-if="item.exists" class="name" :to="bookmarkRoute(item)">{{ item.name }}</router-link>
                <span v-else class="name faint">{{ item.name }}</span>
                <span v-if="!item.exists" class="badge">{{ t('favorites.missing') }}</span>
              </div>
              <div class="muted show-narrow ellipsis" style="font-size: 12px">{{ folderText(item) }}</div>
            </td>
            <td class="hide-narrow muted ellipsis" style="max-width: 280px" :title="folderText(item)">{{ folderText(item) }}</td>
            <td class="num hide-narrow muted">{{ item.kind === 'file' && item.exists ? formatSize(item.size ?? 0) : '' }}</td>
            <td class="hide-narrow muted nowrap">{{ formatDate((tab === 'recent' ? item.opened_at : item.created_at) ?? '') }}</td>
            <td>
              <button class="btn btn-ghost btn-sm icon-btn" :title="t(tab === 'recent' ? 'recent.remove' : 'favorites.remove')" @click="remove(item)">
                <Icon :name="tab === 'recent' ? 'x' : 'star'" :size="15" :class="{ starred: tab === 'favorites' }" />
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
  <ConfirmDialog
    v-if="clearing"
    :title="t('recent.clear')"
    :message="t('recent.clearConfirm')"
    :confirm-text="t('recent.clear')"
    :action="clearAll"
    @close="clearing = false"
  />
</template>
