<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { computed } from 'vue'
import { formatSize } from '../format'
import { t } from '../i18n'
import { cancel, clearFinished, replace, replaceAll, retry, skip, skipAll, summary, uploads } from '../uploads'
import Icon from './Icon.vue'

const stats = computed(() => summary())
</script>

<template>
  <div v-if="uploads.open && uploads.items.length" class="uploads">
    <div class="uploads-head">
      <Icon name="upload" :size="16" />
      <span class="grow">{{ t('upload.title') }} · {{ t('upload.done', { done: stats.done, total: stats.total }) }}</span>
      <button class="btn btn-ghost btn-sm icon-btn" :disabled="stats.active" :title="t('common.close')" @click="clearFinished">
        <Icon name="x" :size="15" />
      </button>
    </div>
    <div v-if="stats.conflicts > 1" class="upload-item row" style="flex-direction: row; align-items: center">
      <span class="grow" style="color: var(--accent-strong)">{{ t('upload.conflicts', { n: stats.conflicts }) }}</span>
      <button class="btn btn-sm" @click="replaceAll">{{ t('upload.replaceAll') }}</button>
      <button class="btn btn-sm btn-ghost" @click="skipAll">{{ t('upload.skipAll') }}</button>
    </div>
    <div class="uploads-list">
      <div v-for="item in uploads.items" :key="item.id" class="upload-item">
        <div class="row">
          <span class="grow name" :title="item.path">{{ item.relPath }}</span>
          <span class="muted nowrap">{{ formatSize(item.file.size) }}</span>
          <button
            v-if="item.state === 'waiting' || item.state === 'uploading'"
            class="btn btn-ghost btn-sm icon-btn"
            :title="t('upload.cancel')"
            @click="cancel(item)"
          >
            <Icon name="x" :size="14" />
          </button>
        </div>
        <div v-if="item.state === 'uploading'" class="progress">
          <div :style="{ width: `${item.file.size ? Math.round((100 * item.loaded) / item.file.size) : 100}%` }" />
        </div>
        <div v-if="item.state === 'uploading' && item.retrying" class="faint">{{ t('upload.retrying') }}</div>
        <div v-else-if="item.state === 'conflict'" class="row">
          <span class="grow" style="color: var(--accent-strong)">{{ t('upload.exists') }}</span>
          <button class="btn btn-sm" @click="replace(item)">{{ t('upload.replace') }}</button>
          <button class="btn btn-sm btn-ghost" @click="skip(item)">{{ t('upload.skip') }}</button>
        </div>
        <div v-else-if="item.state === 'failed'" class="row">
          <span class="grow error-text">{{ t('upload.failed') }}: {{ item.error }}</span>
          <button class="btn btn-sm" @click="retry(item)">{{ t('upload.retry') }}</button>
        </div>
        <div v-else-if="item.state === 'done'" class="row" style="color: var(--success)"><Icon name="check" :size="14" />{{ t('upload.finished') }}</div>
        <div v-else-if="item.state === 'waiting'" class="faint">{{ t('upload.waiting') }}</div>
        <div v-else class="faint">{{ t('upload.skip') }}</div>
      </div>
    </div>
  </div>
</template>
