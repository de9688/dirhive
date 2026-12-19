<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from '../api'
import { errorText, hasKey, t } from '../i18n'
import type { ServerFolder, ServerFolders } from '../types'
import Icon from './Icon.vue'
import Modal from './Modal.vue'

// Admins choose a location's root by walking the server's folders (inside the allowed roots).
// excludeId: the location whose folder is being changed (its own folder is no overlap).
const props = defineProps<{ start: string; excludeId?: number | null }>()
const emit = defineEmits<{ close: []; choose: [path: string] }>()

const data = ref<ServerFolders | null>(null)
const loading = ref(false)
const error = ref('')

const path = computed(() => data.value?.path ?? '')
const allowed = computed(() => data.value?.allowed_roots ?? [])

/** Absolute path → crumbs; only the ones inside an allowed root can be opened. */
const crumbs = computed(() => {
  const parts = path.value.split('/').filter(Boolean)
  return parts.map((name, i) => {
    const target = `/${parts.slice(0, i + 1).join('/')}`
    const open = !allowed.value.length || allowed.value.some((r) => target === r || target.startsWith(`${r.replace(/\/$/, '')}/`))
    return { name, target, open }
  })
})

function reasonText(reason: string | null | undefined): string {
  if (!reason) return ''
  const key = `rootReason.${reason}`
  return hasKey(key) ? t(key) : reason
}

async function load(target: string, keepError = false): Promise<boolean> {
  loading.value = true
  if (!keepError) error.value = ''
  try {
    data.value = await api.get<ServerFolders>('/locations/server-folders', { path: target, ...(props.excludeId ? { exclude_id: props.excludeId } : {}) })
    return true
  } catch (e) {
    error.value = errorText(e)
    return false
  } finally {
    loading.value = false
  }
}

function enter(folder: ServerFolder) {
  if (folder.readable) void load(folder.path)
}

function choose() {
  if (!data.value?.current.usable || !path.value) return
  emit('choose', path.value)
  emit('close')
}

onMounted(async () => {
  const start = props.start.trim()
  // A start folder that cannot be opened: say why, and show the top instead.
  if (start && !(await load(start))) await load('', true)
  else if (!start) await load('')
})
</script>

<template>
  <Modal :title="t('serverPicker.title')" wide @close="emit('close')">
    <div class="crumbs" style="font-size: 14px">
      <a href="#" @click.prevent="load('')">{{ t('serverPicker.top') }}</a>
      <template v-for="crumb in crumbs" :key="crumb.target">
        <Icon name="right" :size="14" />
        <a v-if="crumb.open && crumb.target !== path" href="#" class="mono" @click.prevent="load(crumb.target)">{{ crumb.name }}</a>
        <span v-else class="mono" :class="{ current: crumb.target === path, faint: crumb.target !== path }">{{ crumb.name }}</span>
      </template>
    </div>
    <div class="picker-list">
      <div v-if="data && data.parent !== null" class="picker-item" @click="load(data.parent ?? '')">
        <Icon name="up" :size="16" />{{ t('picker.up') }}
      </div>
      <div
        v-for="folder in data?.folders ?? []"
        :key="folder.path"
        class="picker-item"
        :class="{ disabled: !folder.readable }"
        :title="folder.path"
        @click="enter(folder)"
      >
        <Icon name="folder" class="icon-folder" :size="17" />
        <span class="grow name">{{ folder.name }}</span>
        <span v-if="!folder.readable" class="faint small">{{ t('serverPicker.unreadable') }}</span>
        <span v-else-if="folder.location" class="badge accent" :title="folder.location.name">{{ t('serverPicker.isLocation') }}</span>
        <span v-else-if="folder.inside_location" class="badge">{{ t('serverPicker.insideLocation') }}</span>
        <span v-if="folder.readable && !folder.writable" class="badge" :title="t('locations.readOnlyHint')">{{ t('locations.readOnly') }}</span>
        <Icon v-if="folder.readable" name="right" :size="14" class="faint" />
      </div>
      <div v-if="loading && !data" class="picker-item faint" style="cursor: default">…</div>
      <div v-else-if="!loading && data && !data.folders.length" class="picker-item faint" style="cursor: default">{{ t('picker.noFolders') }}</div>
    </div>
    <p v-if="data?.truncated" class="hint-text">{{ t('serverPicker.truncated') }}</p>
    <p v-if="allowed.length" class="hint-text">{{ t('serverPicker.allowed', { roots: allowed.join(', ') }) }}</p>
    <template v-if="data && path">
      <div v-if="!data.current.usable" class="hint-text">{{ reasonText(data.current.reason) }}</div>
      <div v-else-if="!data.current.writable" class="notice warn" style="margin-bottom: 0">
        <Icon name="lock" :size="16" />{{ t('serverPicker.readOnly') }}
      </div>
    </template>
    <p v-else-if="data" class="hint-text">{{ t('serverPicker.pickOne') }}</p>
    <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    <template #footer>
      <code v-if="path" class="grow path">{{ path }}</code>
      <button class="btn" type="button" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="button" :disabled="loading || !path || !data?.current.usable" @click="choose">
        <Icon name="check" :size="16" />{{ t('serverPicker.choose') }}
      </button>
    </template>
  </Modal>
</template>

<style scoped>
.name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.small { font-size: 12px; }
.path { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; min-width: 0; }
</style>
