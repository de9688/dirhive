<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- What is inside an archive: folders to browse, text and images to look at. -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { api, apiUrl, downloadUrl } from '../api'
import { formatCount, formatDate, formatSize } from '../format'
import { errorText, t } from '../i18n'
import type { ArchiveListing, Entry } from '../types'
import Icon from './Icon.vue'

const props = defineProps<{ locationId: number; entry: Entry; canExtract: boolean }>()
const emit = defineEmits<{
  close: []; extract: [entries: string[]]; clean: []; convert: []
  remove: [entries: string[]]; rename: [entry: string, isDir: boolean]
}>()

interface TextResult { text: string; encoding: string; truncated: boolean; binary: boolean; size: number }
interface Row { name: string; path: string; kind: 'dir' | 'file' | 'link' | 'special'; size: number; mtime: string | null; encrypted: boolean; items: number }

const IMAGES = ['jpg', 'jpeg', 'png', 'gif', 'webp', 'avif', 'bmp', 'ico', 'svg']
const TEXTS = ['txt', 'md', 'log', 'csv', 'tsv', 'json', 'yaml', 'yml', 'toml', 'ini', 'conf', 'cfg', 'xml', 'html', 'htm',
  'css', 'js', 'ts', 'py', 'rb', 'go', 'rs', 'java', 'c', 'h', 'cpp', 'sh', 'sql', 'srt', 'nfo', 'diff', 'patch', 'bat', 'php']

const listing = ref<ArchiveListing | null>(null)
const error = ref('')
const dir = ref('')
const viewing = ref<Row | null>(null)
const text = ref<TextResult | null>(null)
const viewError = ref('')
/** Ticked rows, by their cleaned path; a folder takes what is below it. */
const ticked = ref(new Set<string>())
const password = ref('')
const unlocking = ref(false)
const unlockError = ref('')

function clean(path: string): string {
  return path.replace(/\\/g, '/').split('/').filter((p) => p && p !== '.').join('/')
}

const encrypted = computed(() => !!listing.value && (listing.value.encrypted || listing.value.encrypted_entries > 0))
/** Extracting and previews need the password first; changing the archive is not possible at all. */
const blocked = computed(() => encrypted.value && !listing.value?.unlocked)

async function unlock() {
  unlocking.value = true
  unlockError.value = ''
  try {
    listing.value = await api.post<ArchiveListing>(`/locations/${props.locationId}/archive/unlock`, { path: props.entry.path, password: password.value })
    password.value = ''
  } catch (e) {
    unlockError.value = errorText(e)
  } finally {
    unlocking.value = false
  }
}

/** The one ticked row, for renaming. */
const tickedRow = computed(() => {
  if (ticked.value.size !== 1) return null
  const path = [...ticked.value][0]
  const isDir = !!listing.value?.entries.some((e) => clean(e.path).startsWith(`${path}/`) || (clean(e.path) === path && e.kind === 'dir'))
  return { path, isDir }
})

/** The archive as folders: entries need not list their folders, so they are made up here. */
const rows = computed<Row[]>(() => {
  if (!listing.value) return []
  const prefix = dir.value ? `${dir.value}/` : ''
  const found = new Map<string, Row>()
  for (const e of listing.value.entries) {
    const path = clean(e.path)
    if (!path.startsWith(prefix) || path === dir.value) continue
    const rest = path.slice(prefix.length)
    const slash = rest.indexOf('/')
    if (slash >= 0) {
      const name = rest.slice(0, slash)
      const row = found.get(name) ?? { name, path: prefix + name, kind: 'dir', size: 0, mtime: null, encrypted: false, items: 0 }
      row.kind = 'dir'
      row.items += 1
      if (e.kind === 'file') row.size += e.size
      found.set(name, row)
    } else if (!found.has(rest) || e.kind !== 'dir') {
      const old = found.get(rest)
      found.set(rest, { name: rest, path, kind: e.kind, size: e.size + (old?.size ?? 0), mtime: e.mtime, encrypted: e.encrypted, items: old?.items ?? 0 })
    }
  }
  return [...found.values()].sort((a, b) => (a.kind === 'dir') === (b.kind === 'dir') ? a.name.localeCompare(b.name) : a.kind === 'dir' ? -1 : 1)
})

const crumbs = computed(() => (dir.value ? dir.value.split('/') : []))

/** Ticked itself, or below a ticked folder. */
function isTicked(path: string): boolean {
  const parts = path.split('/')
  for (let i = 1; i <= parts.length; i++) if (ticked.value.has(parts.slice(0, i).join('/'))) return true
  return false
}

function toggleTick(row: Row) {
  const next = new Set(ticked.value)
  if (next.has(row.path)) next.delete(row.path)
  else {
    // A folder takes over what was ticked below it.
    for (const p of next) if (p.startsWith(`${row.path}/`)) next.delete(p)
    next.add(row.path)
  }
  ticked.value = next
}

