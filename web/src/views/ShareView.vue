<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- What a share link opens, for anyone who has it: a file or folder to download, or a
     folder to upload files into. No account needed. -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, ApiError, shareSource, shareUploadChunk, shareZipUrl } from '../api'
import FileIcon from '../components/FileIcon.vue'
import Icon from '../components/Icon.vue'
import PreviewModal from '../components/PreviewModal.vue'
import { formatCount, formatDate, formatSize } from '../format'
import { errorText, locale, setLocale, t } from '../i18n'
import type { Entry, ShareInfo } from '../types'

const route = useRoute()
const router = useRouter()
const token = computed(() => String(route.params.token))
const path = computed(() => (typeof route.query.path === 'string' ? route.query.path : ''))

const info = ref<ShareInfo | null>(null)
const failure = ref<unknown>(null)
const password = ref('')
const unlockError = ref('')
const unlocking = ref(false)

const items = ref<Entry[]>([])
const cursor = ref<string | null>(null)
const loadingList = ref(false)
const listError = ref('')
const previewing = ref<number | null>(null)

const source = computed(() => shareSource(token.value, info.value?.thumbnails ?? [], info.value?.previews ?? false))
const files = computed(() => items.value.filter((e) => e.kind === 'file'))
const crumbs = computed(() => {
  const parts = path.value ? path.value.split('/') : []
  return parts.map((name, i) => ({ name, path: parts.slice(0, i + 1).join('/') }))
})
const failureCode = computed(() => (failure.value instanceof ApiError ? failure.value.code : ''))

async function loadInfo() {
  failure.value = null
  try {
    info.value = await api.get<ShareInfo>(`/s/${encodeURIComponent(token.value)}`)
    document.title = info.value.name ? `${info.value.name} · DirHive` : 'DirHive'
    if (!info.value.locked && info.value.kind === 'download' && info.value.is_dir) await loadFolder()
  } catch (e) {
    failure.value = e
  }
}

async function unlock() {
  unlocking.value = true
  unlockError.value = ''
  try {
    info.value = await api.post<ShareInfo>(`/s/${encodeURIComponent(token.value)}/unlock`, { password: password.value })
    password.value = ''
    if (info.value.kind === 'download' && info.value.is_dir) await loadFolder()
  } catch (e) {
    unlockError.value = errorText(e)
  } finally {
    unlocking.value = false
  }
}

async function loadFolder(more = false) {
  loadingList.value = true
  listError.value = ''
  try {
    const page = await api.get<{ items: Entry[]; next_cursor: string | null }>(
      `/s/${encodeURIComponent(token.value)}/entries`, { path: path.value, cursor: more ? cursor.value : undefined, limit: 200 })
    items.value = more ? [...items.value, ...page.items] : page.items
    cursor.value = page.next_cursor
  } catch (e) {
    listError.value = errorText(e)
    if (!more) items.value = []
  } finally {
    loadingList.value = false
  }
}

watch(path, () => {
  if (info.value && !info.value.locked && info.value.is_dir) void loadFolder()
})

function goTo(target: string) {
  router.push({ query: target ? { path: target } : {} })
}

function open(entry: Entry) {
  if (entry.kind === 'dir') return goTo(entry.path)
  if (entry.kind !== 'file') return
  if (info.value?.previews && entry.preview) previewing.value = files.value.indexOf(entry)
  else window.location.href = source.value.download(entry.path)
}

// -- collecting files ------------------------------------------------------------------

type UploadState = 'waiting' | 'uploading' | 'done' | 'failed'
interface Upload { id: number; file: File; loaded: number; state: UploadState; error: string; retryable: boolean; savedAs: string }

const CHUNK = 8 * 1024 * 1024
const PARALLEL = 2
const RETRIES = 6
let nextId = 1
const queue = ref<Upload[]>([])
const dragging = ref(false)
const picker = ref<HTMLInputElement | null>(null)
const uploading = computed(() => queue.value.some((u) => u.state === 'waiting' || u.state === 'uploading'))
const doneCount = computed(() => queue.value.filter((u) => u.state === 'done').length)

function addFiles(list: FileList | File[] | null | undefined) {
  for (const file of Array.from(list ?? [])) {
    queue.value.push({ id: nextId++, file, loaded: 0, state: 'waiting', error: '', retryable: false, savedAs: '' })
  }
  pump()
}

