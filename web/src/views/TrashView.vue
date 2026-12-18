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
import type { Entry, Job, TrashItem } from '../types'

const route = useRoute()
const router = useRouter()
const locationId = computed(() => Number(route.params.id))
const location = computed(() => locationById(locationId.value))
const items = ref<TrashItem[]>([])
const retentionDays = ref(0)
const loading = ref(true)
const purging = ref<TrashItem | null>(null)
const emptying = ref(false)

async function load() {
  loading.value = true
  try {
    const result = await api.get<{ items: TrashItem[]; retention_days: number }>(`/locations/${locationId.value}/trash`)
    items.value = result.items
    retentionDays.value = result.retention_days
  } catch (e) {
    notifyError(e)
  } finally {
    loading.value = false
  }
}

async function restore(item: TrashItem) {
  try {
    await api.post<{ entry: Entry; job: Job | null }>(`/locations/${locationId.value}/trash/${item.id}/restore`)
    notify(t('trash.restored', { path: item.original_path }), 'success')
    items.value = items.value.filter((i) => i.id !== item.id)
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
  items.value = items.value.filter((i) => i.id !== item.id)
}

async function emptyTrash() {
  await api.del(`/locations/${locationId.value}/trash`)
  notify(t('trash.emptied'), 'success')
  items.value = []
}

function openOriginal(item: TrashItem) {
  const parent = parentPath(item.original_path)
  router.push({ name: 'files', params: { id: locationId.value, path: parent ? parent.split('/') : [] } })
}

onMounted(load)
watch(locationId, load)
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
    <button class="btn icon-btn" :title="t('common.refresh')" @click="load"><Icon name="refresh" :size="17" /></button>
    <button v-if="can(location, 'manage') && items.length" class="btn btn-danger" @click="emptying = true">
      <Icon name="trash" :size="16" /><span class="hide-narrow">{{ t('trash.emptyAll') }}</span>
    </button>
  </header>
  <section class="content">
    <p v-if="retentionDays > 0" class="hint-text" style="margin: 0 0 12px">{{ t('trash.retention', { n: retentionDays }) }}</p>
    <div v-if="!loading && !items.length" class="card empty">
      <Icon name="trash" :size="40" />
      <div class="title">{{ t('trash.empty') }}</div>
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
    :message="t('trash.confirmEmpty', { n: items.length })"
    :confirm-text="t('trash.emptyAll')"
    danger
    :action="emptyTrash"
    @close="emptying = false"
  />
</template>