const allTicked = computed(() => rows.value.length > 0 && rows.value.every((r) => isTicked(r.path)))
function toggleAll() {
  const next = new Set(ticked.value)
  if (allTicked.value) rows.value.forEach((r) => next.delete(r.path))
  else rows.value.forEach((r) => next.add(r.path))
  ticked.value = next
}

/** How many files the ticked rows hold, and their size. */
const tickedFiles = computed(() => {
  if (!listing.value || !ticked.value.size) return { n: 0, size: 0 }
  let n = 0
  let size = 0
  for (const e of listing.value.entries) {
    if (e.kind === 'file' && isTicked(clean(e.path))) {
      n += 1
      size += e.size
    }
  }
  return { n, size }
})

function ext(name: string): string {
  const dot = name.lastIndexOf('.')
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : ''
}

function kindOf(row: Row): 'image' | 'text' | null {
  if (row.kind !== 'file' || (row.encrypted && !listing.value?.unlocked)) return null
  if (IMAGES.includes(ext(row.name))) return 'image'
  if (TEXTS.includes(ext(row.name)) || !ext(row.name)) return 'text'
  return null
}

function original(row: Row): string {
  return listing.value?.entries.find((e) => clean(e.path) === row.path)?.path ?? row.path
}

const imageUrl = computed(() =>
  viewing.value ? apiUrl(`/locations/${props.locationId}/archive/image`, { path: props.entry.path, entry: original(viewing.value) }) : '',
)

async function open(row: Row) {
  if (row.kind === 'dir') {
    dir.value = row.path
    return
  }
  const kind = kindOf(row)
  if (!kind) return
  viewing.value = row
  text.value = null
  viewError.value = ''
  if (kind === 'text') {
    try {
      text.value = await api.get<TextResult>(`/locations/${props.locationId}/archive/text`, { path: props.entry.path, entry: original(row) })
    } catch (e) {
      viewError.value = errorText(e)
    }
  }
}

function onKey(event: KeyboardEvent) {
  if (event.key !== 'Escape') return
  if (viewing.value) viewing.value = null
  else emit('close')
}

onMounted(async () => {
  document.addEventListener('keydown', onKey)
  try {
    listing.value = await api.get<ArchiveListing>(`/locations/${props.locationId}/archive`, { path: props.entry.path })
  } catch (e) {
    error.value = errorText(e)
  }
})
onBeforeUnmount(() => document.removeEventListener('keydown', onKey))
</script>

