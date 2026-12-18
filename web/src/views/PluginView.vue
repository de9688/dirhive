<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- A plugin's page: its ES module is imported and mounted into this element. -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { api } from '../api'
import { followJob } from '../jobs'
import { errorText, locale, t } from '../i18n'
import { localText, plugins } from '../plugins'
import { session } from '../session'
import { notify } from '../toast'

type Cleanup = void | (() => void)
interface PluginModule {
  mount: (element: HTMLElement, host: unknown) => Cleanup | Promise<Cleanup>
}

const route = useRoute()
const root = ref<HTMLElement | null>(null)
const error = ref('')
let cleanup: (() => void) | null = null
let generation = 0

const page = computed(() => {
  const plugin = plugins.items.find((p) => p.name === route.params.plugin)
  return plugin?.pages.find((pg) => pg.id === route.params.page) ?? null
})

function unmount() {
  try {
    cleanup?.()
  } catch (e) {
    console.error(e)
  }
  cleanup = null
  root.value?.replaceChildren()
}

async function mount() {
  const mine = ++generation
  unmount()
  error.value = ''
  const current = page.value
  if (!current || !root.value) {
    error.value = t('plugin.notFound')
    return
  }
  try {
    const module = (await import(/* @vite-ignore */ current.module_url)) as PluginModule
    if (mine !== generation || !root.value) return
    // What a plugin page gets. Keep this stable: plugins are built against it.
    const host = {
      api,
      locale: locale.value,
      user: session.user,
      locations: session.locations,
      notify,
      followJob,
      t: localText,
    }
    const result = await module.mount(root.value, host)
    if (mine !== generation) {
      if (typeof result === 'function') result()
      return
    }
    cleanup = typeof result === 'function' ? result : null
  } catch (e) {
    if (mine === generation) {
      error.value = t('plugin.loadFailed', { error: errorText(e) })
      console.error(e)
    }
  }
}

watch([page, locale, root], () => void mount(), { immediate: true })
onBeforeUnmount(() => {
  generation++
  unmount()
})
</script>

<template>
  <div v-if="error" class="empty" role="alert">{{ error }}</div>
  <div ref="root" class="plugin-page" :data-plugin="route.params.plugin" />
</template>
