<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import { errorText, locale, setLocale, t } from '../i18n'
import { login } from '../session'

const route = useRoute()
const router = useRouter()
const username = ref('')
const password = ref('')
const busy = ref(false)
const error = ref('')

async function submit() {
  busy.value = true
  error.value = ''
  try {
    await login(username.value.trim(), password.value)
    const next = typeof route.query.next === 'string' && route.query.next.startsWith('/') ? route.query.next : '/'
    router.replace(next.startsWith('//') ? '/' : next)
  } catch (e) {
    error.value = errorText(e)
    password.value = ''
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="login-page">
    <form class="card login-card stack" @submit.prevent="submit">
      <div class="brand"><Icon name="hive" :size="28" /> DirHive</div>
      <h2>{{ t('login.title') }}</h2>
      <div class="field">
        <label for="username">{{ t('login.username') }}</label>
        <input id="username" v-model="username" class="input" autocomplete="username" autofocus required />
      </div>
      <div class="field">
        <label for="password">{{ t('login.password') }}</label>
        <input id="password" v-model="password" class="input" type="password" autocomplete="current-password" required />
      </div>
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
      <button class="btn btn-primary" type="submit" :disabled="busy || !username || !password">{{ t('login.submit') }}</button>
      <button class="btn btn-ghost btn-sm" type="button" @click="setLocale(locale === 'zh' ? 'en' : 'zh')">
        <Icon name="globe" :size="15" /> {{ t('nav.language') }}
      </button>
    </form>
  </div>
</template>
