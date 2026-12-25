<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Copyright (C) 2026 DirHive contributors -->
<script setup lang="ts">
import { computed } from 'vue'
import { t, type Key } from '../i18n'

const props = defineProps<{
  types: string[]
  samples: string[][]
  /** One-based columns to write. Leave out for a read-only preview. */
  selected?: number[]
}>()
const emit = defineEmits<{ change: [columns: number[]] }>()
const checked = computed(() => new Set(props.selected))
const labels = computed(() => props.types.map((type, i) =>
  `${t('structure.column', { n: i + 1 })} · ${t(`structure.type.${type}` as Key)}`))

function toggle(n: number) {
  const now = props.selected
  if (!now) return
  const next = checked.value.has(n) ? now.filter((x) => x !== n) : [...now, n]
  // Keep a custom order chosen with the drop-downs. Otherwise follow the source file.
  if (now.every((x, i) => !i || x > now[i - 1])) next.sort((a, b) => a - b)
  if (next.length) emit('change', next)
}
</script>

<template>
  <div class="table-wrap tt-sample-wrap">
    <table class="table tt-sample" :style="{ '--columns': types.length }">
      <thead><tr>
        <th v-for="(label, i) in labels" :key="i" scope="col">
          <label v-if="selected" class="tt-pick">
            <input type="checkbox" :checked="checked.has(i + 1)" :disabled="checked.size === 1 && checked.has(i + 1)" @change="toggle(i + 1)" />
            {{ label }}
          </label>
          <template v-else>{{ label }}</template>
        </th>
      </tr></thead>
      <tbody><tr v-for="(row, r) in samples" :key="r">
        <td v-for="(cell, i) in row" :key="i" class="ellipsis" :class="{ 'tt-off': selected && !checked.has(i + 1) }">{{ cell }}</td>
      </tr></tbody>
    </table>
  </div>
</template>
