<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- A labeled button opening a list of tools in groups, each with a line saying what it does
     (or why it cannot be used with what is chosen). -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import Icon from './Icon.vue'

export interface ToolItem { key: string; label: string; desc: string; group?: string; disabled?: string }

const props = defineProps<{ label: string; items: ToolItem[]; icon?: string; small?: boolean }>()
const emit = defineEmits<{ pick: [key: string] }>()
const open = ref(false)
const root = ref<HTMLElement | null>(null)
const groups = computed(() => [...new Set(props.items.map((i) => i.group ?? ''))])

function outside(event: MouseEvent) {
  if (root.value && !root.value.contains(event.target as Node)) open.value = false
}
function key(event: KeyboardEvent) {
  if (event.key === 'Escape' && open.value) {
    open.value = false
    event.stopPropagation()
  }
}
onMounted(() => {
  document.addEventListener('mousedown', outside)
  document.addEventListener('keydown', key, true)
})
onBeforeUnmount(() => {
  document.removeEventListener('mousedown', outside)
  document.removeEventListener('keydown', key, true)
})

function pick(item: ToolItem) {
  if (item.disabled) return
  open.value = false
  emit('pick', item.key)
}
</script>

<template>
  <div ref="root" class="tools-menu">
    <button type="button" class="btn" :class="{ 'btn-sm': small, active: open }" aria-haspopup="menu" :aria-expanded="open" @click="open = !open">
      <Icon v-if="icon" :name="icon" :size="small ? 15 : 17" />{{ label }}<Icon name="down" :size="13" />
    </button>
    <div v-if="open" class="tools-pop" role="menu">
      <template v-for="g in groups" :key="g">
        <div v-if="g" class="tools-group">{{ g }}</div>
        <button
          v-for="item in items.filter((i) => (i.group ?? '') === g)"
          :key="item.key"
          type="button"
          role="menuitem"
          class="tools-item"
          :aria-disabled="!!item.disabled"
          :class="{ disabled: !!item.disabled }"
          @click="pick(item)"
        >
          <span class="tools-label">{{ item.label }}</span>
          <span class="tools-desc">{{ item.disabled || item.desc }}</span>
        </button>
      </template>
    </div>
  </div>
</template>
