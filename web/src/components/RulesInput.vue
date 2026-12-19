<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- The rules that choose entries of an archive: extensions, name patterns, quick picks and
     the extensions the archive actually holds. -->
<script setup lang="ts">
import { computed } from 'vue'
import { cleanPath, words } from '../archiveRules'
import { formatCount } from '../format'
import { t } from '../i18n'
import type { ArchiveEntry } from '../types'

export interface Preset { label: string; extensions?: string[]; patterns?: string[] }

const props = defineProps<{ entries: ArchiveEntry[]; presets: Preset[] }>()
const extensions = defineModel<string>('extensions', { required: true })
const patterns = defineModel<string>('patterns', { required: true })

/** The commonest extensions in the archive, to pick with a click. */
const found = computed(() => {
  const counts = new Map<string, number>()
  for (const e of props.entries) {
    if (e.kind !== 'file') continue
    const name = cleanPath(e.path).split('/').pop() ?? ''
    const dot = name.lastIndexOf('.')
    if (dot <= 0 || dot === name.length - 1) continue
    const ext = name.slice(dot + 1).toLowerCase()
    if (ext.length <= 10) counts.set(ext, (counts.get(ext) ?? 0) + 1)
  }
  return [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).slice(0, 16)
})

function add(target: 'extensions' | 'patterns', items: string[]) {
  const model = target === 'extensions' ? extensions : patterns
  const have = words(model.value, target === 'patterns')
  const more = items.filter((x) => !have.some((h) => h.toLowerCase() === x.toLowerCase()))
  if (!more.length) return
  model.value = [...have, ...more].join(target === 'patterns' ? '\n' : ' ')
}

function usePreset(p: Preset) {
  if (p.extensions) add('extensions', p.extensions)
  if (p.patterns) add('patterns', p.patterns)
}
</script>

<template>
  <div class="stack rules-input">
    <div class="field">
      <label for="rule-ext">{{ t('rules.extensions') }}</label>
      <input id="rule-ext" v-model="extensions" class="input" :placeholder="t('rules.extensionsPlaceholder')" autocomplete="off" spellcheck="false" />
    </div>
    <div class="field">
      <label for="rule-pat">{{ t('rules.patterns') }}</label>
      <textarea id="rule-pat" v-model="patterns" class="input rules-text" rows="3" :placeholder="t('rules.patternsPlaceholder')" spellcheck="false" />
      <span class="hint">{{ t('rules.patternsHint') }}</span>
    </div>
    <div v-if="presets.length" class="rules-chips">
      <span class="label">{{ t('rules.quick') }}</span>
      <button v-for="p in presets" :key="p.label" type="button" class="chip chip-btn" @click="usePreset(p)">{{ p.label }}</button>
    </div>
    <div v-if="found.length" class="rules-chips">
      <span class="label">{{ t('rules.inArchive') }}</span>
      <button v-for="[ext, n] in found" :key="ext" type="button" class="chip chip-btn" @click="add('extensions', [ext])">
        <strong>{{ ext }}</strong> {{ formatCount(n) }}
      </button>
    </div>
  </div>
</template>
