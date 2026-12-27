<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api, ApiError } from '../api'
import Icon from '../components/Icon.vue'
import Modal from '../components/Modal.vue'
import { formatCount, formatDate, formatDuration, formatSize } from '../format'
import { errorText, hasKey, t } from '../i18n'
import { FINISHED, jobError, jobPace, jobProgress, movedFiles, noteProgress, structureProgress } from '../jobs'
import { can, locationById, refreshLocations, session } from '../session'
import { notifyError } from '../toast'
import type { AppendResult, CleanResult, CompareResult, ConvertResult, ExtractResult, Job, JobEvent, JoinResult, JobState, MergeResult, EditResult, PackResult, Page, SplitResult, StatsResult, TransferResult } from '../types'

const STATES: JobState[] = ['queued', 'running', 'succeeded', 'failed', 'cancelled']
const jobs = ref<Job[]>([])
const nextBefore = ref<number | null>(null)
const state = ref<JobState | ''>('')
const loading = ref(false)
const open = ref<Job | null>(null)
const events = ref<JobEvent[]>([])
let timer = 0

const anyActive = computed(() => jobs.value.some((j) => !FINISHED.has(j.state)))

async function load(more = false) {
  loading.value = true
  try {
    const page = await api.get<Page<Job>>('/jobs', {
      state: state.value, limit: 50, before_id: more ? nextBefore.value : undefined,
    })
    page.items.forEach(noteProgress)
    jobs.value = more ? [...jobs.value, ...page.items] : page.items
    nextBefore.value = page.next_before_id ?? null
  } catch (e) {
    notifyError(e)
  } finally {
    loading.value = false
  }
}

// While something is queued or running, refresh the first page every two seconds.
function schedule() {
  window.clearTimeout(timer)
  timer = window.setTimeout(async () => {
    if (anyActive.value) {
      const wasActive = jobs.value.filter((j) => !FINISHED.has(j.state)).map((j) => j.id)
      await load()
      if (jobs.value.some((j) => wasActive.includes(j.id) && FINISHED.has(j.state))) void refreshLocations()
      if (open.value) await showEvents(jobs.value.find((j) => j.id === open.value?.id) ?? open.value)
    }
    schedule()
  }, 2000)
}

watch(state, () => load())

async function cancel(job: Job) {
  try {
    replace(await api.post<Job>(`/jobs/${job.id}/cancel`))
  } catch (e) {
    notifyError(e)
  }
}

// A job that was given a password (an archive's) has it no more: it is removed when the
// job ends. The server says which one a retry needs, and it is asked for here.
const asking = ref<{ job: Job; password: boolean; newPassword: boolean } | null>(null)
const retryPassword = ref('')
const retryNewPassword = ref('')
const retryError = ref('')
const retrying = ref(false)

async function retry(job: Job) {
  try {
    await api.post<Job>(`/jobs/${job.id}/retry`)
    await load()
  } catch (e) {
    if (e instanceof ApiError && e.code === 'password_required') {
      const wanted = (e.details ?? {}) as { password?: boolean; new_password?: boolean }
      retryPassword.value = retryNewPassword.value = retryError.value = ''
      asking.value = { job, password: !!wanted.password, newPassword: !!wanted.new_password }
    } else {
      notifyError(e)
    }
  }
}

async function retryWithPasswords() {
  const wanted = asking.value
  if (!wanted) return
  retrying.value = true
  retryError.value = ''
  try {
    await api.post<Job>(`/jobs/${wanted.job.id}/retry`, {
      password: wanted.password ? retryPassword.value : undefined,
      new_password: wanted.newPassword ? retryNewPassword.value : undefined,
    })
    asking.value = null
    await load()
  } catch (e) {
    retryError.value = errorText(e)
  } finally {
    retrying.value = false
  }
}

function replace(job: Job) {
  jobs.value = jobs.value.map((j) => (j.id === job.id ? job : j))
}

async function showEvents(job: Job) {
  open.value = job
  try {
    events.value = (await api.get<{ items: JobEvent[] }>(`/jobs/${job.id}/events`, { limit: 500 })).items
  } catch (e) {
    notifyError(e)
  }
}

