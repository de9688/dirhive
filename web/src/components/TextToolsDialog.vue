<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- Text tools for the chosen files and folders: merge and tidy lines into a new file,
     split one file, compare two sets of lines, join two files by a column, add new lines to
     a master file, count lines or the values of a column. -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api } from '../api'
import { words } from '../archiveRules'
import { formatCount, formatSize, joinPath } from '../format'
import { errorText, t, type Key } from '../i18n'
import { FINISHED, followJob, jobError, jobProgress } from '../jobs'
import { notify } from '../toast'
import type { Entry, Job, StatsResult } from '../types'
import { byLengthBody, byLengthProblem, lengthOf } from '../byLength'
import ColumnPicker, { type Columns } from './ColumnPicker.vue'
import FolderPicker from './FolderPicker.vue'
import Icon from './Icon.vue'
import Modal from './Modal.vue'
import OutputOptions from './OutputOptions.vue'
import StructureSample from './StructureSample.vue'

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
const SEPARATORS: string[] = [':', '：', '----', '\t', ',', '，', ';', '；', '|', ' ']
const separatorLabel = (s: string) => (s === '\t' ? 'Tab' : s === ' ' ? t('textTools.space') : s)
const separatorOption = (s: string) => t('textTools.separatorIs', { s: separatorLabel(s) })
const separator = computed(() => (merge.separator === 'custom' ? merge.customSeparator : merge.separator))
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

/** The names of the further steps in use. */
const steps = computed(() => {
  const on: [boolean, Key][] = [
    [merge.checkFormat !== 'off', 'check.label'], [merge.column, 'textTools.columnLabel'],
    [merge.replace.some((r) => r.find), 'textTools.replace'], [merge.case !== 'none', 'textTools.case'],
    [merge.filterMode !== 'off', 'textTools.filter'], [hasLength.value && !merge.byLength, 'textTools.length'],
    [merge.sort !== 'none', 'textTools.sort'], [!!(merge.prefix || merge.suffix), 'textTools.wrap'],
    [merge.newline === 'crlf', 'merge.newline'],
    [merge.headers && !single.value && merge.sort === 'none' && merge.output === 'one' && !merge.byLength, 'merge.headers'],
  ]
  return on.filter(([yes]) => yes).map(([, key]) => t(key))
})
const moreOpen = ref(steps.value.length > 0)
/** Something in the files may not reach the result (repeats aside). */
const mergeDrops = computed(() => (merge.dedupe && merge.byKey) || merge.column || merge.checkFormat !== 'off'
  || (merge.filterMode !== 'off' && !!merge.filterText.trim()) || (hasLength.value && !merge.byLength && !lengthRestOn.value))
/** A chosen file's name, for the examples of names. */
const sample = computed(() => props.entries.find((e) => e.kind === 'file')?.name ?? t('output.sample'))

// -- by structure ----------------------------------------------------------------------------

interface Detected {
  found: boolean; unsure?: boolean; separator: string | null; columns: number; matching: number; share: number; lines: number
  samples: string[][]; types: string[]; candidates: { separator: string; columns: number; share: number }[]
  others: number; other_names: string[]
}
/** Each file's own structure, put together by separator and columns (detect with each). */
interface ShapeGroup { separator: string; columns: number; files: number; lines: number; matching: number; share: number; types: string[]; samples: string[][]; names: string[] }
interface DetectedEach { each: true; found: boolean; groups: ShapeGroup[]; checked: number; more: boolean; none: number; none_names: string[] }
const structure = reactive({
  sepChoice: 'auto', customSep: '', mode: 'keep' as 'keep' | 'drop', outCols: '', trashSources: false,
  // several files: each checked against a structure of its own, or all against one
  how: 'each' as 'each' | 'same', outSep: '' as string, customOut: '',
  groupColumns: {} as Record<string, number[]>,
  moveUnmatched: true, moveDifferent: false, unmatchedFolder: t('structure.folderDefault'),
  byLength: false, minLength: '' as string | number, maxLength: '' as string | number, typed: false, dedupe: false,
  output: 'one' as 'one' | 'new' | 'replace',
  name: single.value ? t('structure.nameOne', { name: stem(single.value.name) }) : t('structure.name'),
})
const detected = ref<Detected | null>(null)
const detectedEach = ref<DetectedEach | null>(null)
/** One structure for each file: whenever more than one file may be read. */
const eachMode = computed(() => !single.value && structure.how === 'each')
// A partial preview cannot rule out matching files beyond the first 300.
const structureFound = computed(() => (eachMode.value ? !!(detectedEach.value?.found || detectedEach.value?.more) : !!detected.value?.found))
const canSeparate = computed(() => !single.value && structureFound.value && (eachMode.value
  ? !!(detectedEach.value?.none || detectedEach.value?.more) : structure.mode === 'keep'))
