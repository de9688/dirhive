<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from '../api'
import { parentPath } from '../format'
import { errorText, t } from '../i18n'
import { can, session } from '../session'
import type { Entry, Listing } from '../types'
import Icon from './Icon.vue'
import Modal from './Modal.vue'

export type Conflict = 'rename' | 'skip'

// Choose a destination folder, in this location or another one you can write to.
// Folders being moved or copied (and anything inside them) cannot be chosen.
const props = defineProps<{
  locationId: number
  start: string
  paths: string[]
  mode: 'move' | 'copy'
  action: (target: string, targetLocationId: number, onConflict: Conflict) => Promise<void>
}>()
const emit = defineEmits<{ close: [] }>()

const writable = computed(() => session.locations.filter((l) => l.enabled && can(l, 'write')))
const sourceWritable = writable.value.some((l) => l.id === props.locationId)
const targetId = ref(sourceWritable ? props.locationId : (writable.value[0]?.id ?? props.locationId))
const sameLocation = computed(() => targetId.value === props.locationId)
const targetName = computed(() => session.locations.find((l) => l.id === targetId.value)?.name ?? '')

const path = ref(sameLocation.value ? props.start : '')
const folders = ref<Entry[]>([])
const cursor = ref<string | null>(null)
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const onConflict = ref<Conflict>('rename')

function blocked(target: string): boolean {
  return sameLocation.value && props.paths.some((p) => target === p || target.startsWith(`${p}/`))
}

// Moving into the folder things are already in does nothing; copying there makes duplicates.
const sameFolder = (target: string) =>
  props.mode === 'move' && sameLocation.value && props.paths.every((p) => parentPath(p) === target)

async function load(target: string, more = false) {
  loading.value = true
  error.value = ''
  try {
    const page = await api.get<Listing>(`/locations/${targetId.value}/entries`, {
      path: target, dirs_only: true, limit: 200, cursor: more ? cursor.value : undefined,
    })
    path.value = target
    folders.value = more ? [...folders.value, ...page.items] : page.items
    cursor.value = page.next_cursor
  } catch (e) {
    error.value = errorText(e)
    folders.value = []
    cursor.value = null
  } finally {
    loading.value = false
  }
}

function switchLocation(event: Event) {
  targetId.value = Number((event.target as HTMLSelectElement).value)
  path.value = ''
  void load(sameLocation.value ? props.start : '')
}

async function choose() {
  busy.value = true
  error.value = ''
  try {
    await props.action(path.value, targetId.value, onConflict.value)
    emit('close')
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}

onMounted(() => load(path.value))
</script>

<template>
  <Modal :title="t(mode === 'copy' ? 'picker.copyTitle' : 'picker.title', { n: paths.length })" wide @close="emit('close')">
    <div v-if="writable.length > 1" class="field">
      <label for="picker-location">{{ t('picker.location') }}</label>
      <select id="picker-location" class="select" :value="targetId" @change="switchLocation">
        <option v-for="loc in writable" :key="loc.id" :value="loc.id">{{ loc.name }}</option>
      </select>
    </div>
    <div class="crumbs" style="font-size: 14px">
      <a href="#" @click.prevent="load('')">{{ targetName }}</a>
      <template v-for="(segment, i) in path ? path.split('/') : []" :key="i">
        <Icon name="right" :size="14" />
        <a href="#" @click.prevent="load(path.split('/').slice(0, i + 1).join('/'))">{{ segment }}</a>
      </template>
    </div>
    <div class="picker-list">
      <div v-if="path" class="picker-item" @click="load(parentPath(path))"><Icon name="up" :size="16" />{{ t('picker.up') }}</div>
      <div
        v-for="folder in folders"
        :key="folder.id"
        class="picker-item"
        :class="{ disabled: blocked(folder.path) }"
        @click="!blocked(folder.path) && load(folder.path)"
      >
        <Icon name="folder" class="icon-folder" :size="17" />
        <span class="grow">{{ folder.name }}</span>
        <Icon name="right" :size="14" class="faint" />
      </div>
      <div v-if="!loading && !folders.length" class="picker-item faint" style="cursor: default">{{ t('picker.noFolders') }}</div>
      <div v-if="cursor" class="picker-item" @click="load(path, true)">{{ t('common.loadMore') }}</div>
    </div>
    <fieldset v-if="mode === 'copy'" class="choice">
      <legend class="label">{{ t('picker.conflict') }}</legend>
      <label><input v-model="onConflict" type="radio" value="rename" />{{ t('picker.conflictRename') }}</label>
      <label><input v-model="onConflict" type="radio" value="skip" />{{ t('picker.conflictSkip') }}</label>
    </fieldset>
    <p v-else-if="!sameLocation" class="hint-text">{{ t('picker.moveAcross') }}</p>
    <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    <template #footer>
      <button class="btn" type="button" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="button" :disabled="busy || loading || blocked(path) || sameFolder(path)" @click="choose">
        <Icon :name="mode === 'copy' ? 'copy' : 'move'" :size="16" />{{ t(mode === 'copy' ? 'picker.copyHere' : 'picker.here') }}
      </button>
    </template>
  </Modal>
</template>
