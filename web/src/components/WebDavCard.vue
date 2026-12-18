<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Network drive (WebDAV): the address, the WebDAV passwords, and how to connect. -->
<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api } from '../api'
import { formatDate } from '../format'
import { errorText, t } from '../i18n'
import { session } from '../session'
import { notify, notifyError } from '../toast'
import type { Token } from '../types'
import ConfirmDialog from './ConfirmDialog.vue'
import Icon from './Icon.vue'
import Modal from './Modal.vue'

type System = 'windows' | 'mac' | 'linux' | 'phone'

const address = `${window.location.origin}/dav/`
const linuxAddress = address.replace(/^https:/, 'davs:').replace(/^http:/, 'dav:')
const secure = window.location.protocol === 'https:'
const systems: System[] = ['windows', 'mac', 'linux', 'phone']

const passwords = ref<Token[]>([])
const creating = ref(false)
const name = ref('')
const access = ref<'dav' | 'dav_read'>('dav')
const days = ref<number | ''>('')
const formError = ref('')
const created = ref<Token | null>(null)
const revoking = ref<Token | null>(null)
const system = ref<System>(guessSystem())

function guessSystem(): System {
  const agent = navigator.userAgent
  if (/iPhone|iPad|Android/i.test(agent)) return 'phone'
  if (/Macintosh|Mac OS/i.test(agent)) return 'mac'
  if (/Linux|X11/i.test(agent)) return 'linux'
  return 'windows'
}

async function load() {
  try {
    passwords.value = (await api.get<{ items: Token[] }>('/auth/tokens')).items.filter((x) => x.scope !== 'api')
  } catch (e) {
    notifyError(e)
  }
}

function openNew() {
  name.value = ''
  access.value = 'dav'
  days.value = ''
  formError.value = ''
  creating.value = true
}

async function create() {
  formError.value = ''
  try {
    created.value = await api.post<Token>('/auth/tokens', {
      name: name.value.trim(), scope: access.value,
      expires_days: days.value === '' ? null : Number(days.value),
    })
    creating.value = false
    await load()
  } catch (e) {
    formError.value = errorText(e)
  }
}

async function revoke() {
  if (!revoking.value) return
  await api.del(`/auth/tokens/${revoking.value.id}`)
  if (created.value?.id === revoking.value.id) created.value = null
  await load()
}

async function copy(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    notify(t('common.copied'), 'success', 2000)
  } catch {
    // The clipboard needs HTTPS; the text stays on screen to copy by hand.
  }
}

onMounted(load)
</script>

