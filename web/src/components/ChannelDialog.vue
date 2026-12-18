<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Set up a notification channel (a Telegram chat or a webhook) and what it gets, or change one. -->
<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import { ApiError, api } from '../api'
import { errorText, locale, t } from '../i18n'
import type { ChannelKind, ChannelOptions, NotificationChannel, TelegramChat, TelegramChats } from '../types'
import Icon from './Icon.vue'
import Modal from './Modal.vue'

const props = defineProps<{ channel?: NotificationChannel }>()
const emit = defineEmits<{ close: []; saved: [channel: NotificationChannel, created: boolean] }>()

const editing = computed(() => !!props.channel)
const kind = ref<ChannelKind>(props.channel?.kind ?? 'telegram')
const name = ref(props.channel?.name ?? '')
const enabled = ref(props.channel?.enabled ?? true)
const options = reactive<ChannelOptions>({
  scope: 'mine', failed: true, succeeded: true, cancelled: false, min_minutes: 1, uploads: true,
  language: locale.value === 'zh' ? 'zh' : 'en',
  ...(props.channel?.options ?? {}),
})

// Telegram
const botToken = ref('')
const chatId = ref(props.channel?.target.chat_id ?? '')
const chatTitle = ref(props.channel?.target.chat_title ?? '')
const botUsername = ref(props.channel?.target.bot_username ?? '')
const found = ref<TelegramChats | null>(null)
const finding = ref(false)
const findError = ref('')

// Webhook
const url = ref('')
const format = ref<'json' | 'slack'>(props.channel?.target.format ?? 'json')
const secret = ref('')
const removeSecret = ref(false)

const error = ref('')
const busy = ref(false)

const canFind = computed(() => kind.value === 'telegram' && (botToken.value.trim() !== '' || editing.value))

async function findChats() {
  findError.value = ''
  finding.value = true
  try {
    const token = botToken.value.trim()
    found.value = await api.post<TelegramChats>('/notifications/telegram/chats',
      token ? { bot_token: token } : { channel_id: props.channel?.id })
    botUsername.value = found.value.bot.username
    if (found.value.chats.length === 1 && !chatId.value) pick(found.value.chats[0])
  } catch (e) {
    found.value = null
    findError.value = e instanceof ApiError && e.code === 'telegram_failed' ? t('notify.sendFailed', { error: e.message }) : errorText(e)
  } finally {
    finding.value = false
  }
}

function pick(chat: TelegramChat) {
  chatId.value = chat.id
  chatTitle.value = chat.title || (chat.username ? `@${chat.username}` : '')
}

function chatType(chat: TelegramChat): string {
  return t(chat.type === 'private' ? 'notify.tg.person' : chat.type === 'channel' ? 'notify.tg.channel' : 'notify.tg.group')
}

function body() {
  const common = { name: name.value.trim(), enabled: enabled.value, options: { ...options, min_minutes: Number(options.min_minutes) || 0 } }
  if (kind.value === 'telegram') {
    const telegram: Record<string, string> = { chat_id: chatId.value.trim(), chat_title: chatTitle.value, bot_username: botUsername.value }
    if (botToken.value.trim()) telegram.bot_token = botToken.value.trim()
    return { ...common, telegram }
  }
  const webhook: Record<string, string> = { format: format.value }
  if (url.value.trim()) webhook.url = url.value.trim()
  if (secret.value) webhook.secret = secret.value
  else if (removeSecret.value) webhook.secret = ''
  return { ...common, webhook }
}

