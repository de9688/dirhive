<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { api } from '../../api'
import ConfirmDialog from '../../components/ConfirmDialog.vue'
import Icon from '../../components/Icon.vue'
import Modal from '../../components/Modal.vue'
import { formatCount, formatDate, formatSize } from '../../format'
import { errorText, hasKey, t } from '../../i18n'
import { refreshLocations, session } from '../../session'
import { notify, notifyError } from '../../toast'
import type { Job, Location } from '../../types'

const editing = ref<Location | null>(null)
const isNew = ref(false)
const SCHEDULES = [0, 15, 30, 60, 360, 720, 1440, 10080]
const form = ref({ name: '', root: '', one_filesystem: true, enabled: true, index_every_minutes: 0, sharing: true })
const error = ref('')
const busy = ref(false)
const deleting = ref<Location | null>(null)
let timer = 0

function startNew() {
  isNew.value = true
  editing.value = {} as Location
  form.value = { name: '', root: '', one_filesystem: true, enabled: true, index_every_minutes: 0, sharing: true }
  error.value = ''
}

function startEdit(loc: Location) {
  isNew.value = false
  editing.value = loc
  form.value = {
    name: loc.name, root: loc.root ?? '', one_filesystem: loc.options?.one_filesystem ?? true, enabled: loc.enabled,
    index_every_minutes: loc.index_every_minutes ?? 0, sharing: loc.sharing ?? true,
  }
  error.value = ''
}

