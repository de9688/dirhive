// SPDX-License-Identifier: AGPL-3.0-only
// Which entries of an archive a rule chooses: the same as dirhive/archive_rules.py, for
// showing what will be extracted or removed before the job starts. Keep them in step.
import type { ArchiveEntry } from './types'

export interface RuleSet { extensions: string[]; patterns: string[] }

export function cleanPath(name: string): string {
  return name.replace(/\\/g, '/').split('/').filter((p) => p && p !== '.').join('/')
}

/** Words typed into a box, split at commas, semicolons, spaces and new lines. */
export function words(text: string, keepSpaces = false): string[] {
  const parts = keepSpaces ? text.split(/[\n;,]+/) : text.split(/[\s;,]+/)
  return parts.map((w) => w.trim()).filter(Boolean)
}

export function parseRules(extensions: string[], patterns: string[]): RuleSet {
  const exts = [...new Set(extensions.map((e) => e.trim().replace(/^\*+/, '').replace(/^\.+/, '').toLowerCase()).filter(Boolean))].sort()
  const pats: string[] = []
  for (const raw of patterns) {
    let text = raw.trim().replace(/\\/g, '/')
    while (text.startsWith('./')) text = text.slice(2)
    text = text.replace(/^\/+/, '')
    if (text && !pats.includes(text)) pats.push(text)
  }
  return { extensions: exts, patterns: pats }
}

/** What macOS adds to the archives it makes: __MACOSX, ._name files and .DS_Store. */
export function isMacJunk(name: string): boolean {
  const parts = cleanPath(name).toLowerCase().split('/')
  const last = parts[parts.length - 1]
  return parts.includes('__macosx') || last === '.ds_store' || last.startsWith('._')
}

export function isEmpty(rules: RuleSet): boolean {
  return !rules.extensions.length && !rules.patterns.length
}

/** A shell pattern as a regular expression, the way Python's fnmatch.translate does it. */
function translate(pattern: string): RegExp {
  let out = ''
  for (let i = 0; i < pattern.length; i++) {
    const c = pattern[i]
    if (c === '*') out += '.*'
    else if (c === '?') out += '.'
    else if (c === '[') {
      let j = i + 1
      if (pattern[j] === '!') j++
      if (pattern[j] === ']') j++
      while (j < pattern.length && pattern[j] !== ']') j++
      if (j >= pattern.length) out += '\\['
      else {
        let body = pattern.slice(i + 1, j).replace(/\\/g, '\\\\')
        if (body.startsWith('!')) body = '^' + body.slice(1)
        else if (body.startsWith('^')) body = '\\' + body
        out += `[${body}]`
        i = j
      }
    } else out += c.replace(/[.*+?^${}()|[\]\\/]/g, '\\$&')
  }
  return new RegExp(`^(?:${out})$`, 's')
}

/** The ``path`` of every entry the rules choose, as the listing has it. */
export function selectEntries(entries: ArchiveEntry[], rules: RuleSet): Set<string> {
  const chosen = new Set<string>()
  if (isEmpty(rules)) return chosen
  const names: RegExp[] = []
  const dirs: RegExp[] = []
  const paths: [RegExp, boolean][] = []
  for (const p of rules.patterns) {
    const folderOnly = p.endsWith('/')
    const body = p.replace(/\/+$/, '')
    if (!body) continue
    const rx = translate(body.toLowerCase())
    if (body.includes('/')) paths.push([rx, folderOnly])
    else if (folderOnly) dirs.push(rx)
    else names.push(rx)
  }
  const exts = rules.extensions.map((e) => `.${e}`)
  const folders = new Map<string, boolean>()
  const folderChosen = (folder: string): boolean => {
    let hit = folders.get(folder)
    if (hit === undefined) {
      const name = folder.slice(folder.lastIndexOf('/') + 1)
      hit = names.some((rx) => rx.test(name)) || dirs.some((rx) => rx.test(name)) || paths.some(([rx]) => rx.test(folder))
      folders.set(folder, hit)
    }
    return hit
  }
  for (const e of entries) {
    const path = cleanPath(e.path).toLowerCase()
    if (!path) continue
    const parts = path.split('/')
    let below = false
    for (let i = 1; i < parts.length && !below; i++) below = folderChosen(parts.slice(0, i).join('/'))
    if (below) {
      chosen.add(e.path)
      continue
    }
    const name = parts[parts.length - 1]
    const hit = e.kind === 'dir'
      ? folderChosen(path)
      : exts.some((x) => name.endsWith(x)) || names.some((rx) => rx.test(name)) || paths.some(([rx, folderOnly]) => !folderOnly && rx.test(path))
    if (hit) chosen.add(e.path)
  }
  return chosen
}
