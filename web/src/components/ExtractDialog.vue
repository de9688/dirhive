<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from '../api'
import { isEmpty, isMacJunk, parseRules, selectEntries, words, type RuleSet } from '../archiveRules'
import { formatCount, formatSize } from '../format'
import { errorText, t } from '../i18n'
import type { ArchiveListing, Entry } from '../types'
import Modal from './Modal.vue'
import RulesInput from './RulesInput.vue'

export type Conflict = 'rename' | 'skip' | 'replace'
export interface ExtractOptions {
  intoFolder: boolean; flatten: boolean; skipJunk: boolean; rules: RuleSet | null
  entries: string[]; onConflict: Conflict; trashSource: boolean; password: string; nested: number
}

const props = defineProps<{ locationId: number; entry: Entry; picked?: string[]; action: (options: ExtractOptions) => Promise<void> }>()
const emit = defineEmits<{ close: [] }>()
const intoFolder = ref(true)
const some = ref(false)
const flatten = ref(false)
const skipJunk = ref(true)
const onConflict = ref<Conflict>((localStorage.getItem('dirhive.extract.conflict') as Conflict | null) ?? 'rename')
const trashSource = ref(false)
const password = ref('')
const nestedOn = ref(false)
const nestedLevels = ref(1)
const ticked = computed(() => props.picked ?? [])
const extText = ref('')
const patText = ref('')
const listing = ref<ArchiveListing | null>(null)
const busy = ref(false)
const error = ref('')

