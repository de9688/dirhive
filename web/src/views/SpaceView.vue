<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Where a folder's space goes: what it holds by size, by type, its largest and oldest files. -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { api, ApiError, downloadUrl } from '../api'
import FileIcon from '../components/FileIcon.vue'
import Icon from '../components/Icon.vue'
import { formatCount, formatDate, formatSize, parentPath } from '../format'
import { errorText, t, type Key } from '../i18n'
import { stateQuery } from '../searchFilters'
import { locationById } from '../session'
import type { Entry, FileType, SearchPage, SpaceOld, SpaceOverview, SpaceTypes } from '../types'

const LIST = 10
const OLD_YEARS = [1, 2, 3, 5]
const TYPE_ICONS: Record<FileType, string> = {
  video: 'film', image: 'image', audio: 'music', document: 'doc', archive: 'archive', text: 'file', other: 'file',
}

const route = useRoute()
const locationId = computed(() => Number(route.params.id))
const location = computed(() => locationById(locationId.value))
const path = computed(() => {
  const raw = route.params.path
  return Array.isArray(raw) ? raw.filter(Boolean).join('/') : (raw ?? '')
})
const segments = computed(() => (path.value ? path.value.split('/') : []))

const overview = ref<SpaceOverview | null>(null)
const types = ref<SpaceTypes | null>(null)
const largest = ref<Entry[] | null>(null)
const old = ref<SpaceOld | null>(null)
const oldFiles = ref<Entry[] | null>(null)
const oldYears = ref(Number(localStorage.getItem('dirhive.oldYears')) || 2)
const loadError = ref<ApiError | null>(null)
let generation = 0

const folderSize = computed(() => overview.value?.folder.size ?? 0)

function share(size: number, of = folderSize.value): string {
  if (!of) return '0%'
  const p = (100 * size) / of
  return p >= 10 || p === 0 ? `${Math.round(p)}%` : p >= 1 ? `${p.toFixed(1)}%` : '<1%'
}

function width(size: number, of = folderSize.value): string {
  return `${of ? Math.max(0.5, (100 * size) / of) : 0}%`
}

async function load() {
  const gen = ++generation
  loadError.value = null
  overview.value = types.value = largest.value = null
  const where = { path: path.value || undefined }
  try {
    const result = await api.get<SpaceOverview>(`/locations/${locationId.value}/space`, { ...where, limit: 50 })
    if (gen !== generation) return
    overview.value = result
  } catch (e) {
    if (gen === generation) loadError.value = e instanceof ApiError ? e : new ApiError(0, 'error', String(e))
    return
  }
  // The rest adds up files below the folder, which takes a moment in big ones: each part
  // shows up when it is ready.
  void api.get<SpaceTypes>(`/locations/${locationId.value}/space/types`, where)
    .then((r) => { if (gen === generation) types.value = r })
    .catch(() => {})
  void api.get<SearchPage>(`/locations/${locationId.value}/search`, { ...where, kind: 'file', sort: 'size', order: 'desc', limit: LIST })
    .then((r) => { if (gen === generation) largest.value = r.items })
    .catch(() => {})
  void loadOld(gen)
}

async function loadOld(gen = generation) {
  old.value = null
  oldFiles.value = null
  const where = { path: path.value || undefined }
  try {
    const result = await api.get<SpaceOld>(`/locations/${locationId.value}/space/old`, { ...where, days: oldYears.value * 365 })
    if (gen !== generation) return
    old.value = result
    if (!result.count) {
      oldFiles.value = []
      return
    }
    const page = await api.get<SearchPage>(`/locations/${locationId.value}/search`, {
      ...where, kind: 'file', modified_before: result.before, sort: 'size', order: 'desc', limit: LIST,
    })
    if (gen === generation) oldFiles.value = page.items
  } catch {
    // shown as missing; the overview above has the error if there is one
  }
}

watch([locationId, path], () => void load(), { immediate: true })
watch(oldYears, (years) => {
  localStorage.setItem('dirhive.oldYears', String(years))
  void loadOld()
})

function spaceRoute(entryPath: string) {
  return { name: 'space', params: { id: locationId.value, path: entryPath ? entryPath.split('/') : [] } }
}

function crumbRoute(i: number) {
  return spaceRoute(segments.value.slice(0, i + 1).join('/'))
}

function folderOf(entry: Entry) {
  const parent = parentPath(entry.path)
  return { name: 'files', params: { id: locationId.value, path: parent ? parent.split('/') : [] }, query: { select: entry.name } }
}

