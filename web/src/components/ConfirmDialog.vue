<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { ref } from 'vue'
import { errorText, t } from '../i18n'
import Modal from './Modal.vue'

const props = defineProps<{
  title: string
  message: string
  hint?: string
  confirmText?: string
  danger?: boolean
  action: () => Promise<void>
}>()
const emit = defineEmits<{ close: [] }>()
const busy = ref(false)
const error = ref('')

async function confirm() {
  busy.value = true
  error.value = ''
  try {
    await props.action()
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
    <p style="margin: 0">{{ props.message }}</p>
    <p v-if="props.hint" class="muted" style="margin: 0">{{ props.hint }}</p>
    <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    <template #footer>
      <button class="btn" type="button" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button class="btn" :class="props.danger ? 'btn-danger' : 'btn-primary'" type="button" :disabled="busy" @click="confirm">
        {{ props.confirmText ?? t('common.confirm') }}
      </button>
    </template>
  </Modal>
</template>
