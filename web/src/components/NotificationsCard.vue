<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- The account's notification channels: Telegram chats and webhooks that hear about jobs and uploads. -->
<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ApiError, api } from '../api'
import { formatDate } from '../format'
import { errorText, t } from '../i18n'
import { notify, notifyError } from '../toast'
import type { NotificationChannel, NotificationEntry } from '../types'
import ChannelDialog from './ChannelDialog.vue'
import ConfirmDialog from './ConfirmDialog.vue'
import Icon from './Icon.vue'
import Modal from './Modal.vue'

const items = ref<NotificationChannel[]>([])
const editing = ref<NotificationChannel | null>(null)
const adding = ref(false)
const removing = ref<NotificationChannel | null>(null)
const testing = ref<number | null>(null)
const history = ref<{ channel: NotificationChannel; items: NotificationEntry[] } | null>(null)

async function load() {
  try {
    items.value = (await api.get<{ items: NotificationChannel[] }>('/notifications/channels')).items
  } catch (e) {
    notifyError(e)
  }
}

function title(c: NotificationChannel): string {
  if (c.name) return c.name
  if (c.kind === 'telegram') return c.target.chat_title || t('notify.kind.telegram')
  return c.target.url_hint || t('notify.kind.webhook')
}

function where(c: NotificationChannel): string {
  if (c.kind === 'telegram') {
    const parts = [t('notify.kind.telegram'), c.target.chat_title || c.target.chat_id || '']
    if (c.target.bot_username) parts.push(`@${c.target.bot_username}`)
    return parts.filter(Boolean).join(' · ')
  }
  const parts = [t('notify.kind.webhook'), c.target.url_hint ?? '']
  if (c.target.format === 'slack') parts.push(t('notify.wh.textOnly'))
  if (c.target.has_secret) parts.push(t('notify.wh.signed'))
  return parts.join(' · ')
}

function what(c: NotificationChannel): string {
  const o = c.options
  const parts = [o.scope === 'all' ? t('notify.scope.all') : t('notify.scope.mine')]
  const endings = []
  if (o.failed) endings.push(t('notify.short.failed'))
  if (o.succeeded) endings.push(o.min_minutes ? t('notify.short.succeededAfter', { n: o.min_minutes }) : t('notify.short.succeeded'))
  if (o.cancelled) endings.push(t('notify.short.cancelled'))
  parts.push(endings.length ? endings.join(t('notify.short.and')) : t('notify.short.noJobs'))
  if (o.uploads) parts.push(t('notify.short.uploads'))
  return parts.join(' · ')
}

// The latest attempt failed (a later success clears the error).
function failing(c: NotificationChannel): boolean {
  return !!c.last_error && !!c.last_error_at && (!c.last_sent_at || c.last_error_at > c.last_sent_at)
}

async function test(c: NotificationChannel) {
  testing.value = c.id
  try {
    await api.post(`/notifications/channels/${c.id}/test`)
    notify(t('notify.testSent'), 'success', 4000)
  } catch (e) {
    notify(e instanceof ApiError && e.code === 'delivery_failed' ? t('notify.sendFailed', { error: e.message }) : errorText(e), 'error', 10000)
  } finally {
    testing.value = null
    await load()
  }
}

async function saved(channel: NotificationChannel, created: boolean) {
  adding.value = false
  editing.value = null
  await load()
  if (created) await test(channel) // a new channel is checked at once
  else notify(t('notify.saved'), 'success', 2500)
}

async function showHistory(c: NotificationChannel) {
  try {
    const result = await api.get<{ items: NotificationEntry[] }>(`/notifications/channels/${c.id}/history`)
    history.value = { channel: c, items: result.items }
  } catch (e) {
    notifyError(e)
  }
}

async function remove() {
  if (!removing.value) return
  await api.del(`/notifications/channels/${removing.value.id}`)
  await load()
}

onMounted(load)
</script>