<template>
  <div class="overlay" @mousedown.self="emit('close')">
    <div class="dialog archive-dialog" role="dialog" aria-modal="true" :aria-label="entry.name">
      <div class="dialog-head">
        <Icon name="archive" :size="18" style="margin-right: 8px; color: var(--muted)" />
        <span class="grow ellipsis">{{ entry.name }}</span>
        <button class="btn btn-ghost btn-sm icon-btn" type="button" :title="t('common.close')" @click="emit('close')"><Icon name="x" :size="16" /></button>
      </div>
      <div class="dialog-body">
        <div v-if="error" class="error-text" role="alert">{{ error }}</div>
        <div v-else-if="!listing" class="muted">{{ t('archive.reading') }}</div>
        <template v-else>
          <div class="archive-meta muted">
            <span class="badge">{{ listing.format.toUpperCase() }}</span>
            <span>{{ t('archive.summary', { n: listing.files, files: formatCount(listing.files), size: formatSize(listing.total_size) }) }}</span>
            <span v-if="listing.volumes.length > 1">· {{ t('archive.volumes', { n: listing.volumes.length }) }}</span>
          </div>
          <form v-if="blocked" class="notice unlock-form" @submit.prevent="unlock">
            <Icon name="key" :size="17" />
            <span>{{ listing.encrypted ? t('archive.encrypted') : t('archive.someEncrypted', { n: listing.encrypted_entries }) }}</span>
            <input v-model="password" class="input" type="password" autocomplete="off" :placeholder="t('archive.password')" :aria-label="t('archive.password')" />
            <button class="btn btn-sm btn-primary" type="submit" :disabled="unlocking || !password">{{ t('archive.unlock') }}</button>
            <span v-if="unlockError" class="error-text" role="alert">{{ unlockError }}</span>
          </form>
          <div v-else-if="encrypted" class="notice"><Icon name="key" :size="17" />{{ t('archive.unlocked') }}</div>
          <div v-if="listing.truncated" class="notice">{{ t('archive.truncated') }}</div>

          <template v-if="viewing">
            <div class="archive-crumbs">
              <button class="btn btn-sm" @click="viewing = null"><Icon name="left" :size="15" />{{ t('archive.back') }}</button>
              <span class="ellipsis">{{ viewing.path }}</span>
            </div>
            <div v-if="viewError" class="error-text" role="alert">{{ viewError }}</div>
            <div v-else-if="kindOf(viewing) === 'image'" class="archive-view"><img :src="imageUrl" :alt="viewing.name" @error="viewError = t('preview.cannotShow')" /></div>
            <div v-else-if="!text" class="muted">{{ t('common.loading') }}</div>
            <p v-else-if="text.binary" class="muted">{{ t('preview.binary') }}</p>
            <template v-else>
              <pre class="archive-text">{{ text.text }}</pre>
              <p v-if="text.truncated" class="hint-text">{{ t('preview.truncated', { shown: formatSize(256 * 1024), size: formatSize(text.size) }) }}</p>
            </template>
          </template>

          <template v-else-if="!listing.encrypted">
            <div v-if="dir" class="archive-crumbs">
              <button class="btn btn-sm btn-ghost" :title="entry.name" @click="dir = ''"><Icon name="archive" :size="15" /></button>
              <template v-for="(c, i) in crumbs" :key="i">
                <Icon name="right" :size="14" />
                <button class="btn btn-sm btn-ghost" :disabled="i === crumbs.length - 1" @click="dir = crumbs.slice(0, i + 1).join('/')">{{ c }}</button>
              </template>
            </div>
            <div class="table-wrap archive-table">
              <table class="table">
                <thead><tr><th v-if="canExtract" class="check-col"><input type="checkbox" :checked="allTicked" :aria-label="t('files.selectAll')" @change="toggleAll" /></th><th>{{ t('common.name') }}</th><th class="num">{{ t('common.size') }}</th><th class="hide-narrow">{{ t('common.modified') }}</th></tr></thead>
                <tbody>
                  <tr v-for="row in rows" :key="row.path" :class="{ clickable: row.kind === 'dir' || !!kindOf(row), selected: isTicked(row.path) }" @click="open(row)">
                    <td v-if="canExtract" class="check-col" @click.stop>
                      <input type="checkbox" :checked="isTicked(row.path)" :disabled="isTicked(row.path) && !ticked.has(row.path)" :aria-label="row.name" @change="toggleTick(row)" />
                    </td>
                    <td>
                      <div class="name-cell">
                        <Icon :name="row.kind === 'dir' ? 'folder' : row.kind === 'file' ? (kindOf(row) === 'image' ? 'image' : 'file') : 'link'" :class="row.kind === 'dir' ? 'icon-folder' : 'icon-file'" />
                        <span class="name">{{ row.name }}</span>
                        <span v-if="row.encrypted" class="badge">{{ t('archive.encryptedBadge') }}</span>
                        <span v-if="row.kind === 'link' || row.kind === 'special'" class="badge">{{ t('files.link') }}</span>
                      </div>
                    </td>
                    <td class="num">{{ row.kind === 'dir' ? t('common.items', { n: formatCount(row.items) }) : formatSize(row.size) }}</td>
                    <td class="hide-narrow muted nowrap">{{ row.mtime ? formatDate(row.mtime) : '' }}</td>
                  </tr>
                  <tr v-if="!rows.length"><td :colspan="canExtract ? 4 : 3" class="muted">{{ t('archive.empty') }}</td></tr>
                </tbody>
              </table>
            </div>
          </template>
        </template>
      </div>
      <div class="dialog-foot">
        <a class="btn" :href="downloadUrl(locationId, entry.path)"><Icon name="download" />{{ t('files.download') }}</a>
        <span class="grow" />
        <template v-if="canExtract && ticked.size">
          <span class="muted">{{ t('archive.ticked', { n: formatCount(tickedFiles.n), size: formatSize(tickedFiles.size) }) }}</span>
          <button class="btn btn-ghost btn-sm" @click="ticked = new Set()">{{ t('files.clearSelection') }}</button>
          <button v-if="tickedRow" class="btn" :disabled="encrypted" :title="encrypted ? t('archive.cannotChangeEncrypted') : ''" @click="emit('rename', tickedRow.path, tickedRow.isDir)">
            <Icon name="edit" />{{ t('files.rename') }}
          </button>
          <button class="btn" :disabled="encrypted" :title="encrypted ? t('archive.cannotChangeEncrypted') : ''" @click="emit('remove', [...ticked])">
            <Icon name="trash" />{{ t('archive.removeTicked') }}
          </button>
        </template>
        <button v-if="canExtract && !ticked.size" class="btn" @click="emit('convert')">
          <Icon name="archive" />{{ t('convert.button') }}
        </button>
        <button v-if="canExtract && !ticked.size" class="btn" :disabled="!listing || encrypted" :title="encrypted ? t('archive.cannotChangeEncrypted') : ''" @click="emit('clean')">
          <Icon name="trash" />{{ t('clean.button') }}
        </button>
        <button v-if="canExtract" class="btn btn-primary" :disabled="!listing || blocked" :title="blocked ? t('archive.encrypted') : ''" @click="emit('extract', [...ticked])">
          <Icon name="archive" />{{ ticked.size ? t('archive.extractTicked') : t('archive.extract') }}
        </button>
      </div>
    </div>
  </div>
</template>
