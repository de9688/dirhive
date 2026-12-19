<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Renames several items of one folder: the new names are worked out here, shown before
     anything happens, and sent together (the server handles swaps such as a <-> b). -->
<script setup lang="ts">
import { computed, ref } from 'vue'
import { api } from '../api'
import { errorText, t } from '../i18n'
import type { Entry, OpResult } from '../types'
import Icon from './Icon.vue'
import Modal from './Modal.vue'

type Mode = 'replace' | 'add' | 'number' | 'case'
type Problem = 'duplicate' | 'taken' | 'invalid' | 'tooLong' | null

const props = defineProps<{ locationId: number; entries: Entry[]; siblings: string[] }>()
const emit = defineEmits<{ close: []; done: [results: OpResult[]] }>()

const mode = ref<Mode>((localStorage.getItem('dirhive.rename.mode') as Mode | null) ?? 'replace')
const find = ref('')
const replaceWith = ref('')
const regex = ref(false)
const matchCase = ref(false)
const prefix = ref('')
const suffix = ref('')
const template = ref('{name} {n}')
const start = ref(1)
const digits = ref(2)
const letterCase = ref<'lower' | 'upper' | 'title'>('lower')
const includeExt = ref(false)
const busy = ref(false)
const error = ref('')

function setMode(next: Mode) {
  mode.value = next
  localStorage.setItem('dirhive.rename.mode', next)
}

/** The name without its extension, and the extension with its dot (folders have none). */
function split(entry: Entry): [string, string] {
  if (entry.kind === 'dir') return [entry.name, '']
  const dot = entry.name.lastIndexOf('.')
  return dot > 0 ? [entry.name.slice(0, dot), entry.name.slice(dot)] : [entry.name, '']
}

const pattern = computed<RegExp | null | 'bad'>(() => {
  if (mode.value !== 'replace' || !find.value) return null
  const flags = matchCase.value ? 'gu' : 'giu'
  try {
    return regex.value ? new RegExp(find.value, flags) : new RegExp(find.value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), flags)
  } catch {
    return 'bad'
  }
})

