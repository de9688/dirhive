<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Make a share link for a file or folder (and see the ones it has), or change one. -->
<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api, shareLink } from '../api'
import { formatDate, formatSize } from '../format'
import { errorText, hasKey, t } from '../i18n'
import { notify } from '../toast'
import type { Share, ShareKind } from '../types'
import Icon from './Icon.vue'
import Modal from './Modal.vue'

const props = defineProps<{
  // Making links for this entry...
  locationId?: number
  path?: string
  name?: string
  isDir?: boolean
  canWrite?: boolean
  // ...or changing this one.
  share?: Share
}>()
const emit = defineEmits<{ close: []; changed: [] }>()

const EXPIRY = ['never', '1', '7', '30', '90', 'date'] as const
type Expiry = (typeof EXPIRY)[number]

const editing = computed(() => !!props.share)
const existing = ref<Share[]>([])
const made = ref<Share | null>(null)
const kind = ref<ShareKind>(props.share?.kind ?? 'download')
const expiry = ref<Expiry>(props.share ? (props.share.expires_at ? 'date' : 'never') : '7')
const date = ref(props.share?.expires_at ? props.share.expires_at.slice(0, 10) : '')
const withPassword = ref(props.share?.has_password ?? false)
const password = ref('')
// What the server gives a link that collects files when it is made without limits: shown,
// so that taking a limit away is something its maker does.
const DEFAULT_LIMIT_MB = 10240
const DEFAULT_MAX_UPLOADS = 1000
const maxDownloads = ref<number | ''>(props.share?.max_downloads ?? '')
const limitMb = ref<number | ''>(props.share
  ? (props.share.upload_limit_bytes ? Math.round(props.share.upload_limit_bytes / 1048576) : '')
  : DEFAULT_LIMIT_MB)
const maxUploads = ref<number | ''>(props.share ? (props.share.max_uploads ?? '') : DEFAULT_MAX_UPLOADS)
const note = ref(props.share?.note ?? '')
const error = ref('')
const busy = ref(false)

const today = new Date().toISOString().slice(0, 10)

function expiresAt(): string | null {
  if (expiry.value === 'never') return null
  if (expiry.value === 'date') {
    if (!date.value) return null
    return new Date(`${date.value}T23:59:59`).toISOString() // the end of that day, here
  }
  return new Date(Date.now() + Number(expiry.value) * 86400_000).toISOString()
}

function problemText(problem: string): string {
  const key = `share.problem.${problem}`
  return hasKey(key) ? t(key) : problem
}

async function loadExisting() {
  if (editing.value || props.locationId === undefined) return
  try {
    existing.value = (await api.get<{ items: Share[] }>('/shares', { location_id: props.locationId, path: props.path ?? '' })).items
  } catch {
    existing.value = []
  }
}

