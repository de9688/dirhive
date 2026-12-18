<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, ApiError } from '../api'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import Icon from '../components/Icon.vue'
import { formatCount, formatDate, formatSize, parentPath } from '../format'
import { errorText, hasKey, t } from '../i18n'
import { cancelJob, followJob, jobError } from '../jobs'
import { can, locationById, refreshLocations, session } from '../session'
import { notify, notifyError } from '../toast'
import type { DuplicateGroup, DuplicateList, Job } from '../types'

const PAGE = 50
const route = useRoute()
const router = useRouter()
const locationId = computed(() => Number(route.params.id))
const location = computed(() => locationById(locationId.value))
const canWrite = computed(() => can(location.value, 'write'))
const data = ref<DuplicateList | null>(null)
const groups = ref<DuplicateGroup[]>([])
const loading = ref(true)
const minSize = ref(1)
const running = ref<Job | null>(null)
const keep = reactive<Record<string, string>>({})
const asking = ref<{ group: DuplicateGroup; action: 'trash' | 'link' } | null>(null)
let stopFollowing: (() => void) | null = null

const SIZES = [1, 1024 * 1024, 10 * 1024 * 1024, 100 * 1024 * 1024]

/** The copy to keep unless another is chosen: the oldest, then the shortest path ("x (2)", "copy of x" are longer). */
function oldest(group: DuplicateGroup): string {
  return [...group.items].sort((a, b) => a.mtime_ns - b.mtime_ns || a.path.length - b.path.length || a.path.localeCompare(b.path))[0].path
}

function others(group: DuplicateGroup): string[] {
  const kept = group.items.find((i) => i.path === keep[group.hash])
  return group.items.filter((i) => i.copy !== kept?.copy).map((i) => i.path)
}

async function load(more = false) {
  loading.value = true
  try {
    const result = await api.get<DuplicateList>(`/locations/${locationId.value}/duplicates`, {
      limit: PAGE, offset: more ? groups.value.length : 0,
    })
    data.value = result
    groups.value = more ? [...groups.value, ...result.items] : result.items
    for (const g of result.items) if (!keep[g.hash]) keep[g.hash] = oldest(g)
    if (result.scan && running.value?.id !== result.scan.id) follow(result.scan)
  } catch (e) {
    notifyError(e)
  } finally {
    loading.value = false
  }
}

function follow(job: Job) {
  stopFollowing?.()
  running.value = job
  stopFollowing = followJob(job.id, (update) => {
    running.value = update
    if (!['succeeded', 'failed', 'cancelled'].includes(update.state)) return
    stopFollowing?.()
    stopFollowing = null
    running.value = null
    finished(update)
    void load()
  }, 1000)
}

function finished(job: Job) {
  if (job.state === 'failed') {
    notify(`${t('jobs.state.failed')}: ${jobError(job)}`, 'error', 9000)
    return
  }
  if (job.state !== 'succeeded' || job.kind !== 'dedupe') return
  const r = job.result as { action: string; done: string[]; skipped: [string, string][]; freed_bytes: number }
  if (r.done.length) {
    notify(t(r.action === 'link' ? 'dup.linked' : 'dup.trashed', { n: r.done.length, size: formatSize(r.freed_bytes) }), 'success')
  }
  if (r.skipped.length) {
    const [path, why] = r.skipped[0]
    notify(t('dup.leftAlone', { n: r.skipped.length, first: `${path}: ${reason(why)}` }), 'info', 9000)
  }
  void refreshLocations()
}

function reason(code: string): string {
  const key = `dup.reason.${code}`
  return hasKey(key) ? t(key) : errorText(new ApiError(0, code, code))
}

async function scan() {
  try {
    follow(await api.post<Job>(`/locations/${locationId.value}/duplicates/scan`, { min_size: minSize.value }))
  } catch (e) {
    notifyError(e)
  }
}

async function resolve() {
  const ask = asking.value
  if (!ask) return
  const job = await api.post<Job>(`/locations/${locationId.value}/duplicates/resolve`, {
    keep: keep[ask.group.hash], others: others(ask.group), action: ask.action,
  })
  follow(job)
}

function openFolder(path: string) {
  const parent = parentPath(path)
  router.push({ name: 'files', params: { id: locationId.value, path: parent ? parent.split('/') : [] } })
}

const progress = computed(() => {
  const job = running.value
  if (!job) return ''
  const done = job.progress.done ?? 0
  const total = job.progress.total ?? 0
  if (job.kind === 'dedupe') return t('dup.removing', { done, total })
  return total ? t('dup.scanning', { done: formatCount(done), total: formatCount(total) }) : t('dup.starting')
})

onMounted(() => load())
watch(locationId, () => {
  stopFollowing?.()
  running.value = null
  groups.value = []
  void load()
})
onBeforeUnmount(() => stopFollowing?.())
</script>

