<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Merge text files (and the text files in folders) into a new one, removing repeated
     lines; with one file, remove its repeated lines into a new file. -->
<script setup lang="ts">
import { computed, ref } from 'vue'
import { words } from '../archiveRules'
import { formatCount } from '../format'
import { errorText, t } from '../i18n'
import type { Entry } from '../types'
import Modal from './Modal.vue'

export interface MergeOptions {
  name: string
  recursive: boolean
  extensions: string[]
  dedupe: boolean
  ignore_case: boolean
  trim: boolean
  drop_empty: boolean
  headers: boolean
  newline: 'lf' | 'crlf'
}

const props = defineProps<{ entries: Entry[]; action: (options: MergeOptions) => Promise<void> }>()
const emit = defineEmits<{ close: [] }>()

const saved = JSON.parse(localStorage.getItem('dirhive.merge') ?? '{}') as Partial<MergeOptions>
const folders = computed(() => props.entries.filter((e) => e.kind === 'dir'))
const single = computed(() => (props.entries.length === 1 && props.entries[0].kind === 'file' ? props.entries[0] : null))

function defaultName(): string {
  if (single.value) {
    const name = single.value.name
    const dot = name.lastIndexOf('.')
    return t('merge.dedupedName', { name: dot > 0 ? name.slice(0, dot) : name })
  }
  return t('merge.mergedName')
}

const name = ref(defaultName())
const recursive = ref(saved.recursive ?? true)
const extText = ref((saved.extensions ?? ['txt']).join(' '))
const dedupe = ref(saved.dedupe ?? true)
const ignoreCase = ref(saved.ignore_case ?? false)
const trim = ref(saved.trim ?? false)
const dropEmpty = ref(saved.drop_empty ?? false)
const headers = ref(saved.headers ?? false)
const newline = ref<'lf' | 'crlf'>(saved.newline ?? 'lf')
const busy = ref(false)
const error = ref('')

const nameProblem = computed(() => {
  const n = name.value.trim()
  return !n || n.includes('/') || n === '.' || n === '..'
})

async function submit() {
  busy.value = true
  error.value = ''
  const options: MergeOptions = {
    name: name.value.trim(), recursive: recursive.value, extensions: words(extText.value).length ? words(extText.value) : ['txt'],
    dedupe: dedupe.value, ignore_case: ignoreCase.value, trim: trim.value, drop_empty: dropEmpty.value,
    headers: headers.value, newline: newline.value,
  }
  const remembered: Partial<MergeOptions> = { ...options }
  delete remembered.name
  localStorage.setItem('dirhive.merge', JSON.stringify(remembered))
  try {
    await props.action(options)
    emit('close')
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Modal :title="single ? t('merge.titleOne', { name: single.name }) : t('merge.title', { n: formatCount(entries.length) })" @close="emit('close')">
    <form id="merge-form" class="stack" @submit.prevent="submit">
      <div class="field">
        <label for="merge-name">{{ t('merge.name') }}</label>
        <input id="merge-name" v-model="name" class="input" autocomplete="off" spellcheck="false" />
      </div>
      <template v-if="folders.length">
        <div class="field">
          <label for="merge-ext">{{ t('merge.extensions') }}</label>
          <input id="merge-ext" v-model="extText" class="input" placeholder="txt" autocomplete="off" spellcheck="false" />
          <span class="hint">{{ t('merge.extensionsHint') }}</span>
        </div>
        <label class="option-row"><input v-model="recursive" type="checkbox" />{{ t('merge.recursive') }}</label>
      </template>
      <label class="option-row"><input v-model="dedupe" type="checkbox" />{{ t('merge.dedupe') }}</label>
      <label class="option-row" :style="{ opacity: dedupe ? 1 : 0.5 }"><input v-model="ignoreCase" type="checkbox" :disabled="!dedupe" />{{ t('merge.ignoreCase') }}</label>
      <label class="option-row"><input v-model="trim" type="checkbox" />{{ t('merge.trim') }}</label>
      <label class="option-row"><input v-model="dropEmpty" type="checkbox" />{{ t('merge.dropEmpty') }}</label>
      <label v-if="!single" class="option-row"><input v-model="headers" type="checkbox" />{{ t('merge.headers') }}</label>
      <div class="field">
        <label for="merge-newline">{{ t('merge.newline') }}</label>
        <select id="merge-newline" v-model="newline" class="select" style="width: auto">
          <option value="lf">{{ t('merge.lf') }}</option>
          <option value="crlf">{{ t('merge.crlf') }}</option>
        </select>
      </div>
      <p class="hint-text">{{ t('merge.hint') }}</p>
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="merge-form" :disabled="busy || nameProblem">{{ t('merge.start') }}</button>
    </template>
  </Modal>
</template>