<template>
  <div class="card">
    <div class="row" style="margin-bottom: 4px">
      <h2 class="grow" style="margin: 0">{{ t('dav.title') }}</h2>
      <button class="btn btn-sm" @click="openNew"><Icon name="plus" :size="15" />{{ t('dav.newPassword') }}</button>
    </div>
    <p class="muted" style="margin: 0 0 12px">{{ t('dav.hint') }}</p>
    <div v-if="!secure" class="notice warn" role="note">{{ t('dav.notHttps') }}</div>
    <dl class="kv dav-connect">
      <dt>{{ t('dav.address') }}</dt>
      <dd class="row">
        <code class="dav-address">{{ address }}</code>
        <button class="btn btn-sm btn-ghost" :title="t('common.copy')" :aria-label="t('common.copy')" @click="copy(address)">
          <Icon name="copy" :size="15" />
        </button>
      </dd>
      <dt>{{ t('account.username') }}</dt>
      <dd><code>{{ session.user?.username }}</code></dd>
      <dt>{{ t('dav.password') }}</dt>
      <dd class="muted">{{ t('dav.passwordWhat') }}</dd>
    </dl>

    <div v-if="created?.token" class="stack" style="margin: 14px 0; gap: 8px">
      <strong>{{ t('dav.created') }}</strong>
      <div class="row">
        <code class="token-box grow">{{ created.token }}</code>
        <button class="btn btn-sm" @click="copy(created.token)"><Icon name="copy" :size="15" />{{ t('common.copy') }}</button>
      </div>
    </div>

    <div v-if="!passwords.length" class="faint" style="margin-top: 14px">{{ t('dav.noPasswords') }}</div>
    <div v-else class="table-wrap" style="margin-top: 14px">
      <table class="table">
        <thead>
          <tr>
            <th>{{ t('account.tokenName') }}</th>
            <th>{{ t('dav.access') }}</th>
            <th class="hide-narrow">{{ t('account.lastUsed') }}</th>
            <th class="hide-narrow">{{ t('account.expires') }}</th>
            <th />
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in passwords" :key="item.id">
            <td>{{ item.name }} <code class="faint">{{ item.prefix }}…</code></td>
            <td class="muted nowrap">{{ item.scope === 'dav_read' ? t('dav.readOnly') : t('dav.readWrite') }}</td>
            <td class="hide-narrow muted nowrap">{{ item.last_used_at ? formatDate(item.last_used_at) : t('common.never') }}</td>
            <td class="hide-narrow muted nowrap">{{ item.expires_at ? formatDate(item.expires_at) : t('common.never') }}</td>
            <td style="text-align: right"><button class="btn btn-sm btn-danger" @click="revoking = item">{{ t('account.revoke') }}</button></td>
          </tr>
        </tbody>
      </table>
    </div>

    <details class="dav-help">
      <summary>{{ t('dav.howTo') }}</summary>
      <div class="segmented" role="radiogroup" :aria-label="t('dav.howTo')">
        <label v-for="item in systems" :key="item" :class="{ active: system === item }">
          <input v-model="system" type="radio" :value="item" />{{ t(`dav.os.${item}`) }}
        </label>
      </div>
      <ol v-if="system === 'windows'" class="steps muted">
        <li>{{ t('dav.windows.1') }}</li>
        <li>{{ t('dav.windows.2') }}</li>
        <li>{{ t('dav.windows.3') }}</li>
      </ol>
      <ol v-else-if="system === 'mac'" class="steps muted">
        <li>{{ t('dav.mac.1') }}</li>
        <li>{{ t('dav.mac.2') }}</li>
        <li>{{ t('dav.mac.3') }}</li>
      </ol>
      <ol v-else-if="system === 'linux'" class="steps muted">
        <li>{{ t('dav.linux.1') }}</li>
        <li>{{ t('dav.linux.2') }} <code>{{ linuxAddress }}</code></li>
        <li>{{ t('dav.linux.3') }}</li>
      </ol>
      <ul v-else class="steps muted">
        <li>{{ t('dav.phone.ios') }}</li>
        <li>{{ t('dav.phone.android') }}</li>
      </ul>
      <p v-if="system === 'windows'" class="hint-text">{{ t('dav.windows.note') }}</p>
      <p v-else class="hint-text">{{ t('dav.trashNote') }}</p>
    </details>
  </div>

  <Modal v-if="creating" :title="t('dav.newPassword')" @close="creating = false">
    <form id="dav-form" class="stack" @submit.prevent="create">
      <div class="field">
        <label for="dav-name">{{ t('dav.device') }}</label>
        <input id="dav-name" v-model="name" class="input" maxlength="64" :placeholder="t('dav.devicePlaceholder')" required />
        <span class="hint">{{ t('dav.deviceHint') }}</span>
      </div>
      <div class="field">
        <span class="label">{{ t('dav.access') }}</span>
        <div class="segmented">
          <label :class="{ active: access === 'dav' }"><input v-model="access" type="radio" value="dav" />{{ t('dav.readWrite') }}</label>
          <label :class="{ active: access === 'dav_read' }"><input v-model="access" type="radio" value="dav_read" />{{ t('dav.readOnly') }}</label>
        </div>
        <span class="hint">{{ t('dav.accessHint') }}</span>
      </div>
      <div class="field">
        <label for="dav-days">{{ t('account.tokenExpires') }}</label>
        <input id="dav-days" v-model="days" class="input" type="number" min="1" max="3650" />
        <span class="hint">{{ t('dav.expiresHint') }}</span>
      </div>
      <div v-if="formError" class="error-text" role="alert">{{ formError }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="creating = false">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="dav-form" :disabled="!name.trim()">{{ t('common.create') }}</button>
    </template>
  </Modal>
  <ConfirmDialog
    v-if="revoking"
    :title="t('account.revoke')"
    :message="t('dav.confirmRevoke', { name: revoking.name })"
    :confirm-text="t('account.revoke')"
    danger
    :action="revoke"
    @close="revoking = null"
  />
</template>