function kindName(job: Job): string {
  const key = job.kind === 'transfer' && job.params.op ? `jobs.op.${job.params.op}` : `jobs.kind.${job.kind}`
  return hasKey(key) ? t(key) : job.kind
}

const locName = (id: number | null | undefined) => (id ? locationById(id)?.name ?? `#${id}` : '')

function target(job: Job): string {
  if (job.kind === 'dedupe') {
    return t('jobs.dedupeTarget', { n: job.params.others?.length ?? 0, keep: `${locName(job.location_id)} / ${job.params.keep}` })
  }
  if (job.kind === 'extract') {
    const loc = locName(job.location_id)
    return `${loc} / ${job.params.path} → ${job.params.dest || '/'}`
  }
  if (job.kind === 'archive_clean' || job.kind === 'archive_edit' || job.kind === 'archive_convert') return `${locName(job.location_id)} / ${job.params.path}`
  if (job.kind === 'text_merge' && job.params.each) {
    return t(job.params.each_mode === 'replace' ? 'jobs.eachReplaceTarget' : 'jobs.eachTarget', { n: job.params.paths?.length ?? 0, where: locName(job.location_id) })
  }
  if (job.kind === 'text_merge') {
    return t('jobs.mergeTarget', { n: job.params.paths?.length ?? 0, to: `${locName(job.location_id)} / ${job.params.dest ? `${job.params.dest}/` : ''}${job.params.name}` })
  }
  if (job.kind === 'text_split') return `${locName(job.location_id)} / ${job.params.path}`
  if (job.kind === 'archive_create') {
    return t('jobs.packTarget', { n: job.params.paths?.length ?? 0, to: `${locName(job.location_id)} / ${job.params.dest ? `${job.params.dest}/` : ''}${job.params.name}` })
  }
  if (job.kind === 'text_compare') {
    return t('jobs.compareTarget', { a: job.params.a?.length ?? 0, b: job.params.b?.length ?? 0, to: `${locName(job.location_id)} / ${job.params.dest ? `${job.params.dest}/` : ''}${job.params.name}` })
  }
  if (job.kind === 'text_join') {
    return t('jobs.compareTarget', { a: job.params.a?.length ?? 0, b: job.params.b?.length ?? 0, to: `${locName(job.location_id)} / ${job.params.dest ? `${job.params.dest}/` : ''}${job.params.name}` })
  }
  if (job.kind === 'text_append') return t('jobs.appendTarget', { n: job.params.paths?.length ?? 0, to: `${locName(job.location_id)} / ${job.params.target}` })
  if (job.kind === 'text_stats') return t('jobs.statsTarget', { n: job.params.paths?.length ?? 0, loc: locName(job.location_id) })
  if (job.kind === 'transfer') {
    const to = `${locName(job.params.target_location_id)} / ${job.params.target ?? ''}`
    return t('jobs.transferTarget', { n: job.params.paths?.length ?? 0, from: locName(job.params.source_location_id), to })
  }
  const loc = locName(job.location_id)
  const how = [job.params.scheduled ? t('jobs.scheduled') : '', job.params.quick ? t('jobs.quick') : ''].filter(Boolean).join(', ')
  const target = job.params.path ? `${loc} / ${job.params.path}` : `${loc} (${t('jobs.wholeLocation')})`
  return how ? `${target} · ${how}` : target
}

function duration(job: Job): string {
  if (!job.started_at) return '—'
  const end = job.finished_at ? new Date(job.finished_at) : new Date()
  return formatDuration((end.getTime() - new Date(job.started_at).getTime()) / 1000)
}

/** "3 files skipped (2 not text, 1 no structure found)" */
function skippedText(m: MergeResult): string {
  if (!m.skipped_count) return ''
  const why = Object.entries(m.skipped_why ?? {}).map(([code, n]) => {
    const key = `jobs.skipped.${code}`
    return `${hasKey(key) ? t(key) : t('jobs.skipped.other')} ${formatCount(n)}`
  })
  const text = t('jobs.skippedFiles', { n: m.skipped_count, count: formatCount(m.skipped_count) })
  return why.length ? t('jobs.skippedWhy', { text, why: why.join(t('byLength.comma')) }) : text
}

