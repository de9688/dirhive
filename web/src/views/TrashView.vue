<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import Icon from '../components/Icon.vue'
import { formatCount, formatDate, formatSize, parentPath } from '../format'
import { t } from '../i18n'
import { can, locationById, refreshLocations, session } from '../session'
import { notify, notifyError } from '../toast'
import type { Entry, Job, TrashItem, TrashPage } from '../types'

const route = useRoute()
const router = useRouter()
const locationId = computed(() => Number(route.params.id))
const location = computed(() => locationById(locationId.value))
const items = ref<TrashItem[]>([])
const retentionDays = ref(0)
const loading = ref(true)
const total = ref(0)
const size = ref(0)
const nextBefore = ref<number | null>(null)
const query = ref('')
const searched = ref('') // what the list was looked up with
const purging = ref<TrashItem | null>(null)
const emptying = ref(false)

let asked = 0

async function load(more = false) {
  const turn = ++asked
  loading.value = true
  try {
    const q = more ? searched.value : query.value.trim()
    const page = await api.get<TrashPage>(`/locations/${locationId.value}/trash`, {
      q, limit: 100, before_id: more ? nextBefore.value : undefined,
    })
    if (turn !== asked) return // another location or search was asked for meanwhile
    items.value = more ? [...items.value, ...page.items] : page.items
    searched.value = q
    nextBefore.value = page.next_before_id
    total.value = page.total
    size.value = page.size
    retentionDays.value = page.retention_days
  } catch (e) {
    if (turn === asked) notifyError(e)
  } finally {
    if (turn === asked) loading.value = false
  }
}

function gone(item: TrashItem) {
  items.value = items.value.filter((i) => i.id !== item.id)
  total.value = Math.max(0, total.value - 1)
  size.value = Math.max(0, size.value - item.size)
  if (!items.value.length && nextBefore.value) void load()
}

function clearSearch() {
  query.value = ''
  void load()
}

async function restore(item: TrashItem) {
  try {
    await api.post<{ entry: Entry; job: Job | null }>(`/locations/${locationId.value}/trash/${item.id}/restore`)
    notify(t('trash.restored', { path: item.original_path }), 'success')
    gone(item)
    void refreshLocations()
  } catch (e) {
    notifyError(e)
  }
}

async function purge() {
  const item = purging.value
  if (!item) return
  await api.del(`/locations/${locationId.value}/trash/${item.id}`)
  notify(t('trash.deleted'), 'success')
  gone(item)
}

async function emptyTrash() {
  await api.del(`/locations/${locationId.value}/trash`)
  notify(t('trash.emptied'), 'success')
  clearSearch()
}

function openOriginal(item: TrashItem) {
  const parent = parentPath(item.original_path)
  router.push({ name: 'files', params: { id: locationId.value, path: parent ? parent.split('/') : [] } })
}

// Emptying takes everything, also what a search does not show: only offered without one.
const canEmpty = computed(() => can(location.value, 'manage') && items.value.length > 0 && !searched.value)

onMounted(() => load())
watch(locationId, () => {
  items.value = []
  clearSearch()
})
</script>

<template>
  <header class="topbar">
    <h1 class="grow">{{ t('trash.title') }}</h1>
    <select
      v-if="session.locations.length > 1"
      class="select"
      style="width: auto"
      :value="locationId"
      :aria-label="t('trash.location')"
      @change="router.push({ name: 'trash', params: { id: ($event.target as HTMLSelectElement).value } })"
    >
      <option v-for="loc in session.locations" :key="loc.id" :value="loc.id">{{ loc.name }}</option>
    </select>
    <button class="btn icon-btn" :title="t('common.refresh')" @click="load()"><Icon name="refresh" :size="17" /></button>
    <button v-if="canEmpty" class="btn btn-danger" @click="emptying = true">
      <Icon name="trash" :size="16" /><span class="hide-narrow">{{ t('trash.emptyAll') }}</span>
    </button>
  </header>
  <section class="content">
    <p v-if="retentionDays > 0" class="hint-text" style="margin: 0 0 12px">{{ t('trash.retention', { n: retentionDays }) }}</p>
    <form v-if="items.length || searched" class="search-box" role="search" style="margin-bottom: 12px" @submit.prevent="load()">
      <Icon name="search" :size="18" class="faint" />
      <input v-model="query" type="search" :placeholder="t('trash.search')" :aria-label="t('trash.search')" @search="load()" />
    </form>
    <p v-if="items.length" class="muted" style="margin: 0 0 12px">
      {{ t(searched ? 'trash.found' : 'trash.holds', { n: total, count: formatCount(total), size: formatSize(size) }) }}
    </p>
    <div v-if="loading && !items.length" class="card empty"><div class="title">{{ t('common.loading') }}</div></div>
    <div v-else-if="!items.length" class="card empty">
      <Icon name="trash" :size="40" />
      <div class="title">{{ t(searched ? 'trash.noneFound' : 'trash.empty') }}</div>
      <button v-if="searched" class="btn" @click="clearSearch">{{ t('trash.showAll') }}</button>
    </div>
    <div v-else-if="items.length" class="table-wrap">
      <table class="table">
        <thead>
          <tr>
            <th>{{ t('common.name') }}</th>
            <th class="hide-narrow">{{ t('trash.originalPath') }}</th>
            <th class="num">{{ t('common.size') }}</th>
            <th class="hide-narrow">{{ t('trash.deletedAt') }}</th>
            <th />
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in items" :key="item.id">
            <td>
              <div class="name-cell">
                <Icon :name="item.kind === 'dir' ? 'folder' : 'file'" :class="item.kind === 'dir' ? 'icon-folder' : 'icon-file'" />
                <span class="name">{{ item.name }}</span>
              </div>
            </td>
            <td class="hide-narrow muted">
              <a href="#" @click.prevent="openOriginal(item)">/{{ parentPath(item.original_path) }}</a>
            </td>
            <td class="num">
              {{ formatSize(item.size) }}
              <div v-if="item.kind === 'dir'" class="faint" style="font-size: 12px">{{ t('common.files', { n: formatCount(item.files) }) }}</div>
            </td>
            <td class="hide-narrow muted nowrap">{{ formatDate(item.deleted_at) }}</td>
            <td class="nowrap" style="text-align: right">
              <button v-if="can(location, 'write')" class="btn btn-sm" @click="restore(item)"><Icon name="restore" :size="15" />{{ t('trash.restore') }}</button>
              <button v-if="can(location, 'manage')" class="btn btn-sm btn-danger" style="margin-left: 6px" @click="purging = item">
                {{ t('trash.deleteForever') }}
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="nextBefore && items.length" style="text-align: center; margin-top: 12px">
      <button class="btn" :disabled="loading" @click="load(true)">{{ t('common.loadMore') }}</button>
      <div class="faint" style="font-size: 12px; margin-top: 6px">{{ t('trash.shown', { n: formatCount(items.length), total: formatCount(total) }) }}</div>
    </div>
  </section>
  <ConfirmDialog
    v-if="purging"
    :title="t('trash.deleteForever')"
    :message="t('trash.confirmDelete', { name: purging.name })"
    :confirm-text="t('trash.deleteForever')"
    danger
    :action="purge"
    @close="purging = null"
  />
  <ConfirmDialog
    v-if="emptying"
    :title="t('trash.emptyAll')"
    :message="t('trash.confirmEmpty', { n: total, count: formatCount(total), size: formatSize(size) })"
    :confirm-text="t('trash.emptyAll')"
    danger
    :action="emptyTrash"
    @close="emptying = false"
  />
</template>
