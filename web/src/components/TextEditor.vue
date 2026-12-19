<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Edits one text file. The server keeps its encoding and line endings; a save made from a
     version that is no longer the file's is refused, and the user chooses what to do. -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { api, ApiError, downloadUrl } from '../api'
import { recordOpened } from '../bookmarks'
import { formatSize } from '../format'
import { errorText, t } from '../i18n'
import { notify } from '../toast'
import type { EditDoc, Entry } from '../types'
import ConfirmDialog from './ConfirmDialog.vue'
import Icon from './Icon.vue'

const props = defineProps<{ locationId: number; path: string }>()
const emit = defineEmits<{ close: [saved: Entry | null] }>()

const doc = ref<EditDoc | null>(null)
const loadError = ref<ApiError | null>(null)
const text = ref('')
const savedText = ref('')
const saving = ref(false)
const saveError = ref('')
const conflict = ref<{ version: string | null } | null>(null)
const confirmClose = ref(false)
const wrap = ref(localStorage.getItem('dirhive.editor.wrap') === '1')
const area = ref<HTMLTextAreaElement | null>(null)
const caret = ref({ line: 1, col: 1 })
let savedOnce = false
let lastSaved: Entry | null = null

const name = computed(() => props.path.split('/').pop() ?? props.path)
const dirty = computed(() => !!doc.value && text.value !== savedText.value)
const bytes = computed(() => new TextEncoder().encode(text.value).length)
const tooLong = computed(() => !!doc.value && bytes.value > doc.value.max_bytes)
const lines = computed(() => text.value.split('\n').length)
const encodingLabel = computed(() => {
  if (!doc.value) return ''
  const names: Record<string, string> = { 'utf-8': 'UTF-8', gb18030: 'GB18030', 'utf-16-le': 'UTF-16 LE', 'utf-16-be': 'UTF-16 BE' }
  return names[doc.value.encoding] + (doc.value.bom && doc.value.encoding === 'utf-8' ? ' BOM' : '')
})
const newlineLabel = computed(() => (doc.value ? { lf: 'LF', crlf: 'CRLF', cr: 'CR' }[doc.value.newline] : ''))

async function load() {
  loadError.value = null
  try {
    const result = await api.get<EditDoc>(`/locations/${props.locationId}/edit`, { path: props.path })
    doc.value = result
    text.value = result.text
    savedText.value = result.text
    recordOpened(props.locationId, props.path)
    await nextTick()
    area.value?.focus()
    area.value?.setSelectionRange(0, 0)
  } catch (e) {
    if (e instanceof ApiError) loadError.value = e
    else loadError.value = new ApiError(0, 'error', String(e))
  }
}

async function save(version?: string | null) {
  if (!doc.value || saving.value || tooLong.value || !doc.value.writable) return
  saving.value = true
  saveError.value = ''
  const sent = text.value
  try {
    const result = await api.put<{ entry: Entry; version: string; trash_id: number | null }>(`/locations/${props.locationId}/edit`, {
      path: props.path,
      text: sent,
      version: version === undefined ? doc.value.version : version,
      encoding: doc.value.encoding,
      bom: doc.value.bom,
      newline: doc.value.newline,
      keep_previous: !savedOnce,
    })
    doc.value.version = result.version
    savedText.value = sent
    savedOnce = true
    lastSaved = result.entry
    conflict.value = null
    notify(result.trash_id ? t('editor.savedFirst') : t('editor.saved'), 'success', result.trash_id ? 6000 : 2000)
  } catch (e) {
    if (e instanceof ApiError && e.code === 'changed') {
      conflict.value = { version: (e.details as { version?: string | null } | null)?.version ?? null }
    } else saveError.value = errorText(e)
  } finally {
    saving.value = false
    // A button that was clicked (save anyway) may have gone: keep typing where you were.
    await nextTick()
    if (!document.activeElement || document.activeElement === document.body) area.value?.focus()
  }
}

async function reloadTheirs() {
  conflict.value = null
  savedOnce = false
  await load()
}

function close() {
  if (dirty.value) confirmClose.value = true
  else emit('close', lastSaved)
}

function setWrap(on: boolean) {
  wrap.value = on
  localStorage.setItem('dirhive.editor.wrap', on ? '1' : '0')
}

function trackCaret() {
  const el = area.value
  if (!el) return
  const before = el.value.slice(0, el.selectionStart)
  const line = before.split('\n').length
  caret.value = { line, col: el.selectionStart - before.lastIndexOf('\n') }
}