function summary(job: Job): string {
  if (job.kind === 'transfer') {
    const tr = job.result as TransferResult | null
    if (!tr || !FINISHED.has(job.state)) return ''
    const count = (state: string) => tr.items.filter((i) => i.state === state).length
    return t('jobs.transferSummary', {
      done: count('done'), skipped: count('skipped'), failed: count('failed'), size: formatSize(tr.bytes ?? 0),
    })
  }
  if (job.kind === 'extract') {
    const x = job.result as ExtractResult | null
    if (!x || job.state !== 'succeeded') return ''
    const text = t('jobs.extractSummary', { files: formatCount(x.files ?? 0), size: formatSize(x.bytes ?? 0), skipped: x.skipped_count ?? 0 })
    return x.junk_skipped ? `${text} · ${t('jobs.junkSkipped', { n: formatCount(x.junk_skipped) })}` : text
  }
  if (job.kind === 'archive_clean') {
    const c = job.result as CleanResult | null
    if (!c || job.state !== 'succeeded') return ''
    return t('jobs.cleanSummary', { n: formatCount(c.removed ?? 0), old: formatSize(c.old_size ?? 0), new: formatSize(c.new_size ?? 0) })
  }
  if (job.kind === 'text_merge') {
    const m = job.result as MergeResult | null
    if (!m || job.state !== 'succeeded') return ''
    const text = t('jobs.mergeSummary', { files: formatCount(m.files ?? 0), lines: formatCount(m.lines_out ?? 0), duplicates: formatCount(m.duplicates ?? 0) })
    const rest = m.rest_path ? t('merge.lengthRestDone', { path: m.rest_path, n: formatCount(m.rest_lines ?? 0) }) : ''
    return [text, rest, skippedText(m)].filter(Boolean).join(' · ')
  }
  if (job.kind === 'archive_edit') {
    const r = job.result as EditResult | null
    if (!r || job.state !== 'succeeded') return ''
    return t('jobs.editSummary', { renamed: formatCount(r.renamed ?? 0), added: formatCount(r.added ?? 0), size: formatSize(r.new_size ?? 0) })
  }
  if (job.kind === 'archive_convert') {
    const r = job.result as ConvertResult | null
    if (!r || job.state !== 'succeeded') return ''
    return t('jobs.convertSummary', { n: formatCount(r.files ?? 0), old: formatSize(r.old_size ?? 0), new: formatSize(r.new_size ?? 0) })
  }
  if (job.kind === 'archive_create') {
    const r = job.result as PackResult | null
    if (!r || job.state !== 'succeeded') return ''
    return t('jobs.packSummary', { n: formatCount(r.files ?? 0), from: formatSize(r.bytes_in ?? 0), size: formatSize(r.size ?? 0) })
  }
  if (job.kind === 'text_split') {
    const r = job.result as SplitResult | null
    if (!r || job.state !== 'succeeded') return ''
    return t('jobs.splitSummary', { n: formatCount(r.files ?? 0), lines: formatCount(r.lines ?? 0), path: r.path ?? '' })
  }
  if (job.kind === 'text_compare') {
    const r = job.result as CompareResult | null
    if (!r || job.state !== 'succeeded') return ''
    return t('jobs.compareSummary', { a: formatCount(r.lines_a ?? 0), b: formatCount(r.lines_b ?? 0), out: formatCount(r.lines_out ?? 0) })
  }
  if (job.kind === 'text_join') {
    const r = job.result as JoinResult | null
    if (!r || job.state !== 'succeeded') return ''
    return t('jobs.joinSummary', { a: formatCount(r.lines_a ?? 0), matched: formatCount(r.matched ?? 0), out: formatCount(r.lines_out ?? 0) })
  }
  if (job.kind === 'text_append') {
    const r = job.result as AppendResult | null
    if (!r || job.state !== 'succeeded') return ''
    return t('jobs.appendSummary', { n: formatCount(r.lines_in ?? 0), added: formatCount(r.added ?? 0) })
  }
  if (job.kind === 'text_stats') {
    const r = job.result as StatsResult | null
    if (!r || job.state !== 'succeeded') return ''
    const top = r.top?.[0] ? ` · ${t('jobs.statsTop', { line: r.top[0][0].slice(0, 40), n: formatCount(r.top[0][1]) })}` : ''
    return t('jobs.statsSummary', { lines: formatCount(r.lines ?? 0), distinct: formatCount(r.distinct ?? 0), repeated: formatCount(r.repeated ?? 0) }) + top
  }
  if (job.kind === 'duplicates' || job.kind === 'dedupe') {
    const d = job.result as { groups?: number; wasted_bytes?: number; done?: string[]; skipped?: unknown[]; freed_bytes?: number } | null
    if (!d || job.state !== 'succeeded') return ''
    if (job.kind === 'duplicates') return t('jobs.duplicatesSummary', { n: d.groups ?? 0, size: formatSize(d.wasted_bytes ?? 0) })
    return t('jobs.dedupeSummary', { done: d.done?.length ?? 0, skipped: d.skipped?.length ?? 0, size: formatSize(d.freed_bytes ?? 0) })
  }
  const r = job.result as Record<string, number> | null
  if (!r || job.kind !== 'index') return ''
  const reused = r.reused_dirs ? t('jobs.reusedDirs', { n: formatCount(r.reused_dirs) }) : ''
  return t('jobs.summary', {
    files: formatCount(r.files), dirs: formatCount(r.dirs), inserted: formatCount(r.inserted),
    updated: formatCount(r.updated), deleted: formatCount(r.deleted),
  }) + reused
}

