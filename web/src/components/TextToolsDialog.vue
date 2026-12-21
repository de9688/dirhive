<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Text tools for the chosen files and folders: merge and tidy lines into a new file,
     split one file, compare two sets of lines, join two files by a column, add new lines to
     a master file, count lines or the values of a column. -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api } from '../api'
import { words } from '../archiveRules'
import { formatCount, formatSize } from '../format'
import { errorText, t, type Key } from '../i18n'
import { FINISHED, followJob, jobError, jobProgress } from '../jobs'
import { notify } from '../toast'
import type { Entry, Job, StatsResult } from '../types'
import ColumnPicker, { type Columns } from './ColumnPicker.vue'
import Modal from './Modal.vue'

export type TextTool = 'merge' | 'structure' | 'split' | 'compare' | 'join' | 'append' | 'stats'

const props = defineProps<{
  locationId: number
  entries: Entry[]
  folder: string
  /** Chosen files that are not text, left out. */
  leftOut?: number
  /** The tab to open with. */
  start?: TextTool
  /** Starts a job that writes files; the dialog closes when it is queued. */
  action: (tool: Exclude<TextTool, 'stats' | 'structure'>, body: Record<string, unknown>) => Promise<void>
}>()
const emit = defineEmits<{ close: [] }>()

const single = computed(() => (props.entries.length === 1 && props.entries[0].kind === 'file' ? props.entries[0] : null))
const folders = computed(() => props.entries.some((e) => e.kind === 'dir'))
const pair = computed(() => props.entries.length >= 2)
const tools = computed<TextTool[]>(() => [
  'merge', 'structure', ...(single.value ? ['split' as const] : []),
  ...(pair.value ? ['compare' as const, 'join' as const] : []),
  ...(pair.value && props.entries.some((e) => e.kind === 'file') ? ['append' as const] : []), 'stats',
])
const tool = ref<TextTool>(props.start && tools.value.includes(props.start) ? props.start : 'merge')
const busy = ref(false)
const error = ref('')

function stem(name: string): string {
  const dot = name.lastIndexOf('.')
  return dot > 0 ? name.slice(0, dot) : name
}
const badName = (n: string) => !n.trim() || n.includes('/') || n.trim() === '.' || n.trim() === '..'

// -- merge and tidy --------------------------------------------------------------------------

interface Saved {
  recursive?: boolean; extensions?: string[]; dedupe?: boolean; ignore_case?: boolean; trim?: boolean
  drop_empty?: boolean; headers?: boolean; newline?: 'lf' | 'crlf'; sort?: 'none' | 'asc' | 'desc' | 'shuffle'; sort_numeric?: boolean
  separator?: string
}
const saved = JSON.parse(localStorage.getItem('dirhive.merge') ?? '{}') as Saved
const merge = reactive({
  name: single.value ? t('merge.dedupedName', { name: stem(single.value.name) }) : t('merge.mergedName'),
  recursive: saved.recursive ?? true,
  extText: (saved.extensions ?? ['txt']).join(' '),
  dedupe: saved.dedupe ?? true,
  ignoreCase: saved.ignore_case ?? false,
  trim: saved.trim ?? false,
  dropEmpty: saved.drop_empty ?? false,
  headers: saved.headers ?? false,
  newline: saved.newline ?? 'lf',
  sort: saved.sort ?? 'none',
  sortNumeric: saved.sort_numeric ?? false,
  case: 'none' as 'none' | 'upper' | 'lower',
  prefix: '',
  suffix: '',
  column: false,
  separator: saved.separator ?? ':',
  customSeparator: '',
  fields: '1',
  byKey: false,
  keySeparator: saved.separator ?? ':',
  keyFields: '1',
  keep: 'first' as 'first' | 'last',
  output: 'one' as 'one' | 'new' | 'replace',
  filterMode: 'off' as 'off' | 'keep' | 'drop',
  filterText: '',
  filterRegex: false,
  filterIgnoreCase: true,
  minLength: '' as string | number,
  maxLength: '' as string | number,
  byLength: false, // a file for each line length
  lengthRest: false, // the lines of another length go to a second new file
  lengthRestName: '',
  trashSources: false, // never ticked by itself, except by a saved setting
  replace: [] as { find: string; to: string; regex: boolean }[],
  checkFormat: 'off' as string,
  checkPattern: '',
  checkWhole: false,
  checkCols: { separator: saved.separator ?? ':', fields: '1' },
  checkKeep: 'valid' as 'valid' | 'invalid',
})
const FORMATS = ['email', 'phone', 'mobile_cn', 'integer', 'number', 'url', 'address', 'ipv4', 'date', 'hex', 'letters_digits', 'regex'] as const
const SEPARATORS = [':', '----', '\t', ',', ';', '|', ' ']
const separatorLabel = (s: string) => (s === '\t' ? 'Tab' : s === ' ' ? t('textTools.space') : s)
const separator = computed(() => (merge.separator === 'custom' ? merge.customSeparator : merge.separator))
const lengthOf = (v: string | number) => (v === '' || v === null ? null : Number(v))
const LENGTH_SUFFIX = computed(() => t('merge.lengthSuffix', { n: '{n}' }))
const hasLength = computed(() => lengthOf(merge.minLength) !== null || lengthOf(merge.maxLength) !== null)
/** The second file's name, unless one is typed: "<merged name> (other lengths).txt". */
const lengthRestDefault = computed(() => {
  const name = merge.name.trim()
  const dot = name.lastIndexOf('.')
  const [base, ext] = dot > 0 ? [name.slice(0, dot), name.slice(dot)] : [name, '.txt']
  return `${base}${t('merge.lengthRestSuffix')}${ext}`
})
const lengthRestName = computed(() => merge.lengthRestName.trim() || lengthRestDefault.value)
const lengthRestOn = computed(() => merge.lengthRest && hasLength.value && merge.output === 'one' && !merge.byLength)
const MAX_SPAN = 100 // as the server: every file on its own needs a length range, at most this wide
/** The settings of the merge or of the structure tool that a file per length needs. */
interface ByLength { byLength: boolean; minLength: string | number; maxLength: string | number; output: string; name: string }
/** What is wrong with the length range for a file per length, or ''. */
function byLengthProblem(form: ByLength): string {
  if (!form.byLength) return ''
  const [low, high] = [lengthOf(form.minLength), lengthOf(form.maxLength)]
  if (low !== null && high !== null && low > high) return t('merge.byLengthOrder')
  if (form.output !== 'one' && (low === null || high === null || high - low > MAX_SPAN)) return t('merge.byLengthNeedsRange', { n: MAX_SPAN })
  return ''
}
function byLengthNames(form: ByLength) {
  const name = form.output === 'one' ? form.name.trim() : (single.value?.name ?? 'a.txt')
  const dot = name.lastIndexOf('.')
  const [base, ext] = dot > 0 ? [name.slice(0, dot), name.slice(dot)] : [name, '']
  const low = lengthOf(form.minLength) ?? 8
  return { one: base + LENGTH_SUFFIX.value.replace('{n}', String(low)) + ext, other: base + t('merge.otherSuffix') + ext }
}
const byLengthBody = () => ({ by_length: true, length_suffix: LENGTH_SUFFIX.value, other_suffix: t('merge.otherSuffix'), headers: false })