function onAreaKey(event: KeyboardEvent) {
  if (event.key === 'Tab' && !event.ctrlKey && !event.metaKey && !event.altKey && doc.value?.writable) {
    event.preventDefault()
    // insertText keeps the browser's undo history; setRangeText is the fallback.
    if (!document.execCommand('insertText', false, '\t')) {
      const el = event.target as HTMLTextAreaElement
      el.setRangeText('\t', el.selectionStart, el.selectionEnd, 'end')
      text.value = el.value
    }
  }
}

function onKey(event: KeyboardEvent) {
  if (confirmClose.value) return
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    event.preventDefault()
    void save()
  } else if (event.key === 'Escape') {
    event.preventDefault()
    close()
  }
}

function onBeforeUnload(event: BeforeUnloadEvent) {
  if (dirty.value) event.preventDefault()
}

onMounted(() => {
  document.addEventListener('keydown', onKey)
  window.addEventListener('beforeunload', onBeforeUnload)
  void load()
})
onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKey)
  window.removeEventListener('beforeunload', onBeforeUnload)
})
</script>

<template>
  <div class="editor" role="dialog" aria-modal="true" :aria-label="name">
    <header class="editor-head">
      <Icon name="doc" :size="18" class="muted" />
      <span class="editor-title" :title="path">{{ name }}</span>
      <span v-if="doc && !doc.writable" class="badge">{{ t('files.readOnly') }}</span>
      <span v-else-if="dirty" class="badge accent">{{ t('editor.unsaved') }}</span>
      <span class="grow" />
      <label v-if="doc" class="check"><input type="checkbox" :checked="wrap" @change="setWrap(($event.target as HTMLInputElement).checked)" />{{ t('editor.wrap') }}</label>
      <button v-if="doc?.writable" class="btn btn-primary btn-sm" :disabled="saving || !dirty || tooLong" :title="t('editor.saveHint')" @click="save()">
        <Icon name="save" :size="15" />{{ t('common.save') }}
      </button>
      <button class="btn btn-ghost btn-sm icon-btn" :title="t('common.close')" @click="close"><Icon name="x" :size="16" /></button>
    </header>

    <div v-if="conflict" class="notice editor-notice" role="alert">
      <Icon name="refresh" :size="17" />
      <span class="grow">{{ conflict.version ? t('editor.changedElsewhere') : t('editor.goneElsewhere') }}</span>
      <button class="btn btn-sm" :disabled="saving" @click="save(conflict.version)">{{ t('editor.saveMine') }}</button>
      <button class="btn btn-sm btn-ghost" :disabled="saving" @click="reloadTheirs">{{ t('editor.loadTheirs') }}</button>
    </div>
    <div v-if="saveError" class="notice editor-notice error-text" role="alert">
      <span class="grow">{{ saveError }}</span>
      <button class="btn btn-sm btn-ghost icon-btn" :title="t('common.close')" @click="saveError = ''"><Icon name="x" :size="14" /></button>
    </div>
    <div v-if="doc?.mixed_newlines && doc.writable" class="notice editor-notice muted">
      {{ t('editor.mixedNewlines', { kind: newlineLabel }) }}
    </div>

    <div v-if="loadError" class="editor-body">
      <div class="card empty">
        <Icon name="doc" :size="40" />
        <div class="title">{{ errorText(loadError) }}</div>
        <a class="btn" :href="downloadUrl(locationId, path)"><Icon name="download" />{{ t('files.download') }}</a>
      </div>
    </div>
    <div v-else-if="!doc" class="editor-body muted" style="padding: 24px">{{ t('common.loading') }}</div>
    <textarea
      v-else
      ref="area"
      v-model="text"
      class="editor-area"
      :class="{ wrap }"
      :readonly="!doc.writable"
      spellcheck="false"
      autocapitalize="off"
      autocomplete="off"
      :aria-label="name"
      @keydown="onAreaKey"
      @keyup="trackCaret"
      @click="trackCaret"
      @select="trackCaret"
    />

    <footer v-if="doc" class="editor-status">
      <span>{{ t('editor.position', { line: caret.line, col: caret.col }) }}</span>
      <span class="hide-narrow">{{ t('editor.lines', { n: lines }) }}</span>
      <span :class="{ 'error-text': tooLong }">{{ formatSize(bytes) }}<template v-if="tooLong"> · {{ t('editor.tooLong', { max: formatSize(doc.max_bytes) }) }}</template></span>
      <span class="grow" />
      <span>{{ encodingLabel }}</span>
      <span>{{ newlineLabel }}</span>
    </footer>

    <ConfirmDialog
      v-if="confirmClose"
      :title="t('editor.discardTitle')"
      :message="t('editor.discard')"
      :confirm-text="t('editor.discardButton')"
      danger
      :action="async () => emit('close', lastSaved)"
      @close="confirmClose = false"
    />
  </div>
</template>
