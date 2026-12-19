<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Remove files from an archive: choose them by rules, see what goes and what stays, then
     a background job writes a new archive (the original goes to the trash). -->
<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from '../api'
import { isEmpty, parseRules, selectEntries, words, type RuleSet } from '../archiveRules'
import { formatCount, formatSize } from '../format'
import { errorText, t } from '../i18n'
import type { ArchiveListing, Entry } from '../types'
import Modal from './Modal.vue'
import RulesInput from './RulesInput.vue'

export interface CleanOptions { rules: RuleSet; replace: boolean; convertTo: '7z' | 'zip' }

const props = defineProps<{ locationId: number; entry: Entry; action: (options: CleanOptions) => Promise<void> }>()
const emit = defineEmits<{ close: [] }>()
const extText = ref('')
const patText = ref('')
const replace = ref(true)
const convertTo = ref<'7z' | 'zip'>('7z')
const listing = ref<ArchiveListing | null>(null)
const loadError = ref('')
const busy = ref(false)
const error = ref('')

const presets = computed(() => [
  { label: t('rules.preset.ads'), extensions: ['url', 'lnk', 'webloc', 'html', 'htm', 'mht'] },
  { label: t('rules.preset.junk'), patterns: ['__MACOSX', '.DS_Store', 'Thumbs.db', 'desktop.ini', '._*'] },
  { label: t('rules.preset.text'), extensions: ['txt'] },
  { label: t('rules.preset.images'), extensions: ['jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp'] },
  { label: t('rules.preset.videos'), extensions: ['mp4', 'mkv', 'avi', 'mov', 'wmv', 'flv'] },
])

const rules = computed(() => parseRules(words(extText.value), words(patText.value, true)))
const picked = computed(() => (listing.value && !isEmpty(rules.value) ? selectEntries(listing.value.entries, rules.value) : new Set<string>()))
const removed = computed(() => listing.value?.entries.filter((e) => e.kind === 'file' && picked.value.has(e.path)) ?? [])
const removedSize = computed(() => removed.value.reduce((n, e) => n + e.size, 0))
const left = computed(() => (listing.value?.entries.filter((e) => e.kind === 'file').length ?? 0) - removed.value.length)
const blocked = computed(() => !!listing.value && (listing.value.encrypted || listing.value.encrypted_entries > 0))
/** RAR and split archives cannot be changed, only made again as 7z or zip. */
const converts = computed(() => !!listing.value && (listing.value.format === 'rar' || listing.value.volumes.length > 1
  || /\.\d{3}$/.test(listing.value.volumes[0] ?? '')))
const canStart = computed(() => !busy.value && !!listing.value && !blocked.value && picked.value.size > 0 && left.value > 0)

onMounted(async () => {
  try {
    listing.value = await api.get<ArchiveListing>(`/locations/${props.locationId}/archive`, { path: props.entry.path })
  } catch (e) {
    loadError.value = errorText(e)
  }
})

async function submit() {
  busy.value = true
  error.value = ''
  try {
    await props.action({ rules: rules.value, replace: replace.value, convertTo: convertTo.value })
    emit('close')
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Modal :title="t('clean.title', { name: entry.name })" wide @close="emit('close')">
    <form id="clean-form" class="stack" @submit.prevent="submit">
      <div v-if="loadError" class="error-text" role="alert">{{ loadError }}</div>
      <div v-else-if="!listing" class="muted">{{ t('archive.reading') }}</div>
      <div v-else-if="blocked" class="error-text">{{ t('clean.encrypted') }}</div>
      <template v-else>
        <p class="hint-text" style="margin-top: 0">{{ t('clean.intro') }}</p>
        <RulesInput v-model:extensions="extText" v-model:patterns="patText" :entries="listing.entries" :presets="presets" />
        <div v-if="!isEmpty(rules)" class="rule-summary" :class="{ bad: !picked.size || left <= 0 }">
          <template v-if="!picked.size">{{ t('archive.noneMatch') }}</template>
          <template v-else-if="left <= 0">{{ t('clean.nothingLeft') }}</template>
          <template v-else>{{ t('clean.willRemove', { n: formatCount(removed.length), size: formatSize(removedSize), left: formatCount(left) }) }}</template>
        </div>
        <div v-if="removed.length" class="rule-preview">
          <div v-for="e in removed.slice(0, 300)" :key="e.path"><span class="grow">{{ e.path }}</span><span class="muted">{{ formatSize(e.size) }}</span></div>
          <div v-if="removed.length > 300" class="muted">{{ t('clean.more', { n: formatCount(removed.length - 300) }) }}</div>
        </div>
        <fieldset class="choice">
          <legend class="label">{{ t('clean.result') }}</legend>
          <label><input v-model="replace" type="radio" :value="true" />{{ t('clean.replace') }}</label>
          <label><input v-model="replace" type="radio" :value="false" />{{ t('clean.keep') }}</label>
        </fieldset>
        <div v-if="converts" class="field">
          <label for="clean-format">{{ t('clean.convert') }}</label>
          <select id="clean-format" v-model="convertTo" class="select" style="width: auto">
            <option value="7z">7z</option>
            <option value="zip">zip</option>
          </select>
          <span class="hint">{{ t('clean.convertHint') }}</span>
        </div>
        <p class="hint-text">{{ t('clean.hint') }}</p>
      </template>
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button class="btn btn-danger" type="submit" form="clean-form" :disabled="!canStart">{{ t('clean.start') }}</button>
    </template>
  </Modal>
</template>