async function submit() {
  error.value = ''
  busy.value = true
  try {
    const saved = props.channel
      ? await api.patch<NotificationChannel>(`/notifications/channels/${props.channel.id}`, body())
      : await api.post<NotificationChannel>('/notifications/channels', { kind: kind.value, ...body() })
    emit('saved', saved, !props.channel)
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Modal :title="editing ? t('notify.editTitle') : t('notify.newTitle')" wide @close="emit('close')">
    <form id="channel-form" class="stack" @submit.prevent="submit">
      <div v-if="!editing" class="field">
        <span class="label">{{ t('notify.where') }}</span>
        <div class="segmented">
          <label :class="{ active: kind === 'telegram' }"><input v-model="kind" type="radio" value="telegram" />{{ t('notify.kind.telegram') }}</label>
          <label :class="{ active: kind === 'webhook' }"><input v-model="kind" type="radio" value="webhook" />{{ t('notify.kind.webhook') }}</label>
        </div>
      </div>

      <template v-if="kind === 'telegram'">
        <ol v-if="!editing" class="steps muted">
          <li>{{ t('notify.tg.step1') }}</li>
          <li>{{ t('notify.tg.step2') }}</li>
          <li>{{ t('notify.tg.step3') }}</li>
        </ol>
        <div class="field">
          <label for="tg-token">{{ t('notify.tg.token') }}</label>
          <div class="row">
            <input
              id="tg-token"
              v-model="botToken"
              class="input grow"
              type="password"
              autocomplete="off"
              spellcheck="false"
              maxlength="100"
              :required="!editing"
              :placeholder="editing ? t('notify.tg.keepToken', { hint: channel?.target.token_hint ?? '' }) : '123456789:AA…'"
            />
            <button class="btn" type="button" :disabled="!canFind || finding" @click="findChats">
              <Icon name="search" :size="15" />{{ t('notify.tg.find') }}
            </button>
          </div>
        </div>
        <div v-if="findError" class="error-text" role="alert">{{ findError }}</div>
        <div v-if="found" class="stack" style="gap: 6px">
          <span class="label">{{ found.bot.username ? t('notify.tg.bot', { name: found.bot.username }) : t('notify.tg.chats') }}</span>
          <div v-if="!found.chats.length" class="muted">{{ t('notify.tg.noChats', { name: found.bot.username }) }}</div>
          <div class="chat-list">
            <button
              v-for="chat in found.chats"
              :key="chat.id"
              type="button"
              class="chat-option"
              :class="{ active: chat.id === chatId }"
              @click="pick(chat)"
            >
              <Icon :name="chat.id === chatId ? 'check' : chat.type === 'private' ? 'user' : 'users'" :size="16" />
              <span class="grow ellipsis">{{ chat.title || chat.username || chat.id }}</span>
              <span class="faint">{{ chatType(chat) }} · {{ chat.id }}</span>
            </button>
          </div>
        </div>
        <div class="field">
          <label for="tg-chat">{{ t('notify.tg.chat') }}</label>
          <input id="tg-chat" v-model="chatId" class="input" maxlength="40" spellcheck="false" required @input="chatTitle = ''" />
          <span class="hint">{{ chatTitle ? chatTitle + ' · ' : '' }}{{ t('notify.tg.chatHint') }}</span>
        </div>
      </template>

      <template v-else>
        <div class="field">
          <label for="wh-url">{{ t('notify.wh.url') }}</label>
          <input
            id="wh-url"
            v-model="url"
            class="input"
            type="url"
            maxlength="2048"
            spellcheck="false"
            :required="!editing"
            :placeholder="editing ? t('notify.wh.keepUrl', { hint: channel?.target.url_hint ?? '' }) : 'https://'"
          />
          <span class="hint">{{ t('notify.wh.urlHint') }}</span>
        </div>
        <div class="field">
          <label for="wh-format">{{ t('notify.wh.format') }}</label>
          <select id="wh-format" v-model="format" class="select">
            <option value="json">{{ t('notify.wh.format.json') }}</option>
            <option value="slack">{{ t('notify.wh.format.slack') }}</option>
          </select>
        </div>
        <div class="field">
          <label for="wh-secret">{{ t('notify.wh.secret') }}</label>
          <input
            id="wh-secret"
            v-model="secret"
            class="input"
            type="password"
            autocomplete="new-password"
            maxlength="256"
            :disabled="removeSecret"
            :placeholder="channel?.target.has_secret ? t('notify.wh.keepSecret') : ''"
          />
          <span class="hint">{{ t('notify.wh.secretHint') }}</span>
          <label v-if="channel?.target.has_secret" class="check"><input v-model="removeSecret" type="checkbox" />{{ t('notify.wh.removeSecret') }}</label>
        </div>
      </template>

      <div class="field">
        <label for="channel-name">{{ t('notify.name') }}</label>
        <input id="channel-name" v-model="name" class="input" maxlength="128" :placeholder="t('notify.namePlaceholder')" />
      </div>

      <fieldset class="stack notify-what">
        <legend class="label">{{ t('notify.what') }}</legend>
        <div class="segmented">
          <label :class="{ active: options.scope === 'mine' }"><input v-model="options.scope" type="radio" value="mine" />{{ t('notify.scope.mine') }}</label>
          <label :class="{ active: options.scope === 'all' }"><input v-model="options.scope" type="radio" value="all" />{{ t('notify.scope.all') }}</label>
        </div>
        <label class="check"><input v-model="options.failed" type="checkbox" />{{ t('notify.failed') }}</label>
        <div class="row" style="gap: 8px; flex-wrap: wrap">
          <label class="check"><input v-model="options.succeeded" type="checkbox" />{{ t('notify.succeeded') }}</label>
          <input
            v-model="options.min_minutes"
            class="input minutes-input"
            type="number"
            min="0"
            max="1440"
            :disabled="!options.succeeded"
            :aria-label="t('notify.minutes')"
          />
          <span class="muted">{{ t('notify.minutes') }}</span>
        </div>
        <label class="check"><input v-model="options.cancelled" type="checkbox" />{{ t('notify.cancelled') }}</label>
        <label class="check"><input v-model="options.uploads" type="checkbox" />{{ t('notify.uploads') }}</label>
        <span class="hint">{{ t('notify.whatHint') }}</span>
      </fieldset>

      <div class="share-grid">
        <div class="field">
          <label for="channel-lang">{{ t('notify.language') }}</label>
          <select id="channel-lang" v-model="options.language" class="select">
            <option value="en">English</option>
            <option value="zh">中文</option>
          </select>
        </div>
        <div v-if="editing" class="field">
          <span class="label">{{ t('notify.status') }}</span>
          <label class="check" style="height: 36px"><input v-model="enabled" type="checkbox" />{{ t('notify.enabled') }}</label>
        </div>
      </div>
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="channel-form" :disabled="busy">
        <Icon name="check" :size="15" />{{ editing ? t('common.save') : t('notify.saveAndTest') }}
      </button>
    </template>
  </Modal>
</template>
