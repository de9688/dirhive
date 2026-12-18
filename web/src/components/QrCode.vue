<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- A QR code drawn from the server's rows of "1" (dark) and "0", with its quiet zone. -->
<script setup lang="ts">
import { computed } from 'vue'

const props = withDefaults(defineProps<{ rows: string[]; size?: number; label?: string }>(), { size: 200, label: '' })
const QUIET = 4

const path = computed(() => {
  const parts: string[] = []
  props.rows.forEach((row, y) => {
    for (let x = 0; x < row.length; x++) if (row[x] === '1') parts.push(`M${x} ${y}h1v1h-1z`)
  })
  return parts.join('')
})
const box = computed(() => (props.rows[0]?.length ?? 0) + QUIET * 2)
</script>

<template>
  <svg
    class="qr"
    :width="size"
    :height="size"
    :viewBox="`${-QUIET} ${-QUIET} ${box} ${box}`"
    shape-rendering="crispEdges"
    role="img"
    :aria-label="label"
  >
    <rect :x="-QUIET" :y="-QUIET" :width="box" :height="box" fill="#fff" />
    <path :d="path" fill="#000" />
  </svg>
</template>