async function submit() {
  error.value = ''
  if (expiry.value === 'date' && !date.value) {
    error.value = t('share.pickDate')
    return
  }
  if (withPassword.value && !password.value && !props.share?.has_password) {
    error.value = t('share.enterPassword')
    return
  }
  busy.value = true
  try {
    const limits = kind.value === 'download'
      ? { max_downloads: maxDownloads.value === '' ? null : Number(maxDownloads.value) }
      : {
          upload_limit_mb: limitMb.value === '' ? null : Number(limitMb.value),
          max_uploads: maxUploads.value === '' ? null : Number(maxUploads.value),
        }
    if (props.share) {
      const body: Record<string, unknown> = { expires_at: expiresAt(), note: note.value, ...limits }
      if (!withPassword.value && props.share.has_password) body.password = null
      else if (withPassword.value && password.value) body.password = password.value
      await api.patch(`/shares/${props.share.id}`, body)
      notify(t('users.saved'), 'success')
      emit('changed')
      emit('close')
      return
    }
    made.value = await api.post<Share>(`/locations/${props.locationId}/shares`, {
      path: props.path ?? '', kind: kind.value, expires_at: expiresAt(),
      password: withPassword.value ? password.value : null, note: note.value, ...limits,
    })
    password.value = ''
    emit('changed')
    await loadExisting()
    await copy(made.value)
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}

/** What the link shared went away: share what is at its path now instead. */
async function relink() {
  if (!props.share) return
  busy.value = true
  try {
    await api.patch(`/shares/${props.share.id}`, { relink: true })
    notify(t('share.relinked'), 'success')
    emit('changed')
    emit('close')
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}

async function copy(share: Share) {
  try {
    await navigator.clipboard.writeText(shareLink(share))
    notify(t('share.copied'), 'success', 2500)
  } catch {
    // The clipboard needs HTTPS; the link is on screen to copy by hand.
  }
}

async function remove(share: Share) {
  try {
    await api.del(`/shares/${share.id}`)
    if (made.value?.id === share.id) made.value = null
    emit('changed')
    await loadExisting()
  } catch (e) {
    notify(errorText(e), 'error')
  }
}

function summary(share: Share): string {
  const parts = [share.kind === 'upload' ? t('share.kind.upload') : t('share.kind.download')]
  parts.push(share.expires_at ? t('share.until', { when: formatDate(share.expires_at) }) : t('share.noExpiry'))
  if (share.has_password) parts.push(t('share.hasPassword'))
  if (share.kind === 'download') {
    parts.push(share.max_downloads ? t('share.downloadsOf', { n: share.downloads, max: share.max_downloads }) : t('share.downloads', { n: share.downloads }))
  } else {
    parts.push(t('share.uploadsCount', { n: share.uploads, size: formatSize(share.uploaded_bytes) }))
  }
  return parts.join(' · ')
}

function selectAll(event: FocusEvent) {
  (event.target as HTMLInputElement).select()
}

onMounted(loadExisting)
</script>

<template>
  <Modal :title="editing ? t('share.editTitle') : t('share.title', { name: name ?? '' })" wide @close="emit('close')">
    <div class="stack">
      <div v-if="made" class="share-made stack" style="gap: 8px">
        <strong><Icon name="check" :size="16" /> {{ t('share.made') }}</strong>
        <div class="row">
          <input class="input grow" :value="shareLink(made)" readonly @focus="selectAll" />
          <button class="btn" type="button" @click="copy(made)"><Icon name="copy" :size="15" />{{ t('common.copy') }}</button>
        </div>
        <span v-if="made.has_password" class="hint">{{ t('share.passwordSeparately') }}</span>
      </div>

      <div v-if="share?.problem === 'removed'" class="notice warn stack" style="gap: 8px; margin-bottom: 0">
        <span>{{ t('share.removedHint', { when: share.lost_at ? formatDate(share.lost_at) : '' }) }}</span>
        <div><button class="btn btn-sm" type="button" :disabled="busy" @click="relink">{{ t('share.relink') }}</button></div>
      </div>

      <form id="share-form" class="stack" @submit.prevent="submit">
        <div v-if="!editing && isDir" class="field">
          <span class="label">{{ t('share.what') }}</span>
          <div class="segmented">
            <label :class="{ active: kind === 'download' }"><input v-model="kind" type="radio" value="download" />{{ t('share.kind.download') }}</label>
            <label :class="{ active: kind === 'upload', disabled: !canWrite }" :title="canWrite ? '' : t('share.uploadNeedsWrite')">
              <input v-model="kind" type="radio" value="upload" :disabled="!canWrite" />{{ t('share.kind.upload') }}
            </label>
          </div>
          <span class="hint">{{ kind === 'upload' ? t('share.uploadHint') : t('share.downloadHint') }}</span>
        </div>
        <div class="share-grid">
          <div class="field">
            <label for="share-expiry">{{ t('share.expires') }}</label>
            <select id="share-expiry" v-model="expiry" class="select">
              <option v-for="e in EXPIRY" :key="e" :value="e">{{ t(`share.expiry.${e}`) }}</option>
            </select>
            <input v-if="expiry === 'date'" v-model="date" class="input" type="date" :min="today" style="margin-top: 6px" />
          </div>
          <div v-if="kind === 'download'" class="field">
            <label for="share-max">{{ t('share.maxDownloads') }}</label>
            <input id="share-max" v-model="maxDownloads" class="input" type="number" min="1" max="1000000" :placeholder="t('share.unlimited')" />
            <span class="hint">{{ t('share.maxDownloadsHint') }}</span>
          </div>
          <div v-else class="field">
            <label for="share-limit">{{ t('share.uploadLimit') }}</label>
            <input id="share-limit" v-model="limitMb" class="input" type="number" min="1" :placeholder="t('share.unlimited')" />
            <span class="hint">{{ t('share.uploadLimitHint') }}</span>
          </div>
          <div v-if="kind === 'upload'" class="field">
            <label for="share-files">{{ t('share.maxUploads') }}</label>
            <input id="share-files" v-model="maxUploads" class="input" type="number" min="1" max="1000000" :placeholder="t('share.unlimited')" />
            <span class="hint">{{ t('share.maxUploadsHint') }}</span>
          </div>
        </div>
        <label class="check"><input v-model="withPassword" type="checkbox" />{{ t('share.needPassword') }}</label>
        <div v-if="withPassword" class="field">
          <input
            v-model="password"
            class="input"
            type="text"
            autocomplete="off"
            minlength="4"
            maxlength="1024"
            spellcheck="false"
            :placeholder="share?.has_password ? t('share.keepPassword') : t('share.passwordPlaceholder')"
            :aria-label="t('share.password')"
          />
        </div>
        <div class="field">
          <label for="share-note">{{ t('share.note') }}</label>
          <input id="share-note" v-model="note" class="input" maxlength="255" :placeholder="t('share.notePlaceholder')" />
        </div>
        <div v-if="error" class="error-text" role="alert">{{ error }}</div>
      </form>

      <div v-if="existing.length" class="stack" style="gap: 6px">
        <span class="label">{{ t('share.existing') }}</span>
        <div v-for="s in existing" :key="s.id" class="share-row">
          <div class="grow" style="min-width: 0">
            <div class="ellipsis">{{ s.note || shareLink(s) }}</div>
            <div class="faint" style="font-size: 12px">
              {{ summary(s) }}
              <span v-if="s.problem" class="error-text"> · {{ problemText(s.problem) }}</span>
            </div>
          </div>
          <button class="btn btn-sm btn-ghost icon-btn" type="button" :title="t('common.copy')" @click="copy(s)"><Icon name="copy" :size="15" /></button>
          <button class="btn btn-sm btn-ghost icon-btn" type="button" :title="t('share.delete')" @click="remove(s)"><Icon name="trash" :size="15" /></button>
        </div>
      </div>
    </div>
    <template #footer>
      <button class="btn" type="button" @click="emit('close')">{{ made || editing ? t('common.close') : t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="share-form" :disabled="busy">
        <Icon :name="editing ? 'check' : 'link'" :size="15" />{{ editing ? t('common.save') : made ? t('share.makeAnother') : t('share.make') }}
      </button>
    </template>
  </Modal>
</template>