const presets = computed(() => [
  { label: t('rules.preset.text'), extensions: ['txt'] },
  { label: t('rules.preset.images'), extensions: ['jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp', 'heic'] },
  { label: t('rules.preset.documents'), extensions: ['pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'csv'] },
  { label: t('rules.preset.videos'), extensions: ['mp4', 'mkv', 'avi', 'mov', 'wmv', 'flv', 'webm'] },
  { label: t('rules.preset.audio'), extensions: ['mp3', 'flac', 'wav', 'm4a', 'aac', 'ogg'] },
])

/** The folder name the server will use (before any "(2)"). */
const stem = computed(() => {
  let name = props.entry.name
  const volume = name.match(/^(.+\.(?:7z|zip|tar|rar))\.\d{3}$/i) ?? name.match(/^(.+)\.part\d+\.rar$/i)
    ?? name.match(/^(.+)\.r\d{2}$/i) ?? name.match(/^(.+)\.z\d{2}$/i)
  if (volume) name = volume[1]
  const ext = ['.tar.gz', '.tar.bz2', '.tar.xz', '.tgz', '.tbz2', '.tbz', '.txz', '.tar', '.zip', '.7z', '.rar']
    .find((e) => name.toLowerCase().endsWith(e) && name.length > e.length)
  return ext ? name.slice(0, -ext.length) : name
})

const rules = computed(() => parseRules(words(extText.value), words(patText.value, true)))
/** The files the rules choose, macOS clutter included. */
const picked = computed(() => {
  if (!listing.value || isEmpty(rules.value)) return []
  const hit = selectEntries(listing.value.entries, rules.value)
  return listing.value.entries.filter((e) => e.kind === 'file' && hit.has(e.path))
})
const chosen = computed(() => (skipJunk.value ? picked.value.filter((e) => !isMacJunk(e.path)) : picked.value))
/** How many macOS clutter files the archive (or, with rules, the choice) has. */
const junkCount = computed(() => {
  if (!listing.value) return 0
  const files = some.value ? picked.value : listing.value.entries.filter((e) => e.kind === 'file')
  return files.filter((e) => isMacJunk(e.path)).length
})
const chosenSize = computed(() => chosen.value.reduce((n, e) => n + e.size, 0))
/** A password is asked for when the archive needs one that was not given in the browser. */
const needsPassword = computed(() => !!listing.value && (listing.value.encrypted || listing.value.encrypted_entries > 0) && !listing.value.unlocked)
const ARCHIVE = /\.(zip|7z|rar|tar|tgz|tbz2?|txz|tar\.(gz|bz2|xz))$/i
/** Archives in the archive, which can be extracted too (shown when the listing is known). */
const innerArchives = computed(() => listing.value ? listing.value.entries.filter((e) => e.kind === 'file' && ARCHIVE.test(e.path)).length : 0)
const canStart = computed(() => !busy.value && (!needsPassword.value || !!password.value)
  && (!some.value || chosen.value.length > 0 || (!listing.value && !isEmpty(rules.value))))

onMounted(async () => {
  try {
    listing.value = await api.get<ArchiveListing>(`/locations/${props.locationId}/archive`, { path: props.entry.path })
  } catch {
    // The preview is only a help; the job reports any problem itself.
  }
})

async function submit() {
  busy.value = true
  error.value = ''
  try {
    localStorage.setItem('dirhive.extract.conflict', onConflict.value)
    await props.action({
      intoFolder: intoFolder.value, flatten: flatten.value, skipJunk: skipJunk.value, rules: some.value && !ticked.value.length ? rules.value : null,
      entries: ticked.value, onConflict: onConflict.value, trashSource: trashSource.value,
      password: needsPassword.value ? password.value : '', nested: nestedOn.value ? nestedLevels.value : 0,
    })
    emit('close')
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Modal :title="t('archive.extractTitle', { name: entry.name })" :wide="some" @close="emit('close')">
    <form id="extract-form" class="stack" @submit.prevent="submit">
      <div v-if="needsPassword" class="field">
        <label for="extract-password">{{ t('archive.passwordNeeded') }}</label>
        <input id="extract-password" v-model="password" class="input" type="password" autocomplete="off" />
      </div>
      <div v-if="ticked.length" class="rule-summary">{{ t('archive.extractingTicked', { n: formatCount(ticked.length) }) }}</div>
      <fieldset v-else class="choice" style="margin-top: 0">
        <legend class="label">{{ t('archive.what') }}</legend>
        <label><input v-model="some" type="radio" :value="false" />{{ t('archive.everything') }}</label>
        <label><input v-model="some" type="radio" :value="true" />{{ t('archive.onlySome') }}</label>
      </fieldset>
      <template v-if="some && !ticked.length">
        <RulesInput v-model:extensions="extText" v-model:patterns="patText" :entries="listing?.entries ?? []" :presets="presets" />
        <div v-if="listing && !isEmpty(rules)" class="rule-summary" :class="{ bad: !chosen.length }">
          {{ chosen.length ? t('archive.willExtract', { n: formatCount(chosen.length), size: formatSize(chosenSize) }) : t('archive.noneMatch') }}
        </div>
        <div v-if="chosen.length" class="rule-preview">
          <div v-for="e in chosen.slice(0, 200)" :key="e.path"><span class="grow">{{ e.path }}</span><span class="muted">{{ formatSize(e.size) }}</span></div>
        </div>
      </template>
      <fieldset class="choice">
        <legend class="label">{{ t('archive.where') }}</legend>
        <label><input v-model="intoFolder" type="radio" :value="true" />{{ t('archive.intoFolder', { name: stem }) }}</label>
        <label><input v-model="intoFolder" type="radio" :value="false" />{{ t('archive.here') }}</label>
      </fieldset>
      <div class="field">
        <label for="extract-conflict">{{ t('archive.conflict') }}</label>
        <select id="extract-conflict" v-model="onConflict" class="select">
          <option value="rename">{{ t('archive.conflictRename') }}</option>
          <option value="skip">{{ t('archive.conflictSkip') }}</option>
          <option value="replace">{{ t('archive.conflictReplace') }}</option>
        </select>
        <span v-if="intoFolder && onConflict !== 'rename'" class="hint">{{ t('archive.conflictMerge', { name: stem }) }}</span>
      </div>
      <label class="option-row"><input v-model="flatten" type="checkbox" />{{ t('archive.flatten') }}</label>
      <label class="option-row">
        <input v-model="skipJunk" type="checkbox" />{{ t('archive.skipJunk') }}
        <span v-if="junkCount" class="muted">{{ t('archive.junkFound', { n: formatCount(junkCount) }) }}</span>
      </label>
      <label v-if="innerArchives || !listing" class="option-row">
        <input v-model="nestedOn" type="checkbox" />{{ t('archive.nested') }}
        <select v-model.number="nestedLevels" class="select select-sm" style="width: auto" :disabled="!nestedOn" :aria-label="t('archive.nestedLevels')">
          <option :value="1">{{ t('archive.levels', { n: 1 }) }}</option>
          <option :value="2">{{ t('archive.levels', { n: 2 }) }}</option>
          <option :value="3">{{ t('archive.levels', { n: 3 }) }}</option>
        </select>
        <span v-if="innerArchives" class="muted">{{ t('archive.innerFound', { n: formatCount(innerArchives) }) }}</span>
      </label>
      <label class="option-row"><input v-model="trashSource" type="checkbox" />{{ t('archive.trashSource') }}</label>
      <p class="hint-text">{{ t('archive.extractHint') }}</p>
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="extract-form" :disabled="!canStart">{{ t('archive.extractStart') }}</button>
    </template>
  </Modal>
</template>
