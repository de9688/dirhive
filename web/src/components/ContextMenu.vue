<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- A menu at the pointer, for a right click (or the menu key) on a file or folder: what can be
     done to the items chosen. Closes on a click elsewhere, Escape, Tab, scrolling or resizing;
     the arrow keys, Home and End move between its items. -->
<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import Icon from './Icon.vue'

export interface MenuItem {
  key: string
  label: string
  icon?: string
  danger?: boolean
  disabled?: boolean
  /** A line between groups; its label is not shown. */
  divider?: boolean
}

const props = defineProps<{ x: number; y: number; items: MenuItem[]; label: string; heading?: string }>()
const emit = defineEmits<{ pick: [key: string]; close: [] }>()
const root = ref<HTMLElement | null>(null)
const pos = ref({ left: props.x, top: props.y })
const MARGIN = 8
let before: HTMLElement | null = null

function buttons(): HTMLButtonElement[] {
  return [...(root.value?.querySelectorAll<HTMLButtonElement>('button:not(:disabled)') ?? [])]
}

function close() {
  emit('close')
}

function outside(event: Event) {
  if (root.value && !root.value.contains(event.target as Node)) close()
}

function onScroll(event: Event) {
  if (!root.value?.contains(event.target as Node)) close()
}

// In the capture phase, so that Escape and the arrows do not also reach the page's own keys.
function onKey(event: KeyboardEvent) {
  if (event.key === 'Escape' || event.key === 'Tab') {
    event.preventDefault()
    event.stopPropagation()
    close()
    return
  }
  if (['Shift', 'Control', 'Alt', 'Meta'].includes(event.key)) return
  const list = buttons()
  const at = list.indexOf(document.activeElement as HTMLButtonElement)
  let next = -1
  if (event.key === 'ArrowDown') next = (at + 1) % list.length
  else if (event.key === 'ArrowUp') next = at <= 0 ? list.length - 1 : at - 1
  else if (event.key === 'Home') next = 0
  else if (event.key === 'End') next = list.length - 1
  else if (root.value?.contains(event.target as Node) && (event.key === 'Enter' || event.key === ' ')) {
    event.stopPropagation() // the button's own click picks it
    return
  } else {
    // Any other key is for the page (Delete, F2...): the menu goes, the key does its own thing.
    close()
    return
  }
  event.preventDefault()
  event.stopPropagation()
  if (list.length) list[next].focus()
}

onMounted(async () => {
  before = document.activeElement as HTMLElement | null
  await nextTick()
  const el = root.value
  if (el) {
    // Kept inside the window: to the left of the pointer near the right edge, above it near the bottom.
    const { width, height } = el.getBoundingClientRect()
    const left = props.x + width > window.innerWidth - MARGIN ? Math.max(MARGIN, props.x - width) : props.x
    const top = props.y + height > window.innerHeight - MARGIN ? Math.max(MARGIN, props.y - height) : props.y
    pos.value = { left, top }
    buttons()[0]?.focus({ preventScroll: true })
  }
  document.addEventListener('mousedown', outside, true)
  document.addEventListener('touchstart', outside, true)
  document.addEventListener('keydown', onKey, true)
  document.addEventListener('scroll', onScroll, true)
  window.addEventListener('resize', close)
  window.addEventListener('blur', close)
})

onBeforeUnmount(() => {
  document.removeEventListener('mousedown', outside, true)
  document.removeEventListener('touchstart', outside, true)
  document.removeEventListener('keydown', onKey, true)
  document.removeEventListener('scroll', onScroll, true)
  window.removeEventListener('resize', close)
  window.removeEventListener('blur', close)
  // Back to where the keyboard was, unless the user has gone somewhere else meanwhile.
  if (root.value?.contains(document.activeElement) && before?.isConnected) before.focus({ preventScroll: true })
})
</script>

<template>
  <Teleport to="body">
    <div
      ref="root"
      class="ctx-menu"
      role="menu"
      :aria-label="label"
      :style="{ left: `${pos.left}px`, top: `${pos.top}px` }"
      @contextmenu.prevent
    >
      <div v-if="heading" class="ctx-head">{{ heading }}</div>
      <template v-for="item in items" :key="item.key">
        <div v-if="item.divider" class="ctx-sep" role="separator" />
        <button
          v-else
          type="button"
          role="menuitem"
          class="ctx-item"
          :class="{ danger: item.danger }"
          :disabled="item.disabled"
          @click="emit('pick', item.key)"
        >
          <Icon v-if="item.icon" :name="item.icon" :size="15" />
          <span>{{ item.label }}</span>
        </button>
      </template>
    </div>
  </Teleport>
</template>
