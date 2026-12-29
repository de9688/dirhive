<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- A file's thumbnail when the server can make one, else an icon for its kind. -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { thumbUrl, type FileSource } from '../api'
import { session } from '../session'
import type { Entry } from '../types'
import Icon from './Icon.vue'

const props = withDefaults(defineProps<{ entry: Entry; locationId?: number; source?: FileSource; size?: number }>(),
  { size: 18, locationId: 0, source: undefined })
const failed = ref(false)

// A thumbnail the server needs more than 20 seconds for (a long video, a slow machine) is
// answered 503 "try again", and is made all the same. An <img> does not say why it failed,
// so its address is asked for once more: 503 means ask again after a while, the picture
// means a new <img> will show it, and anything else (404: this file has no thumbnail)
// leaves the icon. Without this the icon stayed until the folder was opened again.
const ASK_AGAIN = 6 // times at most; the server keeps each waiting up to 20 seconds
const made = ref(0) // 1 once the picture came after all: the <img> is made anew
let asking: AbortController | null = null
let pause = 0

function stopAsking() {
  asking?.abort()
  asking = null
  window.clearTimeout(pause)
}

async function askAgain(url: string, nth: number): Promise<void> {
  const mine = (asking = new AbortController())
  let status: number
  try {
    const answer = await fetch(url, { signal: mine.signal })
    status = answer.status
    await answer.arrayBuffer() // read to the end, so that the browser keeps it for the <img>
  } catch {
    return // offline, or another file is shown here by now
  }
  if (mine.signal.aborted) return
  if (status === 200) {
    made.value = 1
    failed.value = false
  } else if (status === 503 && nth < ASK_AGAIN) {
    pause = window.setTimeout(() => void askAgain(url, nth + 1), 3000 * nth)
  }
}

function onError() {
  failed.value = true
  if (!made.value && !asking) void askAgain(src.value, 1)
}

watch(() => [props.entry.path, props.entry.mtime_ns], () => {
  stopAsking()
  made.value = 0
  failed.value = false
})
onBeforeUnmount(stopAsking)

const kinds = computed(() => props.source?.thumbnails ?? session.features.thumbnails)
const showThumb = computed(() => !failed.value && !!props.entry.thumb && kinds.value.includes(props.entry.thumb))
const src = computed(() =>
  props.source ? props.source.thumb(props.entry.path, props.entry.mtime_ns) : thumbUrl(props.locationId, props.entry.path, props.entry.mtime_ns),
)
const icon = computed(() => {
  const e = props.entry
  if (e.kind === 'dir') return 'folder'
  if (e.kind !== 'file') return 'link'
  const byPreview: Record<string, string> = { image: 'image', video: 'film', audio: 'music', pdf: 'doc', text: 'doc' }
  if (e.preview) return byPreview[e.preview]
  if (e.thumb) return e.thumb === 'video' ? 'film' : 'image'
  if (e.archive) return 'archive'
  return ['zip', '7z', 'rar', 'tar', 'gz', 'tgz', 'bz2', 'xz', 'zst'].includes(e.ext.toLowerCase()) ? 'archive' : 'file'
})
</script>

<template>
  <span class="file-icon" :class="{ thumb: showThumb, folder: entry.kind === 'dir' }" :style="{ width: `${size}px`, height: `${size}px` }">
    <img
      v-if="showThumb"
      :key="made"
      :src="src"
      alt=""
      loading="lazy"
      decoding="async"
      @error="onError"
    />
    <Icon v-else :name="icon" :size="size" />
  </span>
</template>