function titleCase(text: string): string {
  return text.toLowerCase().replace(/(^|[\s_\-.(])(\p{L})/gu, (_, before: string, letter: string) => before + letter.toUpperCase())
}

function renamed(entry: Entry, index: number): string {
  const [stem, ext] = split(entry)
  const part = includeExt.value ? entry.name : stem
  let out = part
  if (mode.value === 'replace') {
    const re = pattern.value
    if (re instanceof RegExp) out = regex.value ? part.replace(re, replaceWith.value) : part.replace(re, () => replaceWith.value)
  } else if (mode.value === 'add') {
    out = prefix.value + part + suffix.value
  } else if (mode.value === 'number') {
    const n = String(Math.max(0, Math.floor(start.value || 0)) + index).padStart(Math.min(Math.max(digits.value || 1, 1), 9), '0')
    out = template.value.split('{name}').join(part).split('{n}').join(n)
  } else {
    out = letterCase.value === 'lower' ? part.toLowerCase() : letterCase.value === 'upper' ? part.toUpperCase() : titleCase(part)
  }
  // Spaces left at either end of the name part go ("Holiday 01.jpg" minus the digits is "Holiday.jpg").
  return includeExt.value ? out.trim() : out.trim() + ext
}

const rows = computed(() => {
  const list = props.entries.map((entry, index) => ({ entry, to: renamed(entry, index), problem: null as Problem }))
  const moving = new Set(list.filter((r) => r.to !== r.entry.name).map((r) => r.entry.name))
  // Names in the folder that will still be there: everything not selected, and selected
  // items whose name stays the same.
  const staying = new Set(props.siblings.filter((n) => !moving.has(n)))
  const count = new Map<string, number>()
  for (const r of list) count.set(r.to, (count.get(r.to) ?? 0) + 1)
  for (const r of list) {
    if (r.to === r.entry.name) continue
    if (!r.to || r.to === '.' || r.to === '..' || r.to.includes('/') || r.to.includes('\0')) r.problem = 'invalid'
    else if (new TextEncoder().encode(r.to).length > 255) r.problem = 'tooLong'
    else if ((count.get(r.to) ?? 0) > 1) r.problem = 'duplicate'
    else if (staying.has(r.to)) r.problem = 'taken'
  }
  return list
})
const changing = computed(() => rows.value.filter((r) => r.to !== r.entry.name))
const problems = computed(() => rows.value.filter((r) => r.problem).length)

async function submit() {
  if (!changing.value.length || problems.value || pattern.value === 'bad') return
  busy.value = true
  error.value = ''
  try {
    const result = await api.post<{ results: OpResult[] }>(`/locations/${props.locationId}/rename-batch`, {
      items: changing.value.map((r) => ({ path: r.entry.path, name: r.to })),
    })
    emit('done', result.results)
    emit('close')
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Modal :title="t('rename.title', { n: entries.length })" wide @close="emit('close')">
    <div class="segmented rename-modes" role="tablist">
      <button v-for="m in (['replace', 'add', 'number', 'case'] as Mode[])" :key="m" type="button" class="btn btn-sm" :class="{ active: mode === m }" role="tab" :aria-selected="mode === m" @click="setMode(m)">
        {{ t(`rename.mode.${m}`) }}
      </button>
    </div>

    <form id="rename-form" class="stack" style="gap: 12px" @submit.prevent="submit">
      <template v-if="mode === 'replace'">
        <div class="rename-pair">
          <div class="field"><label for="rn-find">{{ t('rename.find') }}</label><input id="rn-find" v-model="find" class="input" autocomplete="off" /></div>
          <div class="field"><label for="rn-with">{{ t('rename.replaceWith') }}</label><input id="rn-with" v-model="replaceWith" class="input" autocomplete="off" /></div>
        </div>
        <div class="row" style="gap: 16px; flex-wrap: wrap">
          <label class="check"><input v-model="matchCase" type="checkbox" />{{ t('rename.matchCase') }}</label>
          <label class="check"><input v-model="regex" type="checkbox" />{{ t('rename.regex') }}</label>
        </div>
        <div v-if="pattern === 'bad'" class="error-text">{{ t('rename.badPattern') }}</div>
      </template>
      <div v-else-if="mode === 'add'" class="rename-pair">
        <div class="field"><label for="rn-prefix">{{ t('rename.prefix') }}</label><input id="rn-prefix" v-model="prefix" class="input" autocomplete="off" /></div>
        <div class="field"><label for="rn-suffix">{{ t('rename.suffix') }}</label><input id="rn-suffix" v-model="suffix" class="input" autocomplete="off" /></div>
      </div>
      <template v-else-if="mode === 'number'">
        <div class="field">
          <label for="rn-template">{{ t('rename.template') }}</label>
          <input id="rn-template" v-model="template" class="input" autocomplete="off" />
          <span class="hint">{{ t('rename.templateHint') }}</span>
        </div>
        <div class="rename-pair">
          <div class="field"><label for="rn-start">{{ t('rename.start') }}</label><input id="rn-start" v-model.number="start" class="input" type="number" min="0" /></div>
          <div class="field"><label for="rn-digits">{{ t('rename.digits') }}</label><input id="rn-digits" v-model.number="digits" class="input" type="number" min="1" max="9" /></div>
        </div>
      </template>
      <div v-else class="segmented" role="group">
        <button v-for="c in (['lower', 'upper', 'title'] as const)" :key="c" type="button" class="btn btn-sm" :class="{ active: letterCase === c }" @click="letterCase = c">
          {{ t(`rename.case.${c}`) }}
        </button>
      </div>
      <label class="check"><input v-model="includeExt" type="checkbox" />{{ t('rename.includeExt') }}</label>
    </form>

    <div class="rename-preview">
      <table class="table">
        <thead><tr><th>{{ t('rename.now') }}</th><th></th><th>{{ t('rename.after') }}</th></tr></thead>
        <tbody>
          <tr v-for="r in rows" :key="r.entry.path">
            <td class="rename-name" :title="r.entry.name">{{ r.entry.name }}</td>
            <td class="faint" style="width: 20px"><Icon name="right" :size="14" /></td>
            <td class="rename-name" :class="{ faint: r.to === r.entry.name, 'error-text': r.problem }" :title="r.to">
              {{ r.to === r.entry.name ? t('rename.unchanged') : r.to || '—' }}
              <span v-if="r.problem" class="badge bad">{{ t(`rename.problem.${r.problem}`) }}</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="error" class="error-text" role="alert">{{ error }}</div>

    <template #footer>
      <span v-if="problems" class="error-text grow" style="align-self: center">{{ t('rename.problems', { n: problems }) }}</span>
      <button class="btn" type="button" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="rename-form" :disabled="busy || !changing.length || !!problems || pattern === 'bad'">
        {{ t('rename.submit', { n: changing.length }) }}
      </button>
    </template>
  </Modal>
</template>