<template>
  <header class="topbar">
    <h1 class="grow">{{ t('dup.title') }}</h1>
    <select
      v-if="session.locations.length > 1"
      class="select"
      style="width: auto"
      :value="locationId"
      :aria-label="t('trash.location')"
      @change="router.push({ name: 'duplicates', params: { id: ($event.target as HTMLSelectElement).value } })"
    >
      <option v-for="loc in session.locations" :key="loc.id" :value="loc.id">{{ loc.name }}</option>
    </select>
    <template v-if="canWrite">
      <select v-model.number="minSize" class="select hide-narrow" style="width: auto" :aria-label="t('dup.minSize')">
        <option v-for="size in SIZES" :key="size" :value="size">{{ size === 1 ? t('dup.anySize') : t('dup.atLeast', { size: formatSize(size) }) }}</option>
      </select>
      <button class="btn btn-primary" :disabled="!!running" @click="scan"><Icon name="search" :size="16" />{{ t('dup.scan') }}</button>
    </template>
  </header>
  <section class="content">
    <div v-if="running" class="card dup-status">
      <div class="grow">
        <div>{{ progress }}</div>
        <div class="progress"><div :style="{ width: `${running.progress.total ? Math.min(100, (100 * (running.progress.done ?? 0)) / running.progress.total) : 0}%` }" /></div>
        <div class="faint ellipsis" style="font-size: 12px">{{ running.progress.message }}</div>
      </div>
      <button class="btn btn-sm" @click="cancelJob(running.id)">{{ t('common.cancel') }}</button>
    </div>

    <template v-if="data">
      <p class="hint-text" style="margin: 0 0 12px">
        <template v-if="data.last_scan?.finished_at">{{ t('dup.lastScan', { when: formatDate(data.last_scan.finished_at) }) }}</template>
        <template v-else-if="!running">{{ t('dup.neverScanned') }}</template>
        {{ t('dup.explain') }}
      </p>
      <div v-if="data.groups" class="dup-summary">
        <strong>{{ t('dup.summary', { n: data.groups, groups: formatCount(data.groups), files: formatCount(data.files) }) }}</strong>
        <span class="muted">{{ t('dup.wasted', { size: formatSize(data.wasted_bytes) }) }}</span>
      </div>
      <div v-else-if="data.last_scan && !running" class="card empty">
        <Icon name="copy" :size="40" />
        <div class="title">{{ t('dup.none') }}</div>
      </div>
    </template>

    <div v-for="group in groups" :key="group.hash" class="card dup-group">
      <div class="dup-head">
        <span class="badge">{{ formatSize(group.size) }}</span>
        <span>{{ t('dup.copies', { n: group.copies }) }}</span>
        <span class="muted">· {{ t('dup.wasted', { size: formatSize(group.wasted) }) }}</span>
      </div>
      <div v-for="item in group.items" :key="item.path" class="dup-item">
        <label class="dup-pick grow">
          <input v-model="keep[group.hash]" type="radio" :name="group.hash" :value="item.path" :disabled="!canWrite" />
          <a href="#" class="ellipsis" :title="t('dup.openFolder')" @click.prevent="openFolder(item.path)">{{ item.path }}</a>
          <span v-if="keep[group.hash] === item.path" class="badge ok">{{ t('dup.keep') }}</span>
          <span v-else-if="item.linked" class="badge" :title="t('dup.linkedHint')">{{ t('dup.hardLink') }}</span>
        </label>
        <span class="muted nowrap hide-narrow">{{ formatDate(new Date(item.mtime_ns / 1e6).toISOString()) }}</span>
      </div>
      <div v-if="canWrite" class="dup-actions">
        <button class="btn btn-sm" :disabled="!!running || !others(group).length" @click="asking = { group, action: 'trash' }">
          <Icon name="trash" :size="15" />{{ t('dup.trashOthers') }}
        </button>
        <button class="btn btn-sm" :disabled="!!running || !others(group).length" @click="asking = { group, action: 'link' }">
          <Icon name="link" :size="15" />{{ t('dup.linkOthers') }}
        </button>
      </div>
    </div>
    <div v-if="data && groups.length < data.groups" style="text-align: center; margin-top: 12px">
      <button class="btn" :disabled="loading" @click="load(true)">{{ t('dup.more') }}</button>
    </div>
  </section>
  <ConfirmDialog
    v-if="asking"
    :title="asking.action === 'trash' ? t('dup.trashOthers') : t('dup.linkOthers')"
    :message="t(asking.action === 'trash' ? 'dup.confirmTrash' : 'dup.confirmLink', { n: others(asking.group).length, keep: keep[asking.group.hash] })"
    :confirm-text="asking.action === 'trash' ? t('dup.trashOthers') : t('dup.linkOthers')"
    :danger="asking.action === 'link'"
    :action="resolve"
    @close="asking = null"
  />
</template>
