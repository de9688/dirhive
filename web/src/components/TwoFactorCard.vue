<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Two-step sign-in on the account page: turn it on with an authenticator app, recovery
     codes, turn it off. -->
<script setup lang="ts">
import { computed, ref } from 'vue'
import { api } from '../api'
import { formatDate } from '../format'
import { errorText, t } from '../i18n'
import { reloadSession, session } from '../session'
import { notify } from '../toast'
import type { TwoFactorStatus } from '../types'
import Icon from './Icon.vue'
import Modal from './Modal.vue'
import QrCode from './QrCode.vue'

interface Setup { secret: string; uri: string; qr: string[] }

const status = computed<TwoFactorStatus | null>(() => session.twoFactor)
const dialog = ref<null | 'enable' | 'disable' | 'codes'>(null)
const setup = ref<Setup | null>(null)
const code = ref('')
const password = ref('')
const error = ref('')
const busy = ref(false)
const recoveryCodes = ref<string[]>([])
const showSecret = ref(false)

const groupedSecret = computed(() => setup.value?.secret.match(/.{1,4}/g)?.join(' ') ?? '')

function reset() {
  code.value = ''
  password.value = ''
  error.value = ''
  busy.value = false
}

async function startEnable() {
  reset()
  recoveryCodes.value = []
  showSecret.value = false
  try {
    setup.value = await api.post<Setup>('/auth/2fa/setup')
    dialog.value = 'enable'
  } catch (e) {
    notify(errorText(e), 'error')
  }
}

function open(which: 'disable' | 'codes') {
  reset()
  recoveryCodes.value = []
  dialog.value = which
}