function onPick(event: Event) {
  const input = event.target as HTMLInputElement
  addFiles(input.files)
  input.value = ''
}

function onDrop(event: DragEvent) {
  dragging.value = false
  // Only files: a dropped folder has no bytes of its own and fails to read.
  const dropped = Array.from(event.dataTransfer?.items ?? [])
    .filter((item) => item.kind === 'file' && !item.webkitGetAsEntry?.()?.isDirectory)
    .map((item) => item.getAsFile())
    .filter((f): f is File => !!f)
  addFiles(dropped)
}

function pump() {
  let running = queue.value.filter((u) => u.state === 'uploading').length
  for (const item of queue.value) {
    if (running >= PARALLEL) break
    if (item.state !== 'waiting') continue
    running++
    void run(item)
  }
}

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))
const base = () => `/s/${encodeURIComponent(token.value)}/uploads`

/** What a link that collects files can still take, where it has limits. */
const leftText = computed(() => {
  const parts: string[] = []
  const bytes = info.value?.upload_bytes_left
  const files = info.value?.uploads_left
  if (bytes !== null && bytes !== undefined) parts.push(t('visit.spaceLeft', { size: formatSize(bytes) }))
  if (files !== null && files !== undefined) parts.push(t('visit.filesLeft', { n: files }))
  return parts.join(' · ')
})

async function run(item: Upload) {
  item.state = 'uploading'
  item.error = ''
  try {
    const started = await api.post<{ id: string; complete: boolean; file?: { name: string } }>(base(), {
      name: item.file.name, size: item.file.size,
    })
    if (started.complete) {
      finish(item, started.file?.name ?? item.file.name)
      return
    }
    let offset = 0
    let failures = 0
    while (offset < item.file.size) {
      try {
        const sent = offset
        const result = await shareUploadChunk(token.value, started.id, offset, item.file.slice(offset, offset + CHUNK),
          (loaded) => (item.loaded = sent + loaded))
        offset = result.offset
        failures = 0
        if (result.complete) {
          finish(item, result.file?.name ?? item.file.name)
          return
        }
      } catch (e) {
        const retryable = e instanceof ApiError && (e.status === 0 || e.status >= 500 || e.code === 'offset_mismatch')
        if (!retryable || ++failures > RETRIES) throw e
        await wait(Math.min(30_000, 1000 * 2 ** failures))
        // Ask how much arrived, and go on from there.
        offset = (await api.get<{ offset: number }>(`${base()}/${started.id}`)).offset
      }
    }
  } catch (e) {
    item.state = 'failed'
    item.error = errorText(e)
    // Trying again helps after a network or server trouble, not when the link is full,
    // expired or the file too large.
    item.retryable = !(e instanceof ApiError) || e.status === 0 || e.status >= 500 || e.status === 429
  } finally {
    pump()
  }
}

function finish(item: Upload, savedAs: string) {
  item.loaded = item.file.size
  item.state = 'done'
  item.savedAs = savedAs
  void refreshLimits()
}

async function refreshLimits() {
  try {
    const fresh = await api.get<ShareInfo>(`/s/${encodeURIComponent(token.value)}`)
    if (!fresh.locked) info.value = fresh
  } catch {
    // keep what we have
  }
}

function retry(item: Upload) {
  item.state = 'waiting'
  item.loaded = 0
  pump()
}

function warnLeaving(event: BeforeUnloadEvent) {
  if (uploading.value) event.preventDefault()
}

onMounted(() => {
  window.addEventListener('beforeunload', warnLeaving)
  void loadInfo()
})
onBeforeUnmount(() => window.removeEventListener('beforeunload', warnLeaving))
</script>