const canControl = (job: Job) =>
  session.user?.is_admin || job.created_by === session.user?.id || can(job.location_id ? locationById(job.location_id) : undefined, 'manage')

onMounted(async () => {
  await load()
  schedule()
})
onBeforeUnmount(() => window.clearTimeout(timer))
</script>

<template>
  <header class="topbar">
    <h1 class="grow">{{ t('jobs.title') }}</h1>
    <select v-model="state" class="select" style="width: auto">
      <option value="">{{ t('jobs.allStates') }}</option>
      <option v-for="s in STATES" :key="s" :value="s">{{ t(`jobs.state.${s}`) }}</option>
    </select>
    <button class="btn icon-btn" :title="t('common.refresh')" @click="load()"><Icon name="refresh" :size="17" /></button>
  </header>
  <section class="content">
    <div v-if="!loading && !jobs.length" class="card empty">
      <Icon name="activity" :size="40" />
      <div class="title">{{ t('jobs.empty') }}</div>
    </div>
    <div v-else-if="jobs.length" class="table-wrap">
      <table class="table">
        <thead>
          <tr>
            <th>#</th>
            <th>{{ t('jobs.target') }}</th>
            <th>{{ t('common.status') }}</th>
            <th class="hide-narrow">{{ t('jobs.started') }}</th>
            <th class="num hide-narrow">{{ t('jobs.duration') }}</th>
            <th />
          </tr>
        </thead>
        <tbody>
          <tr v-for="job in jobs" :key="job.id">
            <td class="muted">{{ job.id }}</td>
            <td>
              <div>{{ kindName(job) }} · {{ target(job) }}</div>
              <div v-if="job.state === 'running'" class="stack" style="gap: 4px; margin-top: 4px">
                <div class="progress" :class="{ indeterminate: jobProgress(job) === null }">
                  <div :style="{ width: `${jobProgress(job) ?? 0}%` }" />
                </div>
                <span class="faint" style="font-size: 12px">{{ structureProgress(job) || [job.progress.message, jobPace(job)].filter(Boolean).join(' · ') }}</span>
              </div>
              <div v-else-if="job.state === 'failed'" class="error-text">{{ jobError(job) }}</div>
              <div v-else-if="summary(job)" class="faint" style="font-size: 12px">{{ summary(job) }}</div>
              <router-link v-if="job.location_id && movedFiles(job)" style="font-size: 12px; overflow-wrap: anywhere"
                :to="{ name: 'files', params: { id: job.location_id, path: movedFiles(job)!.path.split('/') } }">
                {{ movedFiles(job)!.text }}
              </router-link>
            </td>
            <td>
              <span class="badge" :class="job.state">{{ t(`jobs.state.${job.state}`) }}</span>
              <div v-if="job.cancel_requested && !FINISHED.has(job.state)" class="faint" style="font-size: 12px">{{ t('jobs.cancelling') }}</div>
            </td>
            <td class="hide-narrow muted nowrap">{{ formatDate(job.started_at ?? job.created_at) }}</td>
            <td class="num hide-narrow muted">{{ duration(job) }}</td>
            <td class="nowrap" style="text-align: right">
              <button class="btn btn-sm btn-ghost" @click="showEvents(job)">{{ t('jobs.events') }}</button>
              <template v-if="canControl(job)">
                <button v-if="!FINISHED.has(job.state) && !job.cancel_requested" class="btn btn-sm" @click="cancel(job)">
                  <Icon name="stop" :size="14" />{{ t('jobs.cancel') }}
                </button>
                <button v-if="job.state === 'failed' || job.state === 'cancelled'" class="btn btn-sm" @click="retry(job)">
                  <Icon name="refresh" :size="14" />{{ t('jobs.retry') }}
                </button>
              </template>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="nextBefore" style="text-align: center; margin-top: 12px">
      <button class="btn" :disabled="loading" @click="load(true)">{{ t('common.loadMore') }}</button>
    </div>
  </section>
  <Modal v-if="open" :title="`#${open.id} · ${kindName(open)}`" wide @close="open = null">
    <dl class="kv">
      <dt>{{ t('jobs.target') }}</dt>
      <dd>{{ target(open) }}</dd>
      <dt>{{ t('common.status') }}</dt>
      <dd>{{ t(`jobs.state.${open.state}`) }} · {{ t('jobs.attempts', { n: open.attempts, max: open.max_attempts }) }}</dd>
      <template v-if="summary(open)">
        <dt>{{ t('jobs.result') }}</dt>
        <dd>{{ summary(open) }}</dd>
      </template>
    </dl>
    <div class="table-wrap" style="max-height: 320px; overflow: auto">
      <table class="table">
        <tbody>
          <tr v-for="event in events" :key="event.id">
            <td class="muted nowrap" style="font-size: 12px">{{ formatDate(event.created_at) }}</td>
            <td><span class="badge" :class="event.level === 'error' ? 'bad' : ''">{{ event.level }}</span></td>
            <td class="mono">{{ event.message }}</td>
          </tr>
          <tr v-if="!events.length"><td class="faint">{{ t('common.none') }}</td></tr>
        </tbody>
      </table>
    </div>
  </Modal>
  <Modal v-if="asking" :title="t('jobs.retryPasswordTitle', { id: asking.job.id })" @close="asking = null">
    <form id="retry-form" @submit.prevent="retryWithPasswords">
      <p class="muted" style="margin-top: 0">{{ t('jobs.retryPasswordHint') }}</p>
      <div v-if="asking.password" class="field">
        <label for="retry-password">{{ asking.job.kind === 'archive_create' ? t('convert.newPassword') : t('archive.password') }}</label>
        <input id="retry-password" v-model="retryPassword" class="input" type="password" autocomplete="off" required />
      </div>
      <div v-if="asking.newPassword" class="field">
        <label for="retry-new-password">{{ t('convert.newPassword') }}</label>
        <input id="retry-new-password" v-model="retryNewPassword" class="input" type="password" autocomplete="new-password" required />
      </div>
      <div v-if="retryError" class="error-text" role="alert">{{ retryError }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="asking = null">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="retry-form" :disabled="retrying">{{ t('jobs.retry') }}</button>
    </template>
  </Modal>
</template>
