<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Pack an archive again: as 7z or zip, with its password kept, changed or taken away,
     split into volumes, or with only the files that can still be read (a damaged one). -->
<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from '../api'
import { formatSize } from '../format'
import { errorText, t } from '../i18n'
import type { ArchiveListing, Entry } from '../types'
import Modal from './Modal.vue'

const props = defineProps<{
  locationId: number
  entry: Entry
  action: (body: Record<string, unknown>) => Promise<void>
}>()
const emit = defineEmits<{ close: [] }>()

const listing = ref<ArchiveListing | null>(null)
const unreadable = ref(false)
const loading = ref(true)
onMounted(async () => {
  try {
    listing.value = await api.get<ArchiveListing>(`/locations/${props.locationId}/archive`, { path: props.entry.path })
  } catch {
    unreadable.value = true
    rescue.value = true
  } finally {
    loading.value = false
  }
})
const encrypted = computed(() => !!listing.value && (listing.value.encrypted || listing.value.encrypted_entries > 0))
const needsPassword = computed(() => encrypted.value && !listing.value?.unlocked)

const format = ref<'7z' | 'zip'>(props.entry.name.toLowerCase().endsWith('.7z') ? 'zip' : '7z')
const level = ref(5)
const password = ref('')
const passwordMode = ref<'keep' | 'none' | 'new'>('keep')
const newPassword = ref('')
const newPassword2 = ref('')
const useVolumes = ref(false)
const volumeMb = ref<number | string>(1024)
const rescue = ref(false)
const replace = ref(true)
const busy = ref(false)
const error = ref('')

const mode = computed(() => (passwordMode.value === 'keep' && !encrypted.value ? 'none' : passwordMode.value))
const problem = computed(() => {
  if (needsPassword.value && !password.value) return ' '
  if (useVolumes.value && format.value === '7z' && !(Number(volumeMb.value) >= 1)) return t('convert.badVolume')
  const zipAscii = (pw: string) => format.value !== 'zip' || /^[\x20-\x7e]*$/.test(pw)
  if (mode.value === 'new') {
    if (!newPassword.value) return ' '
    if (!zipAscii(newPassword.value)) return t('pack.zipAscii')
    if (newPassword.value !== newPassword2.value) return newPassword2.value ? t('pack.mismatch') : ' '
  }
  if (mode.value === 'keep' && needsPassword.value && !zipAscii(password.value)) return t('pack.zipAscii')
  return ''
})

async function submit() {
  busy.value = true
  error.value = ''
  try {
    await props.action({
      path: props.entry.path, format: format.value, level: level.value,
      ...(needsPassword.value ? { password: password.value } : {}),
      new_password: mode.value, ...(mode.value === 'new' ? { new_password_value: newPassword.value } : {}),
      volume_mb: useVolumes.value && format.value === '7z' ? Math.floor(Number(volumeMb.value)) : 0,
      rescue: rescue.value, replace: replace.value,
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
  <Modal :title="t('convert.title', { name: entry.name })" @close="emit('close')">
    <form id="convert-form" class="stack" @submit.prevent="submit">
      <p v-if="loading" class="muted">{{ t('common.loading') }}</p>
      <p v-else-if="unreadable" class="hint-text">{{ t('convert.unreadable') }}</p>
      <p v-else-if="listing && listing.encrypted && !listing.unlocked" class="hint-text">{{ t('convert.aboutLocked', { format: listing.format.toUpperCase() }) }}</p>
      <p v-else-if="listing" class="hint-text">{{ t('convert.about', { n: listing.files, size: formatSize(listing.total_size), format: listing.format.toUpperCase() }) }}</p>

      <fieldset class="choice">
        <legend class="label">{{ t('pack.format') }}</legend>
        <label><input v-model="format" type="radio" value="7z" />{{ t('pack.sevenz') }}</label>
        <label><input v-model="format" type="radio" value="zip" />{{ t('pack.zip') }}</label>
      </fieldset>
      <div class="field">
        <label for="convert-level">{{ t('pack.level') }}</label>
        <select id="convert-level" v-model.number="level" class="select" style="width: auto">
          <option :value="0">{{ t('pack.store') }}</option>
          <option :value="1">{{ t('pack.fast') }}</option>
          <option :value="5">{{ t('pack.normal') }}</option>
          <option :value="9">{{ t('pack.best') }}</option>
        </select>
      </div>

      <div v-if="needsPassword" class="field">
        <label for="convert-old-password">{{ t('convert.oldPassword') }}</label>
        <input id="convert-old-password" v-model="password" class="input" type="password" autocomplete="off" />
      </div>
      <div class="field">
        <label for="convert-password-mode">{{ t('convert.newPassword') }}</label>
        <select id="convert-password-mode" v-model="passwordMode" class="select" style="width: auto">
          <option v-if="encrypted" value="keep">{{ t('convert.keep') }}</option>
          <option value="none">{{ encrypted ? t('convert.remove') : t('convert.none') }}</option>
          <option value="new">{{ encrypted ? t('convert.change') : t('convert.set') }}</option>
        </select>
      </div>
      <template v-if="mode === 'new'">
        <div class="field">
          <label for="convert-password">{{ t('archive.password') }}</label>
          <input id="convert-password" v-model="newPassword" class="input" type="password" autocomplete="new-password" />
        </div>
        <div class="field">
          <label for="convert-password2">{{ t('pack.passwordAgain') }}</label>
          <input id="convert-password2" v-model="newPassword2" class="input" type="password" autocomplete="new-password" />
          <span class="hint">{{ format === '7z' ? t('pack.password7z') : t('pack.passwordZip') }}</span>
        </div>
      </template>

      <div class="tt-row">
        <label class="option-row" :class="{ disabled: format !== '7z' }"><input v-model="useVolumes" type="checkbox" :disabled="format !== '7z'" />{{ t('convert.volumes') }}</label>
        <template v-if="useVolumes && format === '7z'">
          <input id="convert-volume" v-model="volumeMb" type="number" min="1" class="input tt-mid" :aria-label="t('convert.volumeSize')" />
          <span class="muted">MB</span>
        </template>
      </div>
      <span v-if="format !== '7z'" class="hint-text">{{ t('convert.volumes7z') }}</span>
      <label class="option-row"><input v-model="rescue" type="checkbox" />{{ t('convert.rescue') }}</label>
      <label class="option-row"><input v-model="replace" type="checkbox" />{{ t('convert.replace') }}</label>
      <div v-if="problem.trim()" class="error-text">{{ problem }}</div>
      <p class="hint-text">{{ t(rescue ? 'convert.rescueHint' : 'convert.hint') }}</p>
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="convert-form" :disabled="busy || loading || !!problem">{{ t('convert.start') }}</button>
    </template>
  </Modal>
</template>