<template>
  <div class="share-page">
    <header class="share-top">
      <span class="brand"><Icon name="hive" :size="22" /> DirHive</span>
      <span class="grow" />
      <button class="btn btn-ghost btn-sm" type="button" @click="setLocale(locale === 'zh' ? 'en' : 'zh')">
        <Icon name="globe" :size="15" /> {{ t('nav.language') }}
      </button>
    </header>

    <main class="share-main">
      <div v-if="failure" class="card empty">
        <Icon name="link" :size="40" />
        <div class="title">
          {{ failureCode === 'share_expired' ? t('visit.expired') : failureCode === 'share_used_up' ? t('visit.usedUp') : failureCode === 'share_not_found' ? t('visit.notFound') : errorText(failure) }}
        </div>
        <p>{{ t('visit.askOwner') }}</p>
      </div>

      <div v-else-if="!info" class="card empty"><div class="title">{{ t('common.loading') }}</div></div>

      <form v-else-if="info.locked" class="card share-lock stack" @submit.prevent="unlock">
        <Icon name="lock" :size="36" class="faint" />
        <h2 style="margin: 0">{{ t('visit.locked') }}</h2>
        <p class="muted" style="margin: 0">{{ t('visit.lockedHint') }}</p>
        <input v-model="password" class="input" type="password" autocomplete="off" :aria-label="t('share.password')" :placeholder="t('share.password')" autofocus required />
        <div v-if="unlockError" class="error-text" role="alert">{{ unlockError }}</div>
        <button class="btn btn-primary" type="submit" :disabled="unlocking || !password">{{ t('visit.open') }}</button>
      </form>

      <!-- A shared file -->
      <div v-else-if="info.kind === 'download' && !info.is_dir && info.entry" class="card share-file">
        <FileIcon :entry="info.entry" :source="source" :size="info.entry.thumb ? 120 : 64" />
        <h2 class="share-name">{{ info.name }}</h2>
        <p class="muted">{{ formatSize(info.entry.size) }} · {{ formatDate(info.entry.mtime) }}</p>
        <p class="faint share-by">
          {{ t('visit.sharedBy', { name: info.shared_by ?? '' }) }}
          <template v-if="info.expires_at"> · {{ t('visit.until', { when: formatDate(info.expires_at) }) }}</template>
          <template v-if="info.downloads_left !== null && info.downloads_left !== undefined"> · {{ t('visit.downloadsLeft', { n: info.downloads_left }) }}</template>
        </p>
        <div class="row" style="justify-content: center; flex-wrap: wrap">
          <button v-if="info.previews && info.entry.preview" class="btn" type="button" @click="previewing = 0">
            <Icon name="external" :size="16" />{{ t('visit.preview') }}
          </button>
          <a class="btn btn-primary" :href="source.download('')"><Icon name="download" :size="16" />{{ t('files.download') }}</a>
        </div>
      </div>

      <!-- A shared folder -->
      <template v-else-if="info.kind === 'download' && info.is_dir">
        <div class="share-head">
          <div class="grow" style="min-width: 0">
            <nav class="crumbs">
              <a href="#" :class="{ current: !path }" @click.prevent="goTo('')"><Icon name="folder" :size="16" /> {{ info.name }}</a>
              <template v-for="c in crumbs" :key="c.path">
                <Icon name="right" :size="14" class="faint" />
                <a href="#" :class="{ current: c.path === path }" @click.prevent="goTo(c.path)">{{ c.name }}</a>
              </template>
            </nav>
            <div class="faint share-by">
              {{ t('visit.sharedBy', { name: info.shared_by ?? '' }) }}
              <template v-if="info.entry"> · {{ formatSize(info.entry.size) }} · {{ t('files.contents', { files: formatCount(info.entry.files), dirs: formatCount(info.entry.dirs) }) }}</template>
              <template v-if="info.expires_at"> · {{ t('visit.until', { when: formatDate(info.expires_at) }) }}</template>
              <template v-if="info.downloads_left !== null && info.downloads_left !== undefined"> · {{ t('visit.downloadsLeft', { n: info.downloads_left }) }}</template>
            </div>
          </div>
          <a class="btn btn-primary" :href="shareZipUrl(token, path)"><Icon name="download" :size="16" />{{ t('visit.downloadAll') }}</a>
        </div>
        <div v-if="listError" class="card empty"><div class="title">{{ listError }}</div></div>
        <div v-else-if="!items.length && !loadingList" class="card empty">
          <Icon name="folder" :size="40" />
          <div class="title">{{ t('files.emptyFolder') }}</div>
        </div>
        <div v-else class="table-wrap">
          <table class="table share-table">
            <thead>
              <tr>
                <th>{{ t('common.name') }}</th>
                <th class="num">{{ t('common.size') }}</th>
                <th class="hide-narrow">{{ t('common.modified') }}</th>
                <th />
              </tr>
            </thead>
            <tbody>
              <tr v-for="entry in items" :key="entry.id" class="clickable" @click="open(entry)">
                <td class="result-cell">
                  <div class="name-cell">
                    <FileIcon :entry="entry" :source="source" :size="entry.thumb ? 32 : 18" :class="entry.kind === 'dir' ? 'icon-folder' : 'icon-file'" />
                    <span class="name">{{ entry.name }}</span>
                  </div>
                </td>
                <td class="num nowrap">{{ formatSize(entry.size) }}</td>
                <td class="hide-narrow muted nowrap">{{ formatDate(entry.mtime) }}</td>
                <td class="nowrap" style="text-align: right" @click.stop>
                  <a v-if="entry.kind === 'file'" class="btn btn-sm btn-ghost icon-btn" :href="source.download(entry.path)" :title="t('files.download')"><Icon name="download" :size="15" /></a>
                  <a v-else-if="entry.kind === 'dir'" class="btn btn-sm btn-ghost icon-btn" :href="shareZipUrl(token, entry.path)" :title="t('files.downloadZip')"><Icon name="download" :size="15" /></a>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-if="cursor" style="text-align: center; margin-top: 12px">
          <button class="btn" :disabled="loadingList" @click="loadFolder(true)">{{ t('common.loadMore') }}</button>
        </div>
      </template>

      <!-- Collecting files -->
      <div v-else-if="info.kind === 'upload'" class="card share-upload stack">
        <div>
          <h2 style="margin: 0 0 4px">{{ t('visit.uploadTitle', { name: info.name ?? '' }) }}</h2>
          <p class="muted" style="margin: 0">
            {{ t('visit.uploadHint', { name: info.shared_by ?? '' }) }}
            <template v-if="info.expires_at"> {{ t('visit.until', { when: formatDate(info.expires_at) }) }}</template>
          </p>
          <p v-if="leftText" class="faint" style="margin: 4px 0 0">{{ leftText }}</p>
        </div>
        <div
          class="drop-zone"
          :class="{ over: dragging }"
          role="button"
          tabindex="0"
          @click="picker?.click()"
          @keydown.enter.prevent="picker?.click()"
          @dragover.prevent="dragging = true"
          @dragleave="dragging = false"
          @drop.prevent="onDrop"
        >
          <Icon name="upload" :size="32" />
          <strong>{{ t('visit.dropFiles') }}</strong>
          <span class="faint">{{ t('visit.orPick') }}</span>
          <input ref="picker" type="file" multiple hidden @change="onPick" />
        </div>
        <div v-if="queue.length" class="stack" style="gap: 6px">
          <div class="row">
            <strong class="grow">{{ t('visit.uploaded', { done: doneCount, total: queue.length }) }}</strong>
          </div>
          <div v-for="item in queue" :key="item.id" class="upload-row">
            <Icon :name="item.state === 'done' ? 'check' : item.state === 'failed' ? 'x' : 'file'" :size="16"
                  :class="item.state === 'done' ? 'ok-text' : item.state === 'failed' ? 'error-text' : 'faint'" />
            <div class="grow" style="min-width: 0">
              <div class="row" style="gap: 8px">
                <span class="ellipsis grow">{{ item.file.name }}</span>
                <span class="faint nowrap" style="font-size: 12px">{{ formatSize(item.file.size) }}</span>
              </div>
              <div v-if="item.state === 'uploading' || item.state === 'waiting'" class="progress" style="margin-top: 4px">
                <div :style="{ width: `${item.file.size ? Math.round((item.loaded / item.file.size) * 100) : 0}%` }" />
              </div>
              <div v-else-if="item.state === 'failed'" class="error-text">{{ item.error }}</div>
              <div v-else-if="item.savedAs && item.savedAs !== item.file.name" class="faint" style="font-size: 12px">{{ t('visit.savedAs', { name: item.savedAs }) }}</div>
            </div>
            <button v-if="item.state === 'failed' && item.retryable" class="btn btn-sm" type="button" @click="retry(item)">{{ t('upload.retry') }}</button>
          </div>
        </div>
      </div>
    </main>
  </div>
  <PreviewModal
    v-if="previewing !== null && info?.entry"
    :source="source"
    :entries="info.is_dir ? files : [info.entry]"
    :start="previewing"
    @close="previewing = null"
  />
</template>
