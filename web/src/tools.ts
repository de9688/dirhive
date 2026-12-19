// SPDX-License-Identifier: AGPL-3.0-only
// The text and archive tools, in one list for the tools menu, the toolbox page and the
// file page's "tool picked" banner. A tool's key is "text:<tab>" or "archive:<name>".
import type { TextTool } from './components/TextToolsDialog.vue'

export const TEXT_TOOLS: TextTool[] = ['merge', 'structure', 'split', 'compare', 'join', 'append', 'stats']
export const ARCHIVE_TOOLS = ['extract', 'open', 'clean', 'convert', 'pack', 'addTo'] as const
export type ArchiveTool = (typeof ARCHIVE_TOOLS)[number]

/** What a tool works on, which says what to tick for it. */
export type ToolNeed = 'textOrFolder' | 'oneText' | 'twoTexts' | 'oneArchive' | 'files'

export const TOOL_NEEDS: Record<string, ToolNeed> = {
  'text:merge': 'textOrFolder', 'text:structure': 'textOrFolder', 'text:stats': 'textOrFolder',
  'text:split': 'oneText', 'text:compare': 'twoTexts', 'text:join': 'twoTexts', 'text:append': 'twoTexts',
  'archive:extract': 'oneArchive', 'archive:open': 'oneArchive', 'archive:clean': 'oneArchive',
  'archive:convert': 'oneArchive', 'archive:pack': 'files', 'archive:addTo': 'files',
}

export const TOOL_KEYS: string[] = [...TEXT_TOOLS.map((t) => `text:${t}`), ...ARCHIVE_TOOLS.map((a) => `archive:${a}`)]

export function isToolKey(key: unknown): key is string {
  return typeof key === 'string' && TOOL_KEYS.includes(key)
}

/** The i18n keys for a tool's name and its line on what it does. */
export function toolLabelKey(key: string): string {
  const [kind, name] = key.split(':')
  return kind === 'text' ? `textTools.tab.${name}` : `tools.archive.${name}`
}
export function toolDescKey(key: string): string {
  const [kind, name] = key.split(':')
  return kind === 'text' ? `textTools.about.${name}` : `tools.archive.${name}Desc`
}
