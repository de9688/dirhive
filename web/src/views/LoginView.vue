<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { nextTick, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ApiError } from '../api'
import Icon from '../components/Icon.vue'
import { errorText, locale, setLocale, t } from '../i18n'
import { login } from '../session'

const route = useRoute()
const router = useRouter()
const username = ref('')
const password = ref('')
const code = ref('')
// After the password was right, for accounts with two-step sign-in: ask for the code.
const askCode = ref(false)
const useRecovery = ref(false)
const codeInput = ref<HTMLInputElement | null>(null)
const busy = ref(false)
const error = ref('')

async function submit() {
  busy.value = true
  error.value = ''
  try {
    await login(username.value.trim(), password.value, askCode.value ? code.value.trim() : undefined)
    const next = typeof route.query.next === 'string' && route.query.next.startsWith('/') ? route.query.next : '/'
    router.replace(next.startsWith('//') ? '/' : next)
  } catch (e) {
    if (e instanceof ApiError && e.code === 'two_factor_required') {
      askCode.value = true
      await nextTick()
      codeInput.value?.focus()
    } else {
      error.value = errorText(e)
      if (askCode.value && e instanceof ApiError && e.code === 'invalid_code') code.value = ''
      else if (!askCode.value) password.value = ''
    }
  } finally {
    busy.value = false
  }
}

function startOver() {
  askCode.value = false
  useRecovery.value = false
  code.value = ''
  password.value = ''
  error.value = ''
}

async function toggleRecovery() {
  useRecovery.value = !useRecovery.value
  code.value = ''
  await nextTick()
  codeInput.value?.focus()
}
</script>

<template>
  <div class="login-page">
    <form class="card login-card stack" @submit.prevent="submit">
      <div class="brand"><Icon name="hive" :size="28" /> DirHive</div>
      <template v-if="!askCode">
        <h2>{{ t('login.title') }}</h2>
        <div class="field">
          <label for="username">{{ t('login.username') }}</label>
          <input id="username" v-model="username" class="input" autocomplete="username" autofocus required />
        </div>
        <div class="field">
          <label for="password">{{ t('login.password') }}</label>
          <input id="password" v-model="password" class="input" type="password" autocomplete="current-password" required />
        </div>
      </template>
      <template v-else>
        <h2>{{ t('login.codeTitle') }}</h2>
        <p class="muted" style="margin: 0">{{ useRecovery ? t('login.recoveryHint') : t('login.codeHint') }}</p>
        <div class="field">
          <label for="code">{{ useRecovery ? t('login.recoveryCode') : t('login.code') }}</label>
          <input
            id="code"
            ref="codeInput"
            v-model="code"
            class="input code-input"
            :inputmode="useRecovery ? 'text' : 'numeric'"
            :autocomplete="useRecovery ? 'off' : 'one-time-code'"
            maxlength="16"
            :placeholder="useRecovery ? 'xxxxx-xxxxx' : ''"
            spellcheck="false"
            required
          />
        </div>
      </template>
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
      <button
        class="btn btn-primary"
        type="submit"
        :disabled="busy || !username || !password || (askCode && !code.trim())"
      >{{ askCode ? t('login.verify') : t('login.submit') }}</button>
      <div v-if="askCode" class="row" style="justify-content: space-between">
        <button class="btn btn-ghost btn-sm" type="button" @click="toggleRecovery">{{ useRecovery ? t('login.useApp') : t('login.useRecovery') }}</button>
        <button class="btn btn-ghost btn-sm" type="button" @click="startOver">{{ t('login.back') }}</button>
      </div>
      <button class="btn btn-ghost btn-sm" type="button" @click="setLocale(locale === 'zh' ? 'en' : 'zh')">
        <Icon name="globe" :size="15" /> {{ t('nav.language') }}
      </button>
    </form>
  </div>
</template>
