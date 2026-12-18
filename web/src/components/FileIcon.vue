<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- A file's thumbnail when the server can make one, else an icon for its kind. -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { thumbUrl } from '../api'
import { session } from '../session'
import type { Entry } from '../types'
import Icon from './Icon.vue'

const props = withDefaults(defineProps<{ entry: Entry; locationId: number; size?: number }>(), { size: 18 })
const failed = ref(false)
watch(() => [props.entry.path, props.entry.mtime_ns], () => (failed.value = false))

const showThumb = computed(
  () => !failed.value && !!props.entry.thumb && session.features.thumbnails.includes(props.entry.thumb),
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
      :src="thumbUrl(locationId, entry.path, entry.mtime_ns)"
      alt=""
      loading="lazy"
      decoding="async"
      @error="failed = true"
    />
    <Icon v-else :name="icon" :size="size" />
  </span>
</template>
