<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Pack the chosen files and folders into a new zip or 7z archive on the server. -->
<script setup lang="ts">
import { computed, ref } from 'vue'
import { formatCount, formatSize } from '../format'
import { errorText, t } from '../i18n'
import { session } from '../session'
import type { Entry } from '../types'
import Modal from './Modal.vue'

export interface PackOptions { name: string; format: 'zip' | '7z'; level: number }

const props = defineProps<{ entries: Entry[]; folderName: string; action: (options: PackOptions) => Promise<void> }>()
const emit = defineEmits<{ close: [] }>()

const can7z = computed(() => session.features?.archives.includes('7z') ?? false)
const saved = localStorage.getItem('dirhive.pack.format')
const format = ref<'zip' | '7z'>(saved === '7z' && can7z.value ? '7z' : 'zip')
const level = ref(Number(localStorage.getItem('dirhive.pack.level') ?? 5))

function stem(entry: Entry): string {
  if (entry.kind === 'dir') return entry.name
  const dot = entry.name.lastIndexOf('.')
  return dot > 0 ? entry.name.slice(0, dot) : entry.name
}
const base = ref(props.entries.length === 1 ? stem(props.entries[0]) : (props.folderName || t('pack.defaultName')))
const fileName = computed(() => {
  const n = base.value.trim()
  return n.toLowerCase().endsWith(`.${format.value}`) ? n : `${n}.${format.value}`
})
const bad = computed(() => !base.value.trim() || base.value.includes('/') || base.value.trim() === '.' || base.value.trim() === '..')
const known = computed(() => props.entries.filter((e) => e.kind === 'file').reduce((n, e) => n + e.size, 0))
const folders = computed(() => props.entries.filter((e) => e.kind === 'dir').length)
const busy = ref(false)
const error = ref('')

async function submit() {
  busy.value = true
  error.value = ''
  localStorage.setItem('dirhive.pack.format', format.value)
  localStorage.setItem('dirhive.pack.level', String(level.value))
  try {
    await props.action({ name: fileName.value, format: format.value, level: level.value })
    emit('close')
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Modal :title="t('pack.title', { n: formatCount(entries.length) })" @close="emit('close')">
    <form id="pack-form" class="stack" @submit.prevent="submit">
      <div class="field">
        <label for="pack-name">{{ t('pack.name') }}</label>
        <input id="pack-name" v-model="base" class="input" autocomplete="off" spellcheck="false" />
        <span class="hint">{{ fileName }}</span>
      </div>
      <fieldset class="choice">
        <legend class="label">{{ t('pack.format') }}</legend>
        <label><input v-model="format" type="radio" value="zip" />{{ t('pack.zip') }}</label>
        <label :class="{ disabled: !can7z }" :title="can7z ? '' : t('pack.no7z')"><input v-model="format" type="radio" value="7z" :disabled="!can7z" />{{ t('pack.sevenz') }}</label>
      </fieldset>
      <div class="field">
        <label for="pack-level">{{ t('pack.level') }}</label>
        <select id="pack-level" v-model.number="level" class="select" style="width: auto">
          <option :value="0">{{ t('pack.store') }}</option>
          <option :value="1">{{ t('pack.fast') }}</option>
          <option :value="5">{{ t('pack.normal') }}</option>
          <option :value="9">{{ t('pack.best') }}</option>
        </select>
      </div>
      <p class="hint-text">
        {{ folders ? t('pack.summaryFolders', { size: formatSize(known), n: folders }) : t('pack.summary', { size: formatSize(known) }) }}
        {{ t('pack.hint') }}
      </p>
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="pack-form" :disabled="busy || bad">{{ t('pack.start') }}</button>
    </template>
  </Modal>
</template>
