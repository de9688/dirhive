<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- The browsers signed in to this account, and signing them out. -->
<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api } from '../api'
import { describeAgent, formatDate } from '../format'
import { t } from '../i18n'
import { notify, notifyError } from '../toast'
import type { SignedInBrowser } from '../types'
import ConfirmDialog from './ConfirmDialog.vue'
import Icon from './Icon.vue'

const items = ref<SignedInBrowser[]>([])
const ending = ref<SignedInBrowser | null>(null)
const endingOthers = ref(false)

async function load() {
  try {
    items.value = (await api.get<{ items: SignedInBrowser[] }>('/auth/sessions')).items
  } catch (e) {
    notifyError(e)
  }
}

function label(item: SignedInBrowser): string {
  const { browser, system } = describeAgent(item.user_agent)
  if (!browser && !system) return item.user_agent || t('devices.unknown')
  return [browser || t('devices.unknownBrowser'), system].filter(Boolean).join(' · ')
}

function icon(item: SignedInBrowser): string {
  return /iPhone|Android|Mobile/.test(item.user_agent) ? 'phone' : 'monitor'
}

async function end() {
  if (!ending.value) return
  await api.del(`/auth/sessions/${ending.value.id}`)
  await load()
}

async function endOthers() {
  const result = await api.post<{ ended: number }>('/auth/sessions/end-others')
  notify(t('devices.endedOthers', { n: result.ended }), 'success')
  await load()
}

onMounted(load)
defineExpose({ load })
</script>

<template>
  <div class="card">
    <div class="row" style="margin-bottom: 4px">
      <h2 class="grow" style="margin: 0">{{ t('devices.title') }}</h2>
      <button v-if="items.length > 1" class="btn btn-sm" @click="endingOthers = true">{{ t('devices.endOthers') }}</button>
    </div>
    <p class="muted" style="margin: 0 0 12px">{{ t('devices.hint') }}</p>
    <div class="device-list">
      <div v-for="item in items" :key="item.id" class="device-row">
        <Icon :name="icon(item)" :size="22" class="faint" />
        <div class="grow" style="min-width: 0">
          <div class="row" style="gap: 8px">
            <strong class="ellipsis" :title="item.user_agent">{{ label(item) }}</strong>
            <span v-if="item.current" class="badge ok">{{ t('devices.current') }}</span>
          </div>
          <div class="faint device-meta">
            {{ t('devices.lastSeen', { when: formatDate(item.last_seen_at), ip: item.last_ip }) }}
            <span class="hide-narrow"> · {{ t('devices.signedIn', { when: formatDate(item.created_at) }) }}</span>
          </div>
        </div>
        <button v-if="!item.current" class="btn btn-sm" @click="ending = item">{{ t('devices.end') }}</button>
      </div>
    </div>
  </div>
  <ConfirmDialog
    v-if="ending"
    :title="t('devices.end')"
    :message="t('devices.confirmEnd', { name: label(ending) })"
    :confirm-text="t('devices.end')"
    danger
    :action="end"
    @close="ending = null"
  />
  <ConfirmDialog
    v-if="endingOthers"
    :title="t('devices.endOthers')"
    :message="t('devices.confirmEndOthers')"
    :confirm-text="t('devices.endOthers')"
    danger
    :action="endOthers"
    @close="endingOthers = false"
  />
</template>