<template>
  <div class="card">
    <div class="row" style="margin-bottom: 4px">
      <h2 class="grow" style="margin: 0">{{ t('notify.title') }}</h2>
      <button class="btn btn-sm" :disabled="items.length >= 10" @click="adding = true"><Icon name="plus" :size="15" />{{ t('notify.add') }}</button>
    </div>
    <p class="muted" style="margin: 0 0 12px">{{ t('notify.hint') }}</p>
    <div v-if="!items.length" class="faint">{{ t('notify.none') }}</div>
    <div class="device-list">
      <div v-for="c in items" :key="c.id" class="device-row channel-row">
        <Icon :name="c.kind === 'telegram' ? 'send' : 'globe'" :size="22" class="faint" />
        <div class="grow" style="min-width: 0">
          <div class="row" style="gap: 8px">
            <strong class="ellipsis">{{ title(c) }}</strong>
            <span v-if="!c.enabled" class="badge">{{ t('notify.off') }}</span>
            <span v-else-if="failing(c)" class="badge bad">{{ t('notify.state.failed') }}</span>
          </div>
          <div class="faint device-meta ellipsis">{{ where(c) }}</div>
          <div class="faint device-meta">{{ what(c) }}</div>
          <div v-if="failing(c)" class="error-text device-meta">
            {{ t('notify.lastError', { when: formatDate(c.last_error_at!), error: c.last_error }) }}
          </div>
          <div v-else class="faint device-meta">{{ c.last_sent_at ? t('notify.lastSent', { when: formatDate(c.last_sent_at) }) : t('notify.neverSent') }}</div>
        </div>
        <div class="row channel-actions" style="gap: 2px">
          <button class="btn btn-sm" :disabled="testing === c.id || !c.enabled" @click="test(c)"><Icon name="send" :size="15" />{{ t('notify.test') }}</button>
          <button class="btn btn-sm btn-ghost icon-btn" :title="t('notify.history')" :aria-label="t('notify.history')" @click="showHistory(c)"><Icon name="list" :size="15" /></button>
          <button class="btn btn-sm btn-ghost icon-btn" :title="t('notify.edit')" :aria-label="t('notify.edit')" @click="editing = c"><Icon name="edit" :size="15" /></button>
          <button class="btn btn-sm btn-ghost icon-btn" :title="t('notify.delete')" :aria-label="t('notify.delete')" @click="removing = c"><Icon name="trash" :size="15" /></button>
        </div>
      </div>
    </div>
  </div>

  <ChannelDialog v-if="adding" @close="adding = false" @saved="saved" />
  <ChannelDialog v-if="editing" :channel="editing" @close="editing = null" @saved="saved" />
  <Modal v-if="history" :title="t('notify.historyTitle', { name: title(history.channel) })" wide @close="history = null">
    <p class="muted" style="margin: 0 0 12px">{{ t('notify.historyHint') }}</p>
    <div v-if="!history.items.length" class="faint">{{ t('notify.noHistory') }}</div>
    <div v-else class="table-wrap">
      <table class="table">
        <thead>
          <tr>
            <th>{{ t('notify.message') }}</th>
            <th>{{ t('notify.stateHeader') }}</th>
            <th class="hide-narrow">{{ t('notify.time') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="h in history.items" :key="h.id">
            <td>
              <div>{{ h.title }}</div>
              <div v-if="h.error" class="error-text" style="font-size: 12px">{{ h.error }}</div>
            </td>
            <td class="nowrap">
              <span class="badge" :class="{ ok: h.state === 'sent', bad: h.state === 'failed', running: h.state === 'pending' || h.state === 'sending' }">
                {{ t(`notify.state.${h.state}`) }}
              </span>
              <div v-if="h.state === 'pending' && h.next_attempt_at" class="faint" style="font-size: 12px">
                {{ t(h.attempts ? 'notify.nextTry' : 'notify.sendsAt', { when: formatDate(h.next_attempt_at) }) }}
              </div>
              <div v-else-if="h.attempts > 1" class="faint" style="font-size: 12px">{{ t('notify.attempts', { n: h.attempts }) }}</div>
            </td>
            <td class="hide-narrow muted nowrap">{{ formatDate(h.sent_at ?? h.created_at) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <template #footer>
      <button class="btn" type="button" @click="history = null">{{ t('common.close') }}</button>
    </template>
  </Modal>
  <ConfirmDialog
    v-if="removing"
    :title="t('notify.delete')"
    :message="t('notify.confirmDelete', { name: title(removing) })"
    :confirm-text="t('notify.delete')"
    danger
    :action="remove"
    @close="removing = null"
  />
</template>
