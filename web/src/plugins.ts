// SPDX-License-Identifier: AGPL-3.0-only
// The enabled plugins and their pages, as the server lists them for the signed-in user.
import { reactive } from 'vue'
import { api } from './api'
import { locale } from './i18n'

export interface PluginPage {
  id: string
  title: Record<string, string>
  icon: string
  module_url: string
}

export interface PluginInfo {
  name: string
  version: string
  title: Record<string, string>
  pages: PluginPage[]
  permissions: { name: string; description: Record<string, string> }[]
}

export const plugins = reactive({ items: [] as PluginInfo[] })

export async function loadPlugins(): Promise<void> {
  try {
    plugins.items = (await api.get<{ items: PluginInfo[] }>('/plugins')).items
  } catch {
    plugins.items = [] // the core works without them
  }
}

/** A plugin's text in the current language, else English, else anything it has. */
export function localText(text: Record<string, string>): string {
  return text[locale.value] ?? text.en ?? Object.values(text)[0] ?? ''
}
