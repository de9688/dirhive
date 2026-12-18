<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { computed, ref } from 'vue'
import { errorText, t } from '../i18n'
import type { Entry } from '../types'
import Modal from './Modal.vue'

const props = defineProps<{ entry: Entry; action: (intoFolder: boolean) => Promise<void> }>()
const emit = defineEmits<{ close: [] }>()
const intoFolder = ref(true)
const busy = ref(false)
const error = ref('')

/** The folder name the server will use (before any "(2)"). */
const stem = computed(() => {
  let name = props.entry.name
  const volume = name.match(/^(.+\.(?:7z|zip|tar|rar))\.\d{3}$/i) ?? name.match(/^(.+)\.part\d+\.rar$/i)
    ?? name.match(/^(.+)\.r\d{2}$/i) ?? name.match(/^(.+)\.z\d{2}$/i)
  if (volume) name = volume[1]
  const ext = ['.tar.gz', '.tar.bz2', '.tar.xz', '.tgz', '.tbz2', '.tbz', '.txz', '.tar', '.zip', '.7z', '.rar']
    .find((e) => name.toLowerCase().endsWith(e) && name.length > e.length)
  return ext ? name.slice(0, -ext.length) : name
})

async function submit() {
  busy.value = true
  error.value = ''
  try {
    await props.action(intoFolder.value)
    emit('close')
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Modal :title="t('archive.extractTitle', { name: entry.name })" @close="emit('close')">
    <form id="extract-form" class="stack" @submit.prevent="submit">
      <label class="choice"><input v-model="intoFolder" type="radio" :value="true" />{{ t('archive.intoFolder', { name: stem }) }}</label>
      <label class="choice"><input v-model="intoFolder" type="radio" :value="false" />{{ t('archive.here') }}</label>
      <p class="hint-text">{{ t('archive.extractHint') }}</p>
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="extract-form" :disabled="busy">{{ t('archive.extractStart') }}</button>
    </template>
  </Modal>
</template>
