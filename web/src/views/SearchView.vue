<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Search a location's index by name, with filters for type, size and date. -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, ApiError, downloadUrl } from '../api'
import ArchiveModal from '../components/ArchiveModal.vue'
import FileIcon from '../components/FileIcon.vue'
import Icon from '../components/Icon.vue'
import PreviewModal from '../components/PreviewModal.vue'
import { formatCount, formatDate, formatSize, parentPath } from '../format'
import { errorText, t, type Key } from '../i18n'
import { apiFilters, FILE_TYPES, isSearch, readState, SIZE_PRESETS, stateQuery, TIME_PRESETS, type SearchState } from '../searchFilters'
import { locationById, session } from '../session'
import type { Entry, SearchCount, SearchPage } from '../types'

const PAGE = 100
const route = useRoute()
const router = useRouter()
const locationId = computed(() => Number(route.params.id))
const location = computed(() => locationById(locationId.value))
const state = computed(() => readState(route.query))
const typed = ref(state.value.q)
const items = ref<Entry[]>([])
const cursor = ref<string | null>(null)
const total = ref<SearchCount | null>(null)
const loading = ref(false)
const loadError = ref<ApiError | null>(null)
const previewing = ref<number | null>(null)
const archiveOpen = ref<Entry | null>(null)
const input = ref<HTMLInputElement | null>(null)
const files = computed(() => items.value.filter((e) => e.kind === 'file'))
let generation = 0
let typingTimer = 0

function change(patch: Partial<SearchState>) {
  router.replace({ name: 'search', params: { id: locationId.value }, query: stateQuery({ ...state.value, ...patch }) })
}

function onType() {
  window.clearTimeout(typingTimer)
  typingTimer = window.setTimeout(() => change({ q: typed.value }), 300)
}

function submit() {
  window.clearTimeout(typingTimer)
  change({ q: typed.value })
}

async function load(more = false) {
  const gen = more ? generation : ++generation
  if (!more) {
    items.value = []
    cursor.value = null
    total.value = null
    loadError.value = null
    previewing.value = null
  }
  if (!isSearch(state.value)) return
  const filters = apiFilters(state.value)
  loading.value = true
  if (!more) {
    void api.get<SearchCount>(`/locations/${locationId.value}/search/count`, filters)
      .then((count) => { if (gen === generation) total.value = count })
      .catch(() => {})
  }
  try {
    const page = await api.get<SearchPage>(`/locations/${locationId.value}/search`, {
      ...filters, sort: state.value.sort, order: state.value.order, limit: PAGE,
      cursor: more ? cursor.value : undefined,
    })
    if (gen !== generation) return
    items.value = more ? [...items.value, ...page.items] : page.items
    cursor.value = page.next_cursor
  } catch (e) {
    if (gen !== generation) return
    loadError.value = e instanceof ApiError ? e : new ApiError(0, 'error', String(e))
  } finally {
    if (gen === generation) loading.value = false
  }
}

watch(() => [locationId.value, route.query], () => {
  if (route.name !== 'search') return
  if (state.value.q !== typed.value.trim() && document.activeElement !== input.value) typed.value = state.value.q
  void load()
}, { deep: true })

onMounted(async () => {
  void load()
  await nextTick()
  input.value?.focus()
})
onBeforeUnmount(() => window.clearTimeout(typingTimer))

function setSort(key: SearchState['sort']) {
  if (state.value.sort === key) change({ order: state.value.order === 'asc' ? 'desc' : 'asc' })
  else change({ sort: key, order: key === 'name' ? 'asc' : 'desc' })
}

function folderOf(entry: Entry) {
  const parent = parentPath(entry.path)
  return { name: 'files', params: { id: locationId.value, path: parent ? parent.split('/') : [] }, query: { select: entry.name } }
}

function folderRoute(entry: Entry) {
  return { name: 'files', params: { id: locationId.value, path: entry.path.split('/') } }
}

/** A plain click shows the file; with a modifier key (or the middle button) it downloads. */
function openFile(event: MouseEvent, entry: Entry) {
  if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button !== 0) return
  event.preventDefault()
  if (entry.archive) archiveOpen.value = entry
  else previewing.value = files.value.findIndex((e) => e.path === entry.path)
}

const summary = computed(() => {
  const c = total.value
  if (!c) return items.value.length ? t('search.counting') : ''
  if (c.more) return t('search.manyResults', { count: formatCount(c.count) })
  return t('search.results', { count: formatCount(c.count), size: formatSize(c.size) })
})
</script>