function mergeBody(): Record<string, unknown> {
  const exts = words(merge.extText)
  const body: Record<string, unknown> = {
    paths: props.entries.map((e) => e.path), dest: props.folder, name: merge.name.trim(),
    recursive: merge.recursive, extensions: exts.length ? exts : ['txt'], dedupe: merge.dedupe,
    ignore_case: merge.ignoreCase, trim: merge.trim, drop_empty: merge.dropEmpty, headers: merge.headers,
    newline: merge.newline, sort: merge.sort, sort_numeric: merge.sortNumeric,
    case: merge.case, prefix: merge.prefix, suffix: merge.suffix,
    min_length: lengthOf(merge.minLength), max_length: lengthOf(merge.maxLength),
    replace: merge.replace.filter((r) => r.find).map((r) => ({ ...r, ignore_case: false })),
  }
  if (merge.column && separator.value) body.column = { separator: separator.value, fields: merge.fields.trim() || '1' }
  if (merge.dedupe && merge.byKey) body.dedupe_key = { separator: merge.keySeparator, fields: merge.keyFields.trim() || '1' }
  body.keep = merge.keep
  if (merge.output === 'one' && merge.trashSources) body.trash_sources = true
  if (merge.byLength) Object.assign(body, byLengthBody())
  if (lengthRestOn.value) body.length_rest = lengthRestName.value
  if (merge.output !== 'one') Object.assign(body, { each: true, each_mode: merge.output, name_suffix: t('merge.eachSuffix') })
  if (merge.checkFormat !== 'off') {
    body.check = {
      format: merge.checkFormat, keep: merge.checkKeep,
      ...(merge.checkFormat === 'regex' ? { pattern: merge.checkPattern } : {}),
      ...(merge.checkWhole ? {} : { separator: merge.checkCols.separator, fields: merge.checkCols.fields.trim() || '1' }),
    }
  }
  const filterWords = merge.filterText.split('\n').map((w) => w.trim()).filter(Boolean)
  if (merge.filterMode !== 'off' && filterWords.length) {
    body.filter = { mode: merge.filterMode, words: filterWords, regex: merge.filterRegex, ignore_case: merge.filterIgnoreCase }
  }
  return body
}

function remember(): void {
  const keep: Saved = {
    recursive: merge.recursive, extensions: words(merge.extText), dedupe: merge.dedupe, ignore_case: merge.ignoreCase,
    trim: merge.trim, drop_empty: merge.dropEmpty, headers: merge.headers, newline: merge.newline,
    sort: merge.sort, sort_numeric: merge.sortNumeric, separator: merge.separator === 'custom' ? ':' : merge.separator,
  }
  localStorage.setItem('dirhive.merge', JSON.stringify(keep))
}

const steps = computed(() => [
  merge.sort !== 'none', merge.column, merge.replace.some((r) => r.find), merge.filterMode !== 'off', merge.checkFormat !== 'off',
  merge.minLength !== '' || merge.maxLength !== '', merge.case !== 'none', !!(merge.prefix || merge.suffix),
].filter(Boolean).length)

// -- by structure ----------------------------------------------------------------------------

interface Detected {
  found: boolean; unsure?: boolean; separator: string | null; columns: number; matching: number; share: number; lines: number
  samples: string[][]; types: string[]; candidates: { separator: string; columns: number; share: number }[]
}
const structure = reactive({
  sepChoice: 'auto', customSep: '', mode: 'keep' as 'keep' | 'drop', outCols: '', trashSources: false,
  byLength: false, minLength: '' as string | number, maxLength: '' as string | number, typed: false, dedupe: false,
  output: 'one' as 'one' | 'new' | 'replace',
  name: single.value ? t('structure.nameOne', { name: stem(single.value.name) }) : t('structure.name'),
})
const detected = ref<Detected | null>(null)
const detecting = ref(false)
const detectError = ref('')
const structureSep = computed(() => (structure.sepChoice === 'custom' ? structure.customSep : structure.sepChoice))
let detectRun = 0

async function detect() {
  const sep = structureSep.value
  if (structure.sepChoice === 'custom' && !sep) return
  const run = ++detectRun
  detecting.value = true
  detectError.value = ''
  try {
    const exts = words(merge.extText)
    const result = await api.post<Detected>(`/locations/${props.locationId}/text/detect`, {
      paths: props.entries.map((e) => e.path), recursive: merge.recursive, extensions: exts.length ? exts : ['txt'],
      ...(sep === 'auto' ? {} : { separator: sep }),
    })
    if (run !== detectRun) return
    detected.value = result
    // Picked columns stay (they may come from a saved setting) unless this structure has none of them.
    if (result.found && !outColumns.value.length) structure.outCols = ''
  } catch (e) {
    if (run === detectRun) { detected.value = null; detectError.value = errorText(e) }
  } finally {
    if (run === detectRun) detecting.value = false
  }
}
watch(() => [tool.value, structure.sepChoice], () => { if (tool.value === 'structure') void detect() }, { immediate: true })
const pct = (share: number) => `${Math.round(share * 1000) / 10}%`
const sepName = (s: string | null) => (s === null ? '' : s === '\t' ? 'Tab' : s === ' ' ? t('textTools.space') : s)

/** The columns written, in order ("2,3", or "2-4" and "3-" from older saved settings; empty: all). */
const outColumns = computed<number[]>(() => {
  const count = detected.value?.columns ?? 0
  const all = Array.from({ length: count }, (_, i) => i + 1)
  const parts = structure.outCols.split(',').map((x) => x.trim()).filter(Boolean)
  if (!parts.length) return all
  return parts.flatMap((part) => {
    const m = /^(\d+)(?:\s*(-)\s*(\d*))?$/.exec(part)
    if (!m) return []
    const first = Number(m[1])
    const last = !m[2] ? first : m[3] ? Number(m[3]) : count
    return all.filter((n) => n >= first && n <= last)
  })
})
const pickColumns = computed(() => !!detected.value?.found && structure.mode === 'keep')
/** Write the columns chosen; all of them in their own order is the whole line. */
function setColumns(next: number[]) {
  const all = next.length === detected.value?.columns && next.every((x, i) => x === i + 1)
  structure.outCols = all ? '' : next.join(',')
}
/** One drop-down per column written, in order; none while the whole line is. */
const columnSlots = computed(() => (structure.outCols.trim() ? outColumns.value : []))
/** The columns a drop-down offers: its own, and those no other one has. */
const freeColumns = (own = 0) =>
  Array.from({ length: detected.value?.columns ?? 0 }, (_, i) => i + 1).filter((n) => n === own || !columnSlots.value.includes(n))
const columnLabel = (n: number) => `${t('structure.column', { n })} · ${t(`structure.type.${detected.value?.types[n - 1] ?? 'text'}` as Key)}`
/** Choose slot ``at`` (one past the last adds a column); 0 takes the column out. */
function setSlot(at: number, event: Event) {
  const select = event.target as HTMLSelectElement
  const next = [...columnSlots.value]
  next.splice(at, 1, ...(Number(select.value) ? [Number(select.value)] : []))
  setColumns(next)
  if (at >= columnSlots.value.length) select.value = '0' // the adding one is empty again
}
/** Tick or untick a column of the samples. */
function toggleColumn(n: number) {
  const now = outColumns.value
  const sorted = now.every((x, i) => !i || x > now[i - 1])
  let next = now.includes(n) ? now.filter((x) => x !== n) : [...now, n]
  if (sorted) next = next.sort((a, b) => a - b) // another order, chosen below, stays
  if (next.length) setColumns(next)
}

