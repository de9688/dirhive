<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- The toolbox: every text and archive tool, each opening the file page with that tool picked. -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import { t, type Key } from '../i18n'
import { can, session } from '../session'
import { TOOL_KEYS, TOOL_NEEDS, toolDescKey, toolLabelKey } from '../tools'

const route = useRoute()
const router = useRouter()

const writable = computed(() => session.locations.filter((l) => l.enabled && can(l, 'write')))

function defaultLocation(): number | null {
  const wanted = Number(route.query.loc)
  if (wanted && writable.value.some((l) => l.id === wanted)) return wanted
  return writable.value[0]?.id ?? null
}

const locationId = ref<number | null>(defaultLocation())
const folder = ref('')

// Locations may arrive after the page opens, or the chosen one may stop being writable.
watch(writable, (list) => {
  if (locationId.value === null || !list.some((l) => l.id === locationId.value)) locationId.value = defaultLocation()
})

const groups = computed(() => [
  { title: t('tools.text'), icon: 'file', keys: TOOL_KEYS.filter((k) => k.startsWith('text:')) },
  { title: t('tools.archives'), icon: 'archive', keys: TOOL_KEYS.filter((k) => k.startsWith('archive:')) },
])

function cleanFolder(): string {
  return folder.value.trim().replace(/^\/+|\/+$/g, '')
}

function use(key: string) {
  if (locationId.value === null) return
  const path = cleanFolder()
  router.push({ name: 'files', params: { id: String(locationId.value), path: path ? path.split('/') : [] }, query: { tool: key } })
}
</script>

<template>
  <header class="topbar">
    <h1 class="grow">{{ t('toolbox.title') }}</h1>
  </header>
  <section class="content">
    <p class="hint-text" style="margin: 0 0 16px">{{ t('toolbox.intro') }}</p>
    <div v-if="!writable.length" class="card empty">
      <Icon name="database" :size="40" />
      <div class="title">{{ t('toolbox.noLocations') }}</div>
    </div>
    <template v-else>
      <div class="toolbox-where">
        <div v-if="writable.length > 1" class="field">
          <label for="toolbox-location">{{ t('toolbox.location') }}</label>
          <select id="toolbox-location" v-model.number="locationId" class="select">
            <option v-for="loc in writable" :key="loc.id" :value="loc.id">{{ loc.name }}</option>
          </select>
        </div>
        <div class="field">
          <label for="toolbox-folder">{{ t('toolbox.folder') }}</label>
          <input id="toolbox-folder" v-model="folder" class="input" placeholder="/" @blur="folder = cleanFolder()" />
        </div>
      </div>
      <div v-for="group in groups" :key="group.title" class="toolbox-group">
        <h2 class="toolbox-heading"><Icon :name="group.icon" :size="18" />{{ group.title }}</h2>
        <div class="toolbox-grid">
          <div v-for="key in group.keys" :key="key" class="card toolbox-card">
            <div class="toolbox-name">
              <Icon :name="group.icon" :size="16" :class="group.icon === 'file' ? 'icon-file' : 'icon-folder'" />
              {{ t(toolLabelKey(key) as Key) }}
            </div>
            <p class="toolbox-desc">{{ t(toolDescKey(key) as Key) }}</p>
            <p class="toolbox-need">{{ t(`toolbox.need.${TOOL_NEEDS[key]}` as Key) }}</p>
            <div>
              <button class="btn btn-sm btn-primary" @click="use(key)">{{ t('toolbox.use') }}</button>
            </div>
          </div>
        </div>
      </div>
    </template>
  </section>
</template>

<style scoped>
.toolbox-where { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 20px; }
.toolbox-where .field { flex: 0 1 280px; min-width: 200px; }
.toolbox-group + .toolbox-group { margin-top: 24px; }
.toolbox-heading { display: flex; align-items: center; gap: 8px; font-size: 15px; font-weight: 600; margin: 0 0 12px; }
.toolbox-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 12px; }
.toolbox-card { display: flex; flex-direction: column; gap: 8px; padding: 16px; }
.toolbox-card + .toolbox-card { margin-top: 0; }
.toolbox-name { display: flex; align-items: center; gap: 8px; font-weight: 600; }
.toolbox-desc { margin: 0; font-size: 13px; color: var(--muted); flex: 1; }
.toolbox-need { margin: 0; font-size: 12px; color: var(--faint); background: var(--accent-soft); border-radius: var(--radius); padding: 4px 8px; align-self: flex-start; }
</style>