const moveChoice = computed({
  get: () => eachMode.value ? structure.moveUnmatched : structure.moveDifferent,
  set: (value: boolean) => {
    if (eachMode.value) structure.moveUnmatched = value
    else structure.moveDifferent = value
  },
})
const separating = computed(() => canSeparate.value && moveChoice.value)
const unmatchedFolder = computed(() => structure.unmatchedFolder.trim())
// The chosen location belongs to this selection and must never be restored from a preset.
const unmatchedParent = ref(props.folder)
const unmatchedPath = computed(() => '/' + joinPath(unmatchedParent.value, unmatchedFolder.value))
const pickingParent = ref(false)
const pickerButton = ref<HTMLButtonElement | null>(null)
async function chooseParent(path: string) {
  unmatchedParent.value = path
}
async function closePicker() {
  pickingParent.value = false
  await nextTick()
  pickerButton.value?.focus()
}

/** The separator the lines kept are written with ('' keeps each file's own). */
const outSeparator = computed(() => (structure.outSep === 'custom' ? structure.customOut : structure.outSep))
const SHAPES_SHOWN = 5
const shownGroups = ref(SHAPES_SHOWN)
// detect_each groups by separator and width. The order of the groups may change on redetection.
const shapeKey = (g: ShapeGroup) => JSON.stringify([g.separator, g.columns])
function pickedFor(g: ShapeGroup): number[] | undefined {
  const fields = structure.groupColumns[shapeKey(g)]
  if (Array.isArray(fields) && fields.length && fields.length < g.columns && new Set(fields).size === fields.length
    && fields.every((n) => Number.isInteger(n) && n >= 1 && n <= g.columns)) return fields
}
function setGroupColumns(g: ShapeGroup, fields: number[]) {
  if (fields.length === g.columns) delete structure.groupColumns[shapeKey(g)]
  else structure.groupColumns[shapeKey(g)] = fields
}
const groupPicks = computed(() => {
  if (!eachMode.value || structure.mode !== 'keep') return []
  return (detectedEach.value?.groups ?? []).flatMap((g) => {
    const fields = pickedFor(g)
    return fields ? [{ separator: g.separator, columns: g.columns, fields }] : []
  })
})
const baseName = (path: string) => path.slice(path.lastIndexOf('/') + 1)
const detecting = ref(false)
const detectError = ref('')
/** A separator typed by hand is taken as it is; "\t" stands for a Tab. */
const typedSep = (s: string) => s.replace(/\\t/g, '\t')
const structureSep = computed(() => (structure.sepChoice === 'custom' ? typedSep(structure.customSep) : structure.sepChoice))
let typing: ReturnType<typeof setTimeout> | undefined
let detectRun = 0
onBeforeUnmount(() => clearTimeout(typing))
function typeSep() {
  structure.sepChoice = structure.customSep ? 'custom' : 'auto'
}
function pickSep() {
  structure.customSep = ''
}

async function detect() {
  clearTimeout(typing)
  const sep = structureSep.value
  const run = ++detectRun
  if (structure.sepChoice === 'custom' && !sep) {
    detectedEach.value = detected.value = null
    detecting.value = false
    return
  }
  detecting.value = true
  detectError.value = ''
  try {
    const exts = words(merge.extText)
    const each = eachMode.value
    const result = await api.post<Detected | DetectedEach>(`/locations/${props.locationId}/text/detect`, {
      paths: props.entries.map((e) => e.path), recursive: merge.recursive, extensions: exts.length ? exts : ['txt'],
      ...(sep === 'auto' ? {} : { separator: sep }), ...(each ? { each: true } : {}),
    })
    if (run !== detectRun) return
    if (each) {
      detectedEach.value = result as DetectedEach
      detected.value = null
      return
    }
    detectedEach.value = null
    detected.value = result as Detected
    // Picked columns stay (they may come from a saved setting) unless this structure has none of them.
    if (result.found && !outColumns.value.length) structure.outCols = ''
  } catch (e) {
    if (run === detectRun) { detected.value = null; detectedEach.value = null; detectError.value = errorText(e) }
  } finally {
    if (run === detectRun) detecting.value = false
  }
}
watch(() => [tool.value, structure.sepChoice, eachMode.value, structure.customSep, merge.extText, merge.recursive],
  (now, before) => {
    clearTimeout(typing)
    detectRun++ // a response for the previous selection must not enable a move
    if (tool.value !== 'structure') return
    if (before && ((structure.sepChoice === 'custom' && now[3] !== before[3]) || now[4] !== before[4])) {
      detecting.value = true
      typing = setTimeout(() => void detect(), 400)
    } else void detect()
  }, { immediate: true })
