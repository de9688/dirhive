<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { onMounted } from 'vue'
import { useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import { formatCount, formatDate, formatSize } from '../format'
import { t } from '../i18n'
import { refreshLocations, session } from '../session'

const router = useRouter()

onMounted(async () => {
  await refreshLocations().catch(() => undefined)
  // With one location there is nothing to choose: go straight to its files.
  if (session.locations.length === 1) {
    router.replace({ name: 'files', params: { id: session.locations[0].id, path: [] } })
  }
})
</script>

<template>
  <header class="topbar"><h1>{{ t('home.title') }}</h1></header>
  <section class="content">
    <div v-if="!session.locations.length" class="card empty">
      <Icon name="database" :size="40" />
      <div class="title">{{ t('home.empty') }}</div>
      <template v-if="session.user?.is_admin">
        <p>{{ t('home.emptyAdmin') }}</p>
        <router-link class="btn btn-primary" :to="{ name: 'admin-locations' }"><Icon name="plus" />{{ t('home.addLocation') }}</router-link>
      </template>
    </div>
    <div v-else class="table-wrap">
      <table class="table">
        <thead>
          <tr>
            <th>{{ t('common.name') }}</th>
            <th class="num">{{ t('common.size') }}</th>
            <th class="num hide-narrow">{{ t('locations.contents') }}</th>
            <th class="hide-narrow">{{ t('locations.lastIndexed') }}</th>
            <th>{{ t('common.status') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="loc in session.locations" :key="loc.id">
            <td>
              <router-link class="name-cell" :to="{ name: 'files', params: { id: loc.id, path: [] } }">
                <Icon name="database" class="icon-folder" /><span class="name">{{ loc.name }}</span>
              </router-link>
            </td>
            <td class="num">{{ formatSize(loc.size) }}</td>
            <td class="num hide-narrow muted">
              <template v-if="loc.files !== null">{{ t('files.contents', { files: formatCount(loc.files), dirs: formatCount(loc.dirs) }) }}</template>
            </td>
            <td class="hide-narrow muted">{{ loc.last_indexed_at ? formatDate(loc.last_indexed_at) : t('home.notIndexed') }}</td>
            <td>
              <span class="badge" :class="loc.access === 'read' ? '' : 'accent'">{{ t(`access.${loc.access}`) }}</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>