async function submit() {
  busy.value = true
  error.value = ''
  try {
    if (dialog.value === 'enable' && setup.value) {
      const result = await api.post<TwoFactorStatus & { recovery_codes: string[] }>('/auth/2fa/enable', {
        secret: setup.value.secret, code: code.value.trim(), password: password.value,
      })
      recoveryCodes.value = result.recovery_codes
      await reloadSession()
    } else if (dialog.value === 'disable') {
      await api.post('/auth/2fa/disable', { code: code.value.trim(), password: password.value })
      await reloadSession()
      dialog.value = null
      notify(t('twofa.turnedOff'), 'success')
    } else if (dialog.value === 'codes') {
      const result = await api.post<TwoFactorStatus & { recovery_codes: string[] }>('/auth/2fa/recovery-codes', {
        code: code.value.trim(), password: password.value,
      })
      recoveryCodes.value = result.recovery_codes
      await reloadSession()
    }
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}

function codesText(): string {
  const who = session.user?.username ?? ''
  return `${t('twofa.codesFileTitle', { user: who, host: location.host })}\n\n${recoveryCodes.value.join('\n')}\n`
}

async function copyCodes() {
  try {
    await navigator.clipboard.writeText(codesText())
    notify(t('common.copied'), 'success', 2000)
  } catch {
    // The clipboard needs HTTPS; the codes stay on screen.
  }
}

function downloadCodes() {
  const url = URL.createObjectURL(new Blob([codesText()], { type: 'text/plain;charset=utf-8' }))
  const a = document.createElement('a')
  a.href = url
  a.download = `dirhive-recovery-codes-${session.user?.username ?? 'account'}.txt`
  a.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

function close() {
  dialog.value = null
  setup.value = null
  recoveryCodes.value = []
}
</script>

<template>
  <div class="card" :class="{ 'card-warn': status?.required && !status.enabled }">
    <div class="row" style="margin-bottom: 4px">
      <h2 class="grow" style="margin: 0">{{ t('twofa.title') }}</h2>
      <span v-if="status?.enabled" class="badge ok"><Icon name="check" :size="13" />{{ t('twofa.on') }}</span>
      <span v-else class="badge">{{ t('twofa.off') }}</span>
    </div>
    <div v-if="status?.required && !status.enabled" class="notice warn" role="alert" style="margin-bottom: 12px">{{ t('twofa.requiredHint') }}</div>
    <p class="muted" style="margin: 0 0 12px">{{ t('twofa.hint') }}</p>
    <template v-if="status?.enabled">
      <p style="margin: 0 0 12px">
        {{ t('twofa.since', { when: formatDate(status.enabled_at) }) }}
        · <span :class="{ 'warn-text': status.recovery_codes_left <= 2 }">{{ t('twofa.codesLeft', { n: status.recovery_codes_left }) }}</span>
      </p>
      <div class="row" style="flex-wrap: wrap">
        <button class="btn btn-sm" @click="open('codes')"><Icon name="key" :size="15" />{{ t('twofa.newCodes') }}</button>
        <button v-if="!status.required" class="btn btn-sm btn-danger" @click="open('disable')">{{ t('twofa.turnOff') }}</button>
      </div>
    </template>
    <button v-else class="btn btn-primary" @click="startEnable"><Icon name="key" :size="16" />{{ t('twofa.turnOn') }}</button>
  </div>

  <Modal v-if="dialog" :title="dialog === 'enable' ? t('twofa.turnOn') : dialog === 'disable' ? t('twofa.turnOff') : t('twofa.newCodes')" @close="close">
    <div v-if="recoveryCodes.length" class="stack">
      <strong>{{ dialog === 'enable' ? t('twofa.enabled') : t('twofa.newCodesMade') }}</strong>
      <p class="muted" style="margin: 0">{{ t('twofa.codesHint') }}</p>
      <ol class="recovery-codes">
        <li v-for="c in recoveryCodes" :key="c"><code>{{ c }}</code></li>
      </ol>
      <div class="row">
        <button class="btn btn-sm" type="button" @click="copyCodes"><Icon name="copy" :size="15" />{{ t('common.copy') }}</button>
        <button class="btn btn-sm" type="button" @click="downloadCodes"><Icon name="download" :size="15" />{{ t('twofa.downloadCodes') }}</button>
      </div>
    </div>
    <form v-else id="twofa-form" class="stack" @submit.prevent="submit">
      <template v-if="dialog === 'enable' && setup">
        <ol class="steps">
          <li>{{ t('twofa.step1') }}</li>
          <li>{{ t('twofa.step2') }}</li>
        </ol>
        <div class="qr-box">
          <QrCode :rows="setup.qr" :size="196" :label="t('twofa.qrLabel')" />
          <div class="stack" style="gap: 6px; min-width: 0">
            <button class="btn btn-ghost btn-sm" type="button" @click="showSecret = !showSecret">{{ t('twofa.cannotScan') }}</button>
            <template v-if="showSecret">
              <span class="faint" style="font-size: 12px">{{ t('twofa.secretHint') }}</span>
              <code class="token-box secret-box">{{ groupedSecret }}</code>
            </template>
          </div>
        </div>
      </template>
      <div class="field">
        <label for="twofa-code">{{ dialog === 'enable' ? t('twofa.codeFromApp') : t('twofa.codeOrRecovery') }}</label>
        <input
          id="twofa-code"
          v-model="code"
          class="input code-input"
          :inputmode="dialog === 'enable' ? 'numeric' : 'text'"
          autocomplete="one-time-code"
          :maxlength="dialog === 'enable' ? 6 : 16"
          spellcheck="false"
          required
        />
      </div>
      <div class="field">
        <label for="twofa-password">{{ t('account.currentPassword') }}</label>
        <input id="twofa-password" v-model="password" class="input" type="password" autocomplete="current-password" required />
      </div>
      <p v-if="dialog === 'enable'" class="hint-text" style="margin: 0">{{ t('twofa.othersSignedOut') }}</p>
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    </form>
    <template #footer>
      <template v-if="recoveryCodes.length">
        <button class="btn btn-primary" type="button" @click="close">{{ t('twofa.saved') }}</button>
      </template>
      <template v-else>
        <button class="btn" type="button" @click="close">{{ t('common.cancel') }}</button>
        <button
          class="btn"
          :class="dialog === 'disable' ? 'btn-danger' : 'btn-primary'"
          type="submit"
          form="twofa-form"
          :disabled="busy || !code.trim() || !password"
        >{{ dialog === 'enable' ? t('twofa.turnOn') : dialog === 'disable' ? t('twofa.turnOff') : t('twofa.newCodes') }}</button>
      </template>
    </template>
  </Modal>
</template>