/** Other separators a click can choose when none, or not surely, was found by itself. */
const candidates = computed(() => {
  const d = detected.value
  return d && !d.found && structure.sepChoice === 'auto' ? d.candidates.filter((c) => c.share >= 0.2).slice(0, 4) : []
})
function useSeparator(s: string) {
  clearTimeout(typing)
  if (SEPARATORS.includes(s)) {
    structure.customSep = ''
    structure.sepChoice = s // the watch above looks at the lines again
    return
  }
  structure.customSep = s
  structure.sepChoice = 'custom'
}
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
/** The types found that say more than "text", such as "column 1: e-mail". */
const typeNames = computed(() => (detected.value?.types ?? []).flatMap((type, i) => (type === 'text' ? [] : [columnLabel(i + 1)])).join(t('byLength.comma')))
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

function structureBody(): Record<string, unknown> {
  const exts = words(merge.extText)
  const body: Record<string, unknown> = {
    paths: props.entries.map((e) => e.path), dest: props.folder, name: structure.name.trim(), recursive: merge.recursive,
    extensions: exts.length ? exts : ['txt'], dedupe: structure.dedupe,
  }
  const move = separating.value ? { unmatched_folder: unmatchedFolder.value, unmatched_parent: unmatchedParent.value } : {}
  if (eachMode.value) {
    const sep = structureSep.value
    const out = structure.mode === 'keep' ? outSeparator.value : ''
    body.structure = {
      ...move, each: true, mode: structure.mode, typed: structure.typed,
      ...(sep === 'auto' ? {} : { separator: sep }), ...(out ? { out } : {}),
      ...(groupPicks.value.length ? { picks: groupPicks.value } : {}),
    }
  } else {
    const d = detected.value!
    body.structure = { ...move, separator: d.separator, columns: d.columns, mode: structure.mode, types: structure.typed ? d.types : [] }
    if (structure.mode === 'keep' && structure.outCols.trim()) body.column = { separator: d.separator, fields: structure.outCols.trim() }
  }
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

/** Why the merge or the structure tool cannot start yet, or ''. */
const blocked = computed(() => {
  if (tool.value === 'structure') {
    if (detecting.value || detectError.value || !(eachMode.value ? detectedEach.value : detected.value)) return ''
    if (!structureFound.value) return t(eachMode.value ? 'blocked.structureEach' : 'blocked.structure')
    if (eachMode.value && structure.mode === 'keep' && structure.outSep === 'custom' && !structure.customOut) return t('blocked.separator')
    if (separating.value && (badName(unmatchedFolder.value) || unmatchedFolder.value.toLowerCase() === '.dirhive'
      || new TextEncoder().encode(unmatchedFolder.value).length > 255)) return t('blocked.unmatchedFolder')
    if (structure.output === 'one' && badName(structure.name)) return t('blocked.name')
    return byLengthProblem(structure) && t('blocked.length')
  }
  if (tool.value !== 'merge') return ''
  if (merge.checkFormat === 'regex' && !merge.checkPattern) return t('blocked.pattern')
  if (merge.column && !separator.value) return t('blocked.separator')
  if (merge.output === 'one' && badName(merge.name)) return t('blocked.name')
  if (lengthRestOn.value && (badName(lengthRestName.value) || lengthRestName.value === merge.name.trim())) return t('blocked.restName')
  return byLengthProblem(merge) && t('blocked.length')
})
const canStart = computed(() => {
  if (busy.value || blocked.value || pickingParent.value) return false
  if (tool.value === 'structure') {
    return !detecting.value && structureFound.value
  }
  if (tool.value === 'merge') return true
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
  if (!canStart.value) return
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
const NOT_KEPT = new Set(['name', 'saveName', 'target', 'unmatchedFolder'])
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

/** The same kind of value; a number box holds '' while empty and a number once filled. */
const sameKind = (a: unknown, b: unknown) => typeof a === typeof b || [a, b].every((v) => typeof v === 'number' || typeof v === 'string')
function applyPreset() {
  const preset = presets.value.find((p) => p.id === presetId.value)
  if (!preset) return
  // Older presets always wrote all columns in per-file mode.
  if (preset.tool === 'structure') structure.groupColumns = {}
  formsOf(preset.tool).forEach((form, i) => {
    for (const [key, value] of Object.entries(preset.values.parts?.[i] ?? {})) {
      if (key === 'groupColumns' && (!value || Array.isArray(value))) continue
      if (key in form && !NOT_KEPT.has(key) && sameKind(value, form[key])) form[key] = copy(value)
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
  <Modal :title="title" wide :inert="pickingParent" @close="!pickingParent && emit('close')">
    <div class="stack">
      <div class="segmented tt-tabs" role="tablist">
        <button v-for="k in tools" :key="k" type="button" class="btn btn-sm" :class="{ active: tool === k }" role="tab" :aria-selected="tool === k" @click="tool = k; error = ''; presetId = 0; naming = false">
          {{ t(`textTools.tab.${k}`) }}
        </button>
      </div>
      <p class="tt-about">{{ t(`textTools.about.${tool}`) }}</p>

      <form id="text-tools-form" class="stack" @submit.prevent="submit">
        <div class="tt-row">
          <label class="label" for="tt-preset">{{ t('presets.label') }}</label>
          <select id="tt-preset" v-model="presetId" class="select" style="width: auto; min-width: 160px" @change="applyPreset(); moreOpen = moreOpen || steps.length > 0">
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
          <section class="tt-group">
            <h3>{{ t('merge.clean') }}</h3>
            <label class="option-row"><input v-model="merge.dedupe" type="checkbox" />{{ t('merge.dedupe') }}</label>
            <div v-if="merge.dedupe" class="tt-sub">
              <div class="tt-opt">
                <label for="tt-same">{{ t('merge.same') }}</label>
                <div class="tt-row">
                  <select id="tt-same" v-model="merge.byKey" class="select">
                    <option :value="false">{{ t('merge.sameLine') }}</option>
                    <option :value="true">{{ t('merge.sameColumns') }}</option>
                  </select>
                  <template v-if="merge.byKey">
                    <select v-model="merge.keySeparator" class="select" :aria-label="t('textTools.separator')">
                      <option v-for="s in SEPARATORS" :key="s" :value="s">{{ separatorOption(s) }}</option>
                    </select>
                    <input v-model="merge.keyFields" class="input tt-short" placeholder="1" :aria-label="t('merge.keyFields')" />
                    <span class="muted">{{ t('merge.keyFieldsUnit') }}</span>
                  </template>
                </div>
              </div>
              <p v-if="merge.byKey" class="tt-note tt-under">{{ t('merge.byKeyHint') }}</p>
              <div class="tt-opt">
                <label for="tt-keep">{{ t('merge.keep') }}</label>
                <div class="tt-row">
                  <select id="tt-keep" v-model="merge.keep" class="select">
                    <option value="first">{{ t('merge.keepFirst') }}</option>
                    <option value="last">{{ t('merge.keepLast') }}</option>
                  </select>
                </div>
              </div>
            </div>
            <label v-if="merge.dedupe || merge.sort === 'asc' || merge.sort === 'desc'" class="option-row"><input v-model="merge.ignoreCase" type="checkbox" />{{ t('merge.ignoreCaseBoth') }}</label>
            <label class="option-row"><input v-model="merge.trim" type="checkbox" />{{ t('merge.trim') }}</label>
            <label class="option-row"><input v-model="merge.dropEmpty" type="checkbox" />{{ t('merge.dropEmpty') }}</label>
          </section>

          <details class="tt-more" :open="moreOpen" @toggle="moreOpen = ($event.target as HTMLDetailsElement).open">
            <summary>{{ t('textTools.more') }}<span class="muted">{{ steps.length ? t('textTools.stepsOn', { what: steps.join(t('byLength.comma')) }) : t('textTools.moreHint') }}</span></summary>
            <div class="stack">
              <p class="tt-note">{{ t('textTools.order') }}</p>
              <div class="tt-opt">
                <label for="tt-check">{{ t('check.label') }}</label>
                <div class="tt-row">
                  <select id="tt-check" v-model="merge.checkFormat" class="select">
                    <option value="off">{{ t('check.off') }}</option>
                    <option v-for="f in FORMATS" :key="f" :value="f">{{ t(`check.format.${f}`) }}</option>
                  </select>
                  <select v-if="merge.checkFormat !== 'off'" v-model="merge.checkKeep" class="select" :aria-label="t('check.keep')">
                    <option value="valid">{{ t('check.keepValid') }}</option>
                    <option value="invalid">{{ t('check.keepInvalid') }}</option>
                  </select>
                </div>
              </div>
              <div v-if="merge.checkFormat !== 'off'" class="tt-sub">
                <input v-if="merge.checkFormat === 'regex'" v-model="merge.checkPattern" class="input" :placeholder="t('check.pattern')" :aria-label="t('check.pattern')" spellcheck="false" />
                <div class="tt-row">
                  <select v-model="merge.checkWhole" class="select" :aria-label="t('check.where')">
                    <option :value="false">{{ t('check.columns') }}</option>
                    <option :value="true">{{ t('check.whole') }}</option>
                  </select>
                  <ColumnPicker v-if="!merge.checkWhole" v-model="merge.checkCols" />
                </div>
                <p class="tt-note">{{ t('check.hint') }}</p>
              </div>

              <div class="tt-opt">
                <label for="tt-column">{{ t('textTools.columnLabel') }}</label>
                <div class="tt-row">
                  <select id="tt-column" v-model="merge.column" class="select">
                    <option :value="false">{{ t('textTools.columnAll') }}</option>
                    <option :value="true">{{ t('textTools.column') }}</option>
                  </select>
                  <template v-if="merge.column">
                    <select v-model="merge.separator" class="select" :aria-label="t('textTools.separator')">
                      <option v-for="s in SEPARATORS" :key="s" :value="s">{{ separatorOption(s) }}</option>
                      <option value="custom">{{ t('textTools.customSeparator') }}</option>
                    </select>
                    <input v-if="merge.separator === 'custom'" v-model="merge.customSeparator" class="input tt-short" maxlength="20" :placeholder="t('textTools.separator')" :aria-label="t('textTools.separator')" />
                    <input v-model="merge.fields" class="input tt-short" placeholder="1" :aria-label="t('textTools.fields')" />
                    <span class="muted">{{ t('textTools.fieldsUnit') }}</span>
                  </template>
                </div>
              </div>
              <p v-if="merge.column" class="tt-note tt-under">{{ t('textTools.columnHint') }}</p>

              <div class="tt-opt">
                <span>{{ t('textTools.replace') }}</span>
                <div class="stack" style="gap: 6px">
                  <div v-for="(r, i) in merge.replace" :key="i" class="tt-row">
                    <input v-model="r.find" class="input" :placeholder="t('textTools.find')" :aria-label="t('textTools.find')" />
                    <span class="muted" aria-hidden="true">→</span>
                    <input v-model="r.to" class="input" :placeholder="t('textTools.toEmpty')" :aria-label="t('textTools.to')" />
                    <label class="option-row"><input v-model="r.regex" type="checkbox" />{{ t('textTools.regex') }}</label>
                    <button type="button" class="btn btn-sm btn-ghost" :aria-label="t('textTools.removeRow')" @click="merge.replace.splice(i, 1)">×</button>
                  </div>
                  <button v-if="merge.replace.length < 20" type="button" class="btn btn-sm" style="align-self: flex-start" @click="merge.replace.push({ find: '', to: '', regex: false })">
                    {{ t('textTools.addReplace') }}
                  </button>
                </div>
              </div>

              <div class="tt-opt">
                <label for="tt-case">{{ t('textTools.case') }}</label>
                <div class="tt-row">
                  <select id="tt-case" v-model="merge.case" class="select">
                    <option value="none">{{ t('textTools.caseNone') }}</option>
                    <option value="upper">{{ t('textTools.caseUpper') }}</option>
                    <option value="lower">{{ t('textTools.caseLower') }}</option>
                  </select>
                </div>
              </div>

              <div class="tt-opt">
                <label for="tt-filter">{{ t('textTools.filter') }}</label>
                <div class="tt-row">
                  <select id="tt-filter" v-model="merge.filterMode" class="select">
                    <option value="off">{{ t('textTools.filterOff') }}</option>
                    <option value="keep">{{ t('textTools.filterKeep') }}</option>
                    <option value="drop">{{ t('textTools.filterDrop') }}</option>
                  </select>
                </div>
              </div>
              <div v-if="merge.filterMode !== 'off'" class="tt-sub">
                <textarea v-model="merge.filterText" class="input" rows="3" :placeholder="t('textTools.filterWords')" :aria-label="t('textTools.filterWords')" spellcheck="false" />
                <div class="tt-row">
                  <label class="option-row"><input v-model="merge.filterIgnoreCase" type="checkbox" />{{ t('textTools.ignoreCase') }}</label>
                  <label class="option-row"><input v-model="merge.filterRegex" type="checkbox" />{{ t('textTools.regex') }}</label>
                </div>
              </div>

              <div class="tt-opt">
                <span>{{ t('textTools.length') }}</span>
                <p v-if="merge.byLength" class="tt-note">{{ t('textTools.lengthBelow') }}</p>
                <div v-else class="tt-row">
                  <input v-model="merge.minLength" type="number" min="0" class="input tt-short" :placeholder="t('textTools.min')" :aria-label="t('textTools.min')" />
                  <span class="muted">–</span>
                  <input v-model="merge.maxLength" type="number" min="0" class="input tt-short" :placeholder="t('textTools.max')" :aria-label="t('textTools.max')" />
                  <span class="muted">{{ t('textTools.lengthHint') }}</span>
                </div>
              </div>
              <div v-if="hasLength && merge.output === 'one' && !merge.byLength" class="tt-sub">
                <label class="option-row"><input v-model="merge.lengthRest" type="checkbox" />{{ t('merge.lengthRest') }}</label>
                <input v-if="merge.lengthRest" v-model="merge.lengthRestName" class="input" :placeholder="lengthRestDefault" :aria-label="t('merge.name')" autocomplete="off" spellcheck="false" />
                <p v-if="lengthRestOn" class="tt-note">{{ t('merge.lengthRestHint') }}</p>
              </div>

              <div class="tt-opt">
                <label for="tt-sort">{{ t('textTools.sort') }}</label>
                <div class="tt-row">
                  <select id="tt-sort" v-model="merge.sort" class="select">
                    <option value="none">{{ t('textTools.sortNone') }}</option>
                    <option value="asc">{{ t('textTools.sortAsc') }}</option>
                    <option value="desc">{{ t('textTools.sortDesc') }}</option>
                    <option value="shuffle">{{ t('textTools.sortShuffle') }}</option>
                  </select>
                  <label v-if="merge.sort === 'asc' || merge.sort === 'desc'" class="option-row"><input v-model="merge.sortNumeric" type="checkbox" />{{ t('textTools.sortNumeric') }}</label>
                </div>
              </div>

              <div class="tt-opt">
                <span>{{ t('textTools.wrap') }}</span>
                <div class="tt-row">
                  <input v-model="merge.prefix" class="input tt-mid" maxlength="1000" :placeholder="t('textTools.prefix')" :aria-label="t('textTools.prefix')" spellcheck="false" />
                  <span class="muted">{{ t('textTools.line') }}</span>
                  <input v-model="merge.suffix" class="input tt-mid" maxlength="1000" :placeholder="t('textTools.suffix')" :aria-label="t('textTools.suffix')" spellcheck="false" />
                </div>
              </div>

              <div class="tt-opt">
                <label for="tt-newline">{{ t('merge.newline') }}</label>
                <div class="tt-row">
                  <select id="tt-newline" v-model="merge.newline" class="select">
                    <option value="lf">{{ t('merge.lf') }}</option>
                    <option value="crlf">{{ t('merge.crlf') }}</option>
                  </select>
                </div>
              </div>
              <label v-if="!single && merge.sort === 'none' && merge.output === 'one' && !merge.byLength" class="option-row"><input v-model="merge.headers" type="checkbox" />{{ t('merge.headers') }}</label>
            </div>
          </details>

          <OutputOptions id="tt-merge" :form="merge" :single="single?.name ?? null" :sample="sample" :suffix="t('merge.eachSuffix')" :drops="mergeDrops" :columns="merge.column" />
        </template>

        <template v-else-if="tool === 'structure'">
          <section class="tt-group">
            <h3>{{ t('structure.stepDetect') }}</h3>
            <div v-if="!single" class="tt-choices" role="radiogroup" :aria-label="t('structure.how')">
              <label class="tt-check"><input v-model="structure.how" type="radio" name="tt-st-how" value="each" /><span>{{ t('structure.howEach') }}<small>{{ t('structure.howEachHint') }}</small></span></label>
              <label class="tt-check"><input v-model="structure.how" type="radio" name="tt-st-how" value="same" /><span>{{ t('structure.howSame') }}<small>{{ t('structure.howSameHint') }}</small></span></label>
            </div>
            <div class="tt-opt">
              <label for="tt-st-sep">{{ t('textTools.separator') }}</label>
              <div class="tt-row">
                <select id="tt-st-sep" v-model="structure.sepChoice" class="select" @change="pickSep">
                  <option value="auto">{{ t('structure.auto') }}</option>
                  <option v-for="s in SEPARATORS" :key="s" :value="s">{{ separatorOption(s) }}</option>
                  <option v-if="structure.sepChoice === 'custom'" value="custom" disabled hidden>{{ t('structure.manual') }}</option>
                </select>
                <input id="tt-st-sep-text" v-model="structure.customSep" class="input tt-sep" maxlength="20" autocomplete="off" spellcheck="false" :placeholder="t('structure.manualPlaceholder')" :aria-label="t('structure.manual')" @input="typeSep" @keydown.enter.prevent="detect" />
                <button type="button" class="btn btn-sm btn-ghost" :disabled="detecting" @click="detect">{{ detecting ? t('structure.detecting') : t('structure.again') }}</button>
              </div>
            </div>
            <p class="tt-note">{{ t('structure.manualHint') }}</p>
            <div v-if="canSeparate" class="tt-separate">
              <p v-if="eachMode && detectedEach?.none" class="tt-mismatch">
                {{ t('structure.eachNone', { n: formatCount(detectedEach.none), names: detectedEach.none_names.map(baseName).join(t('byLength.comma')) }) }}
              </p>
              <label class="tt-check">
                <input id="tt-st-move" v-model="moveChoice" type="checkbox" />
                <span>{{ t(eachMode ? 'structure.moveNone' : 'structure.moveDifferent') }}
                  <small v-if="!eachMode">{{ t('structure.moveCriteria') }}</small>
                  <small v-else-if="!moveChoice">{{ t('structure.leaveNone') }}</small>
                </span>
              </label>
              <div v-if="separating" class="tt-sub">
                <div class="tt-opt">
                  <label for="tt-st-folder">{{ t('structure.newFolder') }}</label>
                  <input id="tt-st-folder" v-model="structure.unmatchedFolder" class="input" maxlength="255" autocomplete="off" spellcheck="false" />
                </div>
                <p class="tt-note">{{ t('structure.moveHint', { parent: '/' + unmatchedParent }) }}</p>
              </div>
            </div>
            <div v-if="detectError" class="error-text" role="alert">{{ detectError }}</div>
            <template v-else-if="eachMode && detectedEach">
              <p v-if="detectedEach.found" class="tt-found">
                {{ t('structure.eachFound', { files: formatCount(detectedEach.checked), shapes: detectedEach.groups.length }) }}
              </p>
              <p v-else-if="detectedEach.more" class="tt-note">{{ t('structure.noneYet') }}</p>
              <p v-else class="error-text" role="alert">{{ t('structure.eachNothing', { files: formatCount(detectedEach.checked) }) }}</p>
              <p v-if="detectedEach.found && structure.mode === 'keep'" class="tt-note">{{ t('structure.pickEach') }}</p>
              <div v-for="g in detectedEach.groups.slice(0, shownGroups)" :key="shapeKey(g)" class="tt-shape">
                <p class="tt-shape-head">
                  <strong>{{ t('structure.eachGroup', { sep: sepName(g.separator), n: g.columns }) }}</strong>
                  <span>{{ t('structure.eachFiles', { n: formatCount(g.files), pct: pct(g.share) }) }}</span>
                </p>
                <StructureSample :types="g.types" :samples="g.samples.slice(0, 2)"
                  :selected="structure.mode === 'keep' ? pickedFor(g) ?? g.types.map((_, i) => i + 1) : undefined"
                  @change="setGroupColumns(g, $event)" />
                <p class="tt-note">{{ t('structure.eachNames', { names: g.names.map(baseName).join(t('byLength.comma')) }) }}</p>
              </div>
              <div v-if="detectedEach.groups.length > shownGroups" class="tt-row">
                <button type="button" class="btn btn-sm" @click="shownGroups += SHAPES_SHOWN">
                  {{ t('structure.showMore', { n: Math.min(SHAPES_SHOWN, detectedEach.groups.length - shownGroups) }) }}
                </button>
                <p class="tt-note">{{ t('structure.eachOthers', { list: detectedEach.groups.slice(shownGroups).map((g) => t('structure.eachOther', { sep: sepName(g.separator), n: g.columns, files: formatCount(g.files) })).join(t('byLength.comma')) }) }}</p>
              </div>
              <p v-if="detectedEach.more" class="tt-note">{{ t('structure.eachMore', { n: formatCount(detectedEach.checked) }) }}</p>
            </template>
            <template v-else-if="detected">
              <p v-if="detected.found" class="tt-found">
                {{ t('structure.found', { sep: sepName(detected.separator), n: detected.columns, matching: formatCount(detected.matching), lines: formatCount(detected.lines), pct: pct(detected.share) }) }}
              </p>
              <p v-else class="error-text" role="alert">
                {{ detected.unsure ? t('structure.unsure', { sep: sepName(detected.separator), n: detected.columns, pct: pct(detected.share) }) : detected.separator ? t('structure.notFound', { sep: sepName(detected.separator), n: detected.columns, pct: pct(detected.share) }) : structure.sepChoice === 'custom' ? t('structure.manualNone', { sep: structureSep }) : t('structure.nothing') }}
              </p>
              <div v-if="candidates.length" class="tt-row tt-candidates">
                <span class="muted">{{ t('structure.useOne') }}</span>
                <button v-for="c in candidates" :key="c.separator" type="button" class="btn btn-sm" :disabled="detecting" @click="useSeparator(c.separator)">
                  {{ t('structure.candidate', { sep: sepName(c.separator), n: c.columns, pct: pct(c.share) }) }}
                </button>
              </div>
              <p v-if="detected.found && detected.share < 0.6" class="tt-warn">{{ t('structure.fewFit', { pct: pct(1 - detected.share) }) }}</p>
              <div v-if="detected.others" class="tt-warn">
                {{ t('structure.others', { n: detected.others, names: detected.other_names.map(baseName).join(t('byLength.comma')) }) }}
                <button v-if="!single" type="button" class="btn btn-sm" @click="structure.how = 'each'">{{ t('structure.othersSwitch') }}</button>
              </div>
              <StructureSample v-if="detected.samples.length" :types="detected.types" :samples="detected.samples"
                :selected="pickColumns ? outColumns : undefined" @change="setColumns" />
              <p v-if="pickColumns" class="tt-note">{{ t('structure.pickHint') }}</p>
              <p v-if="detected.separator === ':'" class="tt-note">{{ t('structure.colonUrl') }}</p>
            </template>
          </section>
          <template v-if="eachMode && structureFound">
            <section class="tt-group">
              <h3 id="tt-st-lines-each">{{ t('structure.stepLinesEach') }}</h3>
              <div class="tt-choices" role="radiogroup" aria-labelledby="tt-st-lines-each">
                <label class="tt-check"><input v-model="structure.mode" type="radio" name="tt-st-mode" value="keep" /><span>{{ t('structure.keepEach') }}<small>{{ t('structure.keepEachHint') }}</small></span></label>
                <label class="tt-check"><input v-model="structure.mode" type="radio" name="tt-st-mode" value="drop" /><span>{{ t('structure.dropEach') }}<small>{{ t('structure.dropEachHint') }}</small></span></label>
              </div>
              <div v-if="structure.mode === 'keep'" class="tt-opt">
                <label for="tt-st-out">{{ t('structure.outSep') }}</label>
                <div class="tt-row">
                  <select id="tt-st-out" v-model="structure.outSep" class="select">
                    <option value="">{{ t('structure.outSepOwn') }}</option>
                    <option v-for="s in SEPARATORS" :key="s" :value="s">{{ separatorOption(s) }}</option>
                    <option value="custom">{{ t('textTools.customSeparator') }}</option>
                  </select>
                  <input v-if="structure.outSep === 'custom'" v-model="structure.customOut" class="input tt-short" maxlength="20" :placeholder="t('textTools.separator')" :aria-label="t('structure.outSep')" />
                </div>
              </div>
              <p v-if="structure.mode === 'keep'" class="tt-note tt-under">{{ t('structure.outSepHint') }}</p>
              <label class="tt-check"><input v-model="structure.typed" type="checkbox" /><span>{{ t('structure.typedEach') }}<small>{{ t('structure.typedEachHint') }}</small></span></label>
              <label class="option-row"><input v-model="structure.dedupe" type="checkbox" />{{ t('merge.dedupe') }}</label>
            </section>
            <OutputOptions id="tt-st" :matched-only="separating" :form="structure" :single="single?.name ?? null" :sample="sample" :suffix="t('structure.suffix')" drops :columns="!!groupPicks.length" />
          </template>
          <template v-else-if="!eachMode && detected?.found">
            <section class="tt-group">
              <h3 id="tt-st-lines">{{ t('structure.stepLines') }}</h3>
              <div class="tt-choices" role="radiogroup" aria-labelledby="tt-st-lines">
                <label class="tt-check"><input v-model="structure.mode" type="radio" name="tt-st-mode" value="keep" /><span>{{ t('structure.keep', { n: detected.columns }) }}<small>{{ t('structure.keepHint') }}</small></span></label>
                <label class="tt-check"><input v-model="structure.mode" type="radio" name="tt-st-mode" value="drop" /><span>{{ t('structure.drop', { n: detected.columns }) }}<small>{{ t('structure.dropHint') }}</small></span></label>
              </div>
              <div v-if="structure.mode === 'keep'" class="tt-opt">
                <span>{{ t('structure.outCols') }}</span>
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
              </div>
              <p v-if="structure.mode === 'keep' && columnSlots.length" class="tt-note tt-under">{{ t('structure.outColsHint') }}</p>
              <label v-if="typeNames || structure.typed" class="tt-check"><input v-model="structure.typed" type="checkbox" /><span>{{ t('structure.typed') }}<small v-if="typeNames">{{ typeNames }}</small></span></label>
              <label class="option-row"><input v-model="structure.dedupe" type="checkbox" />{{ t('merge.dedupe') }}</label>
            </section>
            <OutputOptions id="tt-st" :matched-only="separating" :form="structure" :single="single?.name ?? null" :sample="sample" :suffix="t('structure.suffix')" drops :columns="structure.mode === 'keep' && !!structure.outCols" />
          </template>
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
      <div class="tt-row tt-actions">
        <span v-if="blocked" class="tt-blocked" role="status">{{ blocked }}</span>
        <span v-else-if="tool === 'structure' && separating" class="tt-target ellipsis" role="status" :title="unmatchedPath">
          {{ t('structure.moveTo', { path: unmatchedPath }) }}
        </span>
        <button class="btn" type="button" @click="emit('close')">{{ t(tool === 'stats' && statsResult ? 'common.close' : 'common.cancel') }}</button>
        <button v-if="tool === 'structure' && separating" ref="pickerButton" type="button" class="btn" aria-haspopup="dialog" :disabled="busy || detecting" @click="pickingParent = true">
          <Icon name="folder" :size="16" />{{ t('structure.chooseParent') }}
        </button>
        <button class="btn btn-primary" type="submit" form="text-tools-form" :disabled="!canStart">
          {{ t(tool === 'stats' ? (statsResult ? 'stats.again' : 'stats.start') : tool === 'structure' && separating ? 'structure.moveStart' : 'merge.start') }}
        </button>
      </div>
    </template>
  </Modal>
  <FolderPicker
    v-if="pickingParent"
    mode="select"
    :location-id="locationId"
    :start="unmatchedParent"
    :paths="[]"
    :action="chooseParent"
    @close="closePicker"
  />
</template>