function structureBody(): Record<string, unknown> {
  const d = detected.value!
  const exts = words(merge.extText)
  const body: Record<string, unknown> = {
    paths: props.entries.map((e) => e.path), dest: props.folder, name: structure.name.trim(), recursive: merge.recursive,
    extensions: exts.length ? exts : ['txt'], dedupe: structure.dedupe,
    structure: { separator: d.separator, columns: d.columns, mode: structure.mode, types: structure.typed ? d.types : [] },
  }
  if (structure.mode === 'keep' && structure.outCols.trim()) body.column = { separator: d.separator, fields: structure.outCols.trim() }
  if (structure.byLength) Object.assign(body, byLengthBody(), { min_length: lengthOf(structure.minLength), max_length: lengthOf(structure.maxLength) })
  if (structure.output === 'one' && structure.trashSources) body.trash_sources = true
  if (structure.output !== 'one') Object.assign(body, { each: true, each_mode: structure.output, name_suffix: t('structure.suffix') })
  return body
}

// -- split -----------------------------------------------------------------------------------

const split = reactive({
  by: 'lines' as 'lines' | 'bytes' | 'parts' | 'rule',
  rule: 'first_char' as 'first_char' | 'domain' | 'column',
  separator: ':',
  field: 2 as number | string,
  count: 100000 as number | string,
  name: single.value ? t('split.folderName', { name: stem(single.value.name) }) : '',
})
const splitCount = computed(() => {
  const n = Number(split.count)
  if (!Number.isFinite(n) || n <= 0) return 0
  return split.by === 'bytes' ? Math.round(n * 1024 * 1024) : Math.floor(n)
})
const splitEstimate = computed(() => {
  const size = single.value?.size ?? 0
  if (!splitCount.value || !size) return ''
  if (split.by === 'parts') return t('split.aboutSize', { size: formatSize(Math.ceil(size / splitCount.value)) })
  if (split.by === 'bytes') return t('split.aboutFiles', { n: formatCount(Math.ceil(size / splitCount.value)) })
  return ''
})

// -- compare ---------------------------------------------------------------------------------

const sides = reactive<Record<string, 'a' | 'b'>>(Object.fromEntries(props.entries.map((e, i) => [e.path, i === 0 ? 'a' : 'b'])))
const compare = reactive({
  mode: 'only_a' as 'only_a' | 'both' | 'only_b',
  ignoreCase: false,
  trim: true,
  dedupe: true,
  name: t('compare.defaultName'),
})
const sideA = computed(() => props.entries.filter((e) => sides[e.path] === 'a'))
const sideB = computed(() => props.entries.filter((e) => sides[e.path] === 'b'))
const columns = (fields = '1'): Columns => ({ separator: saved.separator ?? ':', fields })
const compareKey = reactive({ on: false, cols: columns() })

// -- join ------------------------------------------------------------------------------------

const joining = reactive({
  keyA: columns(), otherB: false, keyB: columns(), take: 'rest' as 'rest' | 'line',
  unmatched: 'keep' as 'keep' | 'drop', ignoreCase: false, name: t('join.defaultName'),
})

// -- add to a master file --------------------------------------------------------------------

const masters = computed(() => props.entries.filter((e) => e.kind === 'file'))
const appending = reactive({
  // The biggest chosen file is most likely the master.
  target: [...masters.value].sort((x, y) => y.size - x.size)[0]?.path ?? '',
  byKey: false, key: columns(), ignoreCase: false,
})

// -- stats -----------------------------------------------------------------------------------

const stats = reactive({
  ignoreCase: false, trim: false, top: 20, group: 'line' as 'line' | 'column' | 'domain', column: columns(),
  save: false, saveName: t('stats.saveName'),
})
const statsJob = ref<Job | null>(null)
let stopFollowing: (() => void) | null = null
onBeforeUnmount(() => stopFollowing?.())
const statsResult = computed(() => (statsJob.value?.state === 'succeeded' ? statsJob.value.result as StatsResult : null))

// -- starting --------------------------------------------------------------------------------

const canStart = computed(() => {
  if (busy.value) return false
  if (tool.value === 'structure') {
    return !detecting.value && !!detected.value?.found && !byLengthProblem(structure) && (structure.output !== 'one' || !badName(structure.name))
  }
  if (tool.value === 'merge' && merge.checkFormat === 'regex' && !merge.checkPattern) return false
  if (tool.value === 'merge' && byLengthProblem(merge)) return false
  if (tool.value === 'merge' && lengthRestOn.value && (badName(lengthRestName.value) || lengthRestName.value === merge.name.trim())) return false
  if (tool.value === 'merge') return (merge.output !== 'one' || !badName(merge.name)) && (!merge.column || !!separator.value)
  if (tool.value === 'split') {
    if (badName(split.name)) return false
    if (split.by !== 'rule') return !!splitCount.value
    return split.rule !== 'column' || (!!split.separator && Number(split.field) >= 1)
  }
  if (tool.value === 'compare') return sideA.value.length > 0 && sideB.value.length > 0 && !badName(compare.name)
  if (tool.value === 'join') return sideA.value.length > 0 && sideB.value.length > 0 && !badName(joining.name) && !!joining.keyA.fields.trim()
  if (tool.value === 'append') return !!appending.target && props.entries.some((e) => e.path !== appending.target)
  if (stats.save && badName(stats.saveName)) return false
  return !statsJob.value || FINISHED.has(statsJob.value.state)
})

const cols = (c: Columns) => ({ separator: c.separator, fields: c.fields.trim() || '1' })

