<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Add the chosen files and folders to an archive in the same folder (a background job
     writes a new archive; the original goes to the trash). -->
<script setup lang="ts">
import { computed, ref } from 'vue'
import { formatCount } from '../format'
import { errorText, t } from '../i18n'
import type { Entry } from '../types'
import Modal from './Modal.vue'

export interface AddOptions { archive: Entry; addTo: string; onConflict: 'replace' | 'skip' }

const props = defineProps<{ entries: Entry[]; archives: Entry[]; action: (options: AddOptions) => Promise<void> }>()
const emit = defineEmits<{ close: [] }>()

const choices = computed(() => props.archives.filter((a) => !props.entries.some((e) => e.path === a.path)))
const target = ref<string>(choices.value[0]?.path ?? '')
const addTo = ref('')
const onConflict = ref<'replace' | 'skip'>('replace')
const busy = ref(false)
const error = ref('')
const badFolder = computed(() => addTo.value.split('/').some((p) => p === '..'))

async function submit() {
  const archive = choices.value.find((a) => a.path === target.value)
  if (!archive) return
  busy.value = true
  error.value = ''
  try {
    await props.action({ archive, addTo: addTo.value.trim().replace(/^\/+|\/+$/g, ''), onConflict: onConflict.value })
    emit('close')
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Modal :title="t('addArchive.title', { n: formatCount(entries.length) })" @close="emit('close')">
    <form id="add-archive-form" class="stack" @submit.prevent="submit">
      <p v-if="!choices.length" class="muted" style="margin: 0">{{ t('addArchive.none') }}</p>
      <template v-else>
        <div class="field">
          <label for="add-archive">{{ t('addArchive.archive') }}</label>
          <select id="add-archive" v-model="target" class="select">
            <option v-for="a in choices" :key="a.path" :value="a.path">{{ a.name }}</option>
          </select>
        </div>
        <div class="field">
          <label for="add-archive-folder">{{ t('addArchive.folder') }}</label>
          <input id="add-archive-folder" v-model="addTo" class="input" autocomplete="off" spellcheck="false" :placeholder="t('addArchive.top')" />
        </div>
        <div class="field">
          <label for="add-archive-conflict">{{ t('archive.conflict') }}</label>
          <select id="add-archive-conflict" v-model="onConflict" class="select">
            <option value="replace">{{ t('addArchive.replace') }}</option>
            <option value="skip">{{ t('archive.conflictSkip') }}</option>
          </select>
        </div>
        <p class="hint-text">{{ t('addArchive.hint') }}</p>
      </template>
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="add-archive-form" :disabled="busy || !choices.length || badFolder">{{ t('addArchive.start') }}</button>
    </template>
  </Modal>
</template>
