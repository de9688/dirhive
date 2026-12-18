<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { nextTick, onMounted, ref } from 'vue'
import { errorText, t } from '../i18n'
import Modal from './Modal.vue'

// Ask for one line of text, run the action, and close only if it worked.
const props = defineProps<{
  title: string
  label: string
  initial?: string
  submitText?: string
  selectStem?: boolean
  action: (value: string) => Promise<void>
}>()
const emit = defineEmits<{ close: [] }>()
const value = ref(props.initial ?? '')
const busy = ref(false)
const error = ref('')
const input = ref<HTMLInputElement | null>(null)

onMounted(async () => {
  await nextTick()
  if (props.selectStem && input.value) {
    // Select the name without its extension, as file managers do on rename.
    const dot = value.value.lastIndexOf('.')
    input.value.setSelectionRange(0, dot > 0 ? dot : value.value.length)
  }
})

async function submit() {
  busy.value = true
  error.value = ''
  try {
    await props.action(value.value.trim())
    emit('close')
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Modal :title="props.title" @close="emit('close')">
    <form id="prompt-form" class="field" @submit.prevent="submit">
      <label for="prompt-input">{{ props.label }}</label>
      <input id="prompt-input" ref="input" v-model="value" class="input" autocomplete="off" required />
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="prompt-form" :disabled="busy || !value.trim()">
        {{ props.submitText ?? t('common.save') }}
      </button>
    </template>
  </Modal>
</template>