async function save() {
  if (!editing.value) return
  busy.value = true
  error.value = ''
  try {
    if (isNew.value) {
      const created = await api.post<Location>('/locations', form.value)
      await api.post(`/locations/${created.id}/index`)
      notify(t('locations.created'), 'success')
    } else {
      await api.patch(`/locations/${editing.value.id}`, {
        name: form.value.name, enabled: form.value.enabled, one_filesystem: form.value.one_filesystem,
        index_every_minutes: form.value.index_every_minutes, sharing: form.value.sharing,
      })
      notify(t('users.saved'), 'success')
    }
    editing.value = null
    await refreshLocations()
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}

function scheduleText(minutes: number): string {
  const key = `locations.every.${minutes}`
  return hasKey(key) ? t(key) : t('locations.everyMinutes', { n: minutes })
}

async function index(loc: Location) {
  try {
    const result = await api.post<{ job: Job; existing?: boolean }>(`/locations/${loc.id}/index`)
    notify(t(result.existing ? 'locations.indexRunning' : 'locations.indexStarted'))
    await refreshLocations()
  } catch (e) {
    notifyError(e)
  }
}

async function remove() {
  if (!deleting.value) return
  await api.del(`/locations/${deleting.value.id}`)
  notify(t('locations.deleted'), 'success')
  await refreshLocations()
}

// Keep the "indexing" state current.
function poll() {
  timer = window.setTimeout(async () => {
    if (session.locations.some((l) => l.index_job_id)) await refreshLocations().catch(() => undefined)
    poll()
  }, 3000)
}

onMounted(() => {
  void refreshLocations()
  poll()
})
onBeforeUnmount(() => window.clearTimeout(timer))
</script>

<template>
  <header class="topbar">
    <h1 class="grow">{{ t('locations.title') }}</h1>
    <button class="btn btn-primary" @click="startNew"><Icon name="plus" :size="17" />{{ t('locations.new') }}</button>
  </header>
  <section class="content">
    <div v-if="!session.locations.length" class="card empty">
      <Icon name="database" :size="40" />
      <div class="title">{{ t('home.empty') }}</div>
      <p>{{ t('home.emptyAdmin') }}</p>
    </div>
    <div v-else class="table-wrap">
      <table class="table">
        <thead>
          <tr>
            <th>{{ t('locations.name') }}</th>
            <th class="hide-narrow">{{ t('locations.root') }}</th>
            <th class="num">{{ t('common.size') }}</th>
            <th class="hide-narrow">{{ t('locations.lastIndexed') }}</th>
            <th>{{ t('common.status') }}</th>
            <th />
          </tr>
        </thead>
        <tbody>
          <tr v-for="loc in session.locations" :key="loc.id">
            <td>
              <router-link class="name-cell" :to="{ name: 'files', params: { id: loc.id, path: [] } }">
                <Icon name="database" class="icon-folder" /><span class="name">{{ loc.name }}</span>
              </router-link>
            </td>
            <td class="hide-narrow"><code>{{ loc.root }}</code></td>
            <td class="num">
              {{ formatSize(loc.size) }}
              <div v-if="loc.files !== null" class="faint" style="font-size: 12px">
                {{ t('files.contents', { files: formatCount(loc.files), dirs: formatCount(loc.dirs) }) }}
              </div>
            </td>
            <td class="hide-narrow muted nowrap">
              {{ loc.last_indexed_at ? formatDate(loc.last_indexed_at) : t('home.notIndexed') }}
              <div v-if="loc.index_every_minutes" class="faint" style="font-size: 12px"><Icon name="refresh" :size="11" /> {{ scheduleText(loc.index_every_minutes) }}</div>
            </td>
            <td>
              <span v-if="loc.index_job_id" class="badge running">{{ t('jobs.state.running') }}</span>
              <span v-else-if="loc.enabled" class="badge ok">{{ t('common.enabled') }}</span>
              <span v-else class="badge">{{ t('common.disabled') }}</span>
            </td>
            <td class="nowrap" style="text-align: right">
              <button class="btn btn-sm" :disabled="!!loc.index_job_id || !loc.enabled" @click="index(loc)">
                <Icon name="refresh" :size="15" />{{ t('locations.index') }}
              </button>
              <button class="btn btn-sm btn-ghost icon-btn" :title="t('common.edit')" @click="startEdit(loc)"><Icon name="edit" :size="15" /></button>
              <button class="btn btn-sm btn-ghost icon-btn" :title="t('common.delete')" @click="deleting = loc"><Icon name="trash" :size="15" /></button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>

  <Modal v-if="editing" :title="isNew ? t('locations.new') : t('locations.edit')" @close="editing = null">
    <form id="loc-form" class="stack" @submit.prevent="save">
      <div class="field">
        <label for="l-name">{{ t('locations.name') }}</label>
        <input id="l-name" v-model="form.name" class="input" maxlength="128" required />
      </div>
      <div class="field">
        <label for="l-root">{{ t('locations.root') }}</label>
        <input id="l-root" v-model="form.root" class="input mono" :disabled="!isNew" placeholder="/srv/files" required />
        <span v-if="isNew" class="hint">{{ t('locations.rootHint') }}</span>
      </div>
      <div class="field">
        <label for="l-schedule">{{ t('locations.schedule') }}</label>
        <select id="l-schedule" v-model.number="form.index_every_minutes" class="select">
          <option v-for="minutes in SCHEDULES" :key="minutes" :value="minutes">{{ scheduleText(minutes) }}</option>
          <option v-if="!SCHEDULES.includes(form.index_every_minutes)" :value="form.index_every_minutes">{{ scheduleText(form.index_every_minutes) }}</option>
        </select>
        <span class="hint">{{ t('locations.scheduleHint') }}</span>
      </div>
      <label class="check"><input v-model="form.one_filesystem" type="checkbox" />{{ t('locations.oneFilesystem') }}</label>
      <label class="check"><input v-model="form.sharing" type="checkbox" />{{ t('locations.sharing') }}</label>
      <span class="hint" style="margin-top: -6px">{{ t('locations.sharingHint') }}</span>
      <label v-if="!isNew" class="check"><input v-model="form.enabled" type="checkbox" />{{ t('locations.enabled') }}</label>
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="editing = null">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="loc-form" :disabled="busy">{{ isNew ? t('common.create') : t('common.save') }}</button>
    </template>
  </Modal>
  <ConfirmDialog
    v-if="deleting"
    :title="t('common.delete')"
    :message="t('locations.confirmDelete', { name: deleting.name })"
    :confirm-text="t('common.delete')"
    danger
    :action="remove"
    @close="deleting = null"
  />
</template>