<template>
  <header class="topbar">
    <h1 class="grow">{{ t('search.title') }}</h1>
    <select
      v-if="session.locations.length > 1"
      class="select"
      style="width: auto"
      :value="locationId"
      :aria-label="t('search.location')"
      @change="router.push({ name: 'search', params: { id: ($event.target as HTMLSelectElement).value }, query: route.query })"
    >
      <option v-for="loc in session.locations" :key="loc.id" :value="loc.id">{{ loc.name }}</option>
    </select>
  </header>
  <section class="content">
    <form class="search-box" role="search" @submit.prevent="submit">
      <Icon name="search" :size="18" class="faint" />
      <input
        ref="input"
        v-model="typed"
        type="search"
        class="grow"
        :placeholder="t('search.placeholder')"
        :aria-label="t('search.title')"
        maxlength="2048"
        @input="onType"
      />
    </form>
    <div class="search-filters">
      <select class="select" :value="state.type" :aria-label="t('search.anyType')" @change="change({ type: ($event.target as HTMLSelectElement).value })">
        <option value="">{{ t('search.anyType') }}</option>
        <option v-for="type in FILE_TYPES" :key="type" :value="type">{{ t(`search.type.${type}` as Key) }}</option>
      </select>
      <select class="select" :value="state.kind" :aria-label="t('search.anyKind')" @change="change({ kind: ($event.target as HTMLSelectElement).value })">
        <option value="">{{ t('search.anyKind') }}</option>
        <option value="file">{{ t('search.filesOnly') }}</option>
        <option value="dir">{{ t('search.foldersOnly') }}</option>
      </select>
      <select class="select" :value="state.size" :aria-label="t('search.anySize')" @change="change({ size: ($event.target as HTMLSelectElement).value })">
        <option value="">{{ t('search.anySize') }}</option>
        <option v-for="key in Object.keys(SIZE_PRESETS)" :key="key" :value="key">{{ t(`search.size.${key}` as Key) }}</option>
      </select>
      <select class="select" :value="state.modified" :aria-label="t('search.anyTime')" @change="change({ modified: ($event.target as HTMLSelectElement).value })">
        <option value="">{{ t('search.anyTime') }}</option>
        <option v-for="key in TIME_PRESETS" :key="key" :value="key">{{ t(`search.time.${key}` as Key) }}</option>
      </select>
      <span v-if="state.path" class="chip">
        <Icon name="folder" :size="14" />{{ t('search.inFolder', { path: state.path }) }}
        <button type="button" class="btn btn-ghost btn-sm icon-btn" :title="t('search.everywhere')" @click="change({ path: '' })"><Icon name="x" :size="13" /></button>
      </span>
    </div>

    <div v-if="loadError" class="card empty">
      <Icon name="search" :size="40" />
      <div class="title">{{ errorText(loadError) }}</div>
    </div>
    <div v-else-if="!isSearch(state)" class="card empty">
      <Icon name="search" :size="40" />
      <div class="title">{{ t('search.start') }}</div>
    </div>
    <template v-else>
      <p class="hint-text search-summary">{{ loading && !items.length ? t('common.loading') : summary }}</p>
      <div v-if="!loading && !items.length" class="card empty">
        <Icon name="search" :size="40" />
        <div class="title">{{ t('search.none') }}</div>
      </div>
      <div v-else-if="items.length" class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <th class="sortable" @click="setSort('name')">
                {{ t('common.name') }} <Icon v-if="state.sort === 'name'" :name="state.order === 'asc' ? 'up' : 'down'" :size="13" />
              </th>
              <th class="sortable num" @click="setSort('size')">
                {{ t('common.size') }} <Icon v-if="state.sort === 'size'" :name="state.order === 'asc' ? 'up' : 'down'" :size="13" />
              </th>
              <th class="sortable hide-narrow" @click="setSort('mtime')">
                {{ t('common.modified') }} <Icon v-if="state.sort === 'mtime'" :name="state.order === 'asc' ? 'up' : 'down'" :size="13" />
              </th>
              <th />
            </tr>
          </thead>
          <tbody>
            <tr v-for="entry in items" :key="entry.id">
              <td class="result-cell">
                <div class="name-cell">
                  <template v-if="entry.kind === 'dir'">
                    <Icon name="folder" class="icon-folder" />
                    <div class="stack result-name">
                      <router-link class="name" :to="folderRoute(entry)">{{ entry.name }}</router-link>
                      <router-link class="result-path" :to="folderOf(entry)">{{ parentPath(entry.path) || location?.name }}</router-link>
                    </div>
                  </template>
                  <template v-else>
                    <FileIcon :entry="entry" :location-id="locationId" :size="entry.thumb ? 32 : 18" class="icon-file" />
                    <div class="stack result-name">
                      <a v-if="entry.kind === 'file'" class="name" :href="downloadUrl(locationId, entry.path)" @click="openFile($event, entry)">{{ entry.name }}</a>
                      <span v-else class="name muted">{{ entry.name }}</span>
                      <router-link class="result-path" :to="folderOf(entry)">{{ parentPath(entry.path) || location?.name }}</router-link>
                    </div>
                  </template>
                </div>
              </td>
              <td class="num nowrap">{{ formatSize(entry.size) }}</td>
              <td class="hide-narrow muted nowrap">{{ formatDate(entry.mtime) }}</td>
              <td class="nowrap" style="text-align: right">
                <router-link class="btn btn-sm btn-ghost icon-btn" :to="folderOf(entry)" :title="t('search.openFolder')"><Icon name="folder" :size="15" /></router-link>
                <a v-if="entry.kind === 'file'" class="btn btn-sm btn-ghost icon-btn" :href="downloadUrl(locationId, entry.path)" :title="t('files.download')"><Icon name="download" :size="15" /></a>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="cursor" style="text-align: center; margin-top: 12px">
        <button class="btn" :disabled="loading" @click="load(true)">{{ t('common.loadMore') }}</button>
      </div>
      <p v-if="location?.last_indexed_at" class="hint-text">{{ t('search.fromIndex', { when: formatDate(location.last_indexed_at) }) }}</p>
    </template>
  </section>

  <ArchiveModal v-if="archiveOpen" :location-id="locationId" :entry="archiveOpen" :can-extract="false" @close="archiveOpen = null" @extract="archiveOpen = null" />
  <PreviewModal
    v-if="previewing !== null && previewing >= 0"
    :location-id="locationId"
    :entries="files"
    :start="previewing"
    @close="previewing = null"
  />
</template>
