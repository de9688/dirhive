<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { api } from '../api'
import BrowsersCard from '../components/BrowsersCard.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import Icon from '../components/Icon.vue'
import Modal from '../components/Modal.vue'
import NotificationsCard from '../components/NotificationsCard.vue'
import TwoFactorCard from '../components/TwoFactorCard.vue'
import WebDavCard from '../components/WebDavCard.vue'
import { formatDate } from '../format'
import { errorText, t } from '../i18n'
import { session, setupNeeded } from '../session'
import { notify, notifyError } from '../toast'
import type { Token } from '../types'

const current = ref('')
const next = ref('')
const repeat = ref('')
const passwordError = ref('')
const changing = ref(false)

const tokens = ref<Token[]>([])
const creating = ref(false)
const tokenName = ref('')
const tokenDays = ref<number | ''>('')
const tokenError = ref('')
const created = ref<Token | null>(null)
const revoking = ref<Token | null>(null)
const browsers = ref<InstanceType<typeof BrowsersCard> | null>(null)

async function changePassword() {
  passwordError.value = ''
  if (next.value !== repeat.value) {
    passwordError.value = t('account.passwordMismatch')
    return
  }
  changing.value = true
  try {
    await api.post('/auth/password', { current_password: current.value, new_password: next.value })
    current.value = next.value = repeat.value = ''
    notify(t('account.passwordChanged'), 'success', 6000)
    await Promise.all([loadTokens(), browsers.value?.load()])
  } catch (e) {
    passwordError.value = errorText(e)
  } finally {
    changing.value = false
  }
}

async function loadTokens() {
  if (setupNeeded()) return // API tokens wait until two-step sign-in is on
  try {
    // WebDAV passwords are listed on their own card.
    tokens.value = (await api.get<{ items: Token[] }>('/auth/tokens')).items.filter((x) => x.scope === 'api')
  } catch (e) {
    notifyError(e)
  }
}

async function createToken() {
  tokenError.value = ''
  try {
    created.value = await api.post<Token>('/auth/tokens', {
      name: tokenName.value.trim(), expires_days: tokenDays.value === '' ? null : Number(tokenDays.value),
    })
    creating.value = false
    tokenName.value = ''
    tokenDays.value = ''
    await loadTokens()
  } catch (e) {
    tokenError.value = errorText(e)
  }
}

async function revoke() {
  if (!revoking.value) return
  await api.del(`/auth/tokens/${revoking.value.id}`)
  await loadTokens()
}

async function copy(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    notify(t('common.copied'), 'success', 2000)
  } catch {
    // The clipboard needs HTTPS; the token stays on screen to copy by hand.
  }
}

onMounted(loadTokens)
watch(() => session.twoFactor?.enabled, () => {
  void loadTokens()
  void browsers.value?.load() // turning it on signs the other browsers out
})
</script>

