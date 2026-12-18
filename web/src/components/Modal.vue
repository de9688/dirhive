<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import Icon from './Icon.vue'

const props = defineProps<{ title: string; wide?: boolean }>()
const emit = defineEmits<{ close: [] }>()
const box = ref<HTMLElement | null>(null)

function onKey(event: KeyboardEvent) {
  if (event.key === 'Escape') emit('close')
}

onMounted(async () => {
  document.addEventListener('keydown', onKey)
  await nextTick()
  box.value?.querySelector<HTMLElement>('input:not([type=checkbox]), select, textarea, .btn-primary')?.focus()
})
onBeforeUnmount(() => document.removeEventListener('keydown', onKey))
</script>

<template>
  <div class="overlay" @mousedown.self="emit('close')">
    <div ref="box" class="dialog" :class="{ wide: props.wide }" role="dialog" aria-modal="true" :aria-label="props.title">
      <div class="dialog-head">
        <span class="grow">{{ props.title }}</span>
        <button class="btn btn-ghost btn-sm icon-btn" type="button" @click="emit('close')"><Icon name="x" :size="16" /></button>
      </div>
      <div class="dialog-body"><slot /></div>
      <div v-if="$slots.footer" class="dialog-foot"><slot name="footer" /></div>
    </div>
  </div>
</template>