async function submit() {
  busy.value = true
  error.value = ''
  try {
    if (tool.value === 'merge') {
      remember()
      await props.action('merge', mergeBody())
    } else if (tool.value === 'structure') {
      await props.action('merge', structureBody())
    } else if (tool.value === 'split') {
      const body: Record<string, unknown> = { path: single.value!.path, by: split.by, name: split.name.trim() }
      if (split.by === 'rule') {
        body.rule = split.rule
        if (split.rule === 'column') Object.assign(body, { separator: split.separator, field: Number(split.field) })
      } else body.count = splitCount.value
      await props.action('split', body)
    } else if (tool.value === 'compare') {
      const exts = words(merge.extText)
      await props.action('compare', {
        a: sideA.value.map((e) => e.path), b: sideB.value.map((e) => e.path), mode: compare.mode,
        ignore_case: compare.ignoreCase, trim: compare.trim, dedupe: compare.dedupe, name: compare.name.trim(),
        dest: props.folder, recursive: merge.recursive, extensions: exts.length ? exts : ['txt'],
        ...(compareKey.on ? { key: cols(compareKey.cols) } : {}),
      })
    } else if (tool.value === 'join') {
      const exts = words(merge.extText)
      await props.action('join', {
        a: sideA.value.map((e) => e.path), b: sideB.value.map((e) => e.path), key: cols(joining.keyA),
        ...(joining.otherB ? { key_b: cols(joining.keyB) } : {}), take: joining.take, unmatched: joining.unmatched,
        ignore_case: joining.ignoreCase, name: joining.name.trim(), dest: props.folder,
        recursive: merge.recursive, extensions: exts.length ? exts : ['txt'],
      })
    } else if (tool.value === 'append') {
      const exts = words(merge.extText)
      await props.action('append', {
        paths: props.entries.filter((e) => e.path !== appending.target).map((e) => e.path), target: appending.target,
        ...(appending.byKey ? { key: cols(appending.key) } : {}), ignore_case: appending.ignoreCase,
        recursive: merge.recursive, extensions: exts.length ? exts : ['txt'],
      })
    } else {
      const exts = words(merge.extText)
      const job = await api.post<Job>(`/locations/${props.locationId}/text/stats`, {
        paths: props.entries.map((e) => e.path), ignore_case: stats.ignoreCase, trim: stats.trim, top: stats.top,
        recursive: merge.recursive, extensions: exts.length ? exts : ['txt'], group: stats.group,
        ...(stats.group === 'column' ? { column: cols(stats.column) } : {}),
        ...(stats.save ? { save: stats.saveName.trim() } : {}),
      })
      statsJob.value = job
      stopFollowing?.()
      stopFollowing = followJob(job.id, (update) => { statsJob.value = update }, 1000)
      return
    }
    emit('close')
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}

// -- saved settings ----------------------------------------------------------------------

interface Preset { id: number; tool: TextTool; name: string; values: { parts?: Record<string, unknown>[] } }
const presets = ref<Preset[]>([])
const presetId = ref(0)
const naming = ref(false)
const presetName = ref('')
const toolPresets = computed(() => presets.value.filter((p) => p.tool === tool.value))
// What a tab's settings are; the file names and the chosen master are not kept.
const NOT_KEPT = new Set(['name', 'saveName', 'target'])
function formsOf(k: TextTool): Record<string, unknown>[] {
  if (k === 'merge') return [merge]
  if (k === 'structure') return [structure]
  if (k === 'split') return [split]
  if (k === 'compare') return [compare, compareKey]
  if (k === 'join') return [joining]
  if (k === 'append') return [appending]
  return [stats]
}
const copy = <T,>(v: T): T => JSON.parse(JSON.stringify(v)) as T

onMounted(async () => {
  try {
    presets.value = (await api.get<{ items: Preset[] }>('/text-presets')).items
  } catch {
    presets.value = []  // the tools work without them
  }
})

function applyPreset() {
  const preset = presets.value.find((p) => p.id === presetId.value)
  if (!preset) return
  formsOf(preset.tool).forEach((form, i) => {
    for (const [key, value] of Object.entries(preset.values.parts?.[i] ?? {})) {
      if (key in form && !NOT_KEPT.has(key) && typeof value === typeof form[key]) form[key] = copy(value)
    }
  })
}

function startNaming() {
  presetName.value = toolPresets.value.find((p) => p.id === presetId.value)?.name ?? ''
  naming.value = true
}

async function savePreset() {
  const name = presetName.value.trim()
  if (!name) return
  error.value = ''
  try {
    const parts = formsOf(tool.value).map((form) => Object.fromEntries(Object.entries(copy(form)).filter(([k]) => !NOT_KEPT.has(k))))
    const row = await api.put<Preset>('/text-presets', { tool: tool.value, name, values: { parts } })
    presets.value = [...presets.value.filter((p) => p.id !== row.id), row].sort((a, b) => a.name.localeCompare(b.name))
    presetId.value = row.id
    naming.value = false
    notify(t('presets.saved', { name }), 'success')
  } catch (e) {
    error.value = errorText(e)
  }
}

async function deletePreset() {
  const preset = presets.value.find((p) => p.id === presetId.value)
  if (!preset || !window.confirm(t('presets.confirmDelete', { name: preset.name }))) return
  try {
    await api.del(`/text-presets/${preset.id}`)
    presets.value = presets.value.filter((p) => p.id !== preset.id)
    presetId.value = 0
  } catch (e) {
    error.value = errorText(e)
  }
}

const title = computed(() => {
  if (single.value) return t('textTools.titleOne', { name: single.value.name })
  const one = props.entries.length === 1 ? props.entries[0] : null
  if (one?.kind === 'dir') return t('textTools.titleFolder', { name: one.name || '/' })
  return t('textTools.title', { n: formatCount(props.entries.length) })
})
</script>

<template>
  <Modal :title="title" wide @close="emit('close')">
    <div class="stack">
      <div class="segmented" role="tablist">
        <button v-for="k in tools" :key="k" type="button" class="btn btn-sm" :class="{ active: tool === k }" role="tab" :aria-selected="tool === k" @click="tool = k; error = ''; presetId = 0; naming = false">
          {{ t(`textTools.tab.${k}`) }}
        </button>
      </div>
      <p class="tt-about">{{ t(`textTools.about.${tool}`) }}</p>

      <form id="text-tools-form" class="stack" @submit.prevent="submit">
        <div class="tt-row">
          <label class="label" for="tt-preset">{{ t('presets.label') }}</label>
          <select id="tt-preset" v-model="presetId" class="select" style="width: auto; min-width: 160px" @change="applyPreset">
            <option :value="0">{{ toolPresets.length ? t('presets.choose') : t('presets.none') }}</option>
            <option v-for="p in toolPresets" :key="p.id" :value="p.id">{{ p.name }}</option>
          </select>
          <template v-if="naming">
            <input v-model="presetName" class="input" style="width: 180px" maxlength="100" :placeholder="t('presets.namePlaceholder')" :aria-label="t('presets.name')" @keydown.enter.prevent="savePreset" />
            <button type="button" class="btn btn-sm" :disabled="!presetName.trim()" @click="savePreset">{{ t('common.save') }}</button>
            <button type="button" class="btn btn-sm btn-ghost" @click="naming = false">{{ t('common.cancel') }}</button>
          </template>
          <button v-else type="button" class="btn btn-sm btn-ghost" @click="startNaming">{{ t('presets.save') }}</button>
          <button v-if="presetId && !naming" type="button" class="btn btn-sm btn-ghost" @click="deletePreset">{{ t('presets.delete') }}</button>
        </div>
        <!-- files taken from folders, for every tool -->
        <template v-if="folders && tool !== 'split'">
          <div class="field">
            <label for="tt-ext">{{ t('merge.extensions') }}</label>
            <input id="tt-ext" v-model="merge.extText" class="input" placeholder="txt" autocomplete="off" spellcheck="false" />
            <span class="hint">{{ t('merge.extensionsHint') }}</span>
          </div>
          <label class="option-row"><input v-model="merge.recursive" type="checkbox" />{{ t('merge.recursive') }}</label>
        </template>

        <template v-if="tool === 'merge'">
          <fieldset class="choice">
            <legend class="label">{{ t('merge.output') }}</legend>
            <label><input v-model="merge.output" type="radio" value="one" />{{ single ? t('merge.outputCopy') : t('merge.outputOne') }}</label>
            <label v-if="!single"><input v-model="merge.output" type="radio" value="new" />{{ t('merge.outputEach') }}</label>
            <label><input v-model="merge.output" type="radio" value="replace" />{{ single ? t('merge.outputReplaceOne') : t('merge.outputReplace') }}</label>
          </fieldset>
          <div v-if="merge.output === 'one'" class="field">
            <label for="tt-name">{{ t('merge.name') }}</label>
            <input id="tt-name" v-model="merge.name" class="input" autocomplete="off" spellcheck="false" />
          </div>
          <p v-else-if="!merge.byLength" class="hint-text">{{ t(merge.output === 'new' ? 'merge.eachHint' : 'merge.replaceHint', { suffix: t('merge.eachSuffix') }) }}</p>
          <label class="option-row"><input v-model="merge.byLength" type="checkbox" />{{ t('merge.byLength') }}</label>
          <div v-if="merge.byLength" class="stack" style="gap: 6px; padding-left: 24px">
            <div class="tt-row">
              <span class="label">{{ t('merge.byLengthRange') }}</span>
              <input v-model="merge.minLength" type="number" min="0" class="input tt-short" :placeholder="t('textTools.min')" :aria-label="t('textTools.min')" />
              <span class="muted">–</span>
              <input v-model="merge.maxLength" type="number" min="0" class="input tt-short" :placeholder="t('textTools.max')" :aria-label="t('textTools.max')" />
              <span class="muted">{{ t('textTools.chars') }}</span>
            </div>
            <span v-if="byLengthProblem(merge)" class="error-text" role="alert">{{ byLengthProblem(merge) }}</span>
            <span class="hint-text" style="margin: 0">{{ t(merge.output === 'one' ? 'merge.byLengthHint' : 'merge.byLengthEachHint', byLengthNames(merge)) }}</span>
          </div>
          <label v-if="merge.output === 'one'" class="option-row"><input v-model="merge.trashSources" type="checkbox" />{{ t('merge.trashSources') }}</label>
          <span v-if="merge.output === 'one' && merge.trashSources" class="hint-text">{{ t('merge.trashSourcesHint') }}</span>
          <label class="option-row"><input v-model="merge.dedupe" type="checkbox" />{{ t('merge.dedupe') }}</label>
          <div v-if="merge.dedupe" class="tt-row" style="padding-left: 24px">
            <label class="option-row"><input v-model="merge.byKey" type="checkbox" />{{ t('merge.byKey') }}</label>
            <template v-if="merge.byKey">
              <select v-model="merge.keySeparator" class="select" style="width: auto" :aria-label="t('textTools.separator')">
                <option v-for="s in SEPARATORS" :key="s" :value="s">{{ separatorLabel(s) }}</option>
              </select>
              <input v-model="merge.keyFields" class="input tt-short" placeholder="1" :aria-label="t('merge.keyFields')" />
              <span class="muted">{{ t('merge.keyFieldsUnit') }}</span>
            </template>
          </div>
          <div v-if="merge.dedupe" class="tt-row" style="padding-left: 24px">
            <label class="label" for="tt-keep">{{ t('merge.keep') }}</label>
            <select id="tt-keep" v-model="merge.keep" class="select" style="width: auto">
              <option value="first">{{ t('merge.keepFirst') }}</option>
              <option value="last">{{ t('merge.keepLast') }}</option>
            </select>
          </div>
          <span v-if="merge.dedupe && merge.byKey" class="hint-text">{{ t('merge.byKeyHint') }}</span>
          <label class="option-row"><input v-model="merge.ignoreCase" type="checkbox" />{{ t('merge.ignoreCase') }}</label>
          <label class="option-row"><input v-model="merge.trim" type="checkbox" />{{ t('merge.trim') }}</label>
          <label class="option-row"><input v-model="merge.dropEmpty" type="checkbox" />{{ t('merge.dropEmpty') }}</label>
          <label v-if="!single && merge.sort === 'none' && merge.output === 'one' && !merge.byLength" class="option-row"><input v-model="merge.headers" type="checkbox" />{{ t('merge.headers') }}</label>

          <details class="tt-more" :open="steps > 0">
            <summary>{{ t('textTools.more') }}<span v-if="steps" class="muted"> · {{ t('textTools.stepsOn', { n: steps }) }}</span></summary>
            <div class="stack">
              <div class="tt-row">
                <label class="label" for="tt-sort">{{ t('textTools.sort') }}</label>
                <select id="tt-sort" v-model="merge.sort" class="select" style="width: auto">
                  <option value="none">{{ t('textTools.sortNone') }}</option>
                  <option value="asc">{{ t('textTools.sortAsc') }}</option>
                  <option value="desc">{{ t('textTools.sortDesc') }}</option>
                  <option value="shuffle">{{ t('textTools.sortShuffle') }}</option>
                </select>
                <label v-if="merge.sort === 'asc' || merge.sort === 'desc'" class="option-row"><input v-model="merge.sortNumeric" type="checkbox" />{{ t('textTools.sortNumeric') }}</label>
              </div>

              <div class="tt-row">
                <label class="option-row"><input v-model="merge.column" type="checkbox" />{{ t('textTools.column') }}</label>
                <template v-if="merge.column">
                  <select v-model="merge.separator" class="select" style="width: auto" :aria-label="t('textTools.separator')">
                    <option v-for="s in SEPARATORS" :key="s" :value="s">{{ separatorLabel(s) }}</option>
                    <option value="custom">{{ t('textTools.custom') }}</option>
                  </select>
                  <input v-if="merge.separator === 'custom'" v-model="merge.customSeparator" class="input tt-short" maxlength="20" :aria-label="t('textTools.separator')" />
                  <input v-model="merge.fields" class="input tt-short" placeholder="1" :aria-label="t('textTools.fields')" />
                </template>
              </div>
              <span v-if="merge.column" class="hint-text">{{ t('textTools.columnHint') }}</span>

              <div class="stack" style="gap: 6px">
                <span class="label">{{ t('textTools.replace') }}</span>
                <div v-for="(r, i) in merge.replace" :key="i" class="tt-row">
                  <input v-model="r.find" class="input" :placeholder="t('textTools.find')" />
                  <input v-model="r.to" class="input" :placeholder="t('textTools.to')" />
                  <label class="option-row"><input v-model="r.regex" type="checkbox" />{{ t('textTools.regex') }}</label>
                  <button type="button" class="btn btn-sm btn-ghost" :aria-label="t('textTools.removeRow')" @click="merge.replace.splice(i, 1)">×</button>
                </div>
                <button v-if="merge.replace.length < 20" type="button" class="btn btn-sm" style="align-self: flex-start" @click="merge.replace.push({ find: '', to: '', regex: false })">
                  {{ t('textTools.addReplace') }}
                </button>
              </div>

              <div class="stack" style="gap: 6px">
                <div class="tt-row">
                  <label class="label" for="tt-filter">{{ t('textTools.filter') }}</label>
                  <select id="tt-filter" v-model="merge.filterMode" class="select" style="width: auto">
                    <option value="off">{{ t('textTools.filterOff') }}</option>
                    <option value="keep">{{ t('textTools.filterKeep') }}</option>
                    <option value="drop">{{ t('textTools.filterDrop') }}</option>
                  </select>
                </div>
                <template v-if="merge.filterMode !== 'off'">
                  <textarea v-model="merge.filterText" class="input" rows="3" :placeholder="t('textTools.filterWords')" spellcheck="false" />
                  <div class="tt-row">
                    <label class="option-row"><input v-model="merge.filterIgnoreCase" type="checkbox" />{{ t('textTools.ignoreCase') }}</label>
                    <label class="option-row"><input v-model="merge.filterRegex" type="checkbox" />{{ t('textTools.regex') }}</label>
                  </div>
                </template>
              </div>

              <div class="stack" style="gap: 6px">
                <div class="tt-row">
                  <label class="label" for="tt-check">{{ t('check.label') }}</label>
                  <select id="tt-check" v-model="merge.checkFormat" class="select" style="width: auto">
                    <option value="off">{{ t('check.off') }}</option>
                    <option v-for="f in FORMATS" :key="f" :value="f">{{ t(`check.format.${f}`) }}</option>
                  </select>
                  <select v-if="merge.checkFormat !== 'off'" v-model="merge.checkKeep" class="select" style="width: auto" :aria-label="t('check.keep')">
                    <option value="valid">{{ t('check.keepValid') }}</option>
                    <option value="invalid">{{ t('check.keepInvalid') }}</option>
                  </select>
                </div>
                <template v-if="merge.checkFormat !== 'off'">
                  <input v-if="merge.checkFormat === 'regex'" v-model="merge.checkPattern" class="input" :placeholder="t('check.pattern')" spellcheck="false" />
                  <div class="tt-row">
                    <label class="option-row"><input v-model="merge.checkWhole" type="checkbox" />{{ t('check.whole') }}</label>
                    <ColumnPicker v-if="!merge.checkWhole" v-model="merge.checkCols" />
                  </div>
                  <span class="hint-text">{{ t('check.hint') }}</span>
                </template>
              </div>

              <div v-if="!merge.byLength" class="tt-row">
                <span class="label">{{ t('textTools.length') }}</span>
                <input v-model="merge.minLength" type="number" min="0" class="input tt-short" :placeholder="t('textTools.min')" />
                <span class="muted">–</span>
                <input v-model="merge.maxLength" type="number" min="0" class="input tt-short" :placeholder="t('textTools.max')" />
                <span class="muted">{{ t('textTools.chars') }}</span>
              </div>
              <div v-if="hasLength && merge.output === 'one' && !merge.byLength" class="tt-row">
                <label class="option-row"><input v-model="merge.lengthRest" type="checkbox" />{{ t('merge.lengthRest') }}</label>
                <input v-if="merge.lengthRest" v-model="merge.lengthRestName" class="input" style="width: 240px" :placeholder="lengthRestDefault" :aria-label="t('merge.name')" autocomplete="off" spellcheck="false" />
              </div>
              <span v-if="lengthRestOn" class="hint-text">{{ t('merge.lengthRestHint') }}</span>

              <div class="tt-row">
                <label class="label" for="tt-case">{{ t('textTools.case') }}</label>
                <select id="tt-case" v-model="merge.case" class="select" style="width: auto">
                  <option value="none">{{ t('textTools.caseNone') }}</option>
                  <option value="upper">{{ t('textTools.caseUpper') }}</option>
                  <option value="lower">{{ t('textTools.caseLower') }}</option>
                </select>
              </div>

              <div class="tt-row">
                <span class="label">{{ t('textTools.wrap') }}</span>
                <input v-model="merge.prefix" class="input tt-mid" maxlength="1000" :placeholder="t('textTools.prefix')" :aria-label="t('textTools.prefix')" spellcheck="false" />
                <span class="muted">{{ t('textTools.line') }}</span>
                <input v-model="merge.suffix" class="input tt-mid" maxlength="1000" :placeholder="t('textTools.suffix')" :aria-label="t('textTools.suffix')" spellcheck="false" />
              </div>

              <div class="tt-row">
                <label class="label" for="tt-newline">{{ t('merge.newline') }}</label>
                <select id="tt-newline" v-model="merge.newline" class="select" style="width: auto">
                  <option value="lf">{{ t('merge.lf') }}</option>
                  <option value="crlf">{{ t('merge.crlf') }}</option>
                </select>
              </div>
              <p class="hint-text">{{ t('textTools.order') }}</p>
            </div>
          </details>
          <p v-if="merge.output === 'one'" class="hint-text">{{ t('merge.hint') }}</p>
        </template>

        <template v-else-if="tool === 'structure'">
          <div class="tt-row">
            <label class="label" for="tt-st-sep">{{ t('textTools.separator') }}</label>
            <select id="tt-st-sep" v-model="structure.sepChoice" class="select" style="width: auto">
              <option value="auto">{{ t('structure.auto') }}</option>
              <option v-for="s in SEPARATORS" :key="s" :value="s">{{ separatorLabel(s) }}</option>
              <option value="custom">{{ t('textTools.custom') }}</option>
            </select>
            <input v-if="structure.sepChoice === 'custom'" v-model="structure.customSep" class="input tt-short" maxlength="20" :aria-label="t('textTools.separator')" @change="detect" />
            <button type="button" class="btn btn-sm btn-ghost" :disabled="detecting" @click="detect">{{ detecting ? t('structure.detecting') : t('structure.again') }}</button>
          </div>
          <div v-if="detectError" class="error-text" role="alert">{{ detectError }}</div>
          <div v-else-if="detected" class="stack" style="gap: 6px">
            <p v-if="detected.found" class="tt-found">
              {{ t('structure.found', { sep: sepName(detected.separator), n: detected.columns, matching: formatCount(detected.matching), lines: formatCount(detected.lines), pct: pct(detected.share) }) }}
            </p>
            <p v-else class="error-text" role="alert">
              {{ detected.unsure ? t('structure.unsure', { sep: sepName(detected.separator), n: detected.columns, pct: pct(detected.share) }) : detected.separator ? t('structure.notFound', { sep: sepName(detected.separator), n: detected.columns, pct: pct(detected.share) }) : t('structure.nothing') }}
            </p>
            <div v-if="detected.samples.length" class="table-wrap">
              <table class="table tt-sample">
                <thead><tr><th v-for="(type, i) in detected.types" :key="i">
                  <label v-if="pickColumns" class="tt-pick">
                    <input type="checkbox" :checked="outColumns.includes(i + 1)" :disabled="outColumns.length === 1 && outColumns[0] === i + 1" @change="toggleColumn(i + 1)" />{{ t('structure.column', { n: i + 1 }) }} · {{ t(`structure.type.${type}` as Key) }}
                  </label>
                  <template v-else>{{ t('structure.column', { n: i + 1 }) }} · {{ t(`structure.type.${type}` as Key) }}</template>
                </th></tr></thead>
                <tbody><tr v-for="(row, r) in detected.samples" :key="r"><td v-for="(cell, i) in row" :key="i" class="ellipsis" :class="{ 'tt-off': pickColumns && !outColumns.includes(i + 1) }">{{ cell }}</td></tr></tbody>
              </table>
            </div>
            <span v-if="pickColumns" class="hint-text">{{ t('structure.pickHint') }}</span>
          </div>
          <template v-if="detected?.found">
            <fieldset class="choice">
              <legend class="label">{{ t('structure.mode') }}</legend>
              <label><input v-model="structure.mode" type="radio" value="keep" />{{ t('structure.keep', { n: detected.columns }) }}</label>
              <label><input v-model="structure.mode" type="radio" value="drop" />{{ t('structure.drop', { n: detected.columns }) }}</label>
            </fieldset>
            <label class="option-row"><input v-model="structure.typed" type="checkbox" />{{ t('structure.typed') }}</label>
            <div v-if="structure.mode === 'keep'" class="field">
              <span class="label">{{ t('structure.outCols') }}</span>
              <div class="tt-row tt-cols">
                <select v-for="(n, i) in columnSlots" :key="`${i}-${n}`" class="select" :value="n" :aria-label="t('structure.outNth', { n: i + 1 })" @change="setSlot(i, $event)">
                  <option :value="0">{{ t(columnSlots.length === 1 ? 'structure.outColsPlaceholder' : 'structure.outRemove') }}</option>
                  <option v-for="c in freeColumns(n)" :key="c" :value="c">{{ columnLabel(c) }}</option>
                </select>
                <select v-if="freeColumns().length" key="add" class="select" :value="0" :aria-label="t('structure.outNth', { n: columnSlots.length + 1 })" @change="setSlot(columnSlots.length, $event)">
                  <option :value="0">{{ t(columnSlots.length ? 'structure.outAdd' : 'structure.outColsPlaceholder') }}</option>
                  <option v-for="c in freeColumns()" :key="c" :value="c">{{ columnLabel(c) }}</option>
                </select>
              </div>
              <span class="hint">{{ t('structure.outColsHint') }}</span>
            </div>
            <label class="option-row"><input v-model="structure.dedupe" type="checkbox" />{{ t('merge.dedupe') }}</label>
            <fieldset class="choice">
              <legend class="label">{{ t('merge.output') }}</legend>
              <label><input v-model="structure.output" type="radio" value="one" />{{ single ? t('merge.outputCopy') : t('merge.outputOne') }}</label>
              <label v-if="!single"><input v-model="structure.output" type="radio" value="new" />{{ t('merge.outputEach') }}</label>
              <label><input v-model="structure.output" type="radio" value="replace" />{{ single ? t('merge.outputReplaceOne') : t('merge.outputReplace') }}</label>
            </fieldset>
            <div v-if="structure.output === 'one'" class="field">
              <label for="tt-st-name">{{ t('merge.name') }}</label>
              <input id="tt-st-name" v-model="structure.name" class="input" autocomplete="off" spellcheck="false" />
            </div>
            <p v-else-if="!structure.byLength" class="hint-text">{{ t(structure.output === 'new' ? 'merge.eachHint' : 'merge.replaceHint', { suffix: t('structure.suffix') }) }}</p>
            <label class="option-row"><input v-model="structure.byLength" type="checkbox" />{{ t('merge.byLength') }}</label>
            <div v-if="structure.byLength" class="stack" style="gap: 6px; padding-left: 24px">
              <div class="tt-row">
                <span class="label">{{ t('merge.byLengthRange') }}</span>
                <input v-model="structure.minLength" type="number" min="0" class="input tt-short" :placeholder="t('textTools.min')" :aria-label="t('textTools.min')" />
                <span class="muted">–</span>
                <input v-model="structure.maxLength" type="number" min="0" class="input tt-short" :placeholder="t('textTools.max')" :aria-label="t('textTools.max')" />
                <span class="muted">{{ t('textTools.chars') }}</span>
              </div>
              <span v-if="byLengthProblem(structure)" class="error-text" role="alert">{{ byLengthProblem(structure) }}</span>
              <span class="hint-text" style="margin: 0">{{ t(structure.output === 'one' ? 'merge.byLengthHint' : 'merge.byLengthEachHint', byLengthNames(structure)) }}</span>
            </div>
            <span v-if="structure.byLength && structure.mode === 'keep' && structure.outCols" class="hint-text">{{ t('structure.byLengthCols') }}</span>
            <label v-if="structure.output === 'one'" class="option-row"><input v-model="structure.trashSources" type="checkbox" />{{ t('merge.trashSources') }}</label>
            <span v-if="structure.output === 'one' && structure.trashSources" class="hint-text">{{ t('merge.trashSourcesHint') }}</span>
          </template>
          <p class="hint-text">{{ t('structure.hint') }}</p>
        </template>

        <template v-else-if="tool === 'split'">
          <div class="tt-row">
            <select v-model="split.by" class="select" style="width: auto" :aria-label="t('split.by')">
              <option value="lines">{{ t('split.byLines') }}</option>
              <option value="bytes">{{ t('split.byBytes') }}</option>
              <option value="parts">{{ t('split.byParts') }}</option>
              <option value="rule">{{ t('split.byRule') }}</option>
            </select>
            <template v-if="split.by === 'rule'">
              <select v-model="split.rule" class="select" style="width: auto" :aria-label="t('split.rule')">
                <option value="first_char">{{ t('split.ruleFirstChar') }}</option>
                <option value="domain">{{ t('split.ruleDomain') }}</option>
                <option value="column">{{ t('split.ruleColumn') }}</option>
              </select>
              <template v-if="split.rule === 'column'">
                <select v-model="split.separator" class="select" style="width: auto" :aria-label="t('textTools.separator')">
                  <option v-for="s in SEPARATORS" :key="s" :value="s">{{ separatorLabel(s) }}</option>
                </select>
                <input v-model="split.field" type="number" min="1" class="input tt-short" :aria-label="t('split.field')" />
                <span class="muted">{{ t('split.fieldUnit') }}</span>
              </template>
            </template>
            <input v-else v-model="split.count" type="number" min="1" :step="split.by === 'bytes' ? 'any' : 1" class="input tt-mid" :aria-label="t('split.count')" />
            <span v-if="split.by !== 'rule'" class="muted">{{ t(`split.unit.${split.by}`) }}</span>
            <span v-if="split.by !== 'rule' && splitEstimate" class="muted">· {{ splitEstimate }}</span>
          </div>
          <div class="field">
            <label for="tt-split-name">{{ t('split.folder') }}</label>
            <input id="tt-split-name" v-model="split.name" class="input" autocomplete="off" spellcheck="false" />
          </div>
          <p class="hint-text">{{ t(split.by === 'rule' ? `split.ruleHint.${split.rule}` : 'split.hint') }}</p>
        </template>

        <template v-else-if="tool === 'compare'">
          <div class="stack" style="gap: 4px">
            <span class="label">{{ t('compare.sides') }}</span>
            <div v-for="e in entries" :key="e.path" class="tt-row">
              <div class="segmented">
                <label :class="{ active: sides[e.path] === 'a' }"><input v-model="sides[e.path]" type="radio" value="a" />A</label>
                <label :class="{ active: sides[e.path] === 'b' }"><input v-model="sides[e.path]" type="radio" value="b" />B</label>
              </div>
              <span class="ellipsis">{{ e.name }}</span>
            </div>
          </div>
          <fieldset class="choice">
            <legend class="label">{{ t('compare.keep') }}</legend>
            <label><input v-model="compare.mode" type="radio" value="only_a" />{{ t('compare.onlyA') }}</label>
            <label><input v-model="compare.mode" type="radio" value="both" />{{ t('compare.both') }}</label>
            <label><input v-model="compare.mode" type="radio" value="only_b" />{{ t('compare.onlyB') }}</label>
          </fieldset>
          <label class="option-row"><input v-model="compareKey.on" type="checkbox" />{{ t('compare.byKey') }}</label>
          <ColumnPicker v-if="compareKey.on" v-model="compareKey.cols" style="padding-left: 24px" />
          <span v-if="compareKey.on" class="hint-text">{{ t('compare.byKeyHint') }}</span>
          <label class="option-row"><input v-model="compare.trim" type="checkbox" />{{ t('compare.trim') }}</label>
          <label class="option-row"><input v-model="compare.ignoreCase" type="checkbox" />{{ t('merge.ignoreCase') }}</label>
          <label class="option-row"><input v-model="compare.dedupe" type="checkbox" />{{ t('compare.dedupe') }}</label>
          <div class="field">
            <label for="tt-cmp-name">{{ t('merge.name') }}</label>
            <input id="tt-cmp-name" v-model="compare.name" class="input" autocomplete="off" spellcheck="false" />
          </div>
        </template>

        <template v-else-if="tool === 'join'">
          <div class="stack" style="gap: 4px">
            <span class="label">{{ t('join.sides') }}</span>
            <div v-for="e in entries" :key="e.path" class="tt-row">
              <div class="segmented">
                <label :class="{ active: sides[e.path] === 'a' }"><input v-model="sides[e.path]" type="radio" value="a" />A</label>
                <label :class="{ active: sides[e.path] === 'b' }"><input v-model="sides[e.path]" type="radio" value="b" />B</label>
              </div>
              <span class="ellipsis">{{ e.name }}</span>
            </div>
          </div>
          <div class="stack" style="gap: 6px">
            <span class="label">{{ t('join.key') }}</span>
            <ColumnPicker v-model="joining.keyA" :name="joining.otherB ? 'A' : undefined" />
            <label class="option-row"><input v-model="joining.otherB" type="checkbox" />{{ t('join.otherB') }}</label>
            <ColumnPicker v-if="joining.otherB" v-model="joining.keyB" name="B" />
          </div>
          <fieldset class="choice">
            <legend class="label">{{ t('join.take') }}</legend>
            <label><input v-model="joining.take" type="radio" value="rest" />{{ t('join.takeRest') }}</label>
            <label><input v-model="joining.take" type="radio" value="line" />{{ t('join.takeLine') }}</label>
          </fieldset>
          <fieldset class="choice">
            <legend class="label">{{ t('join.unmatched') }}</legend>
            <label><input v-model="joining.unmatched" type="radio" value="keep" />{{ t('join.unmatchedKeep') }}</label>
            <label><input v-model="joining.unmatched" type="radio" value="drop" />{{ t('join.unmatchedDrop') }}</label>
          </fieldset>
          <label class="option-row"><input v-model="joining.ignoreCase" type="checkbox" />{{ t('merge.ignoreCase') }}</label>
          <div class="field">
            <label for="tt-join-name">{{ t('merge.name') }}</label>
            <input id="tt-join-name" v-model="joining.name" class="input" autocomplete="off" spellcheck="false" />
          </div>
          <p class="hint-text">{{ t('join.hint') }}</p>
        </template>

        <template v-else-if="tool === 'append'">
          <div class="field">
            <label for="tt-master">{{ t('append.target') }}</label>
            <select id="tt-master" v-model="appending.target" class="select">
              <option v-for="e in masters" :key="e.path" :value="e.path">{{ e.name }} ({{ formatSize(e.size) }})</option>
            </select>
          </div>
          <label class="option-row"><input v-model="appending.byKey" type="checkbox" />{{ t('append.byKey') }}</label>
          <ColumnPicker v-if="appending.byKey" v-model="appending.key" style="padding-left: 24px" />
          <label class="option-row"><input v-model="appending.ignoreCase" type="checkbox" />{{ t('merge.ignoreCase') }}</label>
          <p class="hint-text">{{ t('append.hint', { n: formatCount(entries.length - 1) }) }}</p>
        </template>

        <template v-else>
          <div class="tt-row">
            <label class="label" for="tt-group">{{ t('stats.group') }}</label>
            <select id="tt-group" v-model="stats.group" class="select" style="width: auto">
              <option value="line">{{ t('stats.groupLine') }}</option>
              <option value="column">{{ t('stats.groupColumn') }}</option>
              <option value="domain">{{ t('stats.groupDomain') }}</option>
            </select>
            <ColumnPicker v-if="stats.group === 'column'" v-model="stats.column" />
          </div>
          <label class="option-row"><input v-model="stats.trim" type="checkbox" />{{ t('merge.trim') }}</label>
          <label class="option-row"><input v-model="stats.ignoreCase" type="checkbox" />{{ t('merge.ignoreCase') }}</label>
          <div class="tt-row">
            <label class="label" for="tt-top">{{ t('stats.top') }}</label>
            <input id="tt-top" v-model.number="stats.top" type="number" min="1" max="100" class="input tt-short" />
          </div>
          <div class="tt-row">
            <label class="option-row"><input v-model="stats.save" type="checkbox" />{{ t('stats.save') }}</label>
            <input v-if="stats.save" v-model="stats.saveName" class="input" style="width: 220px" :aria-label="t('merge.name')" autocomplete="off" spellcheck="false" />
          </div>
          <div v-if="statsJob && !FINISHED.has(statsJob.state)" class="stack" style="gap: 6px">
            <span class="muted">{{ t('stats.counting') }} {{ statsJob.progress.message }}</span>
            <div class="progress" :class="{ indeterminate: jobProgress(statsJob) === null }"><div :style="{ width: `${jobProgress(statsJob) ?? 0}%` }" /></div>
          </div>
          <div v-else-if="statsJob && statsJob.state === 'failed'" class="error-text" role="alert">{{ jobError(statsJob) }}</div>
          <template v-if="statsResult">
            <div class="tt-stats">
              <div><strong>{{ formatCount(statsResult.lines ?? 0) }}</strong><span>{{ t('stats.lines') }}</span></div>
              <div><strong>{{ formatCount(statsResult.distinct ?? 0) }}</strong><span>{{ t(statsResult.group && statsResult.group !== 'line' ? 'stats.distinctValues' : 'stats.distinct') }}</span></div>
              <div><strong>{{ formatCount(statsResult.repeated ?? 0) }}</strong><span>{{ t(statsResult.group && statsResult.group !== 'line' ? 'stats.repeatedValues' : 'stats.repeated') }}</span></div>
              <div><strong>{{ formatCount(statsResult.empty ?? 0) }}</strong><span>{{ t('stats.empty') }}</span></div>
              <div><strong>{{ formatCount(statsResult.longest ?? 0) }}</strong><span>{{ t('stats.longest') }}</span></div>
              <div><strong>{{ statsResult.average ?? 0 }}</strong><span>{{ t('stats.average') }}</span></div>
            </div>
            <p v-if="statsResult.group && statsResult.group !== 'line'" class="hint-text">{{ t('stats.groupNote', { distinct: formatCount(statsResult.distinct ?? 0), none: formatCount(statsResult.no_value ?? 0) }) }}</p>
            <p v-if="statsResult.saved" class="hint-text">{{ t('stats.saved', { path: statsResult.saved }) }}</p>
            <div v-if="statsResult.top?.length" class="rule-preview">
              <div v-for="([line, n], i) in statsResult.top" :key="i"><span class="grow ellipsis">{{ line || t('stats.emptyLine') }}</span><span class="muted">× {{ formatCount(n) }}</span></div>
            </div>
            <p v-else class="hint-text">{{ t('stats.noRepeats') }}</p>
            <p v-if="statsResult.skipped_count" class="hint-text">{{ t('merge.skipped', { n: statsResult.skipped_count }) }}</p>
          </template>
        </template>
        <p v-if="leftOut" class="hint-text">{{ t('textTools.leftOut', { n: formatCount(leftOut) }) }}</p>
        <div v-if="error" class="error-text" role="alert">{{ error }}</div>
      </form>
    </div>
    <template #footer>
      <button class="btn" type="button" @click="emit('close')">{{ t(tool === 'stats' && statsResult ? 'common.close' : 'common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="text-tools-form" :disabled="!canStart">
        {{ t(tool === 'stats' ? (statsResult ? 'stats.again' : 'stats.start') : 'merge.start') }}
      </button>
    </template>
  </Modal>
</template>
