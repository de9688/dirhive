<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Your share links (administrators: everyone's), to copy, change or delete. -->
<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { api, shareLink } from '../api'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import Icon from '../components/Icon.vue'
import ShareDialog from '../components/ShareDialog.vue'
import { formatDate, formatSize } from '../format'
import { hasKey, t } from '../i18n'
import { session } from '../session'
import { notify, notifyError } from '../toast'
import type { Share } from '../types'

const items = ref<Share[]>([])
const loaded = ref(false)
const everyone = ref(false)
const editing = ref<Share | null>(null)
const deleting = ref<Share | null>(null)
const filter = ref<'all' | 'working' | 'not-working'>('all')

const shown = computed(() => items.value.filter((s) =>
  filter.value === 'all' || (filter.value === 'working') === (!s.problem || s.problem === 'full')))

async function load() {
  try {
    items.value = (await api.get<{ items: Share[] }>('/shares', everyone.value ? { all: true } : {})).items
  } catch (e) {
    notifyError(e)
  } finally {
    loaded.value = true
  }
}

async function copy(share: Share) {
  try {
    await navigator.clipboard.writeText(shareLink(share))
    notify(t('share.copied'), 'success', 2500)
  } catch {
    window.prompt(t('share.copyByHand'), shareLink(share))
  }
}

async function remove() {
  if (!deleting.value) return
  await api.del(`/shares/${deleting.value.id}`)
  await load()
}

function problemText(problem: string): string {
  const key = `share.problem.${problem}`
  return hasKey(key) ? t(key) : problem
}

function folderOf(share: Share) {
  const parts = share.path ? share.path.split('/') : []
  if (share.is_dir) return { name: 'files', params: { id: share.location_id, path: parts } }
  return { name: 'files', params: { id: share.location_id, path: parts.slice(0, -1) }, query: { select: share.name } }
}

watch(everyone, load)
onMounted(load)
</script>

<template>
  <header class="topbar">
    <h1 class="grow">{{ t('shares.title') }}</h1>
    <select v-model="filter" class="select select-sm" style="width: auto">
      <option value="all">{{ t('shares.filter.all') }}</option>
      <option value="working">{{ t('shares.filter.working') }}</option>
      <option value="not-working">{{ t('shares.filter.notWorking') }}</option>
    </select>
    <label v-if="session.user?.is_admin" class="check" style="margin-left: 12px"><input v-model="everyone" type="checkbox" />{{ t('shares.everyone') }}</label>
  </header>
  <section class="content">
    <p class="hint-text" style="margin: 0 0 12px">{{ t('shares.hint') }}</p>
    <div v-if="loaded && !shown.length" class="card empty">
      <Icon name="share" :size="40" />
      <div class="title">{{ t('shares.none') }}</div>
      <p>{{ t('shares.noneHint') }}</p>
    </div>
    <div v-else-if="shown.length" class="table-wrap">
      <table class="table">
        <thead>
          <tr>
            <th>{{ t('shares.item') }}</th>
            <th class="hide-narrow">{{ t('shares.kind') }}</th>
            <th v-if="everyone" class="hide-narrow">{{ t('shares.owner') }}</th>
            <th class="hide-narrow">{{ t('share.expires') }}</th>
            <th class="hide-narrow">{{ t('shares.use') }}</th>
            <th>{{ t('shares.state') }}</th>
            <th />
          </tr>
        </thead>
        <tbody>
          <tr v-for="share in shown" :key="share.id">
            <td class="result-cell">
              <div class="name-cell">
                <Icon :name="share.is_dir ? 'folder' : 'file'" :class="share.is_dir ? 'icon-folder' : 'icon-file'" />
                <div class="stack result-name">
                  <span class="name">
                    {{ share.name }}
                    <Icon v-if="share.has_password" name="lock" :size="12" class="faint" />
                  </span>
                  <router-link class="result-path" :to="folderOf(share)">{{ share.location }}{{ share.path ? ` / ${share.path}` : '' }}</router-link>
                  <span v-if="share.note" class="faint ellipsis" style="font-size: 12px">{{ share.note }}</span>
                </div>
              </div>
            </td>
            <td class="hide-narrow nowrap">
              <span class="badge" :class="share.kind === 'upload' ? 'accent' : ''">{{ t(`share.kind.${share.kind}`) }}</span>
            </td>
            <td v-if="everyone" class="hide-narrow muted">{{ share.created_by?.username }}</td>
            <td class="hide-narrow muted nowrap">{{ share.expires_at ? formatDate(share.expires_at) : t('share.noExpiry') }}</td>
            <td class="hide-narrow muted nowrap">
              <template v-if="share.kind === 'download'">
                {{ share.max_downloads ? t('share.downloadsOf', { n: share.downloads, max: share.max_downloads }) : t('share.downloads', { n: share.downloads }) }}
              </template>
              <template v-else>{{ t('share.uploadsCount', { n: share.uploads, size: formatSize(share.uploaded_bytes) }) }}</template>
            </td>
            <td class="nowrap">
              <span v-if="!share.problem" class="badge ok">{{ t('shares.working') }}</span>
              <span v-else class="badge" :class="share.problem === 'full' ? 'accent' : 'bad'">{{ problemText(share.problem) }}</span>
            </td>
            <td class="nowrap" style="text-align: right">
              <button class="btn btn-sm btn-ghost icon-btn" :title="t('common.copy')" @click="copy(share)"><Icon name="copy" :size="15" /></button>
              <button class="btn btn-sm btn-ghost icon-btn" :title="t('common.edit')" @click="editing = share"><Icon name="edit" :size="15" /></button>
              <button class="btn btn-sm btn-ghost icon-btn" :title="t('share.delete')" @click="deleting = share"><Icon name="trash" :size="15" /></button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
  <ShareDialog v-if="editing" :share="editing" @close="editing = null" @changed="load" />
  <ConfirmDialog
    v-if="deleting"
    :title="t('share.delete')"
    :message="t('shares.confirmDelete', { name: deleting.name })"
    :confirm-text="t('share.delete')"
    danger
    :action="remove"
    @close="deleting = null"
  />
</template>
