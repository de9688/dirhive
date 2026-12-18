<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api } from '../../api'
import Icon from '../../components/Icon.vue'
import { formatDate } from '../../format'
import { t } from '../../i18n'
import { notifyError } from '../../toast'
import type { AuditEvent, Page } from '../../types'

const events = ref<AuditEvent[]>([])
const nextBefore = ref<number | null>(null)
const username = ref('')
const action = ref('')
const loading = ref(false)

async function load(more = false) {
  loading.value = true
  try {
    const page = await api.get<Page<AuditEvent>>('/audit', {
      username: username.value.trim(), action: action.value.trim(), limit: 100,
      before_id: more ? nextBefore.value : undefined,
    })
    events.value = more ? [...events.value, ...page.items] : page.items
    nextBefore.value = page.next_before_id ?? null
  } catch (e) {
    notifyError(e)
  } finally {
    loading.value = false
  }
}

function details(event: AuditEvent): string {
  const entries = Object.entries(event.details ?? {})
  return entries.length ? entries.map(([k, v]) => `${k}: ${typeof v === 'string' ? v : JSON.stringify(v)}`).join(' · ') : ''
}

onMounted(() => load())
</script>

<template>
  <header class="topbar">
    <h1 class="grow">{{ t('audit.title') }}</h1>
    <form class="toolbar" @submit.prevent="load()">
      <input v-model="username" class="input" style="width: 140px" :placeholder="t('audit.filterUser')" />
      <input v-model="action" class="input" style="width: 200px" :placeholder="t('audit.filterAction')" />
      <button class="btn icon-btn" type="submit" :title="t('common.refresh')"><Icon name="refresh" :size="17" /></button>
    </form>
  </header>
  <section class="content">
    <div v-if="!loading && !events.length" class="card empty"><div class="title">{{ t('audit.empty') }}</div></div>
    <div v-else-if="events.length" class="table-wrap">
      <table class="table">
        <thead>
          <tr>
            <th>{{ t('audit.time') }}</th>
            <th>{{ t('audit.user') }}</th>
            <th>{{ t('audit.action') }}</th>
            <th class="hide-narrow">{{ t('audit.target') }}</th>
            <th class="hide-narrow">{{ t('audit.ip') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="event in events" :key="event.id">
            <td class="muted nowrap">{{ formatDate(event.created_at) }}</td>
            <td>{{ event.username || '—' }}</td>
            <td>
              <code>{{ event.action }}</code>
              <span v-if="event.outcome !== 'success'" class="badge bad" style="margin-left: 6px">{{ event.outcome }}</span>
              <div v-if="details(event)" class="faint mono" style="font-size: 12px; word-break: break-all">{{ details(event) }}</div>
            </td>
            <td class="hide-narrow muted">{{ event.target_type }}{{ event.target_id ? ` ${event.target_id}` : '' }}</td>
            <td class="hide-narrow muted mono">{{ event.ip }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="nextBefore" style="text-align: center; margin-top: 12px">
      <button class="btn" :disabled="loading" @click="load(true)">{{ t('common.loadMore') }}</button>
    </div>
  </section>
</template>
