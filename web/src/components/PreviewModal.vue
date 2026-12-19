<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Shows one file of a folder, with previous / next through the folder's files. -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { locationSource, type FileSource, type TextResult } from '../api'
import { recordOpened } from '../bookmarks'
import { formatDate, formatSize } from '../format'
import { errorText, t } from '../i18n'
import type { Entry } from '../types'
import FileIcon from './FileIcon.vue'
import Icon from './Icon.vue'

const props = defineProps<{ locationId?: number; source?: FileSource; entries: Entry[]; start: number; canEdit?: boolean }>()
const src = computed(() => props.source ?? locationSource(props.locationId ?? 0))
const emit = defineEmits<{ close: []; edit: [entry: Entry] }>()

const index = ref(props.start)
const entry = computed<Entry | undefined>(() => props.entries[index.value])
const text = ref<TextResult | null>(null)
const textError = ref('')
const loadingText = ref(false)
const mediaError = ref(false)
const actualSize = ref(false)
const box = ref<HTMLElement | null>(null)
const TEXT_MORE = 2 * 1024 * 1024
const shownBytes = computed(() => (text.value ? new TextEncoder().encode(text.value.text).length : 0))

async function loadText(limit?: number) {
  const current = entry.value
  if (!current) return
  loadingText.value = true
  textError.value = ''
  try {
    const result = await src.value.text(current.path, limit)
    if (entry.value === current) text.value = result
  } catch (e) {
    if (entry.value === current) textError.value = errorText(e)
  } finally {
    loadingText.value = false
  }
}

// A file counts as opened (for "Recent") once it has been on screen for a moment, so that
// paging through a folder with the arrow keys does not fill the list.
let openedTimer = 0
watch(
  entry,
  (current) => {
    window.clearTimeout(openedTimer)
    if (current && props.locationId && !props.source) {
      const locationId = props.locationId
      openedTimer = window.setTimeout(() => recordOpened(locationId, current.path), 1200)
    }
    text.value = null
    textError.value = ''
    mediaError.value = false
    actualSize.value = false
    if (current?.preview === 'text') void loadText()
  },
  { immediate: true },
)

function go(step: number) {
  const next = index.value + step
  if (next >= 0 && next < props.entries.length) index.value = next
}

function onKey(event: KeyboardEvent) {
  if ((event.target as HTMLElement).closest('input, textarea, select, video, audio')) {
    if (event.key === 'Escape') emit('close')
    return
  }
  if (event.key === 'Escape') emit('close')
  else if (event.key === 'ArrowLeft') go(-1)
  else if (event.key === 'ArrowRight') go(1)
  else return
  event.preventDefault()
}

onMounted(async () => {
  document.addEventListener('keydown', onKey)
  await nextTick()
  box.value?.focus()
})
onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKey)
  window.clearTimeout(openedTimer)
})
</script>

<template>
  <div class="viewer" role="dialog" aria-modal="true" :aria-label="entry?.name">
    <div v-if="entry" ref="box" class="viewer-box" tabindex="-1">
      <header class="viewer-head">
        <span class="viewer-title" :title="entry.path">{{ entry.name }}</span>
        <span class="viewer-meta hide-narrow">{{ formatSize(entry.size) }} · {{ formatDate(entry.mtime) }}</span>
        <span class="viewer-count">{{ index + 1 }} / {{ entries.length }}</span>
        <a
          v-if="entry.preview && entry.preview !== 'text'"
          class="btn btn-ghost btn-sm icon-btn"
          :href="src.inline(entry.path)"
          target="_blank"
          rel="noopener"
          :title="t('preview.openNew')"
        ><Icon name="external" :size="16" /></a>
        <button v-if="canEdit && entry.preview === 'text'" class="btn btn-ghost btn-sm" :title="t('editor.edit')" @click="emit('edit', entry)">
          <Icon name="edit" :size="16" /><span class="hide-narrow">{{ t('editor.edit') }}</span>
        </button>
        <a class="btn btn-ghost btn-sm icon-btn" :href="src.download(entry.path)" :title="t('files.download')"><Icon name="download" :size="16" /></a>
        <button class="btn btn-ghost btn-sm icon-btn" :title="t('common.close')" @click="emit('close')"><Icon name="x" :size="16" /></button>
      </header>

      <div class="viewer-body" :class="[`kind-${entry.preview ?? 'none'}`, { actual: actualSize }]">
        <button v-if="index > 0" class="viewer-nav prev" :title="t('preview.previous')" @click="go(-1)"><Icon name="left" :size="22" /></button>
        <button v-if="index < entries.length - 1" class="viewer-nav next" :title="t('preview.next')" @click="go(1)"><Icon name="right" :size="22" /></button>

        <template v-if="mediaError">
          <div class="viewer-card">
            <FileIcon :entry="entry" :source="src" :size="48" />
            <p>{{ t('preview.cannotShow') }}</p>
            <a class="btn btn-primary" :href="src.download(entry.path)"><Icon name="download" />{{ t('files.download') }}</a>
          </div>
        </template>
        <img
          v-else-if="entry.preview === 'image'"
          :key="entry.path"
          :src="src.inline(entry.path)"
          :alt="entry.name"
          :title="t(actualSize ? 'preview.fit' : 'preview.actualSize')"
          @click="actualSize = !actualSize"
          @error="mediaError = true"
        />
        <video
          v-else-if="entry.preview === 'video'"
          :key="entry.path"
          :src="src.inline(entry.path)"
          controls
          autoplay
          preload="metadata"
          @error="mediaError = true"
        />
        <div v-else-if="entry.preview === 'audio'" class="viewer-card">
          <Icon name="music" :size="56" />
          <audio :key="entry.path" :src="src.inline(entry.path)" controls autoplay @error="mediaError = true" />
        </div>
        <iframe
          v-else-if="entry.preview === 'pdf'"
          :key="entry.path"
          :src="src.inline(entry.path)"
          :title="entry.name"
        />
        <div v-else-if="entry.preview === 'text'" class="viewer-text">
          <div v-if="textError" class="error-text" role="alert">{{ textError }}</div>
          <div v-else-if="!text" class="muted">{{ t('common.loading') }}</div>
          <div v-else-if="text.binary" class="viewer-card">
            <FileIcon :entry="entry" :source="src" :size="48" />
            <p>{{ t('preview.binary') }}</p>
          </div>
          <template v-else>
            <pre>{{ text.text }}</pre>
            <div v-if="text.truncated" class="viewer-more">
              <span class="muted">{{ t('preview.truncated', { shown: formatSize(shownBytes), size: formatSize(text.size) }) }}</span>
              <button v-if="text.text.length < TEXT_MORE / 2" class="btn btn-sm" :disabled="loadingText" @click="loadText(TEXT_MORE)">{{ t('preview.showMore') }}</button>
            </div>
          </template>
        </div>
        <div v-else class="viewer-card">
          <FileIcon :entry="entry" :source="src" :size="48" />
          <p>{{ t('preview.none') }}</p>
          <p class="muted">{{ formatSize(entry.size) }} · {{ formatDate(entry.mtime) }}</p>
          <a class="btn btn-primary" :href="src.download(entry.path)"><Icon name="download" />{{ t('files.download') }}</a>
        </div>
      </div>
    </div>
  </div>
</template>