function searchRoute(filters: Record<string, string>) {
  return { name: 'search', params: { id: locationId.value }, query: stateQuery({ path: path.value, ...filters }) }
}

const oldSearch = computed(() => searchRoute({ kind: 'file', modified: `older-${oldYears.value * 365}d`, sort: 'size', order: 'desc' }))

const disk = computed(() => {
  const d = overview.value?.disk
  if (!d || !d.total) return null
  const used = Math.max(0, d.total - d.free)
  const here = Math.min(folderSize.value, used)
  return { ...d, used, here, other: used - here }
})
</script>

<template>
  <header class="topbar">
    <nav class="crumbs grow" aria-label="breadcrumb">
      <span class="faint">{{ t('space.title') }}:</span>
      <router-link v-if="segments.length" :to="spaceRoute('')">{{ location?.name }}</router-link>
      <span v-else class="current">{{ location?.name }}</span>
      <template v-for="(segment, i) in segments" :key="i">
        <Icon name="right" :size="15" />
        <span v-if="i === segments.length - 1" class="current">{{ segment }}</span>
        <router-link v-else :to="crumbRoute(i)">{{ segment }}</router-link>
      </template>
    </nav>
    <div class="toolbar">
      <router-link class="btn" :to="searchRoute({})"><Icon name="search" :size="16" /><span class="hide-narrow">{{ t('space.searchHere') }}</span></router-link>
      <router-link class="btn" :to="{ name: 'files', params: { id: locationId, path: segments } }"><Icon name="folder" :size="16" /><span class="hide-narrow">{{ t('space.openFolder') }}</span></router-link>
    </div>
  </header>
  <section class="content">
    <div v-if="loadError" class="card empty">
      <Icon name="database" :size="40" />
      <div class="title">{{ errorText(loadError) }}</div>
    </div>
    <div v-else-if="!overview" class="card empty"><div class="title">{{ t('common.loading') }}</div></div>
    <template v-else>
      <div class="space-summary">
        <div class="card space-total">
          <div class="faint">{{ t('space.total') }}</div>
          <div class="space-big">{{ formatSize(overview.folder.size) }}</div>
          <div class="muted">{{ t('files.contents', { files: formatCount(overview.folder.files), dirs: formatCount(overview.folder.dirs) }) }}</div>
        </div>
        <div v-if="disk" class="card space-disk">
          <div class="row"><span class="faint grow nowrap">{{ t('space.disk') }}</span>
            <span class="muted">{{ t('space.diskLine', { used: formatSize(disk.used), total: formatSize(disk.total), free: formatSize(disk.free) }) }}</span></div>
          <div class="disk-bar" role="img" :aria-label="t('space.diskLine', { used: formatSize(disk.used), total: formatSize(disk.total), free: formatSize(disk.free) })">
            <div class="here" :style="{ width: width(disk.here, disk.total) }" />
            <div class="other" :style="{ width: width(disk.other, disk.total) }" />
          </div>
          <div class="legend">
            <span><i class="here" />{{ t('space.thisFolder') }} · {{ formatSize(disk.here) }}</span>
            <span><i class="other" />{{ t('space.otherUsed') }} · {{ formatSize(disk.other) }}</span>
            <span><i />{{ t('space.free') }} · {{ formatSize(disk.free) }}</span>
          </div>
        </div>
      </div>

      <div class="space-grid">
        <div class="card">
          <h2 class="card-title">{{ t('space.children') }}</h2>
          <div v-if="!overview.items.length" class="muted">{{ t('files.emptyFolder') }}</div>
          <div v-for="entry in overview.items" :key="entry.id" class="space-row">
            <div class="row space-label">
              <template v-if="entry.kind === 'dir'">
                <Icon name="folder" class="icon-folder" :size="16" />
                <router-link class="ellipsis grow" :to="spaceRoute(entry.path)" :title="entry.name">{{ entry.name }}</router-link>
                <span class="faint nowrap hide-narrow">{{ t('common.items', { n: formatCount((entry.files ?? 0) + (entry.dirs ?? 0)) }) }}</span>
              </template>
              <template v-else>
                <FileIcon :entry="entry" :location-id="locationId" :size="16" class="icon-file" />
                <a v-if="entry.kind === 'file'" class="ellipsis grow" :href="downloadUrl(locationId, entry.path)" :title="entry.name">{{ entry.name }}</a>
                <span v-else class="ellipsis grow muted">{{ entry.name }}</span>
              </template>
              <span class="nowrap num">{{ formatSize(entry.size) }}</span>
              <span class="nowrap faint share">{{ share(entry.size) }}</span>
            </div>
            <div class="bar"><div :style="{ width: width(entry.size) }" /></div>
          </div>
          <div v-if="overview.more.count" class="muted space-more">{{ t('space.more', { n: overview.more.count, size: formatSize(overview.more.size) }) }}</div>
        </div>

        <div class="card">
          <h2 class="card-title">{{ t('space.byType') }}</h2>
          <div v-if="!types" class="muted">{{ t('common.loading') }}</div>
          <div v-else-if="!types.files" class="muted">{{ t('space.noFiles') }}</div>
          <template v-else>
            <router-link
              v-for="row in types.types.filter((r) => r.count)"
              :key="row.type"
              class="space-row link-row"
              :to="searchRoute({ type: row.type, sort: 'size', order: 'desc' })"
            >
              <div class="row space-label">
                <Icon :name="TYPE_ICONS[row.type]" :size="16" :class="`type-${row.type}`" />
                <span class="grow ellipsis">{{ t(`search.type.${row.type}` as Key) }}</span>
                <span class="faint nowrap hide-narrow">{{ formatCount(row.count) }}</span>
                <span class="nowrap num">{{ formatSize(row.size) }}</span>
                <span class="nowrap faint share">{{ share(row.size, types.size) }}</span>
              </div>
              <div class="bar" :class="`type-${row.type}`"><div :style="{ width: width(row.size, types.size) }" /></div>
            </router-link>
            <div class="faint ext-title">{{ t('space.topExtensions') }}</div>
            <div class="ext-chips">
              <span v-for="ext in types.extensions" :key="ext.ext" class="chip">
                <strong>{{ ext.ext || t('space.noExt') }}</strong> {{ formatSize(ext.size) }}
              </span>
            </div>
          </template>
        </div>

        <div class="card">
          <div class="row card-head">
            <h2 class="card-title grow">{{ t('space.largest') }}</h2>
            <router-link class="btn btn-sm btn-ghost" :to="searchRoute({ kind: 'file', sort: 'size', order: 'desc' })">{{ t('space.showAll') }}</router-link>
          </div>
          <div v-if="!largest" class="muted">{{ t('common.loading') }}</div>
          <div v-else-if="!largest.length" class="muted">{{ t('space.noFiles') }}</div>
          <div v-for="entry in largest ?? []" :key="entry.id" class="file-row">
            <FileIcon :entry="entry" :location-id="locationId" :size="16" class="icon-file" />
            <div class="grow result-name">
              <a class="ellipsis" :href="downloadUrl(locationId, entry.path)" :title="entry.name">{{ entry.name }}</a>
              <router-link class="result-path" :to="folderOf(entry)">{{ parentPath(entry.path) || location?.name }}</router-link>
            </div>
            <span class="nowrap num">{{ formatSize(entry.size) }}</span>
          </div>
        </div>

        <div class="card">
          <div class="row card-head">
            <h2 class="card-title grow">{{ t('space.old') }}</h2>
            <select v-model.number="oldYears" class="select select-sm" style="width: auto" :aria-label="t('space.olderThan')">
              <option v-for="years in OLD_YEARS" :key="years" :value="years">{{ t('space.years', { n: years }) }}</option>
            </select>
          </div>
          <div v-if="!old" class="muted">{{ t('common.loading') }}</div>
          <div v-else-if="!old.count" class="muted">{{ t('space.noneOld') }}</div>
          <template v-else>
            <p class="old-summary">{{ t('space.oldSummary', { count: formatCount(old.count), size: formatSize(old.size), share: share(old.size) }) }}</p>
            <div v-for="entry in oldFiles ?? []" :key="entry.id" class="file-row">
              <FileIcon :entry="entry" :location-id="locationId" :size="16" class="icon-file" />
              <div class="grow result-name">
                <a class="ellipsis" :href="downloadUrl(locationId, entry.path)" :title="entry.name">{{ entry.name }}</a>
                <router-link class="result-path" :to="folderOf(entry)">{{ parentPath(entry.path) || location?.name }} · {{ formatDate(entry.mtime) }}</router-link>
              </div>
              <span class="nowrap num">{{ formatSize(entry.size) }}</span>
            </div>
            <router-link class="btn btn-sm btn-ghost" style="margin-top: 8px" :to="oldSearch">{{ t('space.showAll') }}</router-link>
          </template>
        </div>
      </div>
      <p v-if="location?.last_indexed_at" class="hint-text">{{ t('space.fromIndex', { when: formatDate(location.last_indexed_at) }) }}</p>
    </template>
  </section>
</template>