<template>
  <header class="topbar"><h1>{{ t('account.title') }}</h1></header>
  <section class="content" style="max-width: 760px">
    <TwoFactorCard v-if="setupNeeded()" />
    <div class="card">
      <h2>{{ t('account.profile') }}</h2>
      <dl class="kv">
        <dt>{{ t('account.username') }}</dt>
        <dd>{{ session.user?.username }}</dd>
        <dt>{{ t('users.displayName') }}</dt>
        <dd>{{ session.user?.display_name || '—' }}</dd>
        <dt>{{ t('account.role') }}</dt>
        <dd>{{ session.user?.is_admin ? t('account.admin') : t('account.user') }}</dd>
      </dl>
    </div>

    <form class="card stack" @submit.prevent="changePassword">
      <h2 style="margin: 0">{{ t('account.changePassword') }}</h2>
      <div class="field">
        <label for="current">{{ t('account.currentPassword') }}</label>
        <input id="current" v-model="current" class="input" type="password" autocomplete="current-password" required />
      </div>
      <div class="field">
        <label for="new">{{ t('account.newPassword') }}</label>
        <input id="new" v-model="next" class="input" type="password" autocomplete="new-password" minlength="10" required />
        <span class="hint">{{ t('account.passwordHint') }}</span>
      </div>
      <div class="field">
        <label for="repeat">{{ t('account.repeatPassword') }}</label>
        <input id="repeat" v-model="repeat" class="input" type="password" autocomplete="new-password" required />
      </div>
      <div v-if="passwordError" class="error-text" role="alert">{{ passwordError }}</div>
      <div><button class="btn btn-primary" type="submit" :disabled="changing">{{ t('account.changePassword') }}</button></div>
    </form>

    <NotificationsCard v-if="!setupNeeded()" />
    <TwoFactorCard v-if="!setupNeeded()" />
    <BrowsersCard ref="browsers" />
    <WebDavCard v-if="!setupNeeded() && session.features.webdav" />

    <div v-if="!setupNeeded()" class="card">
      <div class="row" style="margin-bottom: 4px">
        <h2 class="grow" style="margin: 0">{{ t('account.tokens') }}</h2>
        <button class="btn btn-sm" @click="creating = true"><Icon name="plus" :size="15" />{{ t('account.newToken') }}</button>
      </div>
      <p class="muted" style="margin: 0 0 12px">{{ t('account.tokensHint') }}</p>
      <div v-if="created?.token" class="stack" style="margin-bottom: 14px; gap: 8px">
        <strong>{{ t('account.tokenCreated') }}</strong>
        <div class="row">
          <code class="token-box grow">{{ created.token }}</code>
          <button class="btn btn-sm" @click="copy(created.token)"><Icon name="copy" :size="15" />{{ t('common.copy') }}</button>
        </div>
      </div>
      <div v-if="!tokens.length" class="faint">{{ t('account.noTokens') }}</div>
      <div v-else class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <th>{{ t('account.tokenName') }}</th>
              <th class="hide-narrow">{{ t('common.created') }}</th>
              <th>{{ t('account.lastUsed') }}</th>
              <th class="hide-narrow">{{ t('account.expires') }}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            <tr v-for="token in tokens" :key="token.id">
              <td>{{ token.name }} <code class="faint">{{ token.prefix }}…</code></td>
              <td class="hide-narrow muted nowrap">{{ formatDate(token.created_at) }}</td>
              <td class="muted nowrap">{{ token.last_used_at ? formatDate(token.last_used_at) : t('common.never') }}</td>
              <td class="hide-narrow muted nowrap">{{ token.expires_at ? formatDate(token.expires_at) : t('common.never') }}</td>
              <td style="text-align: right"><button class="btn btn-sm btn-danger" @click="revoking = token">{{ t('account.revoke') }}</button></td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </section>

  <Modal v-if="creating" :title="t('account.newToken')" @close="creating = false">
    <form id="token-form" class="stack" @submit.prevent="createToken">
      <div class="field">
        <label for="token-name">{{ t('account.tokenName') }}</label>
        <input id="token-name" v-model="tokenName" class="input" maxlength="64" required />
      </div>
      <div class="field">
        <label for="token-days">{{ t('account.tokenExpires') }}</label>
        <input id="token-days" v-model="tokenDays" class="input" type="number" min="1" max="3650" />
        <span class="hint">{{ t('account.tokenExpiresHint') }}</span>
      </div>
      <div v-if="tokenError" class="error-text" role="alert">{{ tokenError }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="creating = false">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="token-form" :disabled="!tokenName.trim()">{{ t('common.create') }}</button>
    </template>
  </Modal>
  <ConfirmDialog
    v-if="revoking"
    :title="t('account.revoke')"
    :message="t('account.confirmRevoke', { name: revoking.name })"
    :confirm-text="t('account.revoke')"
    danger
    :action="revoke"
    @close="revoking = null"
  />
</template>
